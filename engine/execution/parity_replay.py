from __future__ import annotations

import argparse
import json
import sys
import tempfile
from bisect import bisect_left, bisect_right
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import partial
from types import FunctionType
from pathlib import Path
from typing import Any

from engine.backtest.basket_4h import (
    HOLDOUT_END_MS,
    HOLDOUT_START_MS,
    PRIORITY_MAJORS,
    _causal_vp_va,
    load_4h_symbol,
    load_holdout_4h_symbol,
    simulate_portfolio,
)
from engine.execution.circuit_breaker import CircuitBreaker
from engine.execution.paper_loop import (
    _default_paper_state,
    _prepare_candidate_cutover,
    build_paper_canonical_config,
    process_paper_bar_cycle,
)
from engine.features.causal_smc import (
    compute_causal_atr_pct,
    compute_ema_series,
    compute_stoch_rsi_kd,
)
from engine.features.strategies import _funding_zscore
from engine.learning.governance import compute_config_hash
from engine.providers.binance_rest import DEFAULT_EXCHANGE_FILTERS
from engine.reporting.sheets_reporter import SheetsReporter
from engine.storage.db import StateDB
from engine.strategy.execution_realism import (
    EXECUTION_POLICY,
    FUNDING_DEVIATION_MS,
    BarPrices,
    liquidation_cash_flow,
    manage_candidate_position,
    resolve_bar_fills,
    settle_bar_funding,
)
from engine.strategy.playbooks import PlaybookConfig, load_playbooks
from engine.strategy.profiles import ACTIVE_PAPER_PROFILE, StrategyProfile, get_strategy_profile
from engine.strategy.s2_playbook import (
    compute_s2_leverage,
    floor_qty_to_exchange_filters,
    process_s2_bar_cycle,
)

ROOT = Path(__file__).resolve().parent.parent.parent


def _rel_diff(a: float, b: float) -> float:
    denom = max(1.0, abs(a), abs(b))
    return abs(a - b) / denom


def _compare_closed_trades(
    paper_trades: list[dict[str, Any]],
    engine_trades: list[dict[str, Any]],
    *,
    entry_rel_tol: float,
    stop_rel_tol: float,
    qty_rel_tol: float,
    pnl_abs_tol: float,
) -> tuple[list[str], list[dict[str, Any]], dict[str, float]]:
    mismatches: list[str] = []
    comparisons: list[dict[str, Any]] = []
    max_diffs = {
        "entry_rel_diff": 0.0,
        "exit_rel_diff": 0.0,
        "initial_stop_rel_diff": 0.0,
        "qty_rel_diff": 0.0,
        "net_pnl_abs_diff": 0.0,
    }

    if len(paper_trades) != len(engine_trades):
        mismatches.append(
            f"Closed trade count mismatch: paper={len(paper_trades)} vs engine={len(engine_trades)}"
        )

    for i, (pt, et) in enumerate(zip(paper_trades, engine_trades)):
        exact_fields = ("opened_at_ms", "closed_at_ms", "symbol", "sleeve", "direction", "legs_filled", "exit_reason")
        for fld in exact_fields:
            if pt.get(fld) != et.get(fld):
                mismatches.append(
                    f"Trade #{i} field '{fld}' mismatch: paper={pt.get(fld)!r} vs engine={et.get(fld)!r}"
                )

        e_diff = _rel_diff(float(pt["entry"]), float(et["entry"]))
        x_diff = _rel_diff(float(pt["exit"]), float(et["exit"]))
        s_diff = _rel_diff(float(pt.get("initial_stop", 0.0)), float(et.get("initial_stop", 0.0)))
        q_diff = _rel_diff(float(pt.get("qty", 0.0)), float(et.get("qty", 0.0)))
        p_diff = abs(float(pt["net_pnl"]) - float(et["net_pnl"]))

        max_diffs["entry_rel_diff"] = max(max_diffs["entry_rel_diff"], e_diff)
        max_diffs["exit_rel_diff"] = max(max_diffs["exit_rel_diff"], x_diff)
        max_diffs["initial_stop_rel_diff"] = max(max_diffs["initial_stop_rel_diff"], s_diff)
        max_diffs["qty_rel_diff"] = max(max_diffs["qty_rel_diff"], q_diff)
        max_diffs["net_pnl_abs_diff"] = max(max_diffs["net_pnl_abs_diff"], p_diff)

        if e_diff > entry_rel_tol:
            mismatches.append(f"Trade #{i} ({pt['symbol']}) entry diff {e_diff:.3e} > {entry_rel_tol:.3e}")
        if x_diff > stop_rel_tol:
            mismatches.append(f"Trade #{i} ({pt['symbol']}) exit diff {x_diff:.3e} > {stop_rel_tol:.3e}")
        if s_diff > stop_rel_tol:
            mismatches.append(f"Trade #{i} ({pt['symbol']}) initial_stop diff {s_diff:.3e} > {stop_rel_tol:.3e}")
        if q_diff > qty_rel_tol:
            mismatches.append(f"Trade #{i} ({pt['symbol']}) qty diff {q_diff:.3e} > {qty_rel_tol:.3e}")
        if p_diff > pnl_abs_tol:
            mismatches.append(f"Trade #{i} ({pt['symbol']}) net_pnl diff {p_diff:.4f} > {pnl_abs_tol:.4f}")

        comparisons.append(
            {
                "index": i,
                "symbol": pt["symbol"],
                "sleeve": pt["sleeve"],
                "direction": pt["direction"],
                "opened_at_ms": pt["opened_at_ms"],
                "closed_at_ms": pt["closed_at_ms"],
                "paper_qty": pt.get("qty"),
                "engine_qty": et.get("qty"),
                "paper_initial_stop": pt.get("initial_stop"),
                "engine_initial_stop": et.get("initial_stop"),
                "paper_net_pnl": pt["net_pnl"],
                "engine_net_pnl": et["net_pnl"],
            }
        )

    return mismatches, comparisons, max_diffs


