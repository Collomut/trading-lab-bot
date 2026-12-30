"""Hourly Wide Swings signals for Binance Spot Demo. Funding is public market data."""
import json
import math
import time
from datetime import datetime, timezone
from statistics import median
from urllib.parse import urlencode
from urllib.request import urlopen

import pandas as pd
from ta.volatility import AverageTrueRange

from strategies import Signal, TradeSignal

HOUR = 3_600_000
PAIRS = ("ADA/USDT", "BNB/USDT", "BTC/USDT", "DOGE/USDT",
         "ETH/USDT", "LINK/USDT", "SOL/USDT", "XRP/USDT")
FEE = .0025
ENTRY_WINDOW = 5 * 60 * 1000


def funding_history(symbol, cutoff):
    """Read public regular settlements only. Never send account credentials."""
    pair = symbol.replace("/", "")
    start = cutoff - 181 * 24 * HOUR
    rates = []
    for _ in range(5):
        query = urlencode(dict(symbol=pair, startTime=start, endTime=cutoff-1, limit=1000))
        with urlopen("https://fapi.binance.com/fapi/v1/fundingRate?" + query, timeout=6) as response:
            rows = json.load(response)
        if not isinstance(rows, list):
            raise ValueError("Invalid funding response")
        for row in rows:
            stamp = int(row["fundingTime"])
            rate = float(row["fundingRate"])
            if row["symbol"] != pair or not start <= stamp < cutoff or not math.isfinite(rate):
                raise ValueError("Invalid funding observation")
            if row.get("rateType", "Regular") == "Regular":
                if rates and stamp <= rates[-1][0]:
                    raise ValueError("Unordered funding observations")
                rates.append((stamp, rate))
        if len(rows) < 1000:
            return rates
        start = int(rows[-1]["fundingTime"]) + 1
    raise ValueError("Incomplete funding history")


def wide_market(bars):
    # The last six hourly ranges each use their own preceding 168-hour median.
    ranges = [median((bars[s][i][2]-bars[s][i][3])/bars[s][i][4] for s in PAIRS)
              for i in range(-174, 0)]
    ratios = [ranges[i]/median(ranges[i-168:i]) for i in range(168,174)]
    return sum(ratios)/6 >= 1.5


def decision(symbol, candles, rates, cutoff, wide):
    if not rates or cutoff-rates[-1][0] > 12*HOUR:
        raise ValueError("Stale funding history")
    decision_ms = cutoff-1
    eligible = [(t,r) for t,r in rates if t <= decision_ms-HOUR]
    if not eligible:
        raise ValueError("Funding history unavailable")
    stamp, rate = eligible[-1]
    prior = [r for t,r in eligible[:-1] if t >= stamp-180*24*HOUR]
    if len(prior) < 300:
        raise ValueError("Insufficient funding observations")
    rank = (sum(r < rate for r in prior)+.5*prior.count(rate))/len(prior)
    frame = pd.DataFrame([row[:5] for row in candles], columns=["time","open","high","low","close"])
    atr = float(AverageTrueRange(frame.high,frame.low,frame.close,window=14).average_true_range().iloc[-1])
    if not math.isfinite(atr) or atr <= 0:
        raise ValueError("Volatility unavailable")
    indicators = dict(strategy="wide_swings", route="wide_swings", close=candles[-1][4],
                      atr=atr, wide_market=wide, funding_rate=rate, funding_rank=rank,
                      settlement_ms=stamp, candle_ms=cutoff-HOUR)
    if decision_ms-stamp > 8*HOUR:
        reason = "Waiting for the next eligible funding settlement"
    elif rate >= 0 or rank > .20:
        reason = "Waiting for negative funding in the lowest 20% of the past 180 days"
    elif candles[-1][4] <= candles[-2][2]:
        reason = "Waiting for an hourly close above the previous high"
    elif any(candles[i][0]+HOUR-1 >= stamp+HOUR and candles[i][4] > candles[i-1][2]
             for i in range(len(candles)-9,len(candles)-1)):
        reason = "First rebound for this settlement already passed"
    else:
        return TradeSignal(Signal.BUY,symbol,1-rank,"First hourly rebound after deeply negative funding",indicators)
    return TradeSignal(Signal.HOLD,symbol,0.,reason,indicators)


class WideSwings:
    """Build a single synchronized snapshot, ranked in the same order as the paper observer."""
    def __init__(self):
        self.cutoff = None
        self.signals = {}

    def prepare(self, exchange):
        cutoff = int(time.time()*1000)//HOUR*HOUR
        if cutoff != self.cutoff:
            bars = {s:exchange.fetch_closed_ohlcv(s,"1h",300) for s in PAIRS}
            for symbol, rows in bars.items():
                if len(rows) != 300 or any(row[0] != cutoff-(300-i)*HOUR for i,row in enumerate(rows)):
                    raise ValueError(f"Missing completed Wide Swings candles for {symbol}")
            wide = wide_market(bars)
            signals = {s:decision(s,bars[s],funding_history(s,cutoff),cutoff,wide) for s in PAIRS}
            if int(time.time()*1000)//HOUR*HOUR != cutoff:
                raise ValueError("Hour changed during market check")
            self.signals = signals
            self.cutoff = cutoff
        return sorted(PAIRS,key=lambda s:-self.signals[s].confidence)


def stop_price(price, atr):
    return price-min(.04*price,2.5*atr)


def target_price(price, stop):
    loss = price*(1+FEE)-stop*(1-FEE)
    return (price*(1+FEE)+8*loss)/(1-FEE)


def record_drawdown(risk, equity):
    peak = risk._rolling_peak_equity
    if peak > 0 and 1-equity/peak >= .012 and not risk.store.read_state("wide_swings_drawdown_trim"):
        risk.store.write_state("wide_swings_drawdown_trim", True)


def exposure_budget(risk, equity, invested, wide):
    """Apply the three sizing reductions to the available spot allocation."""
    budget = min(equity*.20/3, max(0.,equity*.20-invested)/(1+2*.20*FEE))
    if wide:
        budget *= .5
    now = datetime.now(timezone.utc)
    for trade in reversed(risk.trade_history):
        if trade.route == "wide_swings" and trade.pnl is not None and trade.pnl < 0:
            if (now-datetime.fromisoformat(trade.exit_time)).total_seconds() < 12*3600:
                budget *= .5
                break
    if risk.store.read_state("wide_swings_drawdown_trim"):
        budget *= .95
    return budget
