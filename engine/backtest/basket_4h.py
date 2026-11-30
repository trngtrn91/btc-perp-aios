from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from engine.features.causal_smc import (
    compute_causal_atr_pct,
    compute_ema_series,
    compute_stoch_rsi_kd,
)
from engine.features.strategies import _funding_zscore
from engine.models import Candle, FundingPoint
from engine.providers.binance_rest import fetch_funding_history, fetch_klines

ROOT = Path(__file__).resolve().parent.parent.parent
DATA_DIR = ROOT / "data"
PRIORITY_MAJORS = [
    "BTCUSDT",
    "ETHUSDT",
]
CORE_SYMBOLS = [
    "BTCUSDT",
    "ETHUSDT",
    "SOLUSDT",
    "BNBUSDT",
    "XRPUSDT",
    "LINKUSDT",
]
SATELLITE_SYMBOLS = [
    "ZECUSDT",
    "1000PEPEUSDT",
]
SPOT_SYMBOL_MAP = {
    "1000PEPEUSDT": "PEPEUSDT",
}
UNIVERSE = [*CORE_SYMBOLS, *SATELLITE_SYMBOLS]


def load_4h_symbol(sym: str, days: int = 365) -> dict[str, Any]:
    hist_dir = DATA_DIR / "historical"
    hist_dir.mkdir(parents=True, exist_ok=True)
    cache = hist_dir / f"{sym.lower()}_4h_cta_carry_{days}d.json"
    if cache.exists():
        raw = json.loads(cache.read_text(encoding="utf-8"))
        return {
            "perp_4h": [Candle(**c) for c in raw["perp_4h"]],
            "spot_map": {c["open_time_ms"]: Candle(**c) for c in raw["spot_4h"]},
            "funding": [FundingPoint(**f) for f in raw["funding"]],
        }
    now_ms = int(time.time() * 1000)
    spot_sym = SPOT_SYMBOL_MAP.get(sym, sym)
    perp = fetch_klines(sym, "4h", days=days + 35, market="perp", end_time_ms=now_ms)
    spot = fetch_klines(spot_sym, "4h", days=days + 35, market="spot", end_time_ms=now_ms)
    fr = fetch_funding_history(sym, days=days + 35, end_time_ms=now_ms)
    cache.write_text(
        json.dumps(
            {
                "downloaded_at_ms": now_ms,
                "perp_4h": [c.__dict__ for c in perp],
                "spot_4h": [c.__dict__ for c in spot],
                "funding": [f.__dict__ for f in fr],
            }
        ),
        encoding="utf-8",
    )
    return {
        "perp_4h": perp,
        "spot_map": {c.open_time_ms: c for c in spot},
        "funding": fr,
    }


def _causal_vp_va(candles: list[Candle], idx: int, lookback: int = 42, bins: int = 28) -> tuple[float, float]:
    win = candles[idx - lookback : idx]
    lo = min(c.low for c in win)
    hi = max(c.high for c in win)
    if hi <= lo:
        return hi, lo
    step = (hi - lo) / bins
    vb = [0.0] * bins
    for c in win:
        b_lo = max(0, min(bins - 1, int((c.low - lo) / step)))
        b_hi = max(0, min(bins - 1, int((c.high - lo) / step)))
        share = c.volume / ((b_hi - b_lo) + 1)
        for b in range(b_lo, b_hi + 1):
            vb[b] += share
    poc_i = max(range(bins), key=lambda k: vb[k])
    target = sum(vb) * 0.70
    acc = vb[poc_i]
    l_i = r_i = poc_i
    while acc < target and (l_i > 0 or r_i < bins - 1):
        lv = vb[l_i - 1] if l_i > 0 else -1.0
        rv = vb[r_i + 1] if r_i < bins - 1 else -1.0
        if rv >= lv and r_i < bins - 1:
            r_i += 1
            acc += vb[r_i]
        elif l_i > 0:
            l_i -= 1
            acc += vb[l_i]
        else:
            break
    return lo + (r_i + 1) * step, lo + l_i * step


