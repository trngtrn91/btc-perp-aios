from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from engine.backtest.basket_4h import (
    CORE_SYMBOLS,
    PRIORITY_MAJORS,
    SATELLITE_SYMBOLS,
    UNIVERSE,
    _causal_vp_va,
    load_4h_symbol,
)
from engine.features.causal_smc import (
    compute_causal_atr_pct,
    compute_ema_series,
    compute_stoch_rsi_kd,
)
from engine.features.strategies import _funding_zscore
from engine.models import Candle
from engine.strategy.macro_guard import evaluate_macro_regime
from engine.strategy.sizing import compute_smart_isolated_leverage

ROOT = Path(__file__).resolve().parent.parent
CALENDAR_PATH = ROOT / "config" / "macro_calendar.json"


@dataclass
class SimConfig:
    max_concurrent: int = 3
    max_per_week: int = 5
    risk_pct: float = 1.0
    enable_cta_sleeve: bool = True
    enable_wick_sleeve: bool = True
    max_wick_slots: int = 2
    wick_risk_pct: float = 0.5
    fee_rt: float = 0.0010
    slip_one_way: float = 0.00015
    # Diagnostic / baseline toggles (all False for exact frozen v3.1)
    use_circuit_breaker: bool = False
    daily_dd_limit_pct: float = 3.0
    max_consecutive_losses: int = 3
    use_macro_guard: bool = False
    use_smart_leverage: bool = False
    funding_z_window: int = 90
    naive_donchian_only: bool = False
    stress_gap_bps: float = 20.0


def _symbol_tier(sym: str) -> str:
    if sym in PRIORITY_MAJORS:
        return "PRIORITY_MAJOR"
    if sym in SATELLITE_SYMBOLS:
        return "SATELLITE"
    return "CORE_ALT"


def _compute_pairwise_corr(ret_history: dict[str, list[float]], lookback: int = 42) -> float | None:
    syms = [s for s, arr in ret_history.items() if len(arr) >= lookback]
    if len(syms) < 2:
        return None
    windows = {s: ret_history[s][-lookback:] for s in syms}
    means = {s: sum(w) / lookback for s, w in windows.items()}
    stds = {}
    for s, w in windows.items():
        m = means[s]
        v = sum((x - m) ** 2 for x in w)
        stds[s] = math.sqrt(v)
    corrs: list[float] = []
    for i in range(len(syms)):
        s1 = syms[i]
        if stds[s1] <= 1e-12:
            continue
        w1, m1, sd1 = windows[s1], means[s1], stds[s1]
        for j in range(i + 1, len(syms)):
            s2 = syms[j]
            if stds[s2] <= 1e-12:
                continue
            w2, m2, sd2 = windows[s2], means[s2], stds[s2]
            cov = sum((w1[k] - m1) * (w2[k] - m2) for k in range(lookback))
            corrs.append(cov / (sd1 * sd2))
    return (sum(corrs) / len(corrs)) if corrs else None


