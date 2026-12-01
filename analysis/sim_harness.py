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
    # Diagnostic / baseline toggles (all defaults match exact frozen v3.1)
    use_circuit_breaker: bool = False
    use_mtm_circuit_breaker: bool = False
    daily_dd_limit_pct: float = 3.0
    max_consecutive_losses: int = 3
    use_macro_guard: bool = False
    use_smart_leverage: bool = False
    funding_z_window: int = 90
    naive_donchian_only: bool = False
    stress_gap_bps: float = 20.0
    # Universe & tier overrides
    universe: tuple[str, ...] | None = None
    core_symbols: tuple[str, ...] | None = None
    priority_majors: tuple[str, ...] | None = None
    satellite_symbols: tuple[str, ...] | None = None
    # Sleeve & gate ablation / parameter stability toggles (Phase D)
    wick_shared_slots: bool = False
    cta_gate_ema: bool = True
    cta_gate_vol: bool = True
    cta_gate_spot_cvd: bool = True
    cta_gate_outside_va: bool = True
    cta_gate_not_pinned: bool = True
    cta_not_pinned_thresh: float = 95.0
    cta_use_pyramid: bool = True
    cta_move_sl_to_be_on_add: bool = False
    wick_gate_ema: bool = True
    wick_gate_range: bool = True
    wick_gate_wick_ratio: bool = True
    wick_min_ratio: float = 0.50
    wick_gate_close_pos: bool = True
    wick_gate_stoch_flush: bool = True
    wick_stoch_flush_thresh: float = 25.0
    wick_gate_spot_cvd: bool = True
    wick_use_prev_bar_atr: bool = False
    # Execution realism toggles (Phase E)
    slip_entry_core: float | None = None
    slip_stop_core: float | None = None
    slip_entry_sat: float | None = None
    slip_stop_sat: float | None = None
    slip_on_pyramid_adds: bool = False
    entry_fill_mode: str = "close_t"  # close_t | next_bar_open | delay_1m | delay_5m | delay_15m
    latency_anchor_stop_to_signal: bool = False
    intrabar_mode: str = "frozen"  # frozen | conservative_stop_first | worst_case_add_then_stop
    # Portfolio heat caps (Phase F)
    max_same_dir_heat_pct: float | None = None
    max_total_heat_pct: float | None = None


def _symbol_tier(
    sym: str,
    priority_majors: tuple[str, ...] | list[str] = PRIORITY_MAJORS,
    satellite_symbols: tuple[str, ...] | list[str] = SATELLITE_SYMBOLS,
) -> str:
    if sym in priority_majors:
        return "PRIORITY_MAJOR"
    if sym in satellite_symbols:
        return "SATELLITE"
    return "CORE_ALT"


