# BTCPERP.OS v3.1 (`cta-wick-4h-v3.1`) — Comprehensive Quantitative Stress & Holdout Report

> **Audit Branch:** `audit/v3.1-hygiene` · **Ruleset:** `cta-wick-4h-v3.1` (**FROZEN**, zero engine edits) · **365d Parity Verified:** `True` · **Holdout Trial:** `#32` (`binance-4h-8coin-2023-2025-holdout`)
> **Artifacts:** [trade_ledger.csv](trade_ledger.csv) (`285` trades) · [daily_pnl_series.csv](daily_pnl_series.csv) · [holdout_2023_2025_ledger.csv](holdout_2023_2025_ledger.csv) (`794` trades) · [stress_suite_results.json](stress_suite_results.json)

---

## 1-Page Go / No-Go Executive Summary

### Final Verdict: **NO-GO FOR LIVE CAPITAL — CONDITIONAL PAPER / REMEDIATION ONLY**

| Audit Pillar | Status | Key Quantitative Evidence |
|---|---|---|
| **1. 365d Baseline & Bootstrap (10,000x)** | **FRAGILE** | 373d Net `+41.44%` (`PF 1.66`, `MTM DD 16.32%`). 7d-block bootstrap PF 95% CI `[0.75, 2.23]`, `P(PF<1)=14.7%`, Max DD p95/p99 `28.4% / 34.1%`; 52w cluster PF 95% CI `[0.70, 3.02]`. |
| **2. Outlier Concentration & Jackknife** | **FAIL** | Best 5 trades (`4 ETH + 1 SOL`) = `92.8%` of net profit; without them Full Net drops to `+2.98%` (`PF 1.05`). Dropping `ETHUSDT` cuts Full Net to `+16.02%` (`PF 1.30`). |
| **3. Universe-Selection Bias (Tier-2)** | **WARN** | Actual `ZEC+1000PEPE` Full Net `+41.44%` vs `Core-Only` `+39.25%`, `AVAX+DOGE` `+33.59%`, `AVAX+HYPE` `+34.99%`, `DOGE+HYPE` `+38.34%`. |
| **4. Execution Latency (+5m Cron & Open)** | **PASS** | `close_t`: `+41.44%` (`PF 1.66`) -> `+5m`: `+38.20%` (`PF 1.61`, drift `+0.71 bps`) -> `next_bar_open`: `+41.47%` (`PF 1.66`, drift `-0.01 bps`). |
| **5. Asymmetric Slippage & Break-Even** | **PASS** | Break-even 1-way sym: `A+B = 51.3 bps`, `CTA = 65.9 bps`, `WICK = 20.6 bps`. Stop-only BE (@3bps entry): `A+B = 89.0 bps`, `WICK = 51.2 bps`. |
| **6. Portfolio Heat & Risk Realism** | **WARN** | Net same-dir initial heat p95/max = `3.89% / 4.97%` (max stressed `12.18%`). A `3.5%` same-dir cap yields `+33.64%` (`PF 1.57`, `MTM DD 15.83%`, blocked `65` entries). |
| **7. Untouched Holdout (2023-01 to 2025-11)** | **PASS** | Trial #32 (`1065.0d`, `N=794`): Net `+125.14%` (`CAGR +32.07%`), `PF 1.52`, `Realized DD 11.28%`, `MTM DD 12.96%`, `E[R] +0.118R`; strictly non-overlapping (`2023-01..2025-11-19`): `+120.01%` (`PF 1.48`). |

### What Survives vs. What Breaks
- **What Survives:** Execution latency at `+5m` cron (`+38.20%`, `PF 1.61`) and `next_bar_open` (`+41.47%`, `PF 1.66`) preserves the signal. Combined break-even one-way slippage (`51.3 bps` symmetric; `89.0 bps` stop-only at `3 bps` entry) leaves clear margin over Core `3/5 bps` friction (`+37.92%`). In the **untouched 2023–2025 multi-year holdout** (`1065.0d`, `794` trades), the frozen system produced **`+125.14%`** (`CAGR +32.07%`, `PF 1.52`, `MTM DD 12.96%`; strictly non-overlapping `2023-01..2025-11-19`: `+120.01%`, `PF 1.48`).
- **What Breaks / Requires Remediation Before Live Capital:** (1) **Extreme outlier & asset concentration** on the 365d sample (`5` trades = `92.8%` of net profit; dropping `ETHUSDT` cuts Full Net to `+16.02%`); (2) **Sleeve B (`WICK`) fails standalone validation on the 2023–2025 holdout** (`279` trades, `PF 0.97`, `$-362.72`, `E[R] -0.001R`) while **Sleeve A (`CTA`) carries the entire multi-year edge** (`515` trades, `PF 1.98`, `$+12877.02`, `t = +3.38`), and `WICK` also has thinner friction tolerance (`20.6 bps` sym BE vs CTA `65.9 bps`) and `ZEC` lost `-$602.54` (`PF 0.72`) in 2023–2025; (3) **Drawdown & heat budget breach:** true 4H MTM Max DD is `16.32%` (bootstrap p95 `28.4%`, `P(DD>=12%) = 87.0%`), exceeding the PRD `<12%` soak expectation, while net same-direction initial heat reaches `4.97%`; (4) **Confirmed `A-01` (`1.56R` pyramid stop), `A-03` (backtest-vs-paper CB/funding parity), and `A-07` (atomic persistence)** bugs in `engine/` must be remediated and verified in a clean PAPER soak.

