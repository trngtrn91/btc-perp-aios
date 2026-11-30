from __future__ import annotations

from dataclasses import dataclass


@dataclass
class SizingResult:
    qty_btc: float
    notional_usdt: float
    effective_leverage: float
    risk_usdt: float
    gross_rr: float
    net_rr: float
    est_liq_price: float
    liq_safe: bool


def compute_smart_isolated_leverage(
    sl_distance_pct: float,
    min_leverage: float = 5.0,
    max_leverage: float = 20.0,
    liq_safety_ratio: float = 0.70,
    maintenance_margin_rate: float = 0.004,
) -> tuple[float, float]:
    """
    Chooses the highest safe isolated leverage in [min_leverage, max_leverage]
    such that Stop-Loss is strictly tighter than estimated liquidation price
    (sl_pct <= liq_safety_ratio * (1/lev - mmr)).
    Returns (selected_leverage, est_liq_distance_pct).
    """
    sl_frac = max(0.005, sl_distance_pct / 100.0)
    # Require (1/lev - mmr) >= sl_frac / liq_safety_ratio
    required_liq_frac = (sl_frac / liq_safety_ratio) + maintenance_margin_rate
    max_safe_lev = 1.0 / required_liq_frac if required_liq_frac > 0 else max_leverage
    # Round down to integer leverage, clamped to [min_leverage, max_leverage]
    selected = float(max(min_leverage, min(max_leverage, int(max_safe_lev))))
    est_liq_pct = max(1.0, ((1.0 / selected) - maintenance_margin_rate) * 100.0)
    return selected, round(est_liq_pct, 2)


def calculate_position_sizing(
    equity_usdt: float,
    risk_pct_equity: float,
    direction: str,
    entry_price: float,
    stop_loss: float,
    take_profit: float,
    max_leverage: float,
    roundtrip_fee_pct: float = 0.10,
    slippage_pct: float = 0.03,
    liq_buffer_ratio: float = 0.75,
    maintenance_margin_rate: float = 0.004,
) -> SizingResult:
    """
    Deterministic fixed-fractional sizing with net-of-fee R:R and isolated liquidation safety check.
    """
    if equity_usdt <= 0 or entry_price <= 0:
        raise ValueError("Equity and entry price must be positive.")

    sl_dist = abs(entry_price - stop_loss)
    tp_dist = abs(take_profit - entry_price)
    if sl_dist <= 0 or tp_dist <= 0:
        raise ValueError("SL and TP distances must be positive.")

    friction_pct = (roundtrip_fee_pct + slippage_pct) / 100.0
    friction_price = entry_price * friction_pct

    gross_rr = tp_dist / sl_dist
    net_reward = tp_dist - friction_price
    net_risk = sl_dist + friction_price
    net_rr = net_reward / net_risk if net_risk > 0 else 0.0

    target_risk_usdt = equity_usdt * (risk_pct_equity / 100.0)
    raw_qty = target_risk_usdt / net_risk
    raw_notional = raw_qty * entry_price

    max_notional = equity_usdt * max_leverage
    notional_usdt = min(raw_notional, max_notional)
    qty_btc = notional_usdt / entry_price
    effective_leverage = notional_usdt / equity_usdt
    actual_risk_usdt = qty_btc * net_risk

    # Isolated margin approximate liquidation distance: (1 / lev) - maintenance_margin_rate
    lev_for_liq = max(effective_leverage, 1.0)
    liq_move_pct = max(0.01, (1.0 / lev_for_liq) - maintenance_margin_rate)
    if direction == "LONG":
        est_liq_price = entry_price * (1.0 - liq_move_pct)
        liq_dist = entry_price - est_liq_price
    else:
        est_liq_price = entry_price * (1.0 + liq_move_pct)
        liq_dist = est_liq_price - entry_price

    liq_safe = sl_dist < (liq_buffer_ratio * liq_dist)

    return SizingResult(
        qty_btc=qty_btc,
        notional_usdt=notional_usdt,
        effective_leverage=effective_leverage,
        risk_usdt=actual_risk_usdt,
        gross_rr=gross_rr,
        net_rr=net_rr,
        est_liq_price=est_liq_price,
        liq_safe=liq_safe,
    )
