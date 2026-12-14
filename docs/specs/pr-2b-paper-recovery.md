# Feature Spec: PR #2B — PAPER Downtime Catch-Up, Fail-Closed Market Data & Daemon Hygiene

**Status:** Approved `/spec` — `/plan` created at `docs/specs/pr-2b-paper-recovery.slices.json` (**Awaiting Plan Approval Before `/build`**)  
**Repository:** `https://github.com/trngtrn91/btc-perp-aios`  
**Base Commit (`origin/main`):** `08bdd56` (`PR #2A` `c5bc269` + `PR #3` `MASTER_ROADMAP.md` `08bdd56` merged)  
**Branch / Worktree:** `feat/paper-recovery-pr2b` (`../btc-perp-aios-paper-recovery`)  
**Product Mode:** Personal Trading OS (single operator, SQLite WAL + `BEGIN IMMEDIATE`, zero live exchange orders)  
**Scope:** Strictly **`PTI-02`**, **`PTI-07`**, and **`PTI-15`**

---

## 0. Scope Discipline & Strategy Behavior Freeze

### In Scope (PR #2B Only)
1. **`PTI-02` — Deterministic Multi-Bar Downtime Catch-Up:** Replay all closed 4H bars `(prev_seen_ms, latest_ms]` sequentially for open positions (`CTA`, `WICK`, `S2`), intermediate 8h funding, `CircuitBreaker` daily DD/streaks, and causal H1 MTM hysteresis — with zero retroactive entries on stale bars (`> 900s` old), bar-continuity validation, ambiguity flagging, and 5 independent OHLC characterization tests.
2. **`PTI-07` — Fail-Closed Partial & Invalid Market-Data Handling:** Treat empty/truncated HTTP `200` kline arrays, invalid funding, and interior bar holes as symbol fetch failures; ban `s2_playbook.py` `pos["entry"]` MTM fallback; keep Phase 1 exits active for healthy open symbols while blocking all Phase 2 new risk when any symbol fails.
3. **`PTI-15` — Exchange Filter Fallback Provenance & Daemon Hygiene:** Surface explicit `live` / `cache` / `default_fallback` provenance + errors from `fetch_exchange_filters()`, propagate non-zero CLI exit codes on `DEGRADED_DATA` / `GAP_EXCEEDS_WARMUP`, and harden `scripts/run-paper-daemon.ps1` with an outer single-instance OS mutex, startup identity banner, and alert triggers.

