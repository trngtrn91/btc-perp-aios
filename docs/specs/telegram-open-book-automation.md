# Spec: Telegram Open Book Notifications & Auto-Booking — V1

> **Status:** `V1 (Approved)`  
> **Repository & Branch:** `btc-perp-aios` on `feat/telegram-open-book-automation` (worktree: `../btc-perp-aios-tg-open-book`, branched from `main` @ `e85524c`)  
> **Core Engine Dependency:** Strictly read-only against frozen `engine/` (`state.sqlite?mode=ro` + `PRAGMA query_only = ON`)  
> **Frozen Core Integrity Anchor:** `code_hash = 43863cd3a61d0bee16490964a422878963939cc54c9805b6b6dfa0c2a5623a1d` (`tests/test_advisor_guardrails.py`)

> [!CAUTION]
> **Frozen Core & Zero-Execution Guardrail**
> 1. `engine/`, `config/default.json`, `data/paper_state.json`, and `data/state.sqlite` are **FROZEN** and strictly read-only from the Advisor sidecar (`advisor/`) and Next.js dashboard (`web/`).
> 2. Neither `advisor/` nor `web/` may ever modify `engine/`, write to `data/state.sqlite` or `data/paper_state.json`, hold exchange API keys, or place/modify/cancel live exchange orders.
> 3. All paper-book mutations in this feature are restricted exclusively to `advisor_paper_positions` and `advisor_kv_state` inside `data/advisor.sqlite`.

---

## 1. Surfaced Assumptions & Locked Requirements (Phase 1 Q&A)

The following four design decisions were confirmed during Phase 1 scoping and govern V1:

1. **A1 — Unified Open Book Lifecycle Notifications:** Telegram DM notifications cover **both** Core Engine positions (`CTA` / `WICK` in `data/state.sqlite`) and Advisor Paper positions (`advisor_paper_positions` in `data/advisor.sqlite`) across all three lifecycle transitions:
   - **Open** (new position opened in Core or Advisor Paper Book)
   - **Pyramid Leg Add** (`legs_filled` advances to `LEG 2/3` or `LEG 3/3`)
   - **Close** (position exits via SL, manual close, or liquidation)
2. **A2 — Drop-Box Auto-Book Scope:** All Drop-Box `@BotFather` inputs (`/grade <signal>`, plain-text setups passing `passes_signal_prefilter`, and X/Twitter or YouTube URL auto-grades) automatically book **Leg 1 (50%)** into `advisor_paper_positions` immediately upon `PASS` grading. Passive Telethon group signals (`advisor/ingestors/telethon_listener.py`) remain manual (`Manual Execution Card` DM only).
3. **A3 — Combined Core + Advisor Open Book Risk Guard:** Gate `G7` in `advisor/grader.py` enforces combined Core + Advisor Open Book limits:
   - Blocks duplicate open symbols across **both** Core `open_positions` and open `advisor_paper_positions`.
   - Counts open Core-6 Advisor positions toward the Core slot cap (`3`, or `4` for `BTCUSDT`/`ETHUSDT` burst slots).
   - Sums open Core + Advisor same-direction `risk_usdt` against the `3.5%` same-direction heat cap.
   - In addition, `AdvisorDB.approve_card_to_paper()` and `POST /api/advisor/positions` enforce a transaction-level duplicate open-symbol guard on `advisor_paper_positions` (`status = 'OPEN'`).
4. **A4 — Silent First-Boot Baseline:** When the Open Book watcher starts with no persisted watcher state (`open_book_watcher_state_v1` absent or `initialized == false`), it silently baselines all currently open Core and Advisor positions plus historical closed trade IDs, notifying only on transitions that occur after initialization.

---

## 2. Objective & Capability Map