def _compare_open_positions(
    paper_open: dict[str, dict[str, Any]],
    engine_open: dict[str, dict[str, Any]],
    *,
    entry_rel_tol: float,
    stop_rel_tol: float,
    qty_rel_tol: float,
) -> tuple[list[str], list[dict[str, Any]]]:
    mismatches: list[str] = []
    comparisons: list[dict[str, Any]] = []

    if set(paper_open.keys()) != set(engine_open.keys()):
        mismatches.append(
            f"Open position keys mismatch: paper={sorted(paper_open.keys())} vs engine={sorted(engine_open.keys())}"
        )

    for pkey in sorted(set(paper_open.keys()) & set(engine_open.keys())):
        pp = paper_open[pkey]
        ep = engine_open[pkey]
        ep_dir = "LONG" if ep["is_long"] else "SHORT"
        if pp["opened_at_ms"] != ep["opened_at_ms"]:
            mismatches.append(f"Open {pkey} opened_at_ms mismatch: {pp['opened_at_ms']} vs {ep['opened_at_ms']}")
        if pp["direction"] != ep_dir:
            mismatches.append(f"Open {pkey} direction mismatch: {pp['direction']} vs {ep_dir}")
        if pp["legs_filled"] != ep["legs_filled"]:
            mismatches.append(f"Open {pkey} legs_filled mismatch: {pp['legs_filled']} vs {ep['legs_filled']}")

        e_diff = _rel_diff(float(pp["entry"]), float(ep["entry"]))
        s_diff = _rel_diff(float(pp["trail_stop"]), float(ep["trail_stop"]))
        q_diff = _rel_diff(float(pp["qty"]), float(ep["qty"]))
        if e_diff > entry_rel_tol:
            mismatches.append(f"Open {pkey} entry diff {e_diff:.3e} > {entry_rel_tol:.3e}")
        if s_diff > stop_rel_tol:
            mismatches.append(f"Open {pkey} trail_stop diff {s_diff:.3e} > {stop_rel_tol:.3e}")
        if q_diff > qty_rel_tol:
            mismatches.append(f"Open {pkey} qty diff {q_diff:.3e} > {qty_rel_tol:.3e}")

        comparisons.append(
            {
                "pos_key": pkey,
                "direction": pp["direction"],
                "opened_at_ms": pp["opened_at_ms"],
                "paper_qty": round(float(pp["qty"]), 6),
                "engine_qty": round(float(ep["qty"]), 6),
                "paper_trail_stop": round(float(pp["trail_stop"]), 6),
                "engine_trail_stop": round(float(ep["trail_stop"]), 6),
            }
        )

    return mismatches, comparisons


def _compare_h1_state(
    paper_state: dict[str, Any],
    engine_res: dict[str, Any],
    *,
    profile: StrategyProfile,
    qty_rel_tol: float,
) -> tuple[list[str], dict[str, Any], dict[str, Any]]:
    paper_eq = float(paper_state.get("equity_usdt", 10000.0))
    engine_eq = float(engine_res.get("ending_equity", 10000.0))
    paper_peak = float(paper_state.get("peak_mtm_equity", paper_eq))
    engine_peak = float(engine_res.get("peak_mtm_equity", engine_eq))
    paper_dd = float(paper_state.get("mtm_dd_pct", 0.0))
    engine_dd = float(engine_res.get("mtm_dd_pct", 0.0))

    paper_h1_state = {
        "h1_tier": paper_state.get("h1_tier"),
        "active_risk_pct": paper_state.get("active_risk_pct"),
        "peak_mtm_equity": round(paper_peak, 2),
        "mtm_dd_pct": round(paper_dd, 4),
    }
    engine_h1_state = {
        "h1_tier": engine_res.get("h1_tier"),
        "active_risk_pct": engine_res.get("active_risk_pct"),
        "peak_mtm_equity": round(engine_peak, 2),
        "mtm_dd_pct": round(engine_dd, 4),
    }
    mismatches: list[str] = []
    if profile.dynamic_risk_mode == "h1":
        if paper_h1_state["h1_tier"] != engine_h1_state["h1_tier"]:
            mismatches.append(
                f"H1 tier mismatch: paper={paper_h1_state['h1_tier']!r} vs engine={engine_h1_state['h1_tier']!r}"
            )
        if paper_h1_state["active_risk_pct"] != engine_h1_state["active_risk_pct"]:
            mismatches.append(
                f"H1 active_risk_pct mismatch: paper={paper_h1_state['active_risk_pct']} vs engine={engine_h1_state['active_risk_pct']}"
            )
        peak_rel_diff = _rel_diff(paper_peak, engine_peak)
        if peak_rel_diff > qty_rel_tol:
            mismatches.append(
                f"H1 peak_mtm_equity rel diff {peak_rel_diff:.3e} > {qty_rel_tol:.3e}"
            )
        dd_diff = abs(paper_dd - engine_dd)
        if dd_diff > 1e-3:
            mismatches.append(f"H1 mtm_dd_pct diff {dd_diff:.5f} > 1e-3")
    return mismatches, paper_h1_state, engine_h1_state


