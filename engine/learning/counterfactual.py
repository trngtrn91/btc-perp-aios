from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from engine.backtest.basket_4h import UNIVERSE, _causal_vp_va, load_4h_symbol
from engine.features.causal_smc import compute_causal_atr_pct, compute_ema_series
from engine.models import Candle, FundingPoint

ROOT = Path(__file__).resolve().parent.parent.parent
DATA_DIR = ROOT / "data"


def _simulate_single_counterfactual(
    perp: list[Candle],
    funding: list[FundingPoint],
    entry_idx: int,
    end_idx: int,
    is_long: bool,
    fee_rt: float = 0.0010,
    slip_one_way: float = 0.00015,
) -> tuple[float, int]:
    """
    Deterministic counterfactual R-multiple for any candidate signal at entry_idx,
    using the exact same 3.0x ATR Chandelier trailing stop, taker fees, slippage, and 8h funding.
    """
    b = perp[entry_idx]
    atr = b.close * (compute_causal_atr_pct(perp, entry_idx, 14) / 100.0)
    if atr <= 0:
        return 0.0, entry_idx + 1

    entry = b.close * (1.0 + slip_one_way if is_long else 1.0 - slip_one_way)
    sl_dist = max(b.close * 0.015, atr * 3.0)
    friction_px = entry * (fee_rt + 2.0 * slip_one_way)
    # Unit risk = 1.0R
    risk_unit_denom = sl_dist + friction_px
    trail_stop = entry - sl_dist if is_long else entry + sl_dist
    extreme = entry
    exit_idx = end_idx - 1
    exit_px = perp[exit_idx].close
    funding_pct = 0.0

    for j in range(entry_idx + 1, end_idx):
        bj = perp[j]
        prev_ms = perp[j - 1].close_time_ms
        for fp in funding:
            if prev_ms < fp.funding_time_ms <= bj.close_time_ms:
                funding_pct += -fp.funding_rate if is_long else fp.funding_rate

        if is_long:
            if bj.low <= trail_stop:
                exit_idx = j
                exit_px = trail_stop * (1.0 - slip_one_way)
                break
            if bj.high > extreme:
                extreme = bj.high
            ca = bj.close * (compute_causal_atr_pct(perp, j, 14) / 100.0)
            trail_stop = max(trail_stop, extreme - max(bj.close * 0.015, ca * 3.0))
        else:
            if bj.high >= trail_stop:
                exit_idx = j
                exit_px = trail_stop * (1.0 + slip_one_way)
                break
            if bj.low < extreme:
                extreme = bj.low
            ca = bj.close * (compute_causal_atr_pct(perp, j, 14) / 100.0)
            trail_stop = min(trail_stop, extreme + max(bj.close * 0.015, ca * 3.0))

    gross_move = (exit_px - entry) if is_long else (entry - exit_px)
    net_move = gross_move - (entry * fee_rt) + (entry * funding_pct)
    net_r = net_move / risk_unit_denom if risk_unit_denom > 0 else 0.0
    return net_r, exit_idx


def _bucket_stats(rs: list[float], global_mean: float, prior_n: float = 20.0) -> dict[str, Any]:
    n = len(rs)
    if n == 0:
        return {"n": 0, "win_pct": 0.0, "avg_r": 0.0, "shrunk_r": round(global_mean, 3), "t_stat": 0.0}
    mean_r = sum(rs) / n
    wins = sum(1 for r in rs if r > 0)
    var = sum((r - mean_r) ** 2 for r in rs) / max(1, n - 1)
    se = math.sqrt(var / n) if n > 1 and var > 0 else 0.0
    t_stat = (mean_r / se) if se > 0 else 0.0
    # Bayesian shrinkage toward global raw mean so small buckets cannot fool us
    shrunk = (n * mean_r + prior_n * global_mean) / (n + prior_n)
    return {
        "n": n,
        "win_pct": round((wins / n) * 100.0, 1),
        "avg_r": round(mean_r, 3),
        "shrunk_r": round(shrunk, 3),
        "t_stat": round(t_stat, 2),
    }


