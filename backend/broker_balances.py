from typing import Any, Dict, List


def normalize_balances(raw: Any) -> Dict[str, Any]:
    result = raw
    if isinstance(result, dict):
        result = result.get("result", result.get("data", result))
    if isinstance(result, dict):
        result = result.get("wallets", result.get("balances", result))
    items = result if isinstance(result, list) else ([result] if isinstance(result, dict) else [])

    normalized_items: List[Dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        asset = (
            item.get("asset")
            or item.get("asset_symbol")
            or item.get("currency")
            or item.get("currency_short_name")
            or item.get("symbol")
            or item.get("coin")
            or ""
        )
        available_value = next(
            (item[key] for key in ("available_balance", "available", "free", "balance") if item.get(key) is not None),
            None
        )
        total_value = next(
            (item[key] for key in ("total_balance", "total", "wallet_balance", "balance") if item.get(key) is not None),
            available_value
        )
        try:
            total = float(total_value) if total_value is not None else None
            available = float(available_value) if available_value is not None else total
            if "balance" in item and "total_balance" not in item and "total" not in item:
                total += float(item.get("locked_balance") or 0)
        except (TypeError, ValueError):
            total = None
            available = None

        normalized_items.append({
            "asset": str(asset).upper(),
            "available": available,
            "total": total
        })

    primary = next(
        (item for asset in ("INR", "USDT", "USD") for item in normalized_items if item["asset"] == asset and item["available"] is not None),
        next((item for item in normalized_items if item["available"] is not None), None)
    )
    return {
        "available": primary["available"] if primary else None,
        "total": primary["total"] if primary else None,
        "currency": primary["asset"] if primary else "",
        "items": normalized_items
    }
