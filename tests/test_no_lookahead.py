from __future__ import annotations

import unittest

from engine.features.causal_smc import (
    compute_causal_atr_pct,
    compute_stoch_rsi_kd,
    detect_causal_liquidity_sweep,
)
from engine.features.strategies import (
    detect_funding_exhaustion_1h,
    detect_trend_breakout_1h,
)
from engine.models import Candle, FundingPoint


def make_candles(n: int = 50) -> list[Candle]:
    candles: list[Candle] = []
    price = 90000.0
    for i in range(n):
        open_ms = 1_700_000_000_000 + i * 900_000
        close_ms = open_ms + 899_999
        o = price
        h = price + 200.0
        l = price - 200.0
        c = price + 50.0
        if i == 30:
            # Bullish sweep below prior lows and close back above
            l = price - 1500.0
            c = price + 120.0
        candles.append(
            Candle(
                open_time_ms=open_ms,
                close_time_ms=close_ms,
                open=o,
                high=h,
                low=l,
                close=c,
                volume=100.0,
                taker_buy_volume=60.0,
            )
        )
        price = c
    return candles


class TestNoLookahead(unittest.TestCase):
    def test_features_at_idx_are_invariant_to_future_bar_mutations(self) -> None:
        base = make_candles(50)
        mutated = make_candles(50)
        # Radically mutate every bar strictly AFTER index 30
        for j in range(31, 50):
            mutated[j] = Candle(
                open_time_ms=mutated[j].open_time_ms,
                close_time_ms=mutated[j].close_time_ms,
                open=150000.0,
                high=200000.0,
                low=10000.0,
                close=180000.0,
                volume=99999.0,
                taker_buy_volume=99999.0,
            )

        self.assertEqual(
            compute_causal_atr_pct(base, 30),
            compute_causal_atr_pct(mutated, 30),
        )
        base_k, base_d = compute_stoch_rsi_kd([c.close for c in base])
        mut_k, mut_d = compute_stoch_rsi_kd([c.close for c in mutated])
        self.assertEqual(base_k[30], mut_k[30])
        self.assertEqual(base_d[30], mut_d[30])
        self.assertEqual(
            detect_causal_liquidity_sweep(base, 30),
            detect_causal_liquidity_sweep(mutated, 30),
        )
        self.assertEqual(
            detect_trend_breakout_1h(base, 30, htf_bias="bullish"),
            detect_trend_breakout_1h(mutated, 30, htf_bias="bullish"),
        )
        funding_base = [
            FundingPoint(funding_time_ms=base[k].close_time_ms, funding_rate=0.0001 + (0.0004 if k == 30 else 0.0))
            for k in range(len(base))
        ]
        funding_mut = [
            FundingPoint(
                funding_time_ms=mutated[k].close_time_ms,
                funding_rate=(0.05 if k > 30 else funding_base[k].funding_rate),
            )
            for k in range(len(mutated))
        ]
        self.assertEqual(
            detect_funding_exhaustion_1h(base, 30, funding_base),
            detect_funding_exhaustion_1h(mutated, 30, funding_mut),
        )


if __name__ == "__main__":
    unittest.main()
