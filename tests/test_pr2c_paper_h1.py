import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from engine.execution import paper_loop
from engine.execution.circuit_breaker import CircuitBreaker
from engine.models import FundingPoint
from engine.reporting.sheets_reporter import SheetsReporter
from engine.storage.db import StateDB
from engine.strategy.profiles import get_strategy_profile
from tests.test_session3_hardening import _make_breakout_series


PROFILE = get_strategy_profile("v3.5-cta-core-h1")
IDENTITY = {"execution_policy": "pr2c-v1"}


def dataset(perp, spot, funding, index):
    return {"perp": perp[:index + 1], "spot_map": {c.open_time_ms: c for c in spot[:index + 1]},
            "funding": funding}


class TestPR2CPaperH1(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.db = StateDB(Path(temporary.name) / "paper.sqlite")
        self.addCleanup(self.db.close)
        self.cb = CircuitBreaker(self.db, account_key=PROFILE.name)
        self.reporter = SheetsReporter(self.db, env_path=Path(temporary.name) / "empty.env")
        self.state = paper_loop._default_paper_state(PROFILE.strategy_version, PROFILE.risk_pct)
        self.perp, self.spot, self.funding = _make_breakout_series(total_bars=185, stop_out_idx=None)

    def cycle(self, index, policy=IDENTITY, **kwargs):
        return paper_loop.process_paper_bar_cycle(
            state=self.state, cb=self.cb, reporter=self.reporter, profile=PROFILE,
            symbol_datasets={"BTCUSDT": dataset(self.perp, self.spot, self.funding, index)},
            macro={"regime": "ALLOW", "size_multiplier": 1}, version_identity=policy,
            now_utc=datetime.fromtimestamp((self.perp[index].close_time_ms + 15100) / 1000,
                                           tz=timezone.utc), **kwargs,
        )

    def test_explicit_policy_debits_actual_entry_and_exit_fees_once(self):
        self.cycle(180)
        pos = self.state["open_positions"]["BTCUSDT"]
        qty, entry, stop = pos["qty"], pos["entry"], pos["trail_stop"]
        entry_fee = qty * entry * .0005
        self.assertAlmostEqual(self.state["equity_usdt"], 10000 - entry_fee, places=10)
        self.assertEqual(pos["fee_basis"]["booked_entry_fees"], entry_fee)
        self.assertEqual(pos["est_liq_price_status"], "VALID")
        self.perp[181] = replace(self.perp[181], open=stop+.1, high=stop+.15, low=stop-.2, close=stop-.1)
        self.funding = [FundingPoint(self.perp[181].close_time_ms + 16, .0001, 150)]
        trade, = self.cycle(181)["closed_now"]
        expected_exit = stop * .99985
        expected_funding = -qty * 150 * .0001
        expected_net = (expected_exit - entry) * qty - entry_fee - qty * expected_exit * .0005 + expected_funding
        self.assertAlmostEqual(trade["funding"], expected_funding)
        self.assertAlmostEqual(trade["net_pnl"], expected_net)
        self.assertAlmostEqual(self.state["equity_usdt"], 10000 + expected_net, places=10)
        self.assertEqual(self.cycle(181)["closed_now"], [])
        self.assertAlmostEqual(self.state["equity_usdt"], 10000 + expected_net, places=10)

    def test_missing_settlement_mark_blocks_same_bar_add_but_keeps_stop(self):
        self.cycle(180)
        pos = self.state["open_positions"]["BTCUSDT"]
        qty, entry, stop = pos["qty"], pos["entry"], pos["trail_stop"]
        trigger = pos["pending_legs"][0]["px"]
        self.perp[181] = replace(self.perp[181], open=entry, high=trigger + .1,
                                   low=stop - .1, close=entry)
        self.funding = [FundingPoint(self.perp[181].close_time_ms + 16, .0001)]
        trade, = self.cycle(181)["closed_now"]
        self.assertEqual(trade["exit_reason"], "TRAIL_STOP")
        self.assertEqual(trade["qty"], qty)
        pending, = self.state["unsettled_funding"].values()
        self.assertEqual(pending["quantity"], qty)

    def test_legacy_default_reproduces_nominal_entry_without_candidate_fees(self):
        self.cycle(180, {})
        pos = self.state["open_positions"]["BTCUSDT"]
        self.assertEqual(self.state["equity_usdt"], 10000)
        self.assertNotIn("fee_basis", pos)

    def test_candidate_h1_caps_liquidation_and_exposes_shortfall(self):
        self.cycle(180)
        pos = self.state["open_positions"]["BTCUSDT"]
        margin = pos["margin_allocated_usdt"]
        gap = pos["est_liq_price"] * .5
        self.perp[181] = replace(self.perp[181], open=gap, low=gap*.99, high=gap*1.01, close=gap)
        self.funding = []
        trade, = self.cycle(181)["closed_now"]
        self.assertEqual(trade["exit_reason"], "LIQUIDATION")
        self.assertEqual(trade["net_pnl"], -margin)
        self.assertAlmostEqual(self.state["equity_usdt"], 10000 - margin)
        self.assertGreater(trade["liquidation_shortfall_usdt"], 0)

    def test_short_legacy_zero_sentinel_does_not_liquidate(self):
        self.cycle(180)
        pos = self.state["open_positions"]["BTCUSDT"]
        pos.update(direction="SHORT", est_liq_price=0, est_liq_price_status="INSUFFICIENT_STATE",
                   trail_stop=pos["entry"] * 2, pending_legs=[])
        self.funding = []
        self.assertEqual(self.cycle(181)["closed_now"], [])
