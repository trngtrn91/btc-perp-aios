from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any

from engine.features.causal_smc import compute_causal_atr_pct, compute_ema_series
from engine.models import Candle, FundingPoint
from engine.providers.binance_rest import fetch_funding_history, fetch_klines

ROOT = Path(__file__).resolve().parent.parent.parent
DATA_DIR = ROOT / "data"


def load_or_download_4h_dataset(days: int = 365, refresh: bool = False) -> dict[str, Any]:
    hist_dir = DATA_DIR / "historical"
    hist_dir.mkdir(parents=True, exist_ok=True)
    cache_file = hist_dir / f"btcusdt_4h_cta_carry_{days}d.json"

    if cache_file.exists() and not refresh:
        raw = json.loads(cache_file.read_text(encoding="utf-8"))
        return {
            "perp_4h": [Candle(**c) for c in raw["perp_4h"]],
            "spot_4h": [Candle(**c) for c in raw["spot_4h"]],
            "funding": [FundingPoint(**f) for f in raw["funding"]],
        }

    now_ms = int(time.time() * 1000)
    perp_4h = fetch_klines("BTCUSDT", "4h", days=days + 35, market="perp", end_time_ms=now_ms)
    spot_4h = fetch_klines("BTCUSDT", "4h", days=days + 35, market="spot", end_time_ms=now_ms)
    funding = fetch_funding_history("BTCUSDT", days=days + 35, end_time_ms=now_ms)

    payload = {
        "downloaded_at_ms": now_ms,
        "perp_4h": [c.__dict__ for c in perp_4h],
        "spot_4h": [c.__dict__ for c in spot_4h],
        "funding": [f.__dict__ for f in funding],
    }
    cache_file.write_text(json.dumps(payload), encoding="utf-8")
    return {"perp_4h": perp_4h, "spot_4h": spot_4h, "funding": funding}


