from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from engine.features.causal_smc import compute_causal_atr_pct, compute_ema_series, compute_htf_bias
from engine.features.strategies import _funding_zscore
from engine.features.volume_profile import BarLevels, build_causal_vp_series
from engine.models import Candle, FundingPoint
from engine.providers.binance_rest import load_or_download_dataset

ROOT = Path(__file__).resolve().parent.parent.parent
DATA_DIR = ROOT / "data"


def _nearest_target(
    entry: float,
    direction: str,
    sl_dist: float,
    candidates: list[float],
    min_r: float = 1.6,
    max_r: float = 3.5,
    fallback_r: float = 2.1,
) -> float:
    """Pick nearest structural HVN / nPOC / VA-edge target within [min_r, max_r] R; fallback otherwise."""
    valid: list[float] = []
    for px in candidates:
        dist = (px - entry) if direction == "LONG" else (entry - px)
        r = dist / sl_dist if sl_dist > 0 else 0.0
        if min_r <= r <= max_r:
            valid.append(px)
    if valid:
        return min(valid, key=lambda p: abs(p - entry))
    return entry + sl_dist * fallback_r if direction == "LONG" else entry - sl_dist * fallback_r


def simulate_setup(
    perp_1h: list[Candle],
    perp_4h: list[Candle],
    funding: list[FundingPoint],
    vp_series: list[BarLevels],
    start_idx: int,
    end_idx: int,
    setup_name: str,
    max_trades_per_week: int = 5,
    fee_rt: float = 0.0010,
    slip_one_way: float = 0.00015,
) -> dict[str, Any]:
    """
    Strictly causal 1H simulation with:
    - Volume Profile location & nPOC/HVN targets
    - Funding crowding regime overlay (0.5x size when trading with extreme funding crowd)
    - Hard weekly trade cap (max_trades_per_week)
    """
    equity = 10000.0
    initial_equity = equity
    peak = equity
    max_dd = 0.0
    pnls: list[float] = []
    rs: list[float] = []
    week_counts: dict[tuple[int, int], int] = {}

    closes = [c.close for c in perp_1h]
    ema20 = compute_ema_series(closes, 20)
    ema50 = compute_ema_series(closes, 50)

    i = max(start_idx, 180)
    while i < end_idx - 1:
        b = perp_1h[i]
        prev = perp_1h[i - 1]
        lvl = vp_series[i]
        dt = datetime.fromtimestamp(b.close_time_ms / 1000, tz=timezone.utc)
        wk = dt.isocalendar()[:2]
        if week_counts.get(wk, 0) >= max_trades_per_week:
            i += 1
            continue

        atr_pct = compute_causal_atr_pct(perp_1h, i, 14)
        atr_px = b.close * (atr_pct / 100.0)
        if atr_px <= 0 or lvl.prior_day is None or lvl.prior_week is None:
            i += 1
            continue

        htf_bias = compute_htf_bias(perp_4h, b.close_time_ms)
        _, fr_z = _funding_zscore(funding, b.close_time_ms)

        direction: str | None = None
        sl_dist = 0.0
        tp_price = 0.0
        trail_mode = False
        max_hold = 60

        if setup_name == "VP_80pct_rule":
            # Prior-week (or prior-day) Value Area Re-Entry ("80% Rule"):
            # Previous bar closed OUTSIDE VA, current bar closes firmly BACK INSIDE VA -> target opposite VA edge or nPOC
            va = lvl.prior_week
            if prev.close < va.val and b.close > va.val and b.close > b.open:
                direction = "LONG"
                sl_dist = max(b.close * 0.008, (b.close - min(b.low, prev.low)) + 0.25 * atr_px)
                tp_price = _nearest_target(
                    b.close, "LONG", sl_dist, [va.poc, va.vah, *lvl.naked_pocs], min_r=1.5, max_r=3.5, fallback_r=2.0
                )
            elif prev.close > va.vah and b.close < va.vah and b.close < b.open:
                direction = "SHORT"
                sl_dist = max(b.close * 0.008, (max(b.high, prev.high) - b.close) + 0.25 * atr_px)
                tp_price = _nearest_target(
                    b.close, "SHORT", sl_dist, [va.poc, va.val, *lvl.naked_pocs], min_r=1.5, max_r=3.5, fallback_r=2.0
                )

        elif setup_name == "AVWAP_pullback_VP":
            # Weekly Anchored VWAP pullback on declining volume in 4H trend, targeting next HVN / nPOC
            avg_vol = sum(c.volume for c in perp_1h[i - 20 : i]) / 20.0
            declining_pullback_vol = prev.volume < avg_vol * 1.05
            wvwap = lvl.weekly_vwap
            if (
                htf_bias == "bullish"
                and ema20[i] > ema50[i]
                and declining_pullback_vol
                and prev.low <= wvwap * 1.003
                and b.close > wvwap
                and b.close > b.open
            ):
                direction = "LONG"
                sl_dist = max(b.close * 0.009, atr_px * 1.8)
                targets = [*lvl.prior_week.hvns, *lvl.prior_day.hvns, *lvl.naked_pocs]
                tp_price = _nearest_target(b.close, "LONG", sl_dist, targets, min_r=1.8, max_r=4.0, fallback_r=2.3)
            elif (
                htf_bias == "bearish"
                and ema20[i] < ema50[i]
                and declining_pullback_vol
                and prev.high >= wvwap * 0.997
                and b.close < wvwap
                and b.close < b.open
            ):
                direction = "SHORT"
                sl_dist = max(b.close * 0.009, atr_px * 1.8)
                targets = [*lvl.prior_week.hvns, *lvl.prior_day.hvns, *lvl.naked_pocs]
                tp_price = _nearest_target(b.close, "SHORT", sl_dist, targets, min_r=1.8, max_r=4.0, fallback_r=2.3)

        elif setup_name == "VP_sweep_at_HVN_VAL":
            # Sweep-reclaim GATED by Volume Profile location (only fires near prior-week VAL/VAH/POC)
            va = lvl.prior_week
            near_long_zone = any(abs(b.low - z) / b.close <= 0.008 for z in (va.val, va.poc, lvl.prior_day.val))
            near_short_zone = any(abs(b.high - z) / b.close <= 0.008 for z in (va.vah, va.poc, lvl.prior_day.vah))
            win = perp_1h[i - 16 : i]
            if htf_bias != "bearish" and near_long_zone and b.low < min(c.low for c in win) and b.close > min(c.low for c in win) and b.close > b.open:
                direction = "LONG"
                sl_dist = max(b.close * 0.009, (b.close - b.low) + 0.3 * atr_px)
                targets = [va.vah, va.poc, *lvl.naked_pocs]
                tp_price = _nearest_target(b.close, "LONG", sl_dist, targets, min_r=1.8, max_r=3.8, fallback_r=2.2)
            elif htf_bias != "bullish" and near_short_zone and b.high > max(c.high for c in win) and b.close < max(c.high for c in win) and b.close < b.open:
                direction = "SHORT"
                sl_dist = max(b.close * 0.009, (b.high - b.close) + 0.3 * atr_px)
                targets = [va.val, va.poc, *lvl.naked_pocs]
                tp_price = _nearest_target(b.close, "SHORT", sl_dist, targets, min_r=1.8, max_r=3.8, fallback_r=2.2)

        elif setup_name == "AVWAP_trend_trail":
            # Weekly AVWAP pullback + uncapped 2.8x ATR trailing stop (combines AVWAP entry with CTA runner exit)
            wvwap = lvl.weekly_vwap
            if htf_bias == "bullish" and ema20[i] > ema50[i] and prev.low <= wvwap * 1.004 and b.close > wvwap and b.close > b.open:
                direction = "LONG"
                sl_dist = max(b.close * 0.012, atr_px * 2.5)
                trail_mode = True
                max_hold = 144
            elif htf_bias == "bearish" and ema20[i] < ema50[i] and prev.high >= wvwap * 0.996 and b.close < wvwap and b.close < b.open:
                direction = "SHORT"
                sl_dist = max(b.close * 0.012, atr_px * 2.5)
                trail_mode = True
                max_hold = 144

        if direction is None:
            i += 1
            continue

        # Funding crowding regime overlay: cut risk 0.5x when trading WITH crowded funding extreme
        is_long = direction == "LONG"
        with_crowd = (is_long and fr_z >= 1.5) or (not is_long and fr_z <= -1.5)
        risk_mult = 0.5 if with_crowd else 1.0

        fill_entry = b.close * (1.0 + slip_one_way if is_long else 1.0 - slip_one_way)
        risk_usdt = equity * 0.01 * risk_mult
        friction_px = fill_entry * (fee_rt + 2.0 * slip_one_way)
        qty = min(risk_usdt / (sl_dist + friction_px), (equity * 5.0) / fill_entry)
        notional = qty * fill_entry

        active_sl = fill_entry - sl_dist if is_long else fill_entry + sl_dist
        h_s = fill_entry
        l_s = fill_entry
        exit_idx = min(end_idx - 1, i + max_hold)
        exit_px = perp_1h[exit_idx].close
        funding_pnl = 0.0

        for j in range(i + 1, min(end_idx, i + max_hold + 1)):
            bj = perp_1h[j]
            prev_ms = perp_1h[j - 1].close_time_ms
            for fp in funding:
                if prev_ms < fp.funding_time_ms <= bj.close_time_ms:
                    p = (qty * bj.close) * fp.funding_rate
                    funding_pnl += -p if is_long else p

            if is_long:
                if bj.low <= active_sl:
                    exit_idx = j
                    exit_px = active_sl * (1.0 - slip_one_way)
                    break
                if not trail_mode and bj.high >= tp_price:
                    exit_idx = j
                    exit_px = tp_price
                    break
                if trail_mode:
                    h_s = max(h_s, bj.high)
                    ca = bj.close * (compute_causal_atr_pct(perp_1h, j, 14) / 100.0)
                    active_sl = max(active_sl, h_s - max(bj.close * 0.012, ca * 2.8))
            else:
                if bj.high >= active_sl:
                    exit_idx = j
                    exit_px = active_sl * (1.0 + slip_one_way)
                    break
                if not trail_mode and bj.low <= tp_price:
                    exit_idx = j
                    exit_px = tp_price
                    break
                if trail_mode:
                    l_s = min(l_s, bj.low)
                    ca = bj.close * (compute_causal_atr_pct(perp_1h, j, 14) / 100.0)
                    active_sl = min(active_sl, l_s + max(bj.close * 0.012, ca * 2.8))

        gross = (exit_px - fill_entry) * qty if is_long else (fill_entry - exit_px) * qty
        net = gross - (notional * fee_rt) + funding_pnl
        equity += net
        peak = max(peak, equity)
        max_dd = max(max_dd, ((peak - equity) / peak) * 100.0)
        pnls.append(net)
        rs.append(net / risk_usdt if risk_usdt > 0 else 0.0)
        week_counts[wk] = week_counts.get(wk, 0) + 1
        i = exit_idx + 1

    n = len(pnls)
    weeks = max(1.0, (end_idx - start_idx) / (24.0 * 7.0))
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x <= 0]
    pf = sum(wins) / abs(sum(losses)) if losses else (99.0 if wins else 0.0)
    return {
        "trades": n,
        "per_week": round(n / weeks, 2),
        "win_rate": round((len(wins) / n) * 100.0, 1) if n else 0.0,
        "pf": round(pf, 2),
        "avg_r": round(sum(rs) / n, 2) if n else 0.0,
        "net_pct": round(((equity - initial_equity) / initial_equity) * 100.0, 2),
        "max_dd": round(max_dd, 1),
    }


