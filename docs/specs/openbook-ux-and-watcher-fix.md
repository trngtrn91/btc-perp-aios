# Spec: Watcher Account-Key Fix, Open Book UX & Telethon Watchlist Manager — V1

> **Status:** `V1 (Approved)`  
> **Repository & Branch:** `btc-perp-aios` on `feat/openbook-ux-and-watcher-fix` (worktree: `../btc-perp-aios-openbook-ux`, branched from `main` @ `e297c77`)  
> **Core Engine Dependency:** Strictly read-only against frozen `engine/` (`state.sqlite?mode=ro` + `PRAGMA query_only = ON`)  
> **Frozen Core Integrity Anchor:** `code_hash = 43863cd3a61d0bee16490964a422878963939cc54c9805b6b6dfa0c2a5623a1d`

> [!CAUTION]
> **Frozen Core & Zero-Execution Guardrail**
> 1. `engine/`, `config/default.json`, `data/paper_state.json`, and `data/state.sqlite` are **FROZEN** and strictly read-only from `advisor/` and `web/`.
> 2. Neither `advisor/` nor `web/` may ever modify `engine/`, write to `data/state.sqlite` or `data/paper_state.json`, or place live exchange orders.
> 3. `telethon_listener.py` remains **100% read-only** with zero Telethon outbound write RPCs (`send_message`, `edit_message`, `delete_messages`, `forward_messages`, `JoinChannelRequest`).

---

## 1. Root Cause Analysis (Missing Telegram Alert on `BTCUSDT SHORT`)

1. **When the trade entered:** When the laptop booted at `2026-12-05 08:46:22 ICT`, `paper_loop` ran at `2026-12-05 08:48:22 ICT` (`01:48:22 UTC`), caught up on the latest closed 4H bar (`2026-12-05 06:59:59 ICT` / `2026-12-04 23:59:59 UTC`), and opened `BTCUSDT CTA SHORT` at `$45,467.48` (`5x` isolated, `$500.00` risk).
2. **Why no Telegram alert fired:** `v3.5-cta-core-h1` persists its state in `data/state.sqlite` under `account_key = 'v3.5-cta-core-h1'`, while `ReadOnlyCoreReader.load_snapshot()` and `ReadOnlyCoreReader.load_open_book_state()` in `advisor/storage.py` hardcoded `account_key = 'default'`. As a result, `open_book_watcher_state_v1` baselined `core_open: {}` at `08:46:57 ICT` and never saw `BTCUSDT CTA SHORT` when it opened at `08:48:22 ICT`.
3. **Fix:** Introduce `ReadOnlyCoreReader._resolve_account_key(conn, requested_key)` in `advisor/storage.py`:
   - If `requested_key != "default"` and exists in `paper_account_state`, use it.
   - If `"default"` exists in `paper_account_state`, use `"default"`.
   - Otherwise prefer `ACTIVE_PAPER_PROFILE.strategy_version` if present in `paper_account_state`, else fall back to the most recently updated `account_key` (`ORDER BY updated_at_utc DESC LIMIT 1`), else `"default"`.

---

## 2. Objective & Capability Map

### 2.1 Objective
1. Fix `ReadOnlyCoreReader` so `OpenBookWatcher` and `DropBoxBotService` read the active Core profile's `account_key` (`v3.5-cta-core-h1`) instead of missing it under `'default'`.
2. Enrich every `Open Book` card (both Core `CTA`/`WICK` and `ADVISOR`) with **opened timestamp** and **uPnL % (ROE %)** (`(uPnL / margin_allocated_usdt) * 100`).
3. Keep `Active Manual Execution Cards` clean by hiding cards already booked into `Open Book` (they appear in `Open Book` only).
4. Make `Active X & YouTube Intel` and `Signal Audit Log` collapsible (`<details>`/`<summary>`) with state preserved across 15s background polls.
5. Provide a dashboard **Telethon Watchlist Manager** text box to add/delete Telegram group IDs or `@usernames` dynamically without editing `.env`.
6. Place `Closed Paper Trades` (Core) and `Closed Advisor Paper Trades` (Advisor) side-by-side in a 2-column grid with matching info (dropping `Legs`) and zero horizontal overflow on desktop (`1440x900`).

### 2.2 Capability Map

