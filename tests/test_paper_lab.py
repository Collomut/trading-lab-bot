"""Offline checks for the read-only paired paper view."""
import json
import unittest
from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock, patch

import test_demo_replay as fixtures
import paper_lab as lab
from demo_replay import Evidence, H, Tape, compare, iso


class LabTests(unittest.TestCase):
    def setUp(self):
        self.m = fixtures.ModelTests()
        self.m.setUp()
        self.tape = Tape(self.m.raw)
        self.evidence = Evidence((self.m.checks, [], [], []), self.tape.start, self.tape.end)
        self.cost = replace(lab.CASES["standard"], miss=0., partial=0.)

    def pair(self, enabled=True):
        m = self.m
        store = Mock()
        store.list_events.side_effect = [m.events, m.checks]
        store.list_order_intents.return_value = m.orders
        store.list_trades.return_value = m.trades
        result = compare(m.raw, store, m.cfg, dict(start=iso(m.t), end=iso(m.raw["end"]),
                                                 delayed=False), include_lab=enabled)
        json.dumps(result, allow_nan=False)
        self.assertEqual({call[0] for call in store.method_calls},
                         {"list_events","list_order_intents","list_trades"})
        return result

    def sim(self, role=0, independent=True, costs=None):
        return lab.simulate(self.tape, self.evidence, self.m.cfg, role, costs or self.cost, independent)

    def test_parity_balances_and_costs(self):
        base = self.pair(False)
        cfg = deepcopy(self.m.cfg)
        self.assertNotIn("lab", base)
        active = self.pair()
        book = active.pop("lab")
        self.assertEqual(active, base)
        self.assertEqual(self.m.cfg, cfg)
        for name in ("control","experiment"):
            pair = book[name]
            self.assertEqual(len(pair["history"]), 7)
            self.assertEqual(pair["start"], base["start"])
            self.assertEqual(pair["end"], base["end"])
            for key, index in (("lead",1),("comparison",3)):
                self.assertEqual(pair["history"][-1][index], pair[key]["balance"])
                for case in pair["scenarios"].values():
                    row = case[key]
                    self.assertAlmostEqual(row["balance"],10000+row["closed_net"]+row["open_net"])

    def test_failed_lab_preserves_demo(self):
        with patch.object(lab,"build_lab",side_effect=ValueError), self.assertLogs("demo_replay"):
            view = self.pair()
        self.assertIsNone(view.pop("lab"))
        self.assertEqual(view,self.pair(False))

    def test_manual_hold_only_in_control(self):
        self.evidence.manual=[(self.tape.start,self.tape.end,self.m.sym,300)]
        self.evidence.funds=[(self.tape.start,10000)]
        self.assertEqual(self.sim(independent=False)[0]["submitted"],0)
        self.assertEqual(self.sim()[0]["open_count"],1)
        self.evidence.controls=[(self.tape.start,"halt",True)]
        self.assertEqual(self.sim()[0]["submitted"],0)

    def test_partial_and_unfilled(self):
        book,_,_=self.sim(1,costs=replace(self.cost,partial=1.))
        self.assertEqual((book["partial"],book["closes"]),(1,1))
        self.assertAlmostEqual(book["closed_net"],250*(.9995*.9975/1.0005-1.0025))
        empty,_,skips=self.sim(1,costs=replace(self.cost,miss=1.))
        self.assertEqual(empty["balance"],10000)
        self.assertEqual(skips[0][-1],"No modeled fill")

    def test_stop_and_streak_keep_working(self):
        self.tape.signals[:,0,2]=1
        self.tape.bars[:,0,2]=90
        for independent in (True,False):
            book,_,misses=self.sim(independent=independent)
            self.assertEqual(book["losses"],3)
            self.assertEqual(misses[0][-1],"Loss limit reached")

    def test_reservations_precede_fills(self):
        self.tape.signals[0,:,2]=1
        self.m.cfg.risk.max_open_positions=1
        book,_,skips=self.sim(costs=replace(self.cost,miss=1.))
        self.assertEqual(book["submitted"],1)
        self.assertEqual(sum(r[-1]=="All slots occupied" for r in skips),7)

    def test_unrealized_is_never_booked(self):
        with patch.object(lab,"fill",return_value=1.):
            open_row=lab.isolated(self.tape,0,0,0,100)
            self.assertEqual(open_row["state"],"Still open")
            self.assertNotIn("net",open_row)
            trade=lab.isolated(self.tape,0,0,1,100)
            self.assertAlmostEqual(trade["net"],100*(.9995*.9975/1.0005-1.0025))
            self.assertEqual(trade["closed"],iso(self.tape.start+H))

    def test_skips_are_independent_and_private(self):
        self.m.event("bot_entry_blocked",symbol=self.m.sym,reason="highly correlated secret")
        out=self.pair()
        self.assertNotIn("secret",json.dumps(out))
        rows=[v for v in out["lab"]["missed"] if v["source"]=="recorded"]
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["reason"],"Correlation limit")
        self.assertEqual(out["audit"]["actual_net"],0.)
        self.assertEqual(out["comparison"]["closes"],0)

    def test_future_bars_do_not_change_prior_decisions(self):
        self.tape.signals[:,1,2]=1.
        before=self.sim()
        self.tape.bars[3:]*=1.30
        self.tape.signals[3:]=0.
        after=self.sim()
        self.assertEqual(before[1][:3],after[1][:3])
        self.assertEqual([v for v in before[2] if v[0]<3],[v for v in after[2] if v[0]<3])

    def test_fixed_draw_and_expiry(self):
        self.assertEqual(lab.fill(self.tape,0,0,self.cost),1.)
        self.assertEqual(self.sim(costs=replace(self.cost,minutes=6))[0]["submitted"],0)
        self.tape.bars[0,0,2]=100.
        self.assertEqual(lab.fill(self.tape,0,0,self.cost),0.)

    def test_no_correlated_overflow(self):
        self.tape.signals[0,1,2]=1.
        with patch.object(self.tape,"related",side_effect=lambda i,j,held,limit,n:
                          "Moves with ADA" if held and limit<=.9 else None):
            self.assertEqual(self.sim(independent=False)[0]["submitted"],1)
            self.assertEqual(self.sim()[0]["submitted"],2)
        self.assertEqual(self.sim()[0]["submitted"],1)
