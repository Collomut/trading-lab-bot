"""Read-only hour-by-hour model. No exchange client, secret or order submission."""
from collections import Counter
from datetime import datetime, timezone
from math import isfinite
import numpy as np

from futures_paper_view import funding_metrics

H = 3_600_000
INITIAL = 10_000.
SCENARIOS = {"standard": (.0025, 0, 0.), "stress": (.005, 1, .0025),
             "delayed": (.0075, 2, .009), "severe": (.0125, 3, .015)}
NAMES = ("Wide Swings", "Trial")
ACK = ("manual_halt_review_acknowledged", "protective_stop_review_acknowledged",
       "rolling_drawdown_halt_review_acknowledged", "emergency_stop_review_acknowledged",
       "consecutive_loss_halt_review_acknowledged")


def ms(value):
    t = datetime.fromisoformat(value)
    if t.utcoffset() is None:
        raise ValueError("Naive execution time")
    return int(t.timestamp()*1000)


def iso(t):
    return datetime.fromtimestamp(t/1000, timezone.utc).isoformat()


def block_reason(raw):
    # Never return raw exchange errors or identifiers to the browser.
    for word, label in (
        ("correlat", "Correlation limit"), ("halt", "Safety pause"),
        ("pause", "Entries paused"), ("position", "Position limit"),
        ("spread", "Spread too wide"), ("depth", "Insufficient liquidity"),
        ("window", "Entry window expired"), ("stop", "Stop protection"),
        ("balance", "Balance limit"), ("drift", "Price moved too far"),
        ("moved", "Price moved too far"), ("minimum", "Below order minimum"),
        ("risk", "Risk limit"), ("exposure", "Exposure limit")):
        if word in str(raw).lower():
            return label
    return "Demo blocked entry"


def read_evidence(store, start):
    events = store.list_events(2000, event_types=("risk_halt", *ACK, "bot_entry_blocked",
                                                  "mode_changed", "account_value_snapshot"))
    if hasattr(type(store), "execution_checks"):
        checks = store.execution_checks(iso(start))
    else:
        checks = store.list_events(2000, event_type="market_check")
    return checks, events, store.list_order_intents(10000), store.list_trades(20000)