def simulate_portfolio(
    datasets: dict[str, dict[str, Any]],
    start_ms: int,
    end_ms: int,
    max_concurrent: int = 3,
    max_per_week: int = 5,
    risk_pct: float = 1.0,
    enable_wick_sleeve: bool = True,
    max_wick_slots: int = 2,
    wick_risk_pct: float = 0.5,
    fee_rt: float = 0.0010,
    slip_one_way: float = 0.00015,
) -> dict[str, Any]:
    """
    True shared-equity multi-asset 4H Dual-Engine portfolio simulation (`cta-wick-4h-v3.1`):
    - Sleeve A (CTA): 4H Donchian breakout + EMA50/150 + Vol >= 1.05x + 4H Spot CVD + Outside 7d VAH/VAL
      + StochRSI NOT_PINNED_95 exhaustion guard + 3-Leg Pyramid (50/30/20) + 3.0x ATR trail
    - Sleeve B (WICK): Independent 2-slot Trend Liquidation Wick (>=50% wick, range>=0.9x ATR, top/bottom 35% close)
      + StochRSI flush (<=25 / >=75) + 4H Spot CVD + 3.0x ATR trail at 0.5% risk
    """
    # Precompute EMAs, StochRSI, and bar lookup by close_time_ms
    sym_state: dict[str, dict[str, Any]] = {}
    all_times: set[int] = set()
    for sym, ds in datasets.items():
        perp: list[Candle] = ds["perp_4h"]
        closes = [c.close for c in perp]
        ema50 = compute_ema_series(closes, 50)
        ema150 = compute_ema_series(closes, 150)
        stoch_k, stoch_d = compute_stoch_rsi_kd(closes)
        idx_by_ms = {c.close_time_ms: idx for idx, c in enumerate(perp)}
        sym_state[sym] = {
            "perp": perp,
            "spot_map": ds["spot_map"],
            "funding": ds["funding"],
            "ema50": ema50,
            "ema150": ema150,
            "stoch_k": stoch_k,
            "stoch_d": stoch_d,
            "idx_by_ms": idx_by_ms,
        }
        for c in perp:
            if start_ms <= c.close_time_ms <= end_ms:
                all_times.add(c.close_time_ms)

    timeline = sorted(all_times)
    equity = 10000.0
    initial_equity = equity
    peak = equity
    max_dd = 0.0
    open_positions: dict[str, dict[str, Any]] = {}
    week_counts: dict[tuple[int, int], int] = {}
    closed_trades: list[dict[str, Any]] = []
    equity_curve: list[dict[str, Any]] = [{"timestamp_ms": timeline[0], "equity": round(equity, 2)}] if timeline else []
    per_sym_pnls: dict[str, list[float]] = {s: [] for s in datasets}
    sleeve_counts: dict[str, int] = {"CTA": 0, "WICK": 0}

    for ts in timeline:
        dt = datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
        wk = dt.isocalendar()[:2]

        # 1. Manage open positions (3-leg pyramid fills, funding, trailing stops, exits)
        to_close: list[str] = []
        for pos_key, pos in open_positions.items():
            sym = pos["symbol"]
            st = sym_state[sym]
            idx = st["idx_by_ms"].get(ts)
            if idx is None or idx < 1:
                continue
            b: Candle = st["perp"][idx]
            prev_ms = st["perp"][idx - 1].close_time_ms

            # Fill pending pyramid legs (+30% at +0.8R, +20% at +1.6R) on confirmed trend continuation
            for leg in pos["pending_legs"]:
                if not leg["filled"]:
                    triggered = (pos["is_long"] and b.high >= leg["px"]) or (
                        (not pos["is_long"]) and b.low <= leg["px"]
                    )
                    if triggered:
                        leg["filled"] = True
                        new_qty = pos["qty"] + leg["qty"]
                        pos["entry"] = (pos["entry"] * pos["qty"] + leg["px"] * leg["qty"]) / new_qty
                        pos["qty"] = new_qty
                        pos["notional"] += leg["qty"] * leg["px"]
                        pos["legs_filled"] += 1

            for fp in st["funding"]:
                if prev_ms < fp.funding_time_ms <= b.close_time_ms:
                    pay = (pos["qty"] * b.close) * fp.funding_rate
                    pos["funding_pnl"] += -pay if pos["is_long"] else pay

            hit = False
            exit_px = b.close
            if pos["is_long"]:
                if b.low <= pos["trail_stop"]:
                    hit = True
                    exit_px = pos["trail_stop"] * (1.0 - slip_one_way)
                else:
                    pos["extreme"] = max(pos["extreme"], b.high)
                    cur_atr = b.close * (compute_causal_atr_pct(st["perp"], idx, 14) / 100.0)
                    pos["trail_stop"] = max(
                        pos["trail_stop"], pos["extreme"] - max(b.close * 0.015, cur_atr * 3.0)
                    )
            else:
                if b.high >= pos["trail_stop"]:
                    hit = True
                    exit_px = pos["trail_stop"] * (1.0 + slip_one_way)
                else:
                    pos["extreme"] = min(pos["extreme"], b.low)
                    cur_atr = b.close * (compute_causal_atr_pct(st["perp"], idx, 14) / 100.0)
                    pos["trail_stop"] = min(
                        pos["trail_stop"], pos["extreme"] + max(b.close * 0.015, cur_atr * 3.0)
                    )

            if hit or ts == timeline[-1]:
                gross = (
                    (exit_px - pos["entry"]) * pos["qty"]
                    if pos["is_long"]
                    else (pos["entry"] - exit_px) * pos["qty"]
                )
                fees = pos["notional"] * fee_rt
                net = gross - fees + pos["funding_pnl"]
                net_r = net / pos["risk_usdt"] if pos["risk_usdt"] > 0 else 0.0
                equity += net
                peak = max(peak, equity)
                max_dd = max(max_dd, ((peak - equity) / peak) * 100.0)
                sleeve_name = pos.get("sleeve", "CTA")
                sleeve_counts[sleeve_name] = sleeve_counts.get(sleeve_name, 0) + 1
                closed_trades.append(
                    {
                        "trade_id": f"b4h_{len(closed_trades) + 1:04d}",
                        "sleeve": sleeve_name,
                        "symbol": sym,
                        "direction": "LONG" if pos["is_long"] else "SHORT",
                        "legs_filled": pos["legs_filled"],
                        "opened_at_ms": pos["opened_at_ms"],
                        "closed_at_ms": ts,
                        "entry": round(pos["entry"], 6),
                        "exit": round(exit_px, 6),
                        "net_pnl": round(net, 2),
                        "net_r": round(net_r, 2),
                        "fees": round(fees, 2),
                        "funding": round(pos["funding_pnl"], 2),
                        "equity_after": round(equity, 2),
                        "exit_reason": "TRAIL_STOP" if hit else "END_OF_DATA",
                    }
                )
                equity_curve.append({"timestamp_ms": ts, "equity": round(equity, 2)})
                per_sym_pnls[sym].append(net)
                to_close.append(pos_key)

        for pos_key in to_close:
            del open_positions[pos_key]

        # 2A. Scan Sleeve A: Breakout CTA + StochRSI NOT_PINNED_95 guard
        if ts == timeline[-1]:
            break
        for sym in UNIVERSE:
            if sym in open_positions:
                continue

            is_priority_major = sym in PRIORITY_MAJORS
            is_satellite = sym in SATELLITE_SYMBOLS
            open_core = sum(
                1 for p in open_positions.values() if p.get("sleeve") == "CTA" and p["symbol"] in CORE_SYMBOLS
            )
            open_sat = sum(
                1 for p in open_positions.values() if p.get("sleeve") == "CTA" and p["symbol"] in SATELLITE_SYMBOLS
            )

            if is_satellite:
                if open_sat >= 1:
                    continue
            else:
                if not is_priority_major and open_core >= max_concurrent:
                    continue
                if is_priority_major and open_core >= max_concurrent + 1:
                    continue
                if not is_priority_major and week_counts.get(wk, 0) >= max_per_week:
                    continue

            st = sym_state[sym]
            idx = st["idx_by_ms"].get(ts)
            if idx is None or idx < 160:
                continue
            perp = st["perp"]
            b = perp[idx]
            win = perp[idx - 24 : idx]
            hi = max(c.high for c in win)
            lo = min(c.low for c in win)

            d = (
                "LONG"
                if (b.close > hi and b.close > b.open)
                else ("SHORT" if (b.close < lo and b.close < b.open) else None)
            )
            if not d:
                continue

            is_long = d == "LONG"
            macro = (
                (is_long and st["ema50"][idx] > st["ema150"][idx])
                or ((not is_long) and st["ema50"][idx] < st["ema150"][idx])
            )
            vol_ok = b.volume >= (sum(c.volume for c in win) / len(win)) * 1.05
            sbs = [
                st["spot_map"][perp[k].open_time_ms]
                for k in range(idx - 2, idx + 1)
                if perp[k].open_time_ms in st["spot_map"]
            ]
            sv = sum(x.volume for x in sbs)
            si = sum(x.cvd_delta for x in sbs) / sv if sv > 0 else 0.0
            spot_ok = (si > 0.0) if is_long else (si < 0.0)
            if not (macro and vol_ok and spot_ok):
                continue

            vah, val = _causal_vp_va(perp, idx, lookback=42, bins=28)
            outside_va = (b.close > vah) if is_long else (b.close < val)
            if not outside_va:
                continue

            # StochRSI Exhaustion Guard (NOT_PINNED_95): skip blow-off breakouts pinned >=95 / <=5 for 2 bars
            if is_long and st["stoch_k"][idx] >= 95.0 and st["stoch_k"][idx - 1] >= 95.0:
                continue
            if (not is_long) and st["stoch_k"][idx] <= 5.0 and st["stoch_k"][idx - 1] <= 5.0:
                continue

            _, fr_z = _funding_zscore(st["funding"], b.close_time_ms)
            with_crowd = (is_long and fr_z >= 1.5) or (not is_long and fr_z <= -1.5)
            rmult = (0.5 if is_satellite else 1.0) * (0.5 if with_crowd else 1.0)

            atr = b.close * (compute_causal_atr_pct(perp, idx, 14) / 100.0)
            if atr <= 0:
                continue
            entry = b.close * (1.0 + slip_one_way if is_long else 1.0 - slip_one_way)
            sl_dist = max(b.close * 0.015, atr * 3.0)
            risk_usdt = equity * (risk_pct / 100.0) * rmult
            full_qty = min(risk_usdt / (sl_dist + entry * (fee_rt + 2.0 * slip_one_way)), (equity * 3.0) / entry)

            q1 = full_qty * 0.50
            p2 = entry + 0.80 * sl_dist if is_long else entry - 0.80 * sl_dist
            p3 = entry + 1.60 * sl_dist if is_long else entry - 1.60 * sl_dist

            open_positions[sym] = {
                "symbol": sym,
                "sleeve": "CTA",
                "is_long": is_long,
                "opened_at_ms": ts,
                "entry": entry,
                "qty": q1,
                "notional": q1 * entry,
                "risk_usdt": risk_usdt,
                "trail_stop": entry - sl_dist if is_long else entry + sl_dist,
                "extreme": entry,
                "funding_pnl": 0.0,
                "legs_filled": 1,
                "pending_legs": [
                    {"px": p2, "qty": full_qty * 0.30, "filled": False},
                    {"px": p3, "qty": full_qty * 0.20, "filled": False},
                ],
            }
            week_counts[wk] = week_counts.get(wk, 0) + 1

        # 2B. Scan Independent Sleeve B: Trend Liquidation Wick + StochRSI Flush (W1B)
        if enable_wick_sleeve:
            for sym in UNIVERSE:
                w_key = f"{sym}:WICK"
                if w_key in open_positions:
                    continue
                open_wick = sum(1 for p in open_positions.values() if p.get("sleeve") == "WICK")
                if open_wick >= max_wick_slots:
                    break

                st = sym_state[sym]
                idx = st["idx_by_ms"].get(ts)
                if idx is None or idx < 160:
                    continue
                perp = st["perp"]
                b = perp[idx]
                rng = b.high - b.low
                atr = b.close * (compute_causal_atr_pct(perp, idx, 14) / 100.0)
                if rng <= 0 or atr <= 0 or rng < 0.9 * atr:
                    continue

                lw_ratio = (min(b.open, b.close) - b.low) / rng
                uw_ratio = (b.high - max(b.open, b.close)) / rng
                close_pos = (b.close - b.low) / rng
                sbs2 = [
                    st["spot_map"][perp[k].open_time_ms]
                    for k in range(idx - 1, idx + 1)
                    if perp[k].open_time_ms in st["spot_map"]
                ]
                sv2 = sum(x.volume for x in sbs2)
                si2 = sum(x.cvd_delta for x in sbs2) / sv2 if sv2 > 0 else 0.0
                recent_os = min(st["stoch_k"][idx - 2 : idx + 1]) <= 25.0
                recent_ob = max(st["stoch_k"][idx - 2 : idx + 1]) >= 75.0

                w_dir = None
                if (
                    st["ema50"][idx] > st["ema150"][idx]
                    and lw_ratio >= 0.50
                    and close_pos >= 0.65
                    and recent_os
                    and si2 > 0.0
                ):
                    w_dir = "LONG"
                    raw_sl = min(b.low - 0.25 * atr, b.close - 1.5 * atr)
                elif (
                    st["ema50"][idx] < st["ema150"][idx]
                    and uw_ratio >= 0.50
                    and close_pos <= 0.35
                    and recent_ob
                    and si2 < 0.0
                ):
                    w_dir = "SHORT"
                    raw_sl = max(b.high + 0.25 * atr, b.close + 1.5 * atr)

                if w_dir is None:
                    continue

                is_long = w_dir == "LONG"
                is_satellite = sym in SATELLITE_SYMBOLS
                _, fr_z = _funding_zscore(st["funding"], b.close_time_ms)
                with_crowd = (is_long and fr_z >= 1.5) or ((not is_long) and fr_z <= -1.5)
                rmult = (0.5 if is_satellite else 1.0) * (0.5 if with_crowd else 1.0)

                entry = b.close * (1.0 + slip_one_way if is_long else 1.0 - slip_one_way)
                sl_dist = max(abs(entry - raw_sl), b.close * 0.015, atr * 1.0)
                risk_usdt = equity * (wick_risk_pct / 100.0) * rmult
                qty = min(risk_usdt / (sl_dist + entry * (fee_rt + 2.0 * slip_one_way)), (equity * 3.0) / entry)

                open_positions[w_key] = {
                    "symbol": sym,
                    "sleeve": "WICK",
                    "is_long": is_long,
                    "opened_at_ms": ts,
                    "entry": entry,
                    "qty": qty,
                    "notional": qty * entry,
                    "risk_usdt": risk_usdt,
                    "trail_stop": entry - sl_dist if is_long else entry + sl_dist,
                    "extreme": entry,
                    "funding_pnl": 0.0,
                    "legs_filled": 1,
                    "pending_legs": [],
                }

    n = len(closed_trades)
    weeks = max(1.0, (end_ms - start_ms) / (7.0 * 86_400_000.0))
    wins = [t for t in closed_trades if t["net_pnl"] > 0]
    losses = [t for t in closed_trades if t["net_pnl"] <= 0]
    gp = sum(t["net_pnl"] for t in wins)
    gl = abs(sum(t["net_pnl"] for t in losses))
    pf = gp / gl if gl > 0 else (99.0 if gp > 0 else 0.0)
    net_pct = ((equity - initial_equity) / initial_equity) * 100.0
    calmar = (net_pct / max_dd) if max_dd > 0 else 0.0

    per_sym = {}
    for sym, pnls in per_sym_pnls.items():
        sw = [x for x in pnls if x > 0]
        per_sym[sym] = {
            "tier": "SATELLITE" if sym in SATELLITE_SYMBOLS else "CORE",
            "n": len(pnls),
            "win_pct": round((len(sw) / len(pnls)) * 100.0, 1) if pnls else 0.0,
            "net_usdt": round(sum(pnls), 2),
        }

    return {
        "trades_count": n,
        "sleeve_counts": sleeve_counts,
        "per_week": round(n / weeks, 2),
        "win_rate": round((len(wins) / n) * 100.0, 1) if n else 0.0,
        "pf": round(pf, 2),
        "avg_r": round(sum(t["net_r"] for t in closed_trades) / n, 2) if n else 0.0,
        "best_r": round(max((t["net_r"] for t in closed_trades), default=0.0), 2),
        "net_pct": round(net_pct, 2),
        "max_dd": round(max_dd, 2),
        "calmar": round(calmar, 2),
        "total_fees": round(sum(t["fees"] for t in closed_trades), 2),
        "total_funding": round(sum(t["funding"] for t in closed_trades), 2),
        "ending_equity": round(equity, 2),
        "per_symbol": per_sym,
        "equity_curve": equity_curve,
        "trades": closed_trades,
    }


