"""Read-only hourly paper accounts. No order client, DB writes or live controls."""
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from math import isclose

import numpy as np

from demo_replay import H, INITIAL, NAMES, iso, ms
from futures_paper_view import funding_metrics


@dataclass(frozen=True)
class Costs:
    fee: float
    friction: float
    stop_slip: float
    minutes: int
    miss: float
    partial: float
    half_spread: float


CASES = {
    "standard": Costs(.0025, .0005, .001, 1, .25, .10, .0003),
    "stress": Costs(.005, .0018, .005, 4, .50, .20, .0008),
    "delayed": Costs(.005, .0035, .009, 5, .60, .25, .001),
}


def fill(tape, i, j, costs):
    """Use only after reserving all orders. Same draw for a symbol/hour across accounts."""
    opening, _, low, _ = tape.bars[i, j]
    if low >= opening * (1-costs.half_spread):
        return 0.
    u = np.random.default_rng([1729, int(tape.start//H+i), int(j)]).random()
    if u < costs.miss:
        return 0.
    return .25 if u < costs.miss+costs.partial else 1.


def terms(tape, i, j, role, costs, drift):
    atr, swing, _, _, route, _ = tape.signals[i, j]
    route = 4 if role == 0 else int(route)
    price = float(tape.bars[i, j, 0]*(1+costs.friction))
    if abs(price/tape.prices[2499+i, j]-1)*10000 > drift:
        return None, "Price moved too far"
    stop = max(.96*price, price-2.5*atr if role == 0 else swing)
    if not 0 < stop < price or atr <= 0 or (role and route not in (1, 2, 3)):
        return None, "Invalid protection or route"
    target = ((price*1.0025+8*(price*1.0025-stop*.9975))/.9975 if role == 0
              else price+2*atr if route == 2 else float("inf"))
    return (price, float(stop), float(target), route), None


def exit_quote(tape, i, j, start, order, costs, at_open):
    """Opening decisions precede new orders. Entry-bar highs cannot earn a target."""
    _, stop, target, route = order
    opening, high, low, _ = tape.bars[i, j]
    if at_open:
        if opening <= stop:
            return opening*(1-costs.stop_slip)
        if opening >= target:
            return target
        if (i-start >= 48 if route == 4 else int(tape.signals[i, j, 5]) & route):
            return opening
    elif low <= stop:
        return stop*(1-costs.stop_slip)
    elif i > start and high >= target:
        return target
    return None


def isolated(tape, i, j, role, drift):
    """One hypothetical $100 offer, outside all portfolios. Never feeds decisions."""
    costs = CASES["standard"]
    if not 0 <= i < tape.n or tape.signals[i, j, role+2] <= 0:
        return {"state": "No matching signal"}
    order, error = terms(tape, i, j, role, costs, drift)
    if error:
        return {"state": error}
    fraction = fill(tape, i, j, costs)
    if not fraction:
        return {"state": "No modeled fill"}
    amount = 100*fraction
    for k in range(i, tape.n):
        for at_open in ((False,) if k == i else (True, False)):
            px = exit_quote(tape, k, j, i, order, costs, at_open)
            if px is not None:
                net = amount*(px/order[0]*(1-costs.friction)*(1-costs.fee)-1-costs.fee)
                return dict(state="Closed", filled=amount, net=float(net),
                            closed=iso(tape.start+(k+int(not at_open))*H))
    return dict(state="Still open", filled=amount)


def simulate(tape, evidence, config, role, costs, independent):
    risk = config.risk
    wide = role == 0
    ceiling = .95 if independent else config.max_pairwise_correlation
    value = peak = day_start = cash = INITIAL
    last_loss, day, day_net, drop = -100, None, 0., 0.
    halted = False
    live, streak, trades, skips, curve = {}, Counter(), [], [], []
    submitted = partial = 0
    fee = costs.fee
    sell_factor = (1-costs.friction)*(1-fee)

    def equity(marks):
        return float(cash+sum(p["qty"]*marks[j]*sell_factor for j, p in live.items()))

    def mark(amount):
        nonlocal peak, drop, halted
        peak = max(peak, amount)
        drop = max(drop, 1-amount/peak)
        halted |= drop >= risk.max_rolling_drawdown_pct/100
        return 100*(1-amount/peak)

    def exits(at_open):
        nonlocal cash, day_net, last_loss, halted
        sold = set()
        for j, pos in list(live.items()):
            px = exit_quote(tape, i, j, pos["start"], pos["order"], costs, at_open)
            if px is None:
                continue
            gross = float(pos["qty"]*px*(1-costs.friction))
            net = gross*(1-fee)-pos["cost"]
            cash += gross*(1-fee)
            day_net += net
            halted |= day_net <= -day_start*risk.max_daily_loss_pct/100
            route = pos["order"][3]
            streak[route] = streak[route]+1 if net < 0 else 0
            end = i+int(not at_open)
            if net < 0:
                last_loss = end
            trades.append(dict(symbol=tape.symbols[j], opened=iso(tape.start+pos["start"]*H),
                               closed=iso(tape.start+end*H), net=net,
                               fees=fee*(gross+pos["cost"]/(1+fee))))
            sold.add(j)
            del live[j]
        return sold

    for i, bar in enumerate(tape.bars):
        now = tape.start+i*H
        opening, _, _, closing = bar.T
        value = equity(opening)
        if now//(24*H) != day:
            day, day_start, day_net = now//(24*H), value, 0.
        mark(value)
        just_closed = exits(True)
        value = equity(opening)
        mark(value)
        pause, manual, reserve = evidence.context(now+costs.minutes*60000)
        if independent:
            manual, reserve = {}, 0.
        held = set(manual) | {tape.symbols[j] for j in live}
        invested = reserve*value+sum(p["qty"]*opening[j] for j, p in live.items())
        available = cash-reserve*value
        pending = []
        scores = tape.signals[i, :, role+2]
        for index in np.argsort(-scores, kind="stable"):
            j = int(index)
            if scores[j] <= 0:
                break
            name = tape.symbols[j]
            order, reason = terms(tape, i, j, role, costs, config.max_signal_fill_divergence_bps)
            if halted or pause or value <= day_start*(1-risk.max_daily_loss_pct/100):
                reason = "Safety or entry pause"
            elif wide and costs.minutes > 5:
                reason = "Entry window expired"
            elif order and streak[order[3]] >= min(3 if wide else 5, risk.max_consecutive_losses):
                reason = "Loss limit reached"
            elif name in held or j in just_closed:
                reason = "Already held or just closed"
            elif len(held) >= min(3, risk.max_open_positions):
                reason = "All slots occupied"
            elif not reason:
                lookback = min(2500, max(60, config.strategy.lookback_candles)) if wide else 2500
                reason = tape.related(i, j, held, ceiling, lookback)
            if not reason:
                price, stop, _, route = order
                risk_rate = min(risk.max_risk_per_trade/100, .002 if route == 2 else .01)
                stop_cost = price*(1+fee)-stop*sell_factor*(1-costs.stop_slip)
                budget = min(value*risk.position_size_pct/100, available/(1+fee),
                             min(value, available)*risk_rate*price/stop_cost)
                if wide:
                    budget = min(budget, value*.20/3, (.20*value-invested)/(1+fee))
                    budget *= (.5 if tape.wide[i] else 1.)*(.5 if i-last_loss < 12 else 1.)
                    budget *= .95 if drop >= .012 else 1.
                if budget < 10:
                    reason = "Exposure or order minimum"
            if reason:
                skips.append((i, j, role, reason))
                continue
            pending.append((j, order, float(budget)))
            held.add(name)
            invested += budget*(1+fee)
            available -= budget*(1+fee)
        for j, order, budget in pending:
            submitted += 1
            part = fill(tape, i, j, costs)
            if not part:
                skips.append((i, j, role, "No modeled fill"))
                continue
            partial += int(part < 1)
            paid = budget*part*(1+fee)
            cash -= paid
            live[j] = dict(start=i, order=order, qty=budget*part/order[0], cost=paid)
        if cash < -1e-7 or len(live) > min(3, risk.max_open_positions):
            raise ValueError("Paper allocation mismatch")
        exits(False)
        value = equity(closing)
        curve.append((value, mark(value)))

    positions = [dict(symbol=tape.symbols[j], opened=iso(tape.start+p["start"]*H),
                      units=p["qty"], entry_price=p["order"][0], mark_price=float(closing[j]),
                      open_net=float(p["qty"]*closing[j]*sell_factor-p["cost"]))
                 for j, p in live.items()]
    floating = sum(p["open_net"] for p in positions)
    net = [v["net"] for v in trades]
    if not isclose(value, INITIAL+sum(net)+floating, abs_tol=1e-6, rel_tol=0):
        raise ValueError("Paper balance mismatch")
    metrics = funding_metrics(dict(closed=len(net), closed_net=sum(net), drawdown_pct=100*drop,
        worst_closed_loss=-min([0.]+net), wins=sum(x>0 for x in net), losses=sum(x<0 for x in net),
        gross_wins=sum(max(0.,x) for x in net), gross_losses=-sum(min(0.,x) for x in net),
        closed_costs=sum(v["fees"] for v in trades)))
    return dict(**metrics, balance=value, open_net=floating, open_count=len(live), submitted=submitted,
                partial=partial, open_positions=positions, closed_trades=trades[::-1][:50]), curve, skips


def build_lab(tape, evidence, config, demo, modeled):
    """Build synchronized, independent portfolios from the same immutable inputs."""
    if (np.any(tape.bars[:,:,1] < tape.bars[:,:,[0,3]].max(axis=2)) or
            np.any(tape.bars[:,:,2] > tape.bars[:,:,[0,3]].min(axis=2))):
        raise ValueError("Invalid candle range")
    if list(tape.symbols) != [s+"/USDT" for s in ("ADA","BNB","BTC","DOGE","ETH","LINK","SOL","XRP")]:
        raise ValueError("Unexpected symbol order")
    lab = {}
    skipped = []

    @lru_cache(maxsize=None)
    def estimate(i, j, role):
        return isolated(tape, i, j, role, config.max_signal_fill_divergence_bps)

    def add(source, i, j, role, reason):
        skipped.append(dict(source=source, at=iso(tape.start+i*H), symbol=tape.symbols[j],
                            strategy=NAMES[role], reason=reason, outcome=estimate(i, j, role)))

    for label in ("control", "experiment"):
        pair = {k:demo[k] for k in ("start","end","sample_hours","state","selected","delayed",
                                   "lead_name","comparison_name","fee_rate")}
        pair["scenarios"] = {}
        for scenario, costs in CASES.items():
            runs = [simulate(tape, evidence, config, role, costs, label=="experiment") for role in (0,1)]
            metrics = {}
            for key, (book, _, misses) in zip(("lead","comparison"), runs):
                metrics[key] = {k:v for k,v in book.items() if k not in ("open_positions","closed_trades")}
                if scenario == "standard":
                    pair[key] = book
                    for row in misses:
                        add(label, *row)
            pair["scenarios"][scenario] = metrics
            if scenario == "standard":
                pair["history"] = [[tape.start, INITIAL, 0., INITIAL, 0.]] + [
                    [tape.start+(i+1)*H, *a, *b] for i,(a,b) in enumerate(zip(runs[0][1], runs[1][1]))]
        lab[label] = pair

    for row in modeled:
        if row["reason"] in ("Unverified fill", "Awaiting confirmation"):
            continue
        add("modeled", (ms(row["at"])-tape.start)//H, tape.symbols.index(row["symbol"]),
            NAMES.index(row["strategy"]), row["reason"])

    # Only completed recorded decisions can have a modeled alternative.
    for key, (signal, stamp, reason) in evidence.checks.items():
        when, symbol = key
        if symbol not in tape.symbols or when not in evidence.routes:
            continue
        if signal == "BUY":
            cause, fraction, _ = evidence.result(key)
            if fraction or cause in ("Unverified fill", "Awaiting confirmation"):
                continue
        elif "five-minute entry window" in str(reason):
            cause = "Entry window expired"
        else:
            continue
        if (when-tape.start)%H == 0:
            add("recorded", (when-tape.start)//H, tape.symbols.index(symbol), evidence.routes[when], cause)
    lab["missed"] = sorted(skipped, key=lambda row:row["at"], reverse=True)
    lab["correlation"] = config.max_pairwise_correlation
    return lab
