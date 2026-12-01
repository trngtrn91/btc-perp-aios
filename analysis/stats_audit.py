from __future__ import annotations

import itertools
import json
import math
import random
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from engine.backtest.basket_4h import UNIVERSE
from analysis.sim_harness import SimConfig, run_instrumented_simulation


def _quantile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if q <= 0.0:
        return sorted_vals[0]
    if q >= 1.0:
        return sorted_vals[-1]
    pos = q * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Inverse standard normal CDF via bisection (exact to 1e-10)."""
    if p <= 0.0:
        return -10.0
    if p >= 1.0:
        return 10.0
    lo, hi = -8.0, 8.0
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if _norm_cdf(mid) < p:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _mean_std(vals: list[float]) -> tuple[float, float]:
    n = len(vals)
    if n == 0:
        return 0.0, 0.0
    m = sum(vals) / n
    if n < 2:
        return m, 0.0
    var = sum((x - m) ** 2 for x in vals) / (n - 1)
    return m, math.sqrt(max(0.0, var))


def _max_dd_and_recovery_from_series(points: list[tuple[int, float]]) -> tuple[float, float, int]:
    """
    Returns (max_dd_pct, max_recovery_days, max_recovery_points) from [(timestamp_ms, equity), ...].
    If still underwater at end, recovery measures time from peak to end of sample.
    """
    if not points:
        return 0.0, 0.0, 0
    peak_eq = points[0][1]
    peak_ts = points[0][0]
    peak_idx = 0
    max_dd = 0.0
    max_rec_ms = 0
    max_rec_pts = 0
    in_dd = False

    for i, (ts, eq) in enumerate(points):
        if eq >= peak_eq:
            if in_dd:
                max_rec_ms = max(max_rec_ms, ts - peak_ts)
                max_rec_pts = max(max_rec_pts, i - peak_idx)
                in_dd = False
            peak_eq = eq
            peak_ts = ts
            peak_idx = i
        else:
            in_dd = True
            dd = ((peak_eq - eq) / peak_eq) * 100.0 if peak_eq > 0 else 0.0
            if dd > max_dd:
                max_dd = dd

    if in_dd and points:
        max_rec_ms = max(max_rec_ms, points[-1][0] - peak_ts)
        max_rec_pts = max(max_rec_pts, len(points) - 1 - peak_idx)

    return max_dd, max_rec_ms / 86_400_000.0, max_rec_pts


def _trade_group_stats(trades: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(trades)
    if n == 0:
        return {
            "n": 0,
            "win_rate_pct": 0.0,
            "pf": 0.0,
            "net_pnl": 0.0,
            "expectancy_r": 0.0,
            "se_r": 0.0,
            "t_stat_r": 0.0,
            "avg_win_r": 0.0,
            "avg_loss_r": 0.0,
            "median_r": 0.0,
            "max_consec_losses": 0,
        }

    wins = [t for t in trades if t["net_pnl_exact"] > 0]
    losses = [t for t in trades if t["net_pnl_exact"] <= 0]
    gp = sum(t["net_pnl_exact"] for t in wins)
    gl = abs(sum(t["net_pnl_exact"] for t in losses))
    pf = (gp / gl) if gl > 0 else (99.0 if gp > 0 else 0.0)

    rs = [t["net_r_exact"] for t in trades]
    win_rs = [t["net_r_exact"] for t in wins]
    loss_rs = [t["net_r_exact"] for t in losses]
    mean_r, sd_r = _mean_std(rs)
    se_r = (sd_r / math.sqrt(n)) if n > 1 else 0.0
    t_stat = (mean_r / se_r) if se_r > 0 else 0.0

    consec = 0
    max_consec = 0
    for t in trades:
        if t["net_pnl_exact"] <= 0:
            consec += 1
            max_consec = max(max_consec, consec)
        else:
            consec = 0

    return {
        "n": n,
        "win_rate_pct": round((len(wins) / n) * 100.0, 2),
        "pf": round(pf, 3),
        "net_pnl": round(sum(t["net_pnl_exact"] for t in trades), 2),
        "expectancy_r": round(mean_r, 4),
        "se_r": round(se_r, 4),
        "t_stat_r": round(t_stat, 2),
        "avg_win_r": round(sum(win_rs) / len(win_rs), 4) if win_rs else 0.0,
        "avg_loss_r": round(sum(loss_rs) / len(loss_rs), 4) if loss_rs else 0.0,
        "median_r": round(_quantile(sorted(rs), 0.5), 4),
        "max_consec_losses": max_consec,
    }


def compute_c1_metrics(sim_res: dict[str, Any], start_ms: int, end_ms: int) -> dict[str, Any]:
    trades = sim_res["trades"]
    bars_4h = sim_res["bar_series_4h"]
    daily = sim_res["daily_series"]
    days = max(1.0, (end_ms - start_ms) / 86_400_000.0)
    ann_factor = 365.0 / days

    net_pct = float(sim_res["net_pct"])
    ending_eq = float(sim_res["ending_equity"])
    cagr_pct = (((ending_eq / 10000.0) ** ann_factor) - 1.0) * 100.0 if ending_eq > 0 else -100.0
    lin_ann_pct = net_pct * ann_factor

    # Realized trade equity curve recovery
    realized_pts = [(start_ms, 10000.0)] + [(t["closed_at_ms"], float(t["equity_after"])) for t in trades]
    max_dd_realized, rec_days_realized, rec_trades = _max_dd_and_recovery_from_series(realized_pts)

    # 4H MTM recovery
    mtm_pts = [(b["timestamp_ms"], b["mtm_equity"]) for b in bars_4h]
    max_dd_mtm, rec_days_mtm, rec_bars_mtm = _max_dd_and_recovery_from_series(mtm_pts)

    # Daily MTM vol, Sharpe, Sortino
    daily_rets = [d["mtm_return"] for d in daily]
    mean_d, sd_d = _mean_std(daily_rets)
    ann_vol_pct = sd_d * math.sqrt(365.0) * 100.0
    sharpe_ann = (mean_d / sd_d) * math.sqrt(365.0) if sd_d > 0 else 0.0
    downside = [min(0.0, r) for r in daily_rets]
    downside_dev = math.sqrt(sum(r * r for r in downside) / len(downside)) if downside else 0.0
    sortino_ann = (mean_d / downside_dev) * math.sqrt(365.0) if downside_dev > 0 else 0.0

    # Daily MTM PF
    pos_days = sum(d["mtm_pnl"] for d in daily if d["mtm_pnl"] > 0)
    neg_days = abs(sum(d["mtm_pnl"] for d in daily if d["mtm_pnl"] < 0))
    daily_mtm_pf = (pos_days / neg_days) if neg_days > 0 else 99.0

    calmar_raw = (net_pct / max_dd_realized) if max_dd_realized > 0 else 0.0
    calmar_ann_cagr_realized = (cagr_pct / max_dd_realized) if max_dd_realized > 0 else 0.0
    calmar_ann_lin_realized = (lin_ann_pct / max_dd_realized) if max_dd_realized > 0 else 0.0
    calmar_ann_cagr_mtm = (cagr_pct / max_dd_mtm) if max_dd_mtm > 0 else 0.0

    overall = _trade_group_stats(trades)
    by_sleeve = {
        sl: _trade_group_stats([t for t in trades if t["sleeve"] == sl])
        for sl in ("CTA", "WICK")
    }
    by_symbol = {
        sym: _trade_group_stats([t for t in trades if t["symbol"] == sym])
        for sym in UNIVERSE
    }

    # Monthly PnL (realized + MTM)
    monthly: dict[str, dict[str, Any]] = {}
    for d in daily:
        ym = d["date_utc"][:7]
        m = monthly.setdefault(
            ym,
            {"month": ym, "mtm_pnl": 0.0, "realized_pnl": 0.0, "trades": 0, "wins": 0, "start_mtm_eq": None, "end_mtm_eq": d["mtm_equity"]},
        )
        if m["start_mtm_eq"] is None:
            m["start_mtm_eq"] = d["mtm_equity"] - d["mtm_pnl"]
        m["mtm_pnl"] += d["mtm_pnl"]
        m["realized_pnl"] += d["realized_pnl"]
        m["end_mtm_eq"] = d["mtm_equity"]
    for t in trades:
        ym = t["exit_utc"][:7]
        if ym in monthly:
            monthly[ym]["trades"] += 1
            if t["net_pnl_exact"] > 0:
                monthly[ym]["wins"] += 1

    monthly_rows = []
    for ym in sorted(monthly):
        m = monthly[ym]
        base_eq = m["start_mtm_eq"] or 10000.0
        monthly_rows.append(
            {
                "month": ym,
                "trades": m["trades"],
                "win_pct": round((m["wins"] / m["trades"]) * 100.0, 1) if m["trades"] else 0.0,
                "realized_pnl": round(m["realized_pnl"], 2),
                "mtm_pnl": round(m["mtm_pnl"], 2),
                "mtm_ret_pct": round(((m["end_mtm_eq"] / base_eq) - 1.0) * 100.0, 2) if base_eq > 0 else 0.0,
            }
        )

    return {
        "window_days": round(days, 2),
        "net_return_pct": round(net_pct, 2),
        "ending_equity": round(ending_eq, 2),
        "cagr_pct": round(cagr_pct, 2),
        "daily_mtm_pf": round(daily_mtm_pf, 3),
        "max_dd_realized_pct": round(max_dd_realized, 2),
        "max_dd_mtm_pct": round(max_dd_mtm, 2),
        "recovery_days_realized": round(rec_days_realized, 1),
        "recovery_trades_realized": rec_trades,
        "recovery_days_mtm": round(rec_days_mtm, 1),
        "recovery_bars_mtm": rec_bars_mtm,
        "ann_vol_pct": round(ann_vol_pct, 2),
        "sharpe_ann": round(sharpe_ann, 2),
        "sortino_ann": round(sortino_ann, 2),
        "calmar_raw": round(calmar_raw, 2),
        "calmar_ann_cagr_realized": round(calmar_ann_cagr_realized, 2),
        "calmar_ann_lin_realized": round(calmar_ann_lin_realized, 2),
        "calmar_ann_cagr_mtm": round(calmar_ann_cagr_mtm, 2),
        "total_fees": sim_res["total_fees"],
        "total_funding": sim_res["total_funding"],
        "trade_stats": overall,
        "by_sleeve": by_sleeve,
        "by_symbol": by_symbol,
        "monthly": monthly_rows,
    }


def run_block_bootstrap(
    daily_series: list[dict[str, Any]],
    trades: list[dict[str, Any]],
    block_lengths_days: tuple[int, ...] = (7, 14, 28),
    n_resamples: int = 10_000,
    seed: int = 42,
) -> dict[str, Any]:
    """
    C2: Moving-block bootstrap preserving cross-sectional daily/weekly dependence across all 8 coins.
    Runs 10,000 resamples for 1-week (7d), 2-week (14d), and 4-week (28d) contiguous blocks.
    Also runs a 1-week trade-cluster bootstrap to check trade-level PF stability.
    """
    daily_rets = [float(d["mtm_return"]) for d in daily_series]
    n_days = len(daily_rets)
    target_days = 365
    rng = random.Random(seed)

    results_by_block: dict[str, Any] = {}
    for blk in block_lengths_days:
        max_start = max(0, n_days - blk)
        pfs: list[float] = []
        rets: list[float] = []
        dds: list[float] = []
        calmars: list[float] = []

        for _ in range(n_resamples):
            eq = 1.0
            peak = 1.0
            max_dd = 0.0
            pos_sum = 0.0
            neg_sum = 0.0
            taken = 0
            while taken < target_days:
                s = rng.randint(0, max_start)
                take = min(blk, target_days - taken)
                for j in range(s, s + take):
                    r = daily_rets[j]
                    if r > 0:
                        pos_sum += r
                    elif r < 0:
                        neg_sum += -r
                    eq *= (1.0 + r)
                    if eq > peak:
                        peak = eq
                    dd = ((peak - eq) / peak) * 100.0
                    if dd > max_dd:
                        max_dd = dd
                taken += take

            pf = (pos_sum / neg_sum) if neg_sum > 0 else 99.0
            ret_pct = (eq - 1.0) * 100.0
            calmar = (ret_pct / max_dd) if max_dd > 0 else 0.0
            pfs.append(pf)
            rets.append(ret_pct)
            dds.append(max_dd)
            calmars.append(calmar)

        pfs.sort()
        rets.sort()
        dds.sort()
        calmars.sort()

        results_by_block[f"{blk}d"] = {
            "block_days": blk,
            "resamples": n_resamples,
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
                "prob_losing_year": round(sum(1 for x in rets if x < 0.0) / n_resamples, 4),
            },
            "max_dd_pct": {
                "p50": round(_quantile(dds, 0.50), 2),
                "p75": round(_quantile(dds, 0.75), 2),
                "p90": round(_quantile(dds, 0.90), 2),
                "p95": round(_quantile(dds, 0.95), 2),
                "p99": round(_quantile(dds, 0.99), 2),
                "prob_ge_10": round(sum(1 for x in dds if x >= 10.0) / n_resamples, 4),
                "prob_ge_12": round(sum(1 for x in dds if x >= 12.0) / n_resamples, 4),
                "prob_ge_15": round(sum(1 for x in dds if x >= 15.0) / n_resamples, 4),
                "prob_ge_20": round(sum(1 for x in dds if x >= 20.0) / n_resamples, 4),
                "prob_ge_25": round(sum(1 for x in dds if x >= 25.0) / n_resamples, 4),
            },
            "calmar_ann": {
                "p5": round(_quantile(calmars, 0.05), 2),
                "p50": round(_quantile(calmars, 0.50), 2),
                "p95": round(_quantile(calmars, 0.95), 2),
            },
        }

    # Weekly trade-cluster bootstrap (53 calendar weeks preserving simultaneous entries in each week)
    start_date = datetime.strptime(daily_series[0]["date_utc"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    end_date = datetime.strptime(daily_series[-1]["date_utc"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    total_weeks = max(1, int(math.ceil(((end_date - start_date).days + 1) / 7.0)))
    week_buckets: list[list[float]] = [[] for _ in range(total_weeks)]
    start_ts = start_date.timestamp()
    for t in trades:
        w_idx = int((t["opened_at_ms"] / 1000.0 - start_ts) // (7 * 86400))
        w_idx = max(0, min(total_weeks - 1, w_idx))
        # Fractional equity return per trade (additive log-approx or exact % on equity_before)
        week_buckets[w_idx].append(t["net_pnl_exact"] / float(t["equity_before"]))

    # Sample 52 weeks per year with replacement
    wk_pfs: list[float] = []
    wk_rets: list[float] = []
    for _ in range(n_resamples):
        gp = 0.0
        gl = 0.0
        eq = 1.0
        for _w in range(52):
            b = week_buckets[rng.randint(0, total_weeks - 1)]
            for r in b:
                if r > 0:
                    gp += r
                else:
                    gl += -r
                eq *= (1.0 + r)
        wk_pfs.append((gp / gl) if gl > 0 else 99.0)
        wk_rets.append((eq - 1.0) * 100.0)
    wk_pfs.sort()
    wk_rets.sort()

    return {
        "seed": seed,
        "daily_mtm_blocks": results_by_block,
        "weekly_trade_cluster_52w": {
            "resamples": n_resamples,
            "source_weeks": total_weeks,
            "trade_pf": {
                "p2_5": round(_quantile(wk_pfs, 0.025), 3),
                "p5": round(_quantile(wk_pfs, 0.05), 3),
                "p50": round(_quantile(wk_pfs, 0.50), 3),
                "p95": round(_quantile(wk_pfs, 0.95), 3),
                "p97_5": round(_quantile(wk_pfs, 0.975), 3),
                "prob_lt_1": round(sum(1 for x in wk_pfs if x < 1.0) / n_resamples, 4),
            },
            "return_pct": {
                "p2_5": round(_quantile(wk_rets, 0.025), 2),
                "p5": round(_quantile(wk_rets, 0.05), 2),
                "p50": round(_quantile(wk_rets, 0.50), 2),
                "p95": round(_quantile(wk_rets, 0.95), 2),
                "p97_5": round(_quantile(wk_rets, 0.975), 2),
                "prob_losing_year": round(sum(1 for x in wk_rets if x < 0.0) / n_resamples, 4),
            },
        },
    }


def compute_c3_concentration(sim_res: dict[str, Any], split_ms: int) -> dict[str, Any]:
    trades = sim_res["trades"]
    bars = sim_res["bar_series_4h"]
    total_net = sum(t["net_pnl_exact"] for t in trades)
    gross_profit = sum(t["net_pnl_exact"] for t in trades if t["net_pnl_exact"] > 0)
    sorted_desc = sorted(trades, key=lambda t: t["net_pnl_exact"], reverse=True)

    def _without_top_k(k: int) -> dict[str, Any]:
        removed = sorted_desc[:k]
        removed_ids = {t["trade_id"] for t in removed}
        rem_sum = sum(t["net_pnl_exact"] for t in removed)
        kept = [t for t in trades if t["trade_id"] not in removed_ids]
        gp = sum(t["net_pnl_exact"] for t in kept if t["net_pnl_exact"] > 0)
        gl = abs(sum(t["net_pnl_exact"] for t in kept if t["net_pnl_exact"] <= 0))
        pf = (gp / gl) if gl > 0 else 99.0
        # Compounded equity replay removing exact fractional return of those trades
        eq_comp = 10000.0
        for t in kept:
            eq_comp *= 1.0 + (t["net_pnl_exact"] / float(t["equity_before"]))
        add_net = total_net - rem_sum
        return {
            "removed_k": k,
            "removed_trades": [(t["trade_id"], t["symbol"], t["sleeve"], round(t["net_pnl_exact"], 2), t["net_r"]) for t in removed],
            "share_of_net_profit_pct": round((rem_sum / total_net) * 100.0, 2) if total_net != 0 else 0.0,
            "share_of_gross_profit_pct": round((rem_sum / gross_profit) * 100.0, 2) if gross_profit > 0 else 0.0,
            "remaining_net_pct_additive": round((add_net / 10000.0) * 100.0, 2),
            "remaining_net_pct_compounded": round(((eq_comp - 10000.0) / 10000.0) * 100.0, 2),
            "remaining_pf": round(pf, 3),
        }

    top10_n = max(1, math.ceil(0.10 * len(trades)))
    top10_res = _without_top_k(top10_n)

    # OOS best 4 weeks (individual ISO weeks and contiguous 28d)
    oos_trades = [t for t in trades if t["closed_at_ms"] >= split_ms]
    oos_total_net = sum(t["net_pnl_exact"] for t in oos_trades)
    oos_bars = [b for b in bars if b["timestamp_ms"] >= split_ms]
    oos_mtm_total = sum(b["bar_mtm_pnl"] for b in oos_bars)

    iso_week_mtm: dict[str, float] = {}
    for b in oos_bars:
        dt = datetime.fromtimestamp(b["timestamp_ms"] / 1000, tz=timezone.utc)
        yk = f"{dt.isocalendar()[0]}-W{dt.isocalendar()[1]:02d}"
        iso_week_mtm[yk] = iso_week_mtm.get(yk, 0.0) + b["bar_mtm_pnl"]
    top4_weeks = sorted(iso_week_mtm.items(), key=lambda kv: kv[1], reverse=True)[:4]
    top4_weeks_sum = sum(v for _, v in top4_weeks)

    # Best contiguous 28-day (168 bars) MTM window in OOS
    win_bars = 168
    best_28d_pnl = 0.0
    best_28d_range = ("", "")
    if len(oos_bars) >= win_bars:
        cur = sum(b["bar_mtm_pnl"] for b in oos_bars[:win_bars])
        best_28d_pnl = cur
        best_28d_range = (oos_bars[0]["date_utc"], oos_bars[win_bars - 1]["date_utc"])
        for i in range(win_bars, len(oos_bars)):
            cur += oos_bars[i]["bar_mtm_pnl"] - oos_bars[i - win_bars]["bar_mtm_pnl"]
            if cur > best_28d_pnl:
                best_28d_pnl = cur
                best_28d_range = (oos_bars[i - win_bars + 1]["date_utc"], oos_bars[i]["date_utc"])

    # Same-direction stacking PnL across 4H bars
    total_mtm_pnl = sum(b["bar_mtm_pnl"] for b in bars)
    dir_buckets: dict[str, list[float]] = {"0_flat": [], "1_to_2": [], "ge_3": [], "ge_4": []}
    for b in bars:
        m = b["max_same_dir"]
        if m == 0:
            dir_buckets["0_flat"].append(b["bar_mtm_pnl"])
        elif m <= 2:
            dir_buckets["1_to_2"].append(b["bar_mtm_pnl"])
        if m >= 3:
            dir_buckets["ge_3"].append(b["bar_mtm_pnl"])
        if m >= 4:
            dir_buckets["ge_4"].append(b["bar_mtm_pnl"])

    same_dir_summary = {}
    for k, vals in dir_buckets.items():
        s = sum(vals)
        gp_b = sum(v for v in vals if v > 0)
        gl_b = abs(sum(v for v in vals if v < 0))
        same_dir_summary[k] = {
            "bars": len(vals),
            "pct_of_bars": round((len(vals) / len(bars)) * 100.0, 1) if bars else 0.0,
            "mtm_pnl": round(s, 2),
            "share_of_total_mtm_pct": round((s / total_mtm_pnl) * 100.0, 2) if total_mtm_pnl != 0 else 0.0,
            "bar_pf": round((gp_b / gl_b) if gl_b > 0 else 99.0, 2),
            "worst_4h_bar_pnl": round(min(vals), 2) if vals else 0.0,
        }

    # High-correlation periods (Q4 vs Q1-Q3 of 42-bar avg pairwise 8-coin correlation)
    corr_bars = [b for b in bars if b["avg_pairwise_corr"] is not None]
    corrs_sorted = sorted(float(b["avg_pairwise_corr"]) for b in corr_bars)
    q75_corr = _quantile(corrs_sorted, 0.75)
    hi_corr = [b for b in corr_bars if float(b["avg_pairwise_corr"]) >= q75_corr]
    lo_corr = [b for b in corr_bars if float(b["avg_pairwise_corr"]) < q75_corr]

    def _corr_bucket_stats(sub: list[dict[str, Any]]) -> dict[str, Any]:
        s = sum(b["bar_mtm_pnl"] for b in sub)
        gp_b = sum(b["bar_mtm_pnl"] for b in sub if b["bar_mtm_pnl"] > 0)
        gl_b = abs(sum(b["bar_mtm_pnl"] for b in sub if b["bar_mtm_pnl"] < 0))
        return {
            "bars": len(sub),
            "mtm_pnl": round(s, 2),
            "bar_pf": round((gp_b / gl_b) if gl_b > 0 else 99.0, 2),
            "mean_bar_pnl": round(s / len(sub), 2) if sub else 0.0,
            "worst_4h_bar_pnl": round(min((b["bar_mtm_pnl"] for b in sub), default=0.0), 2),
        }

    # Exposure & heat summary across all 4H bars
    def _exp_dist(key: str) -> dict[str, float]:
        arr = sorted(float(b[key]) for b in bars)
        return {
            "mean": round(sum(arr) / len(arr), 2) if arr else 0.0,
            "p95": round(_quantile(arr, 0.95), 2),
            "max": round(arr[-1], 2) if arr else 0.0,
        }

    return {
        "total_net_pnl": round(total_net, 2),
        "total_gross_profit": round(gross_profit, 2),
        "best_1_removed": _without_top_k(1),
        "best_3_removed": _without_top_k(3),
        "best_5_removed": _without_top_k(5),
        "top_10pct": {"n_trades": top10_n, **top10_res},
        "oos_best_4_weeks": {
            "oos_mtm_pnl": round(oos_mtm_total, 2),
            "oos_realized_pnl": round(oos_total_net, 2),
            "top4_iso_weeks": [(w, round(v, 2)) for w, v in top4_weeks],
            "top4_iso_weeks_pnl": round(top4_weeks_sum, 2),
            "top4_iso_weeks_share_of_oos_mtm_pct": round((top4_weeks_sum / oos_mtm_total) * 100.0, 2) if oos_mtm_total != 0 else 0.0,
            "best_contiguous_28d_range": best_28d_range,
            "best_contiguous_28d_pnl": round(best_28d_pnl, 2),
            "best_contiguous_28d_share_of_oos_mtm_pct": round((best_28d_pnl / oos_mtm_total) * 100.0, 2) if oos_mtm_total != 0 else 0.0,
        },
        "same_direction_stacking": same_dir_summary,
        "correlation_regimes": {
            "q75_pairwise_corr_threshold": round(q75_corr, 3),
            "high_corr_q4": _corr_bucket_stats(hi_corr),
            "normal_corr_q1_q3": _corr_bucket_stats(lo_corr),
        },
        "exposure_and_heat": {
            "concurrent_positions": _exp_dist("open_total"),
            "same_direction_positions": _exp_dist("max_same_dir"),
            "gross_notional_pct": _exp_dist("gross_notional_pct"),
            "initial_heat_pct": _exp_dist("initial_heat_pct"),
            "current_heat_pct": _exp_dist("current_heat_pct"),
            "stressed_heat_pct": _exp_dist("stressed_heat_pct"),
        },
    }


def compute_dsr(daily_series: list[dict[str, Any]], trial_counts: tuple[int, ...] = (15, 20, 30)) -> dict[str, Any]:
    """
    Bailey & Lopez de Prado (2014) Deflated Sharpe Ratio on daily MTM returns.
    Uses non-annualized daily Sharpe, sample skewness, and raw sample kurtosis.
    """
    rets = [float(d["mtm_return"]) for d in daily_series]
    n = len(rets)
    mean_r, sd_r = _mean_std(rets)
    sr = (mean_r / sd_r) if sd_r > 0 else 0.0
    sr_ann = sr * math.sqrt(365.0)

    # Sample skewness & kurtosis (non-excess)
    m2 = sum((r - mean_r) ** 2 for r in rets) / n
    m3 = sum((r - mean_r) ** 3 for r in rets) / n
    m4 = sum((r - mean_r) ** 4 for r in rets) / n
    skew = m3 / (m2 ** 1.5) if m2 > 0 else 0.0
    kurt = m4 / (m2 ** 2) if m2 > 0 else 3.0

    # Standard error of non-annualized Sharpe (Lo 2002 / Bailey-LdP 2014)
    denom = max(1.0, n - 1.0)
    se_sq = (1.0 - skew * sr + ((kurt - 1.0) / 4.0) * (sr ** 2)) / denom
    se_sr = math.sqrt(max(1e-12, se_sq))

    # Cross-sectional variance of trial Sharpes: approximate as 1/n (or empirical variance across variants; we pass both)
    # Standard single-series conservative fallback uses Var(SR_trials) ≈ 1 / n when trials are noisy around 0,
    # and we also compute empirical Var(SR) from our CSCV variant pool below.
    euler_gamma = 0.5772156649015329
    sr_var_null = 1.0 / n

    dsr_by_n: dict[str, Any] = {}
    for m in trial_counts:
        z1 = _norm_ppf(1.0 - 1.0 / m)
        z2 = _norm_ppf(1.0 - 1.0 / (m * math.e))
        sr_star = math.sqrt(sr_var_null) * ((1.0 - euler_gamma) * z1 + euler_gamma * z2)
        z_dsr = (sr - sr_star) / se_sr
        dsr_prob = _norm_cdf(z_dsr)
        dsr_by_n[f"N={m}"] = {
            "expected_max_sr_daily": round(sr_star, 4),
            "expected_max_sr_ann": round(sr_star * math.sqrt(365.0), 2),
            "z_score": round(z_dsr, 3),
            "dsr_prob": round(dsr_prob, 4),
        }

    return {
        "n_days": n,
        "daily_sr": round(sr, 4),
        "ann_sr": round(sr_ann, 2),
        "skewness": round(skew, 3),
        "kurtosis": round(kurt, 3),
        "se_daily_sr": round(se_sr, 4),
        "dsr_null_var": dsr_by_n,
    }


def compute_cscv_pbo_and_rolling_wf(
    datasets: dict[str, dict[str, Any]],
    is_start_ms: int,
    end_ms: int,
    v31_sim: dict[str, Any],
) -> dict[str, Any]:
    """
    C4:
    1. Rolling chronological walk-forward folds across the 373d timeline (6 x ~62d non-overlapping folds).
    2. Combinatorially Symmetric Cross-Validation (CSCV) PBO across K=10 historical/neighborhood configurations
       and S=8 contiguous blocks (C(8,4)=70 splits).
    """
    # 1. Rolling 6 chronological folds (fixed frozen v3.1 params across time slices)
    bars = v31_sim["bar_series_4h"]
    trades = v31_sim["trades"]
    n_bars = len(bars)
    n_folds = 6
    fold_size = n_bars // n_folds
    rolling_folds = []
    for f in range(n_folds):
        i0 = f * fold_size
        i1 = (f + 1) * fold_size if f < n_folds - 1 else n_bars
        sub_bars = bars[i0:i1]
        t0 = sub_bars[0]["timestamp_ms"]
        t1 = sub_bars[-1]["timestamp_ms"]
        sub_trades = [t for t in trades if t0 <= t["closed_at_ms"] <= t1]
        eq_start = sub_bars[0]["mtm_equity"] - sub_bars[0]["bar_mtm_pnl"]
        eq_end = sub_bars[-1]["mtm_equity"]
        mtm_ret = ((eq_end / eq_start) - 1.0) * 100.0 if eq_start > 0 else 0.0
        dd_mtm, _, _ = _max_dd_and_recovery_from_series([(b["timestamp_ms"], b["mtm_equity"]) for b in sub_bars])
        gp = sum(t["net_pnl_exact"] for t in sub_trades if t["net_pnl_exact"] > 0)
        gl = abs(sum(t["net_pnl_exact"] for t in sub_trades if t["net_pnl_exact"] <= 0))
        pf_t = (gp / gl) if gl > 0 else (99.0 if gp > 0 else 0.0)
        rets_4h = [b["bar_mtm_ret"] for b in sub_bars]
        m_r, sd_r = _mean_std(rets_4h)
        sr_fold = (m_r / sd_r) * math.sqrt(6 * 365.0) if sd_r > 0 else 0.0
        rolling_folds.append(
            {
                "fold": f + 1,
                "start_date": sub_bars[0]["date_utc"],
                "end_date": sub_bars[-1]["date_utc"],
                "days": round((t1 - t0) / 86_400_000.0, 1),
                "trades": len(sub_trades),
                "mtm_ret_pct": round(mtm_ret, 2),
                "trade_pf": round(pf_t, 2),
                "mtm_max_dd_pct": round(dd_mtm, 2),
                "ann_sharpe": round(sr_fold, 2),
            }
        )

    # 2. CSCV PBO across K=10 historical/ablation/neighbor variants
    variants: list[tuple[str, SimConfig]] = [
        ("v3.1_frozen", SimConfig()),
        ("v3.0_cta_only", SimConfig(enable_wick_sleeve=False)),
        ("wick_only_2slot", SimConfig(enable_cta_sleeve=False, enable_wick_sleeve=True)),
        ("naive_donchian_ema", SimConfig(naive_donchian_only=True, enable_wick_sleeve=False)),
        ("cta_2slot_cap", SimConfig(max_concurrent=2, max_per_week=4)),
        ("cta_4slot_cap", SimConfig(max_concurrent=4, max_per_week=7)),
        ("wick_1slot_cap", SimConfig(max_wick_slots=1)),
        ("wick_3slot_cap", SimConfig(max_wick_slots=3)),
        ("parity_cb_macro_lev", SimConfig(use_circuit_breaker=True, use_macro_guard=True, use_smart_leverage=True)),
        ("stress_3bps_slip", SimConfig(slip_one_way=0.0003)),
    ]

    variant_bar_rets: dict[str, list[float]] = {}
    variant_sharpes: list[float] = []
    for name, vcfg in variants:
        if name == "v3.1_frozen":
            vr = v31_sim
        else:
            vr = run_instrumented_simulation(datasets, is_start_ms, end_ms, vcfg, window_label="FULL")
        rets = [b["bar_mtm_ret"] for b in vr["bar_series_4h"]]
        variant_bar_rets[name] = rets
        # Daily Sharpe for empirical variance
        d_rets = [d["mtm_return"] for d in vr["daily_series"]]
        dm, ds = _mean_std(d_rets)
        variant_sharpes.append((dm / ds) if ds > 0 else 0.0)

    s_blocks = 8
    block_len = n_bars // s_blocks
    block_indices = [range(s * block_len, (s + 1) * block_len if s < s_blocks - 1 else n_bars) for s in range(s_blocks)]
    names = [v[0] for v in variants]
    k_cnt = len(names)

    def _subset_sharpe(vname: str, blocks: tuple[int, ...]) -> float:
        arr = variant_bar_rets[vname]
        sub = []
        for bi in blocks:
            for idx in block_indices[bi]:
                sub.append(arr[idx])
        m, sd = _mean_std(sub)
        return (m / sd) if sd > 0 else 0.0

    overfit_count = 0
    logits: list[float] = []
    v31_selected_count = 0
    all_blocks = set(range(s_blocks))

    for is_blocks in itertools.combinations(range(s_blocks), s_blocks // 2):
        oos_blocks = tuple(sorted(all_blocks - set(is_blocks)))
        is_scores = [(nm, _subset_sharpe(nm, is_blocks)) for nm in names]
        oos_scores = [(nm, _subset_sharpe(nm, oos_blocks)) for nm in names]
        best_is_name = max(is_scores, key=lambda x: x[1])[0]
        if best_is_name == "v3.1_frozen":
            v31_selected_count += 1
        # Rank of best_is_name in OOS (1 = worst, K = best)
        oos_sorted = sorted(oos_scores, key=lambda x: x[1])
        rank_1_to_k = next(i + 1 for i, (nm, _) in enumerate(oos_sorted) if nm == best_is_name)
        # Bailey et al. logit using open interval (0, 1)
        w_bar = rank_1_to_k / (k_cnt + 1.0)
        logit = math.log(w_bar / (1.0 - w_bar))
        logits.append(logit)
        if logit < 0.0:
            overfit_count += 1

    logits.sort()
    pbo = overfit_count / len(logits)
    _, sr_std_emp = _mean_std(variant_sharpes)

    return {
        "rolling_6_folds": rolling_folds,
        "cscv": {
            "n_variants": k_cnt,
            "variant_names": names,
            "s_blocks": s_blocks,
            "n_splits": len(logits),
            "pbo": round(pbo, 4),
            "v31_selected_is_best_frac": round(v31_selected_count / len(logits), 4),
            "median_logit": round(_quantile(logits, 0.50), 3),
            "p5_logit": round(_quantile(logits, 0.05), 3),
            "empirical_daily_sr_std_across_variants": round(sr_std_emp, 4),
        },
    }


def compute_c5_baselines(
    datasets: dict[str, dict[str, Any]],
    is_start_ms: int,
    split_ms: int,
    end_ms: int,
    v31_full: dict[str, Any],
    v31_is: dict[str, Any],
    v31_oos: dict[str, Any],
) -> dict[str, Any]:
    """
    C5: Compare against BTC Buy & Hold, Equal-Weight 8-Coin Buy & Hold,
    Basic Donchian-24 + EMA50/150 (no extra gates), and Cash/no-trade baseline.
    """
    v31_vols = {}
    for wname, sim in (("IS", v31_is), ("OOS", v31_oos), ("FULL", v31_full)):
        _, sd = _mean_std([d["mtm_return"] for d in sim["daily_series"]])
        v31_vols[wname] = sd * math.sqrt(365.0) * 100.0

    def _bh_series_metrics(symbols: list[str], a_ms: int, b_ms: int, target_vol_pct: float) -> dict[str, Any]:
        # Build 4H mark-to-market equal-weight (at start) buy-and-hold portfolio
        btc_bars = [c for c in datasets["BTCUSDT"]["perp_4h"] if a_ms <= c.close_time_ms <= b_ms]
        times = [c.close_time_ms for c in btc_bars]
        sym_maps = {s: {c.close_time_ms: c.close for c in datasets[s]["perp_4h"]} for s in symbols}
        # Anchor prices at start
        anchors = {}
        for s in symbols:
            for t in times:
                if t in sym_maps[s]:
                    anchors[s] = sym_maps[s][t]
                    break
        eq_pts: list[tuple[int, float]] = []
        daily_eq: dict[str, float] = {}
        last_px = dict(anchors)
        for t in times:
            vals = []
            for s in symbols:
                px = sym_maps[s].get(t, last_px[s])
                last_px[s] = px
                vals.append(px / anchors[s])
            eq = 10000.0 * (sum(vals) / len(vals))
            eq_pts.append((t, eq))
            d_utc = datetime.fromtimestamp(t / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
            daily_eq[d_utc] = eq

        d_keys = sorted(daily_eq)
        d_rets = [(daily_eq[d_keys[i]] / daily_eq[d_keys[i - 1]]) - 1.0 for i in range(1, len(d_keys))]
        dm, dsd = _mean_std(d_rets)
        ann_vol = dsd * math.sqrt(365.0) * 100.0
        sharpe = (dm / dsd) * math.sqrt(365.0) if dsd > 0 else 0.0
        net_pct = ((eq_pts[-1][1] / 10000.0) - 1.0) * 100.0
        max_dd, _, _ = _max_dd_and_recovery_from_series(eq_pts)
        days = max(1.0, (b_ms - a_ms) / 86_400_000.0)
        cagr = (((eq_pts[-1][1] / 10000.0) ** (365.0 / days)) - 1.0) * 100.0 if eq_pts[-1][1] > 0 else -100.0
        calmar_ann = (cagr / max_dd) if max_dd > 0 else 0.0

        # Vol-matched scaling (deleverage exposure to match v3.1 realized daily vol)
        scale = (target_vol_pct / ann_vol) if ann_vol > 0 else 1.0
        vm_eq = 10000.0
        vm_pts = [(times[0], vm_eq)]
        for i, d_r in enumerate(d_rets):
            vm_eq *= 1.0 + scale * d_r
            vm_pts.append((i + 1, vm_eq))
        vm_dd, _, _ = _max_dd_and_recovery_from_series(vm_pts)
        vm_net_pct = ((vm_eq / 10000.0) - 1.0) * 100.0

        return {
            "net_pct": round(net_pct, 2),
            "cagr_pct": round(cagr, 2),
            "max_dd_pct": round(max_dd, 2),
            "ann_vol_pct": round(ann_vol, 2),
            "sharpe_ann": round(sharpe, 2),
            "calmar_ann": round(calmar_ann, 2),
            "vol_match_scale": round(scale, 3),
            "vol_matched_net_pct": round(vm_net_pct, 2),
            "vol_matched_max_dd_pct": round(vm_dd, 2),
        }

    out: dict[str, Any] = {}
    for wname, a_ms, b_ms in (("IS", is_start_ms, split_ms), ("OOS", split_ms, end_ms), ("FULL", is_start_ms, end_ms)):
        naive_res = run_instrumented_simulation(
            datasets,
            a_ms,
            b_ms,
            SimConfig(naive_donchian_only=True, enable_wick_sleeve=False),
            window_label=wname,
        )
        naive_c1 = compute_c1_metrics(naive_res, a_ms, b_ms)
        out[wname] = {
            "btc_buy_hold": _bh_series_metrics(["BTCUSDT"], a_ms, b_ms, v31_vols[wname]),
            "eq8_buy_hold": _bh_series_metrics(list(UNIVERSE), a_ms, b_ms, v31_vols[wname]),
            "naive_donchian24_ema": {
                "trades": naive_res["trades_count"],
                "net_pct": naive_c1["net_return_pct"],
                "pf": naive_c1["trade_stats"]["pf"],
                "expectancy_r": naive_c1["trade_stats"]["expectancy_r"],
                "max_dd_realized_pct": naive_c1["max_dd_realized_pct"],
                "max_dd_mtm_pct": naive_c1["max_dd_mtm_pct"],
                "ann_vol_pct": naive_c1["ann_vol_pct"],
                "sharpe_ann": naive_c1["sharpe_ann"],
                "calmar_ann_cagr_mtm": naive_c1["calmar_ann_cagr_mtm"],
            },
            "cash_no_trade": {"net_pct": 0.0, "max_dd_pct": 0.0, "sharpe_ann": 0.0},
        }
    return out


def compute_a03_diagnostics(
    datasets: dict[str, dict[str, Any]],
    is_start_ms: int,
    split_ms: int,
    end_ms: int,
) -> dict[str, Any]:
    """
    A-03 Parity Diagnostic: tests basket_4h with CircuitBreaker, macro_guard, smart 5x-20x leverage,
    and 15d vs 30d funding z-score window.
    """
    configs = {
        "parity_30d_funding": SimConfig(
            use_circuit_breaker=True,
            use_macro_guard=True,
            use_smart_leverage=True,
            funding_z_window=90,
        ),
        "parity_15d_funding_bug": SimConfig(
            use_circuit_breaker=True,
            use_macro_guard=True,
            use_smart_leverage=True,
            funding_z_window=45,
        ),
        "cb_only": SimConfig(use_circuit_breaker=True),
        "smart_lev_only": SimConfig(use_smart_leverage=True),
    }

    # Synthetic historical FOMC/CPI blackout dates (1st Friday NFP + mid-month CPI + ~45d FOMC) to test macro sensitivity
    synthetic_events = [
        {"name": f"SYNTH_MACRO_{m:02d}", "timestamp_utc": ts}
        for m, ts in enumerate(
            [
                "2025-12-10T19:00:00Z", "2025-12-18T13:30:00Z",
                "2026-01-14T13:30:00Z", "2026-01-28T19:00:00Z",
                "2026-02-11T13:30:00Z", "2026-03-18T18:00:00Z",
                "2026-04-10T12:30:00Z", "2026-04-29T18:00:00Z",
                "2026-05-13T12:30:00Z", "2026-06-17T18:00:00Z",
                "2026-07-15T12:30:00Z", "2026-07-29T18:00:00Z",
                "2026-08-12T12:30:00Z", "2026-09-16T18:00:00Z",
                "2026-10-14T12:30:00Z", "2026-10-28T18:00:00Z",
                "2026-11-12T13:30:00Z",
            ],
            start=1,
        )
    ]

    summary: dict[str, Any] = {}
    for label, cfg in configs.items():
        r_is = run_instrumented_simulation(datasets, is_start_ms, split_ms, cfg, window_label="IS")
        r_oos = run_instrumented_simulation(datasets, split_ms, end_ms, cfg, window_label="OOS")
        r_full = run_instrumented_simulation(datasets, is_start_ms, end_ms, cfg, window_label="FULL")
        c1_full = compute_c1_metrics(r_full, is_start_ms, end_ms)
        summary[label] = {
            "is": {"trades": r_is["trades_count"], "net_pct": r_is["net_pct"], "pf": r_is["pf"], "dd": r_is["max_dd"]},
            "oos": {"trades": r_oos["trades_count"], "net_pct": r_oos["net_pct"], "pf": r_oos["pf"], "dd": r_oos["max_dd"]},
            "full": {
                "trades": r_full["trades_count"],
                "net_pct": r_full["net_pct"],
                "pf": r_full["pf"],
                "dd_realized": r_full["max_dd"],
                "dd_mtm": r_full["max_dd_mtm"],
                "calmar_ann_cagr_mtm": c1_full["calmar_ann_cagr_mtm"],
                "expectancy_r": c1_full["trade_stats"]["expectancy_r"],
            },
            "_raw_full": r_full,
        }

    # Macro synthetic check
    r_synth = run_instrumented_simulation(
        datasets,
        is_start_ms,
        end_ms,
        SimConfig(use_circuit_breaker=True, use_macro_guard=True, use_smart_leverage=True, funding_z_window=90),
        window_label="FULL",
        calendar_events=synthetic_events,
    )
    summary["parity_with_synthetic_macro_events"] = {
        "full": {
            "trades": r_synth["trades_count"],
            "net_pct": r_synth["net_pct"],
            "pf": r_synth["pf"],
            "dd_realized": r_synth["max_dd"],
            "dd_mtm": r_synth["max_dd_mtm"],
        }
    }
    return summary