| Module id | Responsibility | Depends on |
|---|---|---|
| `watcher-account-key-fix` | Add `ReadOnlyCoreReader._resolve_account_key()` in `advisor/storage.py` for `load_snapshot()` and `load_open_book_state()` | `—` |
| `telethon-watchlist-api` | Store `telethon_watch_chats_v1` in `advisor_kv_state` (seeded from `ADVISOR_WATCH_CHAT_IDS`), live-reload filter in `telethon_listener.py`, expose `watch_chats` in `GET /api/advisor`, and add `POST`/`DELETE /api/advisor/watch-chats` | `—` |
| `openbook-row-enrichment` | Display opened timestamp + uPnL % (ROE) on both Core rows (`web/src/app/page.tsx`) and Advisor rows (`AdvisorPaperPositionRow.tsx`) | `—` |
| `advisor-panels-ux` | Filter approved cards out of `Active Manual Execution Cards`, make `ActiveIntelList` & `SignalAuditTable` collapsible, and add `<TelethonWatchlistCard>` | `telethon-watchlist-api` |
| `closed-trades-dual-column` | Side-by-side 2-column grid for `Closed Paper Trades` & `Closed Advisor Paper Trades` with matching columns (no `Legs`) and zero horizontal scroll | `—` |

```mermaid
flowchart LR
    CORE_DB["data/state.sqlite (?mode=ro)"] -->|"Auto-resolve account_key"| RO_READER["ReadOnlyCoreReader"]
    RO_READER --> WATCHER["OpenBookWatcher -> Telegram DM"]
    ADV_DB["data/advisor.sqlite"] <-->|"telethon_watch_chats_v1"| WATCH_API["/api/advisor/watch-chats"]
    ADV_DB <-->|"get_watch_chats()"| TELETHON["Telethon RO Listener (new_message filter)"]
    WATCH_API --> UI_WATCH["TelethonWatchlistCard (Add / Remove)"]
    ADV_API["GET /api/advisor"] --> UI_BOOK["Open Book (Timestamp + uPnL %)"]
    ADV_API --> UI_CARDS["Unapproved Cards Only + Collapsible Intel/Audit"]
    ADV_API --> UI_CLOSED["2-Col Closed Paper & Advisor Trades (No Legs)"]
```

---

## 3. Data Schemas, API Contracts & UI Specifications

### 3.1 `ReadOnlyCoreReader._resolve_account_key` (`advisor/storage.py`)
- Executed strictly on the read-only SQLite connection (`?mode=ro` + `PRAGMA query_only = ON`).
- Resolution order when `account_key == "default"` (default arg):
  1. Check if `'default'` exists in `paper_account_state`.
  2. Else check if `ACTIVE_PAPER_PROFILE.strategy_version` exists in `paper_account_state`.
  3. Else select `SELECT account_key FROM paper_account_state ORDER BY updated_at_utc DESC LIMIT 1`.
  4. Fallback to `'default'`.
- Used consistently in both `load_snapshot()` and `load_open_book_state()`.

### 3.2 Dynamic Telethon Watchlist (`telethon_watch_chats_v1`)
- **Storage (`advisor_kv_state`):** Key `'telethon_watch_chats_v1'`, JSON array of trimmed non-empty strings (e.g., `["-1002034821368", "@alpha_desk"]`).
- **Seeding:** If `'telethon_watch_chats_v1'` is absent when `AdvisorDB.get_watch_chats(fallback)` or `GET /api/advisor` reads it, return the fallback list from `ADVISOR_WATCH_CHAT_IDS` without mutating read-only GETs; `POST` / `DELETE` seeds from `.env` `ADVISOR_WATCH_CHAT_IDS` on first write if key is absent.
- **Validation:** Strip whitespace; reject empty strings, newlines, or control characters (`HTTP 400`). Deduplicate case-insensitively for usernames while preserving exact numeric IDs.
- **Live Read-Only Telethon Listener (`advisor/ingestors/telethon_listener.py`):**
  - Instead of locking a static `chats=targets` list at startup, attach `@client.on(events.NewMessage)` and filter incoming events dynamically against `db.get_watch_chats(config.watch_chat_ids)` (matching numeric `event.chat_id` or `@username` / `username`, cached with a short 5s TTL).
  - Preserves **zero Telethon write RPCs** (`test_advisor_guardrails.py` AST check stays 100% green).
