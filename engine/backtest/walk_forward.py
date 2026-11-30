from __future__ import annotations

from typing import Any

from engine.backtest.runner import run_backtest
from engine.features.strategies import STRATEGY_META
from engine.models import Candle, FundingPoint, OpenInterestPoint


def run_ablation_suite(
    perp_bars: list[Candle],
    spot_bars: list[Candle],
    perp_4h: list[Candle],
    funding: list[FundingPoint],
    oi_bars: list[OpenInterestPoint],
    config: dict[str, Any],
    strategy_id: str = "trend_breakout_1h",
) -> list[dict[str, Any]]:
    """
    Tests each futures-native indicator individually against the Baseline (min_confluences=0)
    so we empirically KEEP or DROP each indicator instead of overfitting.
    """
    base_cfg = {**config, "min_confluences": 0}
    label_base = STRATEGY_META.get(strategy_id, {}).get("label", strategy_id)
    variants = [
        ("baseline", f"Baseline ({label_base})", {}),
        ("plus_spot_leads_perp_cvd", "+ Spot > Perp CVD", {"require_spot_leads_perp_cvd": True}),
        ("plus_funding_basis", "+ Funding & Basis Filter", {"require_funding_favorable": True}),
        ("plus_atr_volatility", "+ ATR Volatility Floor", {"require_atr_healthy": True}),
        ("plus_oi_regime", "+ OI × Price Regime", {"require_oi_regime_aligned": True}),
    ]

    results: list[dict[str, Any]] = []
    baseline_pf = 0.0
    baseline_dd = 100.0

    for key, label, flags in variants:
        res = run_backtest(
            perp_bars=perp_bars,
            spot_bars=spot_bars,
            perp_4h=perp_4h,
            funding=funding,
            oi_bars=oi_bars,
            config=base_cfg,
            strategy_id=strategy_id,
            enabled_confluences=flags,
        )
        m = res["metrics"]
        if key == "baseline":
            baseline_pf = m["profit_factor"]
            baseline_dd = m["max_drawdown_pct"]
            verdict = "BASELINE"
        else:
            improved = (
                m["trades_count"] >= 10
                and (m["profit_factor"] > baseline_pf or m["max_drawdown_pct"] < baseline_dd - 0.5)
            )
            verdict = "KEEP" if improved else "DROP"

        results.append(
            {
                "id": key,
                "label": label,
                "verdict": verdict,
                "trades_count": m["trades_count"],
                "win_rate_pct": m["win_rate_pct"],
                "profit_factor": m["profit_factor"],
                "avg_net_r": m["avg_net_r"],
                "net_return_pct": m["net_return_pct"],
                "max_drawdown_pct": m["max_drawdown_pct"],
            }
        )

    return results
