import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from demo_replay import H, Evidence, Tape, compare, iso, replay


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.t = 490000*H
        self.n = 6
        self.cfg = SimpleNamespace(
            strategy=SimpleNamespace(lookback_candles=300), max_pairwise_correlation=.85,
            max_signal_fill_divergence_bps=100,
            risk=SimpleNamespace(max_rolling_drawdown_pct=5.,max_daily_loss_pct=3.,
                                 max_consecutive_losses=3,max_open_positions=3,
                                 max_risk_per_trade=1.,position_size_pct=10.))
        self.syms = [s+"/USDT" for s in ("ADA","BNB","BTC","DOGE","ETH","LINK","SOL","XRP")]
        self.sym = self.syms[0]
        self.raw = dict(version=1,start=self.t,end=self.t+self.n*H,symbols=self.syms,
            prior=[[100.-(i%2)*.1]*8 for i in range(2500)],
            candles=[[[100.,101.,99.,100.] for _ in self.syms] for i in range(self.n)],
            signals=[[[1.,96.,0.,0.,1.,0.] for _ in self.syms] for i in range(self.n)],
            wide=[False]*self.n)
        self.raw["signals"][0][0][2:4]=[.9,.85]
        self.raw["signals"][1][0][5]=1.
        self.checks=[dict(created_at=iso(self.t+i*H+1000),details=dict(
            symbol=self.sym,signal="BUY" if i==0 else "HOLD",candle_timestamp=self.t+(i-1)*H,
            indicators=dict(strategy="trial"))) for i in range(self.n)]
        self.orders=[dict(created_at=iso(self.t+2000),side="BUY",symbol=self.sym,
                          request_json={"source":"bot"},state="FILLED",amount=10,filled=10,average=100)]
        self.events=[]
        self.trades=[dict(action="SELL",route="uptrend",entry_time=iso(self.t+2100),
                          timestamp=iso(self.t+H+1000),price=100,amount=10,symbol=self.sym,
                          accounting_complete=True)]

    def model(self,role=1,scenario="standard"):
        tape=Tape(self.raw)
        evidence=Evidence((self.checks,self.events,self.orders,self.trades),tape.start,tape.end)
        return replay(tape,evidence,self.cfg,role,scenario)

    def event(self,name,**d):
        self.events.append(dict(created_at=iso(self.t+500),event_type=name,details=d))

    def test_partial_scales_fees_and_net(self):
        full=self.model()[0]
        self.assertAlmostEqual(full["closed_net"],-5.)
        self.orders[0].update(state="PARTIAL_CLOSED",filled=2)
        self.trades[0]["amount"]=2
        small=self.model()[0]
        self.assertEqual(small["closes"],1)
        self.assertAlmostEqual(small["closed_costs"],1.)
        self.assertAlmostEqual(small["balance"],9999.)

    def test_manual_exit_and_unverified_sale(self):
        self.trades[0].update(reason="Manual Demo exit",price=104,accounting_complete=False)
        self.assertEqual(self.model()[0]["closes"],0)
        self.trades[0]["accounting_complete"]=True
        self.assertAlmostEqual(self.model()[0]["closed_net"],34.9)

    def test_cancelled_and_manual_orders_never_become_fills(self):
        self.orders[0].update(state="CANCELED",filled=0)
        self.orders.append(dict(self.orders[0],request_json={"source":"manual"},state="FILLED",filled=1))
        self.assertEqual(self.model()[2][0]["reason"],"Order unfilled")
        self.assertEqual(self.model()[0]["closes"],0)

    def test_risk_pause_and_resume(self):
        self.event("risk_halt")
        self.assertEqual(self.model(0)[2][0]["reason"],"Safety or entry pause")
        self.event("manual_halt_review_acknowledged")
        self.assertEqual(len(self.model(0)[0]["open_positions"]),1)

    def test_manual_position_blocks_correlated_coin_and_reserves_slot(self):
        self.trades=[dict(action="BUY",timestamp=iso(self.t-1000),cost=500,
                          symbol=self.syms[1],indicators={"route":"manual_operator"})]
        self.event("account_value_snapshot",tracked_value=5000)
        self.assertEqual(self.model(0)[2][0]["reason"],"Moves with BNB/USDT")
        self.cfg.risk.max_open_positions=1
        self.assertEqual(self.model(0)[2][0]["reason"],"All slots occupied")
        self.trades.append(dict(action="SELL",timestamp=iso(self.t-100),symbol=self.syms[1],
                                entry_time=iso(self.t-1000),route="manual_operator"))
        self.assertEqual(len(self.model(0)[0]["open_positions"]),1)

    def test_window_and_no_fictitious_liquidity(self):
        self.checks[0]["created_at"]=iso(self.t+301000)
        self.assertEqual(self.model(0)[2][0]["reason"],"Entry window expired")
        self.checks[0]["created_at"]=iso(self.t+1000)
        self.raw["candles"][0][0][2]=100
        self.assertEqual(self.model(0)[2][0]["reason"],"Limit price not crossed")

    def test_delayed_fills_stop_and_cost(self):
        self.raw["candles"][3][0][2]=90
        x=self.model(0,"severe")[0]
        self.assertEqual(x["closed_trades"][0]["opened"],iso(self.t+3*H))
        self.assertLess(x["closed_net"],-35.)
        self.assertAlmostEqual(x["balance"],10000+x["closed_net"])

    def test_audit_aggregates_dedupe_and_privacy(self):
        self.event("bot_entry_blocked",symbol=self.sym,reason="highly correlated secret")
        self.checks.append(self.checks[0])
        store=Mock()
        store.list_events.side_effect=[self.events,self.checks]
        store.list_order_intents.return_value=[]
        store.list_trades.return_value=[]
        x=compare(self.raw,store,self.cfg,dict(start=iso(self.t),end=iso(self.raw["end"]),delayed=False))
        self.assertEqual(x["audit"]["reasons"],{"Correlation limit":1})
        self.assertEqual(x["audit"]["signals"],1)
        self.assertNotIn("secret",json.dumps(x,allow_nan=False))
        self.assertEqual(x["history"][-1][1],x["lead"]["balance"])
        self.assertEqual(x["history"][-1][3],x["comparison"]["balance"])

    def test_missing_inputs_rejected(self):
        self.raw["prior"].pop()
        with self.assertRaises(ValueError):
            Tape(self.raw)