def replay_paper_vs_engine(
    datasets: dict[str, dict[str, Any]],
    start_ms: int,
    end_ms: int,
    *,
    profile_name: str = ACTIVE_PAPER_PROFILE,
    entry_rel_tol: float = 1e-6,
    stop_rel_tol: float = 1e-6,
    qty_rel_tol: float = 1e-4,
    pnl_abs_tol: float = 0.05,
) -> dict[str, Any]:
    """
    Replay collected 4H bars bar-by-bar through `paper_loop.process_paper_bar_cycle`
    and compare 1-for-1 against `basket_4h.simulate_portfolio` on signals, quantities,
    trailing stops, and realized PnL.
    """
    profile: StrategyProfile = get_strategy_profile(profile_name)

    all_times: set[int] = set()
    idx_by_ms: dict[str, dict[int, int]] = {}
    for sym in profile.universe:
        ds = datasets.get(sym)
        if not ds:
            continue
        perp = ds["perp_4h"]
        idx_by_ms[sym] = {c.close_time_ms: idx for idx, c in enumerate(perp)}
        for c in perp:
            if start_ms <= c.close_time_ms <= end_ms:
                all_times.add(c.close_time_ms)

    timeline = sorted(all_times)
    if not timeline:
        raise ValueError(f"No bars found in [{start_ms}, {end_ms}] for profile '{profile.name}'")

    config_hash = compute_config_hash(build_paper_canonical_config(profile))
    version_identity = {
        "strategy_version": profile.strategy_version,
        "profile": profile.name,
        "git_sha": "parity-replay",
        "code_hash": "parity-replay",
        "config_hash": config_hash,
        "working_tree_status": "clean",
        "allow_dirty": True,
    }
    macro = {"regime": "ALLOW", "size_multiplier": 1.0}

    with tempfile.TemporaryDirectory() as tmp:
        db = StateDB(Path(tmp) / "parity_state.sqlite")
        try:
            cb = CircuitBreaker(
                db,
                daily_dd_limit_pct=profile.daily_dd_limit_pct,
                max_consecutive_losses=profile.max_consecutive_losses,
            )
            reporter = SheetsReporter(db)
            state = _default_paper_state(
                strategy_version=profile.strategy_version,
                active_risk_pct=profile.risk_pct,
            )
            state["version_identity"] = version_identity

            paper_entry_events: list[dict[str, Any]] = []
            for ts in timeline:
                bar_datasets: dict[str, dict[str, Any]] = {}
                for sym in profile.universe:
                    ds = datasets.get(sym)
                    if not ds:
                        continue
                    idx = idx_by_ms.get(sym, {}).get(ts)
                    if idx is None or idx < 1:
                        continue
                    perp_slice = ds["perp_4h"][: idx + 1]
                    max_open_ms = perp_slice[-1].open_time_ms
                    spot_slice_map = {
                        k: v for k, v in ds["spot_map"].items() if k <= max_open_ms
                    }
                    fr_start = ts - 35 * 86_400_000
                    funding_slice = [
                        fp for fp in ds["funding"] if fr_start <= fp.funding_time_ms <= ts
                    ]
                    bar_datasets[sym] = {
                        "perp": perp_slice,
                        "spot_map": spot_slice_map,
                        "funding": funding_slice,
                    }

                now_utc = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc)
                res = process_paper_bar_cycle(
                    state=state,
                    cb=cb,
                    reporter=reporter,
                    profile=profile,
                    symbol_datasets=bar_datasets,
                    macro=macro,
                    version_identity=version_identity,
                    now_utc=now_utc,
                )
                for ne in res["new_entries"]:
                    paper_entry_events.append({"opened_at_ms": ts, **ne})
        finally:
            db.close()

    engine_res = simulate_portfolio(
        datasets,
        start_ms,
        end_ms,
        max_concurrent=profile.max_concurrent,
        max_per_week=profile.max_per_week,
        risk_pct=profile.risk_pct,
        enable_wick_sleeve=profile.enable_wick_sleeve,
        max_wick_slots=profile.max_wick_slots,
        wick_risk_pct=profile.wick_risk_pct,
        fee_rt=profile.fee_rt,
        slip_one_way=profile.slip_one_way,
        universe=profile.universe,
        core_symbols=profile.core_symbols,
        priority_majors=profile.priority_majors,
        satellite_symbols=profile.satellite_symbols,
        max_same_dir_heat_pct=profile.max_same_dir_heat_pct,
        use_circuit_breaker=True,
        daily_dd_limit_pct=profile.daily_dd_limit_pct,
        max_consecutive_losses=profile.max_consecutive_losses,
        use_smart_leverage=True,
        force_close_end=False,
        dynamic_risk_mode=profile.dynamic_risk_mode,
        h1_config=profile.h1_config,
    )

    paper_closed = state["closed_trades"]
    engine_closed = engine_res["trades"]
    paper_open = state["open_positions"]
    engine_open = engine_res["open_positions"]

    closed_mismatches, trade_comparisons, max_diffs = _compare_closed_trades(
        paper_closed,
        engine_closed,
        entry_rel_tol=entry_rel_tol,
        stop_rel_tol=stop_rel_tol,
        qty_rel_tol=qty_rel_tol,
        pnl_abs_tol=pnl_abs_tol,
    )
    open_mismatches, open_comparisons = _compare_open_positions(
        paper_open,
        engine_open,
        entry_rel_tol=entry_rel_tol,
        stop_rel_tol=stop_rel_tol,
        qty_rel_tol=qty_rel_tol,
    )
    h1_mismatches, paper_h1_state, engine_h1_state = _compare_h1_state(
        state,
        engine_res,
        profile=profile,
        qty_rel_tol=qty_rel_tol,
    )
    mismatches = closed_mismatches + open_mismatches + h1_mismatches

    return {
        "parity_passed": len(mismatches) == 0,
        "profile": profile.name,
        "bars_replayed": len(timeline),
        "start_ms": timeline[0],
        "end_ms": timeline[-1],
        "paper_entries_count": len(paper_entry_events),
        "paper_closed_count": len(paper_closed),
        "engine_closed_count": len(engine_closed),
        "paper_open_count": len(paper_open),
        "engine_open_count": len(engine_open),
        "paper_ending_equity": round(float(state["equity_usdt"]), 2),
        "engine_ending_equity": engine_res["ending_equity"],
        "paper_h1_state": paper_h1_state,
        "engine_h1_state": engine_h1_state,
        "max_diffs": {k: round(v, 8) for k, v in max_diffs.items()},
        "mismatches": mismatches,
        "trade_comparisons": trade_comparisons,
        "open_comparisons": open_comparisons,
    }