class Evidence:
    def __init__(self, records, start, end):
        checks, events, orders, trades = records
        self.controls, self.manual, self.funds = [], [], []
        self.checks, self.blocks, self.orders = {}, {}, {}
        self.check_roles = {}
        self.routes, self.exits, self.verified = {}, {}, {}
        self.start, self.end = start, end
        for row in sorted(events, key=lambda e: e["created_at"]):
            t = ms(row["created_at"])
            if t >= end:
                continue
            event, d = row["event_type"], row["details"]
            if event == "bot_entry_blocked":
                self.blocks[t//H*H, d.get("symbol")] = block_reason(d.get("reason"))
            elif event == "account_value_snapshot":
                equity = float(d.get("tracked_value") or 0)
                if equity > 0:
                    self.funds.append((t, equity))
            elif event in ACK or event == "risk_halt":
                self.controls.append((t, "halt", event == "risk_halt"))
            elif event == "mode_changed" and d.get("mode"):
                self.controls.append((t, "mode", d["mode"] != "ACTIVE"))
        for row in sorted(checks, key=lambda e: e["created_at"]):
            d = row["details"]
            stamp = ms(row["created_at"])
            bar = int(d.get("candle_timestamp") or 0)+H
            if not start <= bar < end or stamp >= end:
                continue
            sym = d["symbol"]
            wide = (d.get("indicators") or {}).get("strategy") == "wide_swings"
            self.routes[bar] = int(not wide)
            self.check_roles.setdefault((bar, sym), int(not wide))
            self.checks.setdefault((bar, sym), (d.get("signal"), stamp, d.get("reason", "")))
        for o in orders:
            t = ms(o["created_at"])
            if not start <= t < end or o["side"].upper() != "BUY":
                continue
            if (o.get("request_json") or {}).get("source") != "bot":
                continue
            key = (t//H*H, o["symbol"])
            if key not in self.orders or float(o.get("filled") or 0) > 0:
                self.orders[key] = o
        for t in trades:
            if (t.get("action") == "SELL" and t.get("route") != "manual_operator"
                    and t.get("accounting_complete") is True and t.get("entry_time")
                    and t.get("timestamp") and t.get("price") and t.get("amount")):
                key = ms(t["entry_time"])//H*H, t["symbol"]
                order = self.orders.get(key)
                if (order and abs(float(order["filled"])-float(t["amount"])) < 1e-9
                        and ms(t["timestamp"]) < end and 0 < float(t["price"]) < float("inf")):
                    self.exits[key] = (ms(t["timestamp"]), float(t["price"]),
                                       "manual" in str(t.get("reason", "")).lower())
                    if t.get("pnl") is not None and isfinite(float(t["pnl"])):
                        self.verified[key] = float(t["pnl"])
            if t.get("action") != "BUY" or (t.get("indicators") or {}).get("route") != "manual_operator":
                continue
            opened, sym = ms(t["timestamp"]), t["symbol"]
            closes = [ms(s["timestamp"]) for s in trades if s.get("action") == "SELL"
                      and s.get("route") == "manual_operator" and s.get("symbol") == sym
                      and s.get("entry_time") and abs(ms(s["entry_time"])-opened)<60000]
            self.manual.append((opened, max(closes, default=end), sym, float(t["cost"])))
        if not self.checks:
            raise ValueError("No matching Demo coverage")

    def context(self, t):
        state = {}
        for ts, action, val in self.controls:
            if ts > t:
                break
            state[action] = val
        positions = {sym: cost for a,b,sym,cost in self.manual if a <= t < b}
        equity = next((v for ts,v in reversed(self.funds) if ts <= t), None)
        reserved = sum(positions.values()) / equity if equity else float(bool(positions))
        return any(state.values()), positions, reserved

    def result(self, key):
        if key in self.blocks:
            return self.blocks[key], 0., None
        o = self.orders.get(key)
        if not o:
            return "No confirmed Demo order", 0., None
        qty, amount = float(o.get("filled") or 0), float(o["amount"])
        if o["state"] not in ("FILLED", "PARTIAL_CLOSED", "CANCELED", "EXPIRED", "REJECTED"):
            return "Awaiting confirmation", 0., None
        if qty <= 0:
            return ("Order rejected" if o["state"] == "REJECTED" else "Order unfilled"), 0., None
        price = float(o.get("average") or 0)
        if not 0 < qty <= amount or not 0 < price < float("inf"):
            return "Unverified fill", 0., None
        return ("Partial fill" if qty < amount else "Filled"), qty/amount, price

    def audit(self, role=None):
        def selected(key):
            return role is None or self.check_roles.get(key) == role
        counts, reasons, rows = Counter(), Counter(), []
        for key, (signal, stamp, reason) in sorted(self.checks.items(), reverse=True):
            if not selected(key):
                continue
            t, sym = key
            if signal != "BUY" and "five-minute entry window" not in str(reason):
                continue
            result, fraction, _ = self.result(key)
            if signal != "BUY":
                result, fraction = "Entry window expired", 0.
            counts["signals"] += 1
            counts["filled" if fraction else "missed"] += 1
            if fraction < 1:
                reasons[result] += 1
                rows.append(dict(at=iso(stamp), symbol=sym, strategy=NAMES[self.check_roles[key]],
                                 reason=result, partial=bool(fraction)))
        confirmed = [k for k in self.verified if selected(k) and k in self.checks and self.checks[k][0] == "BUY"]
        submitted = [k for k in self.orders if selected(k) and k in self.checks and self.checks[k][0] == "BUY"]
        return dict(signals=counts["signals"], filled=counts["filled"], missed=counts["missed"],
                    actual_closes=len(confirmed), actual_net=sum(self.verified[k] for k in confirmed),
                    assisted=sum(int(self.exits[k][2]) for k in confirmed),
                    checks=sum(selected(k) for k in self.checks), submitted=len(submitted),
                    reasons=dict(reasons), rows=rows[:100])


class Tape:
    def __init__(self, data):
        self.start, self.end = data["start"], data["end"]
        self.symbols = data["symbols"]
        self.n, remainder = divmod(self.end-self.start, H)
        if (data["version"] != 1 or remainder or not 1 <= self.n <= 720 or
                self.start % H or len(set(self.symbols)) != 8 or len(self.symbols) != 8):
            raise ValueError("Invalid replay interval")
        def array(key, shape):
            x = np.asarray(data[key], dtype=float)
            if x.shape != shape or not np.isfinite(x).all():
                raise ValueError("Invalid replay input")
            return x
        self.bars = array("candles", (self.n, 8, 4))
        self.signals = array("signals", (self.n, 8, 6))
        self.wide = array("wide", (self.n,))
        self.prices = np.vstack([array("prior", (2500, 8)), self.bars[:, :, 3]])
        if self.prices.min() <= 0 or self.bars.min() <= 0:
            raise ValueError("Nonpositive price")
        self.corr = {}

    def related(self, i, j, symbols, limit, lookback):
        if not symbols:
            return None
        key = i, lookback
        if key not in self.corr:
            closes = self.prices[2500+i-lookback:2500+i]
            with np.errstate(invalid="ignore", divide="ignore"):
                self.corr[key] = np.corrcoef((np.diff(closes, axis=0)/closes[:-1]).T)
        for name in sorted(symbols):
            if name not in self.symbols:
                return "Missing correlation data"
            r = self.corr[key][j, self.symbols.index(name)]
            if not isfinite(r):
                return "Missing correlation data"
            if r >= limit:
                return "Moves with " + name
        return None


def replay(tape, evidence, config, role, scenario):
    fee, lag, slip = SCENARIOS[scenario]
    wide = role == 0
    risk = config.risk
    cash = peak = day_start = INITIAL
    positions, streaks, closed, misses, curve = {}, Counter(), [], [], []
    last_loss, max_drop, day = -100, 0., -1
    halted = False

    def value(marks):
        return cash + sum(p["qty"]*marks[j]*(1-fee) for j,p in positions.items())

    def mark(v):
        nonlocal peak, max_drop, halted
        peak = max(peak, v)
        drop = float(1-v/peak)
        max_drop = max(max_drop, drop)
        halted |= max_drop >= risk.max_rolling_drawdown_pct/100
        return 100*drop

    def sell(j, px, when):
        nonlocal cash, last_loss
        p = positions.pop(j)
        proceeds = p["qty"]*px
        cash += proceeds*(1-fee)
        net = float(proceeds*(1-fee)-p["cost"])
        streaks[p["route"]] = streaks[p["route"]]+1 if net < 0 else 0
        if net < 0:
            last_loss = when
        closed.append(dict(symbol=tape.symbols[j], opened=iso(p["at"]), closed=iso(when),
                           net=net, fees=float((p["cost"]/(1+fee)+proceeds)*fee)))

    for i, bars in enumerate(tape.bars):
        when = tape.start+i*H
        src = i-lag
        opening, high, low, closing = bars.T
        equity = value(opening)
        mark(equity)
        if day != when//(24*H):
            day, day_start = when//(24*H), equity
        exited = set()
        for j,p in list(positions.items()):
            if p["observed"] and not lag:
                # Do not invent an exit before a confirmed Demo sale.
                continue
            if opening[j] <= p["stop"]:
                sell(j, opening[j]*(1-slip), when)
            elif opening[j] >= p["target"]:
                sell(j, p["target"], when)
            elif ((wide and when-p["at"] >= (48+lag)*H) or
                  (not wide and src >= 0 and int(tape.signals[src,j,5]) & p["route"])):
                sell(j, opening[j], when)
            else:
                continue
            exited.add(j)
        if src >= 0:
            stamp = when-lag*H
            scores = tape.signals[src,:,2+role]
            active = evidence.routes.get(stamp) == role
            for j in np.argsort(-scores, kind="stable"):
                sym = tape.symbols[j]
                key = stamp, sym
                checked = evidence.checks.get(key)
                observed = active and checked and checked[0] == "BUY"
                if scores[j] <= 0 and not observed:
                    continue
                if j in positions:
                    continue
                def skip(reason):
                    misses.append(dict(at=iso(when), symbol=sym, strategy=NAMES[role], reason=reason))
                atr, swing, _, _, route, _ = tape.signals[src,j]
                route = 4 if wide else int(route) or (2 if "recovery" in str(checked).lower() else 1)
                fraction, px = 1., opening[j]
                if active:
                    if not observed:
                        skip("Demo had no matching buy" if checked else "No recorded market check")
                        continue
                    reason, fraction, actual = evidence.result(key)
                    if not fraction:
                        skip(reason)
                        continue
                    if not lag:
                        px = actual
                execution = evidence.checks.get((when, sym))
                at = execution[1] if execution else when
                paused, manual, reserved = evidence.context(at)
                if paused or halted or equity <= day_start*(1-risk.max_daily_loss_pct/100):
                    skip("Safety or entry pause")
                    continue
                if not execution:
                    skip("No recorded market check")
                    continue
                if wide and at-when > 300000:
                    skip("Entry window expired")
                    continue
                if streaks[route] >= min(3 if wide else 5, risk.max_consecutive_losses):
                    skip("Loss limit reached")
                    continue
                if j in exited or sym in manual:
                    skip("Just closed or manually held")
                    continue
                held = set(manual) | {tape.symbols[k] for k in positions}
                if len(held) >= risk.max_open_positions:
                    skip("All slots occupied")
                    continue
                # For observed orders the exchange-side portfolio check already ran.
                # Check any different simulated holdings as well.
                related = tape.related(i,j,held,config.max_pairwise_correlation,
                                       min(2500,max(60,config.strategy.lookback_candles)) if wide else 2500)
                if related:
                    skip(related)
                    continue
                if abs(px/tape.prices[2499+src,j]-1)*10000 > config.max_signal_fill_divergence_bps:
                    skip("Price moved too far")
                    continue
                stop = px-min(.04*px,2.5*atr) if wide else max(swing,.96*px)
                if not 0 < stop < px or atr <= 0:
                    skip("Invalid protective stop")
                    continue
                eq = value(opening)
                invested = sum(p["qty"]*opening[k] for k,p in positions.items())
                budget = min(eq*risk.position_size_pct/100, (cash-eq*reserved)/(1+fee))
                if wide:
                    budget = min(budget, eq*.20/3, (eq*(.20-reserved)-invested)/1.001)
                    if tape.wide[src]:
                        budget *= .5
                    if 0 <= when-last_loss < 12*H and last_loss > 0:
                        budget *= .5
                    if max_drop >= .012:
                        budget *= .95
                rate = min(risk.max_risk_per_trade/100, .002 if route == 2 else .01)
                budget = min(budget, min(eq,cash)*rate*px/(px*(1+fee)-stop*(1-fee)))
                if budget < 10:
                    skip("Exposure or order minimum")
                    continue
                if not active and low[j] >= px:
                    skip("Limit price not crossed")
                    continue
                # A recorded partial can be below the order minimum after execution.
                cost = budget*fraction*(1+fee)
                cash -= cost
                target = ((px*1.0025+8*(px*1.0025-stop*.9975))/.9975 if wide
                          else px+2*atr if route == 2 else float("inf"))
                positions[j] = dict(qty=budget*fraction/px, cost=cost, stop=stop, target=target,
                                    at=when, route=route, price=px,
                                    observed=bool(observed), exit=evidence.exits.get(key) if observed else None)
        for j,p in list(positions.items()):
            recorded = p["exit"]
            if p["observed"] and not lag:
                if recorded and when <= recorded[0] < when+H:
                    sell(j, recorded[1], recorded[0])
            elif low[j] <= p["stop"]:
                sell(j, p["stop"]*(1-slip), when+H)
            elif recorded and recorded[2] and when <= recorded[0]+lag*H < when+H:
                sell(j, closing[j]*(1-slip), when+H)
            elif p["at"] < when and high[j] >= p["target"]:
                sell(j, p["target"], when+H)
        end_value = value(closing)
        curve.append((end_value,mark(end_value)))

    live = [dict(symbol=tape.symbols[j], opened=iso(p["at"]), units=p["qty"],
                 entry_price=p["price"], mark_price=closing[j],
                 open_net=p["qty"]*closing[j]*(1-fee)-p["cost"]) for j,p in positions.items()]
    net = [c["net"] for c in closed]
    stats = funding_metrics(dict(closed=len(net), closed_net=sum(net), drawdown_pct=max_drop*100,
        worst_closed_loss=-min([0.]+net), wins=sum(int(x>0) for x in net), losses=sum(int(x<0) for x in net),
        gross_wins=sum(max(x,0) for x in net), gross_losses=sum(max(-x,0) for x in net),
        closed_costs=sum(c["fees"] for c in closed)))
    floating = sum(p["open_net"] for p in live)
    if abs(end_value-INITIAL-sum(net)-floating)>1e-6:
        raise ValueError("Account does not reconcile")
    return dict(**stats, balance=end_value, open_net=floating, open_count=len(live), open_positions=live,
                closed_trades=closed[::-1][:50]), curve, misses


def compare(data, store, config, window, *, include_lab=False):
    tape = Tape(data)
    if tape.end != ms(window["end"]) or tape.start < ms(window["start"]):
        raise ValueError("Stale input window")
    evidence = Evidence(read_evidence(store, tape.start), tape.start, tape.end)
    out = dict(start=iso(tape.start), end=iso(tape.end), sample_hours=tape.n,
               fee_rate=.0025, state="ready", selected=True, delayed=window["delayed"],
               lead_name="Wide Swings", comparison_name="Trial", scenarios={},
               audit=evidence.audit(), wide_audit=evidence.audit(0))
    for name in SCENARIOS:
        metrics = {}
        runs = [replay(tape, evidence, config, role, name) for role in (0,1)]
        for label,(book,_,_) in zip(("lead","comparison"), runs):
            metrics[label] = {k:v for k,v in book.items() if k not in ("closed_trades","open_positions")}
            if name == "standard":
                out[label] = book
        out["scenarios"][name] = metrics
        if name == "standard":
            missed = sorted(runs[0][2]+runs[1][2], key=lambda m:m["at"], reverse=True)
            out["skips"], out["skip_count"] = missed[:100], len(missed)
            out["history"] = [[tape.start, INITIAL, 0., INITIAL, 0.]] + [
                [tape.start+(i+1)*H, *a, *b] for i,(a,b) in enumerate(zip(runs[0][1], runs[1][1]))]
    if include_lab:
        try:
            from paper_lab import build_lab
            out["lab"] = build_lab(tape, evidence, config, out, missed)
        except Exception:
            import logging
            logging.getLogger(__name__).exception("Paper experiment unavailable")
            out["lab"] = None
    return out
