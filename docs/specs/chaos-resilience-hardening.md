# Feature Specification: Chaos-Resilience Hardening Across Advisor & Paper Daemons

**Status:** `V1 (Approved — SL & LIQ auto-settlement only; TP stays reference)`
**Worktree / Branch:** `..\btc-perp-aios-chaos-hardening` (`feat/chaos-resilience-hardening`)

---

## 1. Objective

Harden the Advisor sidecar, Next.js Open Book controls, and background runners against the 5 real-world failure modes identified during chaos review:
1. Laptop sleep / network drops killing the entire `advisor.cli daemon` process.
2. Binance fetch timeouts silently settling Advisor paper entries, pyramid adds, and manual closes at stale/zero-PnL prices, plus open Advisor positions lacking automated `SL`/`LIQ` settlement.
3. UI double-clicks and slow-network notification retries causing skipped pyramid legs or duplicate Telegram `OPENED` alerts.
4. Multi-instance daemon collisions, working-directory path drift in the Web API, and silent failures in `run-paper-daemon.ps1`.
5. Silent missed Core-6 entries when laptop sleep triggers `STALE_BAR_MISSED_CLOSE`, and unhandled exceptions in Telethon event handlers.

---

## 2. Schemas, Contracts & Design by Area

### Area 1 — Fault-Isolated Supervised Advisor Daemon (`advisor/cli.py`)
- **`supervise_async_task(name, coro_factory, *, initial_delay_sec=2.0, max_delay_sec=60.0)`:**
  - Wraps each background subsystem (`svc.run_forever`, `brief_scheduler_loop`, `open_book_watcher_loop`, `advisor_position_monitor_loop`, `run_telethon_listener`) independently inside `_run_daemon_async`.
  - If any subsystem raises an unexpected exception (e.g., Telethon disconnect after laptop sleep or socket reset), logs the failure and restarts **only that subsystem** with exponential backoff (`2s -> 4s -> 8s -> ... -> 60s` max; resets backoff cleanly after healthy run duration).
  - Propagates `asyncio.CancelledError` cleanly on shutdown without retry loops.
- **Result:** A Telethon or network blip never terminates the Drop-Box bot, Open Book Watcher, Brief Scheduler, or Position Monitor.

### Area 2 — Fail-Closed Live Pricing & Automated Advisor `SL`/`LIQ` Settlement
- **Web Paper Endpoints (`web/src/app/api/advisor/positions/route.ts`, `web/src/app/api/advisor/positions/[id]/route.ts`):**
  - Remove silent fallbacks to `card.entry_ref`, `nextLeg.price`, and `existing.entry_price` when `fetchLiveMarkPrices(symbol)` cannot return a valid positive mark price.
  - Accept optional explicit positive finite `fill_price` (`POST` open / `PATCH ADD_LEG`) or `exit_price` (`PATCH CLOSE`) when intentionally provided; otherwise fetch live mark price from Binance and **fail closed with HTTP `503`** (`{"error": "Live mark price unavailable for <SYMBOL>; retry when network is restored"}`) if unavailable.
  - Ensure `PATCH` (`CLOSE` / `ADD_LEG`) does **not** return a bogus `$0`-PnL close or fake-price pyramid fill during network outages.
- **Telegram Drop-Box Auto-Book (`advisor/ingestors/telegram_bot.py`):**
  - In `_auto_book_and_notify`, require a valid positive `live_price`; if `live_price is None or live_price <= 0`, refuse to auto-book and send `AUTO-BOOK SKIPPED | <SYMBOL> (<card_id>): Live mark price unavailable`.
