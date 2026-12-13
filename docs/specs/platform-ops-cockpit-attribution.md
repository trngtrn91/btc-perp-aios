# Spec: Platform Ops, Telegram Mobile Cockpit, Caller Attribution & Paper-Book Realism (`V1`)

> **Status:** `V1 (Approved — ADVISOR_AUTO_PYRAMID=true, engine/ frozen)`
> **Repository & Branch:** `btc-perp-aios` on `feat/platform-ops-cockpit-attribution` (worktree: `..\btc-perp-aios-platform-v2`, branched from `main` @ `3e14713`)
> **Core Engine Dependency:** Strictly read-only against frozen `engine/` (`state.sqlite?mode=ro` + `PRAGMA query_only = ON`)

> [!CAUTION]
> **Frozen Core & Zero-Execution Guardrails**
> 1. `engine/` (locked by `FROZEN_CODE_HASH` and `V35_CORE_FROZEN_HASH` in `tests/test_advisor_guardrails.py`), `config/default.json`, `data/state.sqlite`, and `data/paper_state*.json` are **FROZEN** and strictly read-only from `advisor/`.
> 2. `advisor/` MUST remain strictly free of `engine.storage.*`, `engine.execution.*`, `ccxt`, and Telethon write RPCs (`send_message`, `send_file`, `edit_message`, `delete_messages`, `forward_messages`, `pin_message`, `JoinChannelRequest`).
> 3. **Deferred Scope (Requires Unfreezing `engine/` in a Separate Future Spec):**
>    - Coupling Advisor realized/unrealized PnL into Core `engine/` H1 MTM drawdown brake (`v3.5-cta-core-h1`).
>    - Live / Binance Testnet order execution router, exchange position reconciler, and live kill-switch.

---

## 1. Objective & Scope Overview

Consolidate four high-leverage platform upgrades into one cohesive, additive release without touching frozen `engine/` quant rules:

| Track | Scope | Primary Files |
|---|---|---|
| **Track 1 — Ops, Reliability & Deploy Parity** | Multi-playbook daemon flag (`--all-playbooks`), wall-clock 4H scheduling, stale paper-scan Telegram watchdog, hourly SQLite WAL checkpoints, macro calendar expiry guard + 2027 Q1/Q2 events, Docker/Compose parity, CI workflow, Web `PROJECT_ROOT` & `.gitignore` hygiene | `scripts/run-paper-daemon.ps1`, `deploy/Dockerfile.engine`, `deploy/Dockerfile.advisor`, `deploy/docker-compose.yml`, `.gitignore`, `.github/workflows/ci.yml`, `config/macro_calendar.json`, `advisor/config.py`, `advisor/storage.py`, `advisor/open_book_watcher.py`, `advisor/brief_builder.py`, `web/src/app/api/positioning/route.ts`, `web/src/app/api/backtest/route.ts` |
| **Track 2 — Telegram Mobile Cockpit** | Interactive `callback_query` support, owner-only `/positions` (`/book`), `/close <SYMBOL>`, `/addleg <SYMBOL>`, `/stats`, plus inline `[✅ Approve]`, `[+ Leg N]`, and `[🔴 Close @ Mark]` buttons | `advisor/ingestors/telegram_bot.py`, `advisor/ingestors/telethon_listener.py`, `advisor/open_book_watcher.py`, `advisor/storage.py` |
| **Track 3 — Caller Attribution & Gate Counterfactuals** | New `advisor_signal_counterfactuals` table, rate-limited 24h/72h Binance 4H outcome scorer, deterministic Source Leaderboard & Gate Attribution queries, `/stats` + Pre-NYC summary, `GET /api/advisor` payload, collapsible `CallerAttributionPanel` | `advisor/analytics.py` (new), `advisor/storage.py`, `advisor/open_book_watcher.py`, `advisor/brief_builder.py`, `web/src/lib/advisorDb.ts`, `web/src/app/api/advisor/route.ts`, `web/src/components/advisor/types.ts`, `web/src/components/advisor/CallerAttributionPanel.tsx` (new), `web/src/components/advisor/AdvisorSectionContainer.tsx` |
| **Track 4 — Advisor Paper-Book Realism** | 8h Binance perp funding settlement on open Advisor paper positions (`funding_paid_usdt`, `last_funding_ms`), netted in both Python & TypeScript PnL math, UI funding display, and opt-in `ADVISOR_AUTO_PYRAMID` Leg 2/Leg 3 triggers | `advisor/config.py`, `advisor/storage.py`, `advisor/position_monitor.py`, `advisor/open_book_watcher.py`, `web/src/lib/advisorDb.ts`, `web/src/app/api/advisor/route.ts`, `web/src/app/api/advisor/positions/[id]/route.ts`, `web/src/components/advisor/types.ts`, `web/src/components/advisor/AdvisorPaperPositionRow.tsx`, `web/src/components/advisor/ClosedAdvisorTradesPanel.tsx` |

