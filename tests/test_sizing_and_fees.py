from __future__ import annotations

import unittest

from engine.strategy.sizing import (
    calculate_position_sizing,
    compute_smart_isolated_leverage,
)


class TestSizingAndFees(unittest.TestCase):
    def test_net_rr_is_strictly_below_gross_rr_due_to_fees_and_slippage(self) -> None:
        res = calculate_position_sizing(
            equity_usdt=10000.0,
            risk_pct_equity=1.0,
            direction="LONG",
            entry_price=90000.0,
            stop_loss=89100.0,  # 1.0% SL
            take_profit=91800.0,  # 2.0% TP -> 2.0 gross RR
            max_leverage=20.0,
            roundtrip_fee_pct=0.10,
            slippage_pct=0.03,
        )
        self.assertAlmostEqual(res.gross_rr, 2.0, places=2)
        self.assertLess(res.net_rr, 2.0)
        self.assertLessEqual(res.effective_leverage, 20.0)
        self.assertTrue(res.liq_safe)

    def test_hard_20x_leverage_cap_enforced_on_tight_stop(self) -> None:
        res = calculate_position_sizing(
            equity_usdt=10000.0,
            risk_pct_equity=5.0,
            direction="LONG",
            entry_price=90000.0,
            stop_loss=89955.0,  # 0.05% SL + 0.13% friction = 0.18% -> raw 27.8x, capped at 20x
            take_profit=90500.0,
            max_leverage=20.0,
        )
        self.assertAlmostEqual(res.effective_leverage, 20.0, places=4)
        self.assertAlmostEqual(res.notional_usdt, 200000.0, places=2)


    def test_smart_isolated_leverage_stays_within_5x_to_20x_and_outside_sl(self) -> None:
        # Tight 2.0% SL -> safe up to 20x
        lev_tight, liq_tight = compute_smart_isolated_leverage(2.0, min_leverage=5.0, max_leverage=20.0)
        self.assertGreaterEqual(lev_tight, 5.0)
        self.assertLessEqual(lev_tight, 20.0)
        self.assertGreater(liq_tight, 2.0)

        # Wide 8.0% SL on volatile alt -> steps down toward 5x-8x so liq stays far past SL
        lev_wide, liq_wide = compute_smart_isolated_leverage(8.0, min_leverage=5.0, max_leverage=20.0)
        self.assertGreaterEqual(lev_wide, 5.0)
        self.assertLess(lev_wide, 10.0)
        self.assertGreater(liq_wide, 8.0)


if __name__ == "__main__":
    unittest.main()