def run_cta_trend_4h(
    perp_4h: list[Candle],
    spot_by_open: dict[int, Candle],
    funding: list[FundingPoint],
    start_idx: int,
    end_idx: int,
    min_grade: str = "A",  # "ALL" | "A" | "A+"
    donchian_n: int = 24,  # 4 days on 4H
    atr_trail_mult: float = 3.0,
    risk_pct: float = 1.0,
    fee_rt: float = 0.0010,
    slip_one_way: float = 0.00015,
) -> dict[str, Any]:
    """
    Option 1: Strictly causal 4H Uncapped CTA Trend-Following with A / A+ quality gating.
    - NO fixed TP cap: rides multi-week BTC trends via wide 3.0x ATR Chandelier trailing stop.
    - Grade B (rejected when min_grade >= A): raw Donchian breakout without macro alignment / vol expansion.
    - Grade A: Donchian breakout + 4H EMA50/EMA150 macro trend alignment + vol >= 1.0x avg20 vol.
    - Grade A+: Grade A + 4H normalized Spot CVD confirms direction + non-extreme funding.
    """
    equity = 10000.0
    initial_equity = equity
    peak = equity
    max_dd_pct = 0.0
    trades: list[dict[str, Any]] = []
    rejected_low_grade = 0

    all_closes = [c.close for c in perp_4h]
    ema50 = compute_ema_series(all_closes, 50)
    ema150 = compute_ema_series(all_closes, 150)

    i = max(start_idx, 160)
    while i < end_idx - 1:
        bar = perp_4h[i]
        win = perp_4h[i - donchian_n : i]
        prior_high = max(c.high for c in win)
        prior_low = min(c.low for c in win)

        direction: str | None = None
        if bar.close > prior_high and bar.close > bar.open:
            direction = "LONG"
        elif bar.close < prior_low and bar.close < bar.open:
            direction = "SHORT"

        if direction is None:
            i += 1
            continue

        # Causal quality grading (B vs A vs A+)
        macro_aligned = (
            (direction == "LONG" and ema50[i] > ema150[i])
            or (direction == "SHORT" and ema50[i] < ema150[i])
        )
        avg_vol = sum(c.volume for c in win) / len(win)
        vol_ok = bar.volume >= avg_vol * 1.05

        spot_bars = [
            spot_by_open[perp_4h[k].open_time_ms]
            for k in range(i - 2, i + 1)
            if perp_4h[k].open_time_ms in spot_by_open
        ]
        spot_vol = sum(sb.volume for sb in spot_bars)
        spot_imb = (sum(sb.cvd_delta for sb in spot_bars) / spot_vol) if spot_vol > 0 else 0.0
        spot_confirms = (spot_imb > 0.0) if direction == "LONG" else (spot_imb < 0.0)

        latest_fr = 0.0
        for fp in reversed(funding):
            if fp.funding_time_ms <= bar.close_time_ms:
                latest_fr = fp.funding_rate
                break
        funding_sane = (latest_fr <= 0.0004) if direction == "LONG" else (latest_fr >= -0.0004)

        if macro_aligned and vol_ok and spot_confirms and funding_sane:
            grade = "A+"
        elif macro_aligned and vol_ok:
            grade = "A"
        else:
            grade = "B"

        allowed = (
            min_grade == "ALL"
            or (min_grade == "A" and grade in ("A", "A+"))
            or (min_grade == "A+" and grade == "A+")
        )
        if not allowed:
            rejected_low_grade += 1
            i += 1
            continue

        atr_pct = compute_causal_atr_pct(perp_4h, i, period=14)
        atr_px = bar.close * (atr_pct / 100.0)
        if atr_px <= 0:
            i += 1
            continue

        is_long = direction == "LONG"
        fill_entry = bar.close * (1.0 + slip_one_way if is_long else 1.0 - slip_one_way)
        init_sl_dist = max(bar.close * 0.015, atr_px * atr_trail_mult)
        trail_stop = fill_entry - init_sl_dist if is_long else fill_entry + init_sl_dist

        risk_usdt = equity * (risk_pct / 100.0)
        friction_px = fill_entry * (fee_rt + 2.0 * slip_one_way)
        qty = min(risk_usdt / (init_sl_dist + friction_px), (equity * 5.0) / fill_entry)
        notional = qty * fill_entry

        highest_since = fill_entry
        lowest_since = fill_entry
        exit_idx = end_idx - 1
        exit_price = perp_4h[exit_idx].close
        exit_reason = "END_OF_DATA"
        funding_pnl = 0.0

        for j in range(i + 1, end_idx):
            b = perp_4h[j]
            prev_close_ms = perp_4h[j - 1].close_time_ms
            for fp in funding:
                if prev_close_ms < fp.funding_time_ms <= b.close_time_ms:
                    pay = (qty * b.close) * fp.funding_rate
                    funding_pnl += -pay if is_long else pay

            if is_long:
                if b.low <= trail_stop:
                    exit_idx = j
                    exit_price = trail_stop * (1.0 - slip_one_way)
                    exit_reason = "TRAIL_STOP"
                    break
                if b.high > highest_since:
                    highest_since = b.high
                cur_atr = b.close * (compute_causal_atr_pct(perp_4h, j, 14) / 100.0)
                new_stop = highest_since - max(b.close * 0.015, cur_atr * atr_trail_mult)
                if new_stop > trail_stop:
                    trail_stop = new_stop
            else:
                if b.high >= trail_stop:
                    exit_idx = j
                    exit_price = trail_stop * (1.0 + slip_one_way)
                    exit_reason = "TRAIL_STOP"
                    break
                if b.low < lowest_since:
                    lowest_since = b.low
                cur_atr = b.close * (compute_causal_atr_pct(perp_4h, j, 14) / 100.0)
                new_stop = lowest_since + max(b.close * 0.015, cur_atr * atr_trail_mult)
                if new_stop < trail_stop:
                    trail_stop = new_stop

        gross_pnl = (exit_price - fill_entry) * qty if is_long else (fill_entry - exit_price) * qty
        fees = notional * fee_rt
        net_pnl = gross_pnl - fees + funding_pnl
        net_r = net_pnl / risk_usdt if risk_usdt > 0 else 0.0
        equity += net_pnl
        if equity > peak:
            peak = equity
        dd = ((peak - equity) / peak) * 100.0
        if dd > max_dd_pct:
            max_dd_pct = dd

        trades.append(
            {
                "grade": grade,
                "direction": direction,
                "opened_at_ms": bar.close_time_ms,
                "closed_at_ms": perp_4h[exit_idx].close_time_ms,
                "entry": round(fill_entry, 2),
                "exit": round(exit_price, 2),
                "net_pnl": round(net_pnl, 2),
                "net_r": round(net_r, 3),
                "fees": round(fees, 2),
                "funding": round(funding_pnl, 2),
                "exit_reason": exit_reason,
            }
        )
        i = exit_idx + 1

    n = len(trades)
    wins = [t for t in trades if t["net_pnl"] > 0]
    losses = [t for t in trades if t["net_pnl"] <= 0]
    gp = sum(t["net_pnl"] for t in wins)
    gl = abs(sum(t["net_pnl"] for t in losses))
    pf = gp / gl if gl > 0 else (99.0 if gp > 0 else 0.0)
    return {
        "trades": n,
        "rejected_low_grade": rejected_low_grade,
        "win_rate": round((len(wins) / n) * 100.0, 2) if n else 0.0,
        "pf": round(pf, 2),
        "avg_r": round(sum(t["net_r"] for t in trades) / n, 3) if n else 0.0,
        "best_r": round(max((t["net_r"] for t in trades), default=0.0), 2),
        "net_pct": round(((equity - initial_equity) / initial_equity) * 100.0, 2),
        "max_dd": round(max_dd_pct, 2),
        "total_fees": round(sum(t["fees"] for t in trades), 2),
        "total_funding": round(sum(t["funding"] for t in trades), 2),
        "trade_list": trades,
    }