### 2.1 Objective
Close the loop between Telegram signal submission, Advisor ruleset grading, and the live Open Book (`#active-paper-positions`):
- **Real-time Open Book Telegram visibility:** Deliver concise, deterministic Telegram DM alerts whenever any position in the Open Book (`CORE/CTA`, `CORE/WICK`, or `ADVISOR`) opens, adds a pyramid leg (`LEG 2/3`, `LEG 3/3`), or closes.
- **Zero-click Telegram-to-Paper-Book execution:** When the owner submits a trade setup to the private `@BotFather` Drop-Box bot (via `/grade`, plain text, or X/YouTube link) and the system grades it `PASS`, immediately open Leg 1 in `advisor_paper_positions` so it appears in the dashboard Open Book on the next 15s poll without manual web approval.
- **Consistent combined portfolio risk enforcement:** Prevent over-allocation or duplicate open symbol exposure across Core and Advisor paper positions regardless of whether a trade is booked from Telegram or the Next.js UI.

### 2.2 Capability Map

| Module id | Responsibility | Depends on |
|---|---|---|
| `combined-risk-guard` | Extend `G7` in `advisor/grader.py`, `AdvisorDB.approve_card_to_paper()` open-symbol uniqueness in `advisor/storage.py`, and grading callers (`telegram_bot.py`, `telethon_listener.py`, `cli.py`) to include open `advisor_paper_positions` | `—` |
| `open-book-watcher` | Add `ReadOnlyCoreReader.load_open_book_state()` (`state.sqlite?mode=ro`) and `advisor/open_book_watcher.py` (stateful diffing, silent baseline, per-event delivery-before-commit retry, bounded closed-ID sets, Telegram formatters); wire polling loop into `advisor/cli.py` `daemon` | `combined-risk-guard` |
| `dropbox-auto-book` | Extend `DropBoxBotService` (`advisor/ingestors/telegram_bot.py`) to auto-book Leg 1 on Drop-Box `PASS` (`/grade`, plain text, X/YouTube auto-grade), send confirmation DM, and record open position as notified in watcher state | `combined-risk-guard`, `open-book-watcher` |
| `dashboard-dup-guard` | Add transaction-level duplicate open-symbol check (`HTTP 409`) in `web/src/app/api/advisor/positions/route.ts` matching `AdvisorDB.approve_card_to_paper()` | `combined-risk-guard` |

**Build Order:** `combined-risk-guard` -> `open-book-watcher` -> `dropbox-auto-book` -> `dashboard-dup-guard`

### 2.3 System Architecture

```mermaid
flowchart LR
    subgraph Telegram["Private @BotFather & Groups"]
        TG_USER["Owner DM (/grade, text, X/YT)"]
        TG_GRP["Telethon Groups (RO)"]
    end

    subgraph FrozenCore["Frozen Core (Read-Only)"]
        CORE_DB["data/state.sqlite (?mode=ro + PRAGMA query_only=ON)"]
    end

    subgraph AdvisorSidecar["Advisor Sidecar (advisor/)"]
        BOT["DropBoxBotService (telegram_bot.py)"]
        GRD["grader.py (G1-G7 Combined Core+Advisor Guard)"]
        STR["AdvisorDB (data/advisor.sqlite)"]
        WATCH["open_book_watcher.py (daemon poll loop)"]
        DM["TelegramBotClient.send_message"]
    end

    subgraph WebUI["Next.js Dashboard (web/)"]
        POST_POS["POST /api/advisor/positions"]
        OPEN_BOOK["Open Book (#active-paper-positions)"]
    end

    TG_USER -->|"/grade / text / URL"| BOT
    TG_GRP -->|"RO NewMessage (manual card only)"| GRD
    BOT --> GRD
    STR -->|"open advisor_paper_positions"| GRD
    CORE_DB -->|"open_positions + paper_trades"| GRD
    BOT -->|"on Drop-Box PASS: Leg 1"| STR
    BOT -->|"Card + OPEN BOOK OPENED + mark notified"| DM
    CORE_DB -->|"RO snapshot"| WATCH
    STR <-->|"open/closed positions + open_book_watcher_state_v1"| WATCH
    WATCH -->|"OPENED / LEG / CLOSED alerts"| DM
    POST_POS -->|"BEGIN IMMEDIATE + open-symbol 409 guard"| STR
    STR -->|"15s poll GET /api/advisor"| OPEN_BOOK
```

