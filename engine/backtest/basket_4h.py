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
from engine.storage.atomic import atomic_write_json
from engine.storage.locks import LockAcquisitionError, execution_lock
from engine.strategy.h1_risk import (
    DEFAULT_H1_CONFIG,
    H1RiskConfig,
    H1_TIER_NORMAL,
    evaluate_h1_risk_state,
)
from engine.strategy.profiles import StrategyProfile, get_strategy_profile
from engine.strategy.sizing import compute_smart_isolated_leverage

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


def load_holdout_4h_symbol(sym: str, holdout_dir: Path | None = None) -> dict[str, Any]:
    """Load cached frozen 2023-2025 4H holdout dataset for `sym` without network downloads."""
    target_dir = holdout_dir or (DATA_DIR / "historical" / "holdout_2023_2025")
    cache = target_dir / f"{sym.lower()}_4h_holdout_2023_2025.json"
    if not cache.is_file():
        raise FileNotFoundError(f"Missing cached holdout file: {cache}")
    raw = json.loads(cache.read_text(encoding="utf-8"))
    return {
        "perp_4h": [Candle(**c) for c in raw["perp_4h"]],
        "spot_map": {c["open_time_ms"]: Candle(**c) for c in raw["spot_4h"]},
        "funding": [FundingPoint(**f) for f in raw["funding"]],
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
    *,
    universe: list[str] | tuple[str, ...] | None = None,
    core_symbols: list[str] | tuple[str, ...] | None = None,
    priority_majors: list[str] | tuple[str, ...] | None = None,
    satellite_symbols: list[str] | tuple[str, ...] | None = None,
    max_same_dir_heat_pct: float | None = None,
    use_circuit_breaker: bool = False,
    daily_dd_limit_pct: float = 3.0,
    max_consecutive_losses: int = 3,
    use_smart_leverage: bool = False,
    force_close_end: bool = True,
    dynamic_risk_mode: str | None = None,
    h1_config: H1RiskConfig | None = None,
) -> dict[str, Any]:
    """
    True shared-equity multi-asset 4H portfolio simulation:
    - Sleeve A (CTA): 4H Donchian breakout + EMA50/150 + Vol >= 1.05x + 4H Spot CVD + Outside 7d VAH/VAL
      + StochRSI NOT_PINNED_95 exhaustion guard + 3-Leg Pyramid (50/30/20) + 3.0x ATR trail
    - Sleeve B (WICK, optional): Independent 2-slot Trend Liquidation Wick (>=50% wick, range>=0.9x ATR,
      top/bottom 35% close) + StochRSI flush (<=25 / >=75) + 4H Spot CVD + 3.0x ATR trail at 0.5% risk
    """
    active_universe = tuple(universe) if universe is not None else tuple(UNIVERSE)
    active_priority = tuple(priority_majors) if priority_majors is not None else tuple(PRIORITY_MAJORS)
    active_satellites = tuple(satellite_symbols) if satellite_symbols is not None else tuple(SATELLITE_SYMBOLS)
    if core_symbols is not None:
        active_core = tuple(core_symbols)
    else:
        active_core = tuple(s for s in active_universe if s not in active_satellites)

    # Precompute EMAs, StochRSI, and bar lookup by close_time_ms
    sym_state: dict[str, dict[str, Any]] = {}
    all_times: set[int] = set()
    for sym, ds in datasets.items():
        if sym not in active_universe:
            continue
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
    peak_mtm = equity
    max_dd_mtm = 0.0
    open_positions: dict[str, dict[str, Any]] = {}
    week_counts: dict[tuple[int, int], int] = {}
    closed_trades: list[dict[str, Any]] = []
    equity_curve: list[dict[str, Any]] = [{"timestamp_ms": timeline[0], "equity": round(equity, 2)}] if timeline else []
    per_sym_pnls: dict[str, list[float]] = {s: [] for s in active_universe}
    sleeve_counts: dict[str, int] = {"CTA": 0, "WICK": 0}
    cb_days: dict[str, dict[str, Any]] = {}
    heat_cap_blocked = 0
    cb_blocked = 0
    is_h1 = dynamic_risk_mode == "h1"
    active_h1_cfg = h1_config or DEFAULT_H1_CONFIG
    h1_tier = H1_TIER_NORMAL
    active_risk_pct = float(risk_pct)
    active_max_heat_pct = max_same_dir_heat_pct
    active_cb_dd_limit = float(daily_dd_limit_pct)
    current_mtm_dd_pct = 0.0

    def _bar_mark_prices(bar_ts: int) -> dict[str, float]:
        marks: dict[str, float] = {}
        for pos in open_positions.values():
            sym = pos["symbol"]
            pst = sym_state[sym]
            pidx = pst["idx_by_ms"].get(bar_ts)
            marks[sym] = pst["perp"][pidx].close if pidx is not None else float(pos["entry"])
        return marks

    for ts in timeline:
        dt = datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
        date_utc = dt.strftime("%Y-%m-%d")
        wk = dt.isocalendar()[:2]

        if use_circuit_breaker and date_utc not in cb_days:
            cb_days[date_utc] = {
                "starting_equity": equity,
                "realized_pnl": 0.0,
                "consecutive_losses": 0,
                "locked": False,
            }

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

            if hit or (force_close_end and ts == timeline[-1]):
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

                if use_circuit_breaker:
                    st_cb = cb_days[date_utc]
                    st_cb["realized_pnl"] += net
                    st_cb["consecutive_losses"] = (st_cb["consecutive_losses"] + 1) if net < 0 else 0
                    dd_day = (
                        (-st_cb["realized_pnl"] / st_cb["starting_equity"]) * 100.0
                        if st_cb["starting_equity"] > 0 and st_cb["realized_pnl"] < 0
                        else 0.0
                    )
                    if dd_day >= active_cb_dd_limit or st_cb["consecutive_losses"] >= max_consecutive_losses:
                        st_cb["locked"] = True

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
                        "qty": round(pos["qty"], 6),
                        "leg1_qty": round(pos["leg1_qty"], 6),
                        "leg1_entry": round(pos["leg1_entry"], 6),
                        "initial_stop": round(pos["initial_stop"], 6),
                        "risk_usdt": round(pos["risk_usdt"], 2),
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

        cb_locked = bool(cb_days.get(date_utc, {}).get("locked", False)) if use_circuit_breaker else False

        if is_h1:
            h1_pre = evaluate_h1_risk_state(
                closed_equity=equity,
                open_positions=open_positions,
                mark_prices=_bar_mark_prices(ts),
                fee_rt=fee_rt,
                prev_peak_mtm_equity=peak_mtm,
                prev_tier=h1_tier,
                config=active_h1_cfg,
            )
            peak_mtm = h1_pre.peak_mtm_equity
            max_dd_mtm = max(max_dd_mtm, h1_pre.mtm_dd_pct)
            current_mtm_dd_pct = h1_pre.mtm_dd_pct
            h1_tier = h1_pre.h1_tier
            active_risk_pct = h1_pre.active_risk_pct
            active_max_heat_pct = h1_pre.max_same_dir_heat_pct
            active_cb_dd_limit = h1_pre.daily_dd_limit_pct

        # 2A. Scan Sleeve A: Breakout CTA + StochRSI NOT_PINNED_95 guard
        if force_close_end and ts == timeline[-1]:
            if not is_h1:
                mtm_eq = equity
                peak_mtm = max(peak_mtm, mtm_eq)
                max_dd_mtm = max(max_dd_mtm, ((peak_mtm - mtm_eq) / peak_mtm) * 100.0 if peak_mtm > 0 else 0.0)
            break

        if not cb_locked:
            for sym in active_universe:
                if sym in open_positions or sym not in sym_state:
                    continue

                is_priority_major = sym in active_priority
                is_satellite = sym in active_satellites
                open_core = sum(
                    1 for p in open_positions.values() if p.get("sleeve") == "CTA" and p["symbol"] in active_core
                )
                open_sat = sum(
                    1 for p in open_positions.values() if p.get("sleeve") == "CTA" and p["symbol"] in active_satellites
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
                risk_usdt = equity * (active_risk_pct / 100.0) * rmult

                if active_max_heat_pct is not None and equity > 0:
                    cur_dir_heat = (
                        sum(p["risk_usdt"] for p in open_positions.values() if p["is_long"] == is_long)
                        / equity
                    ) * 100.0
                    cand_heat = (risk_usdt / equity) * 100.0
                    if (cur_dir_heat + cand_heat) > active_max_heat_pct + 1e-9:
                        heat_cap_blocked += 1
                        continue

                if use_smart_leverage:
                    sl_pct = (sl_dist / entry) * 100.0
                    lev, _ = compute_smart_isolated_leverage(sl_pct, min_leverage=5.0, max_leverage=20.0)
                    notional_cap = equity * lev
                else:
                    notional_cap = equity * 3.0

                full_qty = min(
                    risk_usdt / (sl_dist + entry * (fee_rt + 2.0 * slip_one_way)),
                    notional_cap / entry,
                )

                q1 = full_qty * 0.50
                p2 = entry + 0.80 * sl_dist if is_long else entry - 0.80 * sl_dist
                p3 = entry + 1.60 * sl_dist if is_long else entry - 1.60 * sl_dist
                init_stop = entry - sl_dist if is_long else entry + sl_dist

                open_positions[sym] = {
                    "symbol": sym,
                    "sleeve": "CTA",
                    "is_long": is_long,
                    "opened_at_ms": ts,
                    "leg1_entry": entry,
                    "leg1_qty": q1,
                    "entry": entry,
                    "qty": q1,
                    "notional": q1 * entry,
                    "risk_usdt": risk_usdt,
                    "initial_stop": init_stop,
                    "trail_stop": init_stop,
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
                for sym in active_universe:
                    w_key = f"{sym}:WICK"
                    if w_key in open_positions or sym not in sym_state:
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
                    is_satellite = sym in active_satellites
                    _, fr_z = _funding_zscore(st["funding"], b.close_time_ms)
                    with_crowd = (is_long and fr_z >= 1.5) or ((not is_long) and fr_z <= -1.5)
                    rmult = (0.5 if is_satellite else 1.0) * (0.5 if with_crowd else 1.0)

                    entry = b.close * (1.0 + slip_one_way if is_long else 1.0 - slip_one_way)
                    sl_dist = max(abs(entry - raw_sl), b.close * 0.015, atr * 1.0)
                    risk_usdt = equity * (wick_risk_pct / 100.0) * rmult

                    if active_max_heat_pct is not None and equity > 0:
                        cur_dir_heat = (
                            sum(p["risk_usdt"] for p in open_positions.values() if p["is_long"] == is_long)
                            / equity
                        ) * 100.0
                        cand_heat = (risk_usdt / equity) * 100.0
                        if (cur_dir_heat + cand_heat) > active_max_heat_pct + 1e-9:
                            heat_cap_blocked += 1
                            continue

                    if use_smart_leverage:
                        sl_pct = (sl_dist / entry) * 100.0
                        lev, _ = compute_smart_isolated_leverage(sl_pct, min_leverage=5.0, max_leverage=20.0)
                        notional_cap = equity * lev
                    else:
                        notional_cap = equity * 3.0

                    qty = min(
                        risk_usdt / (sl_dist + entry * (fee_rt + 2.0 * slip_one_way)),
                        notional_cap / entry,
                    )
                    init_stop = entry - sl_dist if is_long else entry + sl_dist

                    open_positions[w_key] = {
                        "symbol": sym,
                        "sleeve": "WICK",
                        "is_long": is_long,
                        "opened_at_ms": ts,
                        "leg1_entry": entry,
                        "leg1_qty": qty,
                        "entry": entry,
                        "qty": qty,
                        "notional": qty * entry,
                        "risk_usdt": risk_usdt,
                        "initial_stop": init_stop,
                        "trail_stop": init_stop,
                        "extreme": entry,
                        "funding_pnl": 0.0,
                        "legs_filled": 1,
                        "pending_legs": [],
                    }
        else:
            cb_blocked += 1

        # 3. Track 4H bar-level MTM drawdown
        if is_h1:
            h1_post = evaluate_h1_risk_state(
                closed_equity=equity,
                open_positions=open_positions,
                mark_prices=_bar_mark_prices(ts),
                fee_rt=fee_rt,
                prev_peak_mtm_equity=peak_mtm,
                prev_tier=h1_tier,
                config=active_h1_cfg,
            )
            peak_mtm = h1_post.peak_mtm_equity
            max_dd_mtm = max(max_dd_mtm, h1_post.mtm_dd_pct)
            current_mtm_dd_pct = h1_post.mtm_dd_pct
            h1_tier = h1_post.h1_tier
            active_risk_pct = h1_post.active_risk_pct
            active_max_heat_pct = h1_post.max_same_dir_heat_pct
            active_cb_dd_limit = h1_post.daily_dd_limit_pct
        else:
            unrealized = 0.0
            for pos in open_positions.values():
                pst = sym_state[pos["symbol"]]
                pidx = pst["idx_by_ms"].get(ts)
                mark_px = pst["perp"][pidx].close if pidx is not None else pos["entry"]
                gross_u = (
                    (mark_px - pos["entry"]) * pos["qty"]
                    if pos["is_long"]
                    else (pos["entry"] - mark_px) * pos["qty"]
                )
                unrealized += gross_u - (pos["notional"] * fee_rt) + pos["funding_pnl"]
            mtm_equity = equity + unrealized
            peak_mtm = max(peak_mtm, mtm_equity)
            current_mtm_dd_pct = ((peak_mtm - mtm_equity) / peak_mtm) * 100.0 if peak_mtm > 0 else 0.0
            max_dd_mtm = max(max_dd_mtm, current_mtm_dd_pct)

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
            "tier": "SATELLITE" if sym in active_satellites else "CORE",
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
        "max_dd_mtm": round(max_dd_mtm, 2),
        "calmar": round(calmar, 2),
        "total_fees": round(sum(t["fees"] for t in closed_trades), 2),
        "total_funding": round(sum(t["funding"] for t in closed_trades), 2),
        "ending_equity": round(equity, 2),
        "peak_mtm_equity": peak_mtm,
        "mtm_dd_pct": round(current_mtm_dd_pct, 4),
        "h1_tier": h1_tier,
        "active_risk_pct": active_risk_pct,
        "heat_cap_blocked": heat_cap_blocked,
        "cb_blocked": cb_blocked,
        "per_symbol": per_sym,
        "equity_curve": equity_curve,
        "trades": closed_trades,
        "open_positions": open_positions,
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
    profile: StrategyProfile | None = None,
) -> dict[str, Any]:
    """Canonical configuration dictionary covering all material rules, tiers, and friction."""
    if profile is not None and profile.name != "v3.1":
        cfg: dict[str, Any] = {
            "strategy_version": profile.strategy_version,
            "profile_name": profile.name,
            "timeframe": "4h",
            "max_concurrent": profile.max_concurrent,
            "max_per_week": profile.max_per_week,
            "risk_pct": profile.risk_pct,
            "priority_majors": list(profile.priority_majors),
            "priority_burst_slots": profile.priority_burst_slots,
            "priority_exempt_weekly_cap": True,
            "core_symbols": list(profile.core_symbols),
            "satellite_symbols": list(profile.satellite_symbols),
            "satellite_max_slots": profile.max_sat_slots,
            "satellite_risk_mult": 0.5 if profile.satellite_symbols else 1.0,
            "spot_symbol_map": dict(profile.spot_symbol_map),
            "enable_wick_sleeve": profile.enable_wick_sleeve,
            "max_wick_slots": profile.max_wick_slots,
            "wick_risk_pct": profile.wick_risk_pct,
            "max_same_dir_heat_pct": profile.max_same_dir_heat_pct,
            "use_circuit_breaker": profile.use_circuit_breaker,
            "daily_dd_limit_pct": profile.daily_dd_limit_pct,
            "max_consecutive_losses": profile.max_consecutive_losses,
            "use_smart_leverage": profile.use_smart_leverage,
            "donchian_lookback": 24,
            "ema_periods": [50, 150],
            "vol_expansion_mult": 1.05,
            "vp_lookback": 42,
            "vp_bins": 28,
            "stoch_pin_thresholds": [95.0, 5.0],
            "pyramid_weights": [0.50, 0.30, 0.20],
            "pyramid_add_r": [0.80, 1.60],
            "sl_atr_mult": 3.0,
            "sl_floor_pct": 1.5,
            "funding_z_thresh": 1.5,
            "funding_z_mult": 0.5,
            "notional_cap_x": "smart_5x_20x" if profile.use_smart_leverage else 3.0,
            "fee_rt_bps": round(profile.fee_rt * 10000.0, 2),
            "slip_one_way_bps": round(profile.slip_one_way * 10000.0, 2),
            "backtest_engine_version": "basket_4h-v2",
            "execution_model_version": "bar_close_sim-v1",
            "friction_model_version": "flat_taker_slip_8h_funding-v1",
            "entry_rule": "Sleeve A (CTA Core-6): 4H Donchian24 + EMA50/150 + Vol>=1.05x + Spot CVD + Outside VAH/VAL + StochRSI Guard; 3.5% max same-dir heat; parity CircuitBreaker",
            "exit_rule": "Uncapped 3.0x ATR Chandelier Trailing Stop",
            "macro_overlay": "Tier-1 Calendar Blackout (FOMC/CPI/NFP/PCE/BoJ) + Funding Crowding 0.5x",
        }
        if profile.dynamic_risk_mode == "h1" and profile.h1_config is not None:
            cfg.update(
                {
                    "dynamic_risk_mode": "h1",
                    "h1_normal_risk_pct": profile.h1_config.normal_risk_pct,
                    "h1_brake_risk_pct": profile.h1_config.brake_risk_pct,
                    "h1_trigger_dd_pct": profile.h1_config.trigger_dd_pct,
                    "h1_reset_dd_pct": profile.h1_config.reset_dd_pct,
                    "h1_same_dir_heat_mult": profile.h1_config.same_dir_heat_mult,
                    "h1_daily_cb_floor_pct": profile.h1_config.daily_cb_floor_pct,
                    "entry_rule": (
                        "Sleeve A (CTA Core-6): 4H Donchian24 + EMA50/150 + Vol>=1.05x + Spot CVD + "
                        "Outside VAH/VAL + StochRSI Guard; causal H1 dynamic sizing "
                        "(5.0%/2.5% at >=15%/<10% MTM DD, 2x same-dir heat, -7.5% daily CB)"
                    ),
                }
            )
        return cfg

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
        "max_dd_mtm_pct": float(res.get("max_dd_mtm", max_dd)),
        "calmar_raw": float(res.get("calmar", 0.0)),
        "calmar_annualized": calmar_ann,
        "trades": int(res.get("trades_count", 0)),
        "heat_cap_blocked": int(res.get("heat_cap_blocked", 0)),
        "cb_blocked": int(res.get("cb_blocked", 0)),
        "per_sleeve": per_sleeve,
    }


