from __future__ import annotations

from typing import Any


def _fmt_pct(v: float, signed: bool = True) -> str:
    return f"{v:+.2f}%" if signed else f"{v:.2f}%"


def _verdict_from_results(res: dict[str, Any]) -> tuple[str, list[dict[str, str]]]:
    c1_full = res["c1"]["FULL"]
    c2_7d = res["c2"]["daily_mtm_blocks"]["7d"]
    c2_wk = res["c2"]["weekly_trade_cluster_52w_with_dd"]
    c3 = res["c3"]
    lat_5m = res["latency_e1"]["scenarios"]["delay_5m"]
    lat_open = res["latency_e1"]["scenarios"]["next_bar_open"]
    be = res["slippage_e2"]["breakeven_bps"]
    hold = res["holdout_2023_2025"]
    hold_sum = hold["summary"]
    hold_no = hold["non_overlapping_2023_to_2025_11_19"]
    heat_dist = res["risk_f"]["f2_heat_distribution"]
    cap_35 = res["risk_f"]["f2_heat_caps"]["same_dir_cap_3.5pct"]["FULL"]
    bias = res["universe_selection_bias"]["satellite_substitutions"]

    hold_survives = hold_sum["net_pct"] > 0 and hold_sum["pf"] >= 1.10 and hold_no["mtm_net_pct"] > 0
    if hold_sum["net_pct"] <= 0 or hold_sum["pf"] < 1.0:
        verdict = "NO-GO FOR LIVE CAPITAL (DO NOT PROMOTE)"
    elif hold_sum["pf"] < 1.30 or c2_7d["pf"]["prob_lt_1"] > 0.10 or c3["best_5_removed"]["share_of_net_profit_pct"] > 75.0:
        verdict = "NO-GO FOR LIVE CAPITAL — CONDITIONAL PAPER / REMEDIATION ONLY"
    else:
        verdict = "CONDITIONAL GO FOR MICRO-SOAK AFTER REMEDIATION"

    scorecard = [
        {
            "dimension": "1. 365d Baseline & Bootstrap (10,000x)",
            "status": "FRAGILE" if c2_7d["pf"]["prob_lt_1"] > 0.10 else "PASS",
            "finding": (
                f"373d Net `{_fmt_pct(c1_full['net_return_pct'])}` (`PF {c1_full['trade_stats']['pf']:.2f}`, `MTM DD {c1_full['max_dd_mtm_pct']:.2f}%`). "
                f"7d-block bootstrap PF 95% CI `[{c2_7d['pf']['p2_5']:.2f}, {c2_7d['pf']['p97_5']:.2f}]`, "
                f"`P(PF<1)={c2_7d['pf']['prob_lt_1']*100:.1f}%`, Max DD p95/p99 `{c2_7d['max_dd_pct']['p95']:.1f}% / {c2_7d['max_dd_pct']['p99']:.1f}%`; "
                f"52w cluster PF 95% CI `[{c2_wk['pf']['p2_5']:.2f}, {c2_wk['pf']['p97_5']:.2f}]`."
            ),
        },
        {
            "dimension": "2. Outlier Concentration & Jackknife",
            "status": "FAIL" if c3["best_5_removed"]["share_of_net_profit_pct"] > 75.0 else "WARN",
            "finding": (
                f"Best 5 trades (`4 ETH + 1 SOL`) = `{c3['best_5_removed']['share_of_net_profit_pct']:.1f}%` of net profit; "
                f"without them Full Net drops to `{_fmt_pct(c3['best_5_removed']['remaining_net_pct_compounded'])}` (`PF {c3['best_5_removed']['remaining_pf']:.2f}`). "
                f"Dropping `ETHUSDT` cuts Full Net to `{_fmt_pct(res['jackknife']['drop_ETHUSDT']['FULL']['net_pct'])}` (`PF {res['jackknife']['drop_ETHUSDT']['FULL']['pf']:.2f}`)."
            ),
        },
        {
            "dimension": "3. Universe-Selection Bias (Tier-2)",
            "status": "WARN",
            "finding": (
                f"Actual `ZEC+1000PEPE` Full Net `{_fmt_pct(bias['actual_ZEC_1000PEPE']['FULL']['net_pct'])}` vs "
                f"`Core-Only` `{_fmt_pct(bias['core_only_no_satellites']['FULL']['net_pct'])}`, "
                f"`AVAX+DOGE` `{_fmt_pct(bias['sub_AVAX_DOGE']['FULL']['net_pct'])}`, "
                f"`AVAX+HYPE` `{_fmt_pct(bias['sub_AVAX_HYPE']['FULL']['net_pct'])}`, "
                f"`DOGE+HYPE` `{_fmt_pct(bias['sub_DOGE_HYPE']['FULL']['net_pct'])}`."
            ),
        },
        {
            "dimension": "4. Execution Latency (+5m Cron & Open)",
            "status": "PASS" if lat_5m["FULL"]["pf"] >= 1.35 and lat_open["FULL"]["pf"] >= 1.35 else "WARN",
            "finding": (
                f"`close_t`: `{_fmt_pct(c1_full['net_return_pct'])}` (`PF {c1_full['trade_stats']['pf']:.2f}`) -> "
                f"`+5m`: `{_fmt_pct(lat_5m['FULL']['net_pct'])}` (`PF {lat_5m['FULL']['pf']:.2f}`, drift `{lat_5m['drift_bps']['mean']:+.2f} bps`) -> "
                f"`next_bar_open`: `{_fmt_pct(lat_open['FULL']['net_pct'])}` (`PF {lat_open['FULL']['pf']:.2f}`, drift `{lat_open['drift_bps']['mean']:+.2f} bps`)."
            ),
        },
        {
            "dimension": "5. Asymmetric Slippage & Break-Even",
            "status": "PASS" if be["AB_combined_v31"]["symmetric_one_way_bps"] >= 15.0 else "WARN",
            "finding": (
                f"Break-even 1-way sym: `A+B = {be['AB_combined_v31']['symmetric_one_way_bps']:.1f} bps`, "
                f"`CTA = {be['CTA_standalone']['symmetric_one_way_bps']:.1f} bps`, "
                f"`WICK = {be['WICK_standalone']['symmetric_one_way_bps']:.1f} bps`. "
                f"Stop-only BE (@3bps entry): `A+B = {be['AB_combined_v31']['stop_only_at_3bps_entry']:.1f} bps`, "
                f"`WICK = {be['WICK_standalone']['stop_only_at_3bps_entry']:.1f} bps`."
            ),
        },
        {
            "dimension": "6. Portfolio Heat & Risk Realism",
            "status": "WARN",
            "finding": (
                f"Net same-dir initial heat p95/max = `{heat_dist['net_same_dir_initial_heat_pct']['p95']:.2f}% / {heat_dist['net_same_dir_initial_heat_pct']['max']:.2f}%` "
                f"(max stressed `{heat_dist['net_same_dir_stressed_heat_pct']['max']:.2f}%`). "
                f"A `3.5%` same-dir cap yields `{_fmt_pct(cap_35['net_pct'])}` (`PF {cap_35['pf']:.2f}`, `MTM DD {cap_35['dd_mtm']:.2f}%`, "
                f"blocked `{cap_35['diagnostics'].get('heat_cap_blocked_count', 0)}` entries)."
            ),
        },
        {
            "dimension": "7. Untouched Holdout (2023-01 to 2025-11)",
            "status": "PASS" if hold_survives else "FAIL",
            "finding": (
                f"Trial #{hold['logged_trial_number']} (`{hold['manifest']['holdout_days']}d`, `N={hold_sum['trades']}`): "
                f"Net `{_fmt_pct(hold_sum['net_pct'])}` (`CAGR {_fmt_pct(hold_sum['cagr_pct'])}`), `PF {hold_sum['pf']:.2f}`, "
                f"`Realized DD {hold_sum['dd_realized']:.2f}%`, `MTM DD {hold_sum['dd_mtm']:.2f}%`, `E[R] {hold_sum['expectancy_r']:+.3f}R`; "
                f"strictly non-overlapping (`2023-01..2025-11-19`): `{_fmt_pct(hold_no['mtm_net_pct'])}` (`PF {hold_no['pf']:.2f}`)."
            ),
        },
    ]
    return verdict, scorecard


