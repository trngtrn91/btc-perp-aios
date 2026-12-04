from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from engine.backtest.basket_4h import (
    HOLDOUT_END_MS,
    HOLDOUT_START_MS,
    load_4h_symbol,
    load_holdout_4h_symbol,
    simulate_portfolio,
)
from engine.execution.circuit_breaker import CircuitBreaker
from engine.execution.paper_loop import (
    _default_paper_state,
    build_paper_canonical_config,
    process_paper_bar_cycle,
)
from engine.learning.governance import compute_config_hash
from engine.reporting.sheets_reporter import SheetsReporter
from engine.storage.db import StateDB
from engine.strategy.profiles import ACTIVE_PAPER_PROFILE, StrategyProfile, get_strategy_profile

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


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify 1-for-1 paper_loop vs basket_4h signal/qty/stop parity")
    parser.add_argument("--profile", type=str, default=ACTIVE_PAPER_PROFILE)
    parser.add_argument("--dataset", type=str, default="365d", choices=["365d", "holdout"])
    parser.add_argument("--bars", type=int, default=240, help="Trailing 4H bars to replay (0 = full window)")
    args = parser.parse_args()

    profile = get_strategy_profile(args.profile)
    if args.dataset == "holdout":
        datasets = {sym: load_holdout_4h_symbol(sym) for sym in profile.universe}
        btc_perp = datasets["BTCUSDT"]["perp_4h"]
        eligible = [c.close_time_ms for c in btc_perp if HOLDOUT_START_MS <= c.close_time_ms <= HOLDOUT_END_MS]
        end_ms = eligible[-1]
        start_ms = eligible[-args.bars] if (args.bars > 0 and args.bars < len(eligible)) else eligible[0]
    else:
        datasets = {sym: load_4h_symbol(sym, days=365) for sym in profile.universe}
        btc_perp = datasets["BTCUSDT"]["perp_4h"]
        end_ms = btc_perp[-1].close_time_ms
        if args.bars > 0 and len(btc_perp) - args.bars > 160:
            start_ms = btc_perp[-args.bars].close_time_ms
        else:
            start_ms = btc_perp[160].close_time_ms

    report = replay_paper_vs_engine(
        datasets,
        start_ms,
        end_ms,
        profile_name=profile.name,
    )
    summary = {k: v for k, v in report.items() if k not in {"trade_comparisons", "open_comparisons"}}
    print(json.dumps(summary, indent=2))
    if not report["parity_passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
