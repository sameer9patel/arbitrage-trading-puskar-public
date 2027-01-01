import time
import json
import hmac
import hashlib
import urllib.request
import urllib.error
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any

from .security import is_paper_only

class DeltaClient:
    """
    Client for Delta Exchange India (api.india.delta.exchange).
    Supports public market tickers, funding rates, and private authenticated endpoints.
    """
    BASE_URLS = [
        "https://api.india.delta.exchange/v2",
        "https://cdn.india.delta.exchange/v2",
        "https://api.delta.exchange/v2"
    ]

    def __init__(self, api_key: Optional[str] = None, api_secret: Optional[str] = None, paper_only: bool = True):
        self.api_key = api_key
        self.api_secret = api_secret
        self.paper_only = paper_only
        self.cache_time = 0
        self.cached_tickers: List[Dict[str, Any]] = []
        self.cache_duration_sec = 4.0
        self.fee_cache_time = 0
        self.cached_fee_map: Dict[str, Dict[str, Any]] = {}
        self.fee_cache_duration_sec = 60.0
        self.health_cache_time = 0.0
        self.cached_health: Optional[Dict[str, Any]] = None

    def _generate_signature(self, method: str, path: str, query: str = "", body: str = "", timestamp: str = "") -> str:
        if not self.api_secret:
            return ""
        message = method.upper() + timestamp + path + (f"?{query}" if query else "") + body
        return hmac.new(self.api_secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()

    def _request(self, endpoint: str, method: str = "GET", params: Optional[Dict] = None, data: Optional[Dict] = None) -> Any:
        query_str = ""
        if params:
            query_str = "&".join(f"{k}={v}" for k, v in params.items())

        body_str = json.dumps(data) if data else ""
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) PushkarArbitrage/1.0",
            "Content-Type": "application/json"
        }

        if self.api_key and self.api_secret:
            ts = str(int(time.time()))
            path = endpoint if endpoint.startswith("/") else f"/{endpoint}"
            sig = self._generate_signature(method, f"/v2{path}", query_str, body_str, ts)
            headers.update({
                "api-key": self.api_key,
                "timestamp": ts,
                "signature": sig
            })

        last_err = None
        base_urls = self.BASE_URLS[:1] if self.api_key and self.api_secret else self.BASE_URLS
        for base in base_urls:
            url = f"{base}/{endpoint.lstrip('/')}"
            if query_str:
                url = f"{url}?{query_str}"
            try:
                req = urllib.request.Request(
                    url,
                    data=body_str.encode("utf-8") if (data and method in ("POST", "PUT")) else None,
                    headers=headers,
                    method=method
                )
                with urllib.request.urlopen(req, timeout=8) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw)
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", errors="replace").strip()
                last_err = RuntimeError(f"HTTP {e.code}: {body or e.reason}")
                continue
            except Exception as e:
                last_err = e
                continue
        raise RuntimeError(f"All Delta Exchange endpoints failed. Last error: {last_err}")

    def get_all_tickers(self, force_refresh: bool = False) -> List[Dict[str, Any]]:
        """Fetch all tickers from Delta Exchange with brief caching."""
        now = time.time()
        if not force_refresh and self.cached_tickers and (now - self.cache_time < self.cache_duration_sec):
            return self.cached_tickers

        data = self._request("tickers")
        if isinstance(data, dict) and data.get("success"):
            tickers = data.get("result", [])
            self.cached_tickers = tickers
            self.cache_time = now
            return tickers
        elif isinstance(data, list):
            self.cached_tickers = data
            self.cache_time = now
            return data
        return []

    def get_products_fee_map(self) -> Dict[str, Dict[str, Any]]:
        """Fetch live maker/taker fee rates per product directly from Delta Exchange India."""
        now = time.time()
        if self.cached_fee_map and (now - self.fee_cache_time < self.fee_cache_duration_sec):
            return self.cached_fee_map

        fee_map: Dict[str, Dict[str, Any]] = {}
        try:
            data = self._request("products")
            products = data.get("result", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
            for p in products:
                sym = p.get("symbol")
                if not sym:
                    continue
                maker_rate = float(p.get("maker_commission_rate") or 0.0002)
                taker_rate = float(p.get("taker_commission_rate") or 0.0005)
                fee_map[sym] = {
                    "maker_commission_rate": maker_rate,
                    "taker_commission_rate": taker_rate,
                    "maker_fee_pct": round(maker_rate * 100.0, 4),
                    "taker_fee_pct": round(taker_rate * 100.0, 4),
                    "liquidation_penalty": float(p.get("liquidation_penalty_factor") or 0.2)
                }
            self.cached_fee_map = fee_map
            self.fee_cache_time = now
        except Exception as e:
            # Fallback standard Delta Exchange rates (Maker: 0.02%, Taker: 0.05%)
            if not self.cached_fee_map:
                self.cached_fee_map = {}
        return self.cached_fee_map

    def get_perpetual_futures(self) -> Dict[str, Dict[str, Any]]:
        """
        Returns a dict of perpetual futures indexed by base asset (e.g. 'BTC', 'ETH', 'OMNI').
        Includes live contract-specific maker and taker fee rates from Delta Exchange.
        """
        all_tickers = self.get_all_tickers()
        fee_map = self.get_products_fee_map()
        perps: Dict[str, Dict[str, Any]] = {}
        for item in all_tickers:
            if item.get("contract_type") == "perpetual_futures":
                sym = item.get("symbol", "")
                base = item.get("underlying_asset_symbol")
                if not base:
                    base = sym.replace("USDT", "").replace("USD", "")
                base = base.upper().strip()

                quotes = item.get("quotes") or {}
                best_bid = float(quotes.get("best_bid") or 0.0) if quotes.get("best_bid") else 0.0
                best_ask = float(quotes.get("best_ask") or 0.0) if quotes.get("best_ask") else 0.0
                mark_price = float(item.get("mark_price") or 0.0)
                spot_price = float(item.get("spot_price") or 0.0)
                funding_rate = float(item.get("funding_rate") or 0.0)

                # Real-time fee rates for this contract
                contract_fee = fee_map.get(sym, {
                    "maker_commission_rate": 0.0002,
                    "taker_commission_rate": 0.0005,
                    "maker_fee_pct": 0.02,
                    "taker_fee_pct": 0.05
                })

                perps[base] = {
                    "exchange": "Delta India",
                    "base": base,
                    "symbol": sym,
                    "product_id": item.get("product_id"),
                    "mark_price": mark_price,
                    "spot_price": spot_price,
                    "best_bid": best_bid,
                    "best_ask": best_ask,
                    "spread_bid_ask": (best_ask - best_bid) if (best_ask and best_bid) else 0.0,
                    "funding_rate": funding_rate,
                    "funding_rate_pct": funding_rate * 100.0,
                    "daily_funding_pct": funding_rate * 300.0,
                    "annual_funding_apr": funding_rate * 3.0 * 365.0 * 100.0,
                    "maker_fee_pct": contract_fee["maker_fee_pct"],
                    "taker_fee_pct": contract_fee["taker_fee_pct"],
                    "maker_commission_rate": contract_fee["maker_commission_rate"],
                    "taker_commission_rate": contract_fee["taker_commission_rate"],
                    "contract_value": float(item.get("contract_value") or 1.0),
                    "tick_size": float(item.get("tick_size") or 0.001),
                    "oi_usd": float(item.get("oi_value_usd") or 0.0),
                    "volume_24h": float(item.get("volume") or 0.0),
                    "turnover_usd": float(item.get("turnover_usd") or 0.0),
                    "max_leverage": int(item.get("leverage") or 20)
                }
        return perps

    def get_wallet_balances(self) -> Dict[str, Any]:
        """Fetch wallet balances if API keys configured; otherwise return simulation fallback."""
        if not (self.api_key and self.api_secret):
            return {"authenticated": False, "message": "API keys not configured (Running in Simulation Mode)"}
        try:
            res = self._request("wallet/balances")
            return {"authenticated": True, "data": res}
        except Exception as e:
            return {"authenticated": False, "error": str(e)}

    def check_health(self, force_refresh: bool = False, max_age_sec: float = 15.0) -> Dict[str, Any]:
        """Probe Delta Exchange public API health and measure real latency."""
        now = time.monotonic()
        if not force_refresh and self.cached_health is not None and (now - self.health_cache_time < max_age_sec):
            return dict(self.cached_health)

        auth_configured = bool(self.api_key and self.api_secret)
        started = time.perf_counter()
        checked_at = datetime.now(timezone.utc).isoformat()
        try:
            data = self._request("tickers")
            latency_ms = int(round((time.perf_counter() - started) * 1000))
            ok = isinstance(data, dict) and bool(data.get("success", True)) or isinstance(data, list)
            result = {
                "connected": ok,
                "feed_status": "CONNECTED" if ok else "DISCONNECTED",
                "broker_status": ("CONNECTED" if auth_configured else "PUBLIC_ONLY") if ok else "DISCONNECTED",
                "auth_configured": auth_configured,
                "latency_ms": latency_ms if ok else None,
                "error": None if ok else "Unexpected response from Delta Exchange API",
                "checked_at": checked_at,
            }
        except Exception as e:
            result = {
                "connected": False,
                "feed_status": "DISCONNECTED",
                "broker_status": "DISCONNECTED",
                "auth_configured": auth_configured,
                "latency_ms": None,
                "error": str(e),
                "checked_at": checked_at,
            }
        self.cached_health = result
        self.health_cache_time = now
        return dict(result)

    def place_order(self, product_id: int, size: int, side: str, order_type: str = "limit_order", limit_price: Optional[float] = None) -> Dict[str, Any]:
        """Place order on Delta Exchange India (blocked when paper_only is enabled)."""
        if self.paper_only or is_paper_only():
            raise PermissionError("Server-side PAPER-only lock: live Delta Exchange order placement is disabled.")
        if not (self.api_key and self.api_secret):
            return {"success": False, "message": "Delta API credentials missing. Paper trading only."}
        payload = {
            "product_id": product_id,
            "size": size,
            "side": side.lower(),  # buy or sell
            "order_type": order_type
        }
        if limit_price is not None:
            payload["limit_price"] = str(limit_price)
        return self._request("orders", method="POST", data=payload)
