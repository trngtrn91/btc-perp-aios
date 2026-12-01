# BTCPERP.OS v3.1 — Phase C Statistical & Quantitative Audit Report

> **Audit Branch:** `audit/v3.1-hygiene` · **Baseline Tag:** `v3.1` (`3fdf035`) · **Ruleset Status:** `cta-wick-4h-v3.1` **FROZEN**  
> **Dataset:** `binance-4h-8coin-365d` (`sha256: 61be4c88...c3acdf`) · **Exact Window:** `2025-11-19T12:00Z` to `2026-11-27T12:00Z` (`373.00d` = `193.17d` IS + `179.83d` OOS)  
> **Artifacts:** [trade_ledger.csv](trade_ledger.csv) (`285` trades) · [daily_pnl_series.csv](daily_pnl_series.csv) (`374` days) · [phase_c_results.json](phase_c_results.json) · [run_phase_c.py](run_phase_c.py)

---

## Executive Summary & Statistical Verdict

**Statistical Verdict: INSUFFICIENT EVIDENCE OF A ROBUST, STANDALONE EDGE — HIGH CONCENTRATION & SELECTION-BIAS RISK.**

While `cta-wick-4h-v3.1` reproduces `+41.44%` net return (`PF 1.664`, `285` trades) deterministically (`100%` parity verified between `engine/backtest/basket_4h.py` and `analysis/sim_harness.py`), quantitative decomposition reveals that the headline edge is **statistically fragile** and driven overwhelmingly by a single 4-week ETH-led expansion regime (`Aug 2026`):

1. **Trade-Level Edge Is Thin (`t = 1.69` naive):** Mean trade R is `+0.1814R` (`SE = 0.1071R`) across `285` trades, and trades are **cross-sectionally dependent** (mean `1.83` same-direction positions, max `7`). Deflating the annualized Sharpe (`1.20`, daily skew `+6.39`, kurtosis `66.45`) for `N = 15–30` independent looks yields **Deflated Sharpe Ratio (DSR) = `24.7%` (`N=15`) down to `14.6%` (`N=30`)** — well below statistical significance.
2. **Extreme Outlier Concentration:** **5 trades (`4 ETHUSDT + 1 SOLUSDT`) account for `92.75%` of total net profit** (`$3,843.81` of `$4,144.48`). Removing those 5 trades drops Full-year return to **`+2.98%` (`PF 1.048`)**. Removing the top 10% (`29` trades) collapses the remaining `256` trades to **`-35.03%` (`PF 0.245`)**. One coin (`ETHUSDT`) generated `+$2,740.17` (`66.1%` of all net PnL); `1000PEPEUSDT` lost `-$336.14` (`PF 0.404`).
3. **True Mark-to-Market Drawdown Exceeds Soak Threshold:** Closed-trade realized Max DD is `10.26%`, but true 4H mark-to-market Max DD is **`16.32%`** with a **`119.7`-day** recovery period. Across 10,000 moving-block bootstrap resamples (`7d / 14d / 28d` contiguous blocks), median MTM Max DD is **`16.6%–16.9%`** (`95th pct = 27.0%–28.4%`, `99th pct = 31.5%–34.1%`), **`P(Daily PF < 1.0) = 13.4%–14.7%`**, **`P(Losing Year) = 15.2%–16.6%`**, and **`P(Max DD >= 12% PRD soak limit) = 87.0%–91.3%`**.
4. **OOS Contamination & Overfitting (`PBO = 44.3%`):** Historical OOS (`+46.58%`) was used to select features across `>= 17` documented experiments and is no longer an untouched holdout. Combinatorially Symmetric Cross-Validation (`CSCV`, `K=10` variants, `S=8` blocks, `70` splits) yields **`PBO = 44.29%`**.
5. **Trend Regime vs. Gate Alpha:** A naive `Donchian-24 + EMA50/150` baseline (zero Vol/CVD/VP/StochRSI gates, zero WICK, zero pyramid) produces `+20.65%` (`PF 1.268`, `-10.24%` IS / `+34.69%` OOS), proving the underlying IS-to-OOS performance swing is dominated by market regime while the extra v3.1 gates/WICK/pyramid added `+20.79pp` on this specific 373d sample.

---

## C1. Exact Formula Definitions & Performance Recalculation