---

## 2. Schemas, Contracts & Design by Track

### Track 1 — Ops, Reliability & Deploy Parity

#### 1.1 Multi-Playbook Paper Daemon & Wall-Clock 4H Alignment
- **`scripts/run-paper-daemon.ps1`:**
  - Execute `python -m engine.execution.paper_loop --all-playbooks` so both `v3.5-cta-core-h1` and `cta-s2-500` update on every cycle.
  - Replace fixed `Start-Sleep -Seconds 14400` with wall-clock calculation targeting the next Binance 4H close + 5 minutes (`00:05`, `04:05`, `08:05`, `12:05`, `16:05`, `20:05` UTC). If laptop sleep or slow cycle causes the current time to pass a boundary, sleep only until the next upcoming boundary (minimum 30s guard so it never busy-loops).
- **`deploy/Dockerfile.engine`:**
  - Update both the cron entry (`/etc/cron.d/btcperp-4h`) and container boot `CMD` to run `python -m engine.execution.paper_loop --all-playbooks`.

#### 1.2 Stale Paper-Scan Heartbeat Watchdog
- **Config (`advisor/config.py`):**
  - `ADVISOR_PAPER_HEARTBEAT_MAX_AGE_MIN` (default `270`, minimum `60` minutes; i.e., `4.5h` covers one `4H` bar + `30m` buffer).
- **Read-Only Scan Timestamp Reader (`advisor/storage.py`):**
  - Add `ReadOnlyCoreReader.load_latest_scan_timestamp() -> datetime | None` reading `data/cache/paper_scan_latest.json` (`scanned_at_utc`) with read-only fallback to `MAX(scanned_at_utc)` in `state.sqlite` `bar_audit_log` if the JSON cache is missing or unreadable. Returns `None` if neither has ever recorded a scan (never raises on fresh install).
- **Deduplicated Alerting (`advisor/open_book_watcher.py`):**
  - Track `"paper_heartbeat_stale_alerted": bool` and `"paper_heartbeat_last_scan_utc": str | None` inside `open_book_watcher_state_v1` KV.
  - On each `poll_once()`:
    - If `latest_scan_ts` is present and `(now_utc - latest_scan_ts) > timedelta(minutes=heartbeat_max_age_min)` and not already alerted:
      - Emit one Telegram DM:
        `⚠️ PAPER DAEMON STALE | Last scan <YYYY-MM-DD HH:MM> UTC (<age_hours>h ago · threshold <max_h>h). Check run-paper-daemon / cron.`
      - Persist `paper_heartbeat_stale_alerted = True` via `update_kv_atomic`.
    - When a fresh scan arrives (`age <= threshold`) while `paper_heartbeat_stale_alerted == True`:
      - Emit one recovery DM: `✅ PAPER DAEMON RECOVERED | Fresh scan at <YYYY-MM-DD HH:MM> UTC.`
      - Reset `paper_heartbeat_stale_alerted = False` atomically.
  - Whitelist `"⚠️ PAPER DAEMON STALE"` and `"✅ PAPER DAEMON RECOVERED"` in `_SAFE_USER_MESSAGE_PREFIXES` (`advisor/ingestors/telegram_bot.py`).

#### 1.3 Periodic SQLite WAL Checkpointing
- **`advisor/storage.py`:**
  - Add `AdvisorDB.checkpoint_wal(mode: str = "TRUNCATE") -> tuple[int, int, int]` executing `PRAGMA wal_checkpoint(TRUNCATE)` under `self._lock` (allowing `"PASSIVE" | "FULL" | "RESTART" | "TRUNCATE"`).
- **`advisor/open_book_watcher.py`:**
  - Invoke `self.db.checkpoint_wal("TRUNCATE")` on a throttled cadence (once every `3600` seconds via monotonic/UTC timestamp guard) and log failures cleanly without crashing the watcher loop.