def run_funding_carry(
    funding: list[FundingPoint],
    start_ms: int,
    end_ms: int,
    entry_8h_rate: float = 0.00010,  # 0.01% per 8h (~10.95% APR)
    exit_8h_rate: float = 0.00003,
    combined_rt_fee_pct: float = 0.08,  # Maker-limit entry+exit across Spot + Perp (0.02% x 4 legs)
    capital_utilization: float = 0.80,  # 80% notional (40% spot + 40% perp margin = safe 1x-2x hedge)
) -> dict[str, Any]:
    """
    Option 2: Delta-Neutral Funding Rate Carry (Long Spot + Short Perp, equal BTC qty).
    - Zero directional BTC risk; collects positive 8h funding when rolling 24h avg funding >= entry_8h_rate.
    - Exits cleanly when 24h avg funding drops <= exit_8h_rate.
    """
    pts = [f for f in funding if start_ms <= f.funding_time_ms <= end_ms]
    equity = 10000.0
    initial_equity = equity
    peak = equity
    max_dd_pct = 0.0
    in_pos = False
    pos_notional = 0.0
    cycle_funding = 0.0
    cycle_fees = 0.0
    cycles: list[dict[str, Any]] = []

    for idx in range(3, len(pts)):
        cur = pts[idx]
        avg_24h = sum(pts[k].funding_rate for k in range(idx - 3, idx)) / 3.0

        if not in_pos:
            if avg_24h >= entry_8h_rate:
                in_pos = True
                # Split equity: 50% Spot + 50% Perp collateral at 1x -> notional = 0.5 * equity * util
                # Using 2x isolated on perp leg lets notional = ~0.66 * equity safely
                pos_notional = equity * capital_utilization
                entry_fee = pos_notional * (combined_rt_fee_pct / 100.0) * 0.5
                cycle_fees = entry_fee
                cycle_funding = 0.0
                equity -= entry_fee
        else:
            # Collect actual 8h funding on short perp leg
            earned = pos_notional * cur.funding_rate
            cycle_funding += earned
            equity += earned

            if equity > peak:
                peak = equity
            dd = ((peak - equity) / peak) * 100.0
            if dd > max_dd_pct:
                max_dd_pct = dd

            if avg_24h <= exit_8h_rate or idx == len(pts) - 1:
                exit_fee = pos_notional * (combined_rt_fee_pct / 100.0) * 0.5
                cycle_fees += exit_fee
                equity -= exit_fee
                net = cycle_funding - cycle_fees
                cycles.append({"net_pnl": round(net, 2), "funding": round(cycle_funding, 2), "fees": round(cycle_fees, 2)})
                in_pos = False

    n = len(cycles)
    wins = [c for c in cycles if c["net_pnl"] > 0]
    losses = [c for c in cycles if c["net_pnl"] <= 0]
    gp = sum(c["net_pnl"] for c in wins)
    gl = abs(sum(c["net_pnl"] for c in losses))
    pf = gp / gl if gl > 0 else (99.0 if gp > 0 else 0.0)
    return {
        "cycles": n,
        "win_rate": round((len(wins) / n) * 100.0, 2) if n else 0.0,
        "pf": round(pf, 2),
        "net_pct": round(((equity - initial_equity) / initial_equity) * 100.0, 2),
        "max_dd": round(max_dd_pct, 2),
        "total_funding": round(sum(c["funding"] for c in cycles), 2),
        "total_fees": round(sum(c["fees"] for c in cycles), 2),
    }


