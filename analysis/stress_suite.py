from __future__ import annotations

import csv
import json
import math
import random
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from analysis.data_fetch import (
    DROPPED_SATELLITE_SYMBOLS,
    HOLDOUT_DATASET_VERSION,
    HOLDOUT_END_MS,
    HOLDOUT_NON_OVERLAP_END_MS,
    HOLDOUT_START_MS,
    collect_candidate_signal_points,
    fetch_and_cache_1m_latency_prices,
    fetch_and_cache_holdout_2023_2025,
    load_dropped_365d_symbols,
)
from analysis.sim_harness import (
    SimConfig,
    load_cached_365d_universe,
    run_instrumented_simulation,
)
from analysis.stats_audit import (
    _max_dd_and_recovery_from_series,
    _mean_std,
    _quantile,
    compute_a03_diagnostics,
    compute_c1_metrics,
    compute_c3_concentration,
    compute_c5_baselines,
    compute_cscv_pbo_and_rolling_wf,
    compute_dsr,
    run_block_bootstrap,
)
from engine.backtest.basket_4h import (
    CORE_SYMBOLS,
    PRIORITY_MAJORS,
    SATELLITE_SYMBOLS,
    UNIVERSE,
    _causal_vp_va,
    _summarize_window_for_registry,
    build_canonical_basket_config,
    simulate_portfolio,
)
from engine.features.causal_smc import (
    compute_causal_atr_pct,
    compute_ema_series,
    compute_stoch_rsi_kd,
)
from engine.learning.governance import (
    append_trial_registry_v2,
    compute_code_hash,
    compute_config_hash,
    compute_dataset_manifest,
    get_git_sha,
    get_working_tree_status,
)
from engine.strategy.sizing import compute_smart_isolated_leverage

ROOT = Path(__file__).resolve().parent.parent
ANALYSIS_DIR = ROOT / "analysis"
DATA_DIR = ROOT / "data"


def export_trade_ledger_csv(trades: list[dict[str, Any]], out_path: Path) -> None:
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
        "signed_drift_bps",
        "holding_bars",
        "holding_hours",
        "concurrent_open_at_entry",
        "same_dir_open_at_entry",
        "portfolio_exposure_pct_at_entry",
        "initial_heat_pct_at_entry",
        "current_heat_pct_at_entry",
        "net_same_dir_initial_heat_pct_at_entry",
        "net_same_dir_current_heat_pct_at_entry",
        "stressed_heat_pct_at_entry",
        "equity_before",
        "equity_after",
    ]
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for row in trades:
            w.writerow(row)


def export_daily_series_csv(daily: list[dict[str, Any]], out_path: Path) -> None:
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
        "max_net_same_dir_initial_heat_pct",
        "max_net_same_dir_current_heat_pct",
    ]
    with out_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for row in daily:
            w.writerow(row)


def _compact_metrics(sim: dict[str, Any], start_ms: int, end_ms: int) -> dict[str, Any]:
    c1 = compute_c1_metrics(sim, start_ms, end_ms)
    bars = sim["bar_series_4h"]
    init_heats = sorted(float(b["initial_heat_pct"]) for b in bars) if bars else [0.0]
    cur_heats = sorted(float(b["current_heat_pct"]) for b in bars) if bars else [0.0]
    sd_init = sorted(float(b["net_same_dir_initial_heat_pct"]) for b in bars) if bars else [0.0]
    sd_cur = sorted(float(b["net_same_dir_current_heat_pct"]) for b in bars) if bars else [0.0]
    mean_init_heat = sum(init_heats) / len(init_heats) if init_heats else 0.0
    return {
        "trades": c1["trade_stats"]["n"],
        "win_rate_pct": c1["trade_stats"]["win_rate_pct"],
        "net_pct": c1["net_return_pct"],
        "cagr_pct": c1["cagr_pct"],
        "pf": c1["trade_stats"]["pf"],
        "daily_mtm_pf": c1["daily_mtm_pf"],
        "dd_realized": c1["max_dd_realized_pct"],
        "dd_mtm": c1["max_dd_mtm_pct"],
        "calmar_raw": c1["calmar_raw"],
        "calmar_ann_mtm": c1["calmar_ann_cagr_mtm"],
        "expectancy_r": c1["trade_stats"]["expectancy_r"],
        "t_stat_r": c1["trade_stats"]["t_stat_r"],
        "sharpe_ann": c1["sharpe_ann"],
        "fees": c1["total_fees"],
        "funding": c1["total_funding"],
        "mean_init_heat_pct": round(mean_init_heat, 2),
        "p95_init_heat_pct": round(_quantile(init_heats, 0.95), 2),
        "max_init_heat_pct": round(init_heats[-1], 2),
        "p95_cur_heat_pct": round(_quantile(cur_heats, 0.95), 2),
        "max_cur_heat_pct": round(cur_heats[-1], 2),
        "p95_same_dir_init_heat_pct": round(_quantile(sd_init, 0.95), 2),
        "max_same_dir_init_heat_pct": round(sd_init[-1], 2),
        "p95_same_dir_cur_heat_pct": round(_quantile(sd_cur, 0.95), 2),
        "max_same_dir_cur_heat_pct": round(sd_cur[-1], 2),
        "diagnostics": sim.get("diagnostics", {}),
    }


def _run_is_oos_full(
    datasets: dict[str, dict[str, Any]],
    is_start_ms: int,
    split_ms: int,
    end_ms: int,
    cfg: SimConfig,
    latency_price_map: dict[tuple[str, int], dict[str, float]] | None = None,
) -> dict[str, Any]:
    s_is = run_instrumented_simulation(
        datasets, is_start_ms, split_ms, cfg, window_label="IS", split_ms=split_ms, latency_price_map=latency_price_map
    )
    s_oos = run_instrumented_simulation(
        datasets, split_ms, end_ms, cfg, window_label="OOS", split_ms=split_ms, latency_price_map=latency_price_map
    )
    s_full = run_instrumented_simulation(
        datasets, is_start_ms, end_ms, cfg, window_label="FULL", split_ms=split_ms, latency_price_map=latency_price_map
    )
    return {
        "IS": _compact_metrics(s_is, is_start_ms, split_ms),
        "OOS": _compact_metrics(s_oos, split_ms, end_ms),
        "FULL": _compact_metrics(s_full, is_start_ms, end_ms),
        "_raw_full": s_full,
    }


