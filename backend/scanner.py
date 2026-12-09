import time
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Any, Optional
from .delta_client import DeltaClient
from .coindcx_client import CoinDCXClient

# IST timezone: UTC+5:30
IST = timezone(timedelta(hours=5, minutes=30))

# Major Top Coins by market cap and high-volume crypto derivatives
MAJOR_COINS = {
    "BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX", "SUI",
    "LINK", "NEAR", "DOT", "MATIC", "POL", "LTC", "BCH", "SHIB", "PEPE",
    "UNI", "APT", "TRX", "TON", "ARB", "OP", "RENDER", "FET", "INJ", "TIA"
}

class ArbitrageScanner:
    """
    Arbitrage Scanner Engine based on Pushkar Raj Thakur's Delta-Neutral Funding Rate Strategy.
    Scans Delta Exchange India and CoinDCX Futures simultaneously to find high-yield, delta-neutral spreads.
    """
    def __init__(self, delta_client: Optional[DeltaClient] = None, coindcx_client: Optional[CoinDCXClient] = None):
        self.delta_client = delta_client or DeltaClient()
        self.coindcx_client = coindcx_client or CoinDCXClient()
        self.last_scan_time = 0
        self.cached_opportunities: List[Dict[str, Any]] = []

    @staticmethod
    def get_funding_countdown() -> Dict[str, Any]:
        """
        Calculate seconds and formatted time remaining until the next funding snapshot.
        Funding occurs every 8 hours on Delta Exchange at:
        - 05:30 IST (00:00 UTC)
        - 13:30 IST (08:00 UTC)
        - 21:30 IST (16:00 UTC)
        """
        now_utc = datetime.now(timezone.utc)
        now_ist = datetime.now(IST)

        # Funding hours in UTC: 0, 8, 16
        funding_hours_utc = [0, 8, 16]
        candidates = []
        for h in funding_hours_utc:
            target = now_utc.replace(hour=h, minute=0, second=0, microsecond=0)
            if target <= now_utc:
                target += timedelta(days=1)
            candidates.append(target)

        next_snapshot_utc = min(candidates)
        diff = next_snapshot_utc - now_utc
        total_seconds = int(diff.total_seconds())

        hours, remainder = divmod(total_seconds, 3600)
        minutes, seconds = divmod(remainder, 60)

        next_snapshot_ist = next_snapshot_utc.astimezone(IST)

        # Recommended entry window: 5 to 30 mins before snapshot
        is_entry_window = 300 <= total_seconds <= 1800

        return {
            "current_time_ist": now_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
            "next_funding_time_ist": next_snapshot_ist.strftime("%H:%M:%S IST"),
            "time_remaining_str": f"{hours:02d}h {minutes:02d}m {seconds:02d}s",
            "seconds_remaining": total_seconds,
            "is_entry_window": is_entry_window,
            "urgency": "high" if total_seconds < 600 else ("medium" if total_seconds < 1800 else "normal")
        }

    @staticmethod
    def normalize_base(base: str) -> str:
        """Normalize token symbols to align different exchange formats."""
        b = base.upper().strip()
        # Handle 1000x prefixes if applicable
        if b.startswith("1000") and len(b) > 4:
            b = b[4:]
        if b.startswith("1M") and len(b) > 2:
            b = b[2:]
        return b

    def scan_opportunities(self, min_spread_pct: float = 0.05) -> List[Dict[str, Any]]:
        """
        Scans all perpetual contracts across Delta Exchange India and CoinDCX,
        matches pairs, and computes net funding rate arbitrage opportunities.
        """
        delta_perps = self.delta_client.get_perpetual_futures()
        cdcx_perps = self.coindcx_client.get_perpetual_futures()

        # Map by normalized base symbol
        delta_map: Dict[str, Dict[str, Any]] = {}
        for base, item in delta_perps.items():
            norm = self.normalize_base(base)
            delta_map[norm] = item

        cdcx_map: Dict[str, Dict[str, Any]] = {}
        for base, item in cdcx_perps.items():
            norm = self.normalize_base(base)
            cdcx_map[norm] = item

        common_assets = set(delta_map.keys()).intersection(set(cdcx_map.keys()))
        opportunities: List[Dict[str, Any]] = []

        for asset in common_assets:
            d = delta_map[asset]
            c = cdcx_map[asset]

            d_fr = d["funding_rate"]
            c_fr = c["funding_rate"]
            d_fr_pct = d_fr * 100.0
            c_fr_pct = c_fr * 100.0

            # Spread = absolute difference between funding rates
            spread_8h = abs(d_fr - c_fr)
            spread_8h_pct = spread_8h * 100.0

            if spread_8h_pct < min_spread_pct:
                continue

            # Determine optimal hedging directions:
            # When funding is negative, LONGS receive payment from shorts.
            # When funding is positive, SHORTS receive payment from longs.
            # So you LONG the one with lower/more negative funding rate,
            # and SHORT the one with higher/more positive funding rate.
            if d_fr < c_fr:
                # Delta is more negative or lower:
                # Delta: LONG (receives d_fr if negative, or pays less)
                # CoinDCX: SHORT (receives c_fr if positive, or pays less)
                leg_delta = "LONG"
                leg_cdcx = "SHORT"
                action_text = f"LONG Delta + SHORT CoinDCX"
                # Expected net funding collection: (-d_fr) + (c_fr) = c_fr - d_fr = spread_8h
                net_funding_8h_pct = spread_8h_pct
            else:
                # Delta is higher/more positive:
                # Delta: SHORT (receives d_fr from longs)
                # CoinDCX: LONG (receives -c_fr if negative, or pays less)
                leg_delta = "SHORT"
                leg_cdcx = "LONG"
                action_text = f"SHORT Delta + LONG CoinDCX"
                net_funding_8h_pct = spread_8h_pct

            # Live Fee Structure from Delta Exchange and CoinDCX:
            delta_maker_pct = float(d.get("maker_fee_pct", 0.02))
            delta_taker_pct = float(d.get("taker_fee_pct", 0.05))
            cdcx_maker_pct = float(c.get("maker_fee_pct", 0.02))
            cdcx_taker_pct = float(c.get("taker_fee_pct", 0.05))

            # Live roundtrip fees (entry on both legs + exit on both legs)
            # Maker (limit order): Delta maker (0.02%) + CoinDCX maker (0.02%) = 0.04% per side -> 0.08% roundtrip
            roundtrip_maker_fee_pct = round((delta_maker_pct + cdcx_maker_pct) * 2.0, 4)
            roundtrip_taker_fee_pct = round((delta_taker_pct + cdcx_taker_pct) * 2.0, 4)
            maker_savings_pct = round(roundtrip_taker_fee_pct - roundtrip_maker_fee_pct, 4)

            # Net profit after deducting real-time roundtrip maker fees
            net_profit_1_cycle_pct = round(net_funding_8h_pct - roundtrip_maker_fee_pct, 4)

            # Daily (3 cycles) and Annual projections at 1x and 2x leverage
            daily_spread_pct = spread_8h_pct * 3.0
            annual_apr_1x = daily_spread_pct * 365.0
            daily_spread_2x = daily_spread_pct * 2.0
            annual_apr_2x = annual_apr_1x * 2.0

            # Price comparison & divergence
            d_price = d["mark_price"]
            c_price = c["mark_price"]
            price_diff_pct = (abs(d_price - c_price) / c_price * 100.0) if c_price > 0 else 0.0

            # Risk Rating & Liquidity score
            # High spread + good volume + low price divergence = 'Optimal'
            has_good_volume = (d.get("turnover_usd", 0) > 10000 or d.get("oi_usd", 0) > 10000)
            is_price_aligned = price_diff_pct < 2.5

            if is_price_aligned and has_good_volume and spread_8h_pct >= 0.20:
                safety_rating = "Excellent"
                safety_color = "emerald"
            elif is_price_aligned and spread_8h_pct >= 0.10:
                safety_rating = "Good"
                safety_color = "blue"
            elif price_diff_pct >= 4.0:
                safety_rating = "Caution (Price Divergence)"
                safety_color = "amber"
            else:
                safety_rating = "Moderate"
                safety_color = "slate"

            opportunities.append({
                "asset": asset,
                "action": action_text,
                "leg_delta": leg_delta,
                "leg_cdcx": leg_cdcx,
                "delta_symbol": d["symbol"],
                "delta_product_id": d.get("product_id"),
                "delta_fr_pct": round(d_fr_pct, 4),
                "delta_price": d_price,
                "delta_bid": d.get("best_bid", 0.0),
                "delta_ask": d.get("best_ask", 0.0),
                "delta_volume_usd": d.get("turnover_usd", 0.0),
                "cdcx_symbol": c["symbol"],
                "cdcx_market": c["market"],
                "cdcx_fr_pct": round(c_fr_pct, 4),
                "cdcx_price": c_price,
                "cdcx_volume_usd": c.get("volume_24h", 0.0),
                "spread_8h_pct": round(spread_8h_pct, 4),
                "fees": {
                    "delta_maker_pct": delta_maker_pct,
                    "delta_taker_pct": delta_taker_pct,
                    "cdcx_maker_pct": cdcx_maker_pct,
                    "cdcx_taker_pct": cdcx_taker_pct,
                    "roundtrip_maker_pct": roundtrip_maker_fee_pct,
                    "roundtrip_taker_pct": roundtrip_taker_fee_pct,
                    "maker_savings_pct": maker_savings_pct
                },
                "roundtrip_fee_pct": roundtrip_maker_fee_pct,
                "net_profit_1_cycle_pct": round(net_profit_1_cycle_pct, 4),
                "daily_return_1x_pct": round(daily_spread_pct, 2),
                "daily_return_2x_pct": round(daily_spread_2x, 2),
                "annual_apr_1x": round(annual_apr_1x, 1),
                "annual_apr_2x": round(annual_apr_2x, 1),
                "price_diff_pct": round(price_diff_pct, 2),
                "is_major": asset in MAJOR_COINS,
                "category": "Major / Bluechip" if asset in MAJOR_COINS else "Altcoin",
                "total_volume_usd": round(d.get("turnover_usd", 0.0) + c.get("volume_24h", 0.0), 2),
                "safety_rating": safety_rating,
                "safety_color": safety_color,
                "recommended_leverage": 2 if safety_rating in ("Excellent", "Good") else 1
            })

        # Sort by 8h spread descending
        opportunities.sort(key=lambda x: x["spread_8h_pct"], reverse=True)
        self.cached_opportunities = opportunities
        self.last_scan_time = time.time()
        return opportunities

    def get_summary_stats(self) -> Dict[str, Any]:
        """Summary metrics across both exchanges."""
        countdown = self.get_funding_countdown()
        opps = self.scan_opportunities(min_spread_pct=0.02)
        top_opp = opps[0] if opps else None

        avg_top10_spread = (
            sum(o["spread_8h_pct"] for o in opps[:10]) / min(10, max(1, len(opps[:10])))
        ) if opps else 0.0

        return {
            "total_pairs_tracked": len(opps),
            "top_spread_8h_pct": top_opp["spread_8h_pct"] if top_opp else 0.0,
            "top_daily_pct": top_opp["daily_return_1x_pct"] if top_opp else 0.0,
            "top_annual_apr": top_opp["annual_apr_1x"] if top_opp else 0.0,
            "top_asset": top_opp["asset"] if top_opp else "None",
            "top_action": top_opp["action"] if top_opp else "None",
            "avg_top10_spread_pct": round(avg_top10_spread, 2),
            "countdown": countdown
        }
