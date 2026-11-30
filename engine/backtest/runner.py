from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from engine.features.causal_smc import compute_causal_atr_pct, compute_htf_bias
from engine.features.orderflow import compute_causal_orderflow
from engine.features.strategies import STRATEGY_META, detect_strategy_setup
from engine.models import Candle, ClosedTrade, FundingPoint, OpenInterestPoint, TriggerSnapshot
from engine.strategy.gates import evaluate_trade_proposal


def run_backtest(
    perp_bars: list[Candle],
    spot_bars: list[Candle],
    perp_4h: list[Candle],
    funding: list[FundingPoint],
    oi_bars: list[OpenInterestPoint],
    config: dict[str, Any],
    strategy_id: str = "trend_breakout_1h",
    enabled_confluences: dict[str, bool] | None = None,
    max_hold_bars: int | None = None,
) -> dict[str, Any]:
    """
    Zero-lookahead event-driven bar-close backtester supporting multiple causal strategies.
    - Signals computed strictly on candles[0..i] at bar i close.
    - Entries fill at bar[i].close +/- half-slippage.
    - Exits evaluated strictly on future bars j > i (conservative SL-first on ambiguous bars).
    - Models exact round-trip taker fees, slippage, AND 8h Binance funding payments.
    - Enforces daily -3% DD & 3-consecutive-loss kill-switch.
    """
    meta = STRATEGY_META.get(strategy_id, STRATEGY_META["sweep_reclaim_15m"])
    hold_limit = max_hold_bars if max_hold_bars is not None else int(meta["max_hold_bars"])
    allow_counter_htf = bool(meta["allow_counter_htf"])
    use_trailing_be = bool(meta["use_trailing_be"])

    spot_by_open = {c.open_time_ms: c for c in spot_bars}
    equity = float(config["initial_equity_usdt"])
    initial_equity = equity
    fee_rate_rt = float(config["roundtrip_fee_pct"]) / 100.0
    slip_one_way = (float(config["slippage_pct"]) / 100.0) / 2.0
    daily_dd_limit = float(config["daily_drawdown_limit_pct"])
    max_streak = int(config["max_consecutive_losses"])

    trades: list[ClosedTrade] = []
    equity_curve: list[dict[str, Any]] = []
    gate_veto_counts: dict[str, int] = {}
    triggers_seen = 0
    kill_switch_days = 0

    current_day: str | None = None
    day_start_equity = equity
    day_pnl = 0.0
    day_streak = 0
    day_locked = False
    day_lock_reason: str | None = None

    i = 25
    n = len(perp_bars)

    if n > 0:
        equity_curve.append({"timestamp_ms": perp_bars[0].close_time_ms, "equity": round(equity, 2)})

    while i < n - 1:
        bar = perp_bars[i]
        day = datetime.fromtimestamp(bar.close_time_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
        if day != current_day:
            current_day = day
            day_start_equity = equity
            day_pnl = 0.0
            day_streak = 0
            day_locked = False
            day_lock_reason = None

        htf_bias = compute_htf_bias(perp_4h, bar.close_time_ms)
        setup = detect_strategy_setup(
            strategy_id=strategy_id,
            candles=perp_bars,
            idx=i,
            htf_bias=htf_bias,
            funding_points=funding,
            config=config,
        )
        if setup is None:
            i += 1
            continue

        triggers_seen += 1
        atr_pct = compute_causal_atr_pct(perp_bars, i, period=14)
        of = compute_causal_orderflow(
            perp_bars, spot_by_open, i, str(setup["direction"]), funding, oi_bars
        )

        vol_regime = (
            "dead"
            if atr_pct < float(config["min_atr_pct"])
            else ("elevated" if atr_pct > 1.2 else "normal")
        )
        snapshot = TriggerSnapshot(
            snapshot_id=f"trig_{bar.close_time_ms}",
            timestamp_ms=bar.close_time_ms,
            symbol=str(config["symbol"]),
            timeframe=str(meta["timeframe"]),
            direction=setup["direction"],  # type: ignore[arg-type]
            setup_type=str(setup["setup_type"]),
            entry_price=float(setup["entry_price"]),
            structural_sl=float(setup["structural_sl"]),
            structural_tp=float(setup["structural_tp"]),
            sl_distance_pct=float(setup["sl_distance_pct"]),
            htf_bias=htf_bias,
            swept_level=float(setup["swept_level"]),
            perp_cvd_delta=float(of["perp_cvd_delta"]),
            spot_cvd_delta=float(of["spot_cvd_delta"]),
            spot_leads_perp_cvd=bool(of["spot_leads_perp_cvd"]),
            oi_change_pct=float(of["oi_change_pct"]),
            oi_price_regime=str(of["oi_price_regime"]),
            funding_rate_8h=float(of["funding_rate_8h"]),
            perp_spot_basis_bps=float(of["perp_spot_basis_bps"]),
            atr_pct=atr_pct,
            volatility_regime=vol_regime,
        )

        proposal = evaluate_trade_proposal(
            snapshot=snapshot,
            equity_usdt=equity,
            config=config,
            circuit_breaker_locked=day_locked,
            circuit_breaker_reason=day_lock_reason,
            macro_regime="ALLOW",
            enabled_confluences=enabled_confluences,
            allow_counter_htf=allow_counter_htf,
        )

        if proposal.decision != "APPROVED":
            for g in proposal.hard_gates:
                if not g.passed:
                    gate_veto_counts[g.gate] = gate_veto_counts.get(g.gate, 0) + 1
            i += 1
            continue

        is_long = proposal.direction == "LONG"
        fill_entry = proposal.entry_price * (1.0 + slip_one_way if is_long else 1.0 - slip_one_way)
        active_sl = proposal.stop_loss
        tp = proposal.take_profit
        sl_dist = abs(fill_entry - active_sl)

        exit_idx = min(n - 1, i + hold_limit)
        exit_price = perp_bars[exit_idx].close
        exit_reason = "TIME_STOP" if i + hold_limit < n - 1 else "END_OF_DATA"
        mae_r = 0.0
        mfe_r = 0.0
        funding_pnl = 0.0

        for j in range(i + 1, min(n, i + hold_limit + 1)):
            b = perp_bars[j]
            prev_close_ms = perp_bars[j - 1].close_time_ms

            for fp in funding:
                if prev_close_ms < fp.funding_time_ms <= b.close_time_ms:
                    payment = proposal.notional_usdt * fp.funding_rate
                    funding_pnl += -payment if is_long else payment

            if is_long:
                adv = (b.low - fill_entry) / sl_dist
                fav = (b.high - fill_entry) / sl_dist
                mae_r = min(mae_r, adv)
                mfe_r = max(mfe_r, fav)
                if b.low <= active_sl:
                    exit_idx = j
                    exit_price = active_sl * (1.0 - slip_one_way)
                    exit_reason = "SL_HIT"
                    break
                if b.high >= tp:
                    exit_idx = j
                    exit_price = tp
                    exit_reason = "TP_HIT"
                    break
                # Causal trailing breakeven: after bar j closes >= +1.2R, protect +0.15R on subsequent bars
                if use_trailing_be and (b.close - fill_entry) / sl_dist >= 1.2:
                    active_sl = max(active_sl, fill_entry + 0.15 * sl_dist)
            else:
                adv = (fill_entry - b.high) / sl_dist
                fav = (fill_entry - b.low) / sl_dist
                mae_r = min(mae_r, adv)
                mfe_r = max(mfe_r, fav)
                if b.high >= active_sl:
                    exit_idx = j
                    exit_price = active_sl * (1.0 + slip_one_way)
                    exit_reason = "SL_HIT"
                    break
                if b.low <= tp:
                    exit_idx = j
                    exit_price = tp
                    exit_reason = "TP_HIT"
                    break
                if use_trailing_be and (fill_entry - b.close) / sl_dist >= 1.2:
                    active_sl = min(active_sl, fill_entry - 0.15 * sl_dist)

        gross_pnl = (
            (exit_price - fill_entry) * proposal.qty_btc
            if is_long
            else (fill_entry - exit_price) * proposal.qty_btc
        )
        fees_usdt = proposal.notional_usdt * fee_rate_rt
        net_pnl = gross_pnl - fees_usdt + funding_pnl
        net_r = net_pnl / proposal.risk_usdt if proposal.risk_usdt > 0 else 0.0
        equity += net_pnl

        close_bar = perp_bars[exit_idx]
        close_day = datetime.fromtimestamp(close_bar.close_time_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
        if close_day != current_day:
            current_day = close_day
            day_start_equity = equity - net_pnl
            day_pnl = 0.0
            day_streak = 0
            day_locked = False
            day_lock_reason = None

        day_pnl += net_pnl
        day_streak = day_streak + 1 if net_pnl < 0 else 0
        day_dd_pct = (-day_pnl / day_start_equity) * 100.0 if day_start_equity > 0 and day_pnl < 0 else 0.0
        if not day_locked and (day_dd_pct >= daily_dd_limit or day_streak >= max_streak):
            day_locked = True
            day_lock_reason = (
                f"DAILY_DD ({day_dd_pct:.2f}%)" if day_dd_pct >= daily_dd_limit else f"STREAK ({day_streak})"
            )
            kill_switch_days += 1

        trades.append(
            ClosedTrade(
                trade_id=f"bt_{len(trades) + 1:04d}",
                mode="BACKTEST",
                direction=proposal.direction,
                setup_type=snapshot.setup_type,
                opened_at_ms=bar.close_time_ms,
                closed_at_ms=close_bar.close_time_ms,
                entry_price=fill_entry,
                exit_price=exit_price,
                stop_loss=proposal.stop_loss,
                take_profit=tp,
                qty_btc=proposal.qty_btc,
                notional_usdt=proposal.notional_usdt,
                leverage=proposal.effective_leverage,
                risk_usdt=proposal.risk_usdt,
                gross_pnl_usdt=gross_pnl,
                fees_usdt=fees_usdt,
                funding_pnl_usdt=funding_pnl,
                net_pnl_usdt=net_pnl,
                net_r=net_r,
                mae_r=mae_r,
                mfe_r=mfe_r,
                exit_reason=exit_reason,  # type: ignore[arg-type]
                confluence_count=proposal.confluences.count,
                confluences=proposal.confluences.to_dict(),
                equity_after_usdt=equity,
            )
        )
        equity_curve.append({"timestamp_ms": close_bar.close_time_ms, "equity": round(equity, 2)})
        i = exit_idx + 1

    from engine.backtest.metrics import compute_backtest_metrics

    metrics = compute_backtest_metrics(trades, initial_equity, equity_curve)
    return {
        "strategy_id": strategy_id,
        "strategy_label": meta["label"],
        "timeframe": meta["timeframe"],
        "metrics": metrics,
        "triggers_seen": triggers_seen,
        "kill_switch_days": kill_switch_days,
        "gate_veto_counts": gate_veto_counts,
        "equity_curve": equity_curve,
        "trades": [t.to_dict() for t in trades],
    }