def verify_recorded_paper_db(
    db_path: Path,
    datasets: dict[str, dict[str, Any]],
    start_ms: int,
    end_ms: int,
    *,
    profile_name: str = ACTIVE_PAPER_PROFILE,
    account_key: str | None = None,
    entry_rel_tol: float = 1e-6,
    stop_rel_tol: float = 1e-6,
    qty_rel_tol: float = 1e-4,
    pnl_abs_tol: float = 0.05,
) -> dict[str, Any]:
    """Verify live SQLite `paper_trades` & `paper_positions` against engine reference."""
    profile = get_strategy_profile(profile_name)
    resolved_account = account_key or profile.name
    db = StateDB(db_path)
    try:
        recorded = db.load_paper_state(account_key=resolved_account)
    finally:
        db.close()

    if recorded is None:
        raise ValueError(f"No recorded paper state found in {db_path} for account '{resolved_account}'")

    engine_res = simulate_portfolio(
        datasets,
        start_ms,
        end_ms,
        max_concurrent=profile.max_concurrent,
        max_per_week=profile.max_per_week,
        risk_pct=profile.risk_pct,
        enable_wick_sleeve=profile.enable_wick_sleeve,
        max_wick_slots=profile.max_wick_slots,
        wick_risk_pct=profile.wick_risk_pct,
        fee_rt=profile.fee_rt,
        slip_one_way=profile.slip_one_way,
        universe=profile.universe,
        core_symbols=profile.core_symbols,
        priority_majors=profile.priority_majors,
        satellite_symbols=profile.satellite_symbols,
        max_same_dir_heat_pct=profile.max_same_dir_heat_pct,
        use_circuit_breaker=True,
        daily_dd_limit_pct=profile.daily_dd_limit_pct,
        max_consecutive_losses=profile.max_consecutive_losses,
        use_smart_leverage=True,
        force_close_end=False,
        dynamic_risk_mode=profile.dynamic_risk_mode,
        h1_config=profile.h1_config,
    )

    closed_mismatches, trade_comparisons, max_diffs = _compare_closed_trades(
        recorded["closed_trades"],
        engine_res["trades"],
        entry_rel_tol=entry_rel_tol,
        stop_rel_tol=stop_rel_tol,
        qty_rel_tol=qty_rel_tol,
        pnl_abs_tol=pnl_abs_tol,
    )
    open_mismatches, open_comparisons = _compare_open_positions(
        recorded["open_positions"],
        engine_res["open_positions"],
        entry_rel_tol=entry_rel_tol,
        stop_rel_tol=stop_rel_tol,
        qty_rel_tol=qty_rel_tol,
    )
    h1_mismatches, paper_h1_state, engine_h1_state = _compare_h1_state(
        recorded,
        engine_res,
        profile=profile,
        qty_rel_tol=qty_rel_tol,
    )
    mismatches = closed_mismatches + open_mismatches + h1_mismatches

    return {
        "parity_passed": len(mismatches) == 0,
        "profile": profile.name,
        "account_key": resolved_account,
        "paper_closed_count": len(recorded["closed_trades"]),
        "engine_closed_count": len(engine_res["trades"]),
        "paper_open_count": len(recorded["open_positions"]),
        "engine_open_count": len(engine_res["open_positions"]),
        "paper_h1_state": paper_h1_state,
        "engine_h1_state": engine_h1_state,
        "max_diffs": {k: round(v, 8) for k, v in max_diffs.items()},
        "mismatches": mismatches,
        "trade_comparisons": trade_comparisons,
        "open_comparisons": open_comparisons,
    }