#### 1.4 Macro Calendar Expiry Guard & 2027 Coverage
- **`advisor/market_context.py` & `advisor/brief_builder.py` / `advisor/ingestors/telegram_bot.py`:**
  - Add `MarketContextProvider.calendar_coverage_days(now_utc: datetime | None = None) -> float | None` returning remaining days until the latest `timestamp_utc` in `config/macro_calendar.json` (negative if expired).
  - When remaining coverage `< 14.0` days (or calendar has 0 future events):
    - Append `↳ ⚠️ Macro calendar coverage expires in <N>d (<YYYY-MM-DD>); refresh config/macro_calendar.json` under `Macro Gate` in Pre-NYC Brief / On-Demand Report and in `/status`.
- **`config/macro_calendar.json`:**
  - Preserve **all existing entries untouched** (so `tests/test_macro_and_sheets.py` FOMC/NFP/CPI assertions remain 100% deterministic) and append Tier-1 US/JP macro events through `2027-06` (`FOMC`, `US CPI`, `US NFP`, `BoJ`).

#### 1.5 Deploy, Web Path & CI Hygiene
- **`.gitignore`:** Append `*.session` and `*.patch` (matching `AGENTS.md` §1 secret hygiene).
- **`deploy/Dockerfile.advisor` (new):** Python `3.12-slim` image copying `advisor/`, `engine/` (read-only dependency for `engine.providers` & `engine.strategy.profiles`/`playbooks`), `config/`, `pyproject.toml`, installing `telethon` + `youtube-transcript-api` (`pip install --no-cache-dir -e ".[advisor]"`), running `python -m advisor.cli daemon`.
- **`deploy/docker-compose.yml`:**
  - Add `advisor` service (`build: deploy/Dockerfile.advisor`, `env_file: ../.env`, `volumes: ../data:/app/data`, `restart: unless-stopped`, `depends_on: engine`).
  - Change `web` service volume from `../data:/app/data:ro` to `../data:/app/data` so `/api/advisor/positions` and `/api/advisor/watch-chats` SQLite writes work in Docker, and add `env_file: ../.env` so `ADVISOR_WATCH_CHAT_IDS` / `ADVISOR_LLM_DAILY_CAP` resolve cleanly.
- **Web `PROJECT_ROOT` cleanup:**
  - Replace hardcoded `const PROJECT_ROOT = path.resolve(process.cwd(), "..");` in `web/src/app/api/positioning/route.ts` and `web/src/app/api/backtest/route.ts` with `import { PROJECT_ROOT } from "@/lib/advisorDb";` (Note: `web/src/app/api/paper-scan/route.ts`, `positioning/route.ts`, and `backtest/route.ts` use `spawnSync` per existing architecture; do not introduce `POST` background child processes).
- **`.github/workflows/ci.yml` (new):**
  - Trigger on `push` to `main` and `pull_request`:
    - Job `python-tests`: Python 3.12, `python -m unittest discover -s tests -v` (zero external secrets needed).
    - Job `web-checks`: Node 22, `npm ci` in `web/`, `npm run lint` (`tsc --noEmit --noUnusedLocals --noUnusedParameters`), `node --test tests/advisorDb.test.mjs`.

---

### Track 2 — Telegram Mobile Cockpit

#### 2.1 Bot Transport Extensions (`advisor/ingestors/telegram_bot.py`)
- **`TelegramBotClient`:**
  - `get_updates(...)`: change `allowed_updates` to `["message", "callback_query"]`.
  - `send_message(chat_id, text, *, reply_markup=None)`: when `reply_markup` is provided, attach it to the final chunk of `split_telegram_text(text)` so inline keyboards appear once at the bottom of multi-chunk messages. Keep backward compatibility for mock `BotNotifier` protocols that only accept `(chat_id, text)` by checking `inspect.signature` or falling back if `reply_markup is None`.
  - `answer_callback_query(callback_query_id, text=None, show_alert=False)` -> Telegram `answerCallbackQuery`.
  - `edit_message_reply_markup(chat_id, message_id, reply_markup=None)` -> Telegram `editMessageReplyMarkup` (clears stale inline buttons after execution).