### Final Readiness Assessment Matrix (Audit Plan §10E)

| Question | Status | Evidence |
|---|---|---|
| Reproducible historical results? | **PASS** | `engine/backtest/basket_4h.py` == `analysis/sim_harness.py` (`100%` exact parity on both 365d [`285` trades, `14144.48`] and 2023–2025 holdout [`794` trades, `22514.00`]); `code_hash` + Registry v2 enforced. |
| No-lookahead and causal alignment? | **PASS** | Indicators (`EMA50/150`, `ATR14`, `StochRSI`, `7d VP`, `Spot CVD`, `funding_z`) verified causal in `test_no_lookahead.py` & Phase A/B audit. |
| Realistic fill assumptions? | **NEEDS INVESTIGATION** | Strategy survives `+5m` latency (`PF 1.61`) and Core `3/5 bps` slip, but `basket_4h.py` / `paper_loop.py` still assume `close_t`, `1.5 bps` flat slip, `0 bps` pyramid add slip, and no open-gap stop fills (`8` gap stops on 365d). |
| Correct pyramid risk? | **FAIL** | Confirmed `A-01` bug: 50/30/20 adds do not move `trail_stop` to breakeven (`1.56R` gross theoretical risk). Offline BE-on-add remediation (`cta_move_sl_to_be_on_add`) changes 365d Net to `+3.29%` (`PF 1.06`). |
| Correct aggregate portfolio risk? | **FAIL** | Up to `7` concurrent slots (`5.5%` theoretical / `4.97%` observed same-dir initial heat); `88.4%` (`14d` bootstrap) prob of breaching PRD `12%` DD; `basket_4h.py` omits `CircuitBreaker`. |
| Funding and fee accuracy? | **NEEDS INVESTIGATION** | `0.10%` RT taker fee + exact 8h Binance funding in backtest, but `paper_loop.py` fetches `15d` funding for a `90`-point (`30d`) z-score (`A-03`) and funding cashflows pushed 3 WICK stops beyond `-1.0R`. |
| Correct exchange position behavior? | **NEEDS INVESTIGATION** | `basket_4h.py` / `paper_loop.py` allow simultaneous `sym` (`CTA`) + `sym:WICK` (`WICK`) virtual positions (`A-06`/`G1`), which collide in Binance One-Way Mode without Phase G position-ownership unification. |
| Reliable state recovery? | **FAIL** | Confirmed `A-07` & `A-03`: non-atomic `paper_state.json` write, no missed-bar catchup in `paper_loop.py`, SQLite does not own live paper positions yet. |
| PAPER signal parity? | **FAIL** | Confirmed `A-03` divergence across `CircuitBreaker` (`cb_locked` checked once before loop), `15d` vs `30d` funding window, `now_utc` vs bar-close ISO week, and interleaved vs batch exits. |
| Statistical edge supported? | **NEEDS INVESTIGATION** | Untouched 2023–2025 holdout is positive (`+125.14%`, `CAGR +32.07%`, `PF 1.52`), supporting trend-following viability; however 365d sample shows `DSR 14.6%–24.7%`, `PBO 44.3%`, `92.8%` 5-trade profit concentration, and thin `WICK` edge. |
| Ready for micro-LIVE consideration? | **FAIL** | **NO-GO.** Remediate `A-01`/`A-03`/`A-07`/Phase G One-Way ownership, apply `3.5%` same-dir heat cap, and complete a parity-verified clean PAPER soak first. |

---

## Phase C — 365d Baseline Recalculation, Block Bootstrap, Concentration & Jackknife

### C1. Portfolio, Sleeve & Symbol Summary (`373.00d` = `193.17d` IS + `179.83d` OOS)

| Slice | Trades | Win % | Net Return | CAGR | Trade PF | Daily MTM PF | Realized DD | MTM DD | Ann. Calmar (MTM) | `E[R]` (`t-stat`) | Ann. Sharpe |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **IS** (`193.17d`) | 154 | 18.8% | -3.51% | -6.52% | 0.892 | 0.929 | 10.26% | 12.77% | -0.51 | `-0.0179R` (`-0.15`) | -0.25 |
| **OOS** (`179.83d`) | 131 | 32.8% | +46.58% | +117.32% | 2.502 | 1.684 | 8.01% | 16.32% | 7.19 | `+0.4157R` (`+2.22`) | +2.04 |
| **FULL** (`373.0d`) | 285 | 25.3% | +41.44% | +40.40% | 1.664 | 1.360 | 10.26% | 16.32% | 2.48 | `+0.1814R` (`+1.69`) | +1.20 |

### C2. 10,000x Cross-Asset Block Bootstrap (Daily MTM Blocks & 52-Week Trade Clusters)