def _simulate_s2_reference(
    datasets: dict[str, dict[str, Any]],
    timeline: list[int],
    *,
    playbook: PlaybookConfig,
    exchange_filters: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    sym_state: dict[str, dict[str, Any]] = {}
    for sym in playbook.universe:
        ds = datasets.get(sym)
        if not ds:
            continue
        perp = ds["perp_4h"]
        closes = [c.close for c in perp]
        stoch_k, _ = compute_stoch_rsi_kd(closes)
        sym_state[sym] = {
            "perp": perp,
            "spot_map": ds["spot_map"],
            "funding": ds["funding"],
            "ema50": compute_ema_series(closes, 50),
            "ema150": compute_ema_series(closes, 150),
            "stoch_k": stoch_k,
            "idx_by_ms": {c.close_time_ms: idx for idx, c in enumerate(perp)},
        }

    equity = float(playbook.initial_equity)
    open_positions: dict[str, dict[str, Any]] = {}
    week_counts: dict[tuple[int, int], int] = {}
    closed_trades: list[dict[str, Any]] = []
    cb_days: dict[str, dict[str, Any]] = {}
    fee_rt = playbook.fee_rt
    slip = playbook.slip_one_way

    for ts in timeline:
        dt = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc)
        date_utc = dt.strftime("%Y-%m-%d")
        wk = dt.isocalendar()[:2]
        if date_utc not in cb_days:
            cb_days[date_utc] = {"starting_equity": equity, "realized_pnl": 0.0, "consecutive_losses": 0, "locked": False}

        for sym in playbook.universe:
            pos = open_positions.get(sym)
            if pos is None or sym not in sym_state:
                continue
            st = sym_state[sym]
            idx = st["idx_by_ms"].get(ts)
            if idx is None or idx < 1:
                continue
            b = st["perp"][idx]
            prev_ms = st["perp"][idx - 1].close_time_ms
            for leg in pos["pending_legs"]:
                if not leg["filled"]:
                    triggered = (pos["is_long"] and b.high >= leg["px"]) or ((not pos["is_long"]) and b.low <= leg["px"])
                    if triggered:
                        leg["filled"] = True
                        if playbook.enforce_exchange_filters:
                            leg_qty, skip_reason = floor_qty_to_exchange_filters(leg["qty"], leg["px"], exchange_filters.get(sym))
                            if skip_reason is not None or leg_qty <= 0.0:
                                continue
                        else:
                            leg_qty = leg["qty"]
                        new_qty = pos["qty"] + leg_qty
                        pos["entry"] = (pos["entry"] * pos["qty"] + leg["px"] * leg_qty) / new_qty
                        pos["qty"] = new_qty
                        pos["notional"] += leg_qty * leg["px"]
                        pos["legs_filled"] += 1

            for fp in st["funding"]:
                if prev_ms < fp.funding_time_ms <= b.close_time_ms:
                    pay = (pos["qty"] * b.close) * fp.funding_rate
                    pos["funding_pnl"] += -pay if pos["is_long"] else pay

            hit_reason: str | None = None
            exit_px = b.close
            est_liq = pos["est_liq_price"]
            if (pos["is_long"] and b.low <= est_liq) or ((not pos["is_long"]) and b.high >= est_liq):
                hit_reason = "LIQUIDATION"
                exit_px = est_liq
            elif pos["is_long"]:
                if b.low <= pos["trail_stop"]:
                    hit_reason = "TRAIL_STOP"
                    exit_px = pos["trail_stop"] * (1.0 - slip)
                else:
                    pos["extreme"] = max(pos["extreme"], b.high)
                    cur_atr = b.close * (compute_causal_atr_pct(st["perp"], idx, 14) / 100.0)
                    pos["trail_stop"] = max(pos["trail_stop"], pos["extreme"] - max(b.close * 0.015, cur_atr * 3.0))
            else:
                if b.high >= pos["trail_stop"]:
                    hit_reason = "TRAIL_STOP"
                    exit_px = pos["trail_stop"] * (1.0 + slip)
                else:
                    pos["extreme"] = min(pos["extreme"], b.low)
                    cur_atr = b.close * (compute_causal_atr_pct(st["perp"], idx, 14) / 100.0)
                    pos["trail_stop"] = min(pos["trail_stop"], pos["extreme"] + max(b.close * 0.015, cur_atr * 3.0))

            if hit_reason is not None:
                gross = (exit_px - pos["entry"]) * pos["qty"] if pos["is_long"] else (pos["entry"] - exit_px) * pos["qty"]
                fees = pos["notional"] * fee_rt
                net = gross - fees + pos["funding_pnl"]
                equity = round(equity + net, 2)
                st_cb = cb_days[date_utc]
                st_cb["realized_pnl"] += net
                st_cb["consecutive_losses"] = (st_cb["consecutive_losses"] + 1) if net < 0 else 0
                dd_day = (-st_cb["realized_pnl"] / st_cb["starting_equity"]) * 100.0 if st_cb["starting_equity"] > 0 and st_cb["realized_pnl"] < 0 else 0.0
                if dd_day >= abs(playbook.daily_dd_limit_pct) or st_cb["consecutive_losses"] >= playbook.max_consecutive_losses:
                    st_cb["locked"] = True
                closed_trades.append(
                    {
                        "opened_at_ms": pos["opened_at_ms"],
                        "closed_at_ms": ts,
                        "symbol": sym,
                        "sleeve": "CTA",
                        "direction": "LONG" if pos["is_long"] else "SHORT",
                        "legs_filled": pos["legs_filled"],
                        "exit_reason": hit_reason,
                        "entry": pos["entry"],
                        "exit": exit_px,
                        "initial_stop": pos["initial_stop"],
                        "qty": pos["qty"],
                        "net_pnl": net,
                    }
                )
                del open_positions[sym]

        if not cb_days[date_utc]["locked"]:
            for sym in playbook.universe:
                if sym in open_positions or sym not in sym_state:
                    continue
                is_pri = sym in PRIORITY_MAJORS
                if not is_pri and len(open_positions) >= 3:
                    continue
                if is_pri and len(open_positions) >= 4:
                    continue
                if not is_pri and week_counts.get(wk, 0) >= 5:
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
                d = "LONG" if (b.close > hi and b.close > b.open) else ("SHORT" if (b.close < lo and b.close < b.open) else None)
                if not d:
                    continue
                is_long = d == "LONG"
                macro_ok = (is_long and st["ema50"][idx] > st["ema150"][idx]) or ((not is_long) and st["ema50"][idx] < st["ema150"][idx])
                vol_ok = b.volume >= (sum(c.volume for c in win) / len(win)) * 1.05
                sbs = [st["spot_map"][perp[k].open_time_ms] for k in range(idx - 2, idx + 1) if perp[k].open_time_ms in st["spot_map"]]
                sv = sum(x.volume for x in sbs)
                si = sum(x.cvd_delta for x in sbs) / sv if sv > 0 else 0.0
                if not (macro_ok and vol_ok and ((si > 0) if is_long else (si < 0))):
                    continue
                vah, val = _causal_vp_va(perp, idx, lookback=42, bins=28)
                if not ((b.close > vah) if is_long else (b.close < val)):
                    continue
                if (is_long and st["stoch_k"][idx] >= 95.0 and st["stoch_k"][idx - 1] >= 95.0) or ((not is_long) and st["stoch_k"][idx] <= 5.0 and st["stoch_k"][idx - 1] <= 5.0):
                    continue
                atr = b.close * (compute_causal_atr_pct(perp, idx, 14) / 100.0)
                if atr <= 0:
                    continue
                _, fr_z = _funding_zscore(st["funding"], b.close_time_ms)
                with_crowd = (is_long and fr_z >= 1.5) or ((not is_long) and fr_z <= -1.5)
                rmult = 0.5 if with_crowd else 1.0
                entry = b.close * (1.0 + slip if is_long else 1.0 - slip)
                sl_dist = max(b.close * 0.015, atr * 3.0)
                risk_usdt = equity * (playbook.risk_pct / 100.0) * rmult
                cur_dir_heat = (sum(p["risk_usdt"] for p in open_positions.values() if p["is_long"] == is_long) / equity) * 100.0
                if cur_dir_heat + (risk_usdt / equity) * 100.0 > playbook.max_same_dir_heat_pct + 1e-9:
                    continue
                lev, liq_pct = compute_s2_leverage(sl_dist, entry, max_leverage=playbook.max_leverage, liq_buffer_mult=playbook.liq_buffer_mult or 1.8)
                full_qty = min(risk_usdt / (sl_dist + entry * (fee_rt + 2.0 * slip)), (equity * lev) / entry)
                raw_q1 = full_qty * playbook.pyramid_weights[0]
                raw_q2 = full_qty * (playbook.pyramid_weights[1] if len(playbook.pyramid_weights) > 1 else 0.0)
                if playbook.enforce_exchange_filters:
                    q1, skip_r = floor_qty_to_exchange_filters(raw_q1, entry, exchange_filters.get(sym))
                    if skip_r is not None or q1 <= 0.0:
                        continue
                else:
                    q1 = raw_q1
                alloc_margin = sum(p["notional"] / p["leverage"] for p in open_positions.values())
                if alloc_margin + (q1 * entry / lev) > equity * 0.95:
                    continue
                leg2_r = playbook.leg2_trigger_r or 1.0
                p2 = entry + leg2_r * sl_dist if is_long else entry - leg2_r * sl_dist
                init_stop = entry - sl_dist if is_long else entry + sl_dist
                est_liq = entry * (1.0 - liq_pct / 100.0) if is_long else entry * (1.0 + liq_pct / 100.0)
                open_positions[sym] = {
                    "symbol": sym,
                    "is_long": is_long,
                    "opened_at_ms": ts,
                    "entry": round(entry, 6),
                    "qty": round(q1, 6),
                    "notional": round(q1 * entry, 2),
                    "leverage": lev,
                    "est_liq_price": round(est_liq, 6),
                    "risk_usdt": round(risk_usdt, 2),
                    "initial_stop": round(init_stop, 6),
                    "trail_stop": round(init_stop, 6),
                    "extreme": round(entry, 6),
                    "funding_pnl": 0.0,
                    "legs_filled": 1,
                    "pending_legs": [{"px": round(p2, 6), "qty": round(raw_q2, 6), "filled": False}] if raw_q2 > 0 else [],
                }
                week_counts[wk] = week_counts.get(wk, 0) + 1

    return {"trades": closed_trades, "open_positions": open_positions, "ending_equity": round(equity, 2)}