#### 2.2 Callback Data Contract (Strict `<= 64` Bytes Telegram Limit)
| Action | `callback_data` Format | Button Label | Behavior |
|---|---|---|---|
| Approve Telethon PASS card | `appr:<card_id>` | `✅ Approve` | Validates `allowed_user_id`; fetches fail-closed live mark via `market_provider.get_live_mark_price(card.symbol)`; opens Advisor paper position via `db.approve_card_to_paper(...)`; sends `🟢 OPENED · [ADVISOR]` card with position keyboard; clears `[✅ Approve]` button on source message; answers callback query. |
| Add Next Pyramid Leg | `leg:<position_id>:<expected_leg>` | `➕ Leg <N>` | Validates `allowed_user_id`; checks position is `OPEN` and `legs_filled + 1 == expected_leg`; fetches fail-closed live mark; executes atomic `db.add_leg_to_paper_position(..., expected_leg=expected_leg, fill_price=mark)`; updates keyboard (or removes `➕ Leg` if leg 3); sends `🟢 LEG ADDED · [ADVISOR]` or answers callback with summary. |
| Close Position @ Mark | `cls:<position_id>` | `🔴 Close @ Mark` | Validates `allowed_user_id`; checks position is `OPEN`; fetches fail-closed live mark; executes atomic `db.close_paper_position(..., exit_price=mark, status="CLOSED_MANUAL", exit_reason="MANUAL_TG")`; clears inline buttons; answers callback query (`OpenBookWatcher` or direct notify sends `🔴 CLOSED · [ADVISOR]` once, deduplicated). |

- **Double-Tap & Auth Guardrails:**
  - `callback_query` from any `from.id != allowed_user_id` is silently rejected with `answerCallbackQuery("Unauthorized", show_alert=True)` and never mutates state.
  - Because `card_id` (`card-btcusdt-0123456789`, ~25 chars) and `position_id` (`adv-btcusdt-0123456789`, ~24 chars) are short, `appr:<card_id>` (~30 bytes), `leg:<position_id>:2` (~30 bytes), and `cls:<position_id>` (~28 bytes) stay well under Telegram's 64-byte hard cap.
  - Stale button clicks (already approved, already closed, or leg already filled) return a concise `answerCallbackQuery` toast (`Already closed` / `Leg already filled`) and clear the stale keyboard via `editMessageReplyMarkup(reply_markup={"inline_keyboard": []})`.

#### 2.3 Owner-Only Text Commands (`advisor/ingestors/telegram_bot.py`)
1. **`/positions` (alias `/book`):**
   - Queries read-only `CoreStateSnapshot` across enabled playbooks + `db.list_open_paper_positions()` + live Binance marks (`fetchLiveMarkPrices` equivalent via `market_provider.get_live_mark_price`).
   - Renders mobile-scannable cards per open position; for each open `[ADVISOR]` position, emits a message (or dedicated action card) with inline `[➕ Leg <N>]` (when `legs_filled < 3`) and `[🔴 Close @ Mark]` buttons.
   - If completely flat across Core & Advisor, replies cleanly with free margin & slot summary.
2. **`/close <SYMBOL>`:**
   - Normalizes `<SYMBOL>` via `normalize_symbol(...)` (e.g., `btc`, `BTCUSDT`, `$ETH`).
   - Looks up active `OPEN` Advisor position for that symbol; if none, replies `No open Advisor paper position for <SYMBOL>.`.
   - Fetches fail-closed live mark price; if unavailable, refuses close with `LIVE PRICE UNAVAILABLE | Cannot close <SYMBOL> safely.`.
   - Closes atomically (`status="CLOSED_MANUAL"`, `exit_reason="MANUAL_TG"`).
3. **`/addleg <SYMBOL>`:**
   - Normalizes `<SYMBOL>`; validates `OPEN` Advisor position exists and `legs_filled < 3`.
   - Fetches fail-closed live mark price; executes atomic `add_leg_to_paper_position(..., expected_leg=legs_filled + 1, fill_price=mark)`.
4. **`/stats`:**
   - Mobile-first summary of Advisor closed trades (`N` trades, win rate %, net PnL, avg R, net funding), plus **Top Sources** and **Top Gate Blocks** from Track 3 analytics (`advisor/analytics.py`).

#### 2.4 Inline Keyboard Wiring on Automatic Notifications
- `TelethonSignalProcessor.process_message` (`advisor/ingestors/telethon_listener.py`): when `evaluation.grade == "PASS"` and dispatching via `bot_notifier`, attach `reply_markup={"inline_keyboard": [[{"text": "✅ Approve", "callback_data": f"appr:{card_id}"}]]}` (gracefully omitted if a test stub `BotNotifier` only accepts `(chat_id, text)`).
- `DropBoxBotService._auto_book_and_notify` & `OpenBookWatcher`: when emitting `🟢 OPENED · [ADVISOR]` or `🟢 LEG ADDED · [ADVISOR]` with `legs_filled < 3`, attach `[➕ Leg <N>]` and `[🔴 Close @ Mark]` buttons (or `[🔴 Close @ Mark]` alone when `legs_filled == 3`).