### Explicitly Out of Scope / Deferred
- **`PTI-09`** (macro backtest parity / `calendar_stale`), **`PTI-10`** (dormant WICK diagnostic masking / Phase G `exchange_account_ref`), **`PTI-17`** (`daily_dd_limit_pct` sign docs), **`PTI-11`** (weekly cap Priority Major exemption).
- **All PR #2C Execution-Realism Items:** `PTI-04`, `PTI-05`, `PTI-06`, `PTI-12`, `PTI-14` (gated on separate strategy approval).
- **`PTI-16`** (`web/**` subprocess `POST` routes) and **`deploy/Dockerfile.engine`** (PR #3A).

### Frozen Boundaries & Strategy Behavior Freeze
- **Frozen Paths (Zero Edits Allowed):** `advisor/**`, `web/**`, `config/**`, `data/**`, `.env`, `*.sqlite*`, `*.session`, `*.patch`, `engine/backtest/basket_4h.py`, `engine/strategy/profiles.py`, `engine/strategy/h1_risk.py`, `engine/strategy/macro_guard.py`, `engine/strategy/playbooks.py`, `deploy/**`, `docs/roadmap/MASTER_ROADMAP.md`, `docs/specs/paper-trading-integrity.md`.
- **Zero Strategy Behavior Changes:** Do **not** alter entry/exit rules, indicator thresholds, pyramid weights (`50/30/20` or `60/40`), add-vs-stop ordering, liquidation ordering, gap-through-stop fills, fees (`fee_rt`), slippage (`slip_one_way`), weekly caps, leverage formulas, or equity rounding.

---

## 1. Verified `main` (`08bdd56`) Baseline Audit

All line references below were directly inspected on `feat/paper-recovery-pr2b` at `08bdd56`:

1. **Merged PR #2A Verification (`08bdd56` / `c5bc269` / `6c7606f`):**
   - `HEAD` is `08bdd56` (includes final PR #2A review-fix commit `6c7606f`): `StateDB.verify_or_skip_settled_bar()` fails closed when `closed_bar_digest is None` (`engine/storage/db.py:961-965`); `record_cycle_failure_audit()` redacts all `errors_json` entries via `_sanitize_error_str()` (`db.py:1386-1425`); NOOP `flush_pending()` runs outside Tier-1 `try/except` in `run_paper_cycle()` (`engine/execution/paper_loop.py:1757-1799`); `except:` blocks reuse tracked `(last_cb_locked, last_cb_reason)` without calling `cb.is_locked()`; and `run_all_playbooks_cycle()` only writes `paper_scan_latest.json` inside the non-NOOP branch.
2. **Single-Bar Evaluation, Watermark Jumps & Stale MTM Fallback (`PTI-02`, `PTI-07`):**
   - `process_paper_bar_cycle()` (`paper_loop.py:546`) selects ONLY `idx = len(perp) - 1` (`L597`) using `prev_seen_ms = int(state.get("last_bar_ms_by_symbol", {}).get(sym, 0))` (`L599`), then jumps `last_bar_ms_by_symbol[sym] = b.close_time_ms` (`L1007`), silently skipping all intermediate bars `(prev_seen_ms, b.close_time_ms)` after downtime.
   - `process_s2_bar_cycle()` (`engine/strategy/s2_playbook.py:243`) has the exact same single-bar selection (`L294-296`) and watermark jump (`L556`).
   - Additionally, `s2_playbook.py:371-374` substitutes stale `pos["entry"]` when an open symbol is absent from both `frames` and `live_tickers` (`mark_prices[s] = float((live_tickers.get(s) or {}).get("last_price") or pos["entry"])`), masking unrealized losses during fetch outages and potentially triggering false peak MTM recovery / soak state.
3. **Factual Liquidation vs. Trailing-Stop Ordering Check:**
   - **Confirmed:** `_manage_s2_position()` (`s2_playbook.py:176-199`) evaluates `est_liq_price` *before* `trail_stop` (`if est_liq > 0.0 and (...): hit_reason = "LIQUIDATION" elif ...`), incrementing `state["liquidations_count"]`.
   - **Confirmed:** `_manage_position_on_bar()` in `paper_loop.py:363` (`L405-421`) has **no** `est_liq_price` liquidation check (only Chandelier `trail_stop`). PR #2B **preserves both behaviors unchanged** and locks them via characterization tests.
4. **Exact H1 MTM Mark Convention in Backtest Reference:**
   - **Confirmed:** `engine/backtest/basket_4h.py:223-230` (`_bar_mark_prices`) marks H1 MTM strictly at each closed bar's `perp[pidx].close` (NOT intrabar `high`/`low`), matching `paper_loop.py:485` (`mark_prices = {sym: float(fr["bar"].close) ...}`).
5. **Exact SQLite Schema Constraints & Latest-Audit Queries:**
   - `paper_equity_snapshots`: `PRIMARY KEY (account_key, scanned_at_utc)` (`engine/storage/db.py:306`), indexed by `(account_key, bar_close_ms ASC)`.
   - `paper_bar_audits`: `PRIMARY KEY (account_key, scanned_at_utc)` (`db.py:328`), indexed by `(account_key, scanned_at_utc DESC)`.
   - `paper_cycles.status`: `CHECK (status IN ('COMPLETED', 'NOOP', 'ERROR'))` (`db.py:277, 710`) with partial unique settlement index `idx_paper_cycles_settled_bar` (`UNIQUE (account_key, bar_close_ms) WHERE status = 'COMPLETED' AND bar_close_ms IS NOT NULL` at `db.py:720-722`).
   - `StateDB.load_latest_bar_audit()` (`db.py:1610-1627`) executes `ORDER BY scanned_at_utc DESC LIMIT 1` with **no `soak_status` filter**, meaning a transient `ERROR` or `DEGRADED_DATA` row becomes the returned `prev_soak_status` on the next cycle (`paper_loop.py:1640, 1984`). Unmodified read-only consumers also query `paper_bar_audits` and `paper_equity_snapshots` by `(bar_close_ms DESC, scanned_at_utc DESC)` / `scanned_at_utc DESC` (`advisor/storage.py:3011, 3037, 3241`; `web/src/app/api/playbooks/route.ts:280, 287`).
6. **`fetch_exchange_filters()` & `scripts/run-paper-daemon.ps1`:**
   - Signature: `fetch_exchange_filters(symbols: list[str] | tuple[str, ...] | None = None, *, cache_path: Path | None = None, ttl_sec: float = 86_400.0) -> dict[str, dict[str, Any]]` (`engine/providers/binance_rest.py:211-261`). Currently swallows cache read/parse errors (`L230-231`) and `/fapi/v1/exchangeInfo` network errors (`L259-260`) via `except Exception: pass`, returning hardcoded `DEFAULT_EXCHANGE_FILTERS` (`L16-23`) with zero provenance, and writes the cache file with `Path.write_text` (`L255`) rather than `atomic_write_json`.
   - **Callers & Pagination (`binance_rest.py:49-134, 211-261`):** Sole production caller of `fetch_exchange_filters()` is `paper_loop.py:1892` (`_fetch_shared_market_snapshot`); mocked in `tests/test_multi_playbook.py:413` and `tests/test_paper_atomicity.py:1122`. Verified both `fetch_klines()` (`L49-100`, `limit=1000`, `next_cursor = last_open + step_ms`) and `fetch_funding_history()` (`L103-134`, `limit=1000`, `cursor = last_t + 1`) paginate cleanly across multiple pages when rows exceed 1,000 (e.g., 72d × 1h dynamic funding = 1,728 rows -> 2 pages).
   - **UI & Advisor `diagnostics_json` Seam Check (`advisor/storage.py:3241-3267`; `web/src/app/api/playbooks/route.ts:308-310`; `web/src/components/PlaybookDetailView.tsx:27, 354-379`):** `advisor/storage.py` ignores non-dict values in `diagnostics_json`, **HOWEVER `PlaybookDetailView.tsx:354-379` iterates `Object.entries(diagnostics)` and calls `.toLocaleString()` unconditionally on every top-level entry's `live_price ?? close` and `diag.close`!** Therefore, **NO top-level `"_meta"` key may be written inside `paper_bar_audits.diagnostics_json`** — provenance/ambiguity metadata must live inside valid per-symbol `diagnostics[sym]` dicts, `paper_bar_audits.errors_json`, or top-level `paper_scan_*.json` summaries.
   - **Test Fixture Check (`_make_flat_series(total_bars=185)` in `tests/test_session3_hardening.py`):** Produces `185` perp + `185` spot bars (`span_days = 30.8333`, `close = 1760014399999 .. 1762663999999`) and `93` 8h funding points ending at `1762663999999` (`0.0h` lag vs. `perp[-1].close_time_ms`).
   - **Daemon runner (`scripts/run-paper-daemon.ps1:1-34`):** Loops on `python -m engine.cli positioning | Out-Null` (`L21`) + `python -m engine.execution.paper_loop --all-playbooks` (`L22`), checks `-not $? -or $LASTEXITCODE -ne 0` and sends a Telegram alert via `python -m advisor.cli alert --text ...` (`L23-28`). **Missing/Broken:** No outer single-instance file lock, no startup identity banner, ignores non-zero `engine.cli positioning` exit, and line 20 has PowerShell double-quoted `$0` variable expansion rendering `"" positioning refresh...` instead of literal `\$0`.

---

## 2. `PTI-02` — Deterministic Multi-Bar Downtime Catch-Up Specification

### 2.1 Execution Entry Points Covered
All production and parity entry points MUST share the same bar-iteration/validation semantics:
- `run_paper_cycle()` (`paper_loop.py:1506`) — standalone single-profile runner (including legacy `cli` / smoke usage).
- `run_all_playbooks_cycle()` (`paper_loop.py:1926`) — both `cta_h1_profile` (`v3.5-cta-core-h1`) and `cta_s2` (`cta-s2-500`) branches.
- `process_paper_bar_cycle()` & `process_s2_bar_cycle()` — remain single-bar deterministic pure transition functions (`target_close_ms: int | None = None` or explicit bar index slice ending at `idx`), so `engine/execution/parity_replay.py` continues calling them one bar at a time with zero behavioral change.

### 2.2 Cold-Start Bootstrap Rule
- If a symbol's watermark `last_bar_ms_by_symbol.get(sym, 0)` is missing/`0`/`None` **and** no open position exists for `sym` (fresh account or newly added universe symbol), bootstrap cleanly: pin `effective_start_ms[sym] = perp[-2].close_time_ms` while leaving stored `last_bar_ms_by_symbol[sym] = 0` pre-cycle so ONLY the single latest closed bar `perp[-1]` evaluates (then updates `last_bar_ms_by_symbol[sym] = perp[-1].close_time_ms`). **Must NEVER replay 35d of historical warmup bars or trigger `GAP_EXCEEDS_WARMUP`.**
- Defensive edge case: if an open position exists in `paper_positions` (`opened_at_ms > 0`) while `last_bar_ms_by_symbol.get(sym, 0) == 0`, anchor `prev_seen_ms[sym] = int(pos["opened_at_ms"])` so open trades never skip replay or double-process their entry bar.

### 2.3 Warmup Lookback Depth, Auto-Expansion & Hard Gap Ceiling
- Causal features at bar index `idx` require at least `MIN_WARMUP_BARS = 161` bars (`150` EMA150 warmup + lookback margin; `paper_loop.py:594`).
- Computing per account from its oldest positive `prev_seen_ms` across active symbols (`min_prev_ms`):
  - `missed_bars = max(0, math.floor((now_ms - min_prev_ms) / 14_400_000))`
  - `required_bars = 161 + missed_bars + 10` (`10`-bar safety buffer)
  - `required_days = max(days_warmup, math.ceil(required_bars / 6) + 2)` (6 × 4H bars/day)
  - `funding_days = max(35, required_days + 5)` (fits up to 66-day funding lookback cleanly inside `MAX_FETCH_DAYS = 72`, ensuring `>= 30d` funding z-score history precedes the *oldest* replayed bar)
- **Hard Cap, Auto-Expansion & Per-Account Isolation:**
  - `MAX_CATCHUP_BARS = 180` (30 days of 4H downtime) and `MAX_FETCH_DAYS = 72` (~432 4H bars / ~216 8h funding points, safely within Binance `limit=1000` cursor pagination).
  - Pre-fetch uses `now_ms` ONLY to compute bounded `required_days`: exclude any account whose `math.floor((now_ms - min_prev_ms) / 14_400_000) > MAX_CATCHUP_BARS` from expanding shared `required_days` (clamped at `MAX_FETCH_DAYS`), so an isolated >30d-stale account cannot bloat fetches for healthy siblings and historical fixture tests with unpatched `now_utc` never falsely abort pre-fetch.
  - Trigger the actual **`GAP_EXCEEDS_WARMUP` (exit `5`)** abort **post-fetch** per account when `math.floor((perp[-1].close_time_ms - prev_seen_ms[sym]) / 14_400_000) > MAX_CATCHUP_BARS` OR when `validate_symbol_dataset(..., require_bridge=True)` finds that `perp` cannot bridge back to `prev_seen_ms[sym]` with `>= 161` prior warmup bars. Record `record_cycle_failure_audit(..., soak_status="GAP_EXCEEDS_WARMUP", rollback_confirmed=False, error_stage="catchup_gap")` without mutating state, let healthy sibling accounts continue cleanly (`per-account isolation`), and enforce CLI precedence `1 > 5 > 4 > 0`.

### 2.4 Bar Continuity Validation
- **Isolated pure validator in `engine/providers/binance_rest.py`:** Add `validate_symbol_dataset(...)` accepting `(perp, spot, funding, *, prev_seen_ms: int = 0, now_ms: int | None = None, require_bridge: bool = False)` and returning normalized `(perp, spot, spot_map, funding)` or raising `ValueError`:
  1. **Perp & Spot dedupe/sort/conflict:** Exclude still-open candles where `close_time_ms > now_ms`; deduplicate identical `(open_time_ms, close_time_ms)` candles if OHLCV (and `taker_buy_volume`) match, or **fail closed** on conflicting duplicate OHLCV (`abs(a - b) > 1e-12`); sort ascending by `close_time_ms`.
  2. **Minimum length & continuity (`perp` & `spot`):** Enforce `len(perp) >= 161` and `len(spot) >= 161`. Over at least `[max(0, first_unseen_idx - 160) .. len(perp) - 1]`, require consecutive `open_time_ms` step `== 14_400_000` AND `0 < (close_time_ms - open_time_ms) <= 14_400_000`. Every unseen `perp` bar `> prev_seen_ms` MUST have its `open_time_ms` present in `spot_map`.
  3. **Non-cold-start bridge check:** When `prev_seen_ms > 0` (`require_bridge=True`), locate `first_unseen_idx` (first `perp` bar with `close_time_ms > prev_seen_ms`, or `len(perp)` if already up to date); require `first_unseen_idx >= 161` and `abs(perp[first_unseen_idx - 1].close_time_ms - prev_seen_ms) <= 1`.
  4. **Funding validation:** Dedupe/sort ascending by `funding_time_ms`; require non-empty `funding`, latest `funding_time_ms` within `16h` (`57_600_000 ms`) of `perp[-1].close_time_ms`, and gross-truncation floor `len(funding) >= max(1, int(span_days * 2))` (verified compatible with `_make_flat_series(185)`: `93 >= 61`, `0.0h` lag). Any violation marks the symbol invalid (`PTI-07`).

### 2.5 Divergent Per-Symbol Watermarks & Timeline Replay
- Build sorted chronological replay timeline `T = sorted({b.close_time_ms for valid sym in universe for b in perp if b.close_time_ms > effective_start_ms[sym]})`.
- At each bar `ts in T`:
  - Each valid symbol `sym` builds its causal feature frame from slice `perp[:idx_at_ts + 1]` (only when `ts in idx_by_ms[sym]` and `idx_at_ts >= 160` and `ts > prev_seen_ms[sym]`).
  - Phase 1 position management and Phase 2 entry evaluation run ONLY when `ts > prev_seen_ms[sym]` (guarantees a caught-up symbol is never double-managed while a lagging sibling replays).
  - **Missing open-symbol bar at intermediate `ts`:** If an open position's symbol has no bar at `ts` (e.g., stagger or fetch failure during degraded catch-up), Phase 1 skips that symbol safely (`last_bar_ms_by_symbol[sym]` does not advance), and H1 / S2 MTM evaluation treats it identically to `missing_open_mark` (freeze `peak_mtm_equity`, `mtm_dd_pct`, `h1_tier`, `active_risk_pct`; never substitute `pos["entry"]`).
  - Pass explicit `bar_eval_utc = datetime.fromtimestamp(ts / 1000.0, tz=timezone.utc)` into cycle evaluation ONLY for timestamp comparisons if distinct from wall-clock `now_utc`? **CRITICAL RULE:** Pass `now_utc` (wall clock) for `bar_age_sec = (now_utc - ts)` staleness gating so ALL past downtime bars `(now_utc - ts) > 900.0s` fail `bar_stale` and produce **zero retroactive Phase 2 entries**; pass historical `ts` into `CircuitBreaker.is_locked(ts, equity)` and `CircuitBreaker.record_trade_result(ts, ...)` so `00:00 UTC` daily DD/streak rollovers match live/backtest history!

### 2.6 Transaction Granularity, PR #2A Schema Compatibility & Event Semantics
- **Chosen Design: One Tier-1 `BEGIN IMMEDIATE` Transaction Per Replayed Bar `ts`:**
  - Refresh `state_backup = copy.deepcopy(state)` and `cb_snap = cb.snapshot_config()` at the **top of every bar `ts_k`**.
  - Evaluate synchronization & `degraded_data` (including candle-close stagger `perp[-1].close_time_ms < max_latest_close_ms`) **per bar `ts_k`** so earlier synchronized bars still settle `COMPLETED` with `bar_close_ms = ts_k` and only unsynchronized/staggered bars set `bar_close_ms = None` and `soak_status = 'DEGRADED_DATA'`.
  - Pass `live_tickers = {}`, `book_tickers = {}`, and explicit `allow_entries = (k == N - 1)` into `process_paper_bar_cycle()` / `process_s2_bar_cycle()` on every intermediate catch-up bar `k < N - 1` (plus `allow_entries = False` when `degraded_data = True`).
  - On bar `ts_k` (`k = 0 .. N-1`):
    1. Open `with db.transaction():`.
    2. If bar `ts_k` is fully synchronized across all `universe` symbols (`not degraded_at_k`), compute `digest_k = compute_closed_bar_digest(sliced_datasets_at_ts_k, universe, ts_k)` and check `db.verify_or_skip_settled_bar(account_key, ts_k, digest_k)` (resuming mid-crash recovery skips already-committed bars as clean `NOOP`s or stops on conflict).
    3. Persist `save_paper_state(...)`, `record_paper_cycle(...)`, `record_quote_telemetry(...)` *(final bar `k == N-1` only)*, `record_equity_snapshot(...)`, `record_bar_audit(...)`, and Tier-1 `paper_events`.
    4. Track last committed snapshot post-commit; write derived `atomic_write_json` snapshots **once in `finally:`** from that last committed snapshot whenever `>= 1` bar committed cleanly in Tier-1.
- **Solving `PRIMARY KEY (account_key, scanned_at_utc)` Collision (`db.py:306, 328`) Within One Catch-Up Run:**
  - Anchor the batch start timestamp monotonically across existing rows in BOTH `paper_bar_audits` and `paper_equity_snapshots`:
    `base_dt = max(now_utc - timedelta(microseconds=(N - 1)), max_db_ts + timedelta(microseconds=1))`
    `bar_scanned_at_utc(k) = (base_dt + timedelta(microseconds=k)).isoformat()`
  - Also pass that slotted timestamp (`error_scanned_at`) for Tier-2 `ERROR` / `GAP_EXCEEDS_WARMUP` failure audits so mid-catch-up failures after bar `k` never collide on `PRIMARY KEY (account_key, scanned_at_utc)`.
- **Fixing `prev_soak_status` Across `ERROR` / `DEGRADED_DATA`:**
  - Add `StateDB.load_latest_operational_soak_status(account_key: str) -> str` querying the latest `paper_bar_audits` row where `soak_status NOT IN ('ERROR', 'DEGRADED_DATA', 'GAP_EXCEEDS_WARMUP')` (default `'PASS'`), and reuse `StateDB.record_cycle_failure_audit()` by adding optional `soak_status: str = "ERROR"` and `rollback_confirmed: bool = True` instead of adding a duplicate helper.

### 2.7 Funding Accrual, Pyramid Limitations & Ambiguous OHLC Telemetry
- **Funding:** At bar `idx_k` (`ts`), accrue ONLY `prev_bar_ms < fp.funding_time_ms <= ts` (where `prev_bar_ms` is `perp[idx_k - 1].close_time_ms` / last seen bar) priced at `perp[idx_k].close` and active `pos["qty"]` BEFORE Phase 1 exit check on bar `idx_k` (matching frozen `main` / `basket_4h.py`). Once a position closes on bar `ts_exit`, it is deleted from `open_positions` and receives **zero** funding on subsequent bars `ts > ts_exit`.
- **Known Paper-vs-Live Limitation (Offline Pyramid Fills):** Replay allows pending Leg 2 / Leg 3 pyramid fills during offline bars using causal OHLC (`high`/`low` crossing pending limit/trigger level). This assumes resting entry orders + updated stop brackets are staged on the exchange; live User Data Stream synchronization is deferred until **PR #5**.
- **Ambiguous OHLC Diagnostics (`diagnostics_json`, Zero New SQLite Columns):**
  - Compute non-invasive characterization flags during each bar's Phase 1 open-position management and attach to `paper_bar_audits.diagnostics_json[sym]` (plus aggregate counter into `paper.bar.catchup_replayed.v1.ambiguous_count`):
    - `ambiguous_same_bar_add_stop: bool` — `True` when a pending unfilled pyramid leg trigger AND `trail_stop` were both touched on the same closed candle `b`.
    - `gap_through_stop: bool` & `open_vs_stop_delta_bps: float | None` — `True` when `TRAIL_STOP` exit triggers and `b.open` opened strictly past `trail_stop` (`b.open < trail_stop` Long; `b.open > trail_stop` Short), recording signed `round(((b.open - trail_stop) / trail_stop) * 10000, 2)` (negative on Long gap-down, positive on Short gap-up).
    - *(No `db.py` schema migration required for these flags.)*

---

## 3. `PTI-07` — Fail-Closed Partial & Invalid Market-Data Handling

### 3.1 Invalid Response Detection
Treat ANY of the following as a failed symbol dataset (adding `f"{sym}: <reason>"` to `errors` and **omitting `sym` from healthy `symbol_datasets`**):
1. Exception raised during `fetch_klines` (perp or spot) or `fetch_funding_history`.
2. Empty or truncated kline response (`len(perp) < 161` or `len(spot) < 161` after removing unclosed bars).
3. Bar continuity check failure (interior `close_time_ms` gap != `14_400_000 ms`, duplicate conflicting candles).
4. Spot map mismatch where the closed `perp` bar `b.open_time_ms` is missing from `spot_map` (only when `spot` fetch failed/truncated; verify normal zero-volume tolerance isn't broken — require `len(spot) >= 161` and latest `perp` bar within spot span or continuous spot series).
5. `fetch_funding_history` returns empty list `[]` across `>= 35` days (real Binance USDⓈ-M perps settle every 8h -> `>= 105` points; an empty funding response is invalid/degraded) or raises.

### 3.2 Open Symbol vs. Flat Symbol Partial Fetch Behavior
- **Phase 1 Exits Stay Active:** Healthy open symbols (`sym in valid_datasets`) MUST still run Phase 1 stops/exits on closed bars so a single symbol's outage never leaves a healthy position unprotected. Failed symbols keep their open positions untouched and **never advance `last_bar_ms_by_symbol[failed_sym]`**.
- **If an *Open-Position* Symbol Fails (`failed_sym in open_symbols`):**
  1. Ban `s2_playbook.py:374` `pos["entry"]` MTM fallback strictly (`s2_playbook.py` mirrors `paper_loop.py`'s `missing_open_mark` freeze: hold `peak_mtm_equity`, `mtm_dd_pct`, `h1_tier`, `active_risk_pct` frozen rather than computing artificial recovery on stale `entry`). Note: if `live_tickers` also lacks the symbol, MTM freezes cleanly without raising; `live_tickers` fallback in `paper_loop.py:480` stays for live price if `live_tickers` succeeded, **or** if `missing_open_mark` -> freeze. Specifically, `s2_playbook.py:374` MUST NOT fall back to `pos["entry"]`.
  2. Block **all** new Phase 2 entries for that account in the cycle (`degraded_data = True`).
  3. Record `soak_status = "DEGRADED_DATA"` in `paper_bar_audits` and surface diagnostic `DEGRADED_DATA_MISSING_FEED`.
- **If a *Flat* Symbol Fails (`failed_sym not in open_symbols`):**
  1. Still set `degraded_data = True`, `soak_status = "DEGRADED_DATA"`, and **block all Phase 2 entries for the whole account in that cycle** (so a missing Priority Major like `BTCUSDT` never allows a lower-priority alt to take a shared portfolio slot or heat budget during partial outage).

### 3.3 Rolled-Back `ERROR` Cycle vs. Committed `DEGRADED_DATA` Cycle
PR #2A enforces `CHECK (status IN ('COMPLETED', 'NOOP', 'ERROR'))` on `paper_cycles` (`db.py:277`). Without any SQLite table rebuild:

| Condition | Tier-1 Fate | `paper_cycles.status` | `paper_cycles.bar_close_ms` & `digest` | `paper_bar_audits.soak_status` | `paper.cycle.failed.v1` | CLI Exit Code |
|---|---|---|---|---|---|---|
| **Uncaught exception / conflict / `COMMIT` fail** | **Rolled back** | `'ERROR'` (via Tier-2 `record_cycle_failure_audit`) | `event_bar_ms`, `NULL` (does not lock bar) | `'ERROR'` | **Yes** (`rollback_confirmed=True`) | `1` |
| **Partial fetch (`degraded_data=True`), Phase 1 healthy exits run** | **Committed** (healthy exits/state saved!) | `'COMPLETED'` | `NULL`, `NULL` (**MUST NOT lock `(account_key, ts)`** so retry recovers failed symbol!) | `'DEGRADED_DATA'` | **NO** (`rollback_confirmed=True` would be FALSE/lying!) | `4` (`DEGRADED_DATA`) |
| **Downtime gap > cap (`GAP_EXCEEDS_WARMUP`)** | **Aborted pre-tx / zero state change** | `'ERROR'` | `latest_bar_ms`, `NULL` | `'GAP_EXCEEDS_WARMUP'` | **Optional/Tier-2 (`rollback_confirmed=False`, `error_stage='catchup_gap'`)** | `5` (`GAP_EXCEEDS_WARMUP`) |

- **Critical Invariant:** When a degraded cycle commits a healthy symbol's Phase 1 exit in Tier-1, **never** call `record_cycle_failure_audit()` (whose schema hardcodes `rollback_confirmed=True`). Only mark `soak_status = "DEGRADED_DATA"` inside the Tier-1 transaction, leave `paper_cycles.bar_close_ms = None`, and have `paper_loop.py:main()` exit `4` after `run_paper_cycle()` / `run_all_playbooks_cycle()` finishes so every healthy exit persists AND the operator receives a Telegram alert.

---

## 4. `PTI-15` — Exchange Filter Provenance, CLI Exit Codes & Daemon Hygiene

1. **`fetch_exchange_filters()` Provenance & Atomic Cache (`engine/providers/binance_rest.py:211-261`):**
   - Preserve exact return type `dict[str, dict[str, Any]]` so all callers/tests patching `fetch_exchange_filters` keep working without signature breakage.
   - Add optional keyword parameter `meta_out: dict[str, Any] | None = None`. Populate `meta_out` with:
     - `"source"`: `"live"` | `"cache"` | `"stale_cache"` | `"default_fallback"` (callers read `filter_meta.get("source", "unknown")` safely when test mocks omit populating `meta_out`)
     - `"fetched_at_epoch_sec"`: `float | None`
     - `"error"`: sanitized single-line error string (`None` when live or fresh cache succeeded)
   - Write cache file atomically via `atomic_write_json` (`engine/storage/atomic.py`) instead of raw `Path.write_text`.
   - Record filter provenance inside each valid `diagnostics[sym]` entry (`"exchange_filters_source": filter_meta.get("source", "unknown")`), at top-level `exchange_filters_meta` in `paper_scan_*.json` summaries (never as a `"_meta"` key inside `diagnostics_json`), and append non-empty fallback errors to `paper_bar_audits.errors_json` **without flipping `soak_status` to `DEGRADED_DATA` on `default_fallback`**.
2. **CLI Non-Zero Exit Codes (`paper_loop.py:main()`):**
   - `0`: All playbooks clean `COMPLETED` or `NOOP`.
   - `1`: Tier-1 rollback, `CycleIdempotencyConflictError`, or uncaught playbook failure.
   - `2`: `DirtyWorkingTreeError`.
   - `3`: `LockAcquisitionError`.
   - `4`: At least one enabled playbook recorded `soak_status == "DEGRADED_DATA"`.
   - `5`: At least one enabled playbook hit `GAP_EXCEEDS_WARMUP`.
   - **Deterministic Multi-Playbook Exit Precedence:** Strictly **`1 > 5 > 4 > 0`** (`2` dirty tree and `3` lock unchanged pre-cycle).
   - Summary JSON still prints to `stdout` before `stderr` error + `SystemExit(code)` on `DEGRADED_DATA` (`4`) / `GAP_EXCEEDS_WARMUP` (`5`) so healthy partial exits / sibling results remain inspectable.
3. **PowerShell Daemon Hardening (`scripts/run-paper-daemon.ps1`):**
   - **Outer Single-Instance Exclusive File Lock:** Acquire an exclusive OS file lock on `data/paper_daemon.lock` using `[System.IO.FileStream]` (`[System.IO.FileMode]::OpenOrCreate`, `[System.IO.FileAccess]::ReadWrite`, `[System.IO.FileShare]::None`); exit `3` with clear warning + alert if another daemon holds the lock; release cleanly in `try { ... } finally { ... }`.
   - **Startup Identity Banner & `-Once` Switch:** Support optional `[switch]$Once` for clean single-iteration smoke tests; resolve repo `$root` via `Split-Path -Parent $PSScriptRoot`, `Set-Location $root`, and log: resolved `$root`, `git rev-parse --short HEAD` (`"untracked"` if `.git` absent), resolved `data/state.sqlite` path, `config/playbooks.yaml` path, and active enabled accounts.
   - **Loop Hygiene:**
     - Escape `$0` -> `` `$0 `` on line 20.
     - Check `$LASTEXITCODE` on `python -m engine.cli positioning` (`L21`) and log a `Write-Warning` on failure (non-fatal to PAPER scan, or surface warning).
     - Preserve `$LASTEXITCODE` on `python -m engine.execution.paper_loop --all-playbooks` (`L22`) and dispatch Telegram alert (`python -m advisor.cli alert --text ...`) for **any** non-zero exit (`1`, `2`, `3`, `4`, `5`), including the exit code (`DEGRADED_DATA`, `GAP_EXCEEDS_WARMUP`, `DIRTY_TREE`, etc.) in the alert text.

---

## 5. Exact Proposed `allowed_files` List (PR #2B)

Only these files may be touched in PR #2B implementation:
- `engine/execution/paper_loop.py`
- `engine/strategy/s2_playbook.py`
- `engine/providers/binance_rest.py`
- `engine/storage/db.py` *(minimal additions only: `load_latest_operational_soak_status`, `GAP_EXCEEDS_WARMUP` safe audit path, zero table rebuilds)*
- `scripts/run-paper-daemon.ps1`
- `tests/test_paper_recovery.py` *(new deterministic catch-up, fail-closed, & daemon test suite)*
- `tests/test_paper_atomicity.py` *(extend seam / multi-bar transaction tests if needed)*
- `tests/test_multi_playbook.py` *(extend S2 fail-closed / filter provenance tests)*
- `tests/test_advisor_guardrails.py` *(**Line 16 `FROZEN_CODE_HASH` ONLY**; `V35_CORE_FROZEN_HASH` strictly locked)*
- `docs/specs/pr-2b-paper-recovery.md` & `docs/specs/pr-2b-paper-recovery.slices.json`

---

## 6. Read-Only 4-State UI Data Contract (`AGENTS.md` §3)

`web/**` and `advisor/**` remain 100% unmodified; PR #2B preserves their read-only contracts:

| UI State | Contract Preserved by PR #2B |
|---|---|
| **1. Empty** | Cold-start empty DB initializes `paper_account_state` cleanly and evaluates only the latest closed bar (`0` trades/snapshots replayed from 35d history). |
| **2. Initial Skeleton Loading** | All kline/funding auto-expansion fetches run strictly outside SQLite locks; per-bar catch-up transactions stay short (`< 50ms` target per bar) under WAL. |
| **3. Silent Background Refresh** | Monotonic microsecond `scanned_at_utc` + non-NOOP `paper_scan_latest.json` atomic writes guarantee newest snapshot ordering in `web/src/app/api/playbooks/route.ts` and `ReadOnlyCoreReader`. |
| **4. Non-Blocking Error** | `DEGRADED_DATA`, `GAP_EXCEEDS_WARMUP`, and `ERROR` surface cleanly in `paper_bar_audits.soak_status` + `errors_json` while leaving last valid positions/equity intact. |

---

## 7. Independent Deterministic Acceptance Tests (All External I/O Mocked)

Parity with `basket_4h.py` alone is **NOT** sufficient. Every test below uses deterministic synthetic datasets (zero live Binance/Telegram/Sheets calls):

### 7.1 Five OHLC Intrabar Characterization Tests *(Locking Frozen `main` Behavior)*
1. **Same-Candle Add + Stop Touch:** Synthetic candle whose `[low, high]` touches both an unfilled pending pyramid leg (`p2`) and `trail_stop`. Assert frozen `main` behavior executes unchanged (add fills before stop check, sizing `net_pnl`/`equity_after` identically to `main`) **AND** `diagnostics_json[sym]["ambiguous_same_bar_add_stop"] == True` and `paper.bar.catchup_replayed.v1.ambiguous_count >= 1`.
2. **Gap-Through-Stop:** Synthetic bars with `b.open < trail_stop` (Long) and `b.open > trail_stop` (Short). Assert frozen `main` fill at `trail_stop * (1 ± slip_one_way)` is preserved unchanged **AND** `diagnostics_json[sym]["gap_through_stop"] == True` with exact signed `open_vs_stop_delta_bps`.
3. **Multi-Bar Downtime Funding & `00:00 UTC` CB Rollover:** 4-bar downtime (`16h`) spanning two 8h funding timestamps AND a `00:00 UTC` day boundary, where an open position stops out on **bar 2 of 4**. Assert funding #1 accrues at **bar 2's `b.close` and pre-exit `qty`** (never bar 4's!), funding #2 accrues **`0.0`** post-exit, and `CircuitBreaker` daily DD/streaks attribute bar 2's PnL to bar 2's UTC date and roll cleanly into day +1 on bars 3–4.
4. **Liquidation vs. Stop Touch (S2 vs. CTA/H1):** Synthetic flash-wick bar hitting both `est_liq_price` and `trail_stop`. Assert frozen `main` behavior: `s2_playbook.py` records `exit_reason="LIQUIDATION"` and increments `liquidations_count`, while `paper_loop.py` (CTA/H1) records `exit_reason="TRAIL_STOP"`.
5. **Ambiguous 3-Bar OHLC Sequence:** 3-bar downtime containing breakout signals older than `900s` plus an ambiguous add/stop candle. Assert **zero retroactive Phase 2 entries**, exact deterministic diagnostic flags, and identical equity trajectory on replay.

### 7.2 Continuity, Fail-Closed & Daemon Acceptance Tests
6. **Cold-Start Bootstrap:** Empty DB (`last_bar_ms_by_symbol == {}`) with 200 historical bars evaluates ONLY bar `[-1]` (`bars_replayed == 0` catch-up events, no `GAP_EXCEEDS_WARMUP`).
7. **Warmup Auto-Expansion & `GAP_EXCEEDS_WARMUP`:** 10-day (60-bar) downtime auto-expands `days_warmup` cleanly and replays all 60 bars; >30-day (`>180`-bar) gap fails closed with `soak_status="GAP_EXCEEDS_WARMUP"`, `0` state mutations, and CLI exit code `5`.
8. **Bar Continuity & Input Validation:** Unclosed tail candles (`close_time_ms > now_ms`), duplicate identical candles, conflicting duplicate OHLCV, out-of-order bars, and interior missing-bar hole (`8h` gap between consecutive bars) — verify clean normalization vs. fail-closed rejection on conflict/hole.
9. **Mid-Catch-Up Crash & Resume + `scanned_at_utc` Uniqueness:** Fault-inject crash after bar 2 of 4 during catch-up; verify bars 1–2 committed cleanly, then retry resumes at bar 3 with zero duplicate closes, zero `paper_bar_audits` / `paper_equity_snapshots` PK collisions, and monotonic `scanned_at_utc` ordering. Also verify `SOAK_KILL_TRIGGERED` does not re-emit after intermediate `ERROR`/`DEGRADED_DATA`.
10. **Divergent Per-Symbol Watermarks:** Symbol A already caught up to bar `T`, Symbol B behind at `T - 8h`; verify replay runs bars `T - 4h` and `T` for Symbol B ONLY while Symbol A's open position is never double-managed and missing-mark H1/S2 MTM freezes cleanly.
11. **Partial Fetch (`PTI-07`, CTA & S2):**
    - Open `ETHUSDT` fails REST (`Exception` or empty HTTP `200` `[]`) while `BTCUSDT` hits `trail_stop`: assert `BTCUSDT` exits cleanly, `ETHUSDT` stays open with watermark frozen, S2 NEVER substitutes `pos["entry"]` as mark price, Phase 2 opens `0` new trades (even on healthy flat symbols), `soak_status="DEGRADED_DATA"`, `paper_cycles.bar_close_ms IS NULL`, `paper.cycle.failed.v1` is **NOT** emitted (`rollback_confirmed=True` never falsely logged), CLI exits `4`, and a subsequent full-fetch retry settles `COMPLETED` cleanly.
    - Flat symbol fails REST while all open symbols are healthy: assert `soak_status="DEGRADED_DATA"` and `0` Phase 2 entries on healthy siblings.
12. **Exchange Filter Provenance, Daemon Lock/Banner & Unmocked Seam (`PTI-15`):**
    - Test `fetch_exchange_filters()` `live`, `cache`, and `default_fallback` provenance + atomic cache write + audit surfacing.
    - PowerShell smoke test invoking `scripts/run-paper-daemon.ps1` (mutex contention returns non-zero cleanly, startup identity banner prints SHA/paths/accounts, mocked CLI exit `4`/`5` triggers alert call).
    - **Unmocked `ReadOnlyCoreReader` Seam Test:** Run catch-up recovery and `DEGRADED_DATA` cycle via `paper_loop`, then inspect via real unmodified `advisor.storage.ReadOnlyCoreReader` (`load_snapshot`, `load_playbook_telemetry`, `load_open_book_state`).

---

## 8. Chaos & Failure Modes Table (`AGENTS.md` §4)

| Pillar (`AGENTS.md` §4) | Chaos Scenario | PR #2B Hardened Behavior | Verification Test |
|---|---|---|---|
| **1. Laptop Sleep & Network Drops** | Sleep across 1–180 missed 4H bars; crash mid-catch-up | Chronological per-bar `BEGIN IMMEDIATE` replay `(prev_seen_ms, latest_ms]`, auto-expanded warmup, zero stale entries, monotonic microsecond PKs, crash-safe resume | Tests 3, 7, 9, 10 |
| **2. Stale Data & Fail-Closed Execution** | Empty `200` klines, missing funding, interior bar hole, partial REST outage, gap `> 30d` | Healthy Phase 1 exits remain active; failed symbol watermark frozen; S2 `pos["entry"]` MTM banned; all Phase 2 entries blocked; `GAP_EXCEEDS_WARMUP` / `DEGRADED_DATA` exits `5` / `4` | Tests 7, 8, 11 |
| **3. Double-Clicks & Concurrency** | Duplicate daemon launch across terminals; concurrent bar + catch-up | Workspace-scoped outer daemon OS mutex in `.ps1`; inner `ExecutionLock`; per-bar `verify_or_skip_settled_bar` inside `BEGIN IMMEDIATE` | Tests 9, 12 |
| **4. Config & Process Hygiene** | Missing `.git` or arbitrary CWD launch; `/fapi/v1/exchangeInfo` down | CWD-safe `$root` resolution + startup identity banner; `fetch_exchange_filters` provenance + atomic cache; existing `PRAGMA foreign_keys=ON` | Test 12 |
| **5. Zero Silent Failures** | Failed `positioning`, `DEGRADED_DATA`, or `GAP_EXCEEDS_WARMUP` exit | Non-zero CLI exits (`1`, `2`, `3`, `4`, `5`); Telegram alert on any non-zero daemon exit; ambiguity flags & filter fallback errors persisted in `paper_bar_audits` | Tests 1, 2, 11, 12 |

---

## 9. Approved Operator Decisions (2026-12-14)

All four design decisions are **Approved** and locked into `docs/specs/pr-2b-paper-recovery.slices.json`:

1. **Catch-Up Horizon Cap (`MAX_CATCHUP_BARS = 180` / 30 days, `MAX_FETCH_DAYS = 72`):** Uses `math.floor` for `missed_bars`, fits 66-day funding lookbacks cleanly under verified `binance_rest.py` `limit=1000` cursor pagination, and enforces **per-account isolation** (one >30d stale account fails closed with `GAP_EXCEEDS_WARMUP` without blocking sibling accounts).
2. **`paper.bar.catchup_replayed.v1` Cadence:** Emits one event per committed historical catch-up bar (`k < N - 1`, `bars_replayed = 1`, `from_ms = ts - 14_400_000`, `to_ms = ts`), using `idempotency_key = f"catchup:{account_key}:{ts}"` on synchronized bars and `f"catchup:{account_key}:{ts}:{syms_hash}"` on unsynchronized/degraded bars so recovery retries never collide.
3. **CLI Exit Codes & Precedence:** Exit `4` (`DEGRADED_DATA`) and `5` (`GAP_EXCEEDS_WARMUP`) with deterministic multi-playbook precedence **`1 > 5 > 4 > 0`** (`2` dirty tree and `3` lock unchanged).
4. **Flat-Symbol Partial Outage Policy:** Block all Phase 2 entries for the account whenever ANY universe symbol fails fetch/validation, while keeping Phase 1 exits active for healthy open symbols.

---

## 10. Verification Closeout (Slice 2B-5)

- **Python Test Suite (`python -m unittest discover -s tests -p "test_*.py" -v`):** `Ran 237 tests ... OK (skipped=3)` (the 3 skipped tests are cached-365d-dataset optional tests when `data/historical/*.json` is absent).
- **Guardrails (`tests/test_advisor_guardrails.py`):** Updated `FROZEN_CODE_HASH` to `2146bd4f706ed1fe13e140f3e94acc77b3b39b7526e44e8e1e71b139f1ac0428`; `V35_CORE_FROZEN_HASH` passed bit-for-bit untouched.
- **Boundary Integrity:** Zero edits to `advisor/**`, `web/**`, `config/**`, `engine/backtest/basket_4h.py`, `engine/strategy/profiles.py`, `h1_risk.py`, `macro_guard.py`, `playbooks.py`, `deploy/**`, or `docs/roadmap/MASTER_ROADMAP.md`.
