"""Read the independent paper observer's completed-hour results for Trial."""
import math
import os
from base64 import b64encode
from datetime import datetime, timezone

from aiohttp import ClientSession, ClientTimeout


STATUS_URL = "https://v1-profit-observer-production.up.railway.app/status"
PAPER_START_USDT = 10_000


def execution_review(raw):
    def count(n):
        if type(n) is not int or not 0 <= n <= 100000:
            raise ValueError("Invalid sample count")
        return n
    cutoff = raw["cutoff"]
    if type(cutoff) is not int or not 0 < cutoff < 4102444800000:
        raise ValueError("Invalid cutoff")
    coverage = {k:count(raw["coverage"][k]) for k in ("all_eight","expected","missing")}
    if coverage["all_eight"]+coverage["missing"] != coverage["expected"]:
        raise ValueError("Inconsistent coverage")
    cases = {}
    for name in ("ordinary","delayed","severe"):
        case = raw["cases"][name]
        row = {k:count(case[k]) for k in ("full","partial","unchanged","unresolved","unfilled","closes")}
        net = float(case["net"]) if row["closes"] else None
        if net is not None and not math.isfinite(net):
            raise ValueError("Invalid simulated net")
        cases[name] = dict(row,net=net)
    return dict(cutoff=cutoff,coverage=coverage,cases=cases)


async def read_execution_review():
    async with ClientSession(timeout=ClientTimeout(total=4)) as client:
        async with client.get("http://wide-depth-recorder.railway.internal:8794/review",
                              allow_redirects=False) as response:
            if response.status != 200 or not 0 < (response.content_length or 0) <= 8192:
                raise ValueError("Review unavailable")
            return execution_review(await response.json())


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


def funding_metrics(summary):
    closes = summary["closed"]
    net = number(summary["closed_net"])
    drawdown = number(summary["drawdown_pct"])
    worst = number(summary["worst_closed_loss"])
    if type(closes) is not int or closes < 0 or not 0 <= drawdown <= 100 or worst < 0:
        raise ValueError("Invalid funding metrics")
    metrics = {"closes": closes, "closed_net": net, "drawdown_pct": drawdown, "worst_closed_loss": worst}
    if "wins" not in summary:
        return metrics
    wins, losses = summary["wins"], summary["losses"]
    gross_wins, gross_losses = number(summary["gross_wins"]), number(summary["gross_losses"])
    fees = number(summary["closed_costs"]) if "closed_costs" in summary else None
    if (type(wins) is not int or type(losses) is not int or min(wins, losses) < 0 or wins+losses > closes
            or min(gross_wins, gross_losses) < 0 or (fees is not None and fees < 0)
            or not math.isclose(gross_wins-gross_losses, net, abs_tol=1e-6)):
        raise ValueError("Funding trade metrics do not reconcile")
    return {**metrics, "wins": wins, "losses": losses, "gross_wins": gross_wins, "gross_losses": gross_losses,
            "closed_costs": fees, "win_rate_pct": 100*wins/closes if closes else None,
            "average_trade": net/closes if closes else None,
            "profit_factor": gross_wins/gross_losses if gross_losses else None}


def matched_history(raw, start, end, strategy, reference):
    if not isinstance(raw, list) or len(raw) > 720:
        raise ValueError("Invalid matched paper history")
    first, last = (int(t.timestamp()*1000) for t in (start, end))
    previous = first-1
    for point in raw:
        if not isinstance(point, list) or len(point) != 5:
            raise ValueError("Invalid paper history point")
        stamp, half_value, half_drop, original_value, original_drop = point
        if (type(stamp) is not int or not first <= stamp <= last or stamp <= previous
                or min(number(half_value), number(original_value)) < 0
                or not 0 <= number(half_drop) <= 100 or not 0 <= number(original_drop) <= 100):
            raise ValueError("Invalid paper history point")
        previous = stamp
    if raw and (raw[0] != [first,PAPER_START_USDT,0,PAPER_START_USDT,0]
                or (raw[-1][0] == last and
                    (not math.isclose(raw[-1][1], strategy["balance"], abs_tol=1e-6)
                     or not math.isclose(raw[-1][3], reference["balance"], abs_tol=1e-6)))):
        raise ValueError("Matched paper chart and balances do not reconcile")
    return raw