def run_weekly_trade_cluster_dd_bootstrap(
    daily_series: list[dict[str, Any]],
    trades: list[dict[str, Any]],
    n_resamples: int = 10_000,
    target_weeks: int = 52,
    seed: int = 42,
) -> dict[str, Any]:
    """
    10,000x weekly cluster bootstrap preserving simultaneous cross-asset trades per calendar week,
    including realized trade-cluster Max DD 50th/95th/99th percentiles.
    """
    start_date = datetime.strptime(daily_series[0]["date_utc"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    end_date = datetime.strptime(daily_series[-1]["date_utc"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    total_weeks = max(1, int(math.ceil(((end_date - start_date).days + 1) / 7.0)))
    week_buckets: list[list[float]] = [[] for _ in range(total_weeks)]
    start_ts = start_date.timestamp()
    for t in trades:
        w_idx = int((t["opened_at_ms"] / 1000.0 - start_ts) // (7 * 86400))
        w_idx = max(0, min(total_weeks - 1, w_idx))
        week_buckets[w_idx].append(t["net_pnl_exact"] / float(t["equity_before"]))

    rng = random.Random(seed)
    pfs: list[float] = []
    rets: list[float] = []
    dds: list[float] = []
    for _ in range(n_resamples):
        gp = 0.0
        gl = 0.0
        eq = 1.0
        peak = 1.0
        max_dd = 0.0
        for _w in range(target_weeks):
            b = week_buckets[rng.randint(0, total_weeks - 1)]
            for r in b:
                if r > 0:
                    gp += r
                else:
                    gl += -r
                eq *= 1.0 + r
                if eq > peak:
                    peak = eq
                dd = ((peak - eq) / peak) * 100.0
                if dd > max_dd:
                    max_dd = dd
        pfs.append((gp / gl) if gl > 0 else 99.0)
        rets.append((eq - 1.0) * 100.0)
        dds.append(max_dd)

    pfs.sort()
    rets.sort()
    dds.sort()
    return {
        "resamples": n_resamples,
        "target_weeks": target_weeks,
        "source_weeks": total_weeks,
        "pf": {
            "p2_5": round(_quantile(pfs, 0.025), 3),
            "p5": round(_quantile(pfs, 0.05), 3),
            "p50": round(_quantile(pfs, 0.50), 3),
            "p95": round(_quantile(pfs, 0.95), 3),
            "p97_5": round(_quantile(pfs, 0.975), 3),
            "prob_lt_1": round(sum(1 for x in pfs if x < 1.0) / n_resamples, 4),
        },
        "return_pct": {
            "p2_5": round(_quantile(rets, 0.025), 2),
            "p5": round(_quantile(rets, 0.05), 2),
            "p50": round(_quantile(rets, 0.50), 2),
            "p95": round(_quantile(rets, 0.95), 2),
            "p97_5": round(_quantile(rets, 0.975), 2),
            "prob_losing": round(sum(1 for x in rets if x < 0.0) / n_resamples, 4),
        },
        "max_dd_pct": {
            "p50": round(_quantile(dds, 0.50), 2),
            "p95": round(_quantile(dds, 0.95), 2),
            "p99": round(_quantile(dds, 0.99), 2),
        },
    }


def run_leave_one_coin_out(
    datasets: dict[str, dict[str, Any]],
    is_start_ms: int,
    split_ms: int,
    end_ms: int,
    baseline_full_net: float,
) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for drop_sym in UNIVERSE:
        sub_uni = tuple(s for s in UNIVERSE if s != drop_sym)
        cfg = SimConfig(
            universe=sub_uni,
            core_symbols=tuple(s for s in CORE_SYMBOLS if s != drop_sym),
            priority_majors=tuple(s for s in PRIORITY_MAJORS if s != drop_sym),
            satellite_symbols=tuple(s for s in SATELLITE_SYMBOLS if s != drop_sym),
        )
        res = _run_is_oos_full(datasets, is_start_ms, split_ms, end_ms, cfg)
        res.pop("_raw_full", None)
        res["delta_full_net_pp"] = round(res["FULL"]["net_pct"] - baseline_full_net, 2)
        results[f"drop_{drop_sym}"] = res

    # Also Core-only (drop both Satellites)
    core_cfg = SimConfig(
        universe=tuple(CORE_SYMBOLS),
        core_symbols=tuple(CORE_SYMBOLS),
        priority_majors=tuple(PRIORITY_MAJORS),
        satellite_symbols=(),
    )
    core_res = _run_is_oos_full(datasets, is_start_ms, split_ms, end_ms, core_cfg)
    core_res.pop("_raw_full", None)
    core_res["delta_full_net_pp"] = round(core_res["FULL"]["net_pct"] - baseline_full_net, 2)
    results["core_only_6coin"] = core_res
    return results


def run_sleeve_attribution(
    datasets: dict[str, dict[str, Any]],
    is_start_ms: int,
    split_ms: int,
    end_ms: int,
) -> dict[str, Any]:
    configs = {
        "A_cta_no_not_pinned": SimConfig(enable_wick_sleeve=False, cta_gate_not_pinned=False),
        "A_cta_plus_not_pinned_95": SimConfig(enable_wick_sleeve=False, cta_gate_not_pinned=True),
        "B_wick_standalone_0_5pct": SimConfig(enable_cta_sleeve=False, enable_wick_sleeve=True, wick_risk_pct=0.5),
        "B_wick_standalone_1_0pct_matched": SimConfig(enable_cta_sleeve=False, enable_wick_sleeve=True, wick_risk_pct=1.0),
        "AB_shared_3_core_slots": SimConfig(wick_shared_slots=True),
        "AB_independent_slots_v31": SimConfig(),
    }
    out: dict[str, Any] = {}
    raw_sims: dict[str, dict[str, Any]] = {}
    for name, cfg in configs.items():
        r = _run_is_oos_full(datasets, is_start_ms, split_ms, end_ms, cfg)
        raw_sims[name] = r.pop("_raw_full")
        out[name] = r

    # Matched mean initial heat: scale A+B so mean initial heat equals A+NOT_PINNED_95
    a_heat = out["A_cta_plus_not_pinned_95"]["FULL"]["mean_init_heat_pct"]
    ab_heat = out["AB_independent_slots_v31"]["FULL"]["mean_init_heat_pct"]
    scale = (a_heat / ab_heat) if ab_heat > 0 else 1.0
    matched_cfg = SimConfig(risk_pct=round(1.0 * scale, 4), wick_risk_pct=round(0.5 * scale, 4))
    matched_res = _run_is_oos_full(datasets, is_start_ms, split_ms, end_ms, matched_cfg)
    matched_res.pop("_raw_full", None)
    matched_res["risk_scale_factor"] = round(scale, 4)
    out["AB_risk_matched_to_A_mean_heat"] = matched_res

    # Daily MTM return correlation between Sleeve A standalone and Sleeve B standalone
    a_daily = [float(d["mtm_return"]) for d in raw_sims["A_cta_plus_not_pinned_95"]["daily_series"]]
    b_daily = [float(d["mtm_return"]) for d in raw_sims["B_wick_standalone_0_5pct"]["daily_series"]]
    n = min(len(a_daily), len(b_daily))
    ma, sda = _mean_std(a_daily[:n])
    mb, sdb = _mean_std(b_daily[:n])
    cov = sum((a_daily[i] - ma) * (b_daily[i] - mb) for i in range(n)) / max(1, n - 1)
    daily_corr = (cov / (sda * sdb)) if (sda > 0 and sdb > 0) else 0.0

    # Also 7d block bootstrap on Sleeve A standalone & Sleeve B standalone
    boot_a = run_block_bootstrap(raw_sims["A_cta_plus_not_pinned_95"]["daily_series"], raw_sims["A_cta_plus_not_pinned_95"]["trades"], block_lengths_days=(7,), n_resamples=10_000, seed=42)
    boot_b = run_block_bootstrap(raw_sims["B_wick_standalone_0_5pct"]["daily_series"], raw_sims["B_wick_standalone_0_5pct"]["trades"], block_lengths_days=(7,), n_resamples=10_000, seed=42)

    out["diagnostics"] = {
        "daily_mtm_corr_A_vs_B": round(daily_corr, 4),
        "sleeve_A_7d_bootstrap": boot_a["daily_mtm_blocks"]["7d"],
        "sleeve_B_7d_bootstrap": boot_b["daily_mtm_blocks"]["7d"],
    }
    return out


def run_gate_ablation_and_stability(
    datasets: dict[str, dict[str, Any]],
    is_start_ms: int,
    split_ms: int,
    end_ms: int,
) -> dict[str, Any]:
    # 1. Bar-level conditional rejection & sole-veto rates (373d)
    cta_gate_names = ["ema", "vol", "spot_cvd", "outside_va", "not_pinned"]
    cta_trig = 0
    cta_all_pass = 0
    cta_fail_counts = {g: 0 for g in cta_gate_names}
    cta_sole_veto = {g: 0 for g in cta_gate_names}
    donchian_outside_va_pass = 0

    wick_gate_names = ["ema", "range_atr", "wick_ratio", "close_pos", "stoch_flush", "spot_cvd"]
    wick_base_ema_rng = 0
    wick_all_pass = 0
    wick_fail_given_ema_rng = {g: 0 for g in wick_gate_names[2:]}
    wick_sole_veto_all = {g: 0 for g in wick_gate_names}
    wick_uncond_bars = 0

    for sym in UNIVERSE:
        ds = datasets[sym]
        perp = ds["perp_4h"]
        spot_map = ds["spot_map"]
        closes = [c.close for c in perp]
        ema50 = compute_ema_series(closes, 50)
        ema150 = compute_ema_series(closes, 150)
        stoch_k, _ = compute_stoch_rsi_kd(closes)

        for idx in range(160, len(perp)):
            b = perp[idx]
            if b.close_time_ms < is_start_ms or b.close_time_ms >= end_ms:
                continue

            # CTA trigger = Donchian-24 + directional bar
            win = perp[idx - 24 : idx]
            hi = max(c.high for c in win)
            lo = min(c.low for c in win)
            d = "LONG" if (b.close > hi and b.close > b.open) else ("SHORT" if (b.close < lo and b.close < b.open) else None)
            if d is not None:
                cta_trig += 1
                is_long = d == "LONG"
                sbs = [spot_map[perp[k].open_time_ms] for k in range(idx - 2, idx + 1) if perp[k].open_time_ms in spot_map]
                sv = sum(x.volume for x in sbs)
                si = sum(x.cvd_delta for x in sbs) / sv if sv > 0 else 0.0
                vah, val = _causal_vp_va(perp, idx, lookback=42, bins=28)
                gates = {
                    "ema": (ema50[idx] > ema150[idx]) if is_long else (ema50[idx] < ema150[idx]),
                    "vol": b.volume >= (sum(c.volume for c in win) / len(win)) * 1.05,
                    "spot_cvd": (si > 0.0) if is_long else (si < 0.0),
                    "outside_va": (b.close > vah) if is_long else (b.close < val),
                    "not_pinned": not (
                        (is_long and stoch_k[idx] >= 95.0 and stoch_k[idx - 1] >= 95.0)
                        or ((not is_long) and stoch_k[idx] <= 5.0 and stoch_k[idx - 1] <= 5.0)
                    ),
                }
                if gates["outside_va"]:
                    donchian_outside_va_pass += 1
                failed = [g for g, ok in gates.items() if not ok]
                for g in failed:
                    cta_fail_counts[g] += 1
                if not failed:
                    cta_all_pass += 1
                elif len(failed) == 1:
                    cta_sole_veto[failed[0]] += 1

            # WICK directional scan (aligned to EMA50/150 side when EMA!=, else skip)
            wick_uncond_bars += 1
            rng = b.high - b.low
            atr = b.close * (compute_causal_atr_pct(perp, idx, 14) / 100.0)
            if rng <= 0 or atr <= 0 or ema50[idx] == ema150[idx]:
                continue
            w_long = ema50[idx] > ema150[idx]
            lw_ratio = (min(b.open, b.close) - b.low) / rng
            uw_ratio = (b.high - max(b.open, b.close)) / rng
            close_pos = (b.close - b.low) / rng
            sbs2 = [spot_map[perp[k].open_time_ms] for k in range(idx - 1, idx + 1) if perp[k].open_time_ms in spot_map]
            sv2 = sum(x.volume for x in sbs2)
            si2 = sum(x.cvd_delta for x in sbs2) / sv2 if sv2 > 0 else 0.0
            recent_os = min(stoch_k[idx - 2 : idx + 1]) <= 25.0
            recent_ob = max(stoch_k[idx - 2 : idx + 1]) >= 75.0
            wg = {
                "ema": True,
                "range_atr": rng >= 0.9 * atr,
                "wick_ratio": (lw_ratio >= 0.50) if w_long else (uw_ratio >= 0.50),
                "close_pos": (close_pos >= 0.65) if w_long else (close_pos <= 0.35),
                "stoch_flush": recent_os if w_long else recent_ob,
                "spot_cvd": (si2 > 0.0) if w_long else (si2 < 0.0),
            }
            w_failed = [g for g, ok in wg.items() if not ok]
            if not w_failed:
                wick_all_pass += 1
            elif len(w_failed) == 1:
                wick_sole_veto_all[w_failed[0]] += 1
            if wg["range_atr"]:
                wick_base_ema_rng += 1
                for g in wick_gate_names[2:]:
                    if not wg[g]:
                        wick_fail_given_ema_rng[g] += 1

    # Also test counterfactual EMA failure when all other 5 WICK gates pass on the opposite side
    wick_ema_sole_veto = 0
    for sym in UNIVERSE:
        ds = datasets[sym]
        perp = ds["perp_4h"]
        spot_map = ds["spot_map"]
        closes = [c.close for c in perp]
        ema50 = compute_ema_series(closes, 50)
        ema150 = compute_ema_series(closes, 150)
        stoch_k, _ = compute_stoch_rsi_kd(closes)
        for idx in range(160, len(perp)):
            b = perp[idx]
            if b.close_time_ms < is_start_ms or b.close_time_ms >= end_ms:
                continue
            rng = b.high - b.low
            atr = b.close * (compute_causal_atr_pct(perp, idx, 14) / 100.0)
            if rng <= 0 or atr <= 0 or rng < 0.9 * atr:
                continue
            lw_ratio = (min(b.open, b.close) - b.low) / rng
            uw_ratio = (b.high - max(b.open, b.close)) / rng
            close_pos = (b.close - b.low) / rng
            sbs2 = [spot_map[perp[k].open_time_ms] for k in range(idx - 1, idx + 1) if perp[k].open_time_ms in spot_map]
            sv2 = sum(x.volume for x in sbs2)
            si2 = sum(x.cvd_delta for x in sbs2) / sv2 if sv2 > 0 else 0.0
            recent_os = min(stoch_k[idx - 2 : idx + 1]) <= 25.0
            recent_ob = max(stoch_k[idx - 2 : idx + 1]) >= 75.0
            # Counter-trend long or counter-trend short passing all non-EMA gates
            ct_long = (ema50[idx] <= ema150[idx]) and lw_ratio >= 0.50 and close_pos >= 0.65 and recent_os and si2 > 0.0
            ct_short = (ema50[idx] >= ema150[idx]) and uw_ratio >= 0.50 and close_pos <= 0.35 and recent_ob and si2 < 0.0
            if ct_long or ct_short:
                wick_ema_sole_veto += 1
    wick_sole_veto_all["ema"] = wick_ema_sole_veto

    # 2. Leave-one-gate-out portfolio ablations (IS, OOS, FULL)
    ablation_configs = {
        "baseline_v31": SimConfig(),
        "cta_no_ema": SimConfig(cta_gate_ema=False),
        "cta_no_vol": SimConfig(cta_gate_vol=False),
        "cta_no_spot_cvd": SimConfig(cta_gate_spot_cvd=False),
        "cta_no_outside_va": SimConfig(cta_gate_outside_va=False),
        "cta_no_not_pinned_95": SimConfig(cta_gate_not_pinned=False),
        "wick_no_ema": SimConfig(wick_gate_ema=False),
        "wick_no_range_atr": SimConfig(wick_gate_range=False),
        "wick_no_wick_ratio": SimConfig(wick_gate_wick_ratio=False),
        "wick_no_close_pos": SimConfig(wick_gate_close_pos=False),
        "wick_no_stoch_flush": SimConfig(wick_gate_stoch_flush=False),
        "wick_no_spot_cvd": SimConfig(wick_gate_spot_cvd=False),
    }
    ablation_runs: dict[str, Any] = {}
    for label, cfg in ablation_configs.items():
        r = _run_is_oos_full(datasets, is_start_ms, split_ms, end_ms, cfg)
        r.pop("_raw_full", None)
        ablation_runs[label] = r

    # 3. Parameter stability (D3/D4)
    stability: dict[str, Any] = {}
    for thresh in (90.0, 93.0, 95.0, 97.0):
        r = _run_is_oos_full(datasets, is_start_ms, split_ms, end_ms, SimConfig(cta_not_pinned_thresh=thresh))
        r.pop("_raw_full", None)
        stability[f"not_pinned_{int(thresh)}"] = r
    for wr in (0.40, 0.50, 0.60):
        r = _run_is_oos_full(datasets, is_start_ms, split_ms, end_ms, SimConfig(wick_min_ratio=wr))
        r.pop("_raw_full", None)
        stability[f"wick_ratio_{wr:.2f}"] = r
    for st in (20.0, 25.0, 30.0):
        r = _run_is_oos_full(datasets, is_start_ms, split_ms, end_ms, SimConfig(wick_stoch_flush_thresh=st))
        r.pop("_raw_full", None)
        stability[f"stoch_flush_{int(st)}"] = r
    r_prev_atr = _run_is_oos_full(datasets, is_start_ms, split_ms, end_ms, SimConfig(wick_use_prev_bar_atr=True))
    r_prev_atr.pop("_raw_full", None)
    stability["wick_prev_bar_atr"] = r_prev_atr

    return {
        "conditional_cta": {
            "donchian24_triggers": cta_trig,
            "all_gates_pass": cta_all_pass,
            "donchian_outside_va_overlap_pct": round((donchian_outside_va_pass / cta_trig) * 100.0, 2) if cta_trig else 0.0,
            "gates": {
                g: {
                    "reject_count": cta_fail_counts[g],
                    "cond_reject_pct": round((cta_fail_counts[g] / cta_trig) * 100.0, 2) if cta_trig else 0.0,
                    "sole_veto_count": cta_sole_veto[g],
                }
                for g in cta_gate_names
            },
        },
        "conditional_wick": {
            "total_bars_scanned": wick_uncond_bars,
            "ema_plus_range_pass": wick_base_ema_rng,
            "all_gates_pass": wick_all_pass,
            "gates": {
                g: {
                    "cond_reject_pct_given_ema_range": round((wick_fail_given_ema_rng[g] / wick_base_ema_rng) * 100.0, 2)
                    if (g in wick_fail_given_ema_rng and wick_base_ema_rng)
                    else None,
                    "sole_veto_count": wick_sole_veto_all[g],
                }
                for g in wick_gate_names
            },
        },
        "leave_one_gate_out": ablation_runs,
        "parameter_stability": stability,
    }


def run_universe_selection_bias(
    datasets_8coin: dict[str, dict[str, Any]],
    is_start_ms: int,
    split_ms: int,
    end_ms: int,
) -> dict[str, Any]:
    dropped_ds, dropped_meta = load_dropped_365d_symbols()
    core_ds = {s: datasets_8coin[s] for s in CORE_SYMBOLS}
    merged_ds = {**core_ds, **datasets_8coin, **dropped_ds}

    pair_configs = {
        "actual_ZEC_1000PEPE": ("ZECUSDT", "1000PEPEUSDT"),
        "sub_AVAX_DOGE": ("AVAXUSDT", "DOGEUSDT"),
        "sub_AVAX_HYPE": ("AVAXUSDT", "HYPEUSDT"),
        "sub_DOGE_HYPE": ("DOGEUSDT", "HYPEUSDT"),
        "sub_all3_AVAX_DOGE_HYPE": ("AVAXUSDT", "DOGEUSDT", "HYPEUSDT"),
        "core_only_no_satellites": (),
    }
    pair_results: dict[str, Any] = {}
    for label, sats in pair_configs.items():
        uni = tuple(CORE_SYMBOLS) + sats
        cfg = SimConfig(
            universe=uni,
            core_symbols=tuple(CORE_SYMBOLS),
            priority_majors=tuple(PRIORITY_MAJORS),
            satellite_symbols=sats,
        )
        res = _run_is_oos_full(merged_ds, is_start_ms, split_ms, end_ms, cfg)
        raw_full = res.pop("_raw_full")
        sat_trades = [t for t in raw_full["trades"] if t["symbol"] in sats]
        res["satellite_only_full"] = {
            "trades": len(sat_trades),
            "net_usdt": round(sum(t["net_pnl_exact"] for t in sat_trades), 2),
        }
        pair_results[label] = res

    single_results: dict[str, Any] = {}
    for sat in ("ZECUSDT", "1000PEPEUSDT", *DROPPED_SATELLITE_SYMBOLS):
        uni = (*CORE_SYMBOLS, sat)
        cfg = SimConfig(
            universe=uni,
            core_symbols=tuple(CORE_SYMBOLS),
            priority_majors=tuple(PRIORITY_MAJORS),
            satellite_symbols=(sat,),
        )
        res = _run_is_oos_full(merged_ds, is_start_ms, split_ms, end_ms, cfg)
        raw_full = res.pop("_raw_full")
        sat_trades = [t for t in raw_full["trades"] if t["symbol"] == sat]
        gp = sum(t["net_pnl_exact"] for t in sat_trades if t["net_pnl_exact"] > 0)
        gl = abs(sum(t["net_pnl_exact"] for t in sat_trades if t["net_pnl_exact"] <= 0))
        res["satellite_solo_contribution"] = {
            "trades": len(sat_trades),
            "net_usdt": round(sum(t["net_pnl_exact"] for t in sat_trades), 2),
            "pf": round((gp / gl) if gl > 0 else (99.0 if gp > 0 else 0.0), 2),
            "avg_r": round(sum(t["net_r_exact"] for t in sat_trades) / len(sat_trades), 3) if sat_trades else 0.0,
        }
        single_results[sat] = res

    return {
        "dropped_symbols_metadata": dropped_meta,
        "satellite_substitutions": pair_results,
        "single_satellite_additions": single_results,
    }


def run_latency_audit(
    datasets: dict[str, dict[str, Any]],
    is_start_ms: int,
    split_ms: int,
    end_ms: int,
) -> dict[str, Any]:
    sig_points = collect_candidate_signal_points(datasets, is_start_ms, end_ms)
    latency_map = fetch_and_cache_1m_latency_prices(sig_points)

    scenarios = {
        "close_t": SimConfig(entry_fill_mode="close_t"),
        "delay_1m": SimConfig(entry_fill_mode="delay_1m"),
        "delay_5m": SimConfig(entry_fill_mode="delay_5m"),
        "delay_5m_sig_stop": SimConfig(entry_fill_mode="delay_5m", latency_anchor_stop_to_signal=True),
        "delay_15m": SimConfig(entry_fill_mode="delay_15m"),
        "next_bar_open": SimConfig(entry_fill_mode="next_bar_open"),
    }
    out: dict[str, Any] = {"candidate_signal_points_cached": len(sig_points), "scenarios": {}}
    for name, cfg in scenarios.items():
        r = _run_is_oos_full(datasets, is_start_ms, split_ms, end_ms, cfg, latency_price_map=latency_map)
        raw_full = r.pop("_raw_full")
        trades = raw_full["trades"]
        drifts = sorted(float(t["signed_drift_bps"]) for t in trades)
        cta_drifts = [float(t["signed_drift_bps"]) for t in trades if t["sleeve"] == "CTA"]
        wick_drifts = [float(t["signed_drift_bps"]) for t in trades if t["sleeve"] == "WICK"]
        core_drifts = [float(t["signed_drift_bps"]) for t in trades if t["tier"] != "SATELLITE"]
        sat_drifts = [float(t["signed_drift_bps"]) for t in trades if t["tier"] == "SATELLITE"]
        r["drift_bps"] = {
            "mean": round(sum(drifts) / len(drifts), 2) if drifts else 0.0,
            "median": round(_quantile(drifts, 0.5), 2) if drifts else 0.0,
            "p95": round(_quantile(drifts, 0.95), 2) if drifts else 0.0,
            "cta_mean": round(sum(cta_drifts) / len(cta_drifts), 2) if cta_drifts else 0.0,
            "wick_mean": round(sum(wick_drifts) / len(wick_drifts), 2) if wick_drifts else 0.0,
            "core_mean": round(sum(core_drifts) / len(core_drifts), 2) if core_drifts else 0.0,
            "sat_mean": round(sum(sat_drifts) / len(sat_drifts), 2) if sat_drifts else 0.0,
        }
        out["scenarios"][name] = r
    return out


def _binary_search_breakeven_bps(
    datasets: dict[str, dict[str, Any]],
    is_start_ms: int,
    end_ms: int,
    base_cfg: SimConfig,
    mode: str,  # "symmetric" or "stop_only"
    fixed_entry_bps: float = 3.0,
) -> float:
    lo_bps = 0.0
    hi_bps = 300.0
    for _ in range(20):
        mid = 0.5 * (lo_bps + hi_bps)
        if mode == "symmetric":
            s = mid / 10000.0
            cfg = SimConfig(
                enable_cta_sleeve=base_cfg.enable_cta_sleeve,
                enable_wick_sleeve=base_cfg.enable_wick_sleeve,
                slip_one_way=s,
                slip_entry_core=s,
                slip_stop_core=s,
                slip_entry_sat=s,
                slip_stop_sat=s,
            )
        else:
            se = fixed_entry_bps / 10000.0
            ss = mid / 10000.0
            cfg = SimConfig(
                enable_cta_sleeve=base_cfg.enable_cta_sleeve,
                enable_wick_sleeve=base_cfg.enable_wick_sleeve,
                slip_one_way=se,
                slip_entry_core=se,
                slip_stop_core=ss,
                slip_entry_sat=se,
                slip_stop_sat=ss,
            )
        res = run_instrumented_simulation(datasets, is_start_ms, end_ms, cfg, window_label="FULL")
        if res["net_pct"] > 0.0:
            lo_bps = mid
        else:
            hi_bps = mid
    return round(0.5 * (lo_bps + hi_bps), 1)


def run_slippage_sweep_and_breakeven(
    datasets: dict[str, dict[str, Any]],
    is_start_ms: int,
    split_ms: int,
    end_ms: int,
) -> dict[str, Any]:
    # 1. Core/Universal Entry x Stop matrix: Entry (1.5, 3, 5) x Stop (1.5, 5, 10, 20) + Extreme (8, 20)
    grid_points = [
        (e, s)
        for e in (1.5, 3.0, 5.0)
        for s in (1.5, 5.0, 10.0, 20.0)
    ] + [(8.0, 20.0)]

    universal_grid = []
    for e_bps, s_bps in grid_points:
        se = e_bps / 10000.0
        ss = s_bps / 10000.0
        cfg = SimConfig(
            slip_one_way=se,
            slip_entry_core=se,
            slip_stop_core=ss,
            slip_entry_sat=se,
            slip_stop_sat=ss,
        )
        r = _run_is_oos_full(datasets, is_start_ms, split_ms, end_ms, cfg)
        r.pop("_raw_full", None)
        universal_grid.append({"entry_bps": e_bps, "stop_bps": s_bps, **r})

    # 2. Tier-2 separate stress grid (8-15 bps and asymmetric 8/15, 10/20) + add-leg slip
    tier2_cases = [
        ("core_1.5_1.5__sat_8_8", 1.5, 1.5, 8.0, 8.0, False),
        ("core_1.5_1.5__sat_10_10", 1.5, 1.5, 10.0, 10.0, False),
        ("core_1.5_1.5__sat_12_12", 1.5, 1.5, 12.0, 12.0, False),
        ("core_1.5_1.5__sat_15_15", 1.5, 1.5, 15.0, 15.0, False),
        ("core_3_5__sat_8_15", 3.0, 5.0, 8.0, 15.0, False),
        ("core_3_5__sat_10_20", 3.0, 5.0, 10.0, 20.0, False),
        ("core_5_10__sat_10_20", 5.0, 10.0, 10.0, 20.0, False),
        ("core_3_5__sat_8_15_addslip", 3.0, 5.0, 8.0, 15.0, True),
    ]
    tier2_grid = []
    for label, ce, cs, se_b, ss_b, add_slip in tier2_cases:
        cfg = SimConfig(
            slip_one_way=ce / 10000.0,
            slip_entry_core=ce / 10000.0,
            slip_stop_core=cs / 10000.0,
            slip_entry_sat=se_b / 10000.0,
            slip_stop_sat=ss_b / 10000.0,
            slip_on_pyramid_adds=add_slip,
        )
        r = _run_is_oos_full(datasets, is_start_ms, split_ms, end_ms, cfg)
        raw_full = r.pop("_raw_full")
        sat_t = [t for t in raw_full["trades"] if t["tier"] == "SATELLITE"]
        r["sat_net_usdt"] = round(sum(t["net_pnl_exact"] for t in sat_t), 2)
        r["label"] = label
        r["core_bps"] = f"{ce}/{cs}"
        r["sat_bps"] = f"{se_b}/{ss_b}"
        r["add_slip"] = add_slip
        tier2_grid.append(r)

    # 3. Break-even slippage per sleeve (FULL 373d)
    breakeven = {}
    for sleeve_label, base_cfg in (
        ("CTA_standalone", SimConfig(enable_cta_sleeve=True, enable_wick_sleeve=False)),
        ("WICK_standalone", SimConfig(enable_cta_sleeve=False, enable_wick_sleeve=True)),
        ("AB_combined_v31", SimConfig(enable_cta_sleeve=True, enable_wick_sleeve=True)),
    ):
        breakeven[sleeve_label] = {
            "symmetric_one_way_bps": _binary_search_breakeven_bps(datasets, is_start_ms, end_ms, base_cfg, mode="symmetric"),
            "stop_only_at_3bps_entry": _binary_search_breakeven_bps(datasets, is_start_ms, end_ms, base_cfg, mode="stop_only", fixed_entry_bps=3.0),
        }

    return {
        "universal_entry_stop_grid": universal_grid,
        "tier2_separate_grid": tier2_grid,
        "breakeven_bps": breakeven,
    }


def run_intrabar_and_stop_trigger_audit(
    datasets: dict[str, dict[str, Any]],
    is_start_ms: int,
    split_ms: int,
    end_ms: int,
    baseline_full: dict[str, Any],
) -> dict[str, Any]:
    # E4: Intrabar sequencing modes
    modes = {}
    for mode in ("frozen", "conservative_stop_first", "worst_case_add_then_stop"):
        r = _run_is_oos_full(datasets, is_start_ms, split_ms, end_ms, SimConfig(intrabar_mode=mode))
        r.pop("_raw_full", None)
        modes[mode] = r

    # E5: Perp vs Spot candle price divergence at stopped-out bars (proxy for Last vs Mark divergence)
    spreads_all: list[float] = []
    spreads_by_tier: dict[str, list[float]] = {"PRIORITY_MAJOR": [], "CORE_ALT": [], "SATELLITE": []}
    for t in baseline_full["trades"]:
        if "TRAIL_STOP" not in t["exit_reason"]:
            continue
        sym = t["symbol"]
        close_ms = t["closed_at_ms"]
        perp = datasets[sym]["perp_4h"]
        spot_map = datasets[sym]["spot_map"]
        # Find bar matching close_time_ms
        b_perp = next((c for c in perp if c.close_time_ms == close_ms), None)
        if b_perp is None or b_perp.open_time_ms not in spot_map:
            continue
        b_spot = spot_map[b_perp.open_time_ms]
        # Scale 1000PEPEUSDT vs PEPEUSDT
        scale = 1000.0 if sym == "1000PEPEUSDT" else 1.0
        spot_close = b_spot.close * scale
        if spot_close <= 0:
            continue
        if t["direction"] == "LONG":
            # Downside wick dislocation: how far perp low traded below spot low
            sp_bps = max(0.0, ((b_spot.low * scale - b_perp.low) / spot_close) * 10000.0)
        else:
            sp_bps = max(0.0, ((b_perp.high - b_spot.high * scale) / spot_close) * 10000.0)
        spreads_all.append(sp_bps)
        spreads_by_tier[t["tier"]].append(sp_bps)

    def _dist(arr: list[float]) -> dict[str, float]:
        s = sorted(arr)
        return {
            "n": len(s),
            "median_bps": round(_quantile(s, 0.50), 2) if s else 0.0,
            "p95_bps": round(_quantile(s, 0.95), 2) if s else 0.0,
            "max_bps": round(s[-1], 2) if s else 0.0,
        }

    return {
        "intrabar_modes": modes,
        "stop_trigger_perp_vs_spot_extreme_dislocation": {
            "all_stops": _dist(spreads_all),
            "by_tier": {k: _dist(v) for k, v in spreads_by_tier.items()},
        },
    }


def run_portfolio_heat_and_risk_audit(
    datasets: dict[str, dict[str, Any]],
    is_start_ms: int,
    split_ms: int,
    end_ms: int,
    baseline_full: dict[str, Any],
) -> dict[str, Any]:
    # F1: Pyramid leg decomposition & BE-stop-on-add diagnostic
    cta_trades = [t for t in baseline_full["trades"] if t["sleeve"] == "CTA"]
    leg_breakdown = {}
    for legs in (1, 2, 3):
        sub = [t for t in cta_trades if t["legs_filled"] == legs]
        rs = [t["net_r_exact"] for t in sub]
        leg_breakdown[f"{legs}_leg"] = {
            "count": len(sub),
            "win_pct": round((sum(1 for t in sub if t["net_pnl_exact"] > 0) / len(sub)) * 100.0, 1) if sub else 0.0,
            "net_usdt": round(sum(t["net_pnl_exact"] for t in sub), 2),
            "min_r": round(min(rs), 3) if rs else 0.0,
            "avg_r": round(sum(rs) / len(rs), 3) if rs else 0.0,
            "max_r": round(max(rs), 3) if rs else 0.0,
        }

    be_add_res = _run_is_oos_full(datasets, is_start_ms, split_ms, end_ms, SimConfig(cta_move_sl_to_be_on_add=True))
    be_add_res.pop("_raw_full", None)

    # F2: Heat distribution across 2,239 4H bars & pre-registered heat caps (3.0%, 3.5%, 4.0%)
    bars = baseline_full["bar_series_4h"]

    def _bar_dist(key: str) -> dict[str, float]:
        arr = sorted(float(b[key]) for b in bars)
        return {
            "mean": round(sum(arr) / len(arr), 2) if arr else 0.0,
            "p95": round(_quantile(arr, 0.95), 2) if arr else 0.0,
            "max": round(arr[-1], 2) if arr else 0.0,
        }

    heat_distribution = {
        "initial_heat_pct": _bar_dist("initial_heat_pct"),
        "current_heat_pct": _bar_dist("current_heat_pct"),
        "stressed_heat_pct": _bar_dist("stressed_heat_pct"),
        "net_same_dir_initial_heat_pct": _bar_dist("net_same_dir_initial_heat_pct"),
        "net_same_dir_current_heat_pct": _bar_dist("net_same_dir_current_heat_pct"),
        "net_same_dir_stressed_heat_pct": _bar_dist("net_same_dir_stressed_heat_pct"),
        "pct_bars_same_dir_init_gt_3_0": round(sum(1 for b in bars if b["net_same_dir_initial_heat_pct"] > 3.0) / len(bars) * 100.0, 2),
        "pct_bars_same_dir_init_gt_3_5": round(sum(1 for b in bars if b["net_same_dir_initial_heat_pct"] > 3.5) / len(bars) * 100.0, 2),
        "pct_bars_same_dir_init_gt_4_0": round(sum(1 for b in bars if b["net_same_dir_initial_heat_pct"] > 4.0) / len(bars) * 100.0, 2),
    }

    heat_caps = {}
    for cap in (3.0, 3.5, 4.0):
        r_sd = _run_is_oos_full(datasets, is_start_ms, split_ms, end_ms, SimConfig(max_same_dir_heat_pct=cap))
        r_sd.pop("_raw_full", None)
        heat_caps[f"same_dir_cap_{cap:.1f}pct"] = r_sd

        r_tot = _run_is_oos_full(datasets, is_start_ms, split_ms, end_ms, SimConfig(max_total_heat_pct=cap))
        r_tot.pop("_raw_full", None)
        heat_caps[f"total_cap_{cap:.1f}pct"] = r_tot

    # F3: Effective risk matrix
    risk_matrix = []
    for tier, tier_mult in (("PRIORITY_MAJOR", 1.0), ("CORE_ALT", 1.0), ("SATELLITE", 0.5)):
        for sleeve, base_pct in (("CTA", 1.0), ("WICK", 0.5)):
            for crowd_label, c_mult in (("Normal", 1.0), ("Crowded (|fr_z|>=1.5)", 0.5)):
                eff = base_pct * tier_mult * c_mult
                risk_matrix.append({
                    "tier": tier,
                    "sleeve": sleeve,
                    "base_pct": base_pct,
                    "tier_mult": tier_mult,
                    "crowd_regime": crowd_label,
                    "crowd_mult": c_mult,
                    "effective_risk_pct": round(eff, 3),
                    "macro_caution_0_5x_pct": round(eff * 0.5, 3),
                })

    # F4: Drawdown controls (realized-only CB vs MTM CB)
    cb_realized = _run_is_oos_full(datasets, is_start_ms, split_ms, end_ms, SimConfig(use_circuit_breaker=True))
    cb_realized.pop("_raw_full", None)
    cb_mtm = _run_is_oos_full(datasets, is_start_ms, split_ms, end_ms, SimConfig(use_mtm_circuit_breaker=True))
    cb_mtm.pop("_raw_full", None)

    # F5: Smart isolated leverage vs Binance MMR tiers
    lev_table = []
    for sl_pct in (1.5, 3.0, 5.0, 8.0, 12.0):
        lev, model_liq_pct = compute_smart_isolated_leverage(sl_pct, min_leverage=5.0, max_leverage=20.0)
        row = {"sl_pct": sl_pct, "sl_plus_20bps": round(sl_pct + 0.20, 2), "selected_lev": lev, "model_liq_pct_0_4mmr": model_liq_pct}
        for mmr_label, mmr in (("mmr_0.5pct", 0.005), ("mmr_1.0pct", 0.010), ("mmr_2.0pct", 0.020)):
            liq_dist = ((1.0 / lev) - mmr) * 100.0
            row[mmr_label] = round(liq_dist, 2)
            row[f"safe_{mmr_label}"] = (sl_pct + 0.20) < liq_dist
        lev_table.append(row)

    return {
        "f1_pyramid_leg_breakdown": leg_breakdown,
        "f1_move_sl_to_be_on_add": be_add_res,
        "f2_heat_distribution": heat_distribution,
        "f2_heat_caps": heat_caps,
        "f3_effective_risk_matrix": risk_matrix,
        "f4_dd_controls": {
            "realized_cb_3pct_3loss": cb_realized,
            "mtm_cb_3pct_3loss": cb_mtm,
        },
        "f5_leverage_mmr_check": lev_table,
    }


def _maybe_log_holdout_registry(
    holdout_res: dict[str, Any],
    manifest: dict[str, Any],
    holdout_days: float,
) -> int:
    reg_path = DATA_DIR / "trial_registry.jsonl"
    if reg_path.exists():
        for line in reg_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            if (r.get("dataset") or {}).get("dataset_version") == HOLDOUT_DATASET_VERSION:
                return int(r["trial_number"])

    cfg = build_canonical_basket_config()
    cfg_hash = compute_config_hash(cfg)
    code_hash = compute_code_hash(ROOT)
    tree = get_working_tree_status(ROOT)
    hold_sum = _summarize_window_for_registry(holdout_res, holdout_days)

    row = append_trial_registry_v2(
        DATA_DIR,
        {
            "parent_trial": 10,
            "status": "exploratory",
            "reason": "Untouched multi-year historical holdout (2023-01-01 to 2025-11-30) run ONCE with frozen cta-wick-4h-v3.1 (zero parameter changes).",
            "strategy_version": "cta-wick-4h-v3.1",
            "git_sha": get_git_sha(ROOT),
            "working_tree_status": str(tree["status"]),
            "config_hash": cfg_hash,
            "code_hash": code_hash,
            "backtest_engine_version": cfg["backtest_engine_version"],
            "execution_model_version": cfg["execution_model_version"],
            "friction_model_version": cfg["friction_model_version"],
            "stamped_at_utc": datetime.now(tz=timezone.utc).isoformat(),
            "dataset": {
                "dataset_version": HOLDOUT_DATASET_VERSION,
                "sha256": manifest["sha256"],
                "is_rolling": False,
                "start_utc": manifest["start_utc"],
                "end_utc": manifest["end_utc"],
                "holdout_days": manifest["holdout_days"],
                "universe": manifest["universe"],
            },
            "assumptions": {
                "fee_rt_bps": cfg["fee_rt_bps"],
                "slip_entry_bps": cfg["slip_one_way_bps"],
                "slip_stop_bps": cfg["slip_one_way_bps"],
                "funding": "exact_8h_binance_perp",
            },
            "metrics": {
                "holdout_2023_2025": hold_sum,
            },
            "per_sleeve": hold_sum["per_sleeve"],
            "artifacts": {
                "ledger_csv": "analysis/holdout_2023_2025_ledger.csv",
                "report": "analysis/REPORT.md",
            },
        },
        enforce_version_bump=True,
    )
    return int(row["trial_number"])


def run_untouched_holdout() -> dict[str, Any]:
    hold_ds, manifest = fetch_and_cache_holdout_2023_2025()
    ref = simulate_portfolio(hold_ds, HOLDOUT_START_MS, HOLDOUT_END_MS)
    sim = run_instrumented_simulation(hold_ds, HOLDOUT_START_MS, HOLDOUT_END_MS, SimConfig(), window_label="HOLDOUT")
    assert ref["trades_count"] == sim["trades_count"], (ref["trades_count"], sim["trades_count"])
    assert ref["ending_equity"] == sim["ending_equity"], (ref["ending_equity"], sim["ending_equity"])
    assert ref["pf"] == sim["pf"], (ref["pf"], sim["pf"])
    assert ref["max_dd"] == sim["max_dd"], (ref["max_dd"], sim["max_dd"])

    export_trade_ledger_csv(sim["trades"], ANALYSIS_DIR / "holdout_2023_2025_ledger.csv")

    holdout_days = (HOLDOUT_END_MS - HOLDOUT_START_MS) / 86_400_000.0
    c1 = compute_c1_metrics(sim, HOLDOUT_START_MS, HOLDOUT_END_MS)
    compact = _compact_metrics(sim, HOLDOUT_START_MS, HOLDOUT_END_MS)

    # Yearly breakdown from continuous 2023-2025 equity curve
    yearly: dict[str, dict[str, Any]] = {}
    bars = sim["bar_series_4h"]
    trades = sim["trades"]
    for yr in ("2023", "2024", "2025"):
        yr_bars = [b for b in bars if b["date_utc"].startswith(yr)]
        yr_trades = [t for t in trades if t["exit_utc"].startswith(yr)]
        if not yr_bars:
            continue
        eq_s = yr_bars[0]["mtm_equity"] - yr_bars[0]["bar_mtm_pnl"]
        eq_e = yr_bars[-1]["mtm_equity"]
        mtm_ret = ((eq_e / eq_s) - 1.0) * 100.0 if eq_s > 0 else 0.0
        dd_mtm, _, _ = _max_dd_and_recovery_from_series([(b["timestamp_ms"], b["mtm_equity"]) for b in yr_bars])
        gp = sum(t["net_pnl_exact"] for t in yr_trades if t["net_pnl_exact"] > 0)
        gl = abs(sum(t["net_pnl_exact"] for t in yr_trades if t["net_pnl_exact"] <= 0))
        pf_y = (gp / gl) if gl > 0 else (99.0 if gp > 0 else 0.0)
        rs = [t["net_r_exact"] for t in yr_trades]
        yearly[yr] = {
            "trades": len(yr_trades),
            "win_pct": round((sum(1 for t in yr_trades if t["net_pnl_exact"] > 0) / len(yr_trades)) * 100.0, 1) if yr_trades else 0.0,
            "mtm_ret_pct": round(mtm_ret, 2),
            "pf": round(pf_y, 2),
            "mtm_max_dd_pct": round(dd_mtm, 2),
            "expectancy_r": round(sum(rs) / len(rs), 3) if rs else 0.0,
            "net_pnl": round(sum(t["net_pnl_exact"] for t in yr_trades), 2),
        }

    # Strictly non-overlapping slice prior to 2025-11-19T12:00Z
    no_bars = [b for b in bars if b["timestamp_ms"] <= HOLDOUT_NON_OVERLAP_END_MS]
    no_trades = [t for t in trades if t["closed_at_ms"] <= HOLDOUT_NON_OVERLAP_END_MS]
    no_eq_e = no_bars[-1]["mtm_equity"] if no_bars else 10000.0
    no_dd, _, _ = _max_dd_and_recovery_from_series([(b["timestamp_ms"], b["mtm_equity"]) for b in no_bars])
    no_gp = sum(t["net_pnl_exact"] for t in no_trades if t["net_pnl_exact"] > 0)
    no_gl = abs(sum(t["net_pnl_exact"] for t in no_trades if t["net_pnl_exact"] <= 0))
    no_days = (HOLDOUT_NON_OVERLAP_END_MS - HOLDOUT_START_MS) / 86_400_000.0
    no_cagr = (((no_eq_e / 10000.0) ** (365.0 / no_days)) - 1.0) * 100.0

    # 10,000x 7d block bootstrap on holdout daily MTM returns (scaling to 365d horizon)
    boot_holdout = run_block_bootstrap(sim["daily_series"], trades, block_lengths_days=(7, 14), n_resamples=10_000, seed=42)

    # Buy & hold benchmarks over holdout
    def _bh(syms: list[str]) -> dict[str, Any]:
        btc_b = [c for c in hold_ds["BTCUSDT"]["perp_4h"] if HOLDOUT_START_MS <= c.close_time_ms <= HOLDOUT_END_MS]
        times = [c.close_time_ms for c in btc_b]
        smap = {s: {c.close_time_ms: c.close for c in hold_ds[s]["perp_4h"]} for s in syms}
        anchors = {}
        for s in syms:
            for t in times:
                if t in smap[s]:
                    anchors[s] = smap[s][t]
                    break
        eq_pts = []
        last_p = dict(anchors)
        for t in times:
            vals = []
            for s in syms:
                if t in smap[s]:
                    last_p[s] = smap[s][t]
                if s in last_p:
                    vals.append(last_p[s] / anchors[s])
            eq_pts.append((t, 10000.0 * (sum(vals) / len(vals))))
        dd, _, _ = _max_dd_and_recovery_from_series(eq_pts)
        net = ((eq_pts[-1][1] / 10000.0) - 1.0) * 100.0
        cagr = (((eq_pts[-1][1] / 10000.0) ** (365.0 / holdout_days)) - 1.0) * 100.0
        return {"net_pct": round(net, 2), "cagr_pct": round(cagr, 2), "max_dd_pct": round(dd, 2)}

    # Also test 3/5 bps slippage & 10/20 bps on holdout? No! Prompt says: "run cta-wick-4h-v3.1 ONCE with zero parameter changes".
    # Strictly only one run of cta-wick-4h-v3.1 on the holdout!
    trial_num = _maybe_log_holdout_registry(sim, manifest, holdout_days)

    return {
        "parity_verified_against_basket_4h": True,
        "logged_trial_number": trial_num,
        "manifest": manifest,
        "summary": compact,
        "c1_full": {k: v for k, v in c1.items() if k != "monthly"},
        "yearly": yearly,
        "non_overlapping_2023_to_2025_11_19": {
            "days": round(no_days, 2),
            "trades": len(no_trades),
            "mtm_net_pct": round(((no_eq_e / 10000.0) - 1.0) * 100.0, 2),
            "cagr_pct": round(no_cagr, 2),
            "pf": round((no_gp / no_gl) if no_gl > 0 else 99.0, 2),
            "mtm_max_dd_pct": round(no_dd, 2),
        },
        "bootstrap_10k_365d_horizon": boot_holdout,
        "benchmarks": {
            "btc_buy_hold": _bh(["BTCUSDT"]),
            "core_7coin_buy_hold": _bh([s for s in UNIVERSE if s != "1000PEPEUSDT"]),
        },
    }


def run_all() -> dict[str, Any]:
    ANALYSIS_DIR.mkdir(parents=True, exist_ok=True)
    datasets, is_start_ms, split_ms, end_ms = load_cached_365d_universe()

    # 1. Exact frozen v3.1 parity & CSV exports
    ref_full = simulate_portfolio(datasets, is_start_ms, end_ms)
    sim_is = run_instrumented_simulation(datasets, is_start_ms, split_ms, SimConfig(), window_label="IS", split_ms=split_ms)
    sim_oos = run_instrumented_simulation(datasets, split_ms, end_ms, SimConfig(), window_label="OOS", split_ms=split_ms)
    sim_full = run_instrumented_simulation(datasets, is_start_ms, end_ms, SimConfig(), window_label="FULL", split_ms=split_ms)

    assert ref_full["trades_count"] == sim_full["trades_count"]
    assert ref_full["ending_equity"] == sim_full["ending_equity"]
    assert ref_full["pf"] == sim_full["pf"]
    assert ref_full["max_dd"] == sim_full["max_dd"]

    export_trade_ledger_csv(sim_full["trades"], ANALYSIS_DIR / "trade_ledger.csv")
    export_daily_series_csv(sim_full["daily_series"], ANALYSIS_DIR / "daily_pnl_series.csv")

    c1 = {
        "IS": compute_c1_metrics(sim_is, is_start_ms, split_ms),
        "OOS": compute_c1_metrics(sim_oos, split_ms, end_ms),
        "FULL": compute_c1_metrics(sim_full, is_start_ms, end_ms),
    }

    # 2. 10,000x Bootstrap (Daily MTM 7d/14d/28d + Weekly trade cluster w/ Max DD)
    c2 = run_block_bootstrap(sim_full["daily_series"], sim_full["trades"], block_lengths_days=(7, 14, 28), n_resamples=10_000, seed=42)
    c2["weekly_trade_cluster_52w_with_dd"] = run_weekly_trade_cluster_dd_bootstrap(
        sim_full["daily_series"], sim_full["trades"], n_resamples=10_000, target_weeks=52, seed=42
    )

    c3 = compute_c3_concentration(sim_full, split_ms)
    c4_dsr = compute_dsr(sim_full["daily_series"], trial_counts=(15, 20, 30))
    c4_wf_pbo = compute_cscv_pbo_and_rolling_wf(datasets, is_start_ms, end_ms, sim_full)
    c5 = compute_c5_baselines(datasets, is_start_ms, split_ms, end_ms, sim_full, sim_is, sim_oos)
    a03 = compute_a03_diagnostics(datasets, is_start_ms, split_ms, end_ms)
    a03_clean = {k: {sk: sv for sk, sv in v.items() if sk != "_raw_full"} for k, v in a03.items()}

    # 3. Leave-One-Coin-Out Jackknife
    jackknife = run_leave_one_coin_out(datasets, is_start_ms, split_ms, end_ms, sim_full["net_pct"])

    # 4. Sleeve Attribution (D1)
    sleeves = run_sleeve_attribution(datasets, is_start_ms, split_ms, end_ms)

    # 5. Gate Ablation & Parameter Stability (D2-D4)
    gates_and_stab = run_gate_ablation_and_stability(datasets, is_start_ms, split_ms, end_ms)

    # 6. Universe-Selection Bias (AVAX/DOGE/HYPE substitutes)
    universe_bias = run_universe_selection_bias(datasets, is_start_ms, split_ms, end_ms)

    # 7. Execution Realism: Latency (E1), Slippage Sweep & Breakeven (E2), Intrabar/Stop Semantics (E4/E5)
    latency = run_latency_audit(datasets, is_start_ms, split_ms, end_ms)
    slippage = run_slippage_sweep_and_breakeven(datasets, is_start_ms, split_ms, end_ms)
    intrabar_e5 = run_intrabar_and_stop_trigger_audit(datasets, is_start_ms, split_ms, end_ms, sim_full)

    # 8. Risk & Portfolio Heat Audit (F1-F5)
    risk_f = run_portfolio_heat_and_risk_audit(datasets, is_start_ms, split_ms, end_ms, sim_full)

    # 9. Untouched Multi-Year Holdout (2023-01-01 to 2025-11-30) - SINGLE SHOT
    holdout = run_untouched_holdout()

    results = {
        "generated_at_utc": datetime.now(tz=timezone.utc).isoformat(),
        "parity_verified_365d": True,
        "window_365d": {
            "is_start_utc": datetime.fromtimestamp(is_start_ms / 1000, tz=timezone.utc).isoformat(),
            "split_utc": datetime.fromtimestamp(split_ms / 1000, tz=timezone.utc).isoformat(),
            "end_utc": datetime.fromtimestamp(end_ms / 1000, tz=timezone.utc).isoformat(),
            "is_days": c1["IS"]["window_days"],
            "oos_days": c1["OOS"]["window_days"],
            "full_days": c1["FULL"]["window_days"],
        },
        "c1": c1,
        "c2": c2,
        "c3": c3,
        "c4": {"dsr": c4_dsr, **c4_wf_pbo},
        "c5": c5,
        "a03": a03_clean,
        "jackknife": jackknife,
        "sleeves": sleeves,
        "gates_and_stability": gates_and_stab,
        "universe_selection_bias": universe_bias,
        "latency_e1": latency,
        "slippage_e2": slippage,
        "intrabar_e4_e5": intrabar_e5,
        "risk_f": risk_f,
        "holdout_2023_2025": holdout,
    }
    (ANALYSIS_DIR / "stress_suite_results.json").write_text(json.dumps(results, indent=2), encoding="utf-8")

    from analysis.report_builder import build_markdown_report
    report_md = build_markdown_report(results)
    (ANALYSIS_DIR / "REPORT.md").write_text(report_md, encoding="utf-8")
    return results


if __name__ == "__main__":
    res = run_all()
    print("STRESS SUITE COMPLETE:")
    print("  365d Full:", res["c1"]["FULL"]["net_return_pct"], "% PF:", res["c1"]["FULL"]["trade_stats"]["pf"], "MTM DD:", res["c1"]["FULL"]["max_dd_mtm_pct"], "%")
    print("  Holdout 2023-2025 (Trial #", res["holdout_2023_2025"]["logged_trial_number"], "):", res["holdout_2023_2025"]["summary"]["net_pct"], "% CAGR:", res["holdout_2023_2025"]["summary"]["cagr_pct"], "% PF:", res["holdout_2023_2025"]["summary"]["pf"], "MTM DD:", res["holdout_2023_2025"]["summary"]["dd_mtm"], "%")
    print("  Breakeven bps:", res["slippage_e2"]["breakeven_bps"])