- **Automated Advisor Mark-Price Monitor (`advisor/position_monitor.py`, wired into `advisor/cli.py`):**
  - `AdvisorPositionMonitor(db, price_fetcher=...)` + `advisor_position_monitor_loop(..., poll_interval_sec=30.0)`.
  - Every `30s`, lists `OPEN` Advisor positions via `db.list_open_paper_positions()`. If empty, performs zero external network calls.
  - When open Advisor positions exist, fetches live mark prices via `engine.providers.binance_rest` (read-only public REST ticker) and evaluates exit conditions cleanly:
    - **Liquidation Breach (`CLOSED_LIQ`):** `LONG` when `mark <= est_liq_price`; `SHORT` when `mark >= est_liq_price` -> calls `db.close_paper_position(..., exit_price=mark, status="CLOSED_LIQ")`.
    - **Initial/Trail Stop Breach (`CLOSED_SL`):** `LONG` when `mark <= active_stop`; `SHORT` when `mark >= active_stop` -> calls `db.close_paper_position(..., exit_price=mark, status="CLOSED_SL")`.
  - Any position closed by `AdvisorPositionMonitor` is automatically picked up by `OpenBookWatcher.poll_once()` on its next cycle and dispatched as a `CLOSED [ADVISOR]` Telegram alert.
  - **Open Design Question for Approval:** Should `AdvisorPositionMonitor` enforce **`SL` & `LIQ` only** (Recommended — matches the 50/30/20 winner-pyramid trailing design where `TP` on the card is only a reference level), or **also** auto-close at `take_profit` (`CLOSED_TP`) whenever the signal specifies a `take_profit`?

### Area 3 — Double-Click `expected_leg` Guard & Zero-Duplicate Open Book DMs
- **Client & API (`web/src/components/advisor/useAdvisorData.ts`, `web/src/components/advisor/AdvisorPaperPositionRow.tsx`, `web/src/app/api/advisor/positions/[id]/route.ts`):**
  - `addLeg(positionId, expectedLeg)` sends `{ action: "ADD_LEG", expected_leg }` where `expected_leg = pos.legs_filled + 1`.
  - Server validates: if `body.expected_leg` is present, it must be an integer `=== legsFilled + 1`; otherwise return HTTP `409 Conflict` (`{"error": "Expected Leg <X> but position is currently on Leg <N>; please refresh"}`).
  - Existing atomic `WHERE position_id = ? AND status = 'OPEN' AND legs_filled = ?` SQL guard remains enforced.
- **Open Book Grace Window (`advisor/open_book_watcher.py`):**
  - Increase `ADVISOR_OPEN_GRACE_SEC` from `5.0` to `30.0` seconds so slow Wi-Fi or Telegram HTTP `429` backoffs during Drop-Box auto-booking do not race `OpenBookWatcher.poll_once()` and send duplicate `OPEN BOOK | OPENED` DMs.

### Area 4 — Singleton Daemon Lock, Robust Path Resolution & Paper Daemon Alerts
- **Self-Contained Advisor Daemon Lock (`advisor/daemon_lock.py`, wired into `advisor/cli.py`):**
  - Cross-platform OS file lock (`msvcrt.locking` on Windows, `fcntl.flock` on POSIX) placed at `data/locks/advisor_daemon.lock` containing JSON `{pid, started_at_utc, command}`.
  - Strictly self-contained inside `advisor/` (imports **nothing** from `engine.storage` so `test_advisor_guardrails.py` AST boundary stays intact).
  - `cmd_daemon` acquires the exclusive non-blocking lock on startup and fails immediately with a clear error (`Advisor daemon already running under PID ...`) instead of colliding on `getUpdates` (`409`) or `advisor_telethon.session`.
- **Startup Identity Banner (`advisor/cli.py`):**
  - Logs resolved `advisor.sqlite` absolute path, `state.sqlite` absolute path, active Telethon watchlist source (`SQLite KV` vs `.env fallback`), and current git commit SHA on daemon boot.
- **Robust Web Project Root (`web/src/lib/advisorDb.ts`):**
  - Replace fragile `path.resolve(process.cwd(), "..")` with `resolveProjectRoot()` that checks whether `cwd/advisor` & `cwd/engine` exist (when started from repo root) vs `../advisor` & `../engine` (when started from `web/`), falling back to `path.resolve(process.cwd(), "..")`.
- **Paper Daemon Failure Alert (`advisor/cli.py` + `scripts/run-paper-daemon.ps1`):**
  - Add `python -m advisor.cli alert --text "..."` subcommand to send a short operational alert via `@BotFather` DM (exits non-zero if unconfigured/failed, without touching Core `state.sqlite`).
  - Update `scripts/run-paper-daemon.ps1` to capture `$exitCode = $LASTEXITCODE` after `python -m engine.execution.paper_loop` and trigger `python -m advisor.cli alert --text "..."` if non-zero (e.g., dirty working tree refusal or crash).

