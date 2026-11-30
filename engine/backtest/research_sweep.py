from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from engine.features.causal_smc import compute_causal_atr_pct, compute_ema_series, compute_htf_bias
from engine.features.orderflow import compute_causal_orderflow
from engine.features.strategies import _funding_zscore
from engine.models import Candle, FundingPoint
from engine.providers.binance_rest import load_or_download_dataset

ROOT = Path(__file__).resolve().parent.parent.parent
DATA_DIR = ROOT / "data"


def _compute_rsi(closes: list[float], period: int = 14) -> float:
    if len(closes) < period + 1:
        return 50.0
    gains = 0.0
    losses = 0.0
    for i in range(len(closes) - period, len(closes)):
        diff = closes[i] - closes[i - 1]
        if diff > 0:
            gains += diff
        else:
            losses -= diff
    if losses == 0:
        return 100.0
    rs = (gains / period) / (losses / period)
    return 100.0 - (100.0 / (1.0 + rs))


def _compute_bb(closes: list[float], period: int = 20, mult: float = 2.0) -> tuple[float, float, float, float]:
    window = closes[-period:]
    mean = sum(window) / len(window)
    var = sum((x - mean) ** 2 for x in window) / len(window)
    std = math.sqrt(var)
    bw_pct = ((2.0 * mult * std) / mean) * 100.0 if mean > 0 else 0.0
    return mean, mean + mult * std, mean - mult * std, bw_pct


