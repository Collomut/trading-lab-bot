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


def comparison(status, now):
    if status.get("mode") != "paper" or status.get("state") != "ready":
        raise ValueError("Paper feed unavailable")
    book = status["futures_trend"]
    if book.get("state") != "ready":
        raise ValueError("Futures data pending")
    start = datetime.fromisoformat(book["started_at"])
    end = datetime.fromisoformat(status["completed_before"])
    if (start.utcoffset() is None or end.utcoffset() is None or not start < end <= now
            or (end-start).total_seconds() != book["sample_hours"] * 3600):
        raise ValueError("Invalid paper window")
    futures = portfolio(book["base"], "net_usdt")
    futures["closed_net"] = number(book["base"]["realized_usdt"])
    return {"start": start.isoformat(), "end": end.isoformat(),
            "delayed": (now-end).total_seconds() > 5400,
            "futures": futures,
            "spot_replay": portfolio(book["v1"]["25"], "net_pct", PAPER_START_USDT / 100)}


async def read_comparison():
    password = os.environ.get("FUTURES_PAPER_READ_PASSWORD")
    if not password:
        raise ValueError("Paper connection unavailable")
    token = b64encode(f"paper:{password}".encode()).decode("ascii")
    async with ClientSession(timeout=ClientTimeout(total=6)) as client:
        async with client.get(STATUS_URL, headers={"Authorization": f"Basic {token}"},
                              allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError("Paper observer unavailable")
            return comparison(await response.json(), datetime.now(timezone.utc))