def build_canonical_basket_config(
    max_concurrent: int = 3,
    max_per_week: int = 5,
    risk_pct: float = 1.0,
    enable_wick_sleeve: bool = True,
    max_wick_slots: int = 2,
    wick_risk_pct: float = 0.5,
    fee_rt: float = 0.0010,
    slip_one_way: float = 0.00015,
) -> dict[str, Any]:
    """Canonical configuration dictionary covering all material rules, tiers, and friction."""
    return {
        "strategy_version": "cta-wick-4h-v3.1",
        "timeframe": "4h",
        "max_concurrent": max_concurrent,
        "max_per_week": max_per_week,
        "risk_pct": risk_pct,
        "priority_majors": list(PRIORITY_MAJORS),
        "priority_burst_slots": 1,
        "priority_exempt_weekly_cap": True,
        "core_symbols": list(CORE_SYMBOLS),
        "satellite_symbols": list(SATELLITE_SYMBOLS),
        "satellite_max_slots": 1,
        "satellite_risk_mult": 0.5,
        "spot_symbol_map": dict(SPOT_SYMBOL_MAP),
        "enable_wick_sleeve": enable_wick_sleeve,
        "max_wick_slots": max_wick_slots,
        "wick_risk_pct": wick_risk_pct,
        "donchian_lookback": 24,
        "ema_periods": [50, 150],
        "vol_expansion_mult": 1.05,
        "vp_lookback": 42,
        "vp_bins": 28,
        "stoch_pin_thresholds": [95.0, 5.0],
        "stoch_flush_thresholds": [25.0, 75.0],
        "wick_min_range_atr": 0.9,
        "wick_min_ratio": 0.5,
        "wick_close_pos": [0.65, 0.35],
        "pyramid_weights": [0.50, 0.30, 0.20],
        "pyramid_add_r": [0.80, 1.60],
        "sl_atr_mult": 3.0,
        "sl_floor_pct": 1.5,
        "wick_sl_atr_mult": 1.5,
        "wick_sl_atr_floor": 1.0,
        "funding_z_thresh": 1.5,
        "funding_z_mult": 0.5,
        "notional_cap_x": 3.0,
        "fee_rt_bps": round(fee_rt * 10000.0, 2),
        "slip_one_way_bps": round(slip_one_way * 10000.0, 2),
        "backtest_engine_version": "basket_4h-v1",
        "execution_model_version": "bar_close_sim-v1",
        "friction_model_version": "flat_taker_slip_8h_funding-v1",
        "entry_rule": "Sleeve A: 4H Donchian24 + EMA50/150 + Vol>=1.05x + Spot CVD + Outside VAH/VAL + StochRSI Guard · Sleeve B: Trend Liq Wick (>=50%) + StochRSI Flush (<=25/>=75) + Spot CVD",
        "exit_rule": "Uncapped 3.0x ATR Chandelier Trailing Stop",
        "macro_overlay": "Tier-1 Calendar Blackout (FOMC/CPI/NFP/PCE/BoJ) + Funding Crowding 0.5x",
    }


