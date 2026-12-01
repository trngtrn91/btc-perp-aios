from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from analysis.sim_harness import (
    SimConfig,
    load_cached_365d_universe,
    run_instrumented_simulation,
)
from analysis.stats_audit import (
    compute_a03_diagnostics,
    compute_c1_metrics,
    compute_c3_concentration,
    compute_c5_baselines,
    compute_cscv_pbo_and_rolling_wf,
    compute_dsr,
    run_block_bootstrap,
)
from engine.backtest.basket_4h import (
    UNIVERSE,
    _summarize_window_for_registry,
    build_canonical_basket_config,
    simulate_portfolio,
)
from engine.learning.governance import (
    append_trial_registry_v2,
    compute_code_hash,
    compute_config_hash,
    compute_dataset_manifest,
    get_git_sha,
    get_working_tree_status,
)

ROOT = Path(__file__).resolve().parent.parent
ANALYSIS_DIR = ROOT / "analysis"
DATA_DIR = ROOT / "data"


def _export_trade_ledger_csv(trades: list[dict[str, Any]], out_path: Path) -> None:
    fields = [
        "trade_id",
        "window_split",
        "symbol",
        "sleeve",
        "direction",
        "tier",
        "opened_at_ms",
        "entry_utc",
        "closed_at_ms",
        "exit_utc",
        "entry_leg1",
        "entry",
        "exit",
        "legs_filled",
        "leg_fills",
        "qty",
        "notional",
        "risk_usdt",
        "initial_stop",
        "exit_reason",
        "net_r",
        "net_r_exact",
        "gross_r",
        "gross_pnl",
        "net_pnl",
        "fees",
        "funding",
        "modeled_slippage_usdt",
        "holding_bars",
        "holding_hours",
        "concurrent_open_at_entry",
        "same_dir_open_at_entry",
        "portfolio_exposure_pct_at_entry",
        "initial_heat_pct_at_entry",
        "current_heat_pct_at_entry",
        "equity_before",
        "equity_after",
    ]
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for row in trades:
            w.writerow(row)


def _export_daily_series_csv(daily: list[dict[str, Any]], out_path: Path) -> None:
    fields = [
        "date_utc",
        "timestamp_ms",
        "realized_equity",
        "mtm_equity",
        "mtm_pnl",
        "mtm_return",
        "realized_pnl",
        "realized_gp",
        "realized_gl",
        "max_open_total",
        "max_same_dir",
        "max_initial_heat_pct",
        "max_current_heat_pct",
        "max_stressed_heat_pct",
    ]
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for row in daily:
            w.writerow(row)