---

## 3. Data Schemas, Contracts & Message Formats

### 3.1 `advisor_kv_state` Watcher State (`open_book_watcher_state_v1`)

Persisted inside `data/advisor.sqlite` (`advisor_kv_state` table, `key = 'open_book_watcher_state_v1'`):

```json
{
  "initialized": true,
  "core_open": {
    "BTCUSDT:CTA:1733300000000": {
      "pos_key": "BTCUSDT:CTA",
      "opened_at_ms": 1733300000000,
      "symbol": "BTCUSDT",
      "sleeve": "CTA",
      "tier": "CORE",
      "direction": "LONG",
      "legs_filled": 1,
      "entry": 95000.0,
      "trail_stop": 92150.0,
      "leverage": 10.0,
      "notional": 1500.0,
      "margin_allocated_usdt": 150.0,
      "risk_usdt": 100.0
    }
  },
  "core_closed_ids": ["trade-btcusdt-1733200000000"],
  "advisor_open": {
    "pos-solusdt-a1b2c3d4e5": {
      "position_id": "pos-solusdt-a1b2c3d4e5",
      "card_id": "card-solusdt-1234567890",
      "symbol": "SOLUSDT",
      "direction": "LONG",
      "legs_filled": 1,
      "entry_price": 210.5,
      "initial_stop": 201.0,
      "trail_stop": 201.0,
      "leverage": 12.0,
      "notional_usdt": 1200.0,
      "margin_allocated_usdt": 100.0,
      "risk_usdt": 100.0
    }
  },
  "advisor_closed_ids": ["pos-ethusdt-0011223344"]
}
```

- **Core Open Key:** `"{pos_key}:{opened_at_ms}"` so that a close + immediate reopen of the same `(symbol, sleeve)` between two watcher polls is detected as a distinct close + new open rather than an in-place overwrite.
- **Bounded History:** `core_closed_ids` and `advisor_closed_ids` are deduplicated ordered lists capped at the most recent **500** IDs each to prevent unbounded `advisor_kv_state` growth.
- **Per-Event Delivery Commit:** Each transition notification is committed to `open_book_watcher_state_v1` immediately **after** `send_message` succeeds. If Telegram delivery raises or returns an error on event $k$, events $1 \dots k-1$ remain committed and event $k \dots n$ retry cleanly on the next poll tick.

### 3.2 `ReadOnlyCoreReader.load_open_book_state()` Contract

Reads strictly via `file:<abs_posix_path>?mode=ro` (`uri=True`) + `PRAGMA query_only = ON;` from `data/state.sqlite` (falling back to read-only `data/paper_state.json` if `state.sqlite` is absent):
- Queries `paper_positions` (`account_key = 'default'`) for `pos_key`, `symbol`, `sleeve`, `tier`, `direction`, `leverage`, `margin_allocated_usdt`, `opened_at_ms`, `entry`, `qty`, `notional`, `risk_usdt`, `trail_stop`, `legs_filled`, `payload_json`.
- Queries `paper_trades` (`account_key = 'default'`, `ORDER BY closed_at_ms DESC LIMIT 100`) for `trade_id`, `sleeve`, `symbol`, `direction`, `leverage`, `legs_filled`, `opened_at_ms`, `closed_at_ms`, `entry`, `exit`, `net_pnl`, `net_r`, `fees`, `funding`, `equity_after`, `exit_reason`, `payload_json`.
- **Transient Read Guard:** If `state.sqlite` exists on disk but raises an operational/read error (e.g., transient lock beyond timeout or malformed read), `load_open_book_state()` propagates/marks the read unhealthy so the watcher **skips** Core diffing for that tick instead of falsely assuming all Core positions closed.

### 3.3 Combined Core + Advisor Risk Guard (`G7` & `approve_card_to_paper`)

