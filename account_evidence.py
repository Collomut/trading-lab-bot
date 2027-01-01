"""Read-only attribution of settled sales and recent Demo buy intents."""
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from statistics import median


def origin(trade):
    # A generic exit strategy (e.g. risk_managed) does not identify the entry.
    route = str(trade.get("route") or "").strip().lower()
    if route == "manual_operator":
        return "Manual"
    if route == "wide_swings":
        return "Wide Swings"
    if route in {"macro_donchian_ema72", "macro_trend_pullback", "downtrend_rsi_recovery_testnet"}:
        return "Trial"
    return "Other / unknown"


def attribution(rows):
    groups = {}
    for source in ("Wide Swings", "Trial", "Manual", "Other / unknown"):
        values = [row["net_pnl"] for row in rows if row["origin"] == source]
        positive = [v for v in values if v > 0]
        negative = [v for v in values if v < 0]
        groups[source] = {
            "closes": len(values), "wins": len(positive), "losses": len(negative),
            "net": round(sum(values), 2) if values else None,
            "average_win": round(sum(positive) / len(positive), 2) if positive else None,
            "average_loss": round(sum(negative) / len(negative), 2) if negative else None,
            "profit_factor": round(sum(positive) / -sum(negative), 2) if negative else None,
        }
    return groups


def recent_buys(store, now):
    """Each intent counts once, even if the exchange saw several quotes."""
    start = now - timedelta(days=7)
    cancel_waits = []
    result_books = 0
    result = {key: 0 for key in ("attempts", "full", "partial", "canceled", "rejected",
                                  "expired", "unresolved", "manual", "unknown_source")}
    try:
        orders = store.list_order_intents(10000)
        if len(orders) >= 10000:
            return None  # The rolling window may be truncated.
        for item in orders:
            if str(item["side"]).upper() != "BUY":
                continue
            stamp = datetime.fromisoformat(item["created_at"])
            if stamp.tzinfo is None:
                return None
            if not start <= stamp <= now:
                continue
            request = item.get("request_json")
            source = request.get("source") if isinstance(request, dict) else None
            if source != "bot":
                result["manual" if source == "manual" else "unknown_source"] += 1
                continue
            result["attempts"] += 1
            response = item.get("response_json")
            samples = response.get("demo_quotes_v1") if isinstance(response, dict) else None
            if isinstance(samples, list):
                has_book = False
                for sample in samples:
                    if not isinstance(sample, dict):
                        continue
                    has_book |= all(k in sample for k in ("bid","ask","bid_size","ask_size"))
                    ack, cancel = sample.get("returned_ms"), sample.get("cancel_requested_ms")
                    if type(ack) is int and type(cancel) is int and 0 <= cancel - ack < 3600000:
                        cancel_waits.append(cancel - ack)
                result_books += int(has_book)
            state = item.get("state")
            kind = "unresolved"
            try:
                filled = Decimal(str(item.get("filled")))
                if item.get("applied") in (True, 1) and filled.is_finite() and filled >= 0:
                    if filled > 0 and state in ("FILLED", "PARTIAL_CLOSED"):
                        kind = "full" if state == "FILLED" else "partial"
                    elif filled == 0 and state in ("CANCELED", "REJECTED", "EXPIRED"):
                        kind = state.lower()
            except InvalidOperation:
                pass
            result[kind] += 1
    except Exception:
        # Failure of supplemental execution data must never wipe out financial history.
        return None
    return dict(result, start=start.isoformat(), end=now.isoformat(), with_quotes=result_books,
                cancel_samples=len(cancel_waits),
                median_cancel_wait_ms=median(cancel_waits) if cancel_waits else None)