| Method (`10,000` resamples) | PF 90% CI | PF 95% CI | `P(PF < 1.0)` | Return 95% CI | `P(Ret < 0)` | Max DD `p50 / p95 / p99` | `P(DD >= 12%)` |
|---|---|---|---:|---|---:|---|---:|
| **Daily MTM `7d` (1w)** | `[0.835, 2.088]` | `[0.753, 2.233]` | 14.71% | `[-21.8%, +211.1%]` | 16.60% | `16.93% / 28.37% / 34.10%` | 87.02% |
| **Daily MTM `14d` (2w)** | `[0.851, 2.041]` | `[0.770, 2.180]` | 13.40% | `[-19.6%, +210.4%]` | 15.30% | `16.62% / 27.00% / 31.63%` | 88.37% |
| **Daily MTM `28d` (4w)** | `[0.849, 1.992]` | `[0.775, 2.112]` | 13.55% | `[-19.0%, +192.4%]` | 15.16% | `16.89% / 26.95% / 31.48%` | 91.34% |
| **Weekly Trade-Cluster (`52w`)** | `[0.817, 2.763]` | `[0.701, 3.020]` | 11.12% | `[-16.5%, +163.3%]` | 12.02% | `12.81% / 23.41% / 29.02%` *(realized)* | — |

### C3. Top-Trade Removal & Leave-One-Coin-Out Jackknife

| Removal / Jackknife Scenario | Trades | IS Net (PF) | OOS Net (PF) | FULL Net | FULL PF | MTM DD | Ann. Calmar | Delta vs Base |
|---|---:|---|---|---|---|---:|---:|---:|
| **Remove Best 1 Trade** *(post-hoc)* | 284 | — | — | +25.94% | 1.417 | — | — | -15.50% |
| **Remove Best 3 Trades** *(post-hoc)* | 282 | — | — | +11.33% | 1.199 | — | — | -30.11% |
| **Remove Best 5 Trades** *(post-hoc)* | 280 | — | — | +2.98% | 1.048 | — | — | -38.46% |
| **Remove Top 10% (29 Trades)** *(post-hoc)* | 256 | — | — | -35.03% | 0.245 | — | — | -76.47% |
| **Drop `BTCUSDT`** | 259 | -3.42% (0.88) | +40.19% (2.56) | +35.40% | 1.66 | 14.75% | 2.34 | -6.04% |
| **Drop `ETHUSDT`** | 260 | -3.78% (0.86) | +20.57% (1.77) | +16.02% | 1.30 | 14.41% | 1.09 | -25.42% |
| **Drop `SOLUSDT`** | 267 | -1.19% (0.96) | +37.63% (2.35) | +35.99% | 1.62 | 13.35% | 2.63 | -5.45% |
| **Drop `BNBUSDT`** | 262 | -5.32% (0.82) | +46.59% (2.63) | +38.79% | 1.69 | 15.93% | 2.37 | -2.65% |
| **Drop `XRPUSDT`** | 259 | -0.68% (0.98) | +47.16% (2.65) | +46.15% | 1.82 | 16.89% | 2.66 | +4.71% |
| **Drop `LINKUSDT`** | 263 | -2.23% (0.92) | +47.49% (2.75) | +44.20% | 1.79 | 14.06% | 3.06 | +2.76% |
| **Drop `ZECUSDT`** | 265 | -6.90% (0.78) | +44.46% (2.49) | +34.50% | 1.58 | 17.03% | 1.98 | -6.94% |
| **Drop `1000PEPEUSDT`** | 253 | -0.65% (0.98) | +47.16% (2.60) | +45.30% | 1.77 | 15.90% | 2.78 | +3.86% |
| **Core-Only (Drop `ZEC` & `1000PEPE`)** | 219 | -3.51% (0.87) | +45.21% (2.67) | +39.25% | 1.73 | 15.64% | 2.45 | -2.19% |

### C4 & C5. OOS Contamination (`DSR` / `PBO`), Rolling 6-Fold WF & Baselines

- **DSR (`Ann. SR = 1.2`, `skew = 6.392`, `kurt = 66.45`):** `N=15 -> 24.71%`, `N=20 -> 19.96%`, `N=30 -> 14.57%`. **CSCV PBO (`K=10, S=8`):** `44.29%`.

| Benchmark (`373d` FULL) | Net Return | Trade PF | Max DD (MTM) | Ann. Vol | Ann. Sharpe | Vol-Matched Net |
|---|---:|---:|---:|---:|---:|---:|
| **`cta-wick-4h-v3.1` (Frozen)** | +41.44% | 1.66 | 16.32% | 32.32% | +1.20 | +41.44% |
| **Basic Donchian-24 + EMA50/150** | +20.65% | 1.27 | 22.15% | 31.47% | +0.73 | — |
| **BTC Buy & Hold** | -32.55% | — | 41.67% | 44.26% | -0.65 | -23.57% |
| **Equal-Weight 8-Coin B&H** | -30.96% | — | 48.48% | 62.16% | -0.28 | -13.53% |

## Phase D — Sleeve Attribution, Conditional Gate Ablation & Universe-Selection Bias

### D1. Sleeve Attribution & Risk-Matched Comparison

- **Daily MTM Correlation (`A+NOT_PINNED_95` vs `WICK`):** `r = +0.6285`  | **7d Bootstrap `P(PF<1)`:** Sleeve A = `15.61%`, Sleeve B = `19.78%`.