def _summarize_window_for_registry(res: dict[str, Any], window_days: float) -> dict[str, Any]:
    trades = res.get("trades", [])
    net_pct = float(res.get("net_pct", 0.0))
    max_dd = float(res.get("max_dd", 0.0))
    ann_factor = 365.0 / window_days if window_days > 0 else 1.0
    calmar_ann = round((net_pct * ann_factor) / max_dd, 2) if max_dd > 0 else 0.0

    per_sleeve: dict[str, Any] = {}
    for sleeve in ("CTA", "WICK"):
        st = [t for t in trades if t.get("sleeve") == sleeve]
        gp = sum(t["net_pnl"] for t in st if t["net_pnl"] > 0)
        gl = abs(sum(t["net_pnl"] for t in st if t["net_pnl"] <= 0))
        pf = round(gp / gl, 2) if gl > 0 else (99.0 if gp > 0 else 0.0)
        per_sleeve[sleeve] = {
            "trades": len(st),
            "net_usdt": round(sum(t["net_pnl"] for t in st), 2),
            "pf": pf,
            "avg_r": round(sum(t["net_r"] for t in st) / len(st), 3) if st else 0.0,
        }

    return {
        "net_pct": net_pct,
        "pf": float(res.get("pf", 0.0)),
        "max_dd_pct": max_dd,
        "calmar_raw": float(res.get("calmar", 0.0)),
        "calmar_annualized": calmar_ann,
        "trades": int(res.get("trades_count", 0)),
        "per_sleeve": per_sleeve,
    }


