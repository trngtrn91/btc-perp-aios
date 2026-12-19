import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from engine.execution import paper_loop
from engine.execution.circuit_breaker import CircuitBreaker
from engine.reporting.sheets_reporter import SheetsReporter
from engine.storage.db import StateDB
from engine.strategy.playbooks import load_enabled_playbooks
from engine.strategy.s2_playbook import process_s2_bar_cycle
from tests.test_pr2c_paper_h1 import IDENTITY, dataset
from tests.test_session3_hardening import _make_breakout_series


class TestPR2CPaperS2(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = StateDB(Path(tmp.name) / "paper.sqlite")
        self.addCleanup(self.db.close)
        self.playbook = next(pb for pb in load_enabled_playbooks() if pb.account_key == "cta-s2-500")
        self.cb = CircuitBreaker(self.db, account_key=self.playbook.account_key)
        self.reporter = SheetsReporter(self.db, env_path=Path(tmp.name) / "empty.env")
        self.state = paper_loop._default_paper_state(self.playbook.account_key, 1.5, 500)
        self.perp, self.spot, _ = _make_breakout_series(total_bars=185, stop_out_idx=None)
        earlier = self.perp[179].close_time_ms
        self.pos = {
            "symbol": "BTCUSDT", "sleeve": "CTA", "direction": "LONG", "qty": 1.0,
            "entry": 100.0, "notional": 100.0, "risk_usdt": 7.5, "legs_filled": 1,
            "pending_legs": [], "leverage": 8.0, "margin_allocated_usdt": 12.5,
            "est_liq_price": 90.0, "est_liq_price_status": "VALID",
            "trail_stop": 95.0, "initial_stop": 95.0, "extreme": 100.0,
            "opened_at_ms": earlier, "funding_pnl": 0.0,
        }
        self.state["open_positions"]["BTCUSDT"] = self.pos
        self.state["last_bar_ms_by_symbol"]["BTCUSDT"] = earlier

    def cycle(self, identity=IDENTITY, *, step="0.5", minimum=20):
        return process_s2_bar_cycle(
            state=self.state, cb=self.cb, reporter=self.reporter, playbook=self.playbook,
            symbol_datasets={"BTCUSDT": dataset(self.perp, self.spot, [], 180)},
            macro={"regime": "ALLOW", "size_multiplier": 1}, version_identity=identity,
            now_utc=datetime.fromtimestamp((self.perp[180].close_time_ms + 15100) / 1000,
                                           tz=timezone.utc),
            exchange_filters={"BTCUSDT": {"stepSize": step, "minQty": step, "minNotional": minimum}},
            allow_entries=False,
        )

    def test_candidate_s2_inner_stop_wins_and_preserves_soak_counter(self):
        self.perp[180] = replace(self.perp[180], open=100, high=101, low=89, close=93)
        trade, = self.cycle()["closed_now"]
        self.assertEqual(trade["exit_reason"], "TRAIL_STOP")
        self.assertEqual(self.state["liquidations_count"], 0)

    def test_legacy_s2_still_liquidates_first_on_the_same_bar(self):
        self.perp[180] = replace(self.perp[180], open=100, high=101, low=89, close=93)
        trade, = self.cycle({})["closed_now"]
        self.assertEqual(trade["exit_reason"], "LIQUIDATION")
        self.assertEqual(self.state["liquidations_count"], 1)

    def test_leg_two_checks_margin_after_exchange_floor_at_slipped_price(self):
        self.perp[180] = replace(self.perp[180], open=106, high=108, low=105, close=107)
        self.pos["pending_legs"] = [{"px": 105, "qty": 1.49, "filled": False}]
        sibling = dict(self.pos, symbol="ETHUSDT", margin_allocated_usdt=450)
        self.state["open_positions"]["ETHUSDT"] = sibling
        blocked = self.cycle()
        self.assertEqual(self.pos["qty"], 1)
        self.assertFalse(self.pos["pending_legs"][0]["filled"])
        self.assertEqual(blocked["diagnostics"]["BTCUSDT"]["execution_evidence"]["skipped_legs"],
                         ((2, "MARGIN_LIMIT"),))
        # Retry the economic scenario from the previously settled watermark.
        self.state["last_bar_ms_by_symbol"]["BTCUSDT"] = self.pos["opened_at_ms"]
        sibling["margin_allocated_usdt"] = 448
        result = self.cycle()
        self.assertEqual(self.pos["qty"], 2)
        self.assertAlmostEqual(result["pyramid_fills"][0]["fill_px"], 106 * 1.00015)
        self.assertAlmostEqual(self.pos["margin_allocated_usdt"], 12.5 + 106 * 1.00015 / 8)

    def test_leg_two_minimum_notional_failure_leaves_order_pending(self):
        self.perp[180] = replace(self.perp[180], open=106, high=108, low=105, close=107)
        self.pos["pending_legs"] = [{"px": 105, "qty": .59, "filled": False}]
        result = self.cycle(minimum=60)
        self.assertFalse(self.pos["pending_legs"][0]["filled"])
        self.assertEqual(result["filter_skips"]["BTCUSDT"], 1)

    def test_short_zero_sentinel_is_not_a_candidate_trigger(self):
        self.pos.update(direction="SHORT", trail_stop=110, est_liq_price=0,
                        est_liq_price_status="VALID")
        self.perp[180] = replace(self.perp[180], open=100, high=102, low=98, close=101)
        self.assertEqual(self.cycle()["closed_now"], [])
        self.assertIsNone(self.pos["est_liq_price"])