def replay_playbook_vs_engine(
    datasets: dict[str, dict[str, Any]],
    start_ms: int,
    end_ms: int,
    *,
    account_key: str = ACTIVE_PAPER_PROFILE,
    exchange_filters: dict[str, dict[str, Any]] | None = None,
    entry_rel_tol: float = 1e-6,
    stop_rel_tol: float = 1e-6,
    qty_rel_tol: float = 1e-4,
    pnl_abs_tol: float = 0.05,
) -> dict[str, Any]:
    """Replay any configured playbook (`v3.5-cta-core-h1` or `cta-s2-500`) deterministically."""
    playbooks = {pb.account_key: pb for pb in load_playbooks(ROOT)}
    pb = playbooks.get(account_key)
    if pb is None or pb.strategy_module == "cta_h1_profile":
        profile_name = pb.profile_name if pb and pb.profile_name else account_key
        rep = replay_paper_vs_engine(
            datasets,
            start_ms,
            end_ms,
            profile_name=profile_name,
            entry_rel_tol=entry_rel_tol,
            stop_rel_tol=stop_rel_tol,
            qty_rel_tol=qty_rel_tol,
            pnl_abs_tol=pnl_abs_tol,
        )
        rep["account_key"] = account_key
        return rep

    all_times: set[int] = set()
    idx_by_ms: dict[str, dict[int, int]] = {}
    for sym in pb.universe:
        ds = datasets.get(sym)
        if not ds:
            continue
        perp = ds["perp_4h"]
        idx_by_ms[sym] = {c.close_time_ms: idx for idx, c in enumerate(perp)}
        for c in perp:
            if start_ms <= c.close_time_ms <= end_ms:
                all_times.add(c.close_time_ms)
    timeline = sorted(all_times)
    if not timeline:
        raise ValueError(f"No bars found in [{start_ms}, {end_ms}] for playbook '{account_key}'")

    filters = exchange_filters or DEFAULT_EXCHANGE_FILTERS
    version_identity = {"strategy_version": pb.account_key, "git_sha": "parity", "code_hash": "parity", "config_hash": "parity"}
    macro = {"regime": "ALLOW", "size_multiplier": 1.0}

    with tempfile.TemporaryDirectory() as tmp:
        db = StateDB(Path(tmp) / "parity_s2.sqlite")
        try:
            cb = CircuitBreaker(
                db,
                daily_dd_limit_pct=abs(pb.daily_dd_limit_pct),
                max_consecutive_losses=pb.max_consecutive_losses,
                account_key=pb.account_key,
            )
            reporter = SheetsReporter(db)
            state = _default_paper_state(
                strategy_version=pb.account_key,
                active_risk_pct=pb.risk_pct,
                initial_equity_usdt=pb.initial_equity,
            )
            state["version_identity"] = version_identity
            for ts in timeline:
                bar_datasets: dict[str, dict[str, Any]] = {}
                for sym in pb.universe:
                    ds = datasets.get(sym)
                    if not ds:
                        continue
                    idx = idx_by_ms.get(sym, {}).get(ts)
                    if idx is None or idx < 1:
                        continue
                    perp_slice = ds["perp_4h"][: idx + 1]
                    max_open_ms = perp_slice[-1].open_time_ms
                    fr_start = ts - 35 * 86_400_000
                    bar_datasets[sym] = {
                        "perp": perp_slice,
                        "spot_map": {k: v for k, v in ds["spot_map"].items() if k <= max_open_ms},
                        "funding": [fp for fp in ds["funding"] if fr_start <= fp.funding_time_ms <= ts],
                    }
                process_s2_bar_cycle(
                    state=state,
                    cb=cb,
                    reporter=reporter,
                    playbook=pb,
                    symbol_datasets=bar_datasets,
                    exchange_filters=filters,
                    macro=macro,
                    version_identity=version_identity,
                    now_utc=datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc),
                    max_entry_bar_age_sec=None,
                    max_adverse_drift_bps=None,
                )
        finally:
            db.close()

    ref_res = _simulate_s2_reference(datasets, timeline, playbook=pb, exchange_filters=filters)
    closed_mismatches, trade_comparisons, max_diffs = _compare_closed_trades(
        state["closed_trades"],
        ref_res["trades"],
        entry_rel_tol=entry_rel_tol,
        stop_rel_tol=stop_rel_tol,
        qty_rel_tol=qty_rel_tol,
        pnl_abs_tol=pnl_abs_tol,
    )
    open_mismatches, open_comparisons = _compare_open_positions(
        state["open_positions"],
        ref_res["open_positions"],
        entry_rel_tol=entry_rel_tol,
        stop_rel_tol=stop_rel_tol,
        qty_rel_tol=qty_rel_tol,
    )
    mismatches = closed_mismatches + open_mismatches
    return {
        "parity_passed": len(mismatches) == 0,
        "account_key": pb.account_key,
        "bars_replayed": len(timeline),
        "paper_closed_count": len(state["closed_trades"]),
        "engine_closed_count": len(ref_res["trades"]),
        "paper_open_count": len(state["open_positions"]),
        "engine_open_count": len(ref_res["open_positions"]),
        "paper_ending_equity": round(float(state["equity_usdt"]), 2),
        "engine_ending_equity": ref_res["ending_equity"],
        "max_diffs": {k: round(v, 8) for k, v in max_diffs.items()},
        "mismatches": mismatches,
        "trade_comparisons": trade_comparisons,
        "open_comparisons": open_comparisons,
    }



@dataclass(frozen=True)
class ReplayScenario:
    """Explicit offline scenario. The default executes PAPER's canonical policy."""

    name: str = "add-before-stop"

    def __post_init__(self) -> None:
        if self.name not in {
            "add-before-stop", "stop-before-add", "funding-boundary-alternative",
            "clearance-0pct", "clearance-1.50pct",
        }:
            raise ValueError(f"Unknown execution scenario: {self.name}")