def _portfolio_exposure_snapshot(
    open_positions: dict[str, dict[str, Any]],
    sym_state: dict[str, dict[str, Any]],
    ts: int,
    mtm_equity: float,
    fee_rt: float,
    slip_one_way: float,
    stress_gap_bps: float,
) -> dict[str, float | int]:
    open_total = len(open_positions)
    open_long = sum(1 for p in open_positions.values() if p["is_long"])
    open_short = open_total - open_long
    max_same_dir = max(open_long, open_short)
    if mtm_equity <= 0 or open_total == 0:
        return {
            "open_total": open_total,
            "open_long": open_long,
            "open_short": open_short,
            "max_same_dir": max_same_dir,
            "gross_notional_pct": 0.0,
            "initial_heat_pct": 0.0,
            "current_heat_pct": 0.0,
            "stressed_heat_pct": 0.0,
        }

    gross_notional = 0.0
    initial_heat = 0.0
    current_heat = 0.0
    stressed_heat = 0.0
    stress_slip = stress_gap_bps / 10000.0

    for pos in open_positions.values():
        sym = pos["symbol"]
        st = sym_state[sym]
        idx = st["idx_by_ms"].get(ts)
        mark_px = st["perp"][idx].close if idx is not None else pos["entry"]
        qty = pos["qty"]
        gross_notional += qty * mark_px
        initial_heat += pos["risk_usdt"]

        # Current mark-to-stop open risk (includes remaining exit fee + modeled stop slip)
        if pos["is_long"]:
            stop_loss_at_stop = (mark_px - pos["trail_stop"]) * qty + (qty * pos["trail_stop"] * (fee_rt * 0.5 + slip_one_way))
            stressed_loss = (mark_px - pos["trail_stop"]) * qty + (qty * pos["trail_stop"] * (fee_rt * 0.5 + stress_slip))
        else:
            stop_loss_at_stop = (pos["trail_stop"] - mark_px) * qty + (qty * pos["trail_stop"] * (fee_rt * 0.5 + slip_one_way))
            stressed_loss = (pos["trail_stop"] - mark_px) * qty + (qty * pos["trail_stop"] * (fee_rt * 0.5 + stress_slip))

        # Pending pyramid adds increase stressed risk if price gaps/whipsaws
        pending_extra = 0.0
        for leg in pos.get("pending_legs", []):
            if not leg["filled"]:
                pending_extra += leg["qty"] * abs(leg["px"] - pos["trail_stop"])

        current_heat += max(0.0, stop_loss_at_stop)
        stressed_heat += max(0.0, stressed_loss) + pending_extra

    return {
        "open_total": open_total,
        "open_long": open_long,
        "open_short": open_short,
        "max_same_dir": max_same_dir,
        "gross_notional_pct": (gross_notional / mtm_equity) * 100.0,
        "initial_heat_pct": (initial_heat / mtm_equity) * 100.0,
        "current_heat_pct": (current_heat / mtm_equity) * 100.0,
        "stressed_heat_pct": (stressed_heat / mtm_equity) * 100.0,
    }


def _unrealized_position_pnl(
    pos: dict[str, Any],
    mark_px: float,
    fee_rt: float,
) -> float:
    gross = (mark_px - pos["entry"]) * pos["qty"] if pos["is_long"] else (pos["entry"] - mark_px) * pos["qty"]
    # Subtract accrued fees on active notional so MTM ties smoothly to realized close
    fees = pos["notional"] * fee_rt
    return gross - fees + pos["funding_pnl"]


