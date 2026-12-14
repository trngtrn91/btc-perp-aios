# Feature Spec: PR #2 — Paper Trading Integrity & Recovery (Revision 2)

**Status:** PR #2A Review Fixes Verified — Ready for `/ship` (`PR #2B` blocked on `PR #2A`; `PR #2C` gated on strategy approval)  
**Repository:** `https://github.com/trngtrn91/btc-perp-aios`  
**Base Commit (`origin/main`):** `aa839ca4a05d6ee35784237792e1ba5e0d1b3da4` (PR #1 merged)  
**Branch / Worktree:** `feat/paper-trading-integrity` (`../btc-perp-aios-paper-trading-integrity`)  
**Product Mode:** Personal Trading OS, single operator, single-node SQLite architecture  
**Execution Mode:** PAPER trading reliability & recovery milestone (zero live exchange order execution)  

---

## 1. Objective & Non-Goals

### Objective
Make the existing PAPER trading subsystem (`engine/execution/paper_loop.py`, `engine/strategy/s2_playbook.py`, `engine/execution/circuit_breaker.py`, `engine/storage/db.py`, `engine/backtest/basket_4h.py`) **crash-safe, idempotent, deterministic, reproducible, and faithful to the approved strategy specification** across all enabled playbooks (`v3.5-cta-core-h1` and `cta-s2-500` declared in `config/playbooks.yaml`).

### Non-Goals (Out of Scope for PR #2)
- No strategy parameter optimization, indicator redesign, or universe expansion.
- No live exchange order submission, credential management, or autonomous trade execution.
- No distributed infrastructure (no Redis, Kafka, Celery, or multi-node workers).
- No UI redesign or web API changes (`web/**` remains frozen; `PTI-16` is logged solely as an out-of-scope observation for a separate Web API hygiene PR).
- No changes to `advisor/**` event-ledger code or `data/advisor.sqlite` ownership.
- No event sourcing and no reconstruction of operational positions by replaying events.

---

## 2. Current-State Audit: Already Fixed on `main` vs. Confirmed Open Findings

A direct inspection of `origin/main` (`aa839ca4a05d6ee35784237792e1ba5e0d1b3da4`) shows that substantial hardening has landed since the original `docs/audits/BTCPERP_V31_AUDIT.md` and `docs/audits/AUDIT_PLAN.md` reports (`v3.2-cta-core`, `v3.5-cta-core-h1`, `cta-s2-500`, `parity_replay.py`, SQLite authority, atomic writes, and mutex locking).

### 2.1 Prior Audit Findings Already Fixed on `main` (Verified in Code)

| Area | Prior Finding | Verification Status | Exact Current `main` Evidence |
|---|---|---|---|
| A-03 | Insufficient 15d funding lookback for 30d z-score | **ALREADY FIXED** | `engine/execution/paper_loop.py:1137,1144` and `L1286,1293` now enforce `funding_days = max(35, days_warmup)` ($\ge 105$ 8h samples for 30d z-score). |
| A-03 | Interleaved per-symbol exits & entries causing intra-cycle slot/equity bias | **ALREADY FIXED** | `engine/execution/paper_loop.py:578-626` (`process_paper_bar_cycle`) and `engine/strategy/s2_playbook.py:329-382` (`process_s2_bar_cycle`) now settle ALL open positions across ALL symbols in Phase 1 before scanning entries in Phase 2, matching `engine/backtest/basket_4h.py:245-515`. |
| A-03 | Missing `CircuitBreaker` in `basket_4h.py` & stale `cb_locked` within cycle | **ALREADY FIXED** | `engine/backtest/basket_4h.py:150,237-243,311-322,356` implements daily DD & consecutive-loss lock (enabled on `v3.2-cta-core` and `v3.5-cta-core-h1` via `engine/strategy/profiles.py:92,117`). `paper_loop.py:576,615,634,766` refreshes `cb.is_locked(...)` before Phase 1, after each exit, and per symbol in Phase 2A/2B. |
| A-03 | Smart isolated leverage parity missing in `basket_4h.py` | **ALREADY FIXED** | `engine/backtest/basket_4h.py:153,476-481,593-598` now invokes `compute_smart_isolated_leverage` when `use_smart_leverage=True` (`profiles.py:95,120`). |
| A-03 | Weekly cap using wall-clock `now_utc` instead of bar close timestamp | **ALREADY FIXED** | `engine/execution/paper_loop.py:640` and `engine/strategy/s2_playbook.py:400` compute `wk_key = _iso_week_key(b.close_time_ms)`. |
| A-03 | No automated parity verification harness | **ALREADY FIXED** | `engine/execution/parity_replay.py` compares `process_paper_bar_cycle` / `process_s2_bar_cycle` step-for-step against `basket_4h.py` / S2 reference (`tests/test_session3_hardening.py`, `tests/test_h1_paper_parity.py`, `tests/test_multi_playbook.py`). |
| A-07 | Non-atomic `paper_state.json` as primary mutable store | **ALREADY FIXED** | `engine/storage/db.py:117-189,560-793` establishes SQLite (`paper_account_state`, `paper_positions`, `paper_trades`, `paper_cycles`, `paper_equity_snapshots`, `paper_bar_audits`, `paper_quote_telemetry`) as authoritative, with one-time `default` legacy migration (`paper_loop.py:217-281`). `engine/storage/atomic.py:10-42` writes JSON snapshots via `NamedTemporaryFile` + `flush()` + `os.fsync()` + `os.replace()`. |
| A-07 | No execution lock against overlapping cron/CLI/web runs | **ALREADY FIXED** | `engine/storage/locks.py:33-146` implements `ExecutionLock` (`msvcrt.locking` on Windows, `fcntl.flock` on POSIX, plus `threading.Lock`), held by `paper_loop.py:1080,1332` and `basket_4h.py:888`. |
| A-03 | Missing stale-bar entry gate for single latest bar | **PARTIALLY FIXED** | `DEFAULT_MAX_ENTRY_BAR_AGE_SEC = 900.0` blocks new entries when the *latest* closed bar is $> 15\text{m}$ old (`paper_loop.py:68,632-635`; `s2_playbook.py:21,394-396`), **but multi-bar downtime gaps before a fresh bar are still unguarded (`PTI-02`)**. |

---

### 2.2 Confirmed Open Findings Catalog (`Critical`, `High`, `Medium`, `Low`)

#### Critical Findings

| ID | Area | Summary | Exact File & Line Evidence | Impact |
|---|---|---|---|---|
| **PTI-01** | A-07 (Atomicity & Recovery) | **Split-transaction crash corruption between `CircuitBreaker` / `sheets_outbox` and `save_paper_state`** | `engine/execution/paper_loop.py:355` (`cb.record_trade_result` $\rightarrow$ `engine/storage/db.py:459-467` commits immediately), `paper_loop.py:383` (`reporter.enqueue_trade` $\rightarrow$ `db.py:512-522` commits immediately); identical pattern in `engine/strategy/s2_playbook.py:196,224`. Meanwhile `state["open_positions"]`, `equity_usdt`, `closed_trades`, and `last_bar_ms_by_symbol` remain in memory until `db.save_paper_state` (`paper_loop.py:1169,1415,1554`), which uses `with self.conn:` (`BEGIN DEFERRED`, `db.py:618`), followed by 4 separate commits (`record_paper_cycle`, `record_quote_telemetry`, `record_equity_snapshot`, `record_bar_audit` at `paper_loop.py:1169-1199,1415-1479,1554-1601`). In `run_all_playbooks_cycle` (`paper_loop.py:1619-1638`), a mid-cycle exception is caught and logged while partial `daily_risk_state` / `sheets_outbox` commits remain. | Crash or exception after `_manage_position_on_bar` / `_manage_s2_position` leaves the closed position still in `paper_positions` and `last_bar_ms_by_symbol` unadvanced while `daily_risk_state` already recorded the trade. On restart, the next cycle re-closes the same position, double-counting PnL and loss streaks (falsely locking the kill-switch), corrupting `equity_usdt` and `closed_count`, and desynchronizing tables. |
| **PTI-02** | A-03 & A-07 (Downtime Catch-Up) | **No multi-bar catch-up after downtime; skipped 4H bars vanish silently** | `paper_loop.py:508` (`idx = len(perp) - 1`) and `s2_playbook.py:280` (`idx = len(perp) - 1`) evaluate ONLY the single newest closed candle. Phase 1 (`paper_loop.py:599-614`, `s2_playbook.py:332-352`) manages positions once on `perp[-1]`, and Phase 3 (`paper_loop.py:908`, `s2_playbook.py:541`) jumps `last_bar_ms_by_symbol[sym]` directly to `perp[-1].close_time_ms`. Waking from sleep near a later 4H close leaves `bar_stale=False` while skipping all intermediate bars `(prev_seen_ms, b.close_time_ms)`. | (1) Stop-outs or liquidations on missed bars are never triggered if price rebounds. (2) Pyramid leg fills and Chandelier `extreme`/`trail_stop` ratchets on missed bars are permanently lost. (3) H1 peak MTM and brake hysteresis miss intermediate excursions. (4) Funding accrual (`paper_loop.py:322-326`, `s2_playbook.py:158-161`) charges ALL missed 8h funding timestamps at the *latest* bar's `b.close` and *latest* `pos["qty"]` instead of each intermediate bar's mark and pre-exit qty. |
| **PTI-03** | A-07 (Idempotency) | **Duplicate-bar entry & duplicate-cycle execution in `process_paper_bar_cycle`** | Phase 1 (`paper_loop.py:599`) guards `_manage_position_on_bar` with `if b.close_time_ms > fr["prev_seen_ms"]:` and S2 Phase 2 (`s2_playbook.py:387`) checks `if b.close_time_ms <= fr["prev_seen_ms"]: continue`, **but CTA/WICK Phase 2A (`paper_loop.py:627-636`) and Phase 2B (`paper_loop.py:759-780`) NEVER check `b.close_time_ms > fr["prev_seen_ms"]`**. Moreover, `paper_cycles`, `paper_equity_snapshots` (`db.py:80-92`), and `paper_bar_audits` (`db.py:97-112`) key on `scanned_at_utc` rather than `(account_key, bar_close_ms)`. | Running twice inside the 15m `max_entry_bar_age_sec` window on the same 4H bar (e.g. `deploy/Dockerfile.engine:19` boot scan followed by `:05` cron, or manual CLI + daemon) re-evaluates entries on an already-processed bar (risking immediate re-entry after Phase 1 close) and inserts duplicate cycle/telemetry rows. |

#### High Findings

| ID | Area | Summary | Exact File & Line Evidence | Impact |
|---|---|---|---|---|
| **PTI-04** | A-01 (Pyramid Risk — *Gated on Strategy Approval*) | **50/30/20 CTA pyramid exposes `1.56R` gross (and 60/40 S2 exposes `1.40R`) while booked as `1.0R`** | `basket_4h.py:483-513`, `paper_loop.py:309-346,699-736`: `full_qty` sizes for `1.0R` at `init_stop = entry ∓ sl_dist`. Leg 2 (`30%`) adds at `+0.80R` and Leg 3 (`20%`) at `+1.60R` while keeping `trail_stop` at `init_stop` until Chandelier ratchets (`extreme >= entry + 2.0R` at `3*ATR`). Worst-case gross stop loss is `0.50(1.0) + 0.30(1.80) + 0.20(2.60) = 1.56R` (and `1.40R` in S2 at `s2_playbook.py:463-512`). `analysis/REPORT.md:241` shows naive BE-on-add drops 365d Net from `+41.44%` to `+3.29%`. | `same_dir_heat` and `net_r` underestimate true worst-case stop exposure by up to `56%` (`40%` on S2) when winners reverse after pyramid fills before Chandelier ratchet clears `init_stop`. Requires explicit strategy approval + 365d & 2023–2025 holdout validation before altering any sizing/heat enforcement. |
| **PTI-05** | A-01 (Execution Order — *Gated on Strategy Approval*) | **Same-bar add-before-stop ordering & post-add funding application** | `basket_4h.py:257-296`, `paper_loop.py:310-346`, `s2_playbook.py:136-187`: on one 4H bar, engines (1) fill triggered `pending_legs`, (2) accrue 8h funding on post-add `pos["qty"]`, and (3) check `trail_stop` / `est_liq_price`. | If a volatile 4H bar touches both `leg["px"]` and `trail_stop`, the engine adds size, charges funding on expanded qty, and immediately stops out at `1.04R–1.56R` on that bar despite unknown intrabar OHLC path. |
| **PTI-06** | A-01 (Liquidation & Margin — *Gated on Strategy Approval*) | **CTA/H1 engine never checks `est_liq_price` breach or portfolio margin ceiling** | `s2_playbook.py:166-170,477-480` checks `est_liq_price` before `trail_stop` and `alloc_margin + leg1_margin <= eq_val * 0.95` on Leg 1. `basket_4h.py:275-296,476-503` and `paper_loop.py:328-346,705-722` compute/store `est_liq_price` and `margin_allocated_usdt` (up to `20x` leverage at `5.0%` risk) but NEVER check liquidation breach or available margin on Leg 1 or Leg 2/3 adds (S2 also skips margin check on Leg 2 add at `s2_playbook.py:153`). | Under gap/flash-crash candles at `20x` leverage, CTA/H1 simulation assumes stop execution beyond isolated liquidation price and permits margin over-allocation across concurrent pyramided positions. |
| **PTI-07** | A-07 & Chaos §4.2 (Fail-Closed Data) | **Partial kline fetch failure fails OPEN for sibling entries & falls back to stale `pos["entry"]` MTM in S2** | `paper_loop.py:1139-1153,1288-1301`: if Binance REST fails for 1 of 6 symbols, `errors.append(...)` logs the error and continues with `frames` omitting that symbol. Open positions on the failed symbol skip Phase 1 exit checks, while Phase 2 still opens sibling entries without knowing if that symbol stopped out or tripped `CircuitBreaker`. If `live_tickers` also lacks the symbol, `s2_playbook.py:359` falls back to `pos["entry"]` (stale entry price) for MTM equity and `soak_status`. | Violates `AGENTS.md` §4.2 fail-closed rule: new risk can open while existing exposure, `CircuitBreaker` state, heat cap, and S2 MTM DD are computed on incomplete/stale data. |
| **PTI-08** | A-07 (Multi-Account Outbox) | **CTA `trade_id` omits `account_key`, causing `sheets_outbox` collisions across accounts** | `paper_loop.py:358` generates `"trade_id": f"paper_{state['closed_count']:04d}"` (unlike `s2_playbook.py:199` `{strategy_version}_{closed_count:04d}`), and `engine/reporting/sheets_reporter.py:61` uses `idempotency_key = f"trade:{trade['trade_id']}"` with `INSERT OR IGNORE` (`db.py:517`). | Two CTA accounts closing trade `#1` collide on `trade:paper_0001`, silently dropping the second account's outbox row. |
| **PTI-09** | A-03 (Macro Parity & Staleness) | **Macro Guard (`HALT` / `REDUCE`) absent in `basket_4h.py` & `macro_calendar.json` expires silently** | `basket_4h.py:simulate_portfolio` has no macro calendar parameter (`parity_replay.py:270` hardcodes `"ALLOW"`), while `paper_loop.py:635,678,775,813` and `s2_playbook.py:391,435` enforce `HALT` and `0.5x` `REDUCE`. `config/macro_calendar.json:6-33` ends on `2027-06-18` with no staleness warning in `engine/strategy/macro_guard.py`. | Live PAPER and backtest diverge on Tier-1 blackout/caution windows; after calendar expiration the guard silently degrades to permanent `ALLOW`. |
| **PTI-10** | Phase G (Position Ownership) | **Dormant CTA vs. WICK same-symbol conflict + masked WICK diagnostics + multi-playbook One-Way Mode risk** | `paper_loop.py:635,737,767,772,866` and `basket_4h.py:493,519,606` key CTA under `sym` and WICK under `f"{sym}:WICK"` with NO mutual exclusion (`enable_wick_sleeve=False` keeps this dormant on active `v3.5-cta-core-h1`/`cta-s2-500`, active on `v3.1`). `paper_loop.py:926` (`open_positions.get(sym) or open_positions.get(w_key)`) hides open WICK diagnostics whenever CTA is open on `sym`. Across playbooks, `config/playbooks.yaml` runs two enabled playbooks over identical symbols (`BTCUSDT`–`LINKUSDT`). | Enabling WICK permits conflicting positions on one symbol (incompatible with Binance One-Way Mode) and hides WICK status in diagnostics; future live routing across multiple playbooks without exclusive `(exchange_account_ref, symbol)` ownership would silently net positions. |

#### Medium Findings

| ID | Area | Summary | Exact File & Line Evidence | Impact |
|---|---|---|---|---|
| **PTI-11** | A-03 (*Deferred — Requires Separate Strategy Approval*) | **Weekly cap counter (`week_counts`) incremented by Priority Majors & Satellites** | `basket_4h.py:514`, `paper_loop.py:738`, and `s2_playbook.py:514` increment `week_counts[wk]` for Priority Majors (`BTCUSDT`, `ETHUSDT`) and Satellites even though weekly cap checks (`basket_4h.py:406`, `paper_loop.py:657`, `s2_playbook.py:405`) only gate Core Alts (`not is_priority`). | BTC/ETH trades consume Core Alt weekly budget (`max_per_week = 5`). **Deferred:** backtest and PAPER match today; changing this alters entry selection and is excluded from PR #2A and PR #2B. |
| **PTI-12** | A-01 (Execution Friction — *Gated on Strategy Approval*) | **Zero add-leg slippage, gap-past-stop fill optimism, entry-only fee formula, and unbudgeted funding** | `basket_4h.py:265-267`, `paper_loop.py:316-318`, `s2_playbook.py:150-152` fill Leg 2/3 at exact `leg["px"]`. Stop exits (`basket_4h.py:280,290`, `paper_loop.py:333,341`, `s2_playbook.py:174,182`) ignore `b.open` gap-through beyond `trail_stop`. Fees (`basket_4h.py:304`, `paper_loop.py:349`, `s2_playbook.py:190`) charge `pos["notional"] * fee_rt` rather than `(entry_notional + exit_notional) * (fee_rt / 2)`. Funding is excluded from initial `risk_usdt` budget. | Flatters backtest/PAPER net PnL on stop gaps and big winners, and understates fees on profitable exits and pyramid fills. |
| **PTI-13** | A-07 (Database Consistency) | **O(N) mutable re-upsert of all historical trades per cycle, missing `PRAGMA foreign_keys=ON`, and `default`-only JSON bootstrap** | `engine/storage/db.py:736-792` re-upserts ALL `closed_trades` on every cycle with `ON CONFLICT DO UPDATE`. `db.py:217-225` omits `PRAGMA foreign_keys=ON;`, and `_migrate_schema` (`db.py:252-354`) uses `executescript(...)` instead of `BEGIN IMMEDIATE` DDL transactions. `paper_loop.py:242-279` legacy migration only triggers for `account_key == "default"`. | Write amplification grows with trade history; closed trades are needlessly rewritten mutably each cycle; FK enforcement is inactive. |
| **PTI-14** | A-03 (Numerical Parity — *Gated in PR #2C*) | **Per-trade equity rounding in PAPER vs. unrounded float in `basket_4h.py`** | `paper_loop.py:353` and `s2_playbook.py:194` set `state["equity_usdt"] = round(eq_before + net, 2)` after each closed trade, whereas `basket_4h.py:307` keeps unrounded float `equity += net`. | Minor sub-cent compounding drift between live PAPER and `basket_4h.py` over long sequences. |
| **PTI-15** | A-07 & Ops Hygiene (Chaos §4.4–4.5) | **Missing daemon outer lock/identity banner, silent `exchange_filters` fallback, and swallowed `run_all_playbooks_cycle` exit status** | `scripts/run-paper-daemon.ps1:17-34` lacks an outer daemon lock and startup identity banner (`git_sha`, DB path, `playbooks.yaml` path). `engine/providers/binance_rest.py:259-260` swallows `/fapi/v1/exchangeInfo` errors (`except Exception: pass`) with no provenance/warning. `run_all_playbooks_cycle` (`paper_loop.py:1619-1638`) catches per-playbook exceptions and still causes CLI `main()` to exit `0`, preventing daemon Telegram error alerts (`run-paper-daemon.ps1:25-27`). `deploy/Dockerfile.engine:9-19` copies without `.git/` alongside unguarded boot scan. | Silent exchange-filter fallback, missing operator startup verification, and swallowed daemon failures that never page Telegram. |

#### Low Findings

| ID | Area | Summary | Exact File & Line Evidence | Impact |
|---|---|---|---|---|
| **PTI-16** | A-10 (*Out-of-Scope Cross-Cutting Observation*) | **Web API `POST` routes spawn blocking Python child processes & read JSON files** | `web/src/app/api/paper-scan/route.ts:6-48` and `web/src/app/api/basket/route.ts:8-29` invoke `spawnSync("python", ...)` on `POST`, violating `AGENTS.md` §3. | Explicitly **out of scope for PR #2** (`web/**` frozen); tracked for a separate Web API hygiene PR. |
| **PTI-17** | A-03 (Config Hygiene) | **`daily_dd_limit_pct` sign convention diverges between `profiles.py` (+) and `playbooks.yaml` (-)** | `engine/strategy/profiles.py:68,93,118` uses positive floats (`3.0`, `7.5`), while `config/playbooks.yaml:21,45` and `engine/strategy/playbooks.py:332-335` enforce negative floats (`-7.5`, `-3.0`), bridged via `abs(...)` at `paper_loop.py:1536`. | Maintenance footgun for future manual configuration. |

---

## 3. Explicit Strategy Behavior Freeze

To guarantee PR #2A and PR #2B remain strictly reliability/integrity changes with zero undocumented alpha or risk-profile drift:

1. **Frozen in PR #2A and PR #2B (Zero Strategy Changes Allowed):**
   - **No strategy parameter changes:** `config/playbooks.yaml`, `engine/strategy/profiles.py`, and `engine/strategy/h1_risk.py` strategy constants remain untouched.
   - **No silent changes to entry or exit logic:** Donchian, EMA50/150, Volume, Spot CVD, Value Area, StochRSI exhaustion, WICK rules, S2 rules, smart leverage formulas, and Chandelier `3.0x` ATR trailing logic remain identical on valid bars.
   - **No weekly cap behavior changes:** `PTI-11` is explicitly **deferred** (no change to `week_counts` increment or Core Alt gating in PR #2A or PR #2B).
   - **No pyramid sizing, same-bar order, liquidation, fee, slippage, or equity-rounding changes:** `PTI-04`, `PTI-05`, `PTI-06`, `PTI-12`, and `PTI-14` are isolated exclusively to **PR #2C**.
2. **PR #2C Strategy Gate:**
   - PR #2C uses **Option A** (keep 50/30/20 Chandelier exit rules + fix execution realism + compute/report `1.56R`/`1.40R` worst-case stop exposure) as the **proposed baseline**.
   - Actually enforcing `1.56R`/`1.40R` inside heat-gating or changing pyramid sizing/stop-move rules requires **explicit human strategy approval**, strategy version increment (`v3.6` / `s2.1`), and full Registry v2 `365d` IS/OOS + `2023–2025` holdout validation prior to implementation.

---

## 4. Revised Three-Milestone Split & PR Dependencies

| Milestone | Scope | Findings Resolved | Prerequisite / Dependency | Merge Gate |
|---|---|---|---|---|
| **PR #2A** | **Transactional Integrity, Cycle Idempotency, Database Consistency & Outbox Correctness** | `PTI-01`, `PTI-03`, `PTI-08`, `PTI-13` + minimal `paper_events` table | Base `origin/main` (`aa839ca4`) | Crash/rollback atomicity, idempotency, outbox isolation, `paper_events` immutability, & full regression suite pass |
| **PR #2B** | **Downtime Recovery, Multi-Bar Catch-Up, Fail-Closed Data Handling & Daemon Failure Reporting** | `PTI-02`, `PTI-07`, `PTI-09`, `PTI-10` *(diagnostics + config schema only)*, `PTI-15`, `PTI-17` | **Depends on PR #2A merged** (uses single `BEGIN IMMEDIATE` cycle transaction, cycle idempotency, and Tier-2 failure persistence) | Independent catch-up oracle tests (same-bar add/stop, gap-through, downtime funding, liq-vs-stop, OHLC ambiguity), fail-closed REST tests, daemon non-zero exit & banner tests |
| **PR #2C** | **Strategy Execution Correctness & Execution Realism** *(Gated on Explicit Strategy Approval)* | `PTI-04`, `PTI-05`, `PTI-06`, `PTI-12`, `PTI-14` + runtime CTA/WICK cross-sleeve guard *(and `PTI-11` only if separately approved)* | **Depends on PR #2B merged + Explicit Human Strategy Approval** | Explicit human approval + Registry v2 `365d` IS/OOS & `2023–2025` holdout validation + version bump |

---

## 5. Target Architecture & Integrity Contracts

### 5.1 Two-Tier Transaction Failure Semantics & Atomicity (`PR #2A` — `PTI-01`, `PTI-08`, `PTI-13`)

Operational truth remains exclusively in normalized SQLite tables (`paper_account_state`, `paper_positions`, `paper_trades`, `daily_risk_state`, `sheets_outbox`, `paper_cycles`, `paper_equity_snapshots`, `paper_bar_audits`, `paper_quote_telemetry`) inside `data/state.sqlite`.

#### Tier 1: Main Trading Cycle Transaction (`BEGIN IMMEDIATE`)
All trading-state mutations for a single account cycle commit or roll back **atomically in one `BEGIN IMMEDIATE` SQLite transaction**:
- `CircuitBreaker` and `SheetsReporter` MUST NOT issue independent intermediate `conn.commit()` calls during cycle evaluation (`_manage_position_on_bar` / `_manage_s2_position`). Instead, they participate in the caller's active `BEGIN IMMEDIATE` transaction (or stage mutations in memory until the single commit block).
- The single Tier-1 transaction atomically writes:
  1. `paper_account_state` (`equity_usdt`, `peak_mtm_equity`, `mtm_dd_pct`, `h1_tier`, `active_risk_pct`, `week_counts`, `last_bar_ms_by_symbol`, `closed_count`)
  2. `paper_positions` (deletes + upserts)
  3. `paper_trades` (**append-only `INSERT` for `closed_now` trades only**; eliminates the O(N) historical `ON CONFLICT DO UPDATE` rewrite loop)
  4. `daily_risk_state` updates
  5. `sheets_outbox` inserts (account-scoped `idempotency_key = trade:{account_key}:{trade_id}` so multi-account closes never collide; backward-compatible for already-synced keys)
  6. `paper_cycles`, `paper_equity_snapshots`, `paper_bar_audits` (`soak_status="PASS"` or `"WARN"` or `"KILL_TRIGGERED"`), `paper_quote_telemetry`
  7. Tier-1 committed trading events in `paper_events` (Section 6)
- **Strict I/O Isolation:** Binance REST calls, Google Sheets HTTP flushes, Telegram alerts, and `atomic_write_json` snapshot writes MUST occur **outside** the SQLite write transaction (`atomic_write_json` executes only after SQLite commit succeeds).
- **Schema & Connection Hygiene:** `StateDB` enables `PRAGMA foreign_keys=ON;` alongside WAL/`busy_timeout`, and `_migrate_schema` runs inside explicit `BEGIN IMMEDIATE` DDL transactions rather than bare `executescript(...)`.

#### Tier 2: Independent Operational Failure Recording (`BEGIN IMMEDIATE` Post-Rollback)
Failed cycles MUST NEVER disappear silently even when Tier 1 rolls back:
- If an uncaught exception or integrity error occurs during Tier-1 processing (or during pre-transaction data fetch/validation):
  1. Explicitly execute `conn.rollback()` on any active Tier-1 transaction and discard staged in-memory `state` / `closed_now` / `cb` mutations so `paper_account_state`, `paper_positions`, `paper_trades`, `daily_risk_state`, and `sheets_outbox` remain 100% unchanged at pre-cycle state.
  2. Open a **separate, minimal Tier-2 `BEGIN IMMEDIATE` transaction** that writes ONLY:
     - `paper_bar_audits` row with `soak_status = "ERROR"` (or `"DEGRADED_DATA"`), `errors_json`, and pre-failure/last-known diagnostic context.
     - One `paper.cycle.failed.v1` operational failure event in `paper_events` recording `rollback_confirmed = true`, `error_stage`, `error_class`, and sanitized error summary.
  3. **Tier-2 Failure Fallback:** If the Tier-2 SQLite write itself fails (e.g., disk full, read-only DB, SQLite I/O error), write structured failure JSON/text to `stderr`, leave last-known-good JSON snapshots untouched, and exit CLI non-zero so `scripts/run-paper-daemon.ps1` fires a Telegram alert.
- **Performance Target Clarification:** Keeping Tier-1 SQLite commit duration `< 50ms` (p95) by executing all network I/O outside the lock is a **measurable performance target**, NOT an unconditional correctness requirement; transactional correctness depends strictly on `BEGIN IMMEDIATE` atomicity and rollback isolation, regardless of commit latency.

### 5.2 Cycle & Bar Idempotency (`PR #2A` — `PTI-03`)

1. **Processed-Bar Guard in Phase 2A & Phase 2B:**
   - `process_paper_bar_cycle` MUST enforce `if b.close_time_ms <= fr["prev_seen_ms"]: continue` at the top of Phase 2A (`CTA`) and Phase 2B (`WICK`), matching Phase 1 and `process_s2_bar_cycle`.
2. **Idempotent Bar-Settlement Guard & Closed-Bar Conflict Detection:**
   - Key bar-settlement cycle identity on `(account_key, bar_close_ms)` for committed settlement cycles so retries on an already-settled bar cannot duplicate `ENTRY`/`CLOSE` telemetry, equity snapshots, or position transitions.
   - Cycle conflict comparison MUST hash/compare **authoritative closed-bar facts only** (closed bar OHLCV + funding digest per evaluated symbol), explicitly **excluding** transient `live_tickers`, `book_tickers`, and `now_utc`. Legitimate same-bar retries where only live quotes or wall-clock scan time changed remain idempotent no-ops; materially altered closed OHLCV/funding facts for an already-settled `(account_key, bar_close_ms)` raise an explicit `CycleIdempotencyConflictError`.

### 5.3 Fail-Closed Data Handling & Daemon Failure Reporting (`PR #2B` — `PTI-07`, `PTI-15`, `PTI-17`)

1. **Partial Market-Data Fetch Failure:**
   - If kline or funding fetch fails for symbol `S`:
     - Do **not** advance `last_bar_ms_by_symbol[S]`.
     - If `S` has an open position in `state["open_positions"]`:
       - Mark the cycle `DEGRADED_DATA`, block all new Phase 2 entries for that account in that cycle (fail closed — CB, heat, and open stops cannot be verified), and persist Tier-2 / degraded failure telemetry.
       - Remove the stale `pos["entry"]` fallback in `s2_playbook.py:359`; when neither closed kline nor `live_tickers` exists for an open position, freeze MTM tier/peak transitions (matching H1 `missing_open_mark` behavior) and block new risk.
2. **Exchange Filter Fallback Visibility (`binance_rest.py`):**
   - `fetch_exchange_filters` must return/attach source provenance (`"live"` | `"cache"` | `"default_fallback"`) and last error string so fallback to `DEFAULT_EXCHANGE_FILTERS` is surfaced in `paper_bar_audits` and operator logs.
3. **Daemon Resilience & Zero Silent Failures (`scripts/run-paper-daemon.ps1`, `paper_loop.py`):**
   - Enforce a single-instance outer daemon mutex lock on `run-paper-daemon.ps1`.
   - Emit a mandatory startup identity banner logging `git_sha` (or explicit container deploy build ID when `.git` is absent), resolved `data/state.sqlite` path, `config/playbooks.yaml` path, and active account keys.
   - Return a **non-zero exit code** from `python -m engine.execution.paper_loop` whenever any enabled playbook raises an uncaught exception or fails degraded-data health checks, ensuring `run-paper-daemon.ps1` sends a Telegram alert instead of exiting `0` silently.
4. **Config Sign Normalization (`PTI-17`):**
   - Document and validate `daily_dd_limit_pct` sign conventions explicitly across `profiles.py` (+) and `playbooks.yaml` (-), rejecting ambiguous or zero bounds.

### 5.4 Downtime Multi-Bar Catch-Up & Conservative OHLC Assumptions (`PR #2B` & `PR #2C` — `PTI-02`, `PTI-09`, `PTI-10`)

#### Multi-Bar Catch-Up Behavior (`PR #2B` — Strategy-Preserving)
When `b_latest.close_time_ms > prev_seen_ms` spans $\ge 2$ closed 4H bars:
1. Build the chronological union of closed bar timestamps `(min_prev_seen_ms, ..., cycle_eval_ms]` from fetched warmup klines (if the downtime gap exceeds available warmup bars after 150-EMA/ATR14 initialization, fail closed with `GAP_EXCEEDS_WARMUP` alert rather than executing blindly).
2. Replay every intermediate bar `ts < latest_bar_ms` chronologically for **existing open positions and risk state ONLY**:
   - Manage open positions on `ts` (`pending_legs`, 8h funding events inside `(prev_bar_ts, ts]` priced at **that bar's `b.close` and that bar's active qty**, stop check, Chandelier ratchet). Once a position closes on intermediate bar `k`, subsequent bars `k+1..N` accrue **zero** further funding or stops for that closed position.
   - Record `CircuitBreaker` daily DD/streak on `ts`'s UTC date, evaluate causal H1 MTM peak/tier transitions on `ts`, and advance `last_bar_ms_by_symbol[sym] = ts`.
   - **Suppress all new Phase 2 entries** on catch-up bars older than `max_entry_bar_age_sec` (never fabricate retroactive entries). Emit one `paper.bar.catchup_replayed.v1` event summarizing `(from_ms, to_ms, bars_replayed, closes_during_catchup, ambiguous_bars_flagged)`.
3. Evaluate Phase 2 new entries ONLY on the fresh final bar (`ts == cycle_eval_ms`) if `bar_age_sec <= max_entry_bar_age_sec` and no fail-closed data/CB/macro blocks apply.

#### Conservative OHLC Intrabar Assumptions (Documented Explicitly)
Where 4H OHLC candles cannot establish true tick-by-tick intrabar sequence:

| Ambiguous OHLC Condition | PR #2B Behavior (Strategy-Frozen Parity Mode) | PR #2C Behavior (Conservative Execution Realism — *Requires Approval*) |
|---|---|---|
| **Same bar touches BOTH unfilled `pending_leg` trigger AND `trail_stop`** | Preserves current `basket_4h.py` order (add fills before stop check) so zero silent exit changes occur in PR #2B, **and flags `ambiguous_same_bar_add_stop` in bar audit telemetry**. | **Stop-before-add (worst-case conservative):** reject same-bar pyramid add if `trail_stop` is also touched on that bar; exit Leg-1/prior qty at stop instead of assuming price hit add before stop. |
| **Bar opens gapped past `trail_stop` (`open < trail_stop` Long, `open > trail_stop` Short)** | Preserves current `trail_stop * (1 ∓ slip_one_way)` so PR #2B matches frozen `basket_4h.py` (flags gap discrepancy in telemetry). | **Gap-through fill:** fill at `min(b.open, trail_stop) * (1 - slip)` (Long) / `max(b.open, trail_stop) * (1 + slip)` (Short). |
| **Bar breaches BOTH `est_liq_price` and `trail_stop`** | CTA/H1 preserves `basket_4h.py` (no liq check yet); S2 enforces `est_liq_price` before `trail_stop`. | **Liquidation-before-stop across ALL engines:** isolated liquidation price (`est_liq_price`) takes precedence over `trail_stop` whenever `b.low <= est_liq_price` (Long) or `b.high >= est_liq_price` (Short). |
| **8h funding settlement timestamp inside a bar with intrabar fill/exit** | Accrues funding for `(prev_ms, b.close_time_ms]` using active bar `b.close` and post-add qty (zero accrual on bars *after* exit). | **Worst-case funding / pre-exit:** accrue funding if position was open entering the bar (using bar `close` mark), and never allow zero-fee/zero-funding escape on stopped bars. |

#### Macro Guard & Phase G Ownership (`PR #2B` — `PTI-09`, `PTI-10`)
- **Macro Guard:** Add optional `macro_calendar_path: Path | None = None` to `basket_4h.py:simulate_portfolio` (default `None` to preserve `v3.1` baseline hash) and add `calendar_stale` / `days_remaining` warnings ($\le 14\text{d}$ before last event `2027-06-18`) in `engine/strategy/macro_guard.py`.
- **Phase G Ownership:** Fix WICK diagnostic masking (`paper_loop.py:926`) so CTA and WICK statuses are both visible, and add declarative One-Way Mode `exchange_account_ref` uniqueness validation schema in `engine/strategy/playbooks.py` (zero live exchange API calls). Cross-sleeve mutual-exclusion entry blocking when `enable_wick_sleeve=True` stays in PR #2C unless separately approved.

---

## 6. Minimal `paper_events` Ledger Architecture

- **Owner & Location:** Append-only table `paper_events` inside **`data/state.sqlite`** (`StateDB`), separate from `advisor_events` (`data/advisor.sqlite`) to preserve strict DB ownership isolation and single-transaction ACID atomicity (`BEGIN IMMEDIATE`) with `paper_positions` / `paper_trades` / `daily_risk_state`.
- **Operational State Rule:** Normalized state tables remain the sole source of truth for runtime execution. `paper_events` is strictly an audit and forensic history layer; the engine MUST NOT replay events to derive state.
- **Envelope & Immutability:** Uses the exact envelope contract from PR #1 (`sequence`, `event_id`, `event_type`, `schema_version`, `aggregate_type`, `aggregate_id`, `occurred_at_utc`, `recorded_at_utc`, `source`, `actor`, `correlation_id`, `causation_id`, `idempotency_key`, `payload_json`), SQLite `BEFORE UPDATE` / `BEFORE DELETE` append-only triggers, per-type allow-listed payload validation (no secrets/raw external blobs), and `EventIdempotencyConflictError` (comparing normalized `occurred_at_utc`, identity metadata, and canonical payload) triggering rollback of any enclosing transaction.

### Minimal Initial Event Taxonomy (7 Essential Events Only)

| Event Type | Transaction Tier | Idempotency Key | Recorded Fact |
|---|---|---|---|
| `paper.cycle.completed.v1` | Tier 1 (Main Cycle) | `cycle:{account_key}:{cycle_eval_ms}` | Atomic cycle settled (`new_entries_count`, `closed_count`, `equity_usdt`, `macro_regime`) |
| `paper.cycle.failed.v1` | Tier 2 (Post-Rollback Failure) | `cycle_fail:{account_key}:{bar_or_now_ms}:{attempt_id}` | Failed or degraded cycle persisted independently after Tier-1 rollback (`error_stage`, `error_class`, `rollback_confirmed`) |
| `paper.bar.catchup_replayed.v1` *(PR #2B)* | Tier 1 (Main Cycle) | `catchup:{account_key}:{from_ms}:{to_ms}` | Downtime catch-up range processed for open positions (`bars_replayed`, `closes_count`, `ambiguous_count`) |
| `paper.position.opened.v1` | Tier 1 (Main Cycle) | `open:{account_key}:{pos_key}:{opened_at_ms}` | Leg-1 position opened (`symbol`, `sleeve`, `direction`, `entry`, `qty`, `trail_stop`, `risk_usdt`) |
| `paper.position.pyramid_filled.v1` | Tier 1 (Main Cycle) | `leg:{account_key}:{pos_key}:{opened_at_ms}:{leg_num}` | Pending pyramid leg filled (`leg_num`, `fill_px`, `new_qty`, `legs_filled`) |
| `paper.position.closed.v1` | Tier 1 (Main Cycle) | `close:{account_key}:{trade_id}` | Position closed (`symbol`, `exit_reason`, `net_pnl`, `net_r`, `equity_after`) |
| `paper.risk.guard_triggered.v1` | Tier 1 (Main Cycle) | `guard:{account_key}:{guard_type}:{bar_or_date}:{detail_hash}` | Material risk state transition (`guard_type`: `CB_TRIPPED` \| `H1_TIER_CHANGED` \| `SOAK_KILL_TRIGGERED`) |

---

## 7. Dependencies, Exact File Allow-Lists & Frozen Boundaries

### Frozen Boundaries (Throughout PR #2)
- **`advisor/**`**: Frozen (zero edits).
- **`web/**`**: Frozen (zero edits; `PTI-16` deferred).
- **`data/**`, `*.sqlite*`, `.env`, `*.session`, `*.patch`**: Never committed or modified in git.
- **`FROZEN_V31_PROFILE` parity & baseline (`tests/test_session3_hardening.py:678`)**: Config hash and 365d baseline must remain untouched.
- **No live exchange routing**: Zero authenticated Binance endpoints or order submission code.

### Exact File Allow-Lists per PR

- **PR #2A (`engine` transactional integrity, idempotency, DB hygiene & minimal `paper_events`):**
  - `engine/storage/db.py` (atomic `BEGIN IMMEDIATE` transaction manager, Tier-2 audit writer, `PRAGMA foreign_keys=ON`, `BEGIN IMMEDIATE` schema migrations, append-only `paper_trades` insert-once for `closed_now`, account-scoped `sheets_outbox`, minimal `paper_events` table & query/append methods)
  - `engine/execution/circuit_breaker.py` (transaction-participating staging without mid-cycle `commit()`)
  - `engine/reporting/sheets_reporter.py` (account-scoped `trade:{account_key}:{trade_id}` key & transaction-safe enqueue)
  - `engine/execution/paper_loop.py` (Phase 2A/2B `prev_seen_ms` guard, `(account_key, bar_close_ms)` settlement idempotency, single Tier-1 transaction + post-rollback Tier-2 failure recording, post-commit `atomic_write_json`, Tier-1 `paper_events` emission)
  - `engine/strategy/s2_playbook.py` (participate cleanly in caller's single Tier-1 transaction without intermediate commits)
  - `tests/test_paper_atomicity.py` *(new)*, `tests/test_circuit_breaker.py`, `tests/test_session3_hardening.py`, `tests/test_multi_playbook.py`

- **PR #2B (Downtime catch-up, fail-closed data, daemon alerts & parity/ownership):**
  - `engine/execution/paper_loop.py` (multi-bar catch-up loop, fail-closed partial fetch handling, WICK diagnostic visibility fix at `L926`, startup identity banner, CLI non-zero exit on failure, catch-up `paper.bar.catchup_replayed.v1` emission)
  - `engine/strategy/s2_playbook.py` (multi-bar catch-up loop, remove `pos["entry"]` MTM fallback, fail-closed degraded data gating)
  - `engine/providers/binance_rest.py` (explicit filter fallback provenance & error surfacing)
  - `engine/storage/locks.py` (outer daemon lock support if needed)
  - `engine/backtest/basket_4h.py` (optional `macro_calendar_path` parity support only; zero default behavior change)
  - `engine/execution/parity_replay.py` (catch-up replay & macro parity tests)
  - `engine/strategy/macro_guard.py` (`calendar_stale` / `days_remaining` expiration metadata)
  - `engine/strategy/playbooks.py` (declarative One-Way Mode `exchange_account_ref` uniqueness validation & `daily_dd_limit_pct` validation/docs)
  - `scripts/run-paper-daemon.ps1` (single-instance daemon mutex + startup identity banner)
  - `tests/test_downtime_catchup.py` *(new)*, `tests/test_h1_paper_parity.py`, `tests/test_macro_and_sheets.py`, `tests/test_multi_playbook.py`, `tests/test_session3_hardening.py`

- **PR #2C (Gated on Explicit Human Strategy Approval — Strategy Execution Correctness & Realism):**
  - `engine/backtest/basket_4h.py`
  - `engine/execution/paper_loop.py`
  - `engine/strategy/s2_playbook.py`
  - `engine/strategy/profiles.py`, `config/playbooks.yaml` *(only if version bump `v3.6` / `s2.1` & heat-gating/sizing changes explicitly approved)*
  - `engine/execution/parity_replay.py`
  - `tests/test_sizing_and_fees.py`, `tests/test_session3_hardening.py`, `tests/test_h1_paper_parity.py`, `tests/test_multi_playbook.py`

---

## 8. UI States Contract (`AGENTS.md` §2.1 & §3)

No UI or Next.js code (`web/**`) is modified in PR #2. Existing read-only dashboard consumers continue reading `data/state.sqlite` (WAL mode) and derived atomic JSON files across all 4 states:

| UI State | Read-Only Data Contract Guaranteed by PR #2 |
|---|---|
| **1. Empty** | Fresh `state.sqlite` initialization produces zeroed `paper_account_state`, empty `paper_positions`/`paper_trades`/`paper_events`, and valid empty JSON snapshots. |
| **2. Initial Skeleton Loading** | All network I/O stays outside SQLite locks; SQLite Tier-1 transactions target `< 50ms` (p95 performance target, not a correctness condition), keeping WAL readers responsive. |
| **3. Silent Background Refresh** | Derived `paper_state*.json` / `paper_scan*.json` snapshots are replaced via `atomic_write_json` (`os.replace`) **strictly after** Tier-1 SQLite commit, preventing torn or half-committed reads. |
| **4. Non-Blocking Error** | Failed/degraded cycles persist Tier-2 `paper_bar_audits` (`ERROR` / `DEGRADED_DATA`) and `paper.cycle.failed.v1` while leaving last-known-good `paper_account_state`, `paper_positions`, and JSON snapshots intact for non-blocking UI error banners. |

---

## 9. Acceptance Criteria & Independent Deterministic Tests

All tests MUST mock external Binance REST, Telegram, and Google Sheets calls cleanly (`zero live network dependencies`). **Parity with `basket_4h.py` alone is NOT treated as proof of correctness when both engines share an assumption; independent deterministic oracle tests are required.**

### PR #2A Acceptance Criteria
1. **Tier-1 Atomic Rollback & Tier-2 Failure Recording (`PTI-01`):** Inject a deterministic exception right after `CircuitBreaker.record_trade_result` and `SheetsReporter.enqueue_trade` inside `_manage_position_on_bar` / `_manage_s2_position`. Assert Tier-1 rolls back (`paper_positions` still open, `daily_risk_state` unchanged, `sheets_outbox` unchanged, `paper_trades` unchanged, `equity_usdt` unchanged), AND Tier-2 independently persists `paper_bar_audits` (`soak_status="ERROR"`) + `paper.cycle.failed.v1` (`rollback_confirmed=True`). Re-running cleanly produces exact 1 close, 1 CB entry, 1 outbox row, and `paper.cycle.completed.v1`.
2. **Same-Bar Duplicate Invocation Idempotency (`PTI-03`):** Run `process_paper_bar_cycle` twice inside 15 minutes on the same closed bar where an entry signal exists (and after a Phase 1 stop-out frees a slot on that symbol). Assert the second invocation performs `0` entries, `0` closes, `0` `week_counts` changes, and zero duplicate cycle-settlement rows.
3. **Multi-Account Outbox Isolation (`PTI-08`):** Close trade `#1` in two CTA accounts on the same DB; assert both rows enqueue in `sheets_outbox` without `trade:paper_0001` collision.
4. **DB Consistency & Append-Only `paper_trades` / `paper_events` (`PTI-13`):** Verify `PRAGMA foreign_keys` is `1`, `paper_trades` updates are not re-executed for historical trades, `paper_events` SQLite triggers reject `UPDATE`/`DELETE`, and reusing `(source, idempotency_key)` with altered content raises `EventIdempotencyConflictError` and rolls back the cycle.

### PR #2B Acceptance Criteria
5. **Independent Catch-Up & Conservative OHLC Validation Tests (`PTI-02`, *Oracle-Based, Non-Parity*):**
   - **5a. Same-Candle Add + Stop Touch:** Synthetic 4H downtime candle touching both `pending_leg` price (`p2`) and `trail_stop`. In PR #2B, verify deterministic strategy-frozen catch-up behavior PLUS explicit `ambiguous_same_bar_add_stop` flagging (no silent unflagged assumption); in PR #2C, verify strict conservative stop-before-add outcome (no Leg-2 fill on stopped bar).
   - **5b. Gap-Through-Stop Behavior:** Synthetic bar where `b.open` gaps past `trail_stop` (`open < trail_stop` Long; `open > trail_stop` Short). Verify explicit telemetry difference against theoretical `open` fill in PR #2B, and exact `min(open, stop)` / `max(open, stop)` ± slippage fill in PR #2C.
   - **5c. Funding Settlements During Downtime:** 16-hour downtime spanning two 8h funding timestamps across 4 intermediate closed 4H bars, including a position that stops out on bar 2 of 4. Assert funding #1 accrues at bar 2's close mark (not bar 4's close!) and funding #2 (post-exit) accrues **zero** to the already-closed position.
   - **5d. Liquidation vs. Stop Execution Ordering:** Synthetic flash-wick bar hitting both `est_liq_price` and `trail_stop` in S2 (PR #2B & PR #2C) and CTA/H1 (PR #2C). Assert S2 records `LIQUIDATION` (not `TRAIL_STOP`) and increments `liquidations_count` identically during catch-up; assert CTA/H1 parity in PR #2C.
   - **5e. Ambiguous OHLC Sequence Boundary Test:** Construct an inverted/ambiguous 3-bar downtime sequence where OHLC highs/lows admit two incompatible intrabar paths; verify catch-up never triggers retroactive Phase 2 entries on missed bars (`> 900s` old), flags ambiguity deterministically, and adheres strictly to the documented conservative ordering rules.
6. **Fail-Closed Partial Fetch & Non-Zero Daemon Exit (`PTI-07`, `PTI-15`):** Fail `BTCUSDT` kline fetch while holding an open BTC position; assert `last_bar_ms_by_symbol["BTCUSDT"]` does not advance, `pos["entry"]` is never substituted for MTM in S2, Phase 2 opens `0` new entries on healthy symbols, `paper_bar_audits` records `DEGRADED_DATA`, `exchangeInfo` fallback provenance is surfaced, CLI exits non-zero, and `run-paper-daemon.ps1` invokes alert hook.
7. **Macro Parity, Expiration Warning & Ownership Visibility (`PTI-09`, `PTI-10`):** Verify `basket_4h(..., macro_calendar_path=...)` matches `paper_loop` during `HALT` / `REDUCE`; verify `calendar_stale=True` after final event; verify WICK diagnostics are never masked when CTA is open (`L926`); verify duplicate `exchange_account_ref` One-Way Mode bindings fail config validation.
8. **Strict Behavior Freeze Verification:** Assert `v3.1` frozen config hash & baseline (`tests/test_session3_hardening.py:678`) and all existing continuous-bar parity tests (`test_h1_paper_parity.py`, `test_multi_playbook.py`, `test_session3_hardening.py`) produce **zero** entry/exit/PnL changes across PR #2A and PR #2B.

---

## 10. Chaos & Failure Modes Table (`AGENTS.md` §4)

| Pillar (`AGENTS.md` §4) | Chaos Scenario | Current `main` Behavior | Required Hardened Behavior | Verification Test |
|---|---|---|---|---|
| **1. Laptop Sleep & Network Drops** | Sleep across $\ge 3$ 4H bars, wake near latest close | Skips intermediate bars; misses stops/ratchets; reprices missed funding at latest bar (`PTI-02`) | Replay `(prev_seen_ms, latest_ms]` sequentially for open positions & CB/H1; suppress stale entries; record `paper.bar.catchup_replayed.v1` | Tests 5a–5e |
| **1. Laptop Sleep & Network Drops** | Crash mid-cycle after Phase 1 close | `CB` & `sheets_outbox` committed while `paper_positions` open -> double close (`PTI-01`) | Tier-1 `BEGIN IMMEDIATE` rolls back all trading tables; Tier-2 independently persists `paper_bar_audits` + `paper.cycle.failed.v1` | Test 1 |
| **2. Stale Data & Fail-Closed Execution** | 1 of 6 symbols fails REST while holding open position | Drops symbol, skips exit check, S2 uses stale `pos["entry"]` MTM, opens sibling entries (`PTI-07`) | Freeze symbol watermark, ban `pos["entry"]` MTM fallback, block all new Phase 2 entries, log `DEGRADED_DATA`, exit non-zero | Test 6 |
| **2. Stale Data & Fail-Closed Execution** | `macro_calendar.json` expires or `/fapi/v1/exchangeInfo` fails | Silent permanent `ALLOW`; silent hardcoded filter fallback (`PTI-09`, `PTI-15`) | Surface `calendar_stale=True` & countdown warning; record filter fallback provenance + error string in audit/logs | Tests 6, 7 |
| **3. Double-Clicks & Concurrency** | Concurrent daemon/CLI/boot-scan inside 15m window | Phase 2A/2B re-evaluates same bar (`PTI-03`); `paper_0001` outbox collision (`PTI-08`) | `b.close_time_ms > prev_seen_ms` in Phase 1 & Phase 2 + `(account_key, bar_close_ms)` settlement idempotency + scoped outbox keys | Tests 2, 3, 4 |
| **4. Config & Process Hygiene** | Multi-window daemon launch / missing `.git` / CWD variance | No outer daemon lock or identity banner (`PTI-15`); no `PRAGMA foreign_keys` (`PTI-13`) | Outer daemon lock + startup identity banner (`git_sha`/build ID, DB path, `playbooks.yaml`, accounts); CWD-safe `ROOT`; `PRAGMA foreign_keys=ON` | Daemon banner & lock test |
| **5. Zero Silent Failures** | Per-playbook exception or Tier-2 DB write failure | Swallowed inside `run_all_playbooks_cycle`, returns exit `0` (`paper_loop.py:1619`) | Tier-2 failure record on rollback; if DB write itself fails, log to `stderr`; exit non-zero so `run-paper-daemon.ps1` alerts Telegram | Test 1, Test 6 |

---

## 11. Remaining Human Approval Decisions Before `/plan`

### Approved by Operator (2026-12-14)
- Master Roadmap (`docs/roadmap/MASTER_ROADMAP.md`) accepted with `engine/` (`data/state.sqlite`) as primary track and Strategy Viability Gate placed after PR #2C.
- Split into **PR #2A**, **PR #2B**, and **PR #2C**.
- `paper_events` lives in `data/state.sqlite` with **minimal 7-event scope**; normalized tables remain operational truth (no event sourcing, no speculative `orders`/`fills` tables in PR #2A).
- PR #2A and PR #2B strictly **freeze all strategy parameters, entry/exit logic, weekly caps, and pyramid sizing/stop behavior**; **`PTI-11` is deferred**.
- PR #2A specification contracts approved; implementation plan generated at `docs/specs/paper-trading-integrity.slices.json`.

### Remaining Decisions Needed Before Proceeding
1. **Approve PR #2A `/plan` (`docs/specs/paper-trading-integrity.slices.json`):** Review and approve the 5 vertical slices and exact `allowed_files` boundaries for **PR #2A only** before `/build` begins.
2. **PR #2C Strategy Gate Scope (`Option A` baseline):** Remains queued behind PR #2B completion and a dedicated human strategy-approval + Registry v2 `365d` / `2023–2025` holdout-validation gate (including final disposition of `PTI-11`).

---

## 12. PR #2A Implementation & Verification Notes (`slice-2a-1` through `slice-2a-5`)

Implemented on branch `feat/paper-trading-integrity` in `../btc-perp-aios-paper-trading-integrity` across 5 thin atomic slices:

1. **`slice-2a-1` (`15f8d9b`) — `StateDB` Transaction & Schema Hygiene (`PTI-01`, `PTI-08`, `PTI-13`):**
   - Switched `StateDB` to `sqlite3.connect(..., isolation_level=None)` with re-entrant nesting-safe `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK` (`_tx_depth`, `_tx_aborted`) and removed all bare `.commit()`, `.rollback()`, `with self.conn:`, and `executescript()` calls.
   - Added one-time `PRAGMA foreign_key_check` validation inside `_migrate_schema()` (raising `RuntimeError` with violating rows) before enabling `PRAGMA foreign_keys=ON`.
   - Kept explicit 4-statement transactional migration compatibility for legacy `paper_trades (trade_id TEXT PRIMARY KEY)` databases (verified by `tests/test_h1_paper_parity.py:310-330`), while enforcing `PRIMARY KEY (account_key, trade_id)` via `PRAGMA table_info` (raising `RuntimeError` on any other mismatch) and append-only insert-once semantics for newly closed trades.
   - Added authoritative settlement metadata (`bar_close_ms`, `status`, `closed_bar_digest`) + partial unique index `UNIQUE(account_key, bar_close_ms) WHERE status = 'COMPLETED' AND bar_close_ms IS NOT NULL` on `paper_cycles` (retaining `paper_bar_audits.soak_status`), `CircuitBreaker.snapshot_config()`/`restore_config()`, account-scoped `sheets_outbox` idempotency keys (`trade:{account_key}:{trade_id}`), and Tier-2 `record_cycle_failure_audit(...)`.
2. **`slice-2a-2` (`059d7f0`) — Minimal Append-Only `paper_events` Ledger (`PTI-01`, `PTI-13`):**
   - Added `PaperEvent`, `PaperEventIdempotencyConflictError`, `paper_events` table + indexes + `BEFORE UPDATE`/`BEFORE DELETE` append-only triggers, bounded query helpers, and strict per-type payload allow-lists across the 7 approved operational facts.
   - Excluded `correlation_id`, `event_id`, and `recorded_at_utc` from semantic equality on idempotency retries.
3. **`slice-2a-3` (`7c669ec`) — Duplicate-Bar & Closed-Bar Conflict Guard (`PTI-03`):**
   - Enforced `b.close_time_ms <= fr["prev_seen_ms"]` in `process_paper_bar_cycle` Phase 2A/2B, added `bar_close_ms`-anchored `compute_closed_bar_digest(...)` (sorted per-symbol closed OHLCV + fixed 30d funding lookback `<= bar_close_ms`; excludes `live_tickers`, `book_tickers`, `now_utc`, and external snapshots), and added `CycleIdempotencyConflictError` verification.
4. **`slice-2a-4` (`7056ae7`) — Single Tier-1 Commit, Tier-2 Failure Audit & Seam Test (`PTI-01`, `PTI-08`, `PTI-13`):**
   - Wrapped all 3 `save_paper_state` call sites (`run_paper_cycle`, `run_all_playbooks_cycle` CTA/H1 & S2) in a single Tier-1 `with db.transaction():` block with strictly post-commit `atomic_write_json` and `reporter.flush_pending`.
   - Added `paper_cycles.status IN ('COMPLETED', 'NOOP', 'ERROR')` so same-bar / dirty-tree idempotent no-op retries preserve telemetry without violating settled-bar uniqueness or emitting duplicate `paper.cycle.completed.v1` events.
   - Added Tier-2 `ERROR` + `paper.cycle.failed.v1` failure recording (with `stderr` fallback `tier2_audit_write_failed`), non-zero CLI exit from `paper_loop.main()` on any playbook failure, fault-injection rollback tests for both CTA/H1 (`_manage_position_on_bar`) and S2 (`_manage_s2_position`), and an unmocked cross-module `ReadOnlyCoreReader` seam test (`v3.5-cta-core-h1` & `cta-s2-500`).
5. **`slice-2a-5` (`84aaf88`) & Fresh-Context `/review` Fixes — Full Regression Verification & Guardrail Closeout:**
   - Resolved all 5 Required review findings + recommended Optional/Nit hardening items:
     - Added `_synchronized_settled_bar_ms(...)` so partial fetches or candle-close staggers never lock `(account_key, bar_close_ms)` as `COMPLETED` prematurely (`CycleIdempotencyConflictError` eliminated on symbol recovery), moved `verify_or_skip_settled_bar` inside `with db.transaction():`, sorted `perp` before `[-25:]` slicing and included closed `spot` candles in `compute_closed_bar_digest(...)`, and extracted `_record_noop_cycle(...)` / `_safe_cb_status(...)` (preserving accurate H1 NOOP limits and S2 NOOP `soak_status`).
     - Hardened `StateDB.transaction()` commit-failure rollback cleanup (`ROLLBACK` on `COMMIT` error) and caught inner-abort detection (`RuntimeError`), moved `PRAGMA foreign_key_check` + `PRAGMA user_version` atomically inside `_migrate_schema()`'s transaction, and rejected whitespace `idempotency_key` values.
     - Fixed Tier-2 `record_cycle_failure_audit` to log the fatal exception (`error_message` / `errors[-1]`) instead of `errors[0]`, preserve active `cb_locked`/`cb_reason`, and redact sensitive tokens (`Bearer`, `sk-`, URL query `token|secret|key|auth=`, Telegram bot tokens, PEM headers) in both Tier-2 DB payloads and `stderr` fallbacks.
     - Added recovery `db.record_bar_audit(..., soak_status="PASS")` in `run_paper_cycle`, aligned `paper.position.closed.v1.aggregate_id` to `f"{account_key}:{pos_key}:{opened_ms}"`, gated `SOAK_KILL_TRIGGERED` on transition, and anchored offline guard timestamps deterministically to UTC midnight.
   - Updated `FROZEN_CODE_HASH` in `tests/test_advisor_guardrails.py:16` to `32f42bcbeecd97dc01457bfad65ddd5d72a8eca2aa28851afbfe819884861e92`; `V35_CORE_FROZEN_HASH` (`6fb049ec0ac94a8a847d1d19a0736649128520093970ca612c3dea5d1479328b`) remained unchanged and passed.
   - `python -m unittest discover -s tests -p "test_*.py" -v`: **206 tests run in 13.427s — `OK (skipped=3)`** (`3` expected cached-365d dataset skips; `0` failures, `0` errors).
   - Read-only web check (`web/node_modules/.bin/tsc.cmd --noEmit`): **exited `0`** (`git diff --name-only origin/main -- web/` is empty).
   - Frozen boundaries (`advisor/**`, `web/**`, `config/**`, `data/**`, `engine/backtest/basket_4h.py`, `engine/strategy/profiles.py`, `engine/strategy/h1_risk.py`, `scripts/**`, `deploy/**`) remain 100% unmodified.