def _resolve_slippage(cfg: SimConfig, is_satellite: bool) -> tuple[float, float]:
    if is_satellite:
        se = cfg.slip_entry_sat if cfg.slip_entry_sat is not None else cfg.slip_one_way
        ss = cfg.slip_stop_sat if cfg.slip_stop_sat is not None else cfg.slip_one_way
    else:
        se = cfg.slip_entry_core if cfg.slip_entry_core is not None else cfg.slip_one_way
        ss = cfg.slip_stop_core if cfg.slip_stop_core is not None else cfg.slip_one_way
    return se, ss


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
    cfg: SimConfig | None = None,
    sat_symbols: tuple[str, ...] | list[str] = SATELLITE_SYMBOLS,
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
            "long_initial_heat_pct": 0.0,
            "short_initial_heat_pct": 0.0,
            "net_same_dir_initial_heat_pct": 0.0,
            "long_current_heat_pct": 0.0,
            "short_current_heat_pct": 0.0,
            "net_same_dir_current_heat_pct": 0.0,
            "long_stressed_heat_pct": 0.0,
            "short_stressed_heat_pct": 0.0,
            "net_same_dir_stressed_heat_pct": 0.0,
        }

    gross_notional = 0.0
    initial_heat = 0.0
    current_heat = 0.0
    stressed_heat = 0.0
    long_initial = 0.0
    short_initial = 0.0
    long_current = 0.0
    short_current = 0.0
    long_stressed = 0.0
    short_stressed = 0.0
    stress_slip = stress_gap_bps / 10000.0

    for pos in open_positions.values():
        sym = pos["symbol"]
        st = sym_state[sym]
        idx = st["idx_by_ms"].get(ts)
        mark_px = st["perp"][idx].close if idx is not None else pos["entry"]
        qty = pos["qty"]
        gross_notional += qty * mark_px
        init_r = pos["risk_usdt"]
        initial_heat += init_r

        slip_stop_eff = slip_one_way
        if cfg is not None:
            _, slip_stop_eff = _resolve_slippage(cfg, sym in sat_symbols)

        # Current mark-to-stop open risk (includes remaining exit fee + modeled stop slip)
        if pos["is_long"]:
            stop_loss_at_stop = (mark_px - pos["trail_stop"]) * qty + (qty * pos["trail_stop"] * (fee_rt * 0.5 + slip_stop_eff))
            stressed_loss = (mark_px - pos["trail_stop"]) * qty + (qty * pos["trail_stop"] * (fee_rt * 0.5 + stress_slip))
        else:
            stop_loss_at_stop = (pos["trail_stop"] - mark_px) * qty + (qty * pos["trail_stop"] * (fee_rt * 0.5 + slip_stop_eff))
            stressed_loss = (pos["trail_stop"] - mark_px) * qty + (qty * pos["trail_stop"] * (fee_rt * 0.5 + stress_slip))

        # Pending pyramid adds increase stressed risk if price gaps/whipsaws
        pending_extra = 0.0
        for leg in pos.get("pending_legs", []):
            if not leg["filled"]:
                pending_extra += leg["qty"] * abs(leg["px"] - pos["trail_stop"])

        cur_r = max(0.0, stop_loss_at_stop)
        str_r = max(0.0, stressed_loss) + pending_extra
        current_heat += cur_r
        stressed_heat += str_r
        if pos["is_long"]:
            long_initial += init_r
            long_current += cur_r
            long_stressed += str_r
        else:
            short_initial += init_r
            short_current += cur_r
            short_stressed += str_r

    inv_eq = 100.0 / mtm_equity
    li, si = long_initial * inv_eq, short_initial * inv_eq
    lc, sc = long_current * inv_eq, short_current * inv_eq
    ls, ss = long_stressed * inv_eq, short_stressed * inv_eq
    return {
        "open_total": open_total,
        "open_long": open_long,
        "open_short": open_short,
        "max_same_dir": max_same_dir,
        "gross_notional_pct": gross_notional * inv_eq,
        "initial_heat_pct": initial_heat * inv_eq,
        "current_heat_pct": current_heat * inv_eq,
        "stressed_heat_pct": stressed_heat * inv_eq,
        "long_initial_heat_pct": li,
        "short_initial_heat_pct": si,
        "net_same_dir_initial_heat_pct": max(li, si),
        "long_current_heat_pct": lc,
        "short_current_heat_pct": sc,
        "net_same_dir_current_heat_pct": max(lc, sc),
        "long_stressed_heat_pct": ls,
        "short_stressed_heat_pct": ss,
        "net_same_dir_stressed_heat_pct": max(ls, ss),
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
    split_ms: int | None = None,
    latency_price_map: dict[tuple[str, int], dict[str, float]] | None = None,
) -> dict[str, Any]:
    """
    Exact instrumented replica of `engine.backtest.basket_4h.simulate_portfolio` when `cfg=SimConfig()`.
    Adds full trade-ledger fields, 4H bar-level MTM series, daily PnL series, and diagnostic toggles.
    """
    cfg = cfg or SimConfig()
    universe = tuple(cfg.universe) if cfg.universe is not None else tuple(UNIVERSE)
    priority_majors = tuple(cfg.priority_majors) if cfg.priority_majors is not None else tuple(PRIORITY_MAJORS)
    satellite_symbols = tuple(cfg.satellite_symbols) if cfg.satellite_symbols is not None else tuple(SATELLITE_SYMBOLS)
    if cfg.core_symbols is not None:
        core_symbols = tuple(cfg.core_symbols)
    else:
        core_symbols = tuple(s for s in universe if s not in satellite_symbols)

    if split_ms is None and window_label == "FULL" and "BTCUSDT" in datasets and len(datasets["BTCUSDT"]["perp_4h"]) > 180 * 6:
        btc_perp = datasets["BTCUSDT"]["perp_4h"]
        split_ms = btc_perp[len(btc_perp) - 180 * 6].close_time_ms

    sym_state: dict[str, dict[str, Any]] = {}
    all_times: set[int] = set()
    for sym, ds in datasets.items():
        if sym not in universe:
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
    peak_realized = equity
    max_dd_realized = 0.0
    peak_mtm = equity
    max_dd_mtm = 0.0

    open_positions: dict[str, dict[str, Any]] = {}
    week_counts: dict[tuple[int, int], int] = {}
    closed_trades: list[dict[str, Any]] = []
    equity_curve: list[dict[str, Any]] = [{"timestamp_ms": timeline[0], "equity": round(equity, 2)}] if timeline else []
    per_sym_pnls: dict[str, list[float]] = {s: [] for s in universe}
    sleeve_counts: dict[str, int] = {"CTA": 0, "WICK": 0}

    # Diagnostic counters
    same_bar_add_and_stop_count = 0
    same_bar_multi_add_count = 0
    stop_gap_open_count = 0
    stop_gap_extra_loss_usdt = 0.0
    heat_cap_blocked_count = 0
    latency_stopped_before_fill_count = 0
    latency_missing_count = 0

    # Diagnostic state: SQLite-equivalent daily circuit breaker
    cb_state: dict[str, dict[str, Any]] = {}
    # Ret history for rolling correlation
    ret_history: dict[str, list[float]] = {s: [] for s in universe}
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

    def _compute_mtm_eq(cur_ts: int, real_eq: float) -> float:
        unr = 0.0
        for p in open_positions.values():
            pst = sym_state[p["symbol"]]
            pidx = pst["idx_by_ms"].get(cur_ts)
            mpx = pst["perp"][pidx].close if pidx is not None else p["entry"]
            unr += _unrealized_position_pnl(p, mpx, cfg.fee_rt)
        return real_eq + unr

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

        if (cfg.use_circuit_breaker or cfg.use_mtm_circuit_breaker) and date_utc not in cb_state:
            cb_state[date_utc] = {
                "starting_equity": equity,
                "starting_mtm_equity": prev_mtm_equity,
                "realized_pnl": 0.0,
                "consecutive_losses": 0,
                "locked": False,
            }

        bar_realized_pnl = 0.0
        bar_realized_gp = 0.0
        bar_realized_gl = 0.0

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
            slip_entry_pos, slip_stop_pos = _resolve_slippage(cfg, sym in satellite_symbols)

            def _apply_pending_adds() -> int:
                trig_cnt = 0
                for leg in pos["pending_legs"]:
                    if not leg["filled"]:
                        triggered = (pos["is_long"] and b.high >= leg["px"]) or (
                            (not pos["is_long"]) and b.low <= leg["px"]
                        )
                        if triggered:
                            trig_cnt += 1
                            leg["filled"] = True
                            fill_px = leg["px"]
                            if cfg.slip_on_pyramid_adds:
                                fill_px = leg["px"] * (1.0 + slip_entry_pos if pos["is_long"] else 1.0 - slip_entry_pos)
                            new_qty = pos["qty"] + leg["qty"]
                            pos["entry"] = (pos["entry"] * pos["qty"] + fill_px * leg["qty"]) / new_qty
                            pos["qty"] = new_qty
                            pos["notional"] += leg["qty"] * fill_px
                            pos["legs_filled"] += 1
                            pos["leg_fills"].append({"leg": pos["legs_filled"], "px": round(fill_px, 6), "qty": leg["qty"], "ts_ms": ts})
                            if cfg.slip_on_pyramid_adds:
                                pos["add_slip_usdt"] = pos.get("add_slip_usdt", 0.0) + leg["qty"] * leg["px"] * slip_entry_pos
                            if cfg.cta_move_sl_to_be_on_add:
                                if pos["is_long"]:
                                    pos["trail_stop"] = max(pos["trail_stop"], pos["entry"])
                                else:
                                    pos["trail_stop"] = min(pos["trail_stop"], pos["entry"])
                return trig_cnt

            # Count intrabar ambiguities regardless of mode
            unfilled_triggered = sum(
                1
                for leg in pos["pending_legs"]
                if not leg["filled"]
                and ((pos["is_long"] and b.high >= leg["px"]) or ((not pos["is_long"]) and b.low <= leg["px"]))
            )
            if unfilled_triggered >= 2:
                same_bar_multi_add_count += 1
            stop_touched_pre = (pos["is_long"] and b.low <= pos["trail_stop"]) or (
                (not pos["is_long"]) and b.high >= pos["trail_stop"]
            )
            if unfilled_triggered >= 1 and stop_touched_pre:
                same_bar_add_and_stop_count += 1

            hit = False
            exit_px = b.close
            gapped_open = False
            stop_ref_px = pos["trail_stop"]

            if cfg.intrabar_mode == "conservative_stop_first":
                # Check stop BEFORE filling adds; handle open-gap across trail_stop
                if pos["is_long"] and b.low <= pos["trail_stop"]:
                    hit = True
                    if b.open <= pos["trail_stop"]:
                        gapped_open = True
                        stop_ref_px = b.open
                        exit_px = b.open * (1.0 - slip_stop_pos)
                    else:
                        exit_px = pos["trail_stop"] * (1.0 - slip_stop_pos)
                elif (not pos["is_long"]) and b.high >= pos["trail_stop"]:
                    hit = True
                    if b.open >= pos["trail_stop"]:
                        gapped_open = True
                        stop_ref_px = b.open
                        exit_px = b.open * (1.0 + slip_stop_pos)
                    else:
                        exit_px = pos["trail_stop"] * (1.0 + slip_stop_pos)

                if not hit:
                    _apply_pending_adds()
                    if pos["is_long"]:
                        pos["extreme"] = max(pos["extreme"], b.high)
                        cur_atr = b.close * (compute_causal_atr_pct(st["perp"], idx, 14) / 100.0)
                        pos["trail_stop"] = max(
                            pos["trail_stop"], pos["extreme"] - max(b.close * 0.015, cur_atr * 3.0)
                        )
                    else:
                        pos["extreme"] = min(pos["extreme"], b.low)
                        cur_atr = b.close * (compute_causal_atr_pct(st["perp"], idx, 14) / 100.0)
                        pos["trail_stop"] = min(
                            pos["trail_stop"], pos["extreme"] + max(b.close * 0.015, cur_atr * 3.0)
                        )

                for fp in st["funding"]:
                    if prev_ms < fp.funding_time_ms <= b.close_time_ms:
                        pay = (pos["qty"] * b.close) * fp.funding_rate
                        pos["funding_pnl"] += -pay if pos["is_long"] else pay
            else:
                # "frozen" or "worst_case_add_then_stop": fill pending adds first
                _apply_pending_adds()

                for fp in st["funding"]:
                    if prev_ms < fp.funding_time_ms <= b.close_time_ms:
                        pay = (pos["qty"] * b.close) * fp.funding_rate
                        pos["funding_pnl"] += -pay if pos["is_long"] else pay

                allow_gap_fill = cfg.intrabar_mode == "worst_case_add_then_stop"
                if pos["is_long"]:
                    if b.low <= pos["trail_stop"]:
                        hit = True
                        if allow_gap_fill and b.open <= pos["trail_stop"]:
                            gapped_open = True
                            stop_ref_px = b.open
                            exit_px = b.open * (1.0 - slip_stop_pos)
                        else:
                            exit_px = pos["trail_stop"] * (1.0 - slip_stop_pos)
                    else:
                        pos["extreme"] = max(pos["extreme"], b.high)
                        cur_atr = b.close * (compute_causal_atr_pct(st["perp"], idx, 14) / 100.0)
                        pos["trail_stop"] = max(
                            pos["trail_stop"], pos["extreme"] - max(b.close * 0.015, cur_atr * 3.0)
                        )
                else:
                    if b.high >= pos["trail_stop"]:
                        hit = True
                        if allow_gap_fill and b.open >= pos["trail_stop"]:
                            gapped_open = True
                            stop_ref_px = b.open
                            exit_px = b.open * (1.0 + slip_stop_pos)
                        else:
                            exit_px = pos["trail_stop"] * (1.0 + slip_stop_pos)
                    else:
                        pos["extreme"] = min(pos["extreme"], b.low)
                        cur_atr = b.close * (compute_causal_atr_pct(st["perp"], idx, 14) / 100.0)
                        pos["trail_stop"] = min(
                            pos["trail_stop"], pos["extreme"] + max(b.close * 0.015, cur_atr * 3.0)
                        )

            if hit and ((pos["is_long"] and b.open <= pos["trail_stop"]) or ((not pos["is_long"]) and b.open >= pos["trail_stop"])):
                stop_gap_open_count += 1
                gap_diff = abs(pos["trail_stop"] - b.open) * pos["qty"]
                stop_gap_extra_loss_usdt += gap_diff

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
                leg1_slip = pos["leg1_qty"] * pos["leg1_raw_fill"] * slip_entry_pos
                add_slip = pos.get("add_slip_usdt", 0.0)
                exit_slip = pos["qty"] * (stop_ref_px if hit else b.close) * slip_stop_pos if hit else 0.0
                modeled_slip_usdt = leg1_slip + add_slip + exit_slip

                eq_before = equity
                equity += net
                peak_realized = max(peak_realized, equity)
                max_dd_realized = max(max_dd_realized, ((peak_realized - equity) / peak_realized) * 100.0)

                bar_realized_pnl += net
                if net > 0:
                    bar_realized_gp += net
                else:
                    bar_realized_gl += abs(net)

                if cfg.use_circuit_breaker or cfg.use_mtm_circuit_breaker:
                    st_cb = cb_state[date_utc]
                    st_cb["realized_pnl"] += net
                    st_cb["consecutive_losses"] = (st_cb["consecutive_losses"] + 1) if net < 0 else 0
                    dd_day = (-st_cb["realized_pnl"] / st_cb["starting_equity"]) * 100.0 if st_cb["starting_equity"] > 0 and st_cb["realized_pnl"] < 0 else 0.0
                    if dd_day >= cfg.daily_dd_limit_pct or st_cb["consecutive_losses"] >= cfg.max_consecutive_losses:
                        st_cb["locked"] = True

                sleeve_name = pos.get("sleeve", "CTA")
                sleeve_counts[sleeve_name] = sleeve_counts.get(sleeve_name, 0) + 1
                holding_bars = max(1, round((ts - pos["opened_at_ms"]) / 14_400_000))
                if window_label != "FULL":
                    w_split = window_label
                elif split_ms is not None:
                    w_split = "IS" if ts < split_ms else "OOS"
                else:
                    w_split = "FULL"
                closed_trades.append(
                    {
                        "trade_id": f"b4h_{len(closed_trades) + 1:04d}",
                        "window_split": w_split,
                        "symbol": sym,
                        "sleeve": sleeve_name,
                        "direction": "LONG" if pos["is_long"] else "SHORT",
                        "tier": _symbol_tier(sym, priority_majors, satellite_symbols),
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
                        "exit_reason": ("TRAIL_STOP_GAP" if gapped_open else "TRAIL_STOP") if hit else "END_OF_DATA",
                        "net_r": round(net_r_exact, 2),
                        "net_r_exact": net_r_exact,
                        "gross_r": round(gross_r_exact, 4),
                        "gross_pnl": round(gross, 2),
                        "net_pnl": round(net, 2),
                        "net_pnl_exact": net,
                        "fees": round(fees, 2),
                        "funding": round(pos["funding_pnl"], 2),
                        "modeled_slippage_usdt": round(modeled_slip_usdt, 2),
                        "signed_drift_bps": round(pos.get("signed_drift_bps", 0.0), 3),
                        "holding_bars": holding_bars,
                        "holding_hours": holding_bars * 4,
                        "concurrent_open_at_entry": pos["concurrent_open_at_entry"],
                        "same_dir_open_at_entry": pos["same_dir_open_at_entry"],
                        "portfolio_exposure_pct_at_entry": round(pos["portfolio_exposure_pct_at_entry"], 2),
                        "initial_heat_pct_at_entry": round(pos["initial_heat_pct_at_entry"], 2),
                        "current_heat_pct_at_entry": round(pos["current_heat_pct_at_entry"], 2),
                        "net_same_dir_initial_heat_pct_at_entry": round(pos["net_same_dir_initial_heat_pct_at_entry"], 2),
                        "net_same_dir_current_heat_pct_at_entry": round(pos["net_same_dir_current_heat_pct_at_entry"], 2),
                        "stressed_heat_pct_at_entry": round(pos["stressed_heat_pct_at_entry"], 2),
                        "equity_before": round(eq_before, 2),
                        "equity_after": round(equity, 2),
                    }
                )
                equity_curve.append({"timestamp_ms": ts, "equity": round(equity, 2)})
                per_sym_pnls[sym].append(net)
                to_close.append(pos_key)

        for pos_key in to_close:
            del open_positions[pos_key]

        cb_locked = False
        if cfg.use_circuit_breaker or cfg.use_mtm_circuit_breaker:
            st_cb = cb_state[date_utc]
            if cfg.use_mtm_circuit_breaker:
                cur_mtm_pre = _compute_mtm_eq(ts, equity)
                s_mtm = st_cb["starting_mtm_equity"]
                dd_mtm_day = ((s_mtm - cur_mtm_pre) / s_mtm) * 100.0 if s_mtm > 0 and cur_mtm_pre < s_mtm else 0.0
                if dd_mtm_day >= cfg.daily_dd_limit_pct:
                    st_cb["locked"] = True
            cb_locked = bool(st_cb.get("locked", False))

        macro_mult = 1.0
        macro_halt = False
        if cfg.use_macro_guard:
            if cal_payload is not None:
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

        def _resolve_entry_fill(sym_name: str, bar_idx: int, perp_bars: list[Candle], is_long_dir: bool) -> tuple[float, float]:
            nonlocal latency_missing_count
            bar_c = perp_bars[bar_idx]
            mode = cfg.entry_fill_mode
            if mode == "close_t":
                return bar_c.close, 0.0
            if mode == "next_bar_open":
                raw = perp_bars[bar_idx + 1].open if bar_idx + 1 < len(perp_bars) else bar_c.close
            else:
                key_map = {"delay_1m": "px_1m", "delay_5m": "px_5m", "delay_15m": "px_15m"}
                field = key_map.get(mode)
                rec = latency_price_map.get((sym_name, bar_c.close_time_ms)) if (latency_price_map and field) else None
                if rec and field in rec and rec[field] > 0:
                    raw = float(rec[field])
                else:
                    latency_missing_count += 1
                    raw = bar_c.close
            drift_bps = ((raw - bar_c.close) / bar_c.close) * 10000.0 * (1.0 if is_long_dir else -1.0)
            return raw, drift_bps

        # 2. Scan new entries unless final bar or halted
        if ts != timeline[-1] and not cb_locked and not macro_halt:
            # 2A. Sleeve A: CTA
            if cfg.enable_cta_sleeve:
                for sym in universe:
                    if sym in open_positions:
                        continue

                    is_priority_major = sym in priority_majors
                    is_satellite = sym in satellite_symbols
                    if cfg.wick_shared_slots:
                        open_core = sum(
                            1 for p in open_positions.values() if p["symbol"] in core_symbols
                        )
                        open_sat = sum(
                            1 for p in open_positions.values() if p["symbol"] in satellite_symbols
                        )
                    else:
                        open_core = sum(
                            1 for p in open_positions.values() if p.get("sleeve") == "CTA" and p["symbol"] in core_symbols
                        )
                        open_sat = sum(
                            1 for p in open_positions.values() if p.get("sleeve") == "CTA" and p["symbol"] in satellite_symbols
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
                    if cfg.cta_gate_ema:
                        macro = (
                            (is_long and st["ema50"][idx] > st["ema150"][idx])
                            or ((not is_long) and st["ema50"][idx] < st["ema150"][idx])
                        )
                        if not macro:
                            continue

                    if not cfg.naive_donchian_only:
                        if cfg.cta_gate_vol:
                            vol_ok = b.volume >= (sum(c.volume for c in win) / len(win)) * 1.05
                            if not vol_ok:
                                continue
                        if cfg.cta_gate_spot_cvd:
                            sbs = [
                                st["spot_map"][perp[k].open_time_ms]
                                for k in range(idx - 2, idx + 1)
                                if perp[k].open_time_ms in st["spot_map"]
                            ]
                            sv = sum(x.volume for x in sbs)
                            si = sum(x.cvd_delta for x in sbs) / sv if sv > 0 else 0.0
                            spot_ok = (si > 0.0) if is_long else (si < 0.0)
                            if not spot_ok:
                                continue

                        if cfg.cta_gate_outside_va:
                            vah, val = _causal_vp_va(perp, idx, lookback=42, bins=28)
                            outside_va = (b.close > vah) if is_long else (b.close < val)
                            if not outside_va:
                                continue

                        if cfg.cta_gate_not_pinned:
                            pin_hi = cfg.cta_not_pinned_thresh
                            pin_lo = 100.0 - pin_hi
                            if is_long and st["stoch_k"][idx] >= pin_hi and st["stoch_k"][idx - 1] >= pin_hi:
                                continue
                            if (not is_long) and st["stoch_k"][idx] <= pin_lo and st["stoch_k"][idx - 1] <= pin_lo:
                                continue

                    _, fr_z = _funding_zscore(st["funding"], b.close_time_ms, window=cfg.funding_z_window)
                    with_crowd = (is_long and fr_z >= 1.5) or (not is_long and fr_z <= -1.5)
                    rmult = (0.5 if is_satellite else 1.0) * (1.0 if cfg.naive_donchian_only else (0.5 if with_crowd else 1.0)) * macro_mult
                    if rmult <= 0:
                        continue

                    atr = b.close * (compute_causal_atr_pct(perp, idx, 14) / 100.0)
                    if atr <= 0:
                        continue

                    slip_entry_sym, slip_stop_sym = _resolve_slippage(cfg, is_satellite)
                    raw_fill, drift_bps = _resolve_entry_fill(sym, idx, perp, is_long)
                    entry = raw_fill * (1.0 + slip_entry_sym if is_long else 1.0 - slip_entry_sym)
                    sl_dist = max(b.close * 0.015, atr * 3.0)
                    risk_usdt = equity * (cfg.risk_pct / 100.0) * rmult

                    if cfg.latency_anchor_stop_to_signal:
                        init_stop = b.close - sl_dist if is_long else b.close + sl_dist
                        if (is_long and entry <= init_stop) or ((not is_long) and entry >= init_stop):
                            latency_stopped_before_fill_count += 1
                            continue
                    else:
                        init_stop = entry - sl_dist if is_long else entry + sl_dist

                    snap = _portfolio_exposure_snapshot(
                        open_positions, sym_state, ts, equity, cfg.fee_rt, cfg.slip_one_way, cfg.stress_gap_bps, cfg=cfg, sat_symbols=satellite_symbols
                    )
                    cand_heat_pct = (risk_usdt / equity) * 100.0 if equity > 0 else 0.0
                    if cfg.max_total_heat_pct is not None and (snap["initial_heat_pct"] + cand_heat_pct) > cfg.max_total_heat_pct + 1e-9:
                        heat_cap_blocked_count += 1
                        continue
                    if cfg.max_same_dir_heat_pct is not None:
                        cur_dir_heat = snap["long_initial_heat_pct"] if is_long else snap["short_initial_heat_pct"]
                        if (cur_dir_heat + cand_heat_pct) > cfg.max_same_dir_heat_pct + 1e-9:
                            heat_cap_blocked_count += 1
                            continue

                    if cfg.use_smart_leverage:
                        sl_pct = (sl_dist / entry) * 100.0
                        lev, _ = compute_smart_isolated_leverage(sl_pct, min_leverage=5.0, max_leverage=20.0)
                        notional_cap = equity * lev
                    else:
                        notional_cap = equity * 3.0

                    full_qty = min(risk_usdt / (sl_dist + entry * (cfg.fee_rt + slip_entry_sym + slip_stop_sym)), notional_cap / entry)
                    same_dir_cnt = snap["open_long"] if is_long else snap["open_short"]

                    if cfg.naive_donchian_only or not cfg.cta_use_pyramid:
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

                    open_positions[sym] = {
                        "symbol": sym,
                        "sleeve": "CTA",
                        "is_long": is_long,
                        "opened_at_ms": ts,
                        "leg1_raw_close": b.close,
                        "leg1_raw_fill": raw_fill,
                        "signed_drift_bps": drift_bps,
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
                        "net_same_dir_initial_heat_pct_at_entry": float(snap["net_same_dir_initial_heat_pct"]),
                        "net_same_dir_current_heat_pct_at_entry": float(snap["net_same_dir_current_heat_pct"]),
                        "stressed_heat_pct_at_entry": float(snap["stressed_heat_pct"]),
                    }
                    week_counts[wk] = week_counts.get(wk, 0) + 1

            # 2B. Sleeve B: WICK
            if cfg.enable_wick_sleeve and not cfg.naive_donchian_only:
                for sym in universe:
                    w_key = f"{sym}:WICK"
                    if w_key in open_positions:
                        continue
                    open_wick = sum(1 for p in open_positions.values() if p.get("sleeve") == "WICK")
                    if open_wick >= cfg.max_wick_slots:
                        break

                    is_priority_major = sym in priority_majors
                    is_satellite = sym in satellite_symbols
                    if cfg.wick_shared_slots:
                        open_core = sum(1 for p in open_positions.values() if p["symbol"] in core_symbols)
                        open_sat = sum(1 for p in open_positions.values() if p["symbol"] in satellite_symbols)
                        if is_satellite:
                            if open_sat >= 1:
                                continue
                        else:
                            if not is_priority_major and open_core >= cfg.max_concurrent:
                                continue
                            if is_priority_major and open_core >= cfg.max_concurrent + 1:
                                continue

                    st = sym_state[sym]
                    idx = st["idx_by_ms"].get(ts)
                    if idx is None or idx < 160:
                        continue
                    perp = st["perp"]
                    b = perp[idx]
                    rng = b.high - b.low
                    atr = b.close * (compute_causal_atr_pct(perp, idx, 14) / 100.0)
                    atr_for_range = (perp[idx - 1].close * (compute_causal_atr_pct(perp, idx - 1, 14) / 100.0)) if cfg.wick_use_prev_bar_atr else atr
                    if rng <= 0 or atr <= 0 or atr_for_range <= 0:
                        continue
                    if cfg.wick_gate_range and rng < 0.9 * atr_for_range:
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
                    recent_os = min(st["stoch_k"][idx - 2 : idx + 1]) <= cfg.wick_stoch_flush_thresh
                    recent_ob = max(st["stoch_k"][idx - 2 : idx + 1]) >= (100.0 - cfg.wick_stoch_flush_thresh)

                    long_ok = (
                        (not cfg.wick_gate_ema or st["ema50"][idx] > st["ema150"][idx])
                        and (not cfg.wick_gate_wick_ratio or lw_ratio >= cfg.wick_min_ratio)
                        and (not cfg.wick_gate_close_pos or close_pos >= 0.65)
                        and (not cfg.wick_gate_stoch_flush or recent_os)
                        and (not cfg.wick_gate_spot_cvd or si2 > 0.0)
                    )
                    short_ok = (
                        (not cfg.wick_gate_ema or st["ema50"][idx] < st["ema150"][idx])
                        and (not cfg.wick_gate_wick_ratio or uw_ratio >= cfg.wick_min_ratio)
                        and (not cfg.wick_gate_close_pos or close_pos <= 0.35)
                        and (not cfg.wick_gate_stoch_flush or recent_ob)
                        and (not cfg.wick_gate_spot_cvd or si2 < 0.0)
                    )
                    # Disambiguate if a bar passes both when gates are ablated
                    if long_ok and short_ok:
                        if st["ema50"][idx] >= st["ema150"][idx]:
                            short_ok = False
                        else:
                            long_ok = False

                    w_dir = None
                    raw_sl = b.close
                    if long_ok:
                        w_dir = "LONG"
                        raw_sl = min(b.low - 0.25 * atr, b.close - 1.5 * atr)
                    elif short_ok:
                        w_dir = "SHORT"
                        raw_sl = max(b.high + 0.25 * atr, b.close + 1.5 * atr)

                    if w_dir is None:
                        continue

                    is_long = w_dir == "LONG"
                    _, fr_z = _funding_zscore(st["funding"], b.close_time_ms, window=cfg.funding_z_window)
                    with_crowd = (is_long and fr_z >= 1.5) or ((not is_long) and fr_z <= -1.5)
                    rmult = (0.5 if is_satellite else 1.0) * (0.5 if with_crowd else 1.0) * macro_mult
                    if rmult <= 0:
                        continue

                    slip_entry_sym, slip_stop_sym = _resolve_slippage(cfg, is_satellite)
                    raw_fill, drift_bps = _resolve_entry_fill(sym, idx, perp, is_long)
                    entry = raw_fill * (1.0 + slip_entry_sym if is_long else 1.0 - slip_entry_sym)
                    sl_dist = max(abs(entry - raw_sl), b.close * 0.015, atr * 1.0)
                    risk_usdt = equity * (cfg.wick_risk_pct / 100.0) * rmult

                    if cfg.latency_anchor_stop_to_signal:
                        sl_dist_sig = max(abs(b.close - raw_sl), b.close * 0.015, atr * 1.0)
                        init_stop = b.close - sl_dist_sig if is_long else b.close + sl_dist_sig
                        if (is_long and entry <= init_stop) or ((not is_long) and entry >= init_stop):
                            latency_stopped_before_fill_count += 1
                            continue
                        sl_dist = abs(entry - init_stop)
                    else:
                        init_stop = entry - sl_dist if is_long else entry + sl_dist

                    snap = _portfolio_exposure_snapshot(
                        open_positions, sym_state, ts, equity, cfg.fee_rt, cfg.slip_one_way, cfg.stress_gap_bps, cfg=cfg, sat_symbols=satellite_symbols
                    )
                    cand_heat_pct = (risk_usdt / equity) * 100.0 if equity > 0 else 0.0
                    if cfg.max_total_heat_pct is not None and (snap["initial_heat_pct"] + cand_heat_pct) > cfg.max_total_heat_pct + 1e-9:
                        heat_cap_blocked_count += 1
                        continue
                    if cfg.max_same_dir_heat_pct is not None:
                        cur_dir_heat = snap["long_initial_heat_pct"] if is_long else snap["short_initial_heat_pct"]
                        if (cur_dir_heat + cand_heat_pct) > cfg.max_same_dir_heat_pct + 1e-9:
                            heat_cap_blocked_count += 1
                            continue

                    if cfg.use_smart_leverage:
                        sl_pct = (sl_dist / entry) * 100.0
                        lev, _ = compute_smart_isolated_leverage(sl_pct, min_leverage=5.0, max_leverage=20.0)
                        notional_cap = equity * lev
                    else:
                        notional_cap = equity * 3.0

                    qty = min(risk_usdt / (sl_dist + entry * (cfg.fee_rt + slip_entry_sym + slip_stop_sym)), notional_cap / entry)
                    same_dir_cnt = snap["open_long"] if is_long else snap["open_short"]

                    open_positions[w_key] = {
                        "symbol": sym,
                        "sleeve": "WICK",
                        "is_long": is_long,
                        "opened_at_ms": ts,
                        "leg1_raw_close": b.close,
                        "leg1_raw_fill": raw_fill,
                        "signed_drift_bps": drift_bps,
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
                        "net_same_dir_initial_heat_pct_at_entry": float(snap["net_same_dir_initial_heat_pct"]),
                        "net_same_dir_current_heat_pct_at_entry": float(snap["net_same_dir_current_heat_pct"]),
                        "stressed_heat_pct_at_entry": float(snap["stressed_heat_pct"]),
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
            open_positions, sym_state, ts, mtm_equity, cfg.fee_rt, cfg.slip_one_way, cfg.stress_gap_bps, cfg=cfg, sat_symbols=satellite_symbols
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
                "long_initial_heat_pct": float(exp_snap["long_initial_heat_pct"]),
                "short_initial_heat_pct": float(exp_snap["short_initial_heat_pct"]),
                "net_same_dir_initial_heat_pct": float(exp_snap["net_same_dir_initial_heat_pct"]),
                "long_current_heat_pct": float(exp_snap["long_current_heat_pct"]),
                "short_current_heat_pct": float(exp_snap["short_current_heat_pct"]),
                "net_same_dir_current_heat_pct": float(exp_snap["net_same_dir_current_heat_pct"]),
                "net_same_dir_stressed_heat_pct": float(exp_snap["net_same_dir_stressed_heat_pct"]),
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
                "max_net_same_dir_initial_heat_pct": float(exp_snap["net_same_dir_initial_heat_pct"]),
                "max_net_same_dir_current_heat_pct": float(exp_snap["net_same_dir_current_heat_pct"]),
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
            db["max_net_same_dir_initial_heat_pct"] = max(
                db["max_net_same_dir_initial_heat_pct"], float(exp_snap["net_same_dir_initial_heat_pct"])
            )
            db["max_net_same_dir_current_heat_pct"] = max(
                db["max_net_same_dir_current_heat_pct"], float(exp_snap["net_same_dir_current_heat_pct"])
            )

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
            "tier": "SATELLITE" if sym in satellite_symbols else "CORE",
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
        "diagnostics": {
            "same_bar_add_and_stop_count": same_bar_add_and_stop_count,
            "same_bar_multi_add_count": same_bar_multi_add_count,
            "stop_gap_open_count": stop_gap_open_count,
            "stop_gap_extra_loss_usdt": round(stop_gap_extra_loss_usdt, 2),
            "heat_cap_blocked_count": heat_cap_blocked_count,
            "latency_stopped_before_fill_count": latency_stopped_before_fill_count,
            "latency_missing_count": latency_missing_count,
        },
    }


def load_cached_365d_universe() -> tuple[dict[str, dict[str, Any]], int, int, int]:
    datasets = {sym: load_4h_symbol(sym, days=365) for sym in UNIVERSE}
    btc_perp = datasets["BTCUSDT"]["perp_4h"]
    split_idx = len(btc_perp) - 180 * 6
    is_start_ms = btc_perp[160].close_time_ms
    split_ms = btc_perp[split_idx].close_time_ms
    end_ms = btc_perp[-1].close_time_ms
    return datasets, is_start_ms, split_ms, end_ms