def _bind_replay_dependencies(function, **overrides):
    """Give one replay its own strategy function globals without patching PAPER."""
    bound = FunctionType(function.__code__, function.__globals__ | overrides,
                         function.__name__, function.__defaults__, function.__closure__)
    bound.__kwdefaults__ = function.__kwdefaults__
    return bound


def _scenario_manager(scenario: ReplayScenario):
    overrides = {}
    if scenario.name == "stop-before-add":
        overrides["resolve_bar_fills"] = partial(resolve_bar_fills, stop_before_add=True)
    elif scenario.name == "funding-boundary-alternative":
        def settle_alternative(*args, **kwargs):
            for settlement in settle_bar_funding(*args, **kwargs):
                if "AMBIGUOUS_FUNDING_TIMING" in settlement.flags and settlement.alternate_quantities:
                    # Follow the largest distinct feasible alternative quantity provided by the shared rule.
                    yield replace(settlement, quantity=settlement.alternate_quantities[-1],
                                  cash_flow=settlement.alternate_cash_flows[-1])
                else:
                    yield settlement
        overrides["settle_bar_funding"] = settle_alternative
    elif scenario.name.startswith("clearance-"):
        rate = 0.0 if scenario.name == "clearance-0pct" else .015
        overrides["liquidation_cash_flow"] = partial(liquidation_cash_flow, clearance_rate=rate)
    return _bind_replay_dependencies(manage_candidate_position, **overrides) if overrides else manage_candidate_position


def reconstruct_intrabar_fills(position, minutes, pending, realized_equity, *, marks=None):
    """Offline forensic reconstruction for one complete UTC 4H interval.

    Only explicit aligned one-minute candles are accepted. Executions carry their
    minute close timestamps; no data source is fetched. Keep the pre-bar stop
    constant and consume fills in sequence. This is a forensic seam, separate
    from the 4H PAPER parity comparison.
    """
    minutes = tuple(minutes)
    if (len(minutes) != 240 or minutes[0].open_time_ms % 14_400_000
        or any(bar.open_time_ms != minutes[0].open_time_ms + idx * 60_000
               or bar.close_time_ms != bar.open_time_ms + 59_999 for idx, bar in enumerate(minutes))
    ):
        raise ValueError("A complete aligned 4H minute interval is required")
    if marks is not None and any(
        bar.open_time_ms not in marks or marks[bar.open_time_ms].close_time_ms != bar.close_time_ms
        for bar in minutes
    ):
        raise ValueError("Minute mark series is incomplete or misaligned")
    events = []
    for bar in minutes:
        mark = marks[bar.open_time_ms] if marks is not None else None
        result = resolve_bar_fills(
            position, BarPrices(bar.open, bar.high, bar.low), pending, realized_equity,
            mark=BarPrices(mark.open, mark.high, mark.low) if mark is not None else None,
        )
        position, pending = result.position, result.pending
        realized_equity -= sum(fill.fee for fill in result.adds)
        if result.adds or result.exit:
            events.append((bar.close_time_ms, result))
        if result.exit:
            break
    return tuple(events)