| Configuration | Trades | IS Net (PF) | OOS Net (PF) | FULL Net | FULL PF | Realized DD | MTM DD | Ann. Calmar | Mean Init Heat | `E[R]` |
|---|---:|---|---|---|---|---:|---:|---:|---:|---:|
| **A: CTA (no NOT_PINNED_95)** | 196 | -5.09% (0.75) | +33.92% (2.58) | +26.97% | 1.66 | 7.29% | 14.31% | 1.84 | 1.19% | +0.166R |
| **A + NOT_PINNED_95 (v3.0)** | 178 | -3.11% (0.83) | +35.37% (2.87) | +31.16% | 1.85 | 7.15% | 14.88% | 2.04 | 1.06% | +0.203R |
| **B: WICK Standalone (0.5%)** | 107 | +0.11% (1.01) | +9.88% (2.09) | +10.00% | 1.43 | 5.45% | 6.64% | 1.47 | 0.28% | +0.145R |
| **B: WICK Standalone (1.0% matched)** | 107 | -0.42% (0.98) | +19.89% (2.03) | +19.38% | 1.40 | 10.65% | 12.86% | 1.47 | 0.55% | +0.145R |
| **A + B (Shared 3 Core Slots)** | 260 | -4.57% (0.85) | +40.39% (2.50) | +33.98% | 1.60 | 9.50% | 12.70% | 2.61 | 1.21% | +0.172R |
| **A + B (Independent Slots = v3.1)** | 285 | -3.51% (0.89) | +46.58% (2.50) | +41.44% | 1.66 | 10.26% | 16.32% | 2.48 | 1.33% | +0.181R |
| **A + B (Risk-Matched to A Mean Heat, x0.80)** | 285 | -2.61% (0.90) | +36.74% (2.56) | +33.17% | 1.68 | 8.26% | 13.68% | 2.36 | 1.06% | +0.181R |

### D2. Conditional Gate Rejection, Sole-Veto & Leave-One-Gate-Out Ablation

- **CTA Bar Scan (`1333` Donchian-24 directional triggers -> `454` pass all 6 gates):** `Outside 7d VAH/VAL` passes on **`92.42%`** of Donchian-24 breakouts (high structural overlap).

| Sleeve & Ablated Gate | Cond. Reject Rate | Sole-Veto Count | Trades (No Gate) | IS Net (PF) | OOS Net (PF) | FULL Net (PF) | MTM DD |
|---|---:|---:|---:|---|---|---|---|---:|
| **Baseline `v3.1` (All Gates Active)** | — | — | 285 | -3.51% (0.89) | +46.58% (2.50) | +41.44% (1.66) | 16.32% |
| **CTA: EMA50/150 Trend** | 41.49% | 229 | 364 | -5.52% (0.86) | +42.72% (2.14) | +34.85% (1.46) | 19.09% |
| **CTA: Volume >= 1.05x** | 10.95% | 28 | 288 | -3.22% (0.90) | +45.83% (2.45) | +41.13% (1.65) | 16.58% |
| **CTA: Spot 3-bar CVD** | 16.05% | 71 | 297 | -2.84% (0.92) | +48.51% (2.48) | +44.29% (1.66) | 17.27% |
| **CTA: Outside 7d VAH/VAL** | 7.58% | 20 | 294 | -3.93% (0.88) | +46.47% (2.45) | +40.71% (1.64) | 16.94% |
| **CTA: NOT_PINNED_95** | 28.28% | 151 | 303 | -5.45% (0.84) | +44.99% (2.34) | +36.94% (1.56) | 15.78% |
| **WICK: EMA50/150 Trend** | *(base filter)* | 125 | 340 | +2.03% (1.06) | +37.75% (1.92) | +37.21% (1.48) | 20.13% |
| **WICK: Range >= 0.9*ATR** | *(base filter)* | 235 | 356 | +0.59% (1.01) | +45.66% (2.08) | +46.52% (1.56) | 17.52% |
| **WICK: Wick Ratio >= 0.50** | 87.64% | 666 | 409 | +6.68% (1.14) | +51.78% (2.07) | +57.15% (1.58) | 17.73% |
| **WICK: Close Top/Bot 35%** | 63.81% | 81 | 332 | -8.30% (0.79) | +51.96% (2.42) | +39.35% (1.54) | 17.56% |
| **WICK: StochRSI Flush <=25/>=75** | 58.29% | 170 | 346 | -5.89% (0.86) | +52.78% (2.32) | +43.78% (1.55) | 19.47% |
| **WICK: Spot 2-bar CVD** | 45.49% | 163 | 353 | +1.66% (1.04) | +42.61% (2.04) | +43.98% (1.54) | 18.17% |

### D3 & D4. Parameter Stability (Report-Only)

| Parameter Sweep | Trades | IS Net (PF) | OOS Net (PF) | FULL Net | FULL PF | MTM DD |
|---|---:|---|---|---:|---:|---:|
| `not_pinned_90` | 273 | -5.57% (0.82) | +46.42% (2.63) | +37.41% | 1.66 | 15.57% |
| `not_pinned_93` | 277 | -7.05% (0.77) | +45.28% (2.55) | +35.03% | 1.60 | 15.57% |
| `not_pinned_95` | 285 | -3.51% (0.89) | +46.58% (2.50) | +41.44% | 1.66 | 16.32% |
| `not_pinned_97` | 292 | -4.67% (0.86) | +45.37% (2.43) | +38.43% | 1.60 | 16.50% |
| `wick_ratio_0.40` | 315 | +2.80% (1.08) | +42.50% (2.15) | +46.49% | 1.64 | 17.12% |
| `wick_ratio_0.50` | 285 | -3.51% (0.89) | +46.58% (2.50) | +41.44% | 1.66 | 16.32% |
| `wick_ratio_0.60` | 267 | -8.72% (0.71) | +48.25% (2.69) | +35.32% | 1.63 | 14.50% |
| `stoch_flush_20` | 271 | -1.49% (0.95) | +47.93% (2.63) | +45.72% | 1.77 | 15.64% |
| `stoch_flush_25` | 285 | -3.51% (0.89) | +46.58% (2.50) | +41.44% | 1.66 | 16.32% |
| `stoch_flush_30` | 292 | -1.20% (0.96) | +47.16% (2.46) | +45.39% | 1.68 | 16.60% |
| `wick_prev_bar_atr` | 282 | -8.11% (0.74) | +46.95% (2.53) | +35.03% | 1.59 | 16.32% |

