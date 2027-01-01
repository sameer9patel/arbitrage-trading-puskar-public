import time
import json
import hmac
import hashlib
import urllib.request
import urllib.error
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any

from .security import is_paper_only

class CoinDCXClient:
    """
    Client for CoinDCX Futures & Derivatives API.
    Provides real-time funding rates, mark prices, 24h metrics, and order execution.
    """
    BASE_URL = "https://api.coindcx.com"
    PUBLIC_URL = "https://public.coindcx.com"

    def __init__(self, api_key: Optional[str] = None, api_secret: Optional[str] = None, paper_only: bool = True):
        self.api_key = api_key
        self.api_secret = api_secret
        self.paper_only = paper_only
        self.cache_time = 0
        self.cached_prices: Dict[str, Any] = {}
        self.cache_duration_sec = 4.0
        self.health_cache_time = 0.0
        self.cached_health: Optional[Dict[str, Any]] = None

    def _generate_signature(self, body_str: str) -> str:
        if not self.api_secret:
            return ""
        return hmac.new(self.api_secret.encode("utf-8"), body_str.encode("utf-8"), hashlib.sha256).hexdigest()

    def _request(self, url: str, method: str = "GET", data: Optional[Dict] = None) -> Any:
        body_str = json.dumps(data, separators=(",", ":")) if data else ""
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) PushkarArbitrage/1.0",
            "Content-Type": "application/json"
        }

        if self.api_key and self.api_secret and method in ("POST", "PUT"):
            sig = self._generate_signature(body_str)
            headers.update({
                "X-AUTH-APIKEY": self.api_key,
                "X-AUTH-SIGNATURE": sig
            })

        req = urllib.request.Request(
            url,
            data=body_str.encode("utf-8") if body_str and method in ("POST", "PUT") else None,
            headers=headers,
            method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"HTTP {exc.code}: {detail or exc.reason}") from exc

    def get_realtime_prices(self, force_refresh: bool = False) -> Dict[str, Any]:
        """Fetch all futures prices and funding rates from CoinDCX with brief caching."""
        now = time.time()
        if not force_refresh and self.cached_prices and (now - self.cache_time < self.cache_duration_sec):
            return self.cached_prices

        url = f"{self.PUBLIC_URL}/market_data/v3/current_prices/futures/rt"
        try:
            res = self._request(url)
            prices = res.get("prices", {}) if isinstance(res, dict) else {}
            self.cached_prices = prices
            self.cache_time = now
            return prices
        except Exception as e:
            if self.cached_prices:
                return self.cached_prices
            raise RuntimeError(f"CoinDCX public prices API error: {e}")

    def get_perpetual_futures(self) -> Dict[str, Dict[str, Any]]:
        """
        Returns a dict of CoinDCX futures indexed by normalized base asset (e.g. 'BTC', 'OMNI', 'ETH').
        """
        prices = self.get_realtime_prices()
        perps: Dict[str, Dict[str, Any]] = {}

        for inst_key, val in prices.items():
            # inst_key e.g. "B-BTC_USDT" or "B-OMNI_USDT"
            parts = inst_key.split("-")
            pair = parts[1] if len(parts) > 1 else parts[0]
            base = pair.split("_")[0].upper().strip()

            mark_price = float(val.get("mp") or val.get("ls") or 0.0)
            last_price = float(val.get("ls") or mark_price)
            funding_rate = float(val.get("fr") or 0.0)
            est_next_rate = float(val.get("efr") or funding_rate)

            # In CoinDCX, funding rates are typically expressed per 8-hour period
            perps[base] = {
                "exchange": "CoinDCX",
                "base": base,
                "symbol": inst_key,
                "market": val.get("mkt") or pair,
                "mark_price": mark_price,
                "last_price": last_price,
                "funding_rate": funding_rate,
                "funding_rate_pct": funding_rate * 100.0,
                "est_next_funding_rate": est_next_rate,
                "est_next_funding_rate_pct": est_next_rate * 100.0,
                "daily_funding_pct": funding_rate * 300.0,
                "annual_funding_apr": funding_rate * 3.0 * 365.0 * 100.0,
                "maker_fee_pct": 0.02,
                "taker_fee_pct": 0.05,
                "maker_commission_rate": 0.0002,
                "taker_commission_rate": 0.0005,
                "high_24h": float(val.get("h") or 0.0),
                "low_24h": float(val.get("l") or 0.0),
                "volume_24h": float(val.get("v") or 0.0),
                "price_change_pct": float(val.get("pc") or 0.0)
            }
        return perps

    def check_health(self, force_refresh: bool = False, max_age_sec: float = 15.0) -> Dict[str, Any]:
        """Probe CoinDCX public API health directly (no stale cache fallback) and measure latency."""
        now = time.monotonic()
        if not force_refresh and self.cached_health is not None and (now - self.health_cache_time < max_age_sec):
            return dict(self.cached_health)

        auth_configured = bool(self.api_key and self.api_secret)
        started = time.perf_counter()
        checked_at = datetime.now(timezone.utc).isoformat()
        url = f"{self.PUBLIC_URL}/market_data/v3/current_prices/futures/rt"
        try:
            res = self._request(url)
            latency_ms = int(round((time.perf_counter() - started) * 1000))
            ok = isinstance(res, dict) and isinstance(res.get("prices"), dict)
            result = {
                "connected": ok,
                "feed_status": "CONNECTED" if ok else "DISCONNECTED",
                "broker_status": ("CONNECTED" if auth_configured else "PUBLIC_ONLY") if ok else "DISCONNECTED",
                "auth_configured": auth_configured,
                "latency_ms": latency_ms if ok else None,
                "error": None if ok else "Unexpected response from CoinDCX API",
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

    def place_order(self, pair: str, side: str, order_type: str, price: float, total_quantity: float, leverage: int = 1) -> Dict[str, Any]:
        """Place order on CoinDCX Futures (blocked when paper_only is enabled)."""
        if self.paper_only or is_paper_only():
            raise PermissionError("Server-side PAPER-only lock: live CoinDCX order placement is disabled.")
        if not (self.api_key and self.api_secret):
            return {"success": False, "message": "CoinDCX API credentials missing. Paper trading only."}
        
        payload = {
            "timestamp": int(time.time() * 1000),
            "order": {
                "side": side.lower(),  # buy or sell
                "order_type": order_type.lower(),  # limit_order or market_order
                "pair": pair,
                "price": str(price),
                "total_quantity": str(total_quantity),
                "leverage": leverage
            }
        }
        url = f"{self.BASE_URL}/exchange/v1/derivatives/futures/orders/create"
        return self._request(url, method="POST", data=payload)

    def get_wallet_balances(self) -> Dict[str, Any]:
        """Fetch authenticated CoinDCX account wallet balances."""
        if not (self.api_key and self.api_secret):
            return {"authenticated": False, "message": "API keys not configured"}

        payload = {"timestamp": int(time.time() * 1000)}
        endpoint = f"{self.BASE_URL}/exchange/v1/users/balances"
        try:
            data = self._request(endpoint, method="POST", data=payload)
            return {"authenticated": True, "data": data}
        except Exception as exc:
            return {"authenticated": False, "error": str(exc)}