def replay_execution_window(
    datasets: dict[str, dict[str, Any]],
    start_ms: int,
    end_ms: int,
    *,
    account_key: str,
    exchange_filters: dict[str, dict[str, Any]],
    execution_policy: str | None = EXECUTION_POLICY,
    scenario: ReplayScenario = ReplayScenario(),
    initial_positions: dict[str, dict[str, Any]] | None = None,
    cache_indicators: bool = True,
) -> dict[str, Any]:
    """Run a causal, in-memory PAPER comparison with no provider or outbox I/O."""
    if execution_policy not in (None, EXECUTION_POLICY):
        raise ValueError("Unsupported replay execution policy")
    if execution_policy is None and scenario.name != "add-before-stop":
        raise ValueError("Scenarios require explicit candidate policy")

    playbooks = {pb.account_key: pb for pb in load_playbooks(ROOT)}
    pb = playbooks[account_key]
    is_s2 = pb.strategy_module == "cta_s2"
    profile = None if is_s2 else get_strategy_profile(pb.profile_name)
    if account_key not in ("v3.5-cta-core-h1", "cta-s2-500"):
        raise ValueError("Replay supports active H1 and S2 only")

    bars = {sym: ds["perp_4h"] for sym, ds in datasets.items() if sym in pb.universe}
    indices = {sym: {c.close_time_ms: idx for idx, c in enumerate(series)} for sym, series in bars.items()}
    timeline = sorted({ts for index in indices.values() for ts in index if start_ms <= ts <= end_ms})
    if not timeline:
        raise ValueError("No scored replay bars")
    if any(index[ts] < 160 for index in indices.values() for ts in timeline if ts in index):
        raise ValueError("Replay requires 160 prior candles")
    funding = {sym: sorted(datasets[sym]["funding"], key=lambda p: p.funding_time_ms) for sym in bars}
    stamps = {sym: [p.funding_time_ms for p in points] for sym, points in funding.items()}

    cycle = process_s2_bar_cycle if is_s2 else process_paper_bar_cycle
    overrides = {"manage_candidate_position": _scenario_manager(scenario)}
    caches = {}
    prefix_series = {}
    if cache_indicators:
        for sym, series in bars.items():
            closes = [c.close for c in series]
            caches[sym] = (
                {period: compute_ema_series(closes, period) for period in (50, 150)},
                compute_stoch_rsi_kd(closes),
            )

        def cached_ema(closes, period):
            series, _ = prefix_series[tuple(closes)]
            return series[period][:len(closes)]

        def cached_stoch(closes):
            _, (k, d) = prefix_series[tuple(closes)]
            return k[:len(closes)], d[:len(closes)]

        overrides.update(compute_ema_series=cached_ema, compute_stoch_rsi_kd=cached_stoch)
    cycle = _bind_replay_dependencies(cycle, **overrides)
    strategy = {"playbook": pb} if is_s2 else {"profile": profile}
    identity = {"strategy_version": pb.account_key}
    if execution_policy is not None:
        identity["execution_policy"] = execution_policy
    state = _default_paper_state(pb.account_key, pb.risk_pct, pb.initial_equity)
    if initial_positions:
        state["open_positions"] = deepcopy(initial_positions)
        if execution_policy is not None:
            _prepare_candidate_cutover(state)
    state["version_identity"] = identity

    fills = []
    execution_evidence = []
    equity = []
    first_gate_rejections = Counter()
    tier_bar_counts = Counter()
    halt_timestamps = []
    cb_lock_timestamps = []
    halted = cb_locked = False
    result = {}
    with tempfile.TemporaryDirectory(prefix="pr2c-replay-") as temporary:
        db = StateDB(Path(temporary) / "parity.sqlite")
        try:
            cb = CircuitBreaker(db, abs(pb.daily_dd_limit_pct), pb.max_consecutive_losses, account_key)
            reporter = SheetsReporter(db, env_path=Path(temporary) / "empty.env")
            for ts in timeline:
                slices = {}
                books = {}
                prefix_series.clear()
                for sym, index in indices.items():
                    if ts not in index:
                        continue
                    prefix = bars[sym][:index[ts]+1]
                    cap = ts + 1 + FUNDING_DEVIATION_MS if execution_policy is not None else ts
                    points = funding[sym][bisect_left(stamps[sym], ts - 35 * 86_400_000):
                                          bisect_right(stamps[sym], cap)]
                    slices[sym] = {"perp": prefix, "spot_map": datasets[sym]["spot_map"], "funding": points}
                    # Historical proxy is explicitly symmetric at the scored close.
                    books[sym] = {"bid_price": prefix[-1].close, "ask_price": prefix[-1].close}
                    if cache_indicators:
                        prefix_series[tuple(bar.close for bar in prefix)] = caches[sym]
                result = cycle(
                    state=state, cb=cb, reporter=reporter, symbol_datasets=slices,
                    macro={"regime": "ALLOW", "size_multiplier": 1}, version_identity=identity,
                    now_utc=datetime.fromtimestamp((ts + 1 + FUNDING_DEVIATION_MS) / 1000, tz=timezone.utc),
                    historical_funding=execution_policy is not None, book_tickers=books,
                    **({"exchange_filters": exchange_filters} if is_s2 else {}), **strategy,
                )
                fills.extend({"timestamp_ms": ts, "kind": "entry", **row} for row in result["new_entries"])
                fills.extend({"timestamp_ms": ts, "kind": "add", **row} for row in result["pyramid_fills"])
                fills.extend({"timestamp_ms": ts, "kind": "exit", **row} for row in result["closed_now"])
                execution_evidence.extend(
                    {"timestamp_ms": ts, "symbol": sym, **diag["execution_evidence"]}
                    for sym, diag in result["diagnostics"].items()
                    if diag.get("execution_evidence", {}).keys() - {"exposure"}
                )
                equity.append((ts, result["mtm_equity_usdt"]))
                first_gate_rejections.update(result["entry_rejections"].values())
                if "h1_tier" in result:
                    tier_bar_counts[result["h1_tier"]] += 1
                halt_now = result.get("soak_status") == "KILL_TRIGGERED"
                cb_locked_now = result["cb_locked"]
                if halt_now and not halted:
                    halt_timestamps.append(ts)
                if cb_locked_now and not cb_locked:
                    cb_lock_timestamps.append(ts)
                halted, cb_locked = halt_now, cb_locked_now
        finally:
            db.close()

    return {
        "account_key": account_key, "execution_policy": execution_policy, "scenario": scenario.name,
        "initial_equity": pb.initial_equity, "ending_equity": state["equity_usdt"],
        "ending_mtm_equity": result["mtm_equity_usdt"], "bars_replayed": len(timeline),
        "open_positions": state["open_positions"], "trades": state["closed_trades"],
        "fills": fills, "equity": equity, "execution_evidence": execution_evidence,
        "first_gate_rejection_counts": dict(first_gate_rejections),
        "tier_bar_counts": dict(tier_bar_counts),
        "halt_timestamps_ms": halt_timestamps, "cb_lock_timestamps_ms": cb_lock_timestamps,
        "risk_state": {k: result[k] for k in ("cb_locked", "mtm_dd_pct", "h1_tier", "soak_status") if k in result},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify 1-for-1 paper_loop vs basket_4h/S2 parity")
    parser.add_argument("--profile", type=str, default=ACTIVE_PAPER_PROFILE)
    parser.add_argument("--account-key", type=str, default=None, help="Playbook account_key to replay (e.g. v3.5-cta-core-h1 or cta-s2-500)")
    parser.add_argument("--dataset", type=str, default="365d", choices=["365d", "holdout"])
    parser.add_argument("--bars", type=int, default=240, help="Trailing 4H bars to replay (0 = full window)")
    args = parser.parse_args()

    target_key = args.account_key or args.profile
    playbooks = {pb.account_key: pb for pb in load_playbooks(ROOT)}
    pb = playbooks.get(target_key)
    universe = pb.universe if pb is not None else get_strategy_profile(args.profile).universe
    if args.dataset == "holdout":
        datasets = {sym: load_holdout_4h_symbol(sym) for sym in universe}
        btc_perp = datasets["BTCUSDT"]["perp_4h"]
        eligible = [c.close_time_ms for c in btc_perp if HOLDOUT_START_MS <= c.close_time_ms <= HOLDOUT_END_MS]
        end_ms = eligible[-1]
        start_ms = eligible[-args.bars] if (args.bars > 0 and args.bars < len(eligible)) else eligible[0]
    else:
        datasets = {sym: load_4h_symbol(sym, days=365) for sym in universe}
        btc_perp = datasets["BTCUSDT"]["perp_4h"]
        end_ms = btc_perp[-1].close_time_ms
        if args.bars > 0 and len(btc_perp) - args.bars > 160:
            start_ms = btc_perp[-args.bars].close_time_ms
        else:
            start_ms = btc_perp[160].close_time_ms

    report = replay_playbook_vs_engine(
        datasets,
        start_ms,
        end_ms,
        account_key=target_key,
    )
    summary = {k: v for k, v in report.items() if k not in {"trade_comparisons", "open_comparisons"}}
    print(json.dumps(summary, indent=2))
    if not report["parity_passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