def _simulate_window(
    perp_1h: list[Candle],
    spot_by_open: dict[int, Candle],
    perp_4h: list[Candle],
    funding: list[FundingPoint],
    start_idx: int,
    end_idx: int,
    strategy_id: str,
    fee_rt: float = 0.0010,
    slip_one_way: float = 0.00015,
) -> dict[str, Any]:
    """Strictly causal bar-close simulation with fees, slippage, 8h funding, and optional partial TP."""
    equity = 10000.0
    initial_equity = equity
    peak = equity
    max_dd_pct = 0.0
    trades_r: list[float] = []
    trades_pnl: list[float] = []
    total_fees = 0.0
    total_funding = 0.0

    i = max(start_idx, 55)
    while i < end_idx - 1:
        bar = perp_1h[i]
        prev = perp_1h[i - 1]
        closes = [c.close for c in perp_1h[i - 50 : i + 1]]
        ema20 = compute_ema_series(closes, 20)[-1]
        ema50 = compute_ema_series(closes, 50)[-1]
        atr_pct = compute_causal_atr_pct(perp_1h, i, period=14)
        atr_px = bar.close * (atr_pct / 100.0)
        if atr_px <= 0:
            i += 1
            continue

        htf_bias = compute_htf_bias(perp_4h, bar.close_time_ms)
        rsi = _compute_rsi(closes, 14)
        bb_mid, bb_up, bb_lo, bb_bw = _compute_bb(closes, 20, 2.1)
        fr, fr_z = _funding_zscore(funding, bar.close_time_ms)

        direction: str | None = None
        sl_dist = 0.0
        tp_mult = 2.0
        partial_tp_at_1r = False
        trail_be_at = 0.0
        max_hold = 48

        if strategy_id in ("S1_pullback_ema20_2r", "S2_pullback_ema20_partial"):
            # Trend Pullback to EMA20 in 4H trend direction
            if htf_bias == "bullish" and ema20 > ema50 and prev.low <= ema20 * 1.002 and bar.close > ema20 and bar.close > bar.open and rsi < 62:
                direction = "LONG"
                sl_dist = max(bar.close * 0.008, atr_px * 1.5)
            elif htf_bias == "bearish" and ema20 < ema50 and prev.high >= ema20 * 0.998 and bar.close < ema20 and bar.close < bar.open and rsi > 38:
                direction = "SHORT"
                sl_dist = max(bar.close * 0.008, atr_px * 1.5)
            tp_mult = 2.15 if strategy_id == "S1_pullback_ema20_2r" else 2.4
            partial_tp_at_1r = strategy_id == "S2_pullback_ema20_partial"
            trail_be_at = 1.0 if partial_tp_at_1r else 0.0

        elif strategy_id == "S3_bb_rsi_mean_reversion":
            # Fade 2.1-sigma BB + RSI extreme back to mean (1.4R target -> high win-rate design)
            if bar.low < bb_lo and bar.close > bb_lo and bar.close > bar.open and rsi <= 34:
                direction = "LONG"
                sl_dist = max(bar.close * 0.009, atr_px * 1.8)
            elif bar.high > bb_up and bar.close < bb_up and bar.close < bar.open and rsi >= 66:
                direction = "SHORT"
                sl_dist = max(bar.close * 0.009, atr_px * 1.8)
            tp_mult = 1.45
            max_hold = 36

        elif strategy_id in ("S4_funding_stretch_1.5r", "S5_funding_stretch_partial"):
            stretch = (bar.close - ema20) / atr_px
            if stretch <= -1.4 and fr_z <= -0.8 and bar.close > bar.open:
                direction = "LONG"
                sl_dist = max(bar.close * 0.009, atr_px * 1.7)
            elif stretch >= 1.4 and fr_z >= 0.8 and bar.close < bar.open:
                direction = "SHORT"
                sl_dist = max(bar.close * 0.009, atr_px * 1.7)
            tp_mult = 1.5 if strategy_id == "S4_funding_stretch_1.5r" else 2.2
            partial_tp_at_1r = strategy_id == "S5_funding_stretch_partial"
            trail_be_at = 1.0 if partial_tp_at_1r else 0.0

        elif strategy_id == "S6_trend_donchian_partial":
            win = perp_1h[i - 20 : i]
            avg_vol = sum(c.volume for c in win) / len(win)
            if bar.volume >= avg_vol * 1.15:
                if htf_bias == "bullish" and bar.close > max(c.high for c in win) and bar.close > bar.open:
                    direction = "LONG"
                    sl_dist = max(bar.close * 0.009, atr_px * 1.8)
                elif htf_bias == "bearish" and bar.close < min(c.low for c in win) and bar.close < bar.open:
                    direction = "SHORT"
                    sl_dist = max(bar.close * 0.009, atr_px * 1.8)
            tp_mult = 2.5
            partial_tp_at_1r = True
            trail_be_at = 1.0
            max_hold = 72

        elif strategy_id == "S7_spot_cvd_pullback_1.5r":
            # Pullback confirmed by Spot-leads-Perp CVD imbalance
            if htf_bias == "bullish" and prev.low <= ema20 * 1.003 and bar.close > ema20 and bar.close > bar.open:
                of = compute_causal_orderflow(perp_1h, spot_by_open, i, "LONG", funding, [])
                if of["spot_leads_perp_cvd"]:
                    direction = "LONG"
                    sl_dist = max(bar.close * 0.008, atr_px * 1.5)
            elif htf_bias == "bearish" and prev.high >= ema20 * 0.997 and bar.close < ema20 and bar.close < bar.open:
                of = compute_causal_orderflow(perp_1h, spot_by_open, i, "SHORT", funding, [])
                if of["spot_leads_perp_cvd"]:
                    direction = "SHORT"
                    sl_dist = max(bar.close * 0.008, atr_px * 1.5)
            tp_mult = 1.5
            partial_tp_at_1r = True
            trail_be_at = 1.0

        elif strategy_id == "S8_bb_squeeze_breakout_partial":
            # Low volatility squeeze (prior 10-bar avg BB width < 3.0%) breaking out with volume
            prev_bws = [_compute_bb([c.close for c in perp_1h[k - 20 : k + 1]], 20, 2.0)[3] for k in range(i - 6, i)]
            if min(prev_bws) < 2.8:
                avg_vol = sum(c.volume for c in perp_1h[i - 20 : i]) / 20.0
                if bar.volume >= avg_vol * 1.25:
                    if bar.close > bb_up and htf_bias != "bearish":
                        direction = "LONG"
                        sl_dist = max(bar.close * 0.008, atr_px * 1.6)
                    elif bar.close < bb_lo and htf_bias != "bullish":
                        direction = "SHORT"
                        sl_dist = max(bar.close * 0.008, atr_px * 1.6)
            tp_mult = 2.4
            partial_tp_at_1r = True
            trail_be_at = 1.0
            max_hold = 60

        if direction is None:
            i += 1
            continue

        is_long = direction == "LONG"
        fill_entry = bar.close * (1.0 + slip_one_way if is_long else 1.0 - slip_one_way)
        risk_usdt = equity * 0.01
        friction_px = fill_entry * (fee_rt + 2.0 * slip_one_way)
        qty = min((risk_usdt / (sl_dist + friction_px)), (equity * 5.0) / fill_entry)
        notional = qty * fill_entry

        active_sl = fill_entry - sl_dist if is_long else fill_entry + sl_dist
        tp1 = fill_entry + sl_dist if is_long else fill_entry - sl_dist
        tp_final = fill_entry + sl_dist * tp_mult if is_long else fill_entry - sl_dist * tp_mult

        remaining_qty = qty
        realized_gross = 0.0
        funding_pnl = 0.0
        tp1_hit = False
        exit_idx = min(end_idx - 1, i + max_hold)
        final_exit_px = perp_1h[exit_idx].close

        for j in range(i + 1, min(end_idx, i + max_hold + 1)):
            b = perp_1h[j]
            prev_close_ms = perp_1h[j - 1].close_time_ms
            for fp in funding:
                if prev_close_ms < fp.funding_time_ms <= b.close_time_ms:
                    pay = (remaining_qty * b.close) * fp.funding_rate
                    funding_pnl += -pay if is_long else pay

            if is_long:
                if b.low <= active_sl:
                    exit_idx = j
                    final_exit_px = active_sl * (1.0 - slip_one_way)
                    break
                if partial_tp_at_1r and not tp1_hit and b.high >= tp1:
                    half = remaining_qty * 0.5
                    realized_gross += (tp1 - fill_entry) * half
                    remaining_qty -= half
                    tp1_hit = True
                    active_sl = max(active_sl, fill_entry + 0.12 * sl_dist)
                if b.high >= tp_final:
                    exit_idx = j
                    final_exit_px = tp_final
                    break
                if not partial_tp_at_1r and trail_be_at > 0 and (b.close - fill_entry) / sl_dist >= trail_be_at:
                    active_sl = max(active_sl, fill_entry + 0.12 * sl_dist)
            else:
                if b.high >= active_sl:
                    exit_idx = j
                    final_exit_px = active_sl * (1.0 + slip_one_way)
                    break
                if partial_tp_at_1r and not tp1_hit and b.low <= tp1:
                    half = remaining_qty * 0.5
                    realized_gross += (fill_entry - tp1) * half
                    remaining_qty -= half
                    tp1_hit = True
                    active_sl = min(active_sl, fill_entry - 0.12 * sl_dist)
                if b.low <= tp_final:
                    exit_idx = j
                    final_exit_px = tp_final
                    break
                if not partial_tp_at_1r and trail_be_at > 0 and (fill_entry - b.close) / sl_dist >= trail_be_at:
                    active_sl = min(active_sl, fill_entry - 0.12 * sl_dist)

        rem_gross = (
            (final_exit_px - fill_entry) * remaining_qty
            if is_long
            else (fill_entry - final_exit_px) * remaining_qty
        )
        fees = notional * fee_rt
        net_pnl = realized_gross + rem_gross - fees + funding_pnl
        net_r = net_pnl / risk_usdt if risk_usdt > 0 else 0.0

        equity += net_pnl
        total_fees += fees
        total_funding += funding_pnl
        trades_r.append(net_r)
        trades_pnl.append(net_pnl)

        if equity > peak:
            peak = equity
        dd = ((peak - equity) / peak) * 100.0
        if dd > max_dd_pct:
            max_dd_pct = dd

        i = exit_idx + 1

    n_trades = len(trades_pnl)
    wins = [p for p in trades_pnl if p > 0]
    losses = [p for p in trades_pnl if p <= 0]
    gp = sum(wins)
    gl = abs(sum(losses))
    pf = gp / gl if gl > 0 else (99.0 if gp > 0 else 0.0)
    return {
        "trades": n_trades,
        "win_rate": round((len(wins) / n_trades) * 100.0, 2) if n_trades else 0.0,
        "pf": round(pf, 2),
        "avg_r": round(sum(trades_r) / n_trades, 3) if n_trades else 0.0,
        "net_pct": round(((equity - initial_equity) / initial_equity) * 100.0, 2),
        "max_dd": round(max_dd_pct, 2),
        "fees": round(total_fees, 2),
        "funding": round(total_funding, 2),
    }