1. **`advisor/grader.py` (`grade_signal`):**
   - Accepts optional `advisor_open_positions: Sequence[Mapping[str, Any]] = ()` (or normalized snapshots loaded by callers via `db.list_open_paper_positions()`).
   - **Duplicate Check (`G7_DUP`):** Rejects if `norm_sym` is open in Core `open_positions` **or** in `advisor_open_positions` (`"{norm_sym} already open in Open Book"`).
   - **Slot Cap (`G7_SLOT`):** Counts open Core CTA positions + open Core-6 Advisor positions toward `core_cap` (`3`, or `4` for priority majors `BTCUSDT`/`ETHUSDT`).
   - **Same-Dir Heat (`G7_HEAT`):** Sums `risk_usdt` across both open Core positions matching `direction` and open Advisor positions matching `direction`, dividing by `core_state.equity_usdt` against `3.5%` (`max_same_dir_heat_pct`).
2. **`advisor/storage.py` (`AdvisorDB.approve_card_to_paper`):**
   - Inside `with self._lock, self.conn:`, before inserting into `advisor_paper_positions`, checks:
     - `SELECT position_id FROM advisor_paper_positions WHERE symbol = ? AND status = 'OPEN' LIMIT 1` -> raises `ValueError` if an `OPEN` position for `card["symbol"]` already exists.
   - Adds `record_notified_advisor_open(position)` helper (atomic under `self._lock`): if `open_book_watcher_state_v1` exists and `initialized == True`, records `position_id` into `advisor_open` so the background watcher does not re-send `OPEN BOOK | OPENED`. If not yet initialized, no-op (first daemon boot baselines silently).
3. **`web/src/app/api/advisor/positions/route.ts` (`POST /api/advisor/positions`):**
   - Both pre-check and inside `BEGIN IMMEDIATE` transaction check `SELECT position_id FROM advisor_paper_positions WHERE symbol = ? AND status = 'OPEN' LIMIT 1` -> returns **HTTP `409`** `{ "error": "An open Advisor paper position already exists for <SYMBOL>" }`.
   - `GET /api/advisor` response schema remains **unchanged**.

### 3.4 Drop-Box Auto-Book Flow (`advisor/ingestors/telegram_bot.py`)

Applies to `/grade <signal>`, plain-text signal messages passing `passes_signal_prefilter`, and X/Twitter or YouTube URL auto-grades:
1. Grade signal via `grade_signal(...)` passing `advisor_open_positions=self.db.list_open_paper_positions()`.
2. If `evaluation.grade == "PASS"` and `evaluation.card is not None`:
   - Persist `advisor_manual_cards` row (`record_manual_card`) and send the **Manual Execution Card** DM (`mark_card_delivered`).
   - Resolve `fill_price = market.live_price if (market and market.live_price > 0) else evaluation.card.entry_ref`.
   - Call `self.db.approve_card_to_paper(card.card_id, fill_price=fill_price, opened_at_utc=now)`.
   - Send the `OPEN BOOK | OPENED [ADVISOR]` Telegram DM confirmation.
   - Call `self.db.record_notified_advisor_open(position)` **after** the confirmation DM succeeds.
   - **Fail-safe handling:** If `approve_card_to_paper(...)` raises `ValueError` (e.g., live mark breached `initial_stop` or duplicate open symbol), keep the `PASS` card delivered and send a concise non-fatal DM note: `AUTO-BOOK SKIPPED | <SYMBOL> (<card_id>): <reason>`.

### 3.5 Telegram Notification Templates (Plain Text, `< 3900` chars)

1. **Position Opened (`OPEN BOOK | OPENED`)**
   ```text
   OPEN BOOK | OPENED [CORE/CTA]
   BTCUSDT LONG | 10x ISOLATED | LEG 1/3
   Entry: $95,000.00 | Stop: $92,150.00
   Notional: $1,500.00 | Margin: $150.00 | Risk: $100.00
   ```
   *(For Advisor positions, header uses `[ADVISOR]` and appends `Card: <card_id>` on the final line.)*