def main() -> None:
    ds = load_or_download_4h_dataset(days=365)
    perp_4h: list[Candle] = ds["perp_4h"]
    spot_by_open = {c.open_time_ms: c for c in ds["spot_4h"]}
    funding: list[FundingPoint] = ds["funding"]

    # Last 180 days = 180 * 6 = 1080 4H bars (strict OOS); prior ~185 days = IS
    oos_bars = 180 * 6
    split_idx = max(165, len(perp_4h) - oos_bars)
    is_start_ms = perp_4h[160].close_time_ms
    split_ms = perp_4h[split_idx].close_time_ms
    end_ms = perp_4h[-1].close_time_ms

    print(f"4H Dataset: {len(perp_4h)} bars | IS: 160..{split_idx} (~185d) | OOS: {split_idx}..{len(perp_4h)} (180d)\n")

    print("=== OPTION 1: 4H UNCAPPED CTA TREND-FOLLOWING (A / A+ FILTERING) ===")
    cta_results = {}
    for grade in ("ALL", "A", "A+"):
        is_r = run_cta_trend_4h(perp_4h, spot_by_open, funding, 160, split_idx, min_grade=grade)
        oo_r = run_cta_trend_4h(perp_4h, spot_by_open, funding, split_idx, len(perp_4h), min_grade=grade)
        cta_results[grade] = {"is_185d": is_r, "oos_180d": oo_r}
        print(
            f"Grade {grade:<3} | IS(185d): N={is_r['trades']:<2} Win={is_r['win_rate']:>5.1f}% PF={is_r['pf']:<5.2f} Net={is_r['net_pct']:>+6.2f}% DD={is_r['max_dd']:>4.1f}% "
            f"| OOS(180d): N={oo_r['trades']:<2} Win={oo_r['win_rate']:>5.1f}% PF={oo_r['pf']:<5.2f} Net={oo_r['net_pct']:>+6.2f}% Best={oo_r['best_r']:>+4.1f}R DD={oo_r['max_dd']:>4.1f}% (vetoed={oo_r['rejected_low_grade']})"
        )

    print("\n=== OPTION 2: DELTA-NEUTRAL FUNDING CARRY (LONG SPOT + SHORT PERP) ===")
    carry_results = {}
    for label, entry_r, fee_pct in [
        ("Carry A (Maker 0.08% RT, >=0.008%/8h)", 0.00008, 0.08),
        ("Carry A+ (Maker 0.08% RT, >=0.012%/8h)", 0.00012, 0.08),
        ("Carry A (Taker 0.20% RT, >=0.010%/8h)", 0.00010, 0.20),
    ]:
        is_c = run_funding_carry(funding, is_start_ms, split_ms, entry_8h_rate=entry_r, combined_rt_fee_pct=fee_pct)
        oo_c = run_funding_carry(funding, split_ms, end_ms, entry_8h_rate=entry_r, combined_rt_fee_pct=fee_pct)
        carry_results[label] = {"is_185d": is_c, "oos_180d": oo_c}
        print(
            f"{label:<40} | IS(185d): C={is_c['cycles']:<2} Win={is_c['win_rate']:>5.1f}% PF={is_c['pf']:<5.2f} Net={is_c['net_pct']:>+5.2f}% DD={is_c['max_dd']:>4.2f}% "
            f"| OOS(180d): C={oo_c['cycles']:<2} Win={oo_c['win_rate']:>5.1f}% PF={oo_c['pf']:<5.2f} Net={oo_c['net_pct']:>+5.2f}% DD={oo_c['max_dd']:>4.2f}%"
        )

    (DATA_DIR / "cta_carry_365d.json").write_text(
        json.dumps({"cta": cta_results, "carry": carry_results}, indent=2), encoding="utf-8"
    )


if __name__ == "__main__":
    main()