### Area 5 — `STALE_BAR_MISSED_CLOSE` Telegram Alerts & Telethon Event-Handler Fault Guard
- **Read-Only Stale-Bar Alerting (`advisor/storage.py`, `advisor/open_book_watcher.py`):**
  - Add `ReadOnlyCoreReader.load_stale_bar_skips()` inspecting `data/cache/paper_scan_latest.json` (read-only) for `diagnostics[sym]` entries whose `blocking_reason` starts with `"STALE_BAR_MISSED_CLOSE"`, returning `(symbol, bar_close_ms, block_msg)` records.
  - Update `OpenBookWatcher.poll_once()` to track `stale_bar_alerted_keys` (capped at `200`, format `"{symbol}:{bar_close_ms}"`) inside `open_book_watcher_state_v1`:
    - Baseline silently on first boot so old scan history does not spam.
    - Emit one Telegram DM (`CORE SCAN | STALE BAR SKIPPED: <SYMBOL> ...`) per newly observed missed 4H bar close so sleep-induced skips are never silent.
- **Telethon Handler Safety (`advisor/ingestors/telethon_listener.py`):**
  - Wrap `processor.process_message(...)` inside `_on_new_message` with `try/except Exception` logging the failure safely without crashing Telethon's event dispatcher.
  - Log a clear warning when `process_message` returns `status == "RATE_LIMITED"` (for example during post-sleep reconnect bursts).

---

## 3. Edge Cases

| Scenario | Expected Behavior |
|---|---|
| `telethon_listener` disconnects on laptop sleep or Wi-Fi loss | `supervise_async_task` restarts only `run_telethon_listener` with exponential backoff (`2s..60s`); Drop-Box bot, Open Book Watcher, Brief Scheduler, and Position Monitor remain online. |
| Binance ticker endpoint fails / times out while user clicks `APPROVE`, `LEG N`, or `CLOSE` in UI | Endpoint returns HTTP `503` cleanly without inventing a stale/zero-PnL fill; UI displays inline non-blocking error banner. |
| User double-clicks `LEG 2` -> button turns to `LEG 3` quickly, or stale tab submits `ADD_LEG` | Server sees `expected_leg !== legsFilled + 1` and returns HTTP `409`; no unintended Leg 3 fill occurs. |
| User starts a second `python -m advisor.cli daemon` while one is active | Immediate exit with clear `Advisor daemon already running` lock message; Telegram `getUpdates` and Telethon `.session` are untouched. |
| Next.js dev/prod server launched from repo root instead of `web/` | `resolveProjectRoot()` locates `<repo_root>/data/advisor.sqlite` accurately. |
| Laptop sleeps over a 4H bar close and `paper_loop` emits `STALE_BAR_MISSED_CLOSE` | `OpenBookWatcher` sends one deduplicated Telegram DM per `(symbol, bar_close_ms)` alerting the user cleanly. |
| Two simultaneous opens or closes between watcher & position monitor | SQLite `BEGIN IMMEDIATE` + watcher `advisor_open_book` state deduplication guarantee single settlement & single close DM. |

---

## 4. Frozen Boundaries

- **Zero changes allowed to:**
  - `engine/` (including `engine/execution/paper_loop.py`, `engine/strategy/`, `engine/learning/`)
  - `config/default.json`
  - `data/` live files committed in git
  - `FROZEN_CODE_HASH` (`tests/test_advisor_guardrails.py` must stay exact)
- **AST Guardrails:**
  - `advisor/` must remain strictly free of `engine.storage.*`, `engine.execution.*`, `ccxt`, and Telethon write RPCs (`test_advisor_guardrails.py`).

---

## 5. All 4 UI States (`frontend-ui-engineering`)

1. **Empty:** Existing empty-desk / empty-ledger / zero-positions states unchanged.
2. **Initial Skeleton Loading:** Preserved in `AdvisorSectionContainer` during initial hydration.
3. **Silent Background Refresh:** 15-second polling refreshes Advisor state silently without resetting UI open/close state or showing spinners.
4. **Non-Blocking Error:** HTTP `503` (unavailable Binance mark price) and HTTP `409` (`expected_leg` mismatch / concurrent change) surface cleanly in the existing inline dismissible error banner without wiping loaded cards or positions.