def _analyze_registry_contamination(reg_path: Path) -> dict[str, Any]:
    rows = [json.loads(l) for l in reg_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    v1_rows = [r for r in rows if "schema_version" not in r]
    v2_backfills = [r for r in rows if r.get("schema_version") == "2.0" and r.get("backfilled")]
    v2_live = [r for r in rows if r.get("schema_version") == "2.0" and not r.get("backfilled")]
    unique_v1_hashes = {r["stamp"]["config_hash"] for r in v1_rows}
    indep_count = sum(1 for r in v2_backfills if r.get("is_independent_experiment"))
    rerun_count = sum(1 for r in v2_backfills if r.get("status") == "rerun")
    graveyard_count = sum(1 for r in v2_backfills if r.get("record_type") == "backfill_graveyard")
    ablation_count = sum(1 for r in v2_backfills if r.get("record_type") == "backfill_prd_ablation")
    return {
        "total_jsonl_rows": len(rows),
        "v1_rows": len(v1_rows),
        "v1_unique_config_hashes": len(unique_v1_hashes),
        "v2_backfill_rows": len(v2_backfills),
        "v2_new_diagnostic_rows": len(v2_live),
        "independent_historical_experiments": indep_count,
        "historical_reruns": rerun_count,
        "prd_ablations_backfilled": ablation_count,
        "prd_graveyard_backfilled": graveyard_count,
    }


def _maybe_log_a03_diagnostic(
    a03: dict[str, Any],
    is_start_ms: int,
    split_ms: int,
    end_ms: int,
) -> int | None:
    """Idempotently log A-03 parity-aligned diagnostic run to trial_registry.jsonl as exploratory."""
    reg_path = DATA_DIR / "trial_registry.jsonl"
    diag_version = "cta-wick-4h-v3.1-a03-parity-diag"
    if reg_path.exists():
        for line in reg_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("strategy_version") == diag_version:
                return int(r["trial_number"])

    manifest = compute_dataset_manifest(DATA_DIR, UNIVERSE, days=365)
    base_cfg = build_canonical_basket_config()
    diag_cfg = {
        **base_cfg,
        "strategy_version": diag_version,
        "diagnostic_parity_flags": {
            "use_circuit_breaker": True,
            "use_macro_guard": True,
            "use_smart_leverage": True,
            "funding_z_window": 90,
        },
        "notional_cap_x": "smart_5x_20x",
    }
    p30 = a03["parity_30d_funding"]
    raw_full = p30["_raw_full"]
    is_days = (split_ms - is_start_ms) / 86_400_000.0
    oos_days = (end_ms - split_ms) / 86_400_000.0
    full_days = (end_ms - is_start_ms) / 86_400_000.0
    full_sum = _summarize_window_for_registry(raw_full, full_days)
    tree = get_working_tree_status(ROOT)
    row = append_trial_registry_v2(
        DATA_DIR,
        {
            "parent_trial": 10,
            "status": "exploratory",
            "reason": "Phase C A-03 parity diagnostic: frozen v3.1 rules + CircuitBreaker + macro_guard + smart 5x-20x leverage (analysis/ diagnostic only, engine/ frozen)",
            "strategy_version": diag_version,
            "git_sha": get_git_sha(ROOT),
            "working_tree_status": str(tree["status"]),
            "config_hash": compute_config_hash(diag_cfg),
            "code_hash": compute_code_hash(ROOT),
            "backtest_engine_version": "analysis/sim_harness-v1",
            "execution_model_version": "bar_close_sim-v1",
            "friction_model_version": "flat_taker_slip_8h_funding-v1",
            "stamped_at_utc": datetime.now(tz=timezone.utc).isoformat(),
            "dataset": {
                "dataset_version": manifest["dataset_version"],
                "sha256": manifest["sha256"],
                "is_rolling": False,
                "start_utc": manifest["is_start_utc"],
                "split_utc": manifest["split_utc"],
                "end_utc": manifest["end_utc"],
                "is_days": round(is_days, 2),
                "oos_days": round(oos_days, 2),
                "full_days": round(full_days, 2),
                "universe": list(UNIVERSE),
            },
            "assumptions": {
                "fee_rt_bps": 10.0,
                "slip_entry_bps": 1.5,
                "slip_stop_bps": 1.5,
                "funding": "exact_8h_binance_perp",
            },
            "metrics": {
                "is": {**p30["is"], "is_days": round(is_days, 2)},
                "oos": {**p30["oos"], "oos_days": round(oos_days, 2)},
                "full": full_sum,
            },
            "per_sleeve": full_sum["per_sleeve"],
            "artifacts": {"report": "analysis/REPORT.md"},
        },
        enforce_version_bump=True,
    )
    return int(row["trial_number"])


def run_all() -> dict[str, Any]:
    ANALYSIS_DIR.mkdir(parents=True, exist_ok=True)
    datasets, is_start_ms, split_ms, end_ms = load_cached_365d_universe()

    # 1. Exact frozen v3.1 simulation + parity verification against engine/backtest/basket_4h.py
    ref_full = simulate_portfolio(datasets, is_start_ms, end_ms)
    sim_is = run_instrumented_simulation(datasets, is_start_ms, split_ms, SimConfig(), window_label="IS")
    sim_oos = run_instrumented_simulation(datasets, split_ms, end_ms, SimConfig(), window_label="OOS")
    sim_full = run_instrumented_simulation(datasets, is_start_ms, end_ms, SimConfig(), window_label="FULL")

    assert ref_full["trades_count"] == sim_full["trades_count"]
    assert ref_full["ending_equity"] == sim_full["ending_equity"]
    assert ref_full["pf"] == sim_full["pf"]
    assert ref_full["max_dd"] == sim_full["max_dd"]

    # 2. Export trade ledger & daily PnL series
    _export_trade_ledger_csv(sim_full["trades"], ANALYSIS_DIR / "trade_ledger.csv")
    _export_daily_series_csv(sim_full["daily_series"], ANALYSIS_DIR / "daily_pnl_series.csv")

    # 3. C1 metrics across IS, OOS, FULL
    c1 = {
        "IS": compute_c1_metrics(sim_is, is_start_ms, split_ms),
        "OOS": compute_c1_metrics(sim_oos, split_ms, end_ms),
        "FULL": compute_c1_metrics(sim_full, is_start_ms, end_ms),
    }

    # 4. C2 block bootstrap (10,000 resamples x 7d/14d/28d + weekly trade cluster)
    c2 = run_block_bootstrap(sim_full["daily_series"], sim_full["trades"], block_lengths_days=(7, 14, 28), n_resamples=10_000, seed=42)

    # 5. C3 concentration, same-dir stacking, correlation & exposure
    c3 = compute_c3_concentration(sim_full, split_ms)

    # 6. C4 contamination, DSR, CSCV PBO & rolling walk-forward
    c4_registry = _analyze_registry_contamination(DATA_DIR / "trial_registry.jsonl")
    c4_dsr = compute_dsr(sim_full["daily_series"], trial_counts=(15, 20, 30))
    c4_wf_pbo = compute_cscv_pbo_and_rolling_wf(datasets, is_start_ms, end_ms, sim_full)

    # 7. C5 baselines
    c5 = compute_c5_baselines(datasets, is_start_ms, split_ms, end_ms, sim_full, sim_is, sim_oos)

    # 8. A-03 parity diagnostics + log exploratory trial
    a03 = compute_a03_diagnostics(datasets, is_start_ms, split_ms, end_ms)
    a03_trial_num = _maybe_log_a03_diagnostic(a03, is_start_ms, split_ms, end_ms)
    a03_clean = {k: {sk: sv for sk, sv in v.items() if sk != "_raw_full"} for k, v in a03.items()}
    a03_clean["logged_trial_number"] = a03_trial_num

    # Check exact trade-level compound equity vs arithmetic R expectation
    sum_net_r = sum(t["net_r_exact"] for t in sim_full["trades"])
    avg_risk_pct = sum(float(t["risk_usdt"]) / float(t["equity_before"]) * 100.0 for t in sim_full["trades"]) / len(sim_full["trades"])

    payload = {
        "generated_at_utc": datetime.now(tz=timezone.utc).isoformat(),
        "parity_verified_against_basket_4h": True,
        "window": {
            "is_start_utc": datetime.fromtimestamp(is_start_ms / 1000, tz=timezone.utc).isoformat(),
            "split_utc": datetime.fromtimestamp(split_ms / 1000, tz=timezone.utc).isoformat(),
            "end_utc": datetime.fromtimestamp(end_ms / 1000, tz=timezone.utc).isoformat(),
            "is_days": c1["IS"]["window_days"],
            "oos_days": c1["OOS"]["window_days"],
            "full_days": c1["FULL"]["window_days"],
        },
        "r_accounting": {
            "sum_net_r": round(sum_net_r, 2),
            "avg_actual_risk_pct_of_equity": round(avg_risk_pct, 4),
            "actual_expectancy_r": c1["FULL"]["trade_stats"]["expectancy_r"],
        },
        "c1": c1,
        "c2": c2,
        "c3": c3,
        "c4": {
            "registry_audit": c4_registry,
            "dsr": c4_dsr,
            **c4_wf_pbo,
        },
        "c5": c5,
        "a03_diagnostics": a03_clean,
    }
    (ANALYSIS_DIR / "phase_c_results.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


if __name__ == "__main__":
    res = run_all()
    print(json.dumps(
        {
            "c1_full": {k: res["c1"]["FULL"][k] for k in ("net_return_pct", "cagr_pct", "max_dd_realized_pct", "max_dd_mtm_pct", "ann_vol_pct", "sharpe_ann", "sortino_ann", "calmar_raw", "calmar_ann_cagr_realized", "calmar_ann_cagr_mtm", "recovery_days_mtm")},
            "c1_trade_stats": res["c1"]["FULL"]["trade_stats"],
            "c1_by_sleeve": res["c1"]["FULL"]["by_sleeve"],
            "c2_7d": res["c2"]["daily_mtm_blocks"]["7d"],
            "c2_14d": res["c2"]["daily_mtm_blocks"]["14d"],
            "c2_28d": res["c2"]["daily_mtm_blocks"]["28d"],
            "c2_weekly_trades": res["c2"]["weekly_trade_cluster_52w"],
            "c3_best5": res["c3"]["best_5_removed"],
            "c3_top10pct": res["c3"]["top_10pct"],
            "c3_oos_4wk": res["c3"]["oos_best_4_weeks"],
            "c3_same_dir": res["c3"]["same_direction_stacking"],
            "c3_corr": res["c3"]["correlation_regimes"],
            "c3_heat": res["c3"]["exposure_and_heat"],
            "c4_dsr": res["c4"]["dsr"],
            "c4_cscv": res["c4"]["cscv"],
            "c4_folds": res["c4"]["rolling_6_folds"],
            "c5": res["c5"],
            "a03": res["a03_diagnostics"],
        },
        indent=2,
    ))