### Universe-Selection Bias Check (Dropped Cached Satellites: `AVAX`, `DOGE`, `HYPE`)

- **Data Note:** `AVAXUSDT` (`2399/2399` perp/spot) and `DOGEUSDT` (`2399/2399`) have full Spot coverage; `HYPEUSDT` has `2399` Perp bars but only **`390` Spot bars** (`2026-09-24T08:00:00+00:00` onward), causing Spot CVD to evaluate to `0.0` (blocking entries) prior to `2026-09-24`.

| Satellite Basket Substitution | Sat Trades | Sat Net `$` | Total Trades | IS Net (PF) | OOS Net (PF) | FULL Net | FULL PF | MTM DD |
|---|---:|---:|---:|---|---|---:|---:|---:|
| `actual_ZEC_1000PEPE` | 71 | `$+135.88` | 285 | -3.51% (0.89) | +46.58% (2.50) | +41.44% | 1.66 | 16.32% |
| `sub_AVAX_DOGE` | 63 | `$-509.99` | 275 | -7.27% (0.77) | +44.06% (2.45) | +33.59% | 1.57 | 15.93% |
| `sub_AVAX_HYPE` | 41 | `$-397.13` | 256 | -6.34% (0.79) | +44.14% (2.46) | +34.99% | 1.60 | 15.51% |
| `sub_DOGE_HYPE` | 44 | `$-107.66` | 256 | -6.15% (0.80) | +47.41% (2.64) | +38.34% | 1.67 | 15.29% |
| `sub_all3_AVAX_DOGE_HYPE` | 67 | `$-575.51` | 279 | -7.27% (0.77) | +43.37% (2.38) | +32.95% | 1.55 | 15.75% |
| `core_only_no_satellites` | 0 | `$+0.00` | 219 | -3.51% (0.87) | +45.21% (2.67) | +39.25% | 1.73 | 15.64% |

**Single-Satellite Isolation (`6 Core + 1 Satellite`):**

| Single Satellite Added | Sat Trades | Sat Net `$` | Sat PF | Sat `E[R]` | Portfolio FULL Net (PF) |
|---|---:|---:|---:|---:|---|
| `ZECUSDT` | 36 | `$+408.66` | 1.84 | `+0.165R` | +45.30% (`PF 1.77`) |
| `1000PEPEUSDT` | 50 | `$-383.35` | 0.46 | `-0.201R` | +34.50% (`PF 1.58`) |
| `AVAXUSDT` | 36 | `$-341.44` | 0.35 | `-0.278R` | +34.86% (`PF 1.61`) |
| `DOGEUSDT` | 40 | `$-150.05` | 0.72 | `-0.180R` | +37.86% (`PF 1.67`) |
| `HYPEUSDT` | 8 | `$-17.20` | 0.86 | `+0.098R` | +39.83% (`PF 1.73`) |

## Phase E — Execution Realism (`E1` Latency, `E2` Asymmetric Slippage & Break-Even, `E4/E5` Intrabar & Triggers)

### E1. Signal-to-Fill Delay (`597` candidate signals cached via Binance 1m klines)

| Fill Mode | Trades | IS Net (PF) | OOS Net (PF) | FULL Net | FULL PF | MTM DD | `E[R]` | Mean / Med Drift (bps) | CTA / WICK Mean Drift |
|---|---:|---|---|---:|---:|---:|---:|---|---|
| `close_t` | 285 | -3.51% (0.89) | +46.58% (2.50) | +41.44% | 1.66 | 16.32% | +0.181R | `+0.00 / +0.00` | `+0.00 / +0.00` |
| `delay_1m` | 285 | -3.57% (0.89) | +45.50% (2.44) | +40.31% | 1.64 | 16.42% | +0.178R | `+1.55 / +0.00` | `+2.92 / -0.73` |
| `delay_5m` | 285 | -4.62% (0.86) | +44.90% (2.42) | +38.20% | 1.61 | 16.63% | +0.168R | `+0.71 / +1.58` | `+2.71 / -2.62` |
| `delay_5m_sig_stop` | 285 | -4.62% (0.86) | +44.45% (2.41) | +37.78% | 1.60 | 16.74% | +0.166R | `+0.71 / +1.58` | `+2.71 / -2.62` |
| `delay_15m` | 286 | -4.30% (0.87) | +41.41% (2.29) | +35.33% | 1.56 | 16.67% | +0.150R | `+0.04 / -2.65` | `+1.85 / -2.94` |
| `next_bar_open` | 285 | -3.49% (0.89) | +46.59% (2.50) | +41.47% | 1.66 | 16.32% | +0.181R | `-0.01 / -0.00` | `-0.02 / -0.00` |