### Explicit Formula Definitions
- **Window & Annualization:** Exact span `D = (end_ms - start_ms) / 86,400,000` (`IS = 193.17d`, `OOS = 179.83d`, `FULL = 373.00d`), `ann_factor = 365.0 / D`.
- **Net Return & CAGR:** `Net% = (Equity_end / Equity_start - 1) * 100`; `CAGR% = ((Equity_end / Equity_start)^(365 / D) - 1) * 100`.
- **Profit Factor (Trade-Level):** `PF = sum(net_pnl_i for net_pnl_i > 0) / abs(sum(net_pnl_i for net_pnl_i <= 0))`.
- **Daily MTM Profit Factor:** `Daily_MTM_PF = sum(mtm_pnl_d > 0) / abs(sum(mtm_pnl_d < 0))`.
- **Trade-Level Expectancy (Actual R):** `E[R] = (1/N) * sum(net_r_exact_i)`, where `net_r_exact_i = net_pnl_i / actual_risk_usdt_i` (using each trade's actual `risk_usdt`, not an assumed average risk %). Average actual risk was `0.686%` of entry equity; sum of `net_r_exact` = `+51.69R`.
- **Naive t-stat:** `t = E[R] / (SD(R) / sqrt(N))` (assumes independence; effective `N_eff` is smaller due to simultaneous crypto positions).
- **Drawdown & Recovery:** `DD(t) = (max_{s<=t} Equity(s) - Equity(t)) / max_{s<=t} Equity(s) * 100`. Computed separately on closed-trade realized equity (`Realized DD`) and 4H mark-to-market equity (`MTM DD`, marking open positions to `close[t]` net of accrued fees and funding). Recovery duration is the longest elapsed time from a peak to its subsequent new high.
- **Calmar:** Contrasts `Calmar_raw = Net% / MaxDD_realized` (used in `basket_4h.py`) with `Calmar_ann_realized = CAGR% / MaxDD_realized` and `Calmar_ann_MTM = CAGR% / MaxDD_mtm`.
- **Volatility, Sharpe & Sortino:** Computed on `374` daily UTC MTM returns `r_d`: `Ann_Vol% = SD(r_d) * sqrt(365) * 100`; `Sharpe = (mean(r_d) / SD(r_d)) * sqrt(365)`; `Sortino = (mean(r_d) / sqrt(mean(min(0, r_d)^2))) * sqrt(365)` (`Rf = 0`).

### Portfolio Performance (`IS` vs `OOS` vs `FULL`)

| Metric | IS (`193.17d`) | OOS (`179.83d`) | FULL (`373.00d`) |
|---|---:|---:|---:|
| **Trades (`N`)** | `154` | `131` | `285` |
| **Net Return (%)** | `-3.51%` | `+46.58%` | `+41.44%` |
| **CAGR (%)** | `-6.52%` | `+117.32%` | `+40.40%` |
| **Trade Profit Factor** | `0.892` | `2.502` | `1.664` |
| **Daily MTM Profit Factor** | `0.929` | `1.684` | `1.360` |
| **Win Rate (%)** | `18.83%` | `32.82%` | `25.26%` |
| **Expectancy (Actual `E[R]`)** | `-0.0179R` | `+0.4157R` | **`+0.1814R`** |
| **SE(R) / Naive t-stat** | `0.1161R` / `-0.15` | `0.1872R` / `+2.22` | `0.1071R` / `+1.69` |
| **Avg Win R / Avg Loss R** | `+1.8786R` / `-0.4579R` | `+2.1446R` / `-0.4291R` | `+2.0375R` / `-0.4460R` |
| **Median Trade R** | `-0.2933R` | `-0.2562R` | `-0.2728R` |
| **Max Consecutive Losses** | `16` | `11` | `16` |
| **Max DD (Realized Trade Close)** | `10.26%` | `8.01%` | `10.26%` |
| **Max DD (4H Mark-to-Market)** | **`12.77%`** | **`16.32%`** | **`16.32%`** |
| **Max Recovery (Realized / MTM)** | `113.5d` / `114.7d` | `61.0d` / `97.3d` | `121.2d` / **`119.7d`** |
| **Annualized Daily Vol (%)** | `19.25%` | `41.89%` | `32.32%` |
| **Sharpe / Sortino (Ann.)** | `-0.25` / `-0.45` | `+2.04` / `+6.11` | **`+1.20` / `+3.11`** |
| **Calmar (Raw in `basket_4h.py`)** | `-0.34` | `5.81` | `4.04` |
| **Calmar (Ann. CAGR / Realized DD)** | `-0.64` | `14.64` | `3.94` |
| **Calmar (Ann. CAGR / MTM DD)** | `-0.51` | `7.19` | **`2.48`** |
| **Total Fees / Net Funding** | `$184.24` / `-$10.62` | `$242.41` / `-$44.90` | `$418.22` / `-$53.92` |

### Per-Sleeve Breakdown (IS / OOS / FULL)

| Sleeve & Window | Trades | Win % | PF | Net PnL | `E[R]` (`t-stat`) | Avg Win R / Loss R | Median R | Max Consec Loss |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **CTA — IS** | `93` | `16.13%` | `0.815` | `-$345.00` | `+0.0091R` (`+0.09`) | `+1.4825R` / `-0.2742R` | `-0.2157R` | `20` |
| **CTA — OOS** | `85` | `27.06%` | `2.801` | `+$3,604.48` | `+0.4156R` (`+1.98`) | `+2.3410R` / `-0.2987R` | `-0.2562R` | `21` |
| **CTA — FULL** | `178` | `21.35%` | `1.826` | `+$3,133.14` | `+0.2032R` (`+1.79`) | `+2.0021R` / `-0.2850R` | `-0.2297R` | `21` |
| **WICK — IS** | `61` | `22.95%` | `0.996` | `-$5.51` | `-0.0592R` (`-0.23`) | `+2.3030R` / `-0.7628R` | `-0.8055R` | `13` |
| **WICK — OOS** | `46` | `43.48%` | `1.958` | `+$1,053.79` | `+0.4158R` (`+1.13`) | `+1.9188R` / `-0.7403R` | `-0.2566R` | `5` |
| **WICK — FULL** | `107` | `31.78%` | `1.413` | `+$1,011.34` | `+0.1450R` (`+0.68`) | `+2.0770R` / `-0.7548R` | `-0.5065R` | `13` |

### Per-Symbol Breakdown (`FULL 373d`)

| Symbol | Tier | Trades | Win % | PF | Net PnL | `E[R]` (`t-stat`) | Max Consec Loss |
|---|---|---:|---:|---:|---:|---:|---:|
| `ETHUSDT` | Priority Major | `45` | `26.67%` | `3.628` | **`+$2,740.17`** | `+0.8421R` (`+1.54`) | `8` |
| `SOLUSDT` | Core Alt | `31` | `38.71%` | `2.103` | `+$746.69` | `+0.3287R` (`+1.34`) | `6` |
| `ZECUSDT` | Satellite | `32` | `28.12%` | `2.153` | `+$472.02` | `+0.2236R` (`+0.85`) | `7` |
| `BTCUSDT` | Priority Major | `45` | `24.44%` | `1.352` | `+$416.93` | `+0.0710R` (`+0.40`) | `11` |
| `LINKUSDT` | Core Alt | `24` | `25.00%` | `1.185` | `+$125.87` | `-0.0016R` (`-0.01`) | `8` |
| `XRPUSDT` | Core Alt | `37` | `24.32%` | `1.004` | `+$3.70` | `+0.0031R` (`+0.02`) | `7` |
| `BNBUSDT` | Core Alt | `32` | `21.88%` | `0.968` | `-$24.74` | `+0.0762R` (`+0.38`) | `10` |
| `1000PEPEUSDT` | Satellite | `39` | `15.38%` | `0.404` | **`-$336.14`** | `-0.2372R` (`-1.86`) | `10` |

### Monthly PnL (`FULL 373d`, Realized & MTM)

| Month | Trades | Win % | Realized PnL | MTM PnL | MTM Return % |
|---|---:|---:|---:|---:|---:|
| `2025-11` | `8` | `25.0%` | `-$37.83` | `-$39.52` | `-0.40%` |
| `2025-12` | `25` | `16.0%` | `-$312.72` | `-$324.30` | `-3.26%` |
| `2026-01` | `25` | `4.0%` | `-$671.52` | `-$126.34` | `-1.31%` |
| `2026-02` | `23` | `39.1%` | `+$1,312.77` | `+$776.93` | `+8.17%` |
| `2026-03` | `24` | `4.2%` | `-$529.11` | `-$525.18` | `-5.11%` |
| `2026-04` | `20` | `35.0%` | `+$54.01` | `+$43.63` | `+0.45%` |
| `2026-05` | `29` | `17.2%` | `-$166.11` | `-$155.74` | `-1.59%` |
| `2026-06` | `19` | `68.4%` | `+$1,289.23` | `+$1,277.08` | `+13.23%` |
| `2026-07` | `23` | `17.4%` | `-$362.74` | `-$183.69` | `-1.68%` |
| `2026-08` | `26` | `38.5%` | **`+$3,691.95`** | **`+$3,519.94`** | **`+32.77%`** |
| `2026-09` | `21` | `28.6%` | `-$159.37` | `-$154.27` | `-1.08%` |
| `2026-10` | `19` | `10.5%` | `-$734.68` | `-$577.89` | `-4.10%` |
| `2026-11` | `23` | `34.8%` | `+$770.61` | `+$613.82` | `+4.54%` |

---

## C2. Statistical Dependence & Block-Bootstrap (`10,000` Resamples)

Because simultaneous positions across correlated coins violate i.i.d. trade assumptions, we constructed the portfolio-level daily MTM return series (`374` UTC days, preserving cross-sectional co-movement) and ran `10,000` moving-block bootstrap resamples (`seed=42`) reconstructing `365`-day equity curves across **1-week (`7d`)**, **2-week (`14d`)**, and **4-week (`28d`)** contiguous blocks, plus a `52`-week trade-cluster bootstrap (`54` source ISO weeks):

| Bootstrap Method | PF 90% CI | PF 95% CI | `P(PF < 1.0)` | Return 95% CI | `P(Return < 0)` | Max DD `p50 / p95 / p99` | `P(DD >= 12%)` | `P(DD >= 20%)` |
|---|---|---|---:|---|---:|---|---:|---:|
| **Daily MTM `7d` blocks** | `[0.835, 2.088]` | `[0.753, 2.233]` | **`14.71%`** | `[-21.83%, +211.07%]` | **`16.60%`** | `16.93% / 28.37% / 34.10%` | **`87.02%`** | `30.68%` |
| **Daily MTM `14d` blocks** | `[0.851, 2.041]` | `[0.770, 2.180]` | **`13.40%`** | `[-19.55%, +210.45%]` | **`15.30%`** | `16.62% / 27.00% / 31.63%` | **`88.37%`** | `27.51%` |
| **Daily MTM `28d` blocks** | `[0.849, 1.992]` | `[0.775, 2.112]` | **`13.55%`** | `[-19.04%, +192.38%]` | **`15.16%`** | `16.89% / 26.95% / 31.48%` | **`91.34%`** | `28.18%` |
| **Weekly Trade-Cluster (`52w`)** | `[0.805, 2.768]` | `[0.687, 2.990]` | **`12.06%`** | `[-17.01%, +161.61%]` | **`12.84%`** | *(realized trade clusters)* | — | — |

- **Additional DD Breach Probabilities (`7d / 14d / 28d`):** `P(DD >= 10%) = 96.1% / 97.4% / 98.5%`; `P(DD >= 15%) = 65.0% / 64.3% / 66.9%`; `P(DD >= 25%) = 11.3% / 8.7% / 8.7%`.
- **Bootstrap Limitations:** The source dataset is a single `373`-day sample (`~53` non-overlapping weeks / `~13` 4-week blocks), which contains only one major expansion cluster (`Aug 2026`). Bootstrap cannot generate market regimes (e.g., prolonged 2022-style bear chop or flash-crash gaps) absent from `2025-11..2026-11`, and overlapping block sampling understates uncertainty in tail-event frequency. Even so, an `~87%–91%` probability of breaching the PRD's `<12%` drawdown threshold proves that a `<12%` live DD expectation is unrealistic without heat caps or reduced risk.

---

## C3. Concentration, Direction Stacking, Correlation & Exposure

### Top-Trade & OOS-Week Concentration
| Slice Removed | Trades Removed | Share of Net Profit | Share of Gross Profit | Remaining Net Return (Additive / Compounded) | Remaining PF |
|---|---|---:|---:|---:|---:|
| **Best 1 Trade** (`b4h_0218` ETH CTA, `+$1,543`, `+14.35R`) | `1` | **`37.23%`** | `14.85%` | `+26.01%` / `+25.94%` | `1.417` |
| **Best 3 Trades** (`b4h_0218`, `b4h_0217`, `b4h_0064` — all `ETHUSDT`) | `3` | **`70.09%`** | `27.96%` | `+12.40%` / `+11.33%` | `1.199` |
| **Best 5 Trades** (`4 ETHUSDT + 1 SOLUSDT`) | `5` | **`92.75%`** | `37.00%` | `+3.01%` / **`+2.98%`** | **`1.048`** |
| **Top 10% Trades** | `29` | **`213.72%`** | `85.26%` | `-47.13%` / **`-35.03%`** | **`0.245`** |

- **Best 4 OOS Weeks:** Top 4 individual OOS ISO weeks (`2026-W34`: `+$3,638.34`, `2026-W23`: `+$1,062.57`, `2026-W46`: `+$860.93`, `2026-W26`: `+$397.95`) generated `+$5,959.80` = **`132.59%`** of total OOS MTM PnL (`+$4,494.99` in continuous full-year run). The single best contiguous 28-day window (`2026-07-25` to `2026-08-22`) generated `+$5,305.27` = **`118.03%`** of OOS MTM PnL.

### Same-Direction Stacking, Correlation Regimes & Portfolio Heat (`2,239` 4H Bars)

| Regime / Metric | Bars (% Time) | MTM PnL | Share of Total MTM PnL | 4H Bar PF | Worst Single 4H Bar |
|---|---:|---:|---:|---:|---:|
| `0` open positions (flat) | `425` (`19.0%`) | `-$1,822.69` | `-43.98%` | `0.00` | `-$307.17` |
| `1–2` same-direction positions | `1,200` (`53.6%`) | `-$3,574.09` | `-86.24%` | `0.63` | `-$279.27` |
| **`>= 3` same-direction positions** | `614` (`27.4%`) | **`+$9,541.27`** | **`+230.22%`** | `1.75` | **`-$1,228.58`** |
| **`>= 4` same-direction positions** | `351` (`15.7%`) | **`+$9,990.36`** | **`+241.05%`** | `2.24` | `-$317.30` |
| **High-Corr `Q4` (`avg pairwise corr >= 0.804`)** | `550` (`25.0%`) | `+$479.99` | `+11.58%` | **`1.09`** | `-$226.36` |
| **Normal-Corr `Q1–Q3` (`corr < 0.804`)** | `1,647` (`75.0%`) | `+$3,657.66` | `+88.25%` | **`1.20`** | `-$1,228.58` |

*(Note: `0_flat` shows negative bar MTM PnL only on bars where a position opened and immediately incurred accrued exit fee / close-to-close slip before closing flat or when a trade closed at a loss on that bar.)*

- **Exposure & Heat Distribution (`mean / p95 / max`):**
  - Concurrent open positions: `1.92 / 5.0 / 7.0`
  - Same-direction open positions: `1.83 / 5.0 / 7.0`
  - Gross notional (% equity): `25.04% / 74.41% / 164.87%`
  - Initial risk heat (% equity): `1.33% / 3.89% / 4.97%`
  - Current mark-to-stop open heat (% equity): `0.83% / 2.74% / 11.91%`
  - Stressed heat (`20 bps` gap + pending adds): `1.49% / 4.66% / 12.18%`

---

## C4. OOS Contamination, Rolling Walk-Forward, DSR & CSCV PBO

### Experiment Lineage & Contamination Inventory
From [trial_registry.jsonl](file:///c:/Users/Admin/AIOS/ATV/btc-perp-aios/data/trial_registry.jsonl) (`31` total rows including Phase C A-03 diagnostic `#31`):
- **Historical v1 runs (`10` rows):** `3` identical deterministic reruns (`#3–#5`), `6` unique `config_hash` values (`7` distinct behaviors due to the `#6/#7` hash collision), all iterated after observing OOS (`#2–#10`).
- **Backfilled PRD §6.1 ablations (`2` rows) & §6.2 graveyard (`8` rows):** Brings total documented historical hypotheses/configs on this exact 365d dataset to **`>= 17` independent experiments** (plus pre-v2.0 tuning iterations).
- **Contamination Verdict:** The `2026-05-31 .. 2026-11-27` OOS slice is **contaminated** as an unbiased estimator. Future promotions require a **new untouched forward evaluation period (`post-2026-11-27`, minimum 90–180 days or >= 50 closed trades per sleeve)** under frozen rules.

### Rolling Chronological Walk-Forward (`6 x ~62d` Slices, Frozen v3.1)

| Fold | Period UTC | Trades | MTM Return % | Trade PF | MTM Max DD % | Ann. Sharpe |
|---:|---|---:|---:|---:|---:|---:|
| 1 | `2025-11-19 .. 2026-01-20` | `49` | `-7.04%` | `0.31` | `9.66%` | `-2.84` |
| 2 | `2026-01-20 .. 2026-03-23` | `50` | `+6.38%` | `1.54` | `9.67%` | `+2.01` |
| 3 | `2026-03-23 .. 2026-05-24` | `49` | `-1.17%` | `0.88` | `4.34%` | `-0.48` |
| 4 | `2026-05-24 .. 2026-07-25` | `43` | `+8.61%` | `2.26` | `6.16%` | `+2.22` |
| 5 | `2026-07-26 .. 2026-09-26` | `48` | **`+34.02%`** | **`4.45`** | `11.38%` | **`+4.06`** |
| 6 | `2026-09-26 .. 2026-11-27` | `46` | `-0.57%` | `0.93` | `6.83%` | `-0.12` |

### Deflated Sharpe Ratio (DSR) & CSCV PBO
- **DSR Assumptions:** `N_days = 374`, daily Sharpe `SR = 0.0627` (`Ann. SR = 1.20`), skewness `= +6.392`, kurtosis `= 66.45`, `SE(daily SR) = 0.0422`, standard null cross-trial Sharpe variance `Var(SR_0) = 1 / N_days`:
  - `N = 15` trials: `E[max SR_ann] = 1.75` -> `z = -0.684` -> **`DSR = 24.71%`**
  - `N = 20` trials: `E[max SR_ann] = 1.88` -> `z = -0.843` -> **`DSR = 19.96%`**
  - `N = 30` trials: `E[max SR_ann] = 2.05` -> `z = -1.055` -> **`DSR = 14.57%`**
- **CSCV PBO (`K = 10` variants, `S = 8` contiguous blocks, `70` balanced splits):**
  - Variants tested: `v3.1_frozen`, `v3.0_cta_only`, `wick_only_2slot`, `naive_donchian_ema`, `cta_2slot_cap`, `cta_4slot_cap`, `wick_1slot_cap`, `wick_3slot_cap`, `parity_cb_macro_lev`, `stress_3bps_slip`.
  - **`PBO = 44.29%`** (`median logit = +0.182`, `5th pct logit = -2.303`). `v3.1_frozen` was selected IS-best in `0.0%` of the 70 balanced half-splits. *(Limitation: CSCV evaluates 10 structural/slot variants rather than all 17+ historical rule experiments; true PBO across the full search space may be higher.)*

---

## C5. Baselines & Benchmarks (`IS`, `OOS`, `FULL`)

| Strategy / Benchmark | IS (`193d`) Net / MaxDD | OOS (`180d`) Net / MaxDD | FULL (`373d`) Net / MaxDD | FULL Ann. Vol / Sharpe | FULL Vol-Matched Net / DD |
|---|---:|---:|---:|---:|---:|
| **`cta-wick-4h-v3.1` (Frozen)** | `-3.51%` / `12.77%` MTM | `+46.58%` / `16.32%` MTM | **`+41.44%` / `16.32%` MTM** | `32.32%` / **`1.20`** | `+41.44%` / `16.32%` |
| **Basic Donchian-24 + EMA50/150** | `-10.24%` / `20.98%` MTM | `+34.69%` / `20.40%` MTM | `+20.65%` / `22.15%` MTM | `31.47%` / `0.73` | — *(31.5% ~ 32.3% vol)* |
| **BTC Buy & Hold** | `-19.44%` / `35.34%` | `-16.28%` / `34.57%` | `-32.55%` / `41.67%` | `44.26%` / `-0.65` | `-23.57%` / `29.93%` |
| **Equal-Weight 8-Coin B&H** | `-28.35%` / `44.56%` | `-5.04%` / `43.65%` | `-30.96%` / `48.48%` | `62.16%` / `-0.28` | `-13.53%` / `27.04%` |
| **Cash / No-Trade** | `0.00%` / `0.00%` | `0.00%` / `0.00%` | `0.00%` / `0.00%` | `0.00%` / `0.00` | `0.00%` / `0.00` |

---

## A-03 Diagnostic Run: Backtest vs. Paper Parity (Read-Only in `analysis/`)

Logged in `data/trial_registry.jsonl` as **Trial #31** (`cta-wick-4h-v3.1-a03-parity-diag`, `exploratory`):

| Variant | Trades | IS Net (PF / DD) | OOS Net (PF / DD) | FULL Net (PF) | Realized DD / MTM DD | `E[R]` |
|---|---:|---|---|---|---:|---:|
| **Frozen `basket_4h.py` Baseline** | `285` | `-3.51%` (`0.89` / `10.26%`) | `+46.58%` (`2.50` / `8.01%`) | `+41.44%` (`1.66`) | `10.26%` / `16.32%` | `+0.1814R` |
| **Parity-Aligned (`CB + Macro + 5x-20x Lev + 30d Funding`)** | `273` | `+0.05%` (`1.00` / `7.81%`) | `+45.73%` (`2.48` / `8.01%`) | **`+45.80%` (`1.75`)** | `8.01%` / `16.32%` | `+0.2153R` |
| **Parity w/ `15d` Funding Bug (`paper_loop.py` current)** | `273` | `+0.39%` (`1.01` / `7.81%`) | `+45.75%` (`2.49` / `7.63%`) | `+46.32%` (`1.77`) | `7.81%` / `15.97%` | `+0.2153R` |
| **Circuit Breaker Only** | `273` | `+0.05%` (`1.00` / `7.81%`) | `+45.73%` (`2.48` / `8.01%`) | `+45.80%` (`1.75`) | `8.01%` / `16.32%` | `+0.2153R` |
| **Smart `5x–20x` Leverage Only** | `285` | `-3.51%` (`0.89` / `10.26%`) | `+46.58%` (`2.50` / `8.01%`) | `+41.44%` (`1.66`) | `10.26%` / `16.32%` | `+0.1814R` |
| **Parity + 17 Synthetic Macro Blackouts** | `272` | — | — | `+46.08%` (`1.76`) | `8.01%` / `16.32%` | — |

**Key Diagnostic Findings:**
- `smart_lev_only` (`5x–20x` vs `3.0x` cap) made **zero difference** (`285` trades, `+41.44%`) because `1%` risk divided by `>= 1.5%` stop floor yields `<= 0.67x` notional per position, well below `3.0x`.
- `CircuitBreaker` (`-3.0%` daily / `3` consecutive losses) blocked `12` trades (`10` in IS, `2` in OOS) and improved IS from `-3.51%` (`DD 10.26%`) to `+0.05%` (`DD 7.81%`).
- `paper_loop.py`'s `15d` funding lookback bug shifted `fr_z` throttling enough to change Full return by `+0.52pp` (`+46.32%` vs `+45.80%`).
- `config/macro_calendar.json` had zero historical events in `2025-11..2026-11`; injecting 17 synthetic monthly FOMC/CPI dates blocked 1 trade (`273 -> 272`).

---

## Recommendations Before Moving to Session 3 / Phase D–G

1. **Do NOT promote to micro-LIVE** on the back of `+41.44%` / `PF 1.66` or a `20–30` trade soak with `<12%` DD expectation (`87%–91%` probability of breaching `12%` MTM DD in a single year).
2. **Session 3 Clean Fixes (Approved Scope):**
   - Fix `paper_loop.py` `days=35` funding fetch, per-symbol `cb_locked` refresh, `wk_key` from bar `close_time_ms`, and atomic JSON + SQLite ownership (`A-07`).
   - Run the separate post-Phase-C experiment testing moving `trail_stop` to breakeven on Leg 2/3 (`A-01`).
   - Batch PRD wording corrections (`Trial #6 -> #10`, `IS -5.09% -> -5.19%`, `185d/365d -> 193.17d/373.00d`, `6 -> 7` slots / `5.5%` heat, annualized Calmar, bootstrap-grounded soak DD expectations).
3. **Next Research Phases (Phase D & E):** Quantify gate ablation / WICK standalone value (`D1–D4`) and 5-minute cron latency + Tier-2 asymmetric stop slippage (`E1–E5`) before redesigning the PAPER soak gate (`Phase H`).