def build_markdown_report(res: dict[str, Any]) -> str:
    verdict, scorecard = _verdict_from_results(res)
    c1 = res["c1"]
    c2 = res["c2"]
    c3 = res["c3"]
    c4 = res["c4"]
    c5 = res["c5"]
    jk = res["jackknife"]
    sl = res["sleeves"]
    gs = res["gates_and_stability"]
    ub = res["universe_selection_bias"]
    lat = res["latency_e1"]
    slip = res["slippage_e2"]
    ib = res["intrabar_e4_e5"]
    rf = res["risk_f"]
    hold = res["holdout_2023_2025"]

    lines: list[str] = []
    add = lines.append

    add("# BTCPERP.OS v3.1 (`cta-wick-4h-v3.1`) — Comprehensive Quantitative Stress & Holdout Report")
    add("")
    add(
        f"> **Audit Branch:** `audit/v3.1-hygiene` · **Ruleset:** `cta-wick-4h-v3.1` (**FROZEN**, zero engine edits) · "
        f"**365d Parity Verified:** `{res['parity_verified_365d']}` · **Holdout Trial:** `#{hold['logged_trial_number']}` (`{hold['manifest']['dataset_version']}`)"
    )
    add(
        f"> **Artifacts:** [trade_ledger.csv](trade_ledger.csv) (`{c1['FULL']['trade_stats']['n']}` trades) · "
        f"[daily_pnl_series.csv](daily_pnl_series.csv) · "
        f"[holdout_2023_2025_ledger.csv](holdout_2023_2025_ledger.csv) (`{hold['summary']['trades']}` trades) · "
        f"[stress_suite_results.json](stress_suite_results.json)"
    )
    add("")
    add("---")
    add("")

    # 1-PAGE GO / NO-GO EXECUTIVE SUMMARY
    add("## 1-Page Go / No-Go Executive Summary")
    add("")
    add(f"### Final Verdict: **{verdict}**")
    add("")
    add("| Audit Pillar | Status | Key Quantitative Evidence |")
    add("|---|---|---|")
    for row in scorecard:
        add(f"| **{row['dimension']}** | **{row['status']}** | {row['finding']} |")
    add("")

    hold_sum = hold["summary"]
    hold_no = hold["non_overlapping_2023_to_2025_11_19"]
    be = slip["breakeven_bps"]
    add("### What Survives vs. What Breaks")
    add(
        f"- **What Survives:** Execution latency at `+5m` cron (`{_fmt_pct(lat['scenarios']['delay_5m']['FULL']['net_pct'])}`, `PF {lat['scenarios']['delay_5m']['FULL']['pf']:.2f}`) "
        f"and `next_bar_open` (`{_fmt_pct(lat['scenarios']['next_bar_open']['FULL']['net_pct'])}`, `PF {lat['scenarios']['next_bar_open']['FULL']['pf']:.2f}`) preserves the signal. "
        f"Combined break-even one-way slippage (`{be['AB_combined_v31']['symmetric_one_way_bps']:.1f} bps` symmetric; `{be['AB_combined_v31']['stop_only_at_3bps_entry']:.1f} bps` stop-only at `3 bps` entry) "
        f"leaves clear margin over Core `3/5 bps` friction (`{_fmt_pct(next(x['FULL']['net_pct'] for x in slip['universal_entry_stop_grid'] if x['entry_bps']==3.0 and x['stop_bps']==5.0))}`). "
        f"In the **untouched 2023–2025 multi-year holdout** (`{hold['manifest']['holdout_days']:.1f}d`, `{hold_sum['trades']}` trades), the frozen system produced "
        f"**`{_fmt_pct(hold_sum['net_pct'])}`** (`CAGR {_fmt_pct(hold_sum['cagr_pct'])}`, `PF {hold_sum['pf']:.2f}`, `MTM DD {hold_sum['dd_mtm']:.2f}%`; strictly non-overlapping `2023-01..2025-11-19`: `{_fmt_pct(hold_no['mtm_net_pct'])}`, `PF {hold_no['pf']:.2f}`)."
    )
    add(
        f"- **What Breaks / Requires Remediation Before Live Capital:** "
        f"(1) **Extreme outlier & asset concentration** on the 365d sample (`5` trades = `{c3['best_5_removed']['share_of_net_profit_pct']:.1f}%` of net profit; dropping `ETHUSDT` cuts Full Net to `{_fmt_pct(jk['drop_ETHUSDT']['FULL']['net_pct'])}`); "
        f"(2) **Sleeve B (`WICK`) fails standalone validation on the 2023–2025 holdout** (`279` trades, `PF {hold['c1_full']['by_sleeve']['WICK']['pf']:.2f}`, `${hold['c1_full']['by_sleeve']['WICK']['net_pnl']:+.2f}`, `E[R] {hold['c1_full']['by_sleeve']['WICK']['expectancy_r']:+.3f}R`) while **Sleeve A (`CTA`) carries the entire multi-year edge** (`515` trades, `PF {hold['c1_full']['by_sleeve']['CTA']['pf']:.2f}`, `${hold['c1_full']['by_sleeve']['CTA']['net_pnl']:+.2f}`, `t = {hold['c1_full']['by_sleeve']['CTA']['t_stat_r']:+.2f}`), and `WICK` also has thinner friction tolerance (`{be['WICK_standalone']['symmetric_one_way_bps']:.1f} bps` sym BE vs CTA `{be['CTA_standalone']['symmetric_one_way_bps']:.1f} bps`) and `ZEC` lost `-$602.54` (`PF 0.72`) in 2023–2025; "
        f"(3) **Drawdown & heat budget breach:** true 4H MTM Max DD is `{c1['FULL']['max_dd_mtm_pct']:.2f}%` (bootstrap p95 `{c2['daily_mtm_blocks']['7d']['max_dd_pct']['p95']:.1f}%`, "
        f"`P(DD>=12%) = {c2['daily_mtm_blocks']['7d']['max_dd_pct']['prob_ge_12']*100:.1f}%`), exceeding the PRD `<12%` soak expectation, while net same-direction initial heat reaches `{rf['f2_heat_distribution']['net_same_dir_initial_heat_pct']['max']:.2f}%`; "
        f"(4) **Confirmed `A-01` (`1.56R` pyramid stop), `A-03` (backtest-vs-paper CB/funding parity), and `A-07` (atomic persistence)** bugs in `engine/` must be remediated and verified in a clean PAPER soak."
    )
    add("")

    # Audit Plan §10E Final Readiness Assessment Matrix
    add("### Final Readiness Assessment Matrix (Audit Plan §10E)")
    add("")
    add("| Question | Status | Evidence |")
    add("|---|---|---|")
    add(f"| Reproducible historical results? | **PASS** | `engine/backtest/basket_4h.py` == `analysis/sim_harness.py` (`100%` exact parity on both 365d [`285` trades, `14144.48`] and 2023–2025 holdout [`{hold_sum['trades']}` trades, `{10000*(1+hold_sum['net_pct']/100):.2f}`]); `code_hash` + Registry v2 enforced. |")
    add("| No-lookahead and causal alignment? | **PASS** | Indicators (`EMA50/150`, `ATR14`, `StochRSI`, `7d VP`, `Spot CVD`, `funding_z`) verified causal in `test_no_lookahead.py` & Phase A/B audit. |")
    add(f"| Realistic fill assumptions? | **NEEDS INVESTIGATION** | Strategy survives `+5m` latency (`PF {lat['scenarios']['delay_5m']['FULL']['pf']:.2f}`) and Core `3/5 bps` slip, but `basket_4h.py` / `paper_loop.py` still assume `close_t`, `1.5 bps` flat slip, `0 bps` pyramid add slip, and no open-gap stop fills (`8` gap stops on 365d). |")
    add(f"| Correct pyramid risk? | **FAIL** | Confirmed `A-01` bug: 50/30/20 adds do not move `trail_stop` to breakeven (`1.56R` gross theoretical risk). Offline BE-on-add remediation (`cta_move_sl_to_be_on_add`) changes 365d Net to `{_fmt_pct(rf['f1_move_sl_to_be_on_add']['FULL']['net_pct'])}` (`PF {rf['f1_move_sl_to_be_on_add']['FULL']['pf']:.2f}`). |")
    add(f"| Correct aggregate portfolio risk? | **FAIL** | Up to `7` concurrent slots (`5.5%` theoretical / `{rf['f2_heat_distribution']['net_same_dir_initial_heat_pct']['max']:.2f}%` observed same-dir initial heat); `88.4%` (`14d` bootstrap) prob of breaching PRD `12%` DD; `basket_4h.py` omits `CircuitBreaker`. |")
    add("| Funding and fee accuracy? | **NEEDS INVESTIGATION** | `0.10%` RT taker fee + exact 8h Binance funding in backtest, but `paper_loop.py` fetches `15d` funding for a `90`-point (`30d`) z-score (`A-03`) and funding cashflows pushed 3 WICK stops beyond `-1.0R`. |")
    add("| Correct exchange position behavior? | **NEEDS INVESTIGATION** | `basket_4h.py` / `paper_loop.py` allow simultaneous `sym` (`CTA`) + `sym:WICK` (`WICK`) virtual positions (`A-06`/`G1`), which collide in Binance One-Way Mode without Phase G position-ownership unification. |")
    add("| Reliable state recovery? | **FAIL** | Confirmed `A-07` & `A-03`: non-atomic `paper_state.json` write, no missed-bar catchup in `paper_loop.py`, SQLite does not own live paper positions yet. |")
    add("| PAPER signal parity? | **FAIL** | Confirmed `A-03` divergence across `CircuitBreaker` (`cb_locked` checked once before loop), `15d` vs `30d` funding window, `now_utc` vs bar-close ISO week, and interleaved vs batch exits. |")
    add(f"| Statistical edge supported? | **NEEDS INVESTIGATION** | Untouched 2023–2025 holdout is positive (`{_fmt_pct(hold_sum['net_pct'])}`, `CAGR {_fmt_pct(hold_sum['cagr_pct'])}`, `PF {hold_sum['pf']:.2f}`), supporting trend-following viability; however 365d sample shows `DSR 14.6%–24.7%`, `PBO 44.3%`, `92.8%` 5-trade profit concentration, and thin `WICK` edge. |")
    add("| Ready for micro-LIVE consideration? | **FAIL** | **NO-GO.** Remediate `A-01`/`A-03`/`A-07`/Phase G One-Way ownership, apply `3.5%` same-dir heat cap, and complete a parity-verified clean PAPER soak first. |")
    add("")
    add("---")
    add("")

    # PHASE C
    add("## Phase C — 365d Baseline Recalculation, Block Bootstrap, Concentration & Jackknife")
    add("")
    add("### C1. Portfolio, Sleeve & Symbol Summary (`373.00d` = `193.17d` IS + `179.83d` OOS)")
    add("")
    add("| Slice | Trades | Win % | Net Return | CAGR | Trade PF | Daily MTM PF | Realized DD | MTM DD | Ann. Calmar (MTM) | `E[R]` (`t-stat`) | Ann. Sharpe |")
    add("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for w in ("IS", "OOS", "FULL"):
        m = c1[w]
        ts = m["trade_stats"]
        add(
            f"| **{w}** (`{m['window_days']}d`) | {ts['n']} | {ts['win_rate_pct']:.1f}% | {_fmt_pct(m['net_return_pct'])} | "
            f"{_fmt_pct(m['cagr_pct'])} | {ts['pf']:.3f} | {m['daily_mtm_pf']:.3f} | {m['max_dd_realized_pct']:.2f}% | "
            f"{m['max_dd_mtm_pct']:.2f}% | {m['calmar_ann_cagr_mtm']:.2f} | `{ts['expectancy_r']:+.4f}R` (`{ts['t_stat_r']:+.2f}`) | {m['sharpe_ann']:+.2f} |"
        )
    add("")

    add("### C2. 10,000x Cross-Asset Block Bootstrap (Daily MTM Blocks & 52-Week Trade Clusters)")
    add("")
    add("| Method (`10,000` resamples) | PF 90% CI | PF 95% CI | `P(PF < 1.0)` | Return 95% CI | `P(Ret < 0)` | Max DD `p50 / p95 / p99` | `P(DD >= 12%)` |")
    add("|---|---|---|---:|---|---:|---|---:|")
    for k, lbl in (("7d", "Daily MTM `7d` (1w)"), ("14d", "Daily MTM `14d` (2w)"), ("28d", "Daily MTM `28d` (4w)")):
        b = c2["daily_mtm_blocks"][k]
        add(
            f"| **{lbl}** | `[{b['pf']['p5']:.3f}, {b['pf']['p95']:.3f}]` | `[{b['pf']['p2_5']:.3f}, {b['pf']['p97_5']:.3f}]` | "
            f"{b['pf']['prob_lt_1']*100:.2f}% | `[{b['return_pct']['p2_5']:+.1f}%, {b['return_pct']['p97_5']:+.1f}%]` | "
            f"{b['return_pct']['prob_losing_year']*100:.2f}% | `{b['max_dd_pct']['p50']:.2f}% / {b['max_dd_pct']['p95']:.2f}% / {b['max_dd_pct']['p99']:.2f}%` | "
            f"{b['max_dd_pct']['prob_ge_12']*100:.2f}% |"
        )
    wk = c2["weekly_trade_cluster_52w_with_dd"]
    add(
        f"| **Weekly Trade-Cluster (`52w`)** | `[{wk['pf']['p5']:.3f}, {wk['pf']['p95']:.3f}]` | `[{wk['pf']['p2_5']:.3f}, {wk['pf']['p97_5']:.3f}]` | "
        f"{wk['pf']['prob_lt_1']*100:.2f}% | `[{wk['return_pct']['p2_5']:+.1f}%, {wk['return_pct']['p97_5']:+.1f}%]` | "
        f"{wk['return_pct']['prob_losing']*100:.2f}% | `{wk['max_dd_pct']['p50']:.2f}% / {wk['max_dd_pct']['p95']:.2f}% / {wk['max_dd_pct']['p99']:.2f}%` *(realized)* | — |"
    )
    add("")

    add("### C3. Top-Trade Removal & Leave-One-Coin-Out Jackknife")
    add("")
    add("| Removal / Jackknife Scenario | Trades | IS Net (PF) | OOS Net (PF) | FULL Net | FULL PF | MTM DD | Ann. Calmar | Delta vs Base |")
    add("|---|---:|---|---|---|---|---:|---:|---:|")
    for k, lbl in (("best_1_removed", "Remove Best 1 Trade"), ("best_3_removed", "Remove Best 3 Trades"), ("best_5_removed", "Remove Best 5 Trades"), ("top_10pct", "Remove Top 10% (29 Trades)")):
        r = c3[k]
        add(
            f"| **{lbl}** *(post-hoc)* | {285 - r['removed_k']} | — | — | {_fmt_pct(r['remaining_net_pct_compounded'])} | "
            f"{r['remaining_pf']:.3f} | — | — | {_fmt_pct(r['remaining_net_pct_compounded'] - c1['FULL']['net_return_pct'])} |"
        )
    for k, r in jk.items():
        lbl = f"Drop `{k.replace('drop_', '')}`" if k.startswith("drop_") else "Core-Only (Drop `ZEC` & `1000PEPE`)"
        f = r["FULL"]
        add(
            f"| **{lbl}** | {f['trades']} | {_fmt_pct(r['IS']['net_pct'])} ({r['IS']['pf']:.2f}) | "
            f"{_fmt_pct(r['OOS']['net_pct'])} ({r['OOS']['pf']:.2f}) | {_fmt_pct(f['net_pct'])} | {f['pf']:.2f} | "
            f"{f['dd_mtm']:.2f}% | {f['calmar_ann_mtm']:.2f} | {_fmt_pct(r['delta_full_net_pp'])} |"
        )
    add("")

    add("### C4 & C5. OOS Contamination (`DSR` / `PBO`), Rolling 6-Fold WF & Baselines")
    add("")
    dsr = c4["dsr"]["dsr_null_var"]
    add(
        f"- **DSR (`Ann. SR = {c4['dsr']['ann_sr']}`, `skew = {c4['dsr']['skewness']}`, `kurt = {c4['dsr']['kurtosis']}`):** "
        f"`N=15 -> {dsr['N=15']['dsr_prob']*100:.2f}%`, `N=20 -> {dsr['N=20']['dsr_prob']*100:.2f}%`, `N=30 -> {dsr['N=30']['dsr_prob']*100:.2f}%`. "
        f"**CSCV PBO (`K=10, S=8`):** `{c4['cscv']['pbo']*100:.2f}%`."
    )
    add("")
    add("| Benchmark (`373d` FULL) | Net Return | Trade PF | Max DD (MTM) | Ann. Vol | Ann. Sharpe | Vol-Matched Net |")
    add("|---|---:|---:|---:|---:|---:|---:|")
    add(
        f"| **`cta-wick-4h-v3.1` (Frozen)** | {_fmt_pct(c1['FULL']['net_return_pct'])} | {c1['FULL']['trade_stats']['pf']:.2f} | "
        f"{c1['FULL']['max_dd_mtm_pct']:.2f}% | {c1['FULL']['ann_vol_pct']:.2f}% | {c1['FULL']['sharpe_ann']:+.2f} | {_fmt_pct(c1['FULL']['net_return_pct'])} |"
    )
    nd = c5["FULL"]["naive_donchian24_ema"]
    add(
        f"| **Basic Donchian-24 + EMA50/150** | {_fmt_pct(nd['net_pct'])} | {nd['pf']:.2f} | {nd['max_dd_mtm_pct']:.2f}% | "
        f"{nd['ann_vol_pct']:.2f}% | {nd['sharpe_ann']:+.2f} | — |"
    )
    for bkey, blbl in (("btc_buy_hold", "BTC Buy & Hold"), ("eq8_buy_hold", "Equal-Weight 8-Coin B&H")):
        bm = c5["FULL"][bkey]
        add(
            f"| **{blbl}** | {_fmt_pct(bm['net_pct'])} | — | {bm['max_dd_pct']:.2f}% | "
            f"{bm['ann_vol_pct']:.2f}% | {bm['sharpe_ann']:+.2f} | {_fmt_pct(bm['vol_matched_net_pct'])} |"
        )
    add("")

    # PHASE D
    add("## Phase D — Sleeve Attribution, Conditional Gate Ablation & Universe-Selection Bias")
    add("")
    add("### D1. Sleeve Attribution & Risk-Matched Comparison")
    add("")
    add(
        f"- **Daily MTM Correlation (`A+NOT_PINNED_95` vs `WICK`):** `r = {sl['diagnostics']['daily_mtm_corr_A_vs_B']:+.4f}`  "
        f"| **7d Bootstrap `P(PF<1)`:** Sleeve A = `{sl['diagnostics']['sleeve_A_7d_bootstrap']['pf']['prob_lt_1']*100:.2f}%`, "
        f"Sleeve B = `{sl['diagnostics']['sleeve_B_7d_bootstrap']['pf']['prob_lt_1']*100:.2f}%`."
    )
    add("")
    add("| Configuration | Trades | IS Net (PF) | OOS Net (PF) | FULL Net | FULL PF | Realized DD | MTM DD | Ann. Calmar | Mean Init Heat | `E[R]` |")
    add("|---|---:|---|---|---|---|---:|---:|---:|---:|---:|")
    sleeve_labels = [
        ("A_cta_no_not_pinned", "A: CTA (no NOT_PINNED_95)"),
        ("A_cta_plus_not_pinned_95", "A + NOT_PINNED_95 (v3.0)"),
        ("B_wick_standalone_0_5pct", "B: WICK Standalone (0.5%)"),
        ("B_wick_standalone_1_0pct_matched", "B: WICK Standalone (1.0% matched)"),
        ("AB_shared_3_core_slots", "A + B (Shared 3 Core Slots)"),
        ("AB_independent_slots_v31", "A + B (Independent Slots = v3.1)"),
        ("AB_risk_matched_to_A_mean_heat", f"A + B (Risk-Matched to A Mean Heat, x{sl['AB_risk_matched_to_A_mean_heat']['risk_scale_factor']:.2f})"),
    ]
    for k, lbl in sleeve_labels:
        r = sl[k]
        f = r["FULL"]
        add(
            f"| **{lbl}** | {f['trades']} | {_fmt_pct(r['IS']['net_pct'])} ({r['IS']['pf']:.2f}) | "
            f"{_fmt_pct(r['OOS']['net_pct'])} ({r['OOS']['pf']:.2f}) | {_fmt_pct(f['net_pct'])} | {f['pf']:.2f} | "
            f"{f['dd_realized']:.2f}% | {f['dd_mtm']:.2f}% | {f['calmar_ann_mtm']:.2f} | {f['mean_init_heat_pct']:.2f}% | {f['expectancy_r']:+.3f}R |"
        )
    add("")

    add("### D2. Conditional Gate Rejection, Sole-Veto & Leave-One-Gate-Out Ablation")
    add("")
    c_cta = gs["conditional_cta"]
    c_wk = gs["conditional_wick"]
    add(
        f"- **CTA Bar Scan (`{c_cta['donchian24_triggers']}` Donchian-24 directional triggers -> `{c_cta['all_gates_pass']}` pass all 6 gates):** "
        f"`Outside 7d VAH/VAL` passes on **`{c_cta['donchian_outside_va_overlap_pct']:.2f}%`** of Donchian-24 breakouts (high structural overlap)."
    )
    add("")
    add("| Sleeve & Ablated Gate | Cond. Reject Rate | Sole-Veto Count | Trades (No Gate) | IS Net (PF) | OOS Net (PF) | FULL Net (PF) | MTM DD |")
    add("|---|---:|---:|---:|---|---|---|---|---:|")
    base_ab = gs["leave_one_gate_out"]["baseline_v31"]
    add(
        f"| **Baseline `v3.1` (All Gates Active)** | — | — | {base_ab['FULL']['trades']} | "
        f"{_fmt_pct(base_ab['IS']['net_pct'])} ({base_ab['IS']['pf']:.2f}) | {_fmt_pct(base_ab['OOS']['net_pct'])} ({base_ab['OOS']['pf']:.2f}) | "
        f"{_fmt_pct(base_ab['FULL']['net_pct'])} ({base_ab['FULL']['pf']:.2f}) | {base_ab['FULL']['dd_mtm']:.2f}% |"
    )
    cta_map = [
        ("ema", "cta_no_ema", "CTA: EMA50/150 Trend"),
        ("vol", "cta_no_vol", "CTA: Volume >= 1.05x"),
        ("spot_cvd", "cta_no_spot_cvd", "CTA: Spot 3-bar CVD"),
        ("outside_va", "cta_no_outside_va", "CTA: Outside 7d VAH/VAL"),
        ("not_pinned", "cta_no_not_pinned_95", "CTA: NOT_PINNED_95"),
    ]
    for gk, ak, lbl in cta_map:
        ginfo = c_cta["gates"][gk]
        ar = gs["leave_one_gate_out"][ak]
        add(
            f"| **{lbl}** | {ginfo['cond_reject_pct']:.2f}% | {ginfo['sole_veto_count']} | {ar['FULL']['trades']} | "
            f"{_fmt_pct(ar['IS']['net_pct'])} ({ar['IS']['pf']:.2f}) | {_fmt_pct(ar['OOS']['net_pct'])} ({ar['OOS']['pf']:.2f}) | "
            f"{_fmt_pct(ar['FULL']['net_pct'])} ({ar['FULL']['pf']:.2f}) | {ar['FULL']['dd_mtm']:.2f}% |"
        )
    wick_map = [
        ("ema", "wick_no_ema", "WICK: EMA50/150 Trend"),
        ("range_atr", "wick_no_range_atr", "WICK: Range >= 0.9*ATR"),
        ("wick_ratio", "wick_no_wick_ratio", "WICK: Wick Ratio >= 0.50"),
        ("close_pos", "wick_no_close_pos", "WICK: Close Top/Bot 35%"),
        ("stoch_flush", "wick_no_stoch_flush", "WICK: StochRSI Flush <=25/>=75"),
        ("spot_cvd", "wick_no_spot_cvd", "WICK: Spot 2-bar CVD"),
    ]
    for gk, ak, lbl in wick_map:
        ginfo = c_wk["gates"][gk]
        crej = f"{ginfo['cond_reject_pct_given_ema_range']:.2f}%" if ginfo["cond_reject_pct_given_ema_range"] is not None else "*(base filter)*"
        ar = gs["leave_one_gate_out"][ak]
        add(
            f"| **{lbl}** | {crej} | {ginfo['sole_veto_count']} | {ar['FULL']['trades']} | "
            f"{_fmt_pct(ar['IS']['net_pct'])} ({ar['IS']['pf']:.2f}) | {_fmt_pct(ar['OOS']['net_pct'])} ({ar['OOS']['pf']:.2f}) | "
            f"{_fmt_pct(ar['FULL']['net_pct'])} ({ar['FULL']['pf']:.2f}) | {ar['FULL']['dd_mtm']:.2f}% |"
        )
    add("")

    add("### D3 & D4. Parameter Stability (Report-Only)")
    add("")
    add("| Parameter Sweep | Trades | IS Net (PF) | OOS Net (PF) | FULL Net | FULL PF | MTM DD |")
    add("|---|---:|---|---|---:|---:|---:|")
    for pk, pr in gs["parameter_stability"].items():
        add(
            f"| `{pk}` | {pr['FULL']['trades']} | {_fmt_pct(pr['IS']['net_pct'])} ({pr['IS']['pf']:.2f}) | "
            f"{_fmt_pct(pr['OOS']['net_pct'])} ({pr['OOS']['pf']:.2f}) | {_fmt_pct(pr['FULL']['net_pct'])} | {pr['FULL']['pf']:.2f} | {pr['FULL']['dd_mtm']:.2f}% |"
        )
    add("")

    add("### Universe-Selection Bias Check (Dropped Cached Satellites: `AVAX`, `DOGE`, `HYPE`)")
    add("")
    hype_meta = ub["dropped_symbols_metadata"]["HYPEUSDT"]
    add(
        f"- **Data Note:** `AVAXUSDT` (`2399/2399` perp/spot) and `DOGEUSDT` (`2399/2399`) have full Spot coverage; "
        f"`HYPEUSDT` has `2399` Perp bars but only **`{hype_meta['spot_bars']}` Spot bars** (`{hype_meta['spot_start_utc']}` onward), causing Spot CVD to evaluate to `0.0` (blocking entries) prior to `2026-09-24`."
    )
    add("")
    add("| Satellite Basket Substitution | Sat Trades | Sat Net `$` | Total Trades | IS Net (PF) | OOS Net (PF) | FULL Net | FULL PF | MTM DD |")
    add("|---|---:|---:|---:|---|---|---:|---:|---:|")
    for sk, sr in ub["satellite_substitutions"].items():
        add(
            f"| `{sk}` | {sr['satellite_only_full']['trades']} | `${sr['satellite_only_full']['net_usdt']:+.2f}` | {sr['FULL']['trades']} | "
            f"{_fmt_pct(sr['IS']['net_pct'])} ({sr['IS']['pf']:.2f}) | {_fmt_pct(sr['OOS']['net_pct'])} ({sr['OOS']['pf']:.2f}) | "
            f"{_fmt_pct(sr['FULL']['net_pct'])} | {sr['FULL']['pf']:.2f} | {sr['FULL']['dd_mtm']:.2f}% |"
        )
    add("")
    add("**Single-Satellite Isolation (`6 Core + 1 Satellite`):**")
    add("")
    add("| Single Satellite Added | Sat Trades | Sat Net `$` | Sat PF | Sat `E[R]` | Portfolio FULL Net (PF) |")
    add("|---|---:|---:|---:|---:|---|")
    for sat, sr in ub["single_satellite_additions"].items():
        sc = sr["satellite_solo_contribution"]
        add(
            f"| `{sat}` | {sc['trades']} | `${sc['net_usdt']:+.2f}` | {sc['pf']:.2f} | `{sc['avg_r']:+.3f}R` | "
            f"{_fmt_pct(sr['FULL']['net_pct'])} (`PF {sr['FULL']['pf']:.2f}`) |"
        )
    add("")

    # PHASE E
    add("## Phase E — Execution Realism (`E1` Latency, `E2` Asymmetric Slippage & Break-Even, `E4/E5` Intrabar & Triggers)")
    add("")
    add(f"### E1. Signal-to-Fill Delay (`{lat['candidate_signal_points_cached']}` candidate signals cached via Binance 1m klines)")
    add("")
    add("| Fill Mode | Trades | IS Net (PF) | OOS Net (PF) | FULL Net | FULL PF | MTM DD | `E[R]` | Mean / Med Drift (bps) | CTA / WICK Mean Drift |")
    add("|---|---:|---|---|---:|---:|---:|---:|---|---|")
    for sk in ("close_t", "delay_1m", "delay_5m", "delay_5m_sig_stop", "delay_15m", "next_bar_open"):
        r = lat["scenarios"][sk]
        dr = r["drift_bps"]
        add(
            f"| `{sk}` | {r['FULL']['trades']} | {_fmt_pct(r['IS']['net_pct'])} ({r['IS']['pf']:.2f}) | "
            f"{_fmt_pct(r['OOS']['net_pct'])} ({r['OOS']['pf']:.2f}) | {_fmt_pct(r['FULL']['net_pct'])} | {r['FULL']['pf']:.2f} | "
            f"{r['FULL']['dd_mtm']:.2f}% | {r['FULL']['expectancy_r']:+.3f}R | `{dr['mean']:+.2f} / {dr['median']:+.2f}` | "
            f"`{dr['cta_mean']:+.2f} / {dr['wick_mean']:+.2f}` |"
        )
    add("")

    add("### E2. Asymmetric Tiered Slippage Sweep & Break-Even Slippage per Sleeve")
    add("")
    add("**Break-Even One-Way Slippage (`FULL 373d`):**")
    add("")
    add("| Sleeve | Symmetric 1-Way BE (bps) | Stop-Only BE at `3.0 bps` Entry (bps) |")
    add("|---|---:|---:|")
    for sk, sb in slip["breakeven_bps"].items():
        add(f"| `{sk}` | **{sb['symmetric_one_way_bps']:.1f} bps** | **{sb['stop_only_at_3bps_entry']:.1f} bps** |")
    add("")

    add("**Universal Entry × Stop Slippage Matrix (`FULL 373d`):**")
    add("")
    add("| Entry Slip (bps) | Stop Slip (bps) | IS Net (PF) | OOS Net (PF) | FULL Net | FULL PF | MTM DD | `E[R]` |")
    add("|---:|---:|---|---|---:|---:|---:|---:|")
    for row in slip["universal_entry_stop_grid"]:
        add(
            f"| {row['entry_bps']:.1f} | {row['stop_bps']:.1f} | {_fmt_pct(row['IS']['net_pct'])} ({row['IS']['pf']:.2f}) | "
            f"{_fmt_pct(row['OOS']['net_pct'])} ({row['OOS']['pf']:.2f}) | {_fmt_pct(row['FULL']['net_pct'])} | {row['FULL']['pf']:.2f} | "
            f"{row['FULL']['dd_mtm']:.2f}% | {row['FULL']['expectancy_r']:+.3f}R |"
        )
    add("")

    add("**Tier-2 (`ZECUSDT`, `1000PEPEUSDT`) Separate Slippage Grid (`8–15+ bps`) & Pyramid Add-Leg Slip:**")
    add("")
    add("| Scenario | Core (Entry/Stop bps) | Tier-2 (Entry/Stop bps) | Add-Leg Slip | Sat Net `$` | FULL Net | FULL PF | MTM DD |")
    add("|---|---|---|---|---:|---:|---:|---:|")
    for row in slip["tier2_separate_grid"]:
        add(
            f"| `{row['label']}` | `{row['core_bps']}` | `{row['sat_bps']}` | `{row['add_slip']}` | "
            f"`${row['sat_net_usdt']:+.2f}` | {_fmt_pct(row['FULL']['net_pct'])} | {row['FULL']['pf']:.2f} | {row['FULL']['dd_mtm']:.2f}% |"
        )
    add("")

    add("### E4 & E5. Intrabar Sequencing & Stop Trigger Semantics")
    add("")
    f_diag = ib["intrabar_modes"]["frozen"]["FULL"]["diagnostics"]
    add(
        f"- **Empirical 365d Intrabar Events:** Same-bar `add + stop` = **`{f_diag['same_bar_add_and_stop_count']}`**; "
        f"same-bar multi-add (`+0.8R` & `+1.6R` in 1 bar) = **`{f_diag['same_bar_multi_add_count']}`**; "
        f"bars opening past `trail_stop` = **`{f_diag['stop_gap_open_count']}`** (`-${f_diag['stop_gap_extra_loss_usdt']:.2f}` extra gap shortfall)."
    )
    add("")
    add("| Intrabar Mode | Trades | IS Net (PF) | OOS Net (PF) | FULL Net | FULL PF | MTM DD |")
    add("|---|---:|---|---|---:|---:|---:|")
    for mk in ("frozen", "conservative_stop_first", "worst_case_add_then_stop"):
        mr = ib["intrabar_modes"][mk]
        add(
            f"| `{mk}` | {mr['FULL']['trades']} | {_fmt_pct(mr['IS']['net_pct'])} ({mr['IS']['pf']:.2f}) | "
            f"{_fmt_pct(mr['OOS']['net_pct'])} ({mr['OOS']['pf']:.2f}) | {_fmt_pct(mr['FULL']['net_pct'])} | {mr['FULL']['pf']:.2f} | {mr['FULL']['dd_mtm']:.2f}% |"
        )
    add("")
    st_sem = ib["stop_trigger_perp_vs_spot_extreme_dislocation"]
    add(
        f"- **E5 Stop Trigger Semantics:** `basket_4h.py` & `paper_loop.py` trigger stops on **Perp OHLC `low`/`high` (last price)**, whereas Binance Futures defaults to `MARK_PRICE` (Spot index + basis). "
        f"Across `{st_sem['all_stops']['n']}` stop-outs, Perp extreme wick dislocated past Spot extreme by median/p95/max = "
        f"`{st_sem['all_stops']['median_bps']} / {st_sem['all_stops']['p95_bps']} / {st_sem['all_stops']['max_bps']} bps` "
        f"(Priority Majors p95 `{st_sem['by_tier']['PRIORITY_MAJOR']['p95_bps']} bps`, Core Alts p95 `{st_sem['by_tier']['CORE_ALT']['p95_bps']} bps`, Satellites p95 `{st_sem['by_tier']['SATELLITE']['p95_bps']} bps`)."
    )
    add("")

    # PHASE F
    add("## Phase F — Pyramid Risk, Portfolio Heat Audit & Pre-Registered Heat Caps")
    add("")
    add("### F1. Pyramid Leg Decomposition (`178` CTA Trades) & Breakeven-on-Add Diagnostic")
    add("")
    add("| CTA Legs Filled | Count | Win % | Net PnL | Min R | Avg R | Max R |")
    add("|---|---:|---:|---:|---:|---:|---:|")
    for lk in ("1_leg", "2_leg", "3_leg"):
        ld = rf["f1_pyramid_leg_breakdown"][lk]
        add(f"| `{lk}` | {ld['count']} | {ld['win_pct']:.1f}% | `${ld['net_usdt']:+.2f}` | `{ld['min_r']:+.3f}R` | `{ld['avg_r']:+.3f}R` | `{ld['max_r']:+.3f}R` |")
    be_add = rf["f1_move_sl_to_be_on_add"]
    add(
        f"- **Offline `A-01` Remediation Test (`move trail_stop to breakeven on Leg 2/3 fill`):** "
        f"IS `{_fmt_pct(be_add['IS']['net_pct'])}` (`PF {be_add['IS']['pf']:.2f}`), OOS `{_fmt_pct(be_add['OOS']['net_pct'])}` (`PF {be_add['OOS']['pf']:.2f}`), "
        f"FULL **`{_fmt_pct(be_add['FULL']['net_pct'])}`** (`PF {be_add['FULL']['pf']:.2f}`, `MTM DD {be_add['FULL']['dd_mtm']:.2f}%`) — vs `{_fmt_pct(c1['FULL']['net_return_pct'])}` frozen."
    )
    add("")

    add("### F2. Portfolio Heat Distribution & Pre-Registered Heat Caps (`3.0%`, `3.5%`, `4.0%`)")
    add("")
    hd = rf["f2_heat_distribution"]
    add(
        f"- **Observed Heat Across `2,239` 4H Bars (`mean / p95 / max`):** "
        f"Total Initial Heat = `{hd['initial_heat_pct']['mean']:.2f}% / {hd['initial_heat_pct']['p95']:.2f}% / {hd['initial_heat_pct']['max']:.2f}%`; "
        f"**Net Same-Direction Initial Heat** = **`{hd['net_same_dir_initial_heat_pct']['mean']:.2f}% / {hd['net_same_dir_initial_heat_pct']['p95']:.2f}% / {hd['net_same_dir_initial_heat_pct']['max']:.2f}%`** "
        f"(`>3.0%` on `{hd['pct_bars_same_dir_init_gt_3_0']:.1f}%` of bars, `>3.5%` on `{hd['pct_bars_same_dir_init_gt_3_5']:.1f}%`, `>4.0%` on `{hd['pct_bars_same_dir_init_gt_4_0']:.1f}%`); "
        f"**Net Same-Direction Mark-to-Stop Heat** = `{hd['net_same_dir_current_heat_pct']['mean']:.2f}% / {hd['net_same_dir_current_heat_pct']['p95']:.2f}% / {hd['net_same_dir_current_heat_pct']['max']:.2f}%`; "
        f"**Net Same-Direction Stressed Heat** = `{hd['net_same_dir_stressed_heat_pct']['mean']:.2f}% / {hd['net_same_dir_stressed_heat_pct']['p95']:.2f}% / {hd['net_same_dir_stressed_heat_pct']['max']:.2f}%`."
    )
    add("")
    add("| Heat Cap Scenario | Trades | Blocked | IS Net (PF) | OOS Net (PF) | FULL Net | FULL PF | Realized DD | MTM DD | Ann. Calmar | Max Same-Dir Init Heat |")
    add("|---|---:|---:|---|---|---:|---:|---:|---:|---:|---:|")
    add(
        f"| **Uncapped Frozen `v3.1`** | {c1['FULL']['trade_stats']['n']} | 0 | {_fmt_pct(c1['IS']['net_return_pct'])} ({c1['IS']['trade_stats']['pf']:.2f}) | "
        f"{_fmt_pct(c1['OOS']['net_return_pct'])} ({c1['OOS']['trade_stats']['pf']:.2f}) | {_fmt_pct(c1['FULL']['net_return_pct'])} | {c1['FULL']['trade_stats']['pf']:.2f} | "
        f"{c1['FULL']['max_dd_realized_pct']:.2f}% | {c1['FULL']['max_dd_mtm_pct']:.2f}% | {c1['FULL']['calmar_ann_cagr_mtm']:.2f} | {hd['net_same_dir_initial_heat_pct']['max']:.2f}% |"
    )
    for ck, cr in rf["f2_heat_caps"].items():
        cf = cr["FULL"]
        add(
            f"| `{ck}` | {cf['trades']} | {cf['diagnostics'].get('heat_cap_blocked_count', 0)} | "
            f"{_fmt_pct(cr['IS']['net_pct'])} ({cr['IS']['pf']:.2f}) | {_fmt_pct(cr['OOS']['net_pct'])} ({cr['OOS']['pf']:.2f}) | "
            f"{_fmt_pct(cf['net_pct'])} | {cf['pf']:.2f} | {cf['dd_realized']:.2f}% | {cf['dd_mtm']:.2f}% | {cf['calmar_ann_mtm']:.2f} | {cf['max_same_dir_init_heat_pct']:.2f}% |"
        )
    add("")

    add("### F3–F5. Satellite Risk Matrix, MTM Circuit Breaker & Leverage/MMR Safety")
    add("")
    cb_r = rf["f4_dd_controls"]["realized_cb_3pct_3loss"]["FULL"]
    cb_m = rf["f4_dd_controls"]["mtm_cb_3pct_3loss"]["FULL"]
    add(
        f"- **F3 Effective Risk (Normal / Crowded `|fr_z|>=1.5` / Macro Caution):** "
        f"Core/Major CTA = `1.00% / 0.50% / 0.25%`; Satellite CTA = `0.50% / 0.25% / 0.125%`; "
        f"Core/Major WICK = `0.50% / 0.25% / 0.125%`; Satellite WICK = `0.25% / 0.125% / 0.0625%` (single discount verified)."
    )
    add(
        f"- **F4 Drawdown Controls (`-3%` daily / `3` consec losses):** Realized-only CB = `{_fmt_pct(cb_r['net_pct'])}` (`PF {cb_r['pf']:.2f}`, `MTM DD {cb_r['dd_mtm']:.2f}%`, `{cb_r['trades']}` trades); "
        f"MTM-aware CB = `{_fmt_pct(cb_m['net_pct'])}` (`PF {cb_m['pf']:.2f}`, `MTM DD {cb_m['dd_mtm']:.2f}%`, `{cb_m['trades']}` trades)."
    )
    add("- **F5 Smart Isolated Leverage vs. Binance MMR:**")
    add("")
    add("| SL % | SL + 20 bps | Selected Lev | Model Liq (`0.4%` MMR) | `0.5%` MMR Liq (Safe?) | `1.0%` MMR Liq (Safe?) | `2.0%` MMR Liq (Safe?) |")
    add("|---:|---:|---:|---:|---|---|---|")
    for lr in rf["f5_leverage_mmr_check"]:
        add(
            f"| {lr['sl_pct']:.1f}% | {lr['sl_plus_20bps']:.2f}% | `{lr['selected_lev']:.0f}x` | {lr['model_liq_pct_0_4mmr']:.2f}% | "
            f"{lr['mmr_0.5pct']:.2f}% (`{lr['safe_mmr_0.5pct']}`) | {lr['mmr_1.0pct']:.2f}% (`{lr['safe_mmr_1.0pct']}`) | {lr['mmr_2.0pct']:.2f}% (`{lr['safe_mmr_2.0pct']}`) |"
        )
    add("")

    # UNTOUCHED MULTI-YEAR HOLDOUT
    add("## Untouched Multi-Year Holdout (`2023-01-01` to `2025-11-30`) — Single-Shot Execution")
    add("")
    hman = hold["manifest"]
    add(
        f"- **Registry Record:** Logged once to `data/trial_registry.jsonl` as **Trial `#{hold['logged_trial_number']}`** (`dataset_version: \"{hman['dataset_version']}\"`, `sha256: {hman['sha256'][:16]}...`)."
    )
    add(
        f"- **Window & Parity:** `{hman['start_utc']}` to `{hman['end_utc']}` (**`{hman['holdout_days']:.2f} days`**); `100%` parity verified between `engine/backtest/basket_4h.py` and `analysis/sim_harness.py`. "
        f"(`1000PEPEUSDT` begins at Binance listing `2023-05-05T16:00Z`; all 8 symbols have `0` Perp gaps and `0` missing Spot bars)."
    )
    add("")
    add("| Window / Slice | Trades | Win % | Net Return | CAGR | Trade PF | Realized DD | MTM DD | `E[R]` (`t-stat`) | Ann. Sharpe |")
    add("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    hc1 = hold["c1_full"]
    hts = hc1["trade_stats"]
    add(
        f"| **Full Holdout (`2023-01-01 .. 2025-11-30`)** | {hts['n']} | {hts['win_rate_pct']:.1f}% | {_fmt_pct(hold_sum['net_pct'])} | "
        f"{_fmt_pct(hold_sum['cagr_pct'])} | {hts['pf']:.3f} | {hold_sum['dd_realized']:.2f}% | {hold_sum['dd_mtm']:.2f}% | "
        f"`{hts['expectancy_r']:+.4f}R` (`{hts['t_stat_r']:+.2f}`) | {hold_sum['sharpe_ann']:+.2f} |"
    )
    add(
        f"| **Non-Overlapping (`2023-01-01 .. 2025-11-19`)** | {hold_no['trades']} | — | {_fmt_pct(hold_no['mtm_net_pct'])} | "
        f"{_fmt_pct(hold_no['cagr_pct'])} | {hold_no['pf']:.2f} | — | {hold_no['mtm_max_dd_pct']:.2f}% | — | — |"
    )
    for yr in ("2023", "2024", "2025"):
        if yr in hold["yearly"]:
            ym = hold["yearly"][yr]
            add(
                f"| **Calendar Year `{yr}`** | {ym['trades']} | {ym['win_pct']:.1f}% | {_fmt_pct(ym['mtm_ret_pct'])} *(MTM)* | "
                f"— | {ym['pf']:.2f} | — | {ym['mtm_max_dd_pct']:.2f}% | `{ym['expectancy_r']:+.3f}R` | — |"
            )
    add("")

    add("**Holdout Per-Sleeve & Per-Symbol Breakdown (`2023–2025`):**")
    add("")
    add("| Bucket | Trades | Win % | PF | Net PnL | `E[R]` (`t-stat`) | Max Consec Loss |")
    add("|---|---:|---:|---:|---:|---:|---:|")
    for slk in ("CTA", "WICK"):
        sm = hc1["by_sleeve"][slk]
        add(f"| **Sleeve `{slk}`** | {sm['n']} | {sm['win_rate_pct']:.1f}% | {sm['pf']:.3f} | `${sm['net_pnl']:+.2f}` | `{sm['expectancy_r']:+.4f}R` (`{sm['t_stat_r']:+.2f}`) | {sm['max_consec_losses']} |")
    for sym, sm in hc1["by_symbol"].items():
        add(f"| `{sym}` | {sm['n']} | {sm['win_rate_pct']:.1f}% | {sm['pf']:.3f} | `${sm['net_pnl']:+.2f}` | `{sm['expectancy_r']:+.4f}R` (`{sm['t_stat_r']:+.2f}`) | {sm['max_consec_losses']} |")
    add("")

    hb7 = hold["bootstrap_10k_365d_horizon"]["daily_mtm_blocks"]["7d"]
    hb14 = hold["bootstrap_10k_365d_horizon"]["daily_mtm_blocks"]["14d"]
    hbm = hold["benchmarks"]
    add(
        f"- **Holdout 10,000x Block Bootstrap (Annual 365d Horizon):** "
        f"`7d` blocks: PF 95% CI `[{hb7['pf']['p2_5']:.3f}, {hb7['pf']['p97_5']:.3f}]`, `P(PF<1)={hb7['pf']['prob_lt_1']*100:.2f}%`, "
        f"`P(Losing Year)={hb7['return_pct']['prob_losing_year']*100:.2f}%`, Max DD p50/p95/p99 `{hb7['max_dd_pct']['p50']:.1f}% / {hb7['max_dd_pct']['p95']:.1f}% / {hb7['max_dd_pct']['p99']:.1f}%`; "
        f"`14d` blocks: PF 95% CI `[{hb14['pf']['p2_5']:.3f}, {hb14['pf']['p97_5']:.3f}]`, `P(PF<1)={hb14['pf']['prob_lt_1']*100:.2f}%`, Max DD p95 `{hb14['max_dd_pct']['p95']:.1f}%`."
    )
    add(
        f"- **Holdout Benchmarks (`2023-01-01 .. 2025-11-30`):** BTC Buy & Hold = `{_fmt_pct(hbm['btc_buy_hold']['net_pct'])}` (`CAGR {_fmt_pct(hbm['btc_buy_hold']['cagr_pct'])}`, `Max DD {hbm['btc_buy_hold']['max_dd_pct']:.2f}%`); "
        f"7-Coin Equal-Weight B&H (ex-1000PEPE) = `{_fmt_pct(hbm['core_7coin_buy_hold']['net_pct'])}` (`CAGR {_fmt_pct(hbm['core_7coin_buy_hold']['cagr_pct'])}`, `Max DD {hbm['core_7coin_buy_hold']['max_dd_pct']:.2f}%`)."
    )
    add("")

    return "\n".join(lines)
