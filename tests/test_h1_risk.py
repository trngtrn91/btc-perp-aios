from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from engine.execution.circuit_breaker import CircuitBreaker
from engine.storage.db import StateDB
from engine.strategy.h1_risk import (
    DEFAULT_H1_CONFIG,
    H1_TIER_BRAKE,
    H1_TIER_NORMAL,
    H1RiskConfig,
    compute_h1_derived_limits,
    compute_mtm_equity,
    compute_open_unrealized_pnl,
    evaluate_h1_risk_state,
)
from engine.strategy.profiles import (
    CORE_6_SYMBOLS,
    PRIORITY_MAJORS_2,
    get_strategy_profile,
)


class TestH1RiskController(unittest.TestCase):
    def test_normal_tier_below_15pct_mtm_dd(self) -> None:
        st0 = evaluate_h1_risk_state(
            closed_equity=10000.0,
            open_positions={},
            mark_prices={},
            fee_rt=0.0010,
            prev_peak_mtm_equity=10000.0,
            prev_tier=H1_TIER_NORMAL,
        )
        self.assertEqual(st0.h1_tier, H1_TIER_NORMAL)
        self.assertEqual(st0.active_risk_pct, 5.0)
        self.assertEqual(st0.max_same_dir_heat_pct, 10.0)
        self.assertEqual(st0.daily_dd_limit_signed_pct, -7.5)
        self.assertEqual(st0.daily_dd_limit_pct, 7.5)
        self.assertAlmostEqual(st0.mtm_dd_pct, 0.0, places=6)

        st_below = evaluate_h1_risk_state(
            closed_equity=8501.0,
            open_positions={},
            mark_prices={},
            fee_rt=0.0010,
            prev_peak_mtm_equity=10000.0,
            prev_tier=H1_TIER_NORMAL,
        )
        self.assertAlmostEqual(st_below.mtm_dd_pct, 14.99, places=4)
        self.assertEqual(st_below.h1_tier, H1_TIER_NORMAL)
        self.assertEqual(st_below.active_risk_pct, 5.0)
        self.assertEqual(st_below.max_same_dir_heat_pct, 10.0)

    def test_triggers_brake_at_exact_15pct_and_above(self) -> None:
        st_exact = evaluate_h1_risk_state(
            closed_equity=8500.0,
            open_positions={},
            mark_prices={},
            fee_rt=0.0010,
            prev_peak_mtm_equity=10000.0,
            prev_tier=H1_TIER_NORMAL,
        )
        self.assertAlmostEqual(st_exact.mtm_dd_pct, 15.0, places=6)
        self.assertEqual(st_exact.h1_tier, H1_TIER_BRAKE)
        self.assertEqual(st_exact.active_risk_pct, 2.5)
        self.assertEqual(st_exact.max_same_dir_heat_pct, 5.0)
        self.assertEqual(st_exact.daily_dd_limit_signed_pct, -7.5)
        self.assertEqual(st_exact.daily_dd_limit_pct, 7.5)

        st_above = evaluate_h1_risk_state(
            closed_equity=8200.0,
            open_positions={},
            mark_prices={},
            fee_rt=0.0010,
            prev_peak_mtm_equity=10000.0,
            prev_tier=H1_TIER_NORMAL,
        )
        self.assertAlmostEqual(st_above.mtm_dd_pct, 18.0, places=6)
        self.assertEqual(st_above.h1_tier, H1_TIER_BRAKE)
        self.assertEqual(st_above.active_risk_pct, 2.5)
        self.assertEqual(st_above.max_same_dir_heat_pct, 5.0)

    def test_hysteresis_stays_in_brake_until_strictly_below_10pct(self) -> None:
        for eq in (8600.0, 8950.0, 9000.0):
            st = evaluate_h1_risk_state(
                closed_equity=eq,
                open_positions={},
                mark_prices={},
                fee_rt=0.0010,
                prev_peak_mtm_equity=10000.0,
                prev_tier=H1_TIER_BRAKE,
            )
            self.assertEqual(st.h1_tier, H1_TIER_BRAKE, msg=f"Expected BRAKE at equity={eq}")
            self.assertEqual(st.active_risk_pct, 2.5)
            self.assertEqual(st.max_same_dir_heat_pct, 5.0)

    def test_hysteresis_resets_to_normal_strictly_below_10pct(self) -> None:
        st_reset = evaluate_h1_risk_state(
            closed_equity=9001.0,
            open_positions={},
            mark_prices={},
            fee_rt=0.0010,
            prev_peak_mtm_equity=10000.0,
            prev_tier=H1_TIER_BRAKE,
        )
        self.assertAlmostEqual(st_reset.mtm_dd_pct, 9.99, places=4)
        self.assertEqual(st_reset.h1_tier, H1_TIER_NORMAL)
        self.assertEqual(st_reset.active_risk_pct, 5.0)
        self.assertEqual(st_reset.max_same_dir_heat_pct, 10.0)
        self.assertEqual(st_reset.daily_dd_limit_pct, 7.5)

    def test_mtm_equity_includes_closed_plus_open_unrealized_long_short_fees_and_funding(self) -> None:
        # Paper-loop style position (direction="LONG") + basket_4h style position (is_long=False)
        open_positions = {
            "BTCUSDT": {
                "symbol": "BTCUSDT",
                "direction": "LONG",
                "entry": 50000.0,
                "qty": 0.2,
                "notional": 10000.0,
                "funding_pnl": -5.0,
            },
            "ETHUSDT": {
                "symbol": "ETHUSDT",
                "is_long": False,
                "entry": 2000.0,
                "qty": 2.0,
                "notional": 4000.0,
                "funding_pnl": 3.0,
            },
        }
        # BTC up +1000 * 0.2 = +200 gross - 10 fee - 5 funding = +185
        # ETH down +100 * 2.0 = +200 gross - 4 fee + 3 funding = +199
        mark_prices = {"BTCUSDT": 51000.0, "ETHUSDT": 1900.0}
        upnl = compute_open_unrealized_pnl(open_positions, mark_prices, fee_rt=0.0010)
        self.assertAlmostEqual(upnl, 384.0, places=6)

        mtm_eq = compute_mtm_equity(10000.0, open_positions, mark_prices, fee_rt=0.0010)
        self.assertAlmostEqual(mtm_eq, 10384.0, places=6)

        # Unrealized profit lifts peak_mtm_equity above 10000.0
        st_up = evaluate_h1_risk_state(
            closed_equity=10000.0,
            open_positions=open_positions,
            mark_prices=mark_prices,
            fee_rt=0.0010,
            prev_peak_mtm_equity=10000.0,
            prev_tier=H1_TIER_NORMAL,
        )
        self.assertAlmostEqual(st_up.peak_mtm_equity, 10384.0, places=6)
        self.assertEqual(st_up.h1_tier, H1_TIER_NORMAL)

        # Open unrealized drawdown alone (closed equity unchanged at 10000) can trigger 15% brake
        # Need mtm_eq <= 10384 * 0.85 = 8826.4 -> upnl <= -1173.6
        # Drop BTC to 43000: gross (43000-50000)*0.2 = -1400 - 10 - 5 = -1415
        # ETH flat at 2000: gross 0 - 4 + 3 = -1; total upnl = -1416 -> mtm_eq = 8584.0
        st_down = evaluate_h1_risk_state(
            closed_equity=10000.0,
            open_positions=open_positions,
            mark_prices={"BTCUSDT": 43000.0, "ETHUSDT": 2000.0},
            fee_rt=0.0010,
            prev_peak_mtm_equity=st_up.peak_mtm_equity,
            prev_tier=st_up.h1_tier,
        )
        self.assertAlmostEqual(st_down.mtm_equity, 8584.0, places=6)
        self.assertGreaterEqual(st_down.mtm_dd_pct, 15.0)
        self.assertEqual(st_down.h1_tier, H1_TIER_BRAKE)
        self.assertEqual(st_down.active_risk_pct, 2.5)

    def test_two_slot_same_dir_heat_cap_in_both_tiers(self) -> None:
        st_norm = evaluate_h1_risk_state(
            closed_equity=10000.0,
            open_positions={},
            mark_prices={},
            fee_rt=0.0010,
            prev_peak_mtm_equity=10000.0,
            prev_tier=H1_TIER_NORMAL,
        )
        # Normal: 5.0% risk, 10.0% heat cap -> 2 slots (10.0%) allowed, 3rd (15.0%) blocked
        self.assertLessEqual(2.0 * st_norm.active_risk_pct, st_norm.max_same_dir_heat_pct + 1e-9)
        self.assertGreater(3.0 * st_norm.active_risk_pct, st_norm.max_same_dir_heat_pct + 1e-9)

        st_brake = evaluate_h1_risk_state(
            closed_equity=8500.0,
            open_positions={},
            mark_prices={},
            fee_rt=0.0010,
            prev_peak_mtm_equity=10000.0,
            prev_tier=H1_TIER_NORMAL,
        )
        # Brake: 2.5% risk, 5.0% heat cap -> 2 slots (5.0%) allowed, 3rd (7.5%) blocked
        self.assertLessEqual(2.0 * st_brake.active_risk_pct, st_brake.max_same_dir_heat_pct + 1e-9)
        self.assertGreater(3.0 * st_brake.active_risk_pct, st_brake.max_same_dir_heat_pct + 1e-9)

    def test_daily_cb_formula_and_circuit_breaker_lock_at_minus_7_5pct(self) -> None:
        heat_5, signed_5, abs_5 = compute_h1_derived_limits(5.0, DEFAULT_H1_CONFIG)
        self.assertEqual((heat_5, signed_5, abs_5), (10.0, -7.5, 7.5))

        heat_25, signed_25, abs_25 = compute_h1_derived_limits(2.5, DEFAULT_H1_CONFIG)
        self.assertEqual((heat_25, signed_25, abs_25), (5.0, -7.5, 7.5))

        heat_20, signed_20, abs_20 = compute_h1_derived_limits(2.0, DEFAULT_H1_CONFIG)
        self.assertEqual((heat_20, signed_20, abs_20), (4.0, -6.0, 6.0))

        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                cb = CircuitBreaker(db, daily_dd_limit_pct=abs_25, max_consecutive_losses=3)
                day_ms = 1_764_201_600_000
                locked_1, _ = cb.record_trade_result(day_ms, 10000.0, -740.0)
                self.assertFalse(locked_1)

                locked_2, reason = cb.record_trade_result(day_ms + 1000, 9260.0, -10.0)
                self.assertTrue(locked_2)
                self.assertIn("DAILY_DD_LIMIT", reason or "")
            finally:
                db.close()

    def test_v35_cta_core_h1_profile_matches_locked_spec_and_preserves_v31_v32(self) -> None:
        p31 = get_strategy_profile("v3.1")
        p32 = get_strategy_profile("v3.2-cta-core")
        p35 = get_strategy_profile("v3.5-cta-core-h1")

        # v3.1 and v3.2-cta-core remain untouched
        self.assertEqual(p31.name, "v3.1")
        self.assertIsNone(p31.dynamic_risk_mode)
        self.assertEqual(p32.name, "v3.2-cta-core")
        self.assertEqual(p32.risk_pct, 1.0)
        self.assertEqual(p32.max_same_dir_heat_pct, 3.5)
        self.assertIsNone(p32.dynamic_risk_mode)

        # v3.5-cta-core-h1 locked spec
        self.assertEqual(p35.name, "v3.5-cta-core-h1")
        self.assertEqual(p35.strategy_version, "v3.5-cta-core-h1")
        self.assertEqual(p35.universe, CORE_6_SYMBOLS)
        self.assertEqual(p35.core_symbols, CORE_6_SYMBOLS)
        self.assertEqual(p35.priority_majors, PRIORITY_MAJORS_2)
        self.assertEqual(p35.satellite_symbols, ())
        self.assertFalse(p35.enable_wick_sleeve)
        self.assertEqual(p35.max_wick_slots, 0)
        self.assertEqual(p35.max_concurrent, 3)
        self.assertEqual(p35.priority_burst_slots, 1)
        self.assertEqual(p35.max_sat_slots, 0)
        self.assertEqual(p35.max_per_week, 5)
        self.assertEqual(p35.risk_pct, 5.0)
        self.assertEqual(p35.max_same_dir_heat_pct, 10.0)
        self.assertTrue(p35.use_circuit_breaker)
        self.assertEqual(p35.daily_dd_limit_pct, 7.5)
        self.assertEqual(p35.max_consecutive_losses, 3)
        self.assertTrue(p35.use_smart_leverage)
        self.assertEqual(p35.fee_rt, 0.0010)
        self.assertEqual(p35.slip_one_way, 0.00015)
        self.assertEqual(p35.dynamic_risk_mode, "h1")
        self.assertIsInstance(p35.h1_config, H1RiskConfig)


if __name__ == "__main__":
    unittest.main()