def run_basket_cli(
    max_concurrent: int = 3,
    max_per_week: int = 5,
    risk_pct: float = 1.0,
    status: str = "exploratory",
    reason: str = "CLI basket_4h backtest run",
    parent_trial: int | None = None,
    lock_timeout_sec: float = 5.0,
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

    with execution_lock(DATA_DIR, "basket_backtest", timeout_sec=lock_timeout_sec):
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
        atomic_write_json(cache_dir / "macro_regime.json", macro)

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
        atomic_write_json(DATA_DIR / "basket_8coin_4h_365d.json", payload)
        return payload


HOLDOUT_START_MS = 1_672_531_200_000          # 2023-01-01T00:00:00+00:00
HOLDOUT_END_MS = 1_764_547_199_999            # 2025-11-30T23:59:59.999+00:00
HOLDOUT_NON_OVERLAP_END_MS = 1_763_553_599_999  # 2025-11-19T11:59:59.999+00:00


def run_profile_trial(
    profile_name: str,
    dataset: str = "365d",
    *,
    status: str = "exploratory",
    reason: str = "",
    parent_trial: int | None = None,
    lock_timeout_sec: float = 5.0,
) -> dict[str, Any]:
    """
    Run a staged StrategyProfile trial (e.g. `v3.2-cta-core`) on `365d` or `holdout`,
    logging cleanly to Registry v2 without mutating frozen v3.1 artifacts or PAPER state.
    """
    from engine.learning.governance import (
        append_trial_registry_v2,
        build_reproducibility_stamp,
        compute_cusum_drift,
        compute_dataset_manifest,
        compute_holdout_dataset_manifest,
    )

    profile = get_strategy_profile(profile_name)
    if profile.name == "v3.1" and dataset == "365d":
        return run_basket_cli(
            status=status,
            reason=reason or "CLI basket_4h backtest run",
            parent_trial=parent_trial,
            lock_timeout_sec=lock_timeout_sec,
        )

    slug = profile.name.replace("-", "_")
    with execution_lock(DATA_DIR, "basket_backtest", timeout_sec=lock_timeout_sec):
        cfg = build_canonical_basket_config(profile=profile)
        sim_kwargs = {
            "max_concurrent": profile.max_concurrent,
            "max_per_week": profile.max_per_week,
            "risk_pct": profile.risk_pct,
            "enable_wick_sleeve": profile.enable_wick_sleeve,
            "max_wick_slots": profile.max_wick_slots,
            "wick_risk_pct": profile.wick_risk_pct,
            "fee_rt": profile.fee_rt,
            "slip_one_way": profile.slip_one_way,
            "universe": profile.universe,
            "core_symbols": profile.core_symbols,
            "priority_majors": profile.priority_majors,
            "satellite_symbols": profile.satellite_symbols,
            "max_same_dir_heat_pct": profile.max_same_dir_heat_pct,
            "use_circuit_breaker": profile.use_circuit_breaker,
            "daily_dd_limit_pct": profile.daily_dd_limit_pct,
            "max_consecutive_losses": profile.max_consecutive_losses,
            "use_smart_leverage": profile.use_smart_leverage,
            "dynamic_risk_mode": profile.dynamic_risk_mode,
            "h1_config": profile.h1_config,
        }

        if dataset == "365d":
            datasets = {sym: load_4h_symbol(sym, days=365) for sym in profile.universe}
            btc_perp = datasets["BTCUSDT"]["perp_4h"]
            split_idx = len(btc_perp) - 180 * 6
            is_start_ms = btc_perp[160].close_time_ms
            split_ms = btc_perp[split_idx].close_time_ms
            end_ms = btc_perp[-1].close_time_ms

            is_days = (split_ms - is_start_ms) / 86_400_000.0
            oos_days = (end_ms - split_ms) / 86_400_000.0
            full_days = (end_ms - is_start_ms) / 86_400_000.0

            is_res = simulate_portfolio(datasets, is_start_ms, split_ms, **sim_kwargs)
            oo_res = simulate_portfolio(datasets, split_ms, end_ms, **sim_kwargs)
            full_res = simulate_portfolio(datasets, is_start_ms, end_ms, **sim_kwargs)

            dataset_manifest = compute_dataset_manifest(DATA_DIR, UNIVERSE, days=365)
            stamp = build_reproducibility_stamp(
                ROOT,
                cfg,
                strategy_version=profile.strategy_version,
                dataset_version=dataset_manifest["dataset_version"],
            )
            is_summary = _summarize_window_for_registry(is_res, is_days)
            oos_summary = _summarize_window_for_registry(oo_res, oos_days)
            full_summary = _summarize_window_for_registry(full_res, full_days)
            artifact_rel = f"data/{slug}_365d.json"

            reg_row = append_trial_registry_v2(
                DATA_DIR,
                {
                    "parent_trial": parent_trial,
                    "status": status,
                    "reason": reason or f"Staged {profile.name} trial on 365d",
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
                        "is_rolling": False,
                        "start_utc": dataset_manifest["is_start_utc"],
                        "split_utc": dataset_manifest["split_utc"],
                        "end_utc": dataset_manifest["end_utc"],
                        "is_days": round(is_days, 2),
                        "oos_days": round(oos_days, 2),
                        "full_days": round(full_days, 2),
                        "universe": list(UNIVERSE),
                        "active_universe": list(profile.universe),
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
                    "artifacts": {"backtest_json": artifact_rel},
                    "stamp": stamp,
                    "oos_net_pct": oo_res["net_pct"],
                    "oos_pf": oo_res["pf"],
                    "full_net_pct": full_res["net_pct"],
                    "full_pf": full_res["pf"],
                    "trades_full": full_res["trades_count"],
                },
                enforce_version_bump=True,
            )

            payload = {
                "generated_at_utc": datetime.now(tz=timezone.utc).isoformat(),
                "profile": profile.name,
                "dataset": "365d",
                "universe": list(profile.universe),
                "config": cfg,
                "governance": {
                    "trial_count": int(reg_row["trial_number"]),
                    "experiment_number": reg_row.get("experiment_number"),
                    "registry_status": reg_row.get("status"),
                    "reproducibility": stamp,
                    "dataset_manifest": dataset_manifest,
                    "cusum_oos": compute_cusum_drift([t["net_r"] for t in oo_res["trades"]]),
                    "cusum_full": compute_cusum_drift([t["net_r"] for t in full_res["trades"]]),
                },
                "is_185d": is_res,
                "oos_180d": oo_res,
                "full_365d": full_res,
            }
            atomic_write_json(ROOT / artifact_rel, payload)
            return payload

        if dataset == "holdout":
            datasets = {sym: load_holdout_4h_symbol(sym) for sym in profile.universe}
            holdout_days = (HOLDOUT_END_MS - HOLDOUT_START_MS) / 86_400_000.0
            non_overlap_days = (HOLDOUT_NON_OVERLAP_END_MS - HOLDOUT_START_MS) / 86_400_000.0

            hold_res = simulate_portfolio(datasets, HOLDOUT_START_MS, HOLDOUT_END_MS, **sim_kwargs)
            non_overlap_res = simulate_portfolio(
                datasets, HOLDOUT_START_MS, HOLDOUT_NON_OVERLAP_END_MS, **sim_kwargs
            )
            dataset_manifest = compute_holdout_dataset_manifest(DATA_DIR, UNIVERSE)
            stamp = build_reproducibility_stamp(
                ROOT,
                cfg,
                strategy_version=profile.strategy_version,
                dataset_version=dataset_manifest["dataset_version"],
            )
            hold_summary = _summarize_window_for_registry(hold_res, holdout_days)
            non_overlap_summary = _summarize_window_for_registry(non_overlap_res, non_overlap_days)
            artifact_rel = f"data/{slug}_holdout_2023_2025.json"

            reg_row = append_trial_registry_v2(
                DATA_DIR,
                {
                    "parent_trial": parent_trial,
                    "status": status,
                    "reason": reason or f"Staged {profile.name} trial on 2023-2025 holdout",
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
                        "is_rolling": False,
                        "start_utc": dataset_manifest["start_utc"],
                        "end_utc": dataset_manifest["end_utc"],
                        "holdout_days": round(holdout_days, 2),
                        "universe": list(UNIVERSE),
                        "active_universe": list(profile.universe),
                    },
                    "assumptions": {
                        "fee_rt_bps": cfg["fee_rt_bps"],
                        "slip_entry_bps": cfg["slip_one_way_bps"],
                        "slip_stop_bps": cfg["slip_one_way_bps"],
                        "funding": "exact_8h_binance_perp",
                    },
                    "metrics": {
                        "holdout_2023_2025": hold_summary,
                        "holdout_non_overlapping": non_overlap_summary,
                    },
                    "per_sleeve": hold_summary["per_sleeve"],
                    "artifacts": {"backtest_json": artifact_rel},
                    "stamp": stamp,
                    "full_net_pct": hold_res["net_pct"],
                    "full_pf": hold_res["pf"],
                    "trades_full": hold_res["trades_count"],
                },
                enforce_version_bump=True,
            )

            payload = {
                "generated_at_utc": datetime.now(tz=timezone.utc).isoformat(),
                "profile": profile.name,
                "dataset": "holdout",
                "universe": list(profile.universe),
                "config": cfg,
                "governance": {
                    "trial_count": int(reg_row["trial_number"]),
                    "experiment_number": reg_row.get("experiment_number"),
                    "registry_status": reg_row.get("status"),
                    "reproducibility": stamp,
                    "dataset_manifest": dataset_manifest,
                    "cusum_holdout": compute_cusum_drift([t["net_r"] for t in hold_res["trades"]]),
                },
                "holdout_2023_2025": hold_res,
                "holdout_non_overlapping": non_overlap_res,
            }
            atomic_write_json(ROOT / artifact_rel, payload)
            return payload

        raise ValueError(f"Unsupported dataset '{dataset}'; expected '365d' or 'holdout'.")