---

### Track 3 — Caller Attribution & Rejected-Signal Counterfactuals

#### 3.1 SQLite Schema (`advisor/storage.py`)
```sql
CREATE TABLE IF NOT EXISTS advisor_signal_counterfactuals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id INTEGER UNIQUE NOT NULL REFERENCES advisor_signals(id) ON DELETE CASCADE,
    symbol TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
    entry_ref REAL NOT NULL,
    initial_stop REAL,
    reject_reasons_json TEXT NOT NULL DEFAULT '[]',
    signal_created_at_utc TEXT NOT NULL,
    eval_24h_price REAL,
    eval_24h_r REAL,
    eval_24h_outcome TEXT CHECK (eval_24h_outcome IN ('WIN', 'LOSS', 'STOPPED', 'PENDING') OR eval_24h_outcome IS NULL),
    eval_72h_price REAL,
    eval_72h_r REAL,
    eval_72h_outcome TEXT CHECK (eval_72h_outcome IN ('WIN', 'LOSS', 'STOPPED', 'PENDING') OR eval_72h_outcome IS NULL),
    status TEXT NOT NULL CHECK (status IN ('PENDING_72H', 'COMPLETE', 'SKIPPED')),
    skip_reason TEXT,
    evaluated_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_advisor_cf_status
    ON advisor_signal_counterfactuals (status, signal_created_at_utc);
```

#### 3.2 Background Counterfactual Evaluator (`advisor/analytics.py`, triggered by `OpenBookWatcher`)
- **Eligibility:** Signals in `advisor_signals` with `grade = 'REJECT'`, valid `symbol` in Core-6 (or any valid USDT perp symbol except `UNIVERSE_OUT_OF_SCOPE` / missing price unless market price fetchable—note: `UNIVERSE_OUT_OF_SCOPE` signals with valid `entry_ref` and `stop_loss` can still be scored if Binance perp klines exist, or marked `SKIPPED` if unavailable/unpriced), `direction IN ('LONG', 'SHORT')`, and age `>= 24h` (`created_at_utc <= now - 24h`) that either have no row in `advisor_signal_counterfactuals` or have `status = 'PENDING_72H'` with age `>= 72h`.
- **Rate Limit:** Run at most once every `900` seconds (15 minutes) from `OpenBookWatcher.poll_once()`, evaluating at most `5` signals per batch, grouping kline fetches by symbol.
- **Deterministic Outcome Scoring (Causal 4H Klines):**
  - Fetch 4H perp klines from `signal_created_at_ms` through `signal_created_at_ms + 72h` via `engine.providers.binance_rest.fetch_klines`.
  - `entry_ref`: resolved from `parsed_json` (`entry_low`/`entry_high` midpoint) or `market_snapshot_json.live_price`; if neither is positive, mark `status = 'SKIPPED'`, `skip_reason = 'NO_ENTRY_REF'`.
  - `initial_stop`: resolved from `parsed_json.stop_loss`; if absent or wrong-side (`INVALID_STOP_SIDE`), `eval_*_r` uses a fallback `1R = 2.0%` reference denominator **only for counterfactual R scaling** (and `STOPPED` intrabar stop check is skipped when no valid SL exists, evaluating close-to-close return instead).
  - For a window `W` (`24h` or `72h`):
    - Scan closed 4H bars with `close_time_ms <= created_ms + W_ms`.
    - If a valid `initial_stop` exists and bar low/high touches `initial_stop` (`LONG`: `low <= initial_stop`, `SHORT`: `high >= initial_stop`), mark `outcome = 'STOPPED'`, `eval_price = initial_stop`, `eval_r = -1.0`.
    - Otherwise take the last bar's `close` at `>= created_ms + W_ms`: `raw_r = signed_move / risk_dist`, `outcome = 'WIN'` if `raw_r > 0` else `'LOSS'`.
  - At `>= 24h` and `< 72h`: store `eval_24h_*` and set `status = 'PENDING_72H'`.
  - At `>= 72h`: store both `eval_24h_*` (if missing) and `eval_72h_*`, set `status = 'COMPLETE'`.

#### 3.3 Aggregation Contracts (`advisor/analytics.py` & `web/src/lib/advisorDb.ts`)
- **`source_leaderboard`:**
  - Group `advisor_signals` + joined `advisor_paper_positions` (via `signal_id`) by normalized source key (`source_chat_name || source_type`):
  - Fields: `source_name`, `source_type`, `total_signals`, `pass_count`, `reject_count`, `needs_sl_count`, `closed_trades`, `win_count`, `win_rate_pct` (`number | null`), `avg_r` (`number | null`), `net_pnl_usdt`.