def run_basket_cli(
    max_concurrent: int = 3,
    max_per_week: int = 5,
    risk_pct: float = 1.0,
    status: str = "exploratory",
    reason: str = "CLI basket_4h backtest run",
    parent_trial: int | None = None,
) -> dict[str, Any]:
    from engine.learning.counterfactual import run_counterfactual_audit
    from engine.learning.governance import (
        append_trial_registry_v2,
        build_reproducibility_stamp,
        compute_cusum_drift,
        compute_dataset_manifest,
    )
    from engine.reporting.sheets_reporter import SheetsReporter
    from engine.storage.db import StateDB
    from engine.strategy.macro_guard import evaluate_macro_regime

    datasets = {sym: load_4h_symbol(sym, days=365) for sym in UNIVERSE}
    btc_perp = datasets["BTCUSDT"]["perp_4h"]
    split_idx = len(btc_perp) - 180 * 6
    is_start_ms = btc_perp[160].close_time_ms
    split_ms = btc_perp[split_idx].close_time_ms
    end_ms = btc_perp[-1].close_time_ms

    is_days = (split_ms - is_start_ms) / 86_400_000.0
    oos_days = (end_ms - split_ms) / 86_400_000.0
    full_days = (end_ms - is_start_ms) / 86_400_000.0

    is_res = simulate_portfolio(datasets, is_start_ms, split_ms, max_concurrent=max_concurrent, max_per_week=max_per_week, risk_pct=risk_pct)
    oo_res = simulate_portfolio(datasets, split_ms, end_ms, max_concurrent=max_concurrent, max_per_week=max_per_week, risk_pct=risk_pct)
    full_res = simulate_portfolio(datasets, is_start_ms, end_ms, max_concurrent=max_concurrent, max_per_week=max_per_week, risk_pct=risk_pct)

    macro = evaluate_macro_regime(ROOT / "config" / "macro_calendar.json")
    cache_dir = DATA_DIR / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "macro_regime.json").write_text(json.dumps(macro, indent=2), encoding="utf-8")

    db = StateDB(DATA_DIR / "state.sqlite")
    try:
        rep = SheetsReporter(db)
        outbox = rep.get_outbox_stats()
    finally:
        db.close()

    cfg = build_canonical_basket_config(
        max_concurrent=max_concurrent,
        max_per_week=max_per_week,
        risk_pct=risk_pct,
    )
    stamp = build_reproducibility_stamp(ROOT, cfg, strategy_version="cta-wick-4h-v3.1")
    dataset_manifest = compute_dataset_manifest(DATA_DIR, UNIVERSE, days=365)
    cusum_oos = compute_cusum_drift([t["net_r"] for t in oo_res["trades"]])
    cusum_full = compute_cusum_drift([t["net_r"] for t in full_res["trades"]])
    cf_full = run_counterfactual_audit("full")

    is_summary = _summarize_window_for_registry(is_res, is_days)
    oos_summary = _summarize_window_for_registry(oo_res, oos_days)
    full_summary = _summarize_window_for_registry(full_res, full_days)

    reg_row = append_trial_registry_v2(
        DATA_DIR,
        {
            "parent_trial": parent_trial,
            "status": status,
            "reason": reason,
            "strategy_version": stamp["strategy_version"],
            "git_sha": stamp["git_sha"],
            "working_tree_status": stamp["working_tree_status"],
            "config_hash": stamp["config_hash"],
            "code_hash": stamp["code_hash"],
            "backtest_engine_version": cfg["backtest_engine_version"],
            "execution_model_version": cfg["execution_model_version"],
            "friction_model_version": cfg["friction_model_version"],
            "python_version": stamp["python_version"],
            "stamped_at_utc": stamp["stamped_at_utc"],
            "dataset": {
                "dataset_version": dataset_manifest["dataset_version"],
                "sha256": dataset_manifest["sha256"],
                "is_rolling": dataset_manifest["is_rolling"],
                "start_utc": dataset_manifest["is_start_utc"],
                "split_utc": dataset_manifest["split_utc"],
                "end_utc": dataset_manifest["end_utc"],
                "is_days": round(is_days, 2),
                "oos_days": round(oos_days, 2),
                "full_days": round(full_days, 2),
                "universe": list(UNIVERSE),
            },
            "assumptions": {
                "fee_rt_bps": cfg["fee_rt_bps"],
                "slip_entry_bps": cfg["slip_one_way_bps"],
                "slip_stop_bps": cfg["slip_one_way_bps"],
                "funding": "exact_8h_binance_perp",
            },
            "metrics": {
                "is": is_summary,
                "oos": oos_summary,
                "full": full_summary,
            },
            "per_sleeve": full_summary["per_sleeve"],
            "artifacts": {
                "backtest_json": "data/basket_8coin_4h_365d.json",
            },
            "stamp": stamp,
            "oos_net_pct": oo_res["net_pct"],
            "oos_pf": oo_res["pf"],
            "full_net_pct": full_res["net_pct"],
            "full_pf": full_res["pf"],
            "trades_full": full_res["trades_count"],
        },
        enforce_version_bump=False,
    )
    trial_num = int(reg_row["trial_number"])

    payload = {
        "generated_at_utc": datetime.now(tz=timezone.utc).isoformat(),
        "universe": UNIVERSE,
        "config": cfg,
        "governance": {
            "trial_count": trial_num,
            "experiment_number": reg_row.get("experiment_number"),
            "registry_status": reg_row.get("status"),
            "reproducibility": stamp,
            "dataset_manifest": dataset_manifest,
            "cusum_oos": cusum_oos,
            "cusum_full": cusum_full,
        },
        "counterfactual_audit": cf_full,
        "is_185d": is_res,
        "oos_180d": oo_res,
        "full_365d": full_res,
        "sheets_outbox": outbox,
    }
    (DATA_DIR / "basket_8coin_4h_365d.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--max-concurrent", type=int, default=3)
    parser.add_argument("--max-per-week", type=int, default=5)
    parser.add_argument("--risk-pct", type=float, default=1.0)
    parser.add_argument("--status", type=str, default="exploratory")
    parser.add_argument("--reason", type=str, default="CLI basket_4h backtest run")
    parser.add_argument("--parent-trial", type=int, default=None)
    args = parser.parse_args()

    payload = run_basket_cli(
        max_concurrent=args.max_concurrent,
        max_per_week=args.max_per_week,
        risk_pct=args.risk_pct,
        status=args.status,
        reason=args.reason,
        parent_trial=args.parent_trial,
    )
    for label, r in [
        ("IS (185d)", payload["is_185d"]),
        ("OOS (180d)", payload["oos_180d"]),
        ("FULL (365d)", payload["full_365d"]),
    ]:
        print(
            f"{label:<12} | N={r['trades_count']:<3} ({r['per_week']}/wk) Win={r['win_rate']:>4.1f}% "
            f"PF={r['pf']:<4.2f} AvgR={r['avg_r']:>+5.2f} Best={r['best_r']:>+5.1f}R "
            f"Net={r['net_pct']:>+6.2f}% DD={r['max_dd']:>5.2f}% Calmar={r['calmar']:>4.2f}"
        )


if __name__ == "__main__":
    main()