- **API Endpoints (`web/src/app/api/advisor/watch-chats/route.ts`):**
  - Protected by `validateLocalMutationRequest(request)`.
  - `POST /api/advisor/watch-chats`: Body `{ chat: string }` -> normalizes, appends if not present, returns `200` `{ ok: true, watch_chats: string[] }`.
  - `DELETE /api/advisor/watch-chats`: Body `{ chat: string }` -> removes matching entry, returns `200` `{ ok: true, watch_chats: string[] }`.
  - `GET /api/advisor`: Adds `watch_chats: string[]` to payload (defaults to `[]` or `.env` `ADVISOR_WATCH_CHAT_IDS` if DB missing).

### 3.3 Open Book Row Enrichment (`page.tsx` & `AdvisorPaperPositionRow.tsx`)
- **Opened Timestamp:**
  - Core rows (`pos.opened_at_ms`): formatted concisely as `MM-DD HH:MM UTC` (using `formatUtcShort(pos.opened_at_ms)`) alongside the header badges or metadata strip.
  - Advisor rows (`pos.opened_at_utc`): formatted concisely as `MM-DD HH:MM UTC` (using `formatIsoUtcShort(pos.opened_at_utc)`).
- **uPnL % (ROE %):**
  - Computed as `(upnl / margin_allocated_usdt) * 100` whenever `margin_allocated_usdt > 0` and `upnl` is finite.
  - Rendered inline in the existing uPnL badge: e.g. `uPnL +$52.37 (+20.03%)` with `tabular-nums`.

### 3.4 Advisor Section UX Updates (`web/src/components/advisor/`)
1. **No Duplicate Display for Booked Cards:**
   - In `AdvisorSectionContainer.tsx`, filter `visibleCards = data.active_cards.filter((c) => !approvedCardSet.has(c.card_id))`.
   - Update section header count to `Active Manual Execution Cards (${visibleCards.length})`.
   - Once a card is approved (via Telegram auto-book or UI button), it appears **only** in `Open Book` (`#active-paper-positions`), not in both places.
2. **Collapsible Intel & Signal Audit Panels:**
   - `ActiveIntelList.tsx` and `SignalAuditTable.tsx` each use native `<details>`/`<summary>` with controlled `isOpen` / `onToggle` state held in `AdvisorSectionContainer.tsx` (matching `ClosedAdvisorTradesPanel` and `PreNycBriefDrawer`) so 15s background polling never resets open/closed state. Default `false` (collapsed) or `true`? Collapsed by default (`useState(false)`) keeps the desk compact, with active counts visible in the summary header.
3. **Telethon Watchlist Card (`TelethonWatchlistCard.tsx`):**
   - Rendered inside `AdvisorSectionContainer.tsx` (even in empty Advisor state if DB is linked/standby).
   - Displays a text input (`placeholder="-1001234567890 or @channel_name"`), an `ADD GROUP` button, and a list of watched chats each with a `REMOVE` button (`X`), wired to `POST` / `DELETE /api/advisor/watch-chats` via `useAdvisorData.ts`.

### 3.5 Side-by-Side Closed Trades (`page.tsx` & `ClosedAdvisorTradesPanel.tsx`)
- Render `Closed Paper Trades` (Core) and `Closed Advisor Paper Trades` (Advisor) in a responsive 2-column grid (`grid-cols-1 xl:grid-cols-2 gap-6`) at the bottom of the dashboard.
- Both tables display matching compact columns without horizontal overflow at `1440x900` (`table-fixed` or compact `px-2 py-2 text-[11px]`, dropping `Legs` and `ID` from the compact dual-column view so 7–8 columns fit cleanly inside ~580px each):
  - **Closed Paper Trades (Core):** `Symbol`, `Opened`, `Dir`, `Lev`, `Entry → Exit`, `Fees / Fund`, `Net PnL / R`, `Equity` (8 compact columns, `Legs` dropped).
  - **Closed Advisor Paper Trades:** `Closed`, `Symbol`, `Dir`, `Lev`, `Entry → Exit`, `Fees`, `Net PnL / R`, `Status` (8 compact columns, `Legs` dropped, matching Core density and no `min-w-[600px]` forcing horizontal scroll).
- Note: `ClosedAdvisorTradesPanel` in this 2-column layout can sit directly in the grid alongside `Closed Paper Trades` (always visible table matching `Closed Paper Trades`, or collapsible — keeping both as matching clean `TechBracketBox` tables side-by-side ensures visual symmetry).

---

## 4. All 4 Required UI States & Accessibility

