from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

H1_TIER_NORMAL = "NORMAL_5PCT"
H1_TIER_BRAKE = "BRAKE_2_5PCT"
H1Tier = Literal["NORMAL_5PCT", "BRAKE_2_5PCT"]


@dataclass(frozen=True)
class H1RiskConfig:
    """Immutable H1 causal MTM drawdown hysteresis controller parameters."""

    normal_risk_pct: float = 5.0
    brake_risk_pct: float = 2.5
    trigger_dd_pct: float = 15.0
    reset_dd_pct: float = 10.0
    same_dir_heat_mult: float = 2.0
    daily_cb_risk_mult: float = 3.0
    daily_cb_floor_pct: float = -7.5


DEFAULT_H1_CONFIG = H1RiskConfig()


@dataclass(frozen=True)
class H1RiskState:
    """Causal H1 dynamic sizing state for a single bar-close evaluation."""

    peak_mtm_equity: float
    mtm_equity: float
    mtm_dd_pct: float
    h1_tier: H1Tier
    active_risk_pct: float
    max_same_dir_heat_pct: float
    daily_dd_limit_signed_pct: float
    daily_dd_limit_pct: float


def compute_h1_derived_limits(
    active_risk_pct: float,
    config: H1RiskConfig = DEFAULT_H1_CONFIG,
) -> tuple[float, float, float]:
    """Return (max_same_dir_heat_pct, daily_dd_limit_signed_pct, daily_dd_limit_pct)."""
    max_same_dir_heat_pct = config.same_dir_heat_mult * active_risk_pct
    daily_dd_limit_signed_pct = max(
        config.daily_cb_floor_pct,
        -config.daily_cb_risk_mult * active_risk_pct,
    )
    daily_dd_limit_pct = abs(daily_dd_limit_signed_pct)
    return max_same_dir_heat_pct, daily_dd_limit_signed_pct, daily_dd_limit_pct


def compute_open_unrealized_pnl(
    open_positions: dict[str, dict[str, Any]],
    mark_prices: dict[str, float],
    fee_rt: float,
) -> float:
    """
    Compute open mark-to-market unrealized PnL (net of accrued RT fee estimate and funding).
    Supports both paper_loop (`direction`) and basket_4h (`is_long`) position dicts.
    """
    unrealized = 0.0
    for pos in open_positions.values():
        sym = str(pos["symbol"])
        entry = float(pos["entry"])
        qty = float(pos["qty"])
        notional = float(pos["notional"])
        mark_px = float(mark_prices.get(sym, entry))
        is_long = bool(pos["is_long"]) if "is_long" in pos else (pos.get("direction") == "LONG")
        gross_u = (mark_px - entry) * qty if is_long else (entry - mark_px) * qty
        funding_pnl = float(pos.get("funding_pnl", 0.0))
        unrealized += gross_u - (notional * fee_rt) + funding_pnl
    return unrealized


def compute_mtm_equity(
    closed_equity: float,
    open_positions: dict[str, dict[str, Any]],
    mark_prices: dict[str, float],
    fee_rt: float,
) -> float:
    """Return closed equity + open unrealized PnL."""
    return float(closed_equity) + compute_open_unrealized_pnl(open_positions, mark_prices, fee_rt)


def evaluate_h1_risk_state(
    *,
    closed_equity: float,
    open_positions: dict[str, dict[str, Any]],
    mark_prices: dict[str, float],
    fee_rt: float,
    prev_peak_mtm_equity: float | None,
    prev_tier: str = H1_TIER_NORMAL,
    config: H1RiskConfig = DEFAULT_H1_CONFIG,
) -> H1RiskState:
    """
    Evaluate causal H1 MTM drawdown hysteresis state machine:
    - Active risk is 5.0% in NORMAL_5PCT when MTM DD < 15.0%.
    - Drops to 2.5% (BRAKE_2_5PCT) when MTM DD >= 15.0%.
    - Resets back to 5.0% (NORMAL_5PCT) only when MTM DD < 10.0%.
    """
    mtm_equity = compute_mtm_equity(closed_equity, open_positions, mark_prices, fee_rt)
    prior_peak = (
        float(prev_peak_mtm_equity)
        if prev_peak_mtm_equity is not None and float(prev_peak_mtm_equity) > 0.0
        else mtm_equity
    )
    peak_mtm_equity = max(prior_peak, mtm_equity)
    mtm_dd_pct = (
        max(0.0, ((peak_mtm_equity - mtm_equity) / peak_mtm_equity) * 100.0)
        if peak_mtm_equity > 0.0
        else 0.0
    )

    if prev_tier == H1_TIER_BRAKE:
        h1_tier: H1Tier = H1_TIER_NORMAL if mtm_dd_pct < config.reset_dd_pct else H1_TIER_BRAKE
    else:
        h1_tier = H1_TIER_BRAKE if mtm_dd_pct >= config.trigger_dd_pct else H1_TIER_NORMAL

    active_risk_pct = config.brake_risk_pct if h1_tier == H1_TIER_BRAKE else config.normal_risk_pct
    max_same_dir_heat_pct, daily_dd_limit_signed_pct, daily_dd_limit_pct = compute_h1_derived_limits(
        active_risk_pct,
        config,
    )

    return H1RiskState(
        peak_mtm_equity=peak_mtm_equity,
        mtm_equity=mtm_equity,
        mtm_dd_pct=mtm_dd_pct,
        h1_tier=h1_tier,
        active_risk_pct=active_risk_pct,
        max_same_dir_heat_pct=max_same_dir_heat_pct,
        daily_dd_limit_signed_pct=daily_dd_limit_signed_pct,
        daily_dd_limit_pct=daily_dd_limit_pct,
    )