def run_instrumented_simulation(
    datasets: dict[str, dict[str, Any]],
    start_ms: int,
    end_ms: int,
    cfg: SimConfig | None = None,
    window_label: str = "FULL",
    calendar_events: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Exact instrumented replica of `engine.backtest.basket_4h.simulate_portfolio` when `cfg=SimConfig()`.
    Adds full trade-ledger fields, 4H bar-level MTM series, daily PnL series, and optional diagnostic toggles.
    """
    cfg = cfg or SimConfig()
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
    peak_realized = equity
    max_dd_realized = 0.0
    peak_mtm = equity
    max_dd_mtm = 0.0

    open_positions: dict[str, dict[str, Any]] = {}
    week_counts: dict[tuple[int, int], int] = {}
    closed_trades: list[dict[str, Any]] = []
    equity_curve: list[dict[str, Any]] = [{"timestamp_ms": timeline[0], "equity": round(equity, 2)}] if timeline else []
    per_sym_pnls: dict[str, list[float]] = {s: [] for s in datasets}
    sleeve_counts: dict[str, int] = {"CTA": 0, "WICK": 0}

    # Diagnostic state: SQLite-equivalent daily circuit breaker
    cb_state: dict[str, dict[str, Any]] = {}
    # Ret history for rolling correlation
    ret_history: dict[str, list[float]] = {s: [] for s in datasets}
    prev_close_by_sym: dict[str, float] = {}

    bar_series_4h: list[dict[str, Any]] = []
    daily_buckets: dict[str, dict[str, Any]] = {}
    prev_mtm_equity = equity

    # Optional macro calendar injection for diagnostic stress
    cal_payload = None
    if cfg.use_macro_guard and calendar_events is not None:
        cal_payload = {
            "blackout_before_min": 60,
            "blackout_after_min": 30,
            "caution_before_min": 240,
            "events": calendar_events,
        }

    for ts in timeline:
        dt = datetime.fromtimestamp(ts / 1000, tz=timezone.utc)
        date_utc = dt.strftime("%Y-%m-%d")
        wk = dt.isocalendar()[:2]

        # Update return history for correlation regime
        for sym, st in sym_state.items():
            idx = st["idx_by_ms"].get(ts)
            if idx is not None:
                c_px = st["perp"][idx].close
                if sym in prev_close_by_sym and prev_close_by_sym[sym] > 0:
                    ret_history[sym].append(math.log(c_px / prev_close_by_sym[sym]))
                prev_close_by_sym[sym] = c_px

        if cfg.use_circuit_breaker and date_utc not in cb_state:
            cb_state[date_utc] = {
                "starting_equity": equity,
                "realized_pnl": 0.0,
                "consecutive_losses": 0,
                "locked": False,
            }

        bar_realized_pnl = 0.0
        bar_realized_gp = 0.0
        bar_realized_gl = 0.0

        # 1. Manage open positions (exact basket_4h logic)
        to_close: list[str] = []
        for pos_key, pos in open_positions.items():
            sym = pos["symbol"]
            st = sym_state[sym]
            idx = st["idx_by_ms"].get(ts)
            if idx is None or idx < 1:
                continue
            b: Candle = st["perp"][idx]
            prev_ms = st["perp"][idx - 1].close_time_ms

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
                        pos["leg_fills"].append({"leg": pos["legs_filled"], "px": round(leg["px"], 6), "qty": leg["qty"], "ts_ms": ts})

            for fp in st["funding"]:
                if prev_ms < fp.funding_time_ms <= b.close_time_ms:
                    pay = (pos["qty"] * b.close) * fp.funding_rate
                    pos["funding_pnl"] += -pay if pos["is_long"] else pay

            hit = False
            exit_px = b.close
            if pos["is_long"]:
                if b.low <= pos["trail_stop"]:
                    hit = True
                    exit_px = pos["trail_stop"] * (1.0 - cfg.slip_one_way)
                else:
                    pos["extreme"] = max(pos["extreme"], b.high)
                    cur_atr = b.close * (compute_causal_atr_pct(st["perp"], idx, 14) / 100.0)
                    pos["trail_stop"] = max(
                        pos["trail_stop"], pos["extreme"] - max(b.close * 0.015, cur_atr * 3.0)
                    )
            else:
                if b.high >= pos["trail_stop"]:
                    hit = True
                    exit_px = pos["trail_stop"] * (1.0 + cfg.slip_one_way)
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
                fees = pos["notional"] * cfg.fee_rt
                net = gross - fees + pos["funding_pnl"]
                net_r_exact = net / pos["risk_usdt"] if pos["risk_usdt"] > 0 else 0.0
                gross_r_exact = gross / pos["risk_usdt"] if pos["risk_usdt"] > 0 else 0.0
                # Exact modeled slippage (Leg 1 entry slip + exit stop slip; adds have 0 slip in model)
                leg1_slip = pos["leg1_qty"] * pos["leg1_raw_close"] * cfg.slip_one_way
                exit_slip = pos["qty"] * (pos["trail_stop"] if hit else b.close) * cfg.slip_one_way if hit else 0.0
                modeled_slip_usdt = leg1_slip + exit_slip

                eq_before = equity
                equity += net
                peak_realized = max(peak_realized, equity)
                max_dd_realized = max(max_dd_realized, ((peak_realized - equity) / peak_realized) * 100.0)

                bar_realized_pnl += net
                if net > 0:
                    bar_realized_gp += net
                else:
                    bar_realized_gl += abs(net)

                if cfg.use_circuit_breaker:
                    st_cb = cb_state[date_utc]
                    st_cb["realized_pnl"] += net
                    st_cb["consecutive_losses"] = (st_cb["consecutive_losses"] + 1) if net < 0 else 0
                    dd_day = (-st_cb["realized_pnl"] / st_cb["starting_equity"]) * 100.0 if st_cb["starting_equity"] > 0 and st_cb["realized_pnl"] < 0 else 0.0
                    if dd_day >= cfg.daily_dd_limit_pct or st_cb["consecutive_losses"] >= cfg.max_consecutive_losses:
                        st_cb["locked"] = True

                sleeve_name = pos.get("sleeve", "CTA")
                sleeve_counts[sleeve_name] = sleeve_counts.get(sleeve_name, 0) + 1
                holding_bars = max(1, round((ts - pos["opened_at_ms"]) / 14_400_000))
                closed_trades.append(
                    {
                        "trade_id": f"b4h_{len(closed_trades) + 1:04d}",
                        "window_split": window_label if window_label != "FULL" else ("IS" if ts < datasets["BTCUSDT"]["perp_4h"][len(datasets["BTCUSDT"]["perp_4h"]) - 180 * 6].close_time_ms else "OOS"),
                        "symbol": sym,
                        "sleeve": sleeve_name,
                        "direction": "LONG" if pos["is_long"] else "SHORT",
                        "tier": _symbol_tier(sym),
                        "opened_at_ms": pos["opened_at_ms"],
                        "entry_utc": datetime.fromtimestamp(pos["opened_at_ms"] / 1000, tz=timezone.utc).isoformat(),
                        "closed_at_ms": ts,
                        "exit_utc": dt.isoformat(),
                        "entry_leg1": round(pos["leg1_entry"], 6),
                        "entry": round(pos["entry"], 6),
                        "exit": round(exit_px, 6),
                        "legs_filled": pos["legs_filled"],
                        "leg_fills": json.dumps(pos["leg_fills"]),
                        "qty": round(pos["qty"], 6),
                        "notional": round(pos["notional"], 2),
                        "risk_usdt": round(pos["risk_usdt"], 2),
                        "initial_stop": round(pos["initial_stop"], 6),
                        "exit_reason": "TRAIL_STOP" if hit else "END_OF_DATA",
                        "net_r": round(net_r_exact, 2),
                        "net_r_exact": net_r_exact,
                        "gross_r": round(gross_r_exact, 4),
                        "gross_pnl": round(gross, 2),
                        "net_pnl": round(net, 2),
                        "net_pnl_exact": net,
                        "fees": round(fees, 2),
                        "funding": round(pos["funding_pnl"], 2),
                        "modeled_slippage_usdt": round(modeled_slip_usdt, 2),
                        "holding_bars": holding_bars,
                        "holding_hours": holding_bars * 4,
                        "concurrent_open_at_entry": pos["concurrent_open_at_entry"],
                        "same_dir_open_at_entry": pos["same_dir_open_at_entry"],
                        "portfolio_exposure_pct_at_entry": round(pos["portfolio_exposure_pct_at_entry"], 2),
                        "initial_heat_pct_at_entry": round(pos["initial_heat_pct_at_entry"], 2),
                        "current_heat_pct_at_entry": round(pos["current_heat_pct_at_entry"], 2),
                        "equity_before": round(eq_before, 2),
                        "equity_after": round(equity, 2),
                    }
                )
                equity_curve.append({"timestamp_ms": ts, "equity": round(equity, 2)})
                per_sym_pnls[sym].append(net)
                to_close.append(pos_key)

        for pos_key in to_close:
            del open_positions[pos_key]

        cb_locked = bool(cb_state.get(date_utc, {}).get("locked", False)) if cfg.use_circuit_breaker else False
        macro_mult = 1.0
        macro_halt = False
        if cfg.use_macro_guard:
            if cal_payload is not None:
                # Evaluate in-memory calendar list
                b_before = 60
                b_after = 30
                c_before = 240
                for ev in cal_payload["events"]:
                    ev_dt = datetime.fromisoformat(ev["timestamp_utc"].replace("Z", "+00:00")).astimezone(timezone.utc)
                    delta_min = (ev_dt - dt).total_seconds() / 60.0
                    if -b_after <= delta_min <= b_before:
                        macro_halt = True
                        macro_mult = 0.0
                        break
                    if b_before < delta_min <= c_before:
                        macro_mult = 0.5
            elif CALENDAR_PATH.exists():
                m_res = evaluate_macro_regime(CALENDAR_PATH, now_utc=dt)
                macro_halt = m_res["regime"] == "HALT"
                macro_mult = float(m_res["size_multiplier"])

        # 2. Scan new entries unless final bar or halted
        if ts != timeline[-1] and not cb_locked and not macro_halt:
            # 2A. Sleeve A: CTA
            if cfg.enable_cta_sleeve:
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
                        if not is_priority_major and open_core >= cfg.max_concurrent:
                            continue
                        if is_priority_major and open_core >= cfg.max_concurrent + 1:
                            continue
                        if not is_priority_major and week_counts.get(wk, 0) >= cfg.max_per_week:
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
                    if not macro:
                        continue

                    if not cfg.naive_donchian_only:
                        vol_ok = b.volume >= (sum(c.volume for c in win) / len(win)) * 1.05
                        sbs = [
                            st["spot_map"][perp[k].open_time_ms]
                            for k in range(idx - 2, idx + 1)
                            if perp[k].open_time_ms in st["spot_map"]
                        ]
                        sv = sum(x.volume for x in sbs)
                        si = sum(x.cvd_delta for x in sbs) / sv if sv > 0 else 0.0
                        spot_ok = (si > 0.0) if is_long else (si < 0.0)
                        if not (vol_ok and spot_ok):
                            continue

                        vah, val = _causal_vp_va(perp, idx, lookback=42, bins=28)
                        outside_va = (b.close > vah) if is_long else (b.close < val)
                        if not outside_va:
                            continue

                        if is_long and st["stoch_k"][idx] >= 95.0 and st["stoch_k"][idx - 1] >= 95.0:
                            continue
                        if (not is_long) and st["stoch_k"][idx] <= 5.0 and st["stoch_k"][idx - 1] <= 5.0:
                            continue

                    _, fr_z = _funding_zscore(st["funding"], b.close_time_ms, window=cfg.funding_z_window)
                    with_crowd = (is_long and fr_z >= 1.5) or (not is_long and fr_z <= -1.5)
                    rmult = (0.5 if is_satellite else 1.0) * (1.0 if cfg.naive_donchian_only else (0.5 if with_crowd else 1.0)) * macro_mult
                    if rmult <= 0:
                        continue

                    atr = b.close * (compute_causal_atr_pct(perp, idx, 14) / 100.0)
                    if atr <= 0:
                        continue
                    entry = b.close * (1.0 + cfg.slip_one_way if is_long else 1.0 - cfg.slip_one_way)
                    sl_dist = max(b.close * 0.015, atr * 3.0)
                    risk_usdt = equity * (cfg.risk_pct / 100.0) * rmult

                    if cfg.use_smart_leverage:
                        sl_pct = (sl_dist / entry) * 100.0
                        lev, _ = compute_smart_isolated_leverage(sl_pct, min_leverage=5.0, max_leverage=20.0)
                        notional_cap = equity * lev
                    else:
                        notional_cap = equity * 3.0

                    full_qty = min(risk_usdt / (sl_dist + entry * (cfg.fee_rt + 2.0 * cfg.slip_one_way)), notional_cap / entry)

                    snap = _portfolio_exposure_snapshot(
                        open_positions, sym_state, ts, equity, cfg.fee_rt, cfg.slip_one_way, cfg.stress_gap_bps
                    )
                    same_dir_cnt = snap["open_long"] if is_long else snap["open_short"]

                    if cfg.naive_donchian_only:
                        q1 = full_qty
                        pending_legs = []
                    else:
                        q1 = full_qty * 0.50
                        p2 = entry + 0.80 * sl_dist if is_long else entry - 0.80 * sl_dist
                        p3 = entry + 1.60 * sl_dist if is_long else entry - 1.60 * sl_dist
                        pending_legs = [
                            {"px": p2, "qty": full_qty * 0.30, "filled": False},
                            {"px": p3, "qty": full_qty * 0.20, "filled": False},
                        ]

                    init_stop = entry - sl_dist if is_long else entry + sl_dist
                    open_positions[sym] = {
                        "symbol": sym,
                        "sleeve": "CTA",
                        "is_long": is_long,
                        "opened_at_ms": ts,
                        "leg1_raw_close": b.close,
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
                        "leg_fills": [{"leg": 1, "px": round(entry, 6), "qty": q1, "ts_ms": ts}],
                        "pending_legs": pending_legs,
                        "concurrent_open_at_entry": int(snap["open_total"]),
                        "same_dir_open_at_entry": int(same_dir_cnt),
                        "portfolio_exposure_pct_at_entry": float(snap["gross_notional_pct"]),
                        "initial_heat_pct_at_entry": float(snap["initial_heat_pct"]),
                        "current_heat_pct_at_entry": float(snap["current_heat_pct"]),
                    }
                    week_counts[wk] = week_counts.get(wk, 0) + 1

            # 2B. Sleeve B: WICK
            if cfg.enable_wick_sleeve and not cfg.naive_donchian_only:
                for sym in UNIVERSE:
                    w_key = f"{sym}:WICK"
                    if w_key in open_positions:
                        continue
                    open_wick = sum(1 for p in open_positions.values() if p.get("sleeve") == "WICK")
                    if open_wick >= cfg.max_wick_slots:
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
                    raw_sl = b.close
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
                    _, fr_z = _funding_zscore(st["funding"], b.close_time_ms, window=cfg.funding_z_window)
                    with_crowd = (is_long and fr_z >= 1.5) or ((not is_long) and fr_z <= -1.5)
                    rmult = (0.5 if is_satellite else 1.0) * (0.5 if with_crowd else 1.0) * macro_mult
                    if rmult <= 0:
                        continue

                    entry = b.close * (1.0 + cfg.slip_one_way if is_long else 1.0 - cfg.slip_one_way)
                    sl_dist = max(abs(entry - raw_sl), b.close * 0.015, atr * 1.0)
                    risk_usdt = equity * (cfg.wick_risk_pct / 100.0) * rmult

                    if cfg.use_smart_leverage:
                        sl_pct = (sl_dist / entry) * 100.0
                        lev, _ = compute_smart_isolated_leverage(sl_pct, min_leverage=5.0, max_leverage=20.0)
                        notional_cap = equity * lev
                    else:
                        notional_cap = equity * 3.0

                    qty = min(risk_usdt / (sl_dist + entry * (cfg.fee_rt + 2.0 * cfg.slip_one_way)), notional_cap / entry)

                    snap = _portfolio_exposure_snapshot(
                        open_positions, sym_state, ts, equity, cfg.fee_rt, cfg.slip_one_way, cfg.stress_gap_bps
                    )
                    same_dir_cnt = snap["open_long"] if is_long else snap["open_short"]
                    init_stop = entry - sl_dist if is_long else entry + sl_dist

                    open_positions[w_key] = {
                        "symbol": sym,
                        "sleeve": "WICK",
                        "is_long": is_long,
                        "opened_at_ms": ts,
                        "leg1_raw_close": b.close,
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
                        "leg_fills": [{"leg": 1, "px": round(entry, 6), "qty": qty, "ts_ms": ts}],
                        "pending_legs": [],
                        "concurrent_open_at_entry": int(snap["open_total"]),
                        "same_dir_open_at_entry": int(same_dir_cnt),
                        "portfolio_exposure_pct_at_entry": float(snap["gross_notional_pct"]),
                        "initial_heat_pct_at_entry": float(snap["initial_heat_pct"]),
                        "current_heat_pct_at_entry": float(snap["current_heat_pct"]),
                    }

        # 3. Record 4H MTM portfolio snapshot AFTER entries & exits at bar close `ts`
        unrealized_total = 0.0
        for pos in open_positions.values():
            st = sym_state[pos["symbol"]]
            idx = st["idx_by_ms"].get(ts)
            mark_px = st["perp"][idx].close if idx is not None else pos["entry"]
            unrealized_total += _unrealized_position_pnl(pos, mark_px, cfg.fee_rt)

        mtm_equity = equity + unrealized_total
        peak_mtm = max(peak_mtm, mtm_equity)
        max_dd_mtm = max(max_dd_mtm, ((peak_mtm - mtm_equity) / peak_mtm) * 100.0 if peak_mtm > 0 else 0.0)
        bar_mtm_pnl = mtm_equity - prev_mtm_equity
        bar_mtm_ret = (bar_mtm_pnl / prev_mtm_equity) if prev_mtm_equity > 0 else 0.0
        prev_mtm_equity = mtm_equity

        exp_snap = _portfolio_exposure_snapshot(
            open_positions, sym_state, ts, mtm_equity, cfg.fee_rt, cfg.slip_one_way, cfg.stress_gap_bps
        )
        avg_corr = _compute_pairwise_corr(ret_history, lookback=42)

        bar_series_4h.append(
            {
                "timestamp_ms": ts,
                "utc": dt.isoformat(),
                "date_utc": date_utc,
                "realized_equity": equity,
                "mtm_equity": mtm_equity,
                "bar_mtm_pnl": bar_mtm_pnl,
                "bar_mtm_ret": bar_mtm_ret,
                "bar_realized_pnl": bar_realized_pnl,
                "open_total": int(exp_snap["open_total"]),
                "open_long": int(exp_snap["open_long"]),
                "open_short": int(exp_snap["open_short"]),
                "max_same_dir": int(exp_snap["max_same_dir"]),
                "gross_notional_pct": float(exp_snap["gross_notional_pct"]),
                "initial_heat_pct": float(exp_snap["initial_heat_pct"]),
                "current_heat_pct": float(exp_snap["current_heat_pct"]),
                "stressed_heat_pct": float(exp_snap["stressed_heat_pct"]),
                "avg_pairwise_corr": avg_corr,
            }
        )

        # Aggregate daily UTC bucket
        db = daily_buckets.get(date_utc)
        if db is None:
            daily_buckets[date_utc] = {
                "date_utc": date_utc,
                "timestamp_ms": ts,
                "realized_equity": equity,
                "mtm_equity": mtm_equity,
                "mtm_pnl": bar_mtm_pnl,
                "realized_pnl": bar_realized_pnl,
                "realized_gp": bar_realized_gp,
                "realized_gl": bar_realized_gl,
                "max_open_total": int(exp_snap["open_total"]),
                "max_same_dir": int(exp_snap["max_same_dir"]),
                "max_initial_heat_pct": float(exp_snap["initial_heat_pct"]),
                "max_current_heat_pct": float(exp_snap["current_heat_pct"]),
                "max_stressed_heat_pct": float(exp_snap["stressed_heat_pct"]),
            }
        else:
            db["timestamp_ms"] = ts
            db["realized_equity"] = equity
            db["mtm_equity"] = mtm_equity
            db["mtm_pnl"] += bar_mtm_pnl
            db["realized_pnl"] += bar_realized_pnl
            db["realized_gp"] += bar_realized_gp
            db["realized_gl"] += bar_realized_gl
            db["max_open_total"] = max(db["max_open_total"], int(exp_snap["open_total"]))
            db["max_same_dir"] = max(db["max_same_dir"], int(exp_snap["max_same_dir"]))
            db["max_initial_heat_pct"] = max(db["max_initial_heat_pct"], float(exp_snap["initial_heat_pct"]))
            db["max_current_heat_pct"] = max(db["max_current_heat_pct"], float(exp_snap["current_heat_pct"]))
            db["max_stressed_heat_pct"] = max(db["max_stressed_heat_pct"], float(exp_snap["stressed_heat_pct"]))

    daily_series: list[dict[str, Any]] = []
    prev_day_mtm = initial_equity
    for d_key in sorted(daily_buckets):
        rec = daily_buckets[d_key]
        day_ret = (rec["mtm_equity"] / prev_day_mtm - 1.0) if prev_day_mtm > 0 else 0.0
        rec["mtm_return"] = day_ret
        prev_day_mtm = rec["mtm_equity"]
        daily_series.append(rec)

    n = len(closed_trades)
    weeks = max(1.0, (end_ms - start_ms) / (7.0 * 86_400_000.0))
    wins = [t for t in closed_trades if t["net_pnl_exact"] > 0]
    losses = [t for t in closed_trades if t["net_pnl_exact"] <= 0]
    gp = sum(t["net_pnl_exact"] for t in wins)
    gl = abs(sum(t["net_pnl_exact"] for t in losses))
    pf = gp / gl if gl > 0 else (99.0 if gp > 0 else 0.0)
    net_pct = ((equity - initial_equity) / initial_equity) * 100.0
    calmar = (net_pct / max_dd_realized) if max_dd_realized > 0 else 0.0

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
        "max_dd": round(max_dd_realized, 2),
        "max_dd_mtm": round(max_dd_mtm, 2),
        "calmar": round(calmar, 2),
        "total_fees": round(sum(t["fees"] for t in closed_trades), 2),
        "total_funding": round(sum(t["funding"] for t in closed_trades), 2),
        "ending_equity": round(equity, 2),
        "per_symbol": per_sym,
        "equity_curve": equity_curve,
        "trades": closed_trades,
        "bar_series_4h": bar_series_4h,
        "daily_series": daily_series,
    }


def load_cached_365d_universe() -> tuple[dict[str, dict[str, Any]], int, int, int]:
    datasets = {sym: load_4h_symbol(sym, days=365) for sym in UNIVERSE}
    btc_perp = datasets["BTCUSDT"]["perp_4h"]
    split_idx = len(btc_perp) - 180 * 6
    is_start_ms = btc_perp[160].close_time_ms
    split_ms = btc_perp[split_idx].close_time_ms
    end_ms = btc_perp[-1].close_time_ms
    return datasets, is_start_ms, split_ms, end_ms