2. **Pyramid Leg Added (`OPEN BOOK | LEG N/3 ADDED`)**
   ```text
   OPEN BOOK | LEG 2/3 ADDED [ADVISOR]
   SOLUSDT LONG | 12x ISOLATED | LEG 2/3
   Avg Entry: $212.10 | Stop: $201.00
   Notional: $1,920.00 | Margin: $160.00 | Risk: $100.00
   ```

3. **Position Closed (`OPEN BOOK | CLOSED`)**
   ```text
   OPEN BOOK | CLOSED [CORE/CTA] | TRAIL_STOP
   BTCUSDT LONG | 10x ISOLATED | LEGS 2/3
   Entry: $95,000.00 -> Exit: $98,400.00
   Net PnL: +$214.50 (+2.15R)
   ```
   *(For Advisor positions, status uses `CLOSED_MANUAL` / `CLOSED_SL` / `CLOSED_LIQ` and shows `Net PnL` + `realized_r_multiple`.)*

### 3.6 Environment Variable (`.env.example` — Ask First)

| Variable | Purpose | Required | Default | Sensitivity |
|---|---|---|---|---|
| `ADVISOR_OPEN_BOOK_POLL_SEC` | Background watcher poll interval in seconds (clamped `>= 5`) | Optional | `15` | Config |

---

## 4. Edge Cases & Failure Modes

1. **Close + Reopen Between Two Polls:** Keying `core_open` by `"{pos_key}:{opened_at_ms}"` ensures a closed position and a freshly opened position on the same `(symbol, sleeve)` are both emitted (`CLOSED` from `paper_trades` + `OPENED` from `paper_positions`).
2. **Partial Delivery Failure / Telegram HTTP `429`:** Per-event state persistence guarantees that if 3 events occur and event #2 fails due to network timeout, event #1 is recorded as sent and events #2–#3 are retried on the next poll without duplicating #1.
3. **Standalone `bot` vs `daemon` Execution Order:** If `advisor.cli bot` auto-books a trade while `advisor.cli daemon` is not running yet, `record_notified_advisor_open` leaves uninitialized state untouched; when `daemon` starts later, first-boot baselining skips old open trades cleanly. When `daemon` runs both `DropBoxBotService` and the watcher concurrently, `AdvisorDB._lock` serializes KV updates and `record_notified_advisor_open` suppresses duplicate watcher `OPENED` messages.
4. **Core `state.sqlite` Unavailable / Transient Error:** If `state.sqlite` does not exist yet, Core open/closed sets are treated as empty; if `state.sqlite` exists but cannot be read, the watcher skips Core diffing on that tick rather than emitting false `CLOSED` alerts.
5. **Close Without Matching `paper_trades` Row:** If a Core position disappears from `paper_positions` and its close record is not yet matched by `(symbol, sleeve, opened_at_ms)` in `paper_trades`, emit a minimal fallback `OPEN BOOK | CLOSED [CORE/<SLEEVE>]` notice citing last known entry/legs and `EXIT_RECORD_PENDING`.
6. **Concurrent Dashboard Click vs Telegram Auto-Book:** `AdvisorDB.approve_card_to_paper` and `POST /api/advisor/positions` both enforce `symbol` + `status = 'OPEN'` uniqueness inside SQLite write transactions, guaranteeing at most one open Advisor position per symbol.

---

## 5. UI Impact & All 4 Required UI States (`web/`)

No visual redesign or layout additions are required in `web/src/app/page.tsx` or `web/src/components/advisor/`. Existing `Open Book` (`#active-paper-positions`) and `AdvisorSectionContainer` behaviors are verified across all 4 required UI states:

1. **Empty State:** When Core `open_positions` and Advisor `open_paper_positions` are both empty (`totalOpenBookCount === 0`), `#active-paper-positions` renders the existing dashed mono empty box with zero fabricated rows.
2. **Initial Skeleton Loading:** Initial page load renders the existing `aria-busy="true"` `animate-pulse` skeleton until `/api/overview` and `/api/advisor` resolve.
3. **Silent Background Refresh (15s Poll):** Trades auto-booked via Telegram Drop-Box appear in `#active-paper-positions` with the amber `ADVISOR` badge and flip the corresponding `ManualExecutionCard` CTA to `IN PAPER BOOK` on the next 15s background poll without flashing skeletons, resetting scroll position, or collapsing open drawers.
4. **Non-Blocking Error:** If a user clicks `Approve → Paper` on a card whose symbol is already open (auto-booked moments earlier), `POST /api/advisor/positions` returns HTTP `409` and `AdvisorSectionContainer` displays the message in its existing `role="alert"` inline banner while keeping loaded telemetry intact.

---

## 6. Tech Stack, Commands, Project Structure & Code Style

### 6.1 Commands
- Advisor test suite:
  ```powershell
  python -m unittest discover -s tests -p "test_advisor_*.py" -v
  ```
- Full Python regression suite:
  ```powershell
  python -m unittest discover -s tests -p "test_*.py" -v
  ```
- Frozen core `code_hash` verification:
  ```powershell
  python -c "from pathlib import Path; from engine.learning.governance import compute_code_hash; print(compute_code_hash(Path('.')))"
  ```
- Frontend strict typecheck & unused-locals check:
  ```powershell
  cd web; npx tsc --noEmit --noUnusedLocals --noUnusedParameters
  ```

### 6.2 Project Structure (New & Modified Files)

```text
btc-perp-aios-tg-open-book/
├── advisor/
│   ├── config.py                       # Modified: add open_book_poll_sec (ADVISOR_OPEN_BOOK_POLL_SEC)
│   ├── grader.py                       # Modified: combined Core + Advisor G7 duplicate/slot/heat guard
│   ├── storage.py                      # Modified: open-symbol guard, watcher KV helpers, ReadOnlyCoreReader.load_open_book_state()
│   ├── open_book_watcher.py            # New: OpenBookWatcher, diff logic, silent baseline, Telegram lifecycle formatters
│   ├── cli.py                          # Modified: wire open_book_watcher_loop into daemon & combined open positions in grade
│   └── ingestors/
│       ├── telegram_bot.py             # Modified: auto-book PASS signals on Drop-Box inputs + combined G7 check
│       └── telethon_listener.py        # Modified: pass open Advisor positions to G7 (remains manual-only)
├── web/src/app/api/advisor/positions/
│   └── route.ts                        # Modified: HTTP 409 duplicate open-symbol check inside BEGIN IMMEDIATE
├── .env.example                        # Modified (Ask First): document ADVISOR_OPEN_BOOK_POLL_SEC=15
├── docs/specs/
│   └── telegram-open-book-automation.md # This specification
└── tests/
    ├── test_advisor_open_book_watcher.py # New: baseline, open/leg/close diffs, close+reopen, retry-on-failure, RO core tests
    └── test_advisor_auto_book.py         # New: /grade, plain-text, X/YT auto-book, dup-symbol/stop-breach fail-safe, combined G7
```

### 6.3 Code Style
Matches `advisor/models.py` (`from __future__ import annotations`, frozen dataclasses, explicit return type annotations, small pure functions):

```python
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

BookSource = Literal["CORE", "ADVISOR"]
BookEventType = Literal["OPENED", "LEG_ADDED", "CLOSED"]


@dataclass(frozen=True)
class OpenBookEvent:
    """Single lifecycle transition detected across Core or Advisor Open Book."""

    source: BookSource
    event_type: BookEventType
    symbol: str
    direction: Literal["LONG", "SHORT"]
    state_key: str
    message_text: str
```

