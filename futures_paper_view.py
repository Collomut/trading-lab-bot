"""Read the independent paper observer's completed-hour results for Trial."""
import math
import os
from base64 import b64encode
from datetime import datetime, timezone

from aiohttp import ClientSession, ClientTimeout


STATUS_URL = "https://v1-profit-observer-production.up.railway.app/status"
PAPER_START_USDT = 10_000


def number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("Missing paper amount")
    return value


def portfolio(metrics, key, multiplier=1):
    net = number(metrics[key]) * multiplier
    closes = metrics["trades"]
    if type(closes) is not int or closes < 0:
        raise ValueError("Invalid close count")
    return {"balance": PAPER_START_USDT + net, "net": net, "closes": closes}


def paper_window(status, book, now, *, pending=False):
    if status.get("mode") != "paper" or status.get("state") != "ready":
        raise ValueError("Paper feed unavailable")
    start = datetime.fromisoformat(book["started_at"])
    end = datetime.fromisoformat(status["completed_before"])
    hours = book["sample_hours"]
    if (start.utcoffset() is None or end.utcoffset() is None or end > now
            or type(hours) is not int or hours < 0
            or (pending and (hours != 0 or end > start))
            or (not pending and (end <= start or (end-start).total_seconds() != hours * 3600))):
        raise ValueError("Invalid paper window")
    return {"start": start.isoformat(), "end": end.isoformat(),
            "delayed": (now-end).total_seconds() > 5400}


def comparison(status, now):
    book = status["futures_trend"]
    if book.get("state") != "ready":
        raise ValueError("Futures data pending")
    window = paper_window(status, book, now)
    futures = portfolio(book["base"], "net_usdt")
    futures["closed_net"] = number(book["base"]["realized_usdt"])
    return {**window, "futures": futures,
            "spot_replay": portfolio(book["v1"]["25"], "net_pct", PAPER_START_USDT / 100)}


def funding_statement(account, closes):
    start_balance = number(account["start_balance"])
    balance = number(account["balance"])
    closed_net = number(account["closed_net"])
    open_net = number(account["open_net"])
    open_positions = [
        {"symbol": str(row["symbol"]), "opened": row["opened"], "units": number(row["units"]),
         "entry_price": number(row["entry_price"]), "mark_price": number(row["mark_price"]),
         "open_net": number(row["open_net"])}
        for row in account["open_positions"]
    ]
    closed_trades = [
        {"symbol": str(row["symbol"]), "closed": row["closed"],
         "fees": number(row["fees"]), "net": number(row["net"])}
        for row in account["closed_trades"]
    ]
    if (type(closes) is not int or closes < 0 or len(closed_trades) != min(closes, 50)
            or not math.isclose(balance-start_balance, closed_net+open_net, abs_tol=1e-6)
            or not math.isclose(sum(row["open_net"] for row in open_positions), open_net, abs_tol=1e-6)
            or (closes <= 50 and not math.isclose(sum(row["net"] for row in closed_trades), closed_net, abs_tol=1e-6))):
        raise ValueError("Funding Rebound account figures do not reconcile")
    return {"start_balance": start_balance, "balance": balance, "closed_net": closed_net,
            "open_net": open_net, "fee_rate": number(account["fee_rate"]), "closes": closes,
            "open_positions": open_positions, "closed_trades": closed_trades}


def funding_matched(status, now):
    book = status.get("funding_cooldown")
    if book is None or "sample_hours" not in book:
        return None
    state = book["state"]
    if state not in ("ready", "waiting_for_first_hour"):
        raise ValueError("Matched Funding Rebound data unavailable")
    pending = state == "waiting_for_first_hour"
    window = paper_window(status, book, now, pending=pending)
    start = datetime.fromisoformat(window["start"])
    end = datetime.fromisoformat(window["end"])
    fee = number(book["fee_rate"])
    if not 0 <= fee < 1:
        raise ValueError("Invalid matched paper fee")

    pair = {}
    for key, role in (("strategy", "half_size"), ("reference", "original")):
        summary = book["standard"][key]
        stats = funding_statement({**summary, "start_balance": PAPER_START_USDT,
                                   "balance": summary["equity"], "fee_rate": fee}, summary["closed"])
        drawdown = number(summary["drawdown_pct"])
        worst = number(summary["worst_closed_loss"])
        visible_worst = max((max(0., -t["net"]) for t in stats["closed_trades"]), default=0.)
        if (not 0 <= drawdown <= 100 or worst < 0
                or worst < visible_worst
                or (stats["closes"] <= 50 and not math.isclose(worst, visible_worst, abs_tol=1e-6))
                or summary["open_count"] != len(stats["open_positions"])
                or any(t["fees"] < 0 or not start <= datetime.fromisoformat(t["closed"]) <= end
                       for t in stats["closed_trades"])
                or any(min(p["units"], p["entry_price"], p["mark_price"]) <= 0
                       or not start <= datetime.fromisoformat(p["opened"]) < end
                       for p in stats["open_positions"])
                or (pending and (stats["closes"] or stats["open_positions"] or drawdown or worst))):
            raise ValueError("Invalid matched Funding Rebound figures")
        pair[role] = {**stats, "drawdown_pct": drawdown, "worst_closed_loss": worst}
    return {**window, **pair, "state": state, "sample_hours": book["sample_hours"], "fee_rate": fee}


def funding_rebound(status, now):
    book = status["research_trials"]
    window = paper_window(status, book, now)
    metrics = book["funding_rebound"]["25"]
    history = funding_statement(metrics["account"], metrics["trades"])
    return {**window, **history, "matched": funding_matched(status, now)}


async def read_comparison(view=comparison):
    password = os.environ.get("FUTURES_PAPER_READ_PASSWORD")
    if not password:
        raise ValueError("Paper connection unavailable")
    token = b64encode(f"paper:{password}".encode()).decode("ascii")
    async with ClientSession(timeout=ClientTimeout(total=6)) as client:
        async with client.get(STATUS_URL, headers={"Authorization": f"Basic {token}"},
                              allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError("Paper observer unavailable")
            return view(await response.json(), datetime.now(timezone.utc))