### E2. Asymmetric Tiered Slippage Sweep & Break-Even Slippage per Sleeve

**Break-Even One-Way Slippage (`FULL 373d`):**

| Sleeve | Symmetric 1-Way BE (bps) | Stop-Only BE at `3.0 bps` Entry (bps) |
|---|---:|---:|
| `CTA_standalone` | **65.9 bps** | **122.4 bps** |
| `WICK_standalone` | **20.6 bps** | **51.2 bps** |
| `AB_combined_v31` | **51.3 bps** | **89.0 bps** |

**Universal Entry × Stop Slippage Matrix (`FULL 373d`):**

| Entry Slip (bps) | Stop Slip (bps) | IS Net (PF) | OOS Net (PF) | FULL Net | FULL PF | MTM DD | `E[R]` |
|---:|---:|---|---|---:|---:|---:|---:|
| 1.5 | 1.5 | -3.51% (0.89) | +46.58% (2.50) | +41.44% | 1.66 | 16.32% | +0.181R |
| 1.5 | 5.0 | -4.06% (0.88) | +44.86% (2.45) | +38.97% | 1.62 | 16.44% | +0.171R |
| 1.5 | 10.0 | -4.84% (0.85) | +42.51% (2.38) | +35.62% | 1.57 | 16.60% | +0.156R |
| 1.5 | 20.0 | -6.31% (0.81) | +38.18% (2.24) | +29.47% | 1.48 | 16.91% | +0.129R |
| 3.0 | 1.5 | -3.74% (0.89) | +45.79% (2.48) | +40.34% | 1.65 | 16.34% | +0.177R |
| 3.0 | 5.0 | -4.29% (0.87) | +44.10% (2.43) | +37.92% | 1.61 | 16.46% | +0.166R |
| 3.0 | 10.0 | -5.06% (0.84) | +41.80% (2.36) | +34.63% | 1.56 | 16.62% | +0.152R |
| 3.0 | 20.0 | -6.51% (0.80) | +37.54% (2.22) | +28.59% | 1.46 | 16.92% | +0.125R |
| 5.0 | 1.5 | -4.05% (0.88) | +44.77% (2.45) | +38.90% | 1.63 | 16.36% | +0.170R |
| 5.0 | 5.0 | -4.59% (0.86) | +43.12% (2.40) | +36.55% | 1.59 | 16.48% | +0.160R |
| 5.0 | 10.0 | -5.34% (0.84) | +40.87% (2.33) | +33.34% | 1.54 | 16.64% | +0.146R |
| 5.0 | 20.0 | -6.77% (0.79) | +36.71% (2.20) | +27.46% | 1.45 | 16.94% | +0.120R |
| 8.0 | 20.0 | -7.15% (0.78) | +35.51% (2.17) | +25.82% | 1.42 | 16.96% | +0.112R |

**Tier-2 (`ZECUSDT`, `1000PEPEUSDT`) Separate Slippage Grid (`8–15+ bps`) & Pyramid Add-Leg Slip:**

| Scenario | Core (Entry/Stop bps) | Tier-2 (Entry/Stop bps) | Add-Leg Slip | Sat Net `$` | FULL Net | FULL PF | MTM DD |
|---|---|---|---|---:|---:|---:|---:|
| `core_1.5_1.5__sat_8_8` | `1.5/1.5` | `8.0/8.0` | `False` | `$+99.48` | +40.99% | 1.66 | 16.34% |
| `core_1.5_1.5__sat_10_10` | `1.5/1.5` | `10.0/10.0` | `False` | `$+88.62` | +40.85% | 1.66 | 16.35% |
| `core_1.5_1.5__sat_12_12` | `1.5/1.5` | `12.0/12.0` | `False` | `$+77.89` | +40.71% | 1.65 | 16.36% |
| `core_1.5_1.5__sat_15_15` | `1.5/1.5` | `15.0/15.0` | `False` | `$+62.11` | +40.51% | 1.65 | 16.37% |
| `core_3_5__sat_8_15` | `3.0/5.0` | `8.0/15.0` | `False` | `$+79.32` | +37.39% | 1.60 | 16.48% |
| `core_3_5__sat_10_20` | `3.0/5.0` | `10.0/20.0` | `False` | `$+59.95` | +37.15% | 1.60 | 16.50% |
| `core_5_10__sat_10_20` | `5.0/10.0` | `10.0/20.0` | `False` | `$+61.77` | +32.84% | 1.53 | 16.66% |
| `core_3_5__sat_8_15_addslip` | `3.0/5.0` | `8.0/15.0` | `True` | `$+76.39` | +37.19% | 1.60 | 16.50% |

### E4 & E5. Intrabar Sequencing & Stop Trigger Semantics

- **Empirical 365d Intrabar Events:** Same-bar `add + stop` = **`0`**; same-bar multi-add (`+0.8R` & `+1.6R` in 1 bar) = **`2`**; bars opening past `trail_stop` = **`8`** (`-$21.05` extra gap shortfall).