def main() -> None:
    ds = load_or_download_dataset(DATA_DIR, symbol="BTCUSDT", days=365, interval="1h")
    perp_1h: list[Candle] = ds["perp_bars"]
    spot_by_open = {c.open_time_ms: c for c in ds["spot_bars"]}
    perp_4h: list[Candle] = ds["perp_4h"]
    funding: list[FundingPoint] = ds["funding"]

    # Split: first ~185 days In-Sample, last 180 days (4320 1h bars) strictly Out-of-Sample
    split_idx = max(60, len(perp_1h) - 180 * 24)

    strategies = [
        "S1_pullback_ema20_2r",
        "S2_pullback_ema20_partial",
        "S3_bb_rsi_mean_reversion",
        "S4_funding_stretch_1.5r",
        "S5_funding_stretch_partial",
        "S6_trend_donchian_partial",
        "S7_spot_cvd_pullback_1.5r",
        "S8_bb_squeeze_breakout_partial",
    ]

    report = []
    for sid in strategies:
        in_sample = _simulate_window(perp_1h, spot_by_open, perp_4h, funding, 55, split_idx, sid)
        oos_180d = _simulate_window(perp_1h, spot_by_open, perp_4h, funding, split_idx, len(perp_1h), sid)
        report.append({"strategy": sid, "in_sample_185d": in_sample, "oos_180d": oos_180d})

    out_path = DATA_DIR / "research_sweep_365d.json"
    out_path.write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(f"Dataset: {len(perp_1h)} 1H bars | IS: bars 55..{split_idx} | OOS (last 180d): bars {split_idx}..{len(perp_1h)}\n")
    print(f"{'STRATEGY':<32} | {'IS(185d) Win% PF Net%':<26} | {'OOS(180d) N Win% PF Net% DD%'}")
    print("-" * 96)
    for r in report:
        is_m = r["in_sample_185d"]
        oo = r["oos_180d"]
        print(
            f"{r['strategy']:<32} | "
            f"{is_m['win_rate']:>5.1f}% PF={is_m['pf']:<4.2f} {is_m['net_pct']:>+6.2f}%   | "
            f"N={oo['trades']:<3} {oo['win_rate']:>5.1f}% PF={oo['pf']:<4.2f} {oo['net_pct']:>+6.2f}% DD={oo['max_dd']:>4.1f}%"
        )


if __name__ == "__main__":
    main()