def main() -> None:
    import argparse
    import sys

    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", type=str, default="v3.1")
    parser.add_argument("--dataset", type=str, default="365d", choices=["365d", "holdout"])
    parser.add_argument("--max-concurrent", type=int, default=3)
    parser.add_argument("--max-per-week", type=int, default=5)
    parser.add_argument("--risk-pct", type=float, default=1.0)
    parser.add_argument("--status", type=str, default="exploratory")
    parser.add_argument("--reason", type=str, default="CLI basket_4h backtest run")
    parser.add_argument("--parent-trial", type=int, default=None)
    parser.add_argument("--lock-timeout", type=float, default=5.0)
    args = parser.parse_args()

    try:
        if args.profile == "v3.1" and args.dataset == "365d":
            payload = run_basket_cli(
                max_concurrent=args.max_concurrent,
                max_per_week=args.max_per_week,
                risk_pct=args.risk_pct,
                status=args.status,
                reason=args.reason,
                parent_trial=args.parent_trial,
                lock_timeout_sec=args.lock_timeout,
            )
        else:
            payload = run_profile_trial(
                args.profile,
                dataset=args.dataset,
                status=args.status,
                reason=args.reason,
                parent_trial=args.parent_trial,
                lock_timeout_sec=args.lock_timeout,
            )
    except LockAcquisitionError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(3) from exc

    if args.dataset == "holdout":
        slices = [
            ("HOLDOUT", payload["holdout_2023_2025"]),
            ("NON-OVERLAP", payload["holdout_non_overlapping"]),
        ]
    else:
        slices = [
            ("IS (185d)", payload["is_185d"]),
            ("OOS (180d)", payload["oos_180d"]),
            ("FULL (365d)", payload["full_365d"]),
        ]
    for label, r in slices:
        print(
            f"{label:<12} | N={r['trades_count']:<3} ({r['per_week']}/wk) Win={r['win_rate']:>4.1f}% "
            f"PF={r['pf']:<4.2f} AvgR={r['avg_r']:>+5.2f} Best={r['best_r']:>+5.1f}R "
            f"Net={r['net_pct']:>+6.2f}% DD={r['max_dd']:>5.2f}% MTM_DD={r.get('max_dd_mtm', r['max_dd']):>5.2f}% Calmar={r['calmar']:>4.2f}"
        )


if __name__ == "__main__":
    main()