### 6.4 Testing Strategy
- **TDD First:** Write failing unit/integration tests in `tests/test_advisor_open_book_watcher.py`, `tests/test_advisor_auto_book.py`, `tests/test_advisor_grader.py`, and `tests/test_advisor_paper_positions.py` before implementing each slice.
- **Network & Credential Isolation:** Mock all Telegram Bot API calls, Binance REST calls, X/YouTube fetchers, and LLM clients. Zero live credentials or network access required.
- **Guardrail Enforcement:** Re-run `tests/test_advisor_guardrails.py` after every slice to confirm `compute_code_hash` equals `43863cd3a61d0bee16490964a422878963939cc54c9805b6b6dfa0c2a5623a1d`, zero forbidden imports exist in `advisor/`, zero Telethon write methods exist, and `state.sqlite` / `paper_state.json` SHA-256 digests remain unchanged.

---

## 7. Boundaries

- **Always:**
  - Develop and commit atomically only inside `../btc-perp-aios-tg-open-book` on `feat/telegram-open-book-automation` (never on `main`).
  - Run `python -m unittest discover -s tests -p "test_advisor_*.py" -v`, full `test_*.py`, and `npx tsc --noEmit --noUnusedLocals --noUnusedParameters` before shipping.
  - Keep `OpenBookWatcher` state updates atomic and persisted only after Telegram delivery succeeds.
- **Ask First:**
  - Appending `ADVISOR_OPEN_BOOK_POLL_SEC=15` to `.env.example`.
  - Modifying any `v3.2-cta-core` risk threshold (`3.5%` heat cap, `3`/`4` slot cap, `5x–20x` leverage bounds).
- **Never:**
  - Edit any file under `engine/`, `config/default.json`, or `data/paper_state.json`.
  - Write to `data/state.sqlite` or execute live exchange orders.
  - Auto-book passive Telethon group messages or add Telethon write RPCs.
  - Commit `.env`, `*.sqlite*`, `*.session`, or `*.patch`.

---

## 8. Success Criteria, Out of Scope (Deferred V2) & Open Questions

### 8.1 Success Criteria
- [ ] First-boot watcher baseline silently records existing Core and Advisor positions without sending spam DMs.
- [ ] New opens, pyramid leg adds (`LEG 2/3`, `LEG 3/3`), and closes in both Core (`state.sqlite`) and Advisor (`advisor_paper_positions`) trigger formatted Telegram DM alerts once per transition, retrying cleanly on transient send errors.
- [ ] Every Drop-Box `PASS` setup (`/grade`, plain text, X/YouTube auto-grade) automatically opens Leg 1 in `advisor_paper_positions`, sends the Manual Execution Card + Open Book confirmation DM, and does not trigger a duplicate alert from the background watcher.
- [ ] Passive Telethon group `PASS` signals remain manual (card DM only, not auto-booked).
- [ ] Combined `G7` guard blocks duplicate open symbols across Core + Advisor, enforces combined Core-6 slot caps and `3.5%` same-direction heat, and `POST /api/advisor/positions` returns HTTP `409` on duplicate open symbols.
- [ ] Frozen Core `code_hash` remains `43863cd3a61d0bee16490964a422878963939cc54c9805b6b6dfa0c2a5623a1d`, all Python `unittest` suites pass, and `tsc --noEmit --noUnusedLocals --noUnusedParameters` passes with zero errors.

### 8.2 Out of Scope (Deferred — V2 Backlog)
- **Telegram Interactive Book Controls:** Inline Telegram buttons to trigger `+ LEG 2`, `+ LEG 3`, or `CLOSE` directly from chat.
- **Automated Advisor SL/TP Execution Loop:** Background price monitor automatically closing Advisor paper positions on stop/target hits (remains manual via dashboard in V1).
- **Live Exchange Order Execution:** Real Binance Futures order placement remains permanently out of scope for Advisor.

### 8.3 Open Questions
- All four scoping questions (lifecycle events, Drop-Box vs Telethon auto-book scope, combined Core+Advisor guardrails, and silent first-boot baseline) were resolved in Phase 1.
- **Pending Human Sign-Off:** Approve this specification (and `.env.example` addition of `ADVISOR_OPEN_BOOK_POLL_SEC=15`) to proceed to Stage 2 (`/plan` -> `docs/specs/telegram-open-book-automation.slices.json`).
