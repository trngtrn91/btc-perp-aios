from __future__ import annotations

import math
from typing import Any

from engine.models import ClosedTrade


def compute_backtest_metrics(
    trades: list[ClosedTrade],
    initial_equity: float,
    equity_curve: list[dict[str, Any]],
) -> dict[str, Any]:
    total = len(trades)
    if total == 0:
        return {
            "trades_count": 0,
            "wins": 0,
            "losses": 0,
            "win_rate_pct": 0.0,
            "net_pnl_usdt": 0.0,
            "net_return_pct": 0.0,
            "profit_factor": 0.0,
            "avg_net_r": 0.0,
            "total_fees_usdt": 0.0,
            "total_funding_pnl_usdt": 0.0,
            "max_drawdown_pct": 0.0,
            "sharpe_trade": 0.0,
            "avg_mae_r": 0.0,
            "avg_mfe_r": 0.0,
            "ending_equity_usdt": round(initial_equity, 2),
            "promotion_gate_passed": False,
        }

    wins = [t for t in trades if t.net_pnl_usdt > 0]
    losses = [t for t in trades if t.net_pnl_usdt <= 0]
    gross_profit = sum(t.net_pnl_usdt for t in wins)
    gross_loss = abs(sum(t.net_pnl_usdt for t in losses))
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)

    ending_equity = trades[-1].equity_after_usdt
    net_pnl = ending_equity - initial_equity
    net_return_pct = (net_pnl / initial_equity) * 100.0
    avg_net_r = sum(t.net_r for t in trades) / total
    avg_mae_r = sum(t.mae_r for t in trades) / total
    avg_mfe_r = sum(t.mfe_r for t in trades) / total

    # Peak-to-trough max drawdown across equity curve
    peak = initial_equity
    max_dd_pct = 0.0
    for pt in equity_curve:
        eq = float(pt["equity"])
        if eq > peak:
            peak = eq
        dd = ((peak - eq) / peak) * 100.0 if peak > 0 else 0.0
        if dd > max_dd_pct:
            max_dd_pct = dd

    # Per-trade Sharpe proxy
    rs = [t.net_r for t in trades]
    mean_r = sum(rs) / total
    var_r = sum((r - mean_r) ** 2 for r in rs) / max(1, total - 1)
    sharpe_trade = (mean_r / math.sqrt(var_r)) * math.sqrt(total) if var_r > 0 else 0.0

    # Phase 0 promotion gate: >= 30 trades (100+ on 12m), PF > 1.3, avg_r > 0.15, max DD < 10%
    gate_passed = (
        total >= 30
        and profit_factor > 1.30
        and avg_net_r > 0.15
        and max_dd_pct < 10.0
    )

    return {
        "trades_count": total,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round((len(wins) / total) * 100.0, 2),
        "net_pnl_usdt": round(net_pnl, 2),
        "net_return_pct": round(net_return_pct, 2),
        "profit_factor": round(profit_factor, 2),
        "avg_net_r": round(avg_net_r, 3),
        "total_fees_usdt": round(sum(t.fees_usdt for t in trades), 2),
        "total_funding_pnl_usdt": round(sum(t.funding_pnl_usdt for t in trades), 2),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "sharpe_trade": round(sharpe_trade, 2),
        "avg_mae_r": round(avg_mae_r, 3),
        "avg_mfe_r": round(avg_mfe_r, 3),
        "ending_equity_usdt": round(ending_equity, 2),
        "promotion_gate_passed": gate_passed,
    }