| Intrabar Mode | Trades | IS Net (PF) | OOS Net (PF) | FULL Net | FULL PF | MTM DD |
|---|---:|---|---|---:|---:|---:|
| `frozen` | 285 | -3.51% (0.89) | +46.58% (2.50) | +41.44% | 1.66 | 16.32% |
| `conservative_stop_first` | 285 | -3.68% (0.89) | +46.53% (2.50) | +41.14% | 1.66 | 16.32% |
| `worst_case_add_then_stop` | 285 | -3.68% (0.89) | +46.53% (2.50) | +41.14% | 1.66 | 16.32% |

- **E5 Stop Trigger Semantics:** `basket_4h.py` & `paper_loop.py` trigger stops on **Perp OHLC `low`/`high` (last price)**, whereas Binance Futures defaults to `MARK_PRICE` (Spot index + basis). Across `285` stop-outs, Perp extreme wick dislocated past Spot extreme by median/p95/max = `0.0 / 11.74 / 754.17 bps` (Priority Majors p95 `9.35 bps`, Core Alts p95 `13.81 bps`, Satellites p95 `18.0 bps`).

## Phase F — Pyramid Risk, Portfolio Heat Audit & Pre-Registered Heat Caps

### F1. Pyramid Leg Decomposition (`178` CTA Trades) & Breakeven-on-Add Diagnostic

| CTA Legs Filled | Count | Win % | Net PnL | Min R | Avg R | Max R |
|---|---:|---:|---:|---:|---:|---:|
| `1_leg` | 112 | 2.7% | `$-2971.96` | `-0.501R` | `-0.284R` | `+0.067R` |
| `2_leg` | 37 | 24.3% | `$-679.68` | `-0.535R` | `-0.171R` | `+0.404R` |
| `3_leg` | 29 | 89.7% | `$+6784.78` | `-0.100R` | `+2.561R` | `+14.352R` |
- **Offline `A-01` Remediation Test (`move trail_stop to breakeven on Leg 2/3 fill`):** IS `-14.50%` (`PF 0.51`), OOS `+20.81%` (`PF 1.80`), FULL **`+3.29%`** (`PF 1.06`, `MTM DD 17.19%`) — vs `+41.44%` frozen.

### F2. Portfolio Heat Distribution & Pre-Registered Heat Caps (`3.0%`, `3.5%`, `4.0%`)

- **Observed Heat Across `2,239` 4H Bars (`mean / p95 / max`):** Total Initial Heat = `1.33% / 3.89% / 4.97%`; **Net Same-Direction Initial Heat** = **`1.28% / 3.89% / 4.97%`** (`>3.0%` on `13.2%` of bars, `>3.5%` on `7.2%`, `>4.0%` on `3.2%`); **Net Same-Direction Mark-to-Stop Heat** = `0.81% / 2.73% / 11.91%`; **Net Same-Direction Stressed Heat** = `1.44% / 4.65% / 12.18%`.

| Heat Cap Scenario | Trades | Blocked | IS Net (PF) | OOS Net (PF) | FULL Net | FULL PF | Realized DD | MTM DD | Ann. Calmar | Max Same-Dir Init Heat |
|---|---:|---:|---|---|---:|---:|---:|---:|---:|---:|
| **Uncapped Frozen `v3.1`** | 285 | 0 | -3.51% (0.89) | +46.58% (2.50) | +41.44% | 1.66 | 10.26% | 16.32% | 2.48 | 4.97% |
| `same_dir_cap_3.0pct` | 254 | 121 | +1.48% (1.05) | +33.39% (2.19) | +34.53% | 1.61 | 8.68% | 13.92% | 2.42 | 3.02% |
| `total_cap_3.0pct` | 251 | 129 | -0.03% (1.00) | +34.23% (2.24) | +34.19% | 1.62 | 9.15% | 12.76% | 2.61 | 3.02% |
| `same_dir_cap_3.5pct` | 268 | 65 | -1.82% (0.94) | +36.12% (2.23) | +33.64% | 1.57 | 9.80% | 15.83% | 2.07 | 3.51% |
| `total_cap_3.5pct` | 268 | 71 | -1.82% (0.94) | +37.78% (2.29) | +35.28% | 1.60 | 9.80% | 15.05% | 2.29 | 3.51% |
| `same_dir_cap_4.0pct` | 277 | 29 | -1.49% (0.95) | +38.00% (2.25) | +35.94% | 1.59 | 9.91% | 15.88% | 2.21 | 4.04% |
| `total_cap_4.0pct` | 275 | 30 | -1.49% (0.95) | +38.83% (2.30) | +36.76% | 1.61 | 9.91% | 14.22% | 2.52 | 4.04% |

### F3–F5. Satellite Risk Matrix, MTM Circuit Breaker & Leverage/MMR Safety

- **F3 Effective Risk (Normal / Crowded `|fr_z|>=1.5` / Macro Caution):** Core/Major CTA = `1.00% / 0.50% / 0.25%`; Satellite CTA = `0.50% / 0.25% / 0.125%`; Core/Major WICK = `0.50% / 0.25% / 0.125%`; Satellite WICK = `0.25% / 0.125% / 0.0625%` (single discount verified).
- **F4 Drawdown Controls (`-3%` daily / `3` consec losses):** Realized-only CB = `+45.80%` (`PF 1.75`, `MTM DD 16.32%`, `273` trades); MTM-aware CB = `+46.47%` (`PF 1.77`, `MTM DD 16.32%`, `272` trades).
- **F5 Smart Isolated Leverage vs. Binance MMR:**

