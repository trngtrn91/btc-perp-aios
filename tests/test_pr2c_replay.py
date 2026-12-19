import unittest
from dataclasses import replace

from engine.execution.parity_replay import ReplayScenario, reconstruct_intrabar_fills, replay_execution_window
from engine.models import Candle, FundingPoint
from engine.providers.binance_rest import DEFAULT_EXCHANGE_FILTERS
from engine.strategy.execution_realism import EXECUTION_POLICY, OpenPosition, PendingAdd
from tests.test_session3_hardening import _make_breakout_series


class TestPR2CReplay(unittest.TestCase):
    def setUp(self):
        self.perp, spot, _ = _make_breakout_series(total_bars=185, stop_out_idx=None)
        self.data = {"BTCUSDT": {"perp_4h": self.perp,
                                 "spot_map": {b.open_time_ms: b for b in spot},
                                 "funding": []}}

    def replay(self, account, through, **options):
        return replay_execution_window(
            self.data, self.perp[180].close_time_ms, self.perp[through].close_time_ms,
            account_key=account, exchange_filters=DEFAULT_EXCHANGE_FILTERS, **options,
        )

    def test_h1_replay_reconciles_fee_funding_clearance_and_margin_with_independent_arithmetic(self):
        self.perp[181] = replace(self.perp[181], open=70, high=71, low=69, close=70)
        self.data["BTCUSDT"]["funding"] = [FundingPoint(self.perp[180].close_time_ms+16, .01, 150)]
        run = self.replay("v3.5-cta-core-h1", 181)
        trade, = run["trades"]
        self.assertEqual(run["initial_equity"], 10000)
        self.assertEqual(trade["exit_reason"], "LIQUIDATION")
        self.assertAlmostEqual(trade["entry_fees"], trade["entry"] * trade["qty"] * .0005)
        self.assertAlmostEqual(trade["exit_fee"], trade["exit"] * trade["qty"] * .0005)
        self.assertAlmostEqual(trade["liquidation_clearance_fee"], trade["exit"] * trade["qty"] * .0125)
        self.assertAlmostEqual(run["ending_equity"], 10000 - trade["exposure"]["allocated_margin_usdt"])
        self.assertEqual(trade["funding"], 0)
        self.assertEqual(run["risk_state"]["h1_tier"], "NORMAL_5PCT")

    def test_s2_candidate_replay_uses_500_and_funding_at_normalized_exit(self):
        base = self.replay("cta-s2-500", 180)
        position = base["open_positions"]["BTCUSDT"]
        stop = position["trail_stop"]
        self.perp[181] = replace(self.perp[181], open=stop+.1, high=stop+.2, low=stop-.2, close=stop-.1)
        self.data["BTCUSDT"]["funding"] = [FundingPoint(self.perp[181].close_time_ms+16, .00009, 150)]
        run = self.replay("cta-s2-500", 181)
        alternate = self.replay("cta-s2-500", 181, scenario=ReplayScenario("funding-boundary-alternative"))
        trade, = run["trades"]
        self.assertEqual(run["initial_equity"], 500)
        self.assertAlmostEqual(trade["funding"], -150 * .00009 * trade["qty"])
        self.assertAlmostEqual(alternate["ending_equity"] - run["ending_equity"], -trade["funding"])
        self.assertEqual(trade["exit_reason"], "TRAIL_STOP")

    def test_replay_alternatives_change_fills_and_label_clearance_assumptions(self):
        opened = self.replay("v3.5-cta-core-h1", 180)["open_positions"]["BTCUSDT"]
        stop = opened["trail_stop"]
        top = opened["pending_legs"][-1]["px"]
        self.perp[181] = replace(self.perp[181], open=opened["entry"], high=top+.1, low=stop-.1, close=stop)
        main = self.replay("v3.5-cta-core-h1", 181)
        alternative = self.replay("v3.5-cta-core-h1", 181, scenario=ReplayScenario("stop-before-add"))
        self.assertGreater(len(main["fills"]), len(alternative["fills"]))
        self.assertEqual(alternative["scenario"], "stop-before-add")
        for name, rate in [("clearance-0pct", 0), ("clearance-1.50pct", .015)]:
            self.perp[181] = replace(self.perp[181], open=75, low=74, high=76, close=75)
            trade, = self.replay("v3.5-cta-core-h1", 181, scenario=ReplayScenario(name))["trades"]
            self.assertAlmostEqual(trade["liquidation_clearance_fee"], trade["exit"] * trade["qty"] * rate)

    def test_optimized_replay_matches_unmodified_paper_cycle(self):
        for account in ("v3.5-cta-core-h1", "cta-s2-500"):
            self.assertEqual(self.replay(account, 183), self.replay(account, 183, cache_indicators=False))
            legacy = self.replay(account, 183, execution_policy=None)
            self.assertIsNone(legacy["execution_policy"])
            self.assertEqual(self.replay(account, 183)["execution_policy"], EXECUTION_POLICY)

    def test_replay_counts_scored_tier_bars_and_first_gate_rejections(self):
        for account in ("v3.5-cta-core-h1", "cta-s2-500"):
            with self.subTest(account=account):
                run = self.replay(account, 183)
                self.assertEqual(run["bars_replayed"], 4)
                self.assertEqual(run["halt_timestamps_ms"], [])
                self.assertEqual(run["cb_lock_timestamps_ms"], [])
                if account == "v3.5-cta-core-h1":
                    self.assertEqual(sum(run["tier_bar_counts"].values()), 4)
        start = self.perp[170].close_time_ms
        run = replay_execution_window(self.data, start, start, account_key="v3.5-cta-core-h1",
                                      exchange_filters=DEFAULT_EXCHANGE_FILTERS)
        self.assertEqual(run["first_gate_rejection_counts"], {"NO_BREAKOUT": 1})

    def test_h1_rejects_margin_for_leg_two_and_three_and_keeps_them_pending(self):
        opened = self.replay("v3.5-cta-core-h1", 180)["open_positions"]["BTCUSDT"]
        top = opened["pending_legs"][-1]["px"]
        self.perp[181] = replace(self.perp[181], open=top, high=top+.1, low=top-.1, close=top)
        sibling = dict(opened, symbol="ETHUSDT", margin_allocated_usdt=9450)
        run = replay_execution_window(
            self.data, self.perp[181].close_time_ms, self.perp[181].close_time_ms,
            account_key="v3.5-cta-core-h1", exchange_filters=DEFAULT_EXCHANGE_FILTERS,
            initial_positions={"BTCUSDT": opened, "ETHUSDT": sibling},
        )
        pos = run["open_positions"]["BTCUSDT"]
        self.assertEqual(pos["qty"], opened["qty"])
        self.assertTrue(all(not leg["filled"] for leg in pos["pending_legs"]))
        self.assertEqual(run["execution_evidence"][0]["skipped_legs"],
                         ((2, "MARGIN_LIMIT"), (3, "MARGIN_LIMIT")))

    def test_legacy_open_position_entry_fee_is_settled_once_at_candidate_close(self):
        account = "v3.5-cta-core-h1"
        opened = self.replay(account, 180, execution_policy=None)["open_positions"]["BTCUSDT"]
        stop = opened["trail_stop"]
        self.perp[181] = replace(self.perp[181], open=stop+.1, high=stop+.2, low=stop-.2, close=stop)
        self.perp[182] = replace(self.perp[182], open=stop, high=stop+.1, low=stop-.1, close=stop)
        run = replay_execution_window(
            self.data, self.perp[181].close_time_ms, self.perp[182].close_time_ms,
            account_key=account, exchange_filters=DEFAULT_EXCHANGE_FILTERS,
            initial_positions={"BTCUSDT": opened},
        )
        trade, = run["trades"]
        self.assertAlmostEqual(trade["entry_fees"], opened["notional"] * .0005)
        self.assertAlmostEqual(run["ending_equity"], 10000 + trade["net_pnl"])

    def test_offline_minute_reconstruction_uses_observed_stop_before_later_add(self):
        minutes = [
            Candle(i*60000, (i+1)*60000-1, 100, 100, 100, 100, 1, .5)
            for i in range(240)
        ]
        minutes[10] = replace(minutes[10], low=97)
        minutes[11] = replace(minutes[11], high=104)
        position = OpenPosition("BTCUSDT", "LONG", 100, 1, 5, 20, 98, 95, "VALID")
        (timestamp, result), = reconstruct_intrabar_fills(position, minutes, [PendingAdd(2, 103, .3)], 100)
        self.assertEqual(timestamp, minutes[10].close_time_ms)
        self.assertEqual(result.exit.reason, "TRAIL_STOP")
        self.assertEqual(result.adds, ())
        with self.assertRaisesRegex(ValueError, "complete aligned"):
            reconstruct_intrabar_fills(position, minutes[:-1], [], 100)