def run_counterfactual_audit(window: str = "full") -> dict[str, Any]:
    datasets = {sym: load_4h_symbol(sym, days=365) for sym in UNIVERSE}
    btc_perp = datasets["BTCUSDT"]["perp_4h"]
    split_idx = len(btc_perp) - 180 * 6
    is_start_ms = btc_perp[160].close_time_ms
    split_ms = btc_perp[split_idx].close_time_ms
    end_ms = btc_perp[-1].close_time_ms

    if window == "is":
        w_start, w_end = is_start_ms, split_ms
    elif window == "oos":
        w_start, w_end = split_ms, end_ms
    else:
        w_start, w_end = is_start_ms, end_ms

    candidates: list[dict[str, Any]] = []

    for sym, ds in datasets.items():
        perp: list[Candle] = ds["perp_4h"]
        spot_map = ds["spot_map"]
        funding: list[FundingPoint] = ds["funding"]
        closes = [c.close for c in perp]
        ema50 = compute_ema_series(closes, 50)
        ema150 = compute_ema_series(closes, 150)

        # Find end_idx for this window
        end_idx = len(perp)
        for k, c in enumerate(perp):
            if c.close_time_ms > w_end:
                end_idx = k
                break

        # Non-overlapping raw Donchian24 breakout candidates per coin (skip bars while prior raw trade open
        # so counterfactuals aren't inflated by 10 duplicate consecutive breakout bars)
        cooldown_until = 0
        for i in range(160, end_idx - 1):
            b = perp[i]
            if b.close_time_ms < w_start or i < cooldown_until:
                continue

            win = perp[i - 24 : i]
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
            g_macro = (is_long and ema50[i] > ema150[i]) or ((not is_long) and ema50[i] < ema150[i])
            g_vol = b.volume >= (sum(c.volume for c in win) / len(win)) * 1.05

            sbs = [
                spot_map[perp[k].open_time_ms]
                for k in range(i - 2, i + 1)
                if perp[k].open_time_ms in spot_map
            ]
            sv = sum(x.volume for x in sbs)
            si = sum(x.cvd_delta for x in sbs) / sv if sv > 0 else 0.0
            g_spot = (si > 0.0) if is_long else (si < 0.0)

            vah, val = _causal_vp_va(perp, i, lookback=42, bins=28)
            g_va = (b.close > vah) if is_long else (b.close < val)

            cf_r, exit_idx = _simulate_single_counterfactual(perp, funding, i, end_idx, is_long)
            cooldown_until = exit_idx + 1

            candidates.append(
                {
                    "symbol": sym,
                    "timestamp_ms": b.close_time_ms,
                    "direction": d,
                    "cf_r": cf_r,
                    "gates": {
                        "macro_ema": g_macro,
                        "vol_expansion": g_vol,
                        "spot_cvd": g_spot,
                        "outside_va": g_va,
                    },
                    "passed_all_signal_gates": (g_macro and g_vol and g_spot and g_va),
                }
            )

    all_rs = [c["cf_r"] for c in candidates]
    global_mean = sum(all_rs) / len(all_rs) if all_rs else 0.0
    passed_rs = [c["cf_r"] for c in candidates if c["passed_all_signal_gates"]]
    vetoed_any_rs = [c["cf_r"] for c in candidates if not c["passed_all_signal_gates"]]

    gate_audit: dict[str, Any] = {}
    for gname in ("macro_ema", "vol_expansion", "spot_cvd", "outside_va"):
        failed_rs = [c["cf_r"] for c in candidates if not c["gates"][gname]]
        passed_g_rs = [c["cf_r"] for c in candidates if c["gates"][gname]]
        # Sole blocker: failed ONLY this gate (passed the other 3!)
        sole_rs = [
            c["cf_r"]
            for c in candidates
            if (not c["gates"][gname])
            and all(c["gates"][other] for other in ("macro_ema", "vol_expansion", "spot_cvd", "outside_va") if other != gname)
        ]
        f_st = _bucket_stats(failed_rs, global_mean)
        p_st = _bucket_stats(passed_g_rs, global_mean)
        s_st = _bucket_stats(sole_rs, global_mean)

        if f_st["avg_r"] < 0 and p_st["avg_r"] > f_st["avg_r"] + 0.05:
            verdict = "SAVING MONEY"
        elif f_st["avg_r"] > p_st["avg_r"] + 0.05:
            verdict = "BLOCKING WINNERS"
        else:
            verdict = "NEUTRAL / THIN"

        gate_audit[gname] = {
            "verdict": verdict,
            "failed_gate": f_st,
            "passed_gate": p_st,
            "sole_blocker": s_st,
            "edge_lift_r": round(p_st["avg_r"] - f_st["avg_r"], 3),
        }

    return {
        "window": window,
        "all_raw_breakouts": _bucket_stats(all_rs, global_mean),
        "passed_all_4_gates": _bucket_stats(passed_rs, global_mean),
        "vetoed_by_any_gate": _bucket_stats(vetoed_any_rs, global_mean),
        "gate_audit": gate_audit,
    }


def main() -> None:
    report = {}
    for w in ("is", "oos", "full"):
        res = run_counterfactual_audit(w)
        report[w] = res
        raw = res["all_raw_breakouts"]
        pas = res["passed_all_4_gates"]
        vet = res["vetoed_by_any_gate"]
        print(f"\n=== COUNTERFACTUAL GATE AUDIT ({w.upper()}) ===")
        print(f"  ALL RAW BREAKOUTS : N={raw['n']:<3} Win={raw['win_pct']:>4.1f}% AvgR={raw['avg_r']:>+6.3f} (t={raw['t_stat']:>+5.2f})")
        print(f"  PASSED ALL 4 GATES: N={pas['n']:<3} Win={pas['win_pct']:>4.1f}% AvgR={pas['avg_r']:>+6.3f} ShrunkR={pas['shrunk_r']:>+6.3f} (t={pas['t_stat']:>+5.2f})")
        print(f"  VETOED BY ANY GATE: N={vet['n']:<3} Win={vet['win_pct']:>4.1f}% AvgR={vet['avg_r']:>+6.3f} ShrunkR={vet['shrunk_r']:>+6.3f}")
        print(f"  {'GATE':<15} | {'VERDICT':<16} | {'VETOED (N / AvgR)':<20} | {'PASSED (N / AvgR)':<20} | {'LIFT (R)':<8} | SOLE BLOCKER")
        print("  " + "-" * 102)
        for g, info in res["gate_audit"].items():
            f, p, s = info["failed_gate"], info["passed_gate"], info["sole_blocker"]
            print(
                f"  {g:<15} | {info['verdict']:<16} | N={f['n']:<3} {f['avg_r']:>+6.3f}R        | "
                f"N={p['n']:<3} {p['avg_r']:>+6.3f}R        | {info['edge_lift_r']:>+6.3f}R | N={s['n']:<2} {s['avg_r']:>+6.3f}R"
            )

    (DATA_DIR / "counterfactual_gate_audit.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