| SL % | SL + 20 bps | Selected Lev | Model Liq (`0.4%` MMR) | `0.5%` MMR Liq (Safe?) | `1.0%` MMR Liq (Safe?) | `2.0%` MMR Liq (Safe?) |
|---:|---:|---:|---:|---|---|---|
| 1.5% | 1.70% | `20x` | 4.60% | 4.50% (`True`) | 4.00% (`True`) | 3.00% (`True`) |
| 3.0% | 3.20% | `20x` | 4.60% | 4.50% (`True`) | 4.00% (`True`) | 3.00% (`False`) |
| 5.0% | 5.20% | `13x` | 7.29% | 7.19% (`True`) | 6.69% (`True`) | 5.69% (`True`) |
| 8.0% | 8.20% | `8x` | 12.10% | 12.00% (`True`) | 11.50% (`True`) | 10.50% (`True`) |
| 12.0% | 12.20% | `5x` | 19.60% | 19.50% (`True`) | 19.00% (`True`) | 18.00% (`True`) |

## Untouched Multi-Year Holdout (`2023-01-01` to `2025-11-30`) — Single-Shot Execution

- **Registry Record:** Logged once to `data/trial_registry.jsonl` as **Trial `#32`** (`dataset_version: "binance-4h-8coin-2023-2025-holdout"`, `sha256: 6d275ba66c159217...`).
- **Window & Parity:** `2023-01-01T00:00:00+00:00` to `2025-11-30T23:59:59.999000+00:00` (**`1065.00 days`**); `100%` parity verified between `engine/backtest/basket_4h.py` and `analysis/sim_harness.py`. (`1000PEPEUSDT` begins at Binance listing `2023-05-05T16:00Z`; all 8 symbols have `0` Perp gaps and `0` missing Spot bars).

| Window / Slice | Trades | Win % | Net Return | CAGR | Trade PF | Realized DD | MTM DD | `E[R]` (`t-stat`) | Ann. Sharpe |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **Full Holdout (`2023-01-01 .. 2025-11-30`)** | 794 | 30.0% | +125.14% | +32.07% | 1.524 | 11.28% | 12.96% | `+0.1180R` (`+2.25`) | +1.53 |
| **Non-Overlapping (`2023-01-01 .. 2025-11-19`)** | 786 | — | +120.01% | +31.41% | 1.48 | — | 12.96% | — | — |
| **Calendar Year `2023`** | 246 | 27.6% | +58.01% *(MTM)* | — | 2.06 | — | 7.01% | `+0.193R` | — |
| **Calendar Year `2024`** | 290 | 30.7% | +6.78% *(MTM)* | — | 1.11 | — | 12.96% | `+0.033R` | — |
| **Calendar Year `2025`** | 258 | 31.4% | +33.44% *(MTM)* | — | 1.63 | — | 12.26% | `+0.142R` | — |

**Holdout Per-Sleeve & Per-Symbol Breakdown (`2023–2025`):**

| Bucket | Trades | Win % | PF | Net PnL | `E[R]` (`t-stat`) | Max Consec Loss |
|---|---:|---:|---:|---:|---:|---:|
| **Sleeve `CTA`** | 515 | 29.7% | 1.977 | `$+12877.02` | `+0.1823R` (`+3.38`) | 26 |
| **Sleeve `WICK`** | 279 | 30.5% | 0.966 | `$-362.72` | `-0.0006R` (`-0.01`) | 16 |
| `BTCUSDT` | 111 | 27.0% | 1.805 | `$+2981.71` | `+0.1808R` (`+1.21`) | 15 |
| `ETHUSDT` | 112 | 26.8% | 1.449 | `$+1797.79` | `+0.0995R` (`+0.78`) | 13 |
| `SOLUSDT` | 112 | 33.9% | 1.557 | `$+1999.76` | `+0.1508R` (`+1.01`) | 9 |
| `BNBUSDT` | 90 | 32.2% | 1.309 | `$+888.22` | `+0.0458R` (`+0.45`) | 10 |
| `XRPUSDT` | 82 | 34.1% | 1.417 | `$+1127.48` | `+0.0542R` (`+0.40`) | 7 |
| `LINKUSDT` | 89 | 36.0% | 2.167 | `$+3679.27` | `+0.4068R` (`+1.70`) | 7 |
| `ZECUSDT` | 106 | 17.9% | 0.723 | `$-602.54` | `-0.1445R` (`-1.42`) | 28 |
| `1000PEPEUSDT` | 92 | 34.8% | 1.385 | `$+642.61` | `+0.1759R` (`+1.17`) | 9 |

- **Holdout 10,000x Block Bootstrap (Annual 365d Horizon):** `7d` blocks: PF 95% CI `[0.893, 1.982]`, `P(PF<1)=7.76%`, `P(Losing Year)=8.85%`, Max DD p50/p95/p99 `11.5% / 20.7% / 25.3%`; `14d` blocks: PF 95% CI `[0.883, 1.950]`, `P(PF<1)=7.97%`, Max DD p95 `20.7%`.
- **Holdout Benchmarks (`2023-01-01 .. 2025-11-30`):** BTC Buy & Hold = `+446.43%` (`CAGR +78.97%`, `Max DD 34.36%`); 7-Coin Equal-Weight B&H (ex-1000PEPE) = `+545.15%` (`CAGR +89.45%`, `Max DD 53.84%`).
