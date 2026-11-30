# BTCPERP.OS v3.1 — Forensic Code-vs-PRD Audit (Phases A & B)

> **Branch:** `audit/v3.1-hygiene`  
> **Baseline Tag (`v3.1`):** `3fdf035` (`3fdf0355af88eb1d9a534e29912642901ce0cb46`)  
> **Current Code Hash (Phase B hygiene):** `93d5d025430dfea080525b89364f922bcb26bc76ffb35edefbd2f627e6b465af`  
> **Canonical Basket Config Hash:** `4aa2b0cfcc4d` | **Canonical Paper Config Hash:** `0ac22e3f1742`  
> **Audit Scope:** Phases A & B only (Repository & PRD Reconciliation, Reproducibility, Dataset Integrity, and Registry v2). Ruleset `cta-wick-4h-v3.1` remains **frozen and unmodified** in all entry/exit logic, risk %, slot caps, leverage bounds, and universe.

---

## 1. Executive Verdict

**Verdict: HOLD / DO NOT PROMOTE TO LIVE — PROCEED TO PHASE C STATISTICAL AUDIT ONLY AFTER APPROVING REMEDIATION SCOPE.**

The core signal indicators (`EMA50/150`, `ATR14`, `StochRSI`, `7d VP`, `Spot CVD`) are strictly causal and free of lookahead bias, and Tier-2 Satellites are **not** double-discounted. However, forensic inspection of `engine/` against `BTCPERP_OS_PRD_v3_1.md` and `data/trial_registry.jsonl` uncovered **four critical production/research gaps**:

1. **Confirmed 1.56R Pyramid Over-Risk Bug (`A-01`):** The 50/30/20 CTA pyramid leaves `trail_stop` at `entry_1 - d_SL` while adding `+30%` at `+0.80 * d_SL` and `+20%` at `+1.60 * d_SL` (with zero entry slippage on add legs). If price triggers Leg 2 and Leg 3 and reverses to the initial stop (or same-bar reverses), total gross loss is **`1.56R`** (before fees/funding), not `1.0R`. In the 365d backtest, no CTA trade actually hit the `1.56R` worst case (`min CTA 2-leg = -0.54R`, `3-leg = -0.10R`), because most breakouts that reach `+1.6R` get ratcheted by Chandelier trailing, **but** the exposure exists on intrabar spikes and on `WICK` trades (`3` WICK trades lost `-1.01R` to `-1.04R` due to unbudgeted funding).
2. **Confirmed Backtest-vs-Paper Parity Breakdown (`A-03`):** `basket_4h.py` does **not** simulate the SQLite `CircuitBreaker`, `macro_guard.py` (`HALT`/`REDUCE`), or `compute_smart_isolated_leverage` (`5x–20x`), hardcoding a `3.0x` notional cap instead. Conversely, `paper_loop.py` fetches only `15` days of funding (`~45` points) while `_funding_zscore` defaults to `window=90` (`30` days), computes `cb_locked` only once before the 8-symbol loop, skips intermediate bars after downtime, and uses `now_utc` instead of bar close time for weekly caps.
3. **Confirmed Config-Hash Collision & Unlogged Trials (`A-04`):** Registry #6 (`v2.2-core-satellite`) and #7 (`v2.3-btc-eth-priority`) share identical `config_hash` `c025ff496201` despite materially different results (`161` vs `185` trades, `19.56%` vs `31.51%` OOS), because `basket_4h.py` omitted `PRIORITY_MAJORS`, burst slot, weekly-cap exemption, and code source hashes from `cfg`. All 10 historical rows had `git_sha: "untracked"`, and at least 10 PRD §6.1/§6.2 experiments were missing from `trial_registry.jsonl`.
4. **Universe-Selection & Snapshot Audit (`B3`):** `data/historical/` shows `AVAXUSDT`, `DOGEUSDT`, and `HYPEUSDT` were downloaded on Nov 27–28 and dropped, `ZECUSDT` was downloaded `2026-11-28T09:07:12Z`, and `1000PEPEUSDT` was downloaded `2026-11-28T09:36:51Z` (5 seconds before Trial #8). The historical window is static once cached, spanning `193.17d` IS (`2025-11-19` to `2026-05-31`) + `179.83d` OOS (`2026-05-31` to `2026-11-27`) = **`373.00d`**, not `185d + 180d = 365d`.

---

## 2. Explicit Answers to Prompt Questions (a)–(d)

### (a) Can 50/30/20 pyramid legs lose `1.56R` instead of `1.0R`?
**YES — CONFIRMED BUG (`A-01`).**  
In `engine/backtest/basket_4h.py:simulate_portfolio` (`L342-L367`, `L180-L220`) and `engine/execution/paper_loop.py` (`L304-L341`, `_manage_position_on_bar` `L86-L125`):
- At entry, `d_SL = max(0.015 * close, 3.0 * ATR14)`, `trail_stop = entry_1 - d_SL` (for LONG), and `full_qty ≈ risk_usdt / (d_SL + entry_1 * (fee_rt + 2 * slip))`.
- Leg 1 (`0.50 * full_qty`) enters at `entry_1`. Leg 2 (`0.30 * full_qty`) is a pending add at `p2 = entry_1 + 0.80 * d_SL`, and Leg 3 (`0.20 * full_qty`) is a pending add at `p3 = entry_1 + 1.60 * d_SL`.
- **Neither `basket_4h.py` nor `paper_loop.py` moves `trail_stop` to breakeven when Leg 2 or Leg 3 fills.** If all 3 legs fill on an intrabar wick (or before a close ratchet) and price immediately drops to `trail_stop = entry_1 - d_SL` (same-bar add-before-stop ordering in `L180-L220` / `L86-L121`), the stop-out distance per leg is:
  - Leg 1: `0.50 * (entry_1 - (entry_1 - d_SL)) = 0.50 * d_SL`
  - Leg 2: `0.30 * ((entry_1 + 0.80 * d_SL) - (entry_1 - d_SL)) = 0.30 * 1.80 * d_SL = 0.54 * d_SL`
  - Leg 3: `0.20 * ((entry_1 + 1.60 * d_SL) - (entry_1 - d_SL)) = 0.20 * 2.60 * d_SL = 0.52 * d_SL`
  - **Total gross price loss = `(0.50 + 0.54 + 0.52) * full_qty * d_SL = 1.56 * full_qty * d_SL` (~`1.56R` before fees/funding; even 2 legs is `(0.50 + 0.54) = 1.04R`)**.
- Additionally, add legs `p2` and `p3` apply **zero entry slippage** (`L188-L190`, `L92-L94`), and if `ATR14` expands while `Extreme` stays constant, Chandelier ratchets via `max(trail_stop, ...)` so it never widens, **except** if a bar triggers Leg 2/3 and stops out on the same bar before any close ratchet occurs.
- **Empirical check on `data/basket_8coin_4h_365d.json` (`full_365d`, 178 CTA trades):** `1-leg min = -0.50R` (`112` trades, `109` losers), `2-leg min = -0.54R` (`b4h_0117` LINKUSDT), `3-leg min = -0.10R` (`b4h_0048` ZECUSDT). Three `WICK` trades exceeded `-1.0R` (`-1.04R`, `-1.04R`, `-1.01R`) because funding cashflows are not bounded inside `risk_usdt`.

### (b) Are Tier-2 Satellites discounted twice in `sizing.py`?
**NO — CODE PASS / DOC DISCREPANCY (`A-02`).**  
- `engine/strategy/sizing.py` (`compute_smart_isolated_leverage` and `calculate_position_sizing`) contains **no symbol-tier or satellite multiplier at all**.
- In `basket_4h.py` (`L336`, `L431`) and `paper_loop.py` (`L301`, `L388`), base risk is `risk_pct = 1.0%` (CTA) and `wick_risk_pct = 0.5%` (WICK), and `rmult` multiplies by `0.5` **once** when `sym in SATELLITE_SYMBOLS` (`ZECUSDT`, `1000PEPEUSDT`), yielding `0.50%` (CTA) and `0.25%` (WICK) — matching PRD §3's table.
- **Why confusion arose:** PRD §3's table already lists the *post-discount* `0.50%` / `0.25%` values, while PRD §5.1 lists `Satellite symbol: x 0.50` under $M_{\text{risk}}$ alongside `r_base`. Reading §3 and §5.1 naively together makes it look like `0.50% * 0.50 = 0.25%`, which the code does **not** do.

### (c) Does `basket_4h.py` match `paper_loop.py` on circuit breakers / macro / caps?
**NO — CONFIRMED BUG (`A-03`).**  
`basket_4h.py` and `paper_loop.py` diverge across seven mechanisms:

| Mechanism | `engine/backtest/basket_4h.py` | `engine/execution/paper_loop.py` | Impact |
|---|---|---|---|
| **CircuitBreaker** (`-3%` DD / `3` losses) | **Absent** in `simulate_portfolio` | Enforced via `StateDB`, but `cb_locked` checked **once** before the 8-symbol loop (`L191`) | Backtest never halts on streaks/DD; paper fails to block later symbols in the same cycle after an intra-cycle stop-out |
| **Macro Guard** (`HALT`/`REDUCE`) | **Absent** in `simulate_portfolio` (only run post-hoc in `run_basket_cli` `L516` for UI cache) | Enforced (`HALT` blocks entries, `REDUCE` scales `0.5x`) | `cfg["macro_overlay"]` falsely claims Tier-1 blackout in backtest; `config/macro_calendar.json` also has zero historical events before `2026-12-04` |
| **Leverage / Notional Cap** | Hardcoded `(equity * 3.0) / entry` (`L344`, `L436`) | Dynamic `compute_smart_isolated_leverage` (`5x–20x`) (`L306`, `L393`) | Backtest caps notional at `3x` equity; paper allows up to `20x` (though `1%` risk rarely exceeds `3x` unless `SL < 0.33%`, and min `SL` is `1.5%`, so `1%/1.5% = 0.67x`) |
| **Funding Z-Score Lookback** | Uses full 365d funding -> full `window=90` (`30d`) in `_funding_zscore` | `fetch_funding_history(..., days=15)` (`L198`) -> max `~45` points for `window=90` | Paper computes a 15-day z-score instead of 30-day, changing `|fr_z| >= 1.5` `0.5x` throttling |
| **Cycle Ordering (Exits vs Entries)** | All exits across all 8 symbols settle before any new entry (`L170-260` then `L264-452`) | Exits and entries interleaved symbol-by-symbol (`L193-438`) | In paper, an `ETHUSDT` exit freeing a slot or triggering CB happens *after* `BTCUSDT` entry scan |
| **Weekly Cap Counter Leak & Clock** | Increments `week_counts[wk]` even for `BTC`/`ETH` and Satellites (`L368`), draining Tier-1 `5/wk` cap; uses bar `ts` | Increments `week_counts[wk_key]` even for `BTC`/`ETH` and Satellites (`L343`); uses `now_utc` (`L168`) | Priority Majors / Satellites consume Tier-1 Core Alt weekly quota; `now_utc` at `00:05 UTC` Monday logs in new ISO week instead of Sunday `20:00-23:59` bar's week |
| **Downtime Bar Catchup** | Iterates every closed bar `ts` in `timeline` | Evaluates only `idx = len(perp) - 1` (`L206`) | If daemon misses 1+ 4H cycles, intermediate stops/entries/pyramid fills/funding are skipped |

### (d) Why do Registry #6 and #7 share `config_hash` `c025ff496201` with different results?
**CONFIRMED BUG (`A-04`).**  
In `engine/learning/governance.py:compute_config_hash`, the hash only serializes the `cfg` dictionary passed by `basket_4h.py:run_basket_cli`.  
Between Trial #6 (`cta-4h-v2.2-core-satellite`, `OOS +19.56%`, `161` trades) and Trial #7 (`cta-4h-v2.3-btc-eth-priority`, `OOS +31.51%`, `185` trades), priority-major slot bursting (`BTCUSDT`/`ETHUSDT` allowed up to `max_concurrent + 1 = 4` slots and exempt from `max_per_week`) was added in `basket_4h.py` code without adding `priority_majors`, `priority_burst_slots`, or `priority_exempt_weekly_cap` into `cfg`, and without hashing engine source code (`code_hash`). Thus `compute_config_hash(cfg)` produced the exact same digest `c025ff496201`.

---

## 3. Master Discrepancy Matrix

| ID | Area | Verdict | Audit Plan §2 Class | Exact File & Function | Summary & Evidence |
|---|---|---|---|---|---|
| **A-01** | Pyramid Stop / Risk Budget | **CONFIRMED BUG** | Confirmed implementation bug + Mathematical inconsistency | `engine/backtest/basket_4h.py`:`simulate_portfolio` (`L180-220`, `L342-367`); `engine/execution/paper_loop.py`:`_manage_position_on_bar` (`L86-125`), `run_paper_cycle` (`L304-341`) | Adds `+30%` at `+0.8R` and `+20%` at `+1.6R` without moving `trail_stop` from `entry_1 - d_SL`; gross stop-out across 3 legs = `1.56R` (`1.04R` for 2 legs). Same-bar `pending_legs` checked *before* `trail_stop` (`L180` before `L201`); zero slippage on add legs; 3 WICK trades lost `-1.01R` to `-1.04R` from unbudgeted funding. |
| **A-02** | Tier-2 Satellite Risk Multiplier | **DOC DISCREPANCY** (Code: **PASS**) | Documentation inconsistency | `engine/strategy/sizing.py`:`calculate_position_sizing`; `engine/backtest/basket_4h.py`:`L336,L431`; `engine/execution/paper_loop.py`:`L301,L388` | `sizing.py` applies no satellite discount. `basket_4h.py` & `paper_loop.py` apply `0.5x` once (`CTA 0.50%`, `WICK 0.25%`). PRD §3 table shows post-discount rates while §5.1 lists `0.5x` again under $M_{\text{risk}}$. |
| **A-03** | Backtest vs Paper Parity | **CONFIRMED BUG** | Confirmed implementation bug | `engine/backtest/basket_4h.py`:`simulate_portfolio`; `engine/execution/paper_loop.py`:`run_paper_cycle` | Backtest lacks `CircuitBreaker` & `macro_guard` and caps leverage at `3x` vs paper `5x–20x`; paper fetches `15d` funding for a `90`-point (`30d`) z-score, evaluates `cb_locked` once per cycle before symbol loop, uses `now_utc` for weekly cap, and skips missed bars. |
| **A-04** | Config Hash Collision (#6 vs #7) | **CONFIRMED BUG** | Confirmed implementation bug | `engine/backtest/basket_4h.py`:`run_basket_cli` (`L528-542` baseline); `engine/learning/governance.py`:`compute_config_hash` | `cfg` excluded `PRIORITY_MAJORS`, burst slot, weekly exemption, and code source hashes. Fixed in Phase B via `build_canonical_basket_config()` + `compute_code_hash()`. |
| **A-05** | Smart Isolated Leverage Formula | **DOC DISCREPANCY** | Documentation inconsistency | `engine/strategy/sizing.py`:`compute_smart_isolated_leverage` (`L18-38`) | Code uses `liq_safety_ratio = 0.70` (`1/0.70 = 1.4286x SL`) and `maintenance_margin_rate = 0.004` (`0.40%`), yielding est. liq `4.60%` (`20x`), `8.69%` (`11x`), `19.60%` (`5x`). PRD §5.2 states `1.35 * SL% + 0.65%` (`4.35% / 8.44% / 19.35%`). |
| **A-06** | Max Concurrent Slots & Initial Heat | **DOC DISCREPANCY** | Documentation inconsistency | `engine/backtest/basket_4h.py`:`L270-286,L376`; `engine/execution/paper_loop.py`:`L265-284,L369` | Code permits **7** concurrent positions (`3` Core + `1` Priority Burst + `1` Sat + `2` WICK) with **`5.5%`** max initial heat (`4*1.0% + 1*0.5% + 2*0.5%`), whereas PRD §9.4 states `6` open positions. |
| **A-07** | State Ownership & Atomic Persistence | **CONFIRMED BUG** | Operational risk / Confirmed implementation bug | `engine/execution/paper_loop.py`:`_save_paper_state` (`L65-67`), `run_paper_cycle`; `engine/storage/db.py`:`StateDB` | PRD §1–2 states SQLite owns execution truth + atomic JSON. In code, `_save_paper_state` uses non-atomic `write_text`, and `paper_state.json` owns open/closed paper positions while SQLite `trades` only holds backtest trades (`74` rows from `cli.py`). |
| **A-08** | Calmar Definition & Window Days | **DOC DISCREPANCY** | Mathematical inconsistency + Documentation inconsistency | `engine/backtest/basket_4h.py`:`simulate_portfolio` (`L455,L462`), `run_basket_cli` (`L507-510`) | `calmar = net_pct / max_dd` is unannualized (`180d` OOS `5.82` cannot be compared to `373d` Full `4.04`). Window from `btc_perp[160]` to `[-1]` is `193.17d` IS + `179.83d` OOS = `373.00d` Full, not `185d / 180d / 365d`. |
| **A-09** | Governance Promotion Rule Violation | **DOC DISCREPANCY** | Documentation inconsistency | `BTCPERP_OS_PRD_v3_1.md` §1.3 vs §6.1; `data/trial_registry.jsonl` | PRD §1.3 requires new additions to improve OOS PF/Calmar. Adding Sleeve B (`WICK`) lowered OOS PF (`2.87 -> 2.50`), Full PF (`1.85 -> 1.66`), and Full Calmar (`4.36 -> 4.04`) while raising DD (`7.15% -> 10.26%`), and was promoted on OOS/Full return (`+35.37% -> +46.58%`). |
| **A-10** | Next.js Execution Authority | **DOC DISCREPANCY** | Operational risk | `web/src/app/api/paper-scan/route.ts`; `web/src/app/api/basket/route.ts` | PRD §1 states the Next.js desk is a non-blocking audit view, yet `POST /api/paper-scan` and `POST /api/basket` spawn `python -m engine.execution.paper_loop` and `basket_4h` directly without concurrency locks, risking `paper_state.json` / `trial_registry.jsonl` races. |
| **A-11** | Deployment, Cron Timing & Secret Hygiene | **DOC DISCREPANCY** | Operational risk | `deploy/Dockerfile.engine`, `scripts/run-paper-daemon.ps1`, `config/macro_calendar.json`, `BTCPERP_OS_PRD_v3_1.md` | (1) Cron fires at `hh:05 UTC` (+5m drift vs bar-close backtest); (2) `Dockerfile.engine` copies no `.git` (would block dirty-tree check unless `--allow-dirty` or image build embeds git metadata / clean clone); (3) `run-paper-daemon.ps1` sleeps `14400s` regardless of execution time (clock drift); (4) `macro_calendar.json` ends `2027-01-27`; (5) PRD exposed local paths + Google Sheet `/edit` link (**remediated in Phase B**). |
| **A-12** | Causal Indicator & Bar-Close Integrity | **PASS** (with test gap) | No issue found (Untested assumption for `_causal_vp_va`) | `engine/features/causal_smc.py`, `engine/backtest/basket_4h.py`:`_causal_vp_va`, `engine/providers/binance_rest.py`:`fetch_klines` | `EMA50/150`, `ATR14`, `StochRSI`, `_causal_vp_va` (`[idx-42:idx]`), `_funding_zscore` (`<= current_close_ms`), and `fetch_klines` (`close_time > now_ms` exclusion) are strictly causal. Test gap: `tests/test_no_lookahead.py` does not yet test `_causal_vp_va` or `compute_ema_series`. |
| **A-13** | CTA & WICK Entry/Exit Signal Equations | **PASS** | No issue found | `engine/backtest/basket_4h.py` (`L294-332`, `L386-423`); `engine/execution/paper_loop.py` (`L220-298`, `L362-383`) | All 6 CTA binary gates, all 5 WICK binary gates, `raw_sl` / `sl_dist` floors, and `3.0 * ATR14` Chandelier trailing stop math match PRD §4.2–4.3 identically between backtest and paper. |

---

## 4. Phase B1 — Trial Registry Reconciliation (`trial_registry.jsonl`)

All 10 original v1 lines were preserved byte-for-byte, and `20` v2 backfill records (`lines 11–30`) were appended to `data/trial_registry.jsonl`:

| Reg # | Strategy Version | Config Hash | Derived IS (`(1+full)/(1+oos)-1`) | OOS (PF) | Full (PF) | Trades | Classification & Findings |
|---:|---|---|---:|---|---|---:|---|
| 1 | `cta-4h-v2.0-3gate` | `eea20cb9c3b1` | `-13.12%` | `+25.75%` (`1.75`) | `+9.25%` (`1.15`) | 170 | Exploratory baseline (`2026-11-28T08:52:38Z`) |
| 2 | `cta-4h-v2.1-champion` | `ef03cec889c7` | `-8.65%` | `+25.81%` (`1.82`) | `+14.93%` (`1.27`) | 156 | Promoted v2.1 champion (`08:53:03Z`) |
| 3–5 | `cta-4h-v2.1-champion` | `ef03cec889c7` | `-8.65%` | `+25.81%` (`1.82`) | `+14.93%` (`1.27`) | 156 | **3 identical deterministic reruns** (`08:59:51Z`, `09:00:03Z`, `09:01:37Z`) — likely UI/CLI re-invocations |
| 6 | `cta-4h-v2.2-core-satellite` | `c025ff496201` | `-4.66%` | `+19.56%` (`1.62`) | `+13.99%` (`1.25`) | 161 | Rejected; added `ZEC` satellite (`09:17:12Z`) |
| 7 | `cta-4h-v2.3-btc-eth-priority` | `c025ff496201` | `-8.59%` | `+31.51%` (`1.90`) | `+20.22%` (`1.32`) | 185 | **Hash collision with #6**; priority burst logic not in `cfg` (`09:24:35Z`) |
| 8 | `cta-4h-v3.0-pyramid3` | `50ab13098e04` | `-5.19%` *(PRD: `-5.09%`)* | `+33.92%` (`2.58`) | `+26.97%` (`1.66`) | 196 | Promoted (`09:36:56Z`, 5s after `1000PEPE` download) |
| 9 | `cta-4h-v3.0-pyramid3` | `a6ac26313003` | `-7.10%` | `+35.99%` (`2.48`) | `+26.34%` (`1.57`) | 221 | **Unbumped version string** with different hash (`09:48:27Z`) |
| 10 | `cta-wick-4h-v3.1` | `c3449d0ed048` | `-3.51%` *(obs = derived)* | `+46.58%` (`2.50`) | `+41.44%` (`1.66`) | 285 | Active Dual-Engine (`2026-11-30T03:18:22Z`); called "Trial #6" in PRD |

### Exact Answers to §B1 Questions
1. **Why Trials 2–5 are identical:** Deterministic engine re-executed 4 times within 8.5 minutes (`08:53:03`–`09:01:37 UTC`) with identical `config_hash` `ef03cec889c7` and identical cached data.
2. **Why Trials 6 and 7 share `c025ff496201`:** `PRIORITY_MAJORS` / burst slot / weekly-cap exemption were coded in `basket_4h.py` without adding those keys to `cfg` (see `A-04`).
3. **Why Trials 8 and 9 share `cta-4h-v3.0-pyramid3` with different hashes:** `strategy_version` was hardcoded in `run_basket_cli` and not bumped when `cfg` changed (`a6ac26313003`). Registry v2 now enforces a version bump via `ValueError`.
4. **Why every recorded `git_sha` is `untracked`:** `btc-perp-aios/` had no `.git` repository at all until Phase B initialized `main` and tagged `v3.1` (`3fdf035`).
5. **Why PRD calls v3.1 "Trial #6" while registry calls it #10:** PRD §6.1 counted the 6 unique `strategy_version` strings (`v2.0`, `v2.1`, `v2.2`, `v2.3`, `v3.0`, `v3.1`), ignoring the 3 reruns (#3–#5) and 1 unbumped variant (#9). Including the 2 PRD §6.1 ablations and 8 PRD §6.2 graveyard hypotheses, at least **17 independent experiments** (+ 3 reruns = 20 historical evaluations) were conducted on this 365d dataset.
6. **Why Trial #8 PRD IS (`-5.09%`) differs from derived (`-5.19%`):** Derived IS `(1.2697 / 1.3392) - 1 = -5.1897% -> -5.19%`. A `0.10pp` gap between independent `IS` simulation (`end_ms = split_ms`, which **force-closes** open positions at `END_OF_DATA`, `basket_4h.py:L221`) and `IS + OOS` compound return (`full_365d` carries open positions smoothly across `split_ms`) explains `-5.09%` vs `-5.19%` (just as in Trial #10, `CTA` + `WICK` standalone returns don't strictly multiply to `full_365d`).
7. **Did Trial #10 use the same historical date range as earlier trials?** Yes relative to Trials #8–#9 (`1000PEPEUSDT` cached `2026-11-28T09:36:51Z`, `ZECUSDT` cached `2026-11-28T09:07:12Z`, others `2026-11-27`). Trials #1–#5 ran before `ZEC`/`1000PEPE` were downloaded; Trial #6 ran with `ZEC` only; Trial #7/#8 added `1000PEPE`. Because `load_4h_symbol` caches statically on disk (`L46`), Trial #10 on `2026-11-30` used the **exact same frozen cache** as Trial #8 (`2026-11-28T09:36Z`), not a rolling window.

---

## 5. Phase B3 — Dataset Integrity & Universe-Selection Audit

- **Window Type:** **Fixed once cached** (`load_4h_symbol` reads `data/historical/{sym}_4h_cta_carry_365d.json` if present; rolling only when cache does not exist).
- **Combined 8-Coin Dataset SHA-256:** `61be4c883f32d592620723795c1ca13f7d0be40f1b9324dfe303a10d9fc3acdf`
- **IS/OOS Boundaries (`BTCUSDT` index-driven in `basket_4h.py:507-510`):**
  - `IS Start (idx=160)`: `2025-11-19T11:59:59.999000+00:00` (`1763553599999`)
  - `IS/OOS Split (idx=1319)`: `2026-05-31T15:59:59.999000+00:00` (`1780243199999`) — **`193.17d`** IS
  - `End (idx=2398)`: `2026-11-27T11:59:59.999000+00:00` (`1795780799999`) — **`179.83d`** OOS, **`373.00d`** Full

| Symbol | Downloaded UTC | Bars (Perp/Spot) | Funding Pts | Start UTC | End UTC | Gaps / Dups / Miss Spot | SHA-256 (12) |
|---|---|---:|---:|---|---|---:|---|
| `BTCUSDT` | `2026-11-27T15:47:31Z` | `2399 / 2399` | `1200` | `2025-10-23T16:00Z` | `2026-11-27T12:00Z` | `0 / 0 / 0` | `0cec0dae8550` |
| `ETHUSDT` | `2026-11-27T16:01:01Z` | `2399 / 2399` | `1200` | `2025-10-23T20:00Z` | `2026-11-27T16:00Z` | `0 / 0 / 0` | `342b4f36b41e` |
| `SOLUSDT` | `2026-11-27T16:58:46Z` | `2399 / 2399` | `1200` | `2025-10-23T20:00Z` | `2026-11-27T16:00Z` | `0 / 0 / 0` | `a08e356daec0` |
| `BNBUSDT` | `2026-11-27T16:59:16Z` | `2399 / 2399` | `1200` | `2025-10-23T20:00Z` | `2026-11-27T16:00Z` | `0 / 0 / 0` | `0514b56a4db2` |
| `XRPUSDT` | `2026-11-27T16:59:33Z` | `2399 / 2399` | `1200` | `2025-10-23T20:00Z` | `2026-11-27T16:00Z` | `0 / 0 / 0` | `03e6ea74c09d` |
| `LINKUSDT` | `2026-11-27T17:00:35Z` | `2399 / 2399` | `1200` | `2025-10-23T20:00Z` | `2026-11-27T16:00Z` | `0 / 0 / 0` | `b5d962b0eade` |
| `ZECUSDT` | `2026-11-28T09:07:12Z` | `2399 / 2399` | `1200` | `2025-10-24T12:00Z` | `2026-11-28T08:00Z` | `0 / 0 / 0` | `90a57933637f` |
| `1000PEPEUSDT` | `2026-11-28T09:36:51Z` | `2399 / 2399` | `1200` | `2025-10-24T12:00Z` | `2026-11-28T08:00Z` | `0 / 0 / 0` | `4e65ded659dc` |

**Universe-Selection & Staggered Alignment Findings:**
- `data/historical/` also contains unused caches for `AVAXUSDT` (`2026-11-27T17:01:08Z`), `DOGEUSDT` (`2026-11-27T16:59:58Z`), and `HYPEUSDT` (`2026-11-28T09:07:10Z`), demonstrating iterative universe selection within the same 365-day window. `ZECUSDT` and `1000PEPEUSDT` were downloaded mid-iteration on `2026-11-28` and retained as Tier-2 Satellites; **survivorship and post-hoc universe-selection bias cannot be ruled out** until Phase C/D tests out-of-sample on non-selected alts (`AVAX`, `DOGE`, `HYPE`).
- Because `ZECUSDT` and `1000PEPEUSDT` were downloaded ~20 hours later than `BTCUSDT`, their last 5 bars (`2026-11-27T12:00Z` to `2026-11-28T08:00Z`) extend past `BTCUSDT`'s `end_ms` (excluded by `end_ms` filter in `simulate_portfolio`), while their start (`2025-10-24T12:00Z`) leaves 5 fewer warmup bars before `is_start_ms` (`155` vs `160` — still passes `idx >= 160` slightly later at `2025-11-20T08:00Z`).
- **Missing/Duplicate Policy:** `fetch_klines` deduplicates by `open_time_ms`, sorts ascending, and excludes unclosed bars (`close_time > now_ms`). All 8 active files have 0 gaps, 0 duplicates, and 100% Spot-to-Perp `open_time_ms` alignment.

---

## 6. Phase B2 & B4 — Reproducibility & Registry v2 Changes Implemented

1. **Baseline Git Commit & Tag:** Initialized git repository on `main`, committed frozen pre-audit snapshot (`3fdf035`), created annotated tag `v3.1`, and branched `audit/v3.1-hygiene`.
2. **PRD Sanitization:** Stripped raw local Windows paths (`c:\Users\...`) and the Google Sheet `/edit` URL from `BTCPERP_OS_PRD_v3_1.md` (repo copy at [BTCPERP_OS_PRD_v3_1.md](../BTCPERP_OS_PRD_v3_1.md)) and [btc-trading-aios.md](../../docs/specs/btc-trading-aios.md).
3. **`code_hash` & Canonical `config_hash` (`engine/learning/governance.py`, `engine/backtest/basket_4h.py`):**
   - Added `compute_code_hash()` (SHA-256 over normalized `engine/strategy/*.py`, `engine/features/*.py`, `engine/execution/*.py`, `engine/backtest/basket_4h.py`, `engine/models.py`, `engine/learning/governance.py`).
   - Added `build_canonical_basket_config()` covering priority majors, burst slot, weekly exemption, pyramid/wick/trail constants, and friction versions so Trial #6/#7 hash collisions cannot recur.
4. **Dirty-Tree Guard & SQLite Cycle Audit (`engine/execution/paper_loop.py`, `engine/storage/db.py`):**
   - `run_paper_cycle(..., allow_dirty=False)` enforces `require_clean_working_tree()`, raising `DirtyWorkingTreeError` (CLI exit code `2`) on dirty or untracked trees unless `--allow-dirty` is passed.
   - Logs `git_sha`, `code_hash`, `config_hash`, `working_tree_status`, and `allow_dirty` into SQLite `paper_cycles` (`StateDB.record_paper_cycle`), `data/cache/paper_scan_latest.json`, `data/paper_state.json`, and every opened/closed trade record.
5. **Append-Only Registry v2 (`data/trial_registry.jsonl`, `append_trial_registry_v2`):**
   - Preserved all 10 original v1 lines untouched; appended 20 v2 records (`10` v1 reconciliations with explicit derived IS flags, `2` PRD §6.1 ablations, `8` PRD §6.2 graveyard rejections) totaling `30` lines (`17` independent experiments, `3` deterministic reruns).
   - Automatic rerun detection (`status="rerun"`, `is_independent_experiment=False`) and `strategy_version` bump enforcement on config/code changes.

---

## 7. Open Questions & Prioritized Remediation Proposals (Awaiting Approval)

Before starting **Phase C (Backtest & Statistical Audit)**, please confirm approval on:
1. **A-01 (Pyramid Stop Behavior):** Keep `cta-wick-4h-v3.1` frozen as-is during Phase C measurement (recommended so Phase C audits the *actual* claimed v3.1 system), and separately evaluate moving `trail_stop` to breakeven on Leg 2/3 fill as a candidate remediation experiment after Phase C?
2. **A-03 (Backtest vs Paper Parity):** Should we first run Phase C on the frozen `basket_4h.py` baseline *and* a parity-aligned diagnostic run (with `CircuitBreaker`, `macro_guard`, and 30d funding fetch fixed in `paper_loop.py`)? Note: fixing `paper_loop.py` to fetch `days=35` funding (matching `days_warmup=35` and `window=90`), refreshing `cb_locked` after each symbol's bar management, and using bar `close_time_ms` for `wk_key` aligns paper to the intended v3.1 spec.
3. **PRD Governance & Metrics Wording:** Confirm updating `BTCPERP_OS_PRD_v3_1.md` wording in a follow-up PR to fix "Trial #6" -> "Registry #10", `IS -5.09%` -> `-5.19%`, `185d/365d` -> `193.17d/373.00d`, `6` slots -> `7` slots (`5.5%` heat), and annualized Calmar.