1. **Empty State:** Zero open positions, zero unapproved cards, empty Telethon watchlist (`No Telethon groups configured`), and empty closed tables render clean dashed/mono empty messages with zero fabricated rows.
2. **Initial Skeleton Loading:** First load renders `aria-busy="true"` pulse skeletons matching layout geometry.
3. **15s Silent Background Refresh:** Updates Open Book prices/uPnL %, unapproved cards, watch_chats, and closed tables without flashing skeletons, resetting scroll, or collapsing `<details>` drawers (`ActiveIntelList`, `SignalAuditTable`, `PreNycBriefDrawer`).
4. **Non-Blocking Error:** Invalid watch-chat input or API failure renders inline in the existing `role="alert"` banner with dismiss/retry while preserving loaded telemetry.

---

## 5. Tech Stack, Commands, Code Style & Testing Strategy

- **Commands:**
  - `python -m unittest discover -s tests -p "test_*.py" -v`
  - `python -c "from pathlib import Path; from engine.learning.governance import compute_code_hash; print(compute_code_hash(Path('.')))"`
  - `cd web; npx.cmd tsc --noEmit --noUnusedLocals --noUnusedParameters`
- **Code Style:** Frozen dataclasses + explicit type hints in `advisor/`, React functional presenters + `tabular-nums` + `0px` sharp `<TechBracketBox>` in `web/`.
- **Testing Strategy (TDD):**
  - Test `ReadOnlyCoreReader._resolve_account_key` against a `StateDB` populated with `account_key='v3.5-cta-core-h1'` (confirming `load_snapshot()` and `load_open_book_state()` return the `BTCUSDT SHORT` position and `OpenBookWatcher` emits `OPENED`!).
  - Test `AdvisorDB.get_watch_chats()` / `set_watch_chats()` and `TelethonSignalProcessor` / dynamic filter helper.
  - Run `test_advisor_guardrails.py` to verify frozen `code_hash` and zero Telethon write RPCs.
  - Run `tsc --noEmit --noUnusedLocals --noUnusedParameters` and live Playwright browser verification across `1440x900` Desktop and `390x844` Mobile.

---

## 6. Approved Live Stale-Bar Guard & Phantom Entry Cleanup (2026-12-05)

- **Stale-Bar Entry Guard (`engine/execution/paper_loop.py`):** Add `DEFAULT_MAX_ENTRY_BAR_AGE_SEC = 900.0` (`15m`) passed by `run_paper_cycle(...)` into `process_paper_bar_cycle(..., max_entry_bar_age_sec=...)`. When a bar closed more than `15m` before `now_utc`, Phase 1 (exits/trails/funding) still runs, `last_bar_ms_by_symbol` still advances, and Phase 2A/2B skip new entries with `STALE_BAR_MISSED_CLOSE`. `FROZEN_CODE_HASH` in `tests/test_advisor_guardrails.py` is updated to the new exact digest.
- **Phantom Live Entry Cleanup:** Remove the stale `BTCUSDT SHORT` row (`account_key = 'v3.5-cta-core-h1'`, `pos_key = 'BTCUSDT'`) from `data/state.sqlite`.

---

## 7. Boundaries & Success Criteria

- **Always:** Develop in `../btc-perp-aios-openbook-ux`, follow TDD, keep `compute_code_hash` at `43863cd3a61d0bee16490964a422878963939cc54c9805b6b6dfa0c2a5623a1d`, and preserve all 4 UI states.
- **Ask First:** Changing any `v3.5-cta-core-h1` or `v3.2-cta-core` risk parameter.
- **Never:** Modify `engine/`, `config/default.json`, `data/paper_state.json`, write to `data/state.sqlite`, or add Telethon write RPCs.
- **Success Criteria:**
  - [ ] `ReadOnlyCoreReader` resolves `v3.5-cta-core-h1` in `state.sqlite` and `OpenBookWatcher` emits `OPEN BOOK | OPENED [CORE/CTA]` for new entries.
  - [ ] `Open Book` rows show opened timestamp and uPnL % (`ROE %`).
  - [ ] Approved cards are hidden from `Active Manual Execution Cards` and appear only in `Open Book`.
  - [ ] `Active X & YouTube Intel` and `Signal Audit Log` are collapsible and retain state across 15s polls.
  - [ ] Telethon watchlist text box can add and delete Telegram groups via `/api/advisor/watch-chats`.
  - [ ] `Closed Paper Trades` and `Closed Advisor Paper Trades` sit side-by-side in 2 columns, drop `Legs`, and fit cleanly without horizontal scrolling at `1440x900`.