- **`gate_attribution`:**
  - Unnest `reject_reasons_json` for `REJECT` signals, joined with `advisor_signal_counterfactuals`:
  - Fields: `reason_code`, `rejected_count`, `evaluated_24h_count`, `hypothetical_win_rate_24h_pct` (`number | null`), `avg_24h_r` (`number | null`), `evaluated_72h_count`, `hypothetical_win_rate_72h_pct` (`number | null`), `avg_72h_r` (`number | null`).
- **`GET /api/advisor` (`web/src/app/api/advisor/route.ts`):**
  - Add `attribution: AdvisorAttributionSummary` (`{ sources, gates, evaluated_count, pending_count }`).
  - Uses `tableExists(db, "advisor_signal_counterfactuals")` so older DBs return empty attribution without HTTP 500.

#### 3.4 UI & Brief Integration
- **Web UI (`web/src/components/advisor/CallerAttributionPanel.tsx`):**
  - Collapsible drawer/panel inside `AdvisorSectionContainer.tsx` (matching `SignalAuditTable` / `ActiveIntelList` expand toggle style and `TechBracketBox` / `#dde1e7` / `#f4f5f7` / `tabular-nums` design tokens) with two compact tables:
    1. **Caller / Source Leaderboard** (Source, Signals, Pass/Reject, Closed, Win%, Avg R, Net PnL).
    2. **Gate Counterfactual Attribution** (Gate Code, Blocked, 24h Eval, 24h Win%, 24h Avg R, 72h Avg R).
- **Pre-NYC Brief & `/stats`:**
  - In `PreNycBriefBuilder.build()`, include a single concise sub-bullet under `1. MARKET ANALYSIS` → `• 24h Signal Filter:` (or `↳ Top Source / Gate:` when attribution rows exist) without adding extra top-level sections or pipe tables.

---

### Track 4 — Advisor Paper-Book Realism

#### 4.1 Schema Migration (`advisor/storage.py` & `web/src/lib/advisorDb.ts`)
- Add idempotent `ALTER TABLE advisor_paper_positions ADD COLUMN ...` migration in `AdvisorDB._migrate_paper_positions_schema()`:
  - `funding_paid_usdt REAL NOT NULL DEFAULT 0.0`
  - `last_funding_ms INTEGER`
- Both Python (`AdvisorDB`) and TypeScript (`web/src/lib/advisorDb.ts`) check column presence gracefully (`PRAGMA table_info` / `"funding_paid_usdt" in cols`) so existing rows and older test fixtures default `funding_paid_usdt` to `0.0`.

#### 4.2 8h Binance Perp Funding Settlement (`advisor/position_monitor.py`)
- Add `AdvisorPositionMonitor.settle_funding_once(*, now_utc: datetime | None = None) -> list[dict[str, Any]]`:
  - Uses injectable `funding_fetcher: Callable[[str, int, int], Sequence[Mapping[str, Any]]] | None` (defaulting to `engine.providers.binance_rest.fetch_funding_history`).
  - Only runs when `OPEN` Advisor positions exist; respects per-symbol error cooldown (`klines_retry_cooldown_sec`).
  - For each open position:
    - `watermark_ms = max(opened_ms, last_funding_ms or 0)`.
    - Filter funding events with `watermark_ms < funding_time_ms <= now_ms`.
    - For each settled 8h event:
      `signed_funding_usdt = notional_usdt * funding_rate` if `direction == "LONG"` else `-(notional_usdt * funding_rate)`.
      (Convention: positive `funding_paid_usdt` = net cost paid by the position; negative `funding_paid_usdt` = net funding rebate received.)
    - Atomically update `funding_paid_usdt = funding_paid_usdt + delta` and `last_funding_ms = max_funding_ms` inside `BEGIN IMMEDIATE` (`WHERE position_id = ? AND status = 'OPEN' AND COALESCE(last_funding_ms, 0) = ?`).
- **Close & uPnL Math Parity (Python `advisor/storage.py` & TypeScript `web/src/lib/advisorDb.ts`):**
  - `realized_pnl_usdt = gross_pnl - total_fees - funding_paid_usdt`
  - `unrealized_pnl_usdt = gross_pnl - fees_paid_usdt - est_exit_fee - funding_paid_usdt`
  - `realized_r_multiple = realized_pnl_usdt / risk_usdt` (when `risk_usdt > 0`).