def main() -> None:
    setups = ["VP_80pct_rule", "AVWAP_pullback_VP", "VP_sweep_at_HVN_VAL", "AVWAP_trend_trail"]
    all_out: dict[str, Any] = {}

    for sym in ("BTCUSDT", "ETHUSDT"):
        ds = load_or_download_dataset(DATA_DIR, symbol=sym, days=365, interval="1h")
        perp_1h: list[Candle] = ds["perp_bars"]
        perp_4h: list[Candle] = ds["perp_4h"]
        funding: list[FundingPoint] = ds["funding"]
        vp = build_causal_vp_series(perp_1h, bins=36)
        split = max(200, len(perp_1h) - 180 * 24)

        print(f"\n=== {sym} (1H, 365d: IS 185d | OOS 180d, max 5/wk, funding-crowd 0.5x) ===")
        all_out[sym] = {}
        for s in setups:
            is_r = simulate_setup(perp_1h, perp_4h, funding, vp, 180, split, s)
            oo_r = simulate_setup(perp_1h, perp_4h, funding, vp, split, len(perp_1h), s)
            all_out[sym][s] = {"is_185d": is_r, "oos_180d": oo_r}
            print(
                f"  {s:<22} | IS: N={is_r['trades']:<3} ({is_r['per_week']}/wk) Win={is_r['win_rate']:>4.1f}% PF={is_r['pf']:<4.2f} Net={is_r['net_pct']:>+6.2f}% DD={is_r['max_dd']:>4.1f}% "
                f"| OOS: N={oo_r['trades']:<3} ({oo_r['per_week']}/wk) Win={oo_r['win_rate']:>4.1f}% PF={oo_r['pf']:<4.2f} AvgR={oo_r['avg_r']:>+5.2f} Net={oo_r['net_pct']:>+6.2f}% DD={oo_r['max_dd']:>4.1f}%"
            )

    (DATA_DIR / "vp_avwap_365d.json").write_text(json.dumps(all_out, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
