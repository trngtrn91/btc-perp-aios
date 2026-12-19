import math
import unittest

from engine.strategy.execution_realism import (
    MODEL_APPROX_MMR,
    allows_isolated_fill,
    candidate_open_position,
    gross_stop_exposure,
    isolated_liquidation,
    maintenance_bracket,
    valid_liquidation_price,
)


class TestPR2CPositionRisk(unittest.TestCase):
    def test_static_tiers_cover_core_six_and_preserve_maintenance_at_boundary(self):
        caps = dict(BTCUSDT=300000, ETHUSDT=300000, SOLUSDT=50000,
                    BNBUSDT=10000, XRPUSDT=10000, LINKUSDT=10000)
        for symbol, cap in caps.items():
            with self.subTest(symbol=symbol):
                first = maintenance_bracket(symbol, cap)
                second = maintenance_bracket(symbol, cap + 1)
                self.assertEqual(first.cap_usdt, cap)
                self.assertEqual(first.source, MODEL_APPROX_MMR)
                self.assertAlmostEqual(cap * first.rate, cap * second.rate - second.deduction_usdt)
        self.assertIsNone(maintenance_bracket("LINKUSDT", 800001))
        self.assertIsNone(maintenance_bracket("UNKNOWN", 100))

    def test_liquidation_solves_against_mark_notional_and_reprices_after_add(self):
        long = isolated_liquidation("LINKUSDT", "LONG", 100, 100, 500)
        short = isolated_liquidation("LINKUSDT", "SHORT", 100, 100, 500)
        self.assertAlmostEqual(long.price, 9500 / 99.5)
        self.assertAlmostEqual(short.price, 10550 / 101)
        added = isolated_liquidation("LINKUSDT", "LONG", 104, 200, 1040)
        self.assertAlmostEqual(added.price, 19710 / 198)
        self.assertEqual(added.status, "VALID")

    def test_short_zero_sentinel_and_unverified_threshold_are_never_triggers(self):
        for status, value in [("VALID", 0), ("INSUFFICIENT_STATE", 110),
                              ("VALID", math.inf), ("VALID", math.nan), ("VALID", None)]:
            with self.subTest(status=status, value=value):
                self.assertIsNone(valid_liquidation_price(status, value))
        self.assertEqual(valid_liquidation_price("VALID", 110), 110)
        self.assertEqual(isolated_liquidation("BTCUSDT", "SHORT", 100, 0, 10).status,
                         "INSUFFICIENT_STATE")

    def test_aggregate_margin_includes_actual_filled_notional_only(self):
        self.assertTrue(allows_isolated_fill(100, [50, 35], 100, 1, 10))
        self.assertFalse(allows_isolated_fill(100, [50, 35], 101, 1, 10))
        self.assertFalse(allows_isolated_fill(0, [], 100, 1, 10))
        self.assertFalse(allows_isolated_fill(100, [math.nan], 100, 1, 10))
        self.assertFalse(allows_isolated_fill(100, [None], 100, 1, 10))

    def test_leg_one_reserves_fee_at_the_95_percent_allocation_boundary(self):
        state = {"equity_usdt": 100, "open_positions": {}}
        order = dict(symbol="BTCUSDT", direction="LONG", entry=100, qty=9.5,
                     notional=950, leverage=10, trail_stop=98)
        self.assertFalse(candidate_open_position(state, order, .001))
        self.assertEqual(state["equity_usdt"], 100)

    def test_stop_exposure_uses_filled_sizes_and_preserves_pyramid_geometry(self):
        for direction, stop, legs in [
            ("LONG", 90, [(100, 0.5), (108, 0.3), (116, 0.2)]),
            ("SHORT", 110, [(100, 0.5), (92, 0.3), (84, 0.2)]),
        ]:
            self.assertEqual([round(gross_stop_exposure(direction, stop, legs[:n]), 8)
                              for n in (1, 2, 3)], [5, 10.4, 15.6])
        self.assertAlmostEqual(gross_stop_exposure("LONG", 90, [(100, .6), (110, .4)]), 14)
        self.assertAlmostEqual(gross_stop_exposure("LONG", 90, [(100.015, .55), (110.5, .37)]),
                               13.09325)
        self.assertIsNone(gross_stop_exposure("SHORT", math.nan, [(100, 1)]))