- **UI Display:**
  - `AdvisorPaperPositionRow.tsx`: show `FUNDING <+/-$X.XX>` metric alongside `FEES`.
  - `ClosedAdvisorTradesPanel.tsx`: show combined `Fees / Fund` (or `Fees` + funding delta tooltip/subtext) and net PnL reflecting funding.

#### 4.3 Automated Leg 2 / Leg 3 Pyramid Fills (`advisor/position_monitor.py`)
- **Config (`advisor/config.py`):**
  - `ADVISOR_AUTO_PYRAMID` boolean env var (parsed from `"1", "true", "yes", "on"` vs `"0", "false", "no", "off"`).
  - **Default:** `True` (approved by human).
- **Execution (`AdvisorPositionMonitor.check_pyramid_triggers_once`):**
  - When `auto_pyramid=True`, for each `OPEN` Advisor position with `legs_filled < 3`:
    - Look up `next_leg = legs[legs_filled]` (`leg_num == legs_filled + 1`).
    - Trigger check against live Binance mark price:
      - `LONG`: `mark >= next_leg.price`
      - `SHORT`: `mark <= next_leg.price`
    - When triggered, atomically execute `db.add_leg_to_paper_position(position_id, expected_leg=legs_filled + 1, fill_price=mark)`.
    - `OpenBookWatcher` detects `legs_filled` increment on its next cycle and emits `🟢 LEG ADDED · [ADVISOR]` (with updated inline buttons).

---

## 3. Edge Cases

| Scenario | Expected Behavior |
|---|---|
| `run-paper-daemon.ps1` wakes up after 6h laptop sleep | Computes next upcoming `HH:05` UTC 4H boundary instead of drifting `T+4h` from wake time; `paper_loop --all-playbooks` logs `STALE_BAR_MISSED_CLOSE` silently while updating `cta-s2-500` and `v3.5-cta-core-h1`. |
| `paper_scan_latest.json` absent on brand-new install | `load_latest_scan_timestamp()` returns `None`; heartbeat watchdog stays quiet until at least one scan timestamp exists. |
| Unauthorized Telegram user sends `/close` or forged `callback_query` | Ignored or answered with `"Unauthorized"`; zero DB writes. |
| User double-taps `[✅ Approve]` or `[➕ Leg 2]` in Telegram | First tap succeeds atomically (`BEGIN IMMEDIATE` + `WHERE legs_filled = ?`); second tap gets `"Already approved"` / `"Leg already filled"` toast and removes stale keyboard. |
| Live Binance mark fetch fails during `/close`, `/addleg`, or `[✅ Approve]` | Fails closed: refuses mutation, leaves DB unchanged, replies `"Live mark price unavailable; retry when network recovers"`. |
| Counterfactual evaluator hits Binance rate limit or missing symbol | Stops batch early with cooldown, keeps un-evaluated signals queued (`status` untouched or `SKIPPED` for permanently invalid symbols), never blocks `OpenBookWatcher` lifecycle alerts. |
| Funding settlement runs concurrently with manual close in Web UI | `UPDATE ... WHERE position_id = ? AND status = 'OPEN'` affects 0 rows if already closed; funding check skips cleanly without corrupting realized close PnL. |
| `advisor.sqlite` lacks `advisor_signal_counterfactuals` or `funding_paid_usdt` (older snapshot or unit fixture) | Web API (`advisorDb.ts`) & Python (`storage.py`) detect missing table/column and fall back safely to empty attribution / `0.0` funding. |

---

## 4. All 4 UI States (`frontend-ui-engineering`)

1. **Empty:**
   - `CallerAttributionPanel`: renders clean empty messages (`"No Telegram or Drop-Box signal sources recorded yet."`, `"No rejected signals scored yet (24h+ horizon required)."`).
   - `AdvisorPaperPositionRow` / `ClosedAdvisorTradesPanel`: renders `FUNDING $0.00` cleanly when zero funding accrued.
2. **Initial Skeleton Loading:**
   - Preserved in `AdvisorSectionContainer` (`animate-pulse` placeholder blocks while `loading === true`).
3. **Silent Background Refresh:**
   - Existing 15-second `useAdvisorData` polling refreshes `attribution`, `funding_paid_usdt`, and live `uPnL` in place without collapsing/opening `CallerAttributionPanel` or resetting scroll/state.
4. **Non-Blocking Error:**
   - Existing inline dismissible `Advisor API notice` / `Paper action notice` banners remain non-blocking; HTTP `503` (unavailable live mark) and `409` (concurrent close/leg race) surface clearly without clearing loaded tables.

