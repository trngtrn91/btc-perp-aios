import unittest

from engine.strategy.execution_realism import (
    BarPrices,
    PendingAdd,
    OpenPosition,
    liquidation_cash_flow,
    resolve_bar_fills,
)


def position(direction="LONG", **changes):
    defaults = dict(symbol="BTCUSDT", direction=direction, entry_price=100, quantity=1,
                    allocated_margin=5, leverage=20, stop_price=98 if direction == "LONG" else 102,
                    est_liq_price=95 if direction == "LONG" else 105,
                    est_liq_price_status="VALID")
    return OpenPosition(**(defaults | changes))


class TestPR2CBarFills(unittest.TestCase):
    def test_s2_inner_stop_wins_continuous_cross_for_both_sides(self):
        for side, bar, stop in [("LONG", BarPrices(100, 101, 90), 98),
                                ("SHORT", BarPrices(100, 110, 99), 102)]:
            result = resolve_bar_fills(position(side), bar, [], 100)
            self.assertEqual(result.exit.reason, "TRAIL_STOP")
            self.assertAlmostEqual(result.exit.price, stop * (.99985 if side == "LONG" else 1.00015))
            self.assertEqual(result.exit.trigger_source, "TRADE_OHLC")

    def test_open_gap_preempts_other_range_events(self):
        result = resolve_bar_fills(position(), BarPrices(97, 105, 91), [PendingAdd(2, 103, 1)], 100)
        self.assertEqual(result.exit.reason, "GAP_THROUGH_STOP")
        self.assertAlmostEqual(result.exit.price, 97 * .99985)
        self.assertEqual(result.adds, ())

    def test_dual_open_gap_uses_liquidation_in_both_directions(self):
        for side, price in [("LONG", 70), ("SHORT", 130)]:
            result = resolve_bar_fills(position(side), BarPrices(price, price, price), [], 100)
            self.assertEqual(result.exit.reason, "LIQUIDATION")
            self.assertAlmostEqual(result.exit.price, price * (.99985 if side == "LONG" else 1.00015))
            self.assertTrue(result.exit.ambiguous)
            self.assertEqual(result.exit.trigger_source, "PROXY_PERP_OHLC")

    def test_short_zero_sentinel_does_not_trigger_on_high(self):
        for status in ("VALID", "INSUFFICIENT_STATE"):
            result = resolve_bar_fills(position("SHORT", est_liq_price=0, est_liq_price_status=status),
                                       BarPrices(100, 101, 99), [], 100)
            self.assertIsNone(result.exit)

    def test_time_aligned_mark_evidence_can_order_different_trigger_paths(self):
        bar = BarPrices(100, 102, 97)
        mark = BarPrices(100, 101, 93)
        observed = resolve_bar_fills(position(), bar, [], 100, mark=mark, stop_time_ms=1, liq_time_ms=2)
        self.assertEqual(observed.exit.reason, "TRAIL_STOP")
        unknown = resolve_bar_fills(position(), bar, [], 100, mark=mark)
        self.assertEqual(unknown.exit.reason, "LIQUIDATION")
        self.assertTrue(unknown.exit.ambiguous)
        self.assertEqual(unknown.exit.trigger_source, "MARK_OHLC")

    def test_same_bar_adds_use_slippage_and_exit_at_prebar_stop(self):
        arguments = position(), BarPrices(100, 106, 97), [PendingAdd(2, 103, .3), PendingAdd(3, 105, .2)], 100
        actual = resolve_bar_fills(*arguments)
        alternate = resolve_bar_fills(*arguments, stop_before_add=True)
        self.assertTrue(actual.ambiguous_add_stop)
        self.assertEqual([a.leg for a in actual.adds], [2, 3])
        self.assertEqual(actual.position.quantity, 1.5)
        self.assertAlmostEqual(actual.adds[0].price, 103 * 1.00015)
        self.assertAlmostEqual(actual.adds[0].fee, 103 * 1.00015 * .3 * .0005)
        self.assertAlmostEqual(actual.exit.price, 98 * .99985)
        self.assertEqual(alternate.scenario, "stop_before_add")
        self.assertEqual(alternate.adds, ())
        self.assertEqual(alternate.position.quantity, 1)

    def test_rejected_adds_preserve_quantity_and_pending_eligibility(self):
        order = PendingAdd(2, 103, 1)
        original = position()
        bar = BarPrices(104, 105, 104)
        result = resolve_bar_fills(original, bar, [order], 10)
        self.assertEqual(result.position, original)
        self.assertEqual(result.skipped_legs, ((2, "MARGIN_LIMIT"),))
        self.assertEqual(result.pending, (order,))
        accepted = resolve_bar_fills(original, bar, [order], 100)
        self.assertAlmostEqual(accepted.adds[0].price, 104 * 1.00015)
        self.assertEqual(accepted.pending, ())
        filtered = resolve_bar_fills(original, bar, [order], 100, filter_quantity=lambda price, qty: 0)
        self.assertEqual(filtered.skipped_legs, ((2, "EXCHANGE_FILTER"),))
        self.assertEqual(filtered.pending, (order,))

    def test_add_reserves_fee_at_the_95_percent_allocation_boundary(self):
        order = PendingAdd(2, 100, 9)
        result = resolve_bar_fills(position(quantity=.5, leverage=10), BarPrices(100, 101, 99),
                                   [order], 100, slip=0)
        self.assertEqual(result.adds, ())
        self.assertEqual(result.pending, (order,))
        self.assertEqual(result.skipped_legs, ((2, "MARGIN_LIMIT"),))

    def test_liquidation_does_not_spend_free_equity_in_a_dual_gap(self):
        for clearance in (0, .0125, .015):
            result = liquidation_cash_flow("SOLUSDT", "LONG", 100, 1, 70, 5, .05,
                                           clearance_rate=clearance)
            self.assertAlmostEqual(result.raw_position_pnl, -30 - .05 - .035 - 70 * clearance)
            self.assertAlmostEqual(result.position_pnl, -5)
            self.assertAlmostEqual(result.close_cash_delta, -4.95)
            self.assertAlmostEqual(result.shortfall, -5 - result.raw_position_pnl)
        default = liquidation_cash_flow("BNBUSDT", "SHORT", 100, 1, 100.5, 5, .05)
        self.assertEqual(default.clearance_source, "UNVERIFIED_MODEL_ASSUMPTION")
        self.assertAlmostEqual(default.clearance_fee, 100.5 * .0125)
        self.assertEqual(default.shortfall, 0)

    def test_fully_collateralized_long_add_has_no_positive_liquidation_trigger(self):
        original = position(allocated_margin=100, leverage=1, est_liq_price=None,
                            est_liq_price_status="NO_POSITIVE_THRESHOLD")
        result = resolve_bar_fills(original, BarPrices(100, 105, 99), [PendingAdd(2, 103, 1)], 500)
        self.assertEqual(result.position.quantity, 2)
        self.assertIsNone(result.position.est_liq_price)
        self.assertIsNone(result.exit)