def funding_matched(status, now, key="funding_cooldown", roles=("half_size", "original")):
    book = status.get(key)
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
    account_roles = tuple(zip(("strategy", "reference"), roles))
    for account, role in account_roles:
        summary = book["standard"][account]
        stats = funding_statement({**summary, "start_balance": PAPER_START_USDT,
                                   "balance": summary["equity"], "fee_rate": fee}, summary["closed"])
        metrics = funding_metrics(summary)
        drawdown, worst = metrics["drawdown_pct"], metrics["worst_closed_loss"]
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
        pair[role] = {**stats, **metrics}
    history = matched_history(book["standard"].get("history", []), start, end, *(pair[role] for role in roles))
    scenarios = {name: {role: funding_metrics(book[name][account]) for account,role in account_roles}
                 for name in ("standard", "stress", "delayed", "severe") if name in book}
    return {**window, **pair, "state": state, "sample_hours": book["sample_hours"], "fee_rate": fee,
            "history": history, "scenarios": scenarios}


def active_funding_pair(wide, lineup):
    if wide is None:
        return None
    selected = lineup.get("selection") == "operator"
    promoted = lineup.get("lead") == "wide_swing" and (selected or lineup.get("state") == "promoted")
    labels = {"wide_swing": "Wide Swings", "half_size": "Half-size"}
    lead, comparison = ("wide_swing", "half_size") if promoted else ("half_size", "wide_swing")
    history = wide["history"] if promoted else [[t,h,hd,w,wd] for t,w,wd,h,hd in wide["history"]]
    scenarios = {name: {"lead": stats[lead], "comparison": stats[comparison]}
                 for name,stats in wide["scenarios"].items()}
    promotion = lineup.get("promotion") or {}
    window = {key: wide[key] for key in ("start","end","delayed","sample_hours","fee_rate","state")}
    return {**window, "lead": wide[lead], "comparison": wide[comparison],
            "lead_name": labels[lead], "comparison_name": labels[comparison],
            "history": history, "scenarios": scenarios,
            "review": lineup.get("state", "waiting_for_trades"), "selected": selected,
            "min_closed": lineup.get("min_closed", 3),
            "promoted_at": promotion.get("completed_through") if promoted else None}


def funding_rebound(status, now):
    book = status["research_trials"]
    window = paper_window(status, book, now)
    metrics = book["funding_rebound"]["25"]
    history = funding_statement(metrics["account"], metrics["trades"])
    try:
        wide_swing = funding_matched(status, now, "funding_wide_swing", ("wide_swing", "half_size"))
    except (KeyError, TypeError, ValueError):
        wide_swing = None
    try:
        entry_trim = funding_matched(status, now, "funding_wide_entry_trim", ("trimmed", "wide_swing"))
    except (KeyError, TypeError, ValueError):
        entry_trim = None
    if entry_trim is not None:
        entry_trim.pop("history")
    try:
        market_risk = funding_matched(status, now, "funding_wide_market_risk", ("market_risk", "trimmed"))
    except (KeyError, TypeError, ValueError):
        market_risk = None
    if market_risk is not None:
        market_risk.pop("history")
    try:
        guard = funding_matched(status, now, "delay_guard", ("guard", "wide_swing"))
        if guard is not None:
            guard.pop("history")
    except (KeyError, TypeError, ValueError):
        guard = None
    try:
        main = funding_matched(status, now, "main_paper", ("lead", "comparison"))
        if main is not None:
            if wide_swing is None or main["start"] != wide_swing["start"] or main["lead"] != wide_swing["wide_swing"]:
                raise ValueError("Main paper account differs from Wide Swings")
            main.update(lead_name="Wide Swings", comparison_name="Trial replay", selected=True)
    except (KeyError, TypeError, ValueError):
        main = None
    return {**window, **history, "matched": funding_matched(status, now), "wide_swing": wide_swing,
            "main": main, "delay_guard": guard,
            "active": active_funding_pair(wide_swing, status.get("funding_lineup", {})),
            "entry_trim": entry_trim, "market_risk": market_risk}


async def read_comparison(view=comparison):
    password = os.environ.get("FUTURES_PAPER_READ_PASSWORD")
    if not password:
        raise ValueError("Paper connection unavailable")
    token = b64encode(f"paper:{password}".encode()).decode("ascii")
    async with ClientSession(timeout=ClientTimeout(total=6)) as client:
        execution = view is funding_rebound
        async with client.get(STATUS_URL + ("?execution=1" if execution else ""), headers={"Authorization": f"Basic {token}"},
                              allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError("Paper observer unavailable")
            status = await response.json()
            result = view(status, datetime.now(timezone.utc))
            if execution:
                result["_execution"] = status.get("execution_inputs")
            return result