---

## 5. Chaos & Failure Modes Table (`AGENTS.md` Section 4)

| Chaos Pillar | Failure Mode | Hardening / Mitigation |
|---|---|---|
| **1. Laptop Sleep & Network Drops** | Sleep breaks Telethon / delays 4H daemon; Binance klines/funding API times out during counterfactual or funding poll | Wall-clock 4H sleep target prevents permanent cron drift; `supervise_async_task` isolates `dropbox_bot`, `open_book_watcher`, `brief_scheduler`, and `telethon_listener`; counterfactual & funding fetchers enforce per-symbol cooldowns and never crash `OpenBookWatcher`. |
| **2. Stale Data & Fail-Closed Execution** | Stale paper daemon runs silently unnoticed; Telegram `/close` or `[✅ Approve]` settles at stale price during Wi-Fi drop | Heartbeat watchdog alerts once when `paper_scan_latest` exceeds `270m`; all Telegram cockpit actions (`/close`, `/addleg`, `appr:`, `leg:`, `cls:`) require fresh positive Binance mark price and fail closed when unreachable. |
| **3. Double-Clicks & Concurrency** | Double-tapping Telegram inline buttons or racing `AdvisorPositionMonitor` auto-pyramid vs Web UI `PATCH` | SQLite `BEGIN IMMEDIATE` transactions with `status = 'OPEN'`, `legs_filled = ?`, and `COALESCE(last_funding_ms, 0) = ?` predicates; `answerCallbackQuery` + `editMessageReplyMarkup` clear buttons immediately; idempotent `advisor_signal_counterfactuals` `UNIQUE(signal_id)` upsert. |
| **4. Config & Process Hygiene** | Docker `btcperp-web` mounted `:ro` fails SQLite writes; `positioning`/`backtest` API routes assume `cwd === web/`; WAL grows unbounded | `docker-compose.yml` mounts `../data:/app/data` RW and adds `advisor` service; all Web routes use `PROJECT_ROOT`; hourly `PRAGMA wal_checkpoint(TRUNCATE)` keeps WAL compact; `macro_calendar.json` expiry guard prevents silent unguarded `ALLOW` after Jan 2027. |
| **5. Zero Silent Failures** | Silent daemon death, silent WAL bloat, silent macro calendar expiry, or silent callback failures | Heartbeat watchdog alerts on stale scans & notifies on recovery; macro calendar `<14d` warning surfaces in Brief + `/status`; Telegram callbacks always reply via `answerCallbackQuery` on success, race, or error. |

---

## 6. Verification Gate

After implementing all planned slices (one slice at a time via TDD):
1. **Frozen Core & AST Guardrails:**
   - `python -m unittest tests/test_advisor_guardrails.py -v` (`FROZEN_CODE_HASH` and `V35_CORE_FROZEN_HASH` exact match; zero forbidden imports or Telethon writes).
2. **Full Python Suite:**
   - `python -m unittest discover -s tests -v` (all existing + new tests for heartbeat, WAL checkpoint, macro warning, Telegram cockpit callbacks/commands, counterfactuals, funding, and auto-pyramid).
3. **Web Typecheck & Unit Tests:**
   - `cd web && npm.cmd run lint` (`tsc --noEmit --noUnusedLocals --noUnusedParameters`).
   - `cd web && node --test tests/advisorDb.test.mjs`.
4. **Live Browser Verification (Desktop `1440x900` & Mobile `390x844`):**
   - Start `npm run dev` inside `..\btc-perp-aios-platform-v2\web`, verify zero console errors, all 4 UI states, `CallerAttributionPanel` toggle & rendering, and funding display.
5. **Fresh-Context `/review` & `/ship`:**
   - Audit `git diff main..HEAD` across Correctness, Readability, Architecture, Security, Performance, and Chaos Resilience before merging into `main`, pushing to `origin/main`, and cleaning up the temporary worktree.

---

## 7. Open Decisions (Resolved)

1. **`ADVISOR_AUTO_PYRAMID` Default:** **Approved (`True`)** — automated Leg 2/3 pyramid triggers are active by default in `AdvisorPositionMonitor` and can still be disabled via `ADVISOR_AUTO_PYRAMID=false`.
2. **Frozen `engine/` Scope:** **Approved (`engine/` stays frozen)** — `FROZEN_CODE_HASH` and `V35_CORE_FROZEN_HASH` remain intact; Core H1 shared-pool coupling and Binance Testnet/Live execution are deferred to a dedicated future spec.
