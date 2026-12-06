# Feature Specification: Telethon Channel Detection & Open Book Take-Profit (`TP`) Visibility

**Status:** `V1 (Approved)`
**Worktree / Branch:** `..\btc-perp-aios-openbook-tp` (`feat/openbook-tp-and-telethon-fix`)

---

## 1. Objective & Root-Cause Summary

### 1.1 Why `@cryptozipsy` Messages Did Not Appear in `Signal Audit Log`
1. **Stale Daemon Process (Primary Root Cause):**
   - `telethon_watch_chats_v1` in `data/advisor.sqlite` already contains `["@AstronomerZero", "@cryptozipsy"]` (updated at `2026-12-05T04:12:53Z` / `11:12:53 ICT`).
   - However, the currently running `python -m advisor.cli daemon` process (PID `6592`) was started on **`2026-12-05 08:46:55 ICT`**, **before** the `v3.5-openbook-ux` merge at `10:01 ICT` (and notice the Next.js server PID `8240`/`7412` also started at `2026-12-05 08:46:46 ICT` before the merge).
   - Consequently, the live `advisor.cli daemon` is still running pre-`v3.5-openbook-ux` code in memory and only reads the static `.env` fallback (`('@AstronomerZero', '-2228892710')`), ignoring `telethon_watch_chats_v1` (`@cryptozipsy`). Notice also that all `30` existing `TELETHON` signals in `advisor_signals` are from `AstronomerZero` (`-1002034821368`) on `2026-12-03` through `2026-12-05T10:10Z`, with `0` from `@cryptozipsy`.
2. **Collectible Usernames & Startup Visibility Hardening:**
   - Telegram channels using Telegram v1.30+ collectible usernames store additional handles on `chat.usernames` (objects with `.username`) rather than only `chat.username`. Supporting both `chat.username` and `chat.usernames` ensures channels with multiple/collectible `@usernames` match reliably even when no numeric chat ID is configured.
   - Logging the resolved watchlist on Telethon startup gives immediate operational proof of which groups/channels are active after daemon launch.
   - Note: Telethon's strictly read-only `events.NewMessage` handler only receives messages for channels/groups that the authenticated Telegram user account in `data/advisor_telethon.session` has actually **joined**.

### 1.2 Does an Open Book Entry Have `TP`, and Where Should It Appear?
1. **Signals & Paper Positions Findings:**
   - **Core (`CTA`/`WICK`) Positions (`state.sqlite`):** Core trend-following strategy (`v3.2-cta-core` / `v3.5-cta-core-h1`) uses a **Chandelier trailing stop (`TRAIL SL`) only** and does not have a fixed Take-Profit target.
   - **Advisor Signals & Paper Positions (`advisor.sqlite`):** `ParsedSignal.take_profit` **is** extracted and stored in `advisor_signals.parsed_json` (for example, Signal `#29` BTCUSDT SHORT recorded `take_profit: 49380.0`, and Signal `#1` BTCUSDT SHORT recorded `take_profit: 55000.0`, whereas Signal `#11` had `take_profit: null`). `ManualExecutionCard` also carries `signal_tp_ref`.
   - **Missing Gap:** Neither `advisor/storage.py` (`list_open_paper_positions` / `list_closed_paper_positions`), `web/src/lib/advisorDb.ts` (`mapPaperPositionRow`), `AdvisorPaperPositionRow.tsx` (UI `Open Book`), nor `advisor/open_book_watcher.py` (Telegram `OPEN BOOK | OPENED` / `LEG ADDED` alerts) surfaces `take_profit` on Advisor Open Book entries.

---

## 2. Data & API Contracts

### 2.1 Backend — `advisor/storage.py`
- **`list_open_paper_positions()`** and **`list_closed_paper_positions(limit: int = 20)`**:
  - Execute a `LEFT JOIN advisor_signals s ON s.id = p.signal_id` (selecting `p.*, s.parsed_json AS signal_parsed_json`).
  - Extract `take_profit: float | None` from `signal_parsed_json` (only finite positive numbers `> 0`; otherwise `None`).
  - Include `"take_profit"` on each returned dict without changing `advisor_paper_positions` table DDL (works retroactively on existing historical/closed rows with zero schema migration).
- **`AdvisorDB._extract_take_profit(parsed_json: str | None) -> float | None`** (helper):
  - Safely parses JSON, checks numeric finite value `> 0`, and returns `float` or `None` on malformed/missing JSON.

### 2.2 Backend — `advisor/open_book_watcher.py`
- **`format_open_book_opened(source: BookSource, pos: Mapping[str, Any]) -> str`** and **`format_open_book_leg_added(source: BookSource, pos: Mapping[str, Any]) -> str`**:
  - When `source == "ADVISOR"` and `pos.get("take_profit")` is a finite number `> 0`:
    - Append `| TP: {_fmt_price(tp)}` to the `Entry: ... | Stop: ...` line (e.g., `Entry: $52,690.30 | Stop: $59,241.18 | TP: $49,380.00`).
  - When `take_profit` is `None` (or `<= 0`) or `source == "CORE"`: omit `| TP:` so existing formatting stays clean.

### 2.3 Backend — `advisor/ingestors/telethon_listener.py`
- **`extract_chat_usernames(chat: Any) -> list[str]`** (helper):
  - Collects non-empty strings from `getattr(chat, "username", None)` and any items in `getattr(chat, "usernames", None) or []` that expose `.username` (or raw string).
- **`is_watched_chat(chat_id: str | int, username: str | Sequence[str] | None, watch_chats: Sequence[str]) -> bool`**:
  - Backwards-compatible signature: accepts either a single `str | None` username or a `Sequence[str]` of usernames.
  - Matches if `str(chat_id).strip()` equals any numeric entry, OR if any normalized username in `username` matches any normalized `@username` entry (case-insensitive, stripping leading `@`).
- **`find_unmatched_watch_chats(dialogs: Sequence[Any], watch_chats: Sequence[str]) -> list[str]`**:
  - Inspects `dialog.entity` (falling back to `dialog`) for `id` and `extract_chat_usernames(entity)` and returns any configured `watch_chats` entries that do not match any joined dialog.
- **`run_telethon_listener(config, processor)`**:
  - Wait until `await client.start()` completes, then resolve initial watchlist via `await _current_watch_chats()`.
  - Warm entity cache (strictly read-only, wrapped in `try/except Exception` so transient dialog errors never crash listener startup) via `dialogs = await client.get_dialogs()`.
  - Print `[advisor.listen] Connected (read-only). Watching: {', '.join(initial_watch) if initial_watch else 'NONE'}` (`flush=True`).
  - If `dialogs` fetched and `initial_watch` non-empty, compute `missing = find_unmatched_watch_chats(dialogs, initial_watch)`; if `missing`, print `[advisor.listen] WARNING: Not found in joined Telegram chats ({', '.join(missing)}) — join them in Telegram so updates arrive` (`flush=True`).
  - Inside `_on_new_message`, pass `extract_chat_usernames(chat)` to `is_watched_chat(...)`.
  - Continue loading dynamic `watch_chats` via 5-second cached `asyncio.to_thread(processor.db.get_watch_chats, ...)` with **zero Telethon write RPCs**.

### 2.4 Web API & Types — `web/src/app/api/advisor/route.ts`, `web/src/lib/advisorDb.ts`, `web/src/components/advisor/types.ts`
- **`web/src/components/advisor/types.ts`**:
  - Add `take_profit: number | null;` to `AdvisorPaperPosition`.
- **`web/src/app/api/advisor/route.ts`**:
  - When `tableExists(db, "advisor_paper_positions")`, check `const hasSignalsTable = tableExists(db, "advisor_signals")`.
  - If `hasSignalsTable` is true, query:
    `SELECT p.*, s.parsed_json AS signal_parsed_json FROM advisor_paper_positions p LEFT JOIN advisor_signals s ON s.id = p.signal_id WHERE ...`
    for both open and closed positions. Otherwise keep `SELECT * FROM advisor_paper_positions ...`.
- **`web/src/lib/advisorDb.ts`**:
  - Add `extractTakeProfit(rawParsedJson: unknown): number | null` helper that parses JSON safely and returns finite positive `take_profit` or `null`.
  - Populate `take_profit: extractTakeProfit(row.signal_parsed_json)` in `mapPaperPositionRow(...)`.

### 2.5 Web UI — `web/src/components/advisor/AdvisorPaperPositionRow.tsx`
- Inside the metric strip right after `SL {formatPrice(pos.initial_stop)}`:
  - Render a `TP` field on every `ADVISOR` Open Book row:
    - When `typeof pos.take_profit === "number" && Number.isFinite(pos.take_profit) && pos.take_profit > 0`:
      `TP <strong className="tabular-nums text-emerald-700">{formatPrice(pos.take_profit)}</strong>`
    - When `pos.take_profit === null`:
      `TP <strong className="tabular-nums text-[#5c6370]">TRAIL</strong>` (distinguishes Advisor signals with no fixed TP cleanly using `text-[#5c6370]` muted ink).
- Core `CTA`/`WICK` rows in `web/src/app/page.tsx` remain untouched (`TRAIL SL`, no fixed `TP`).

---

## 3. Edge Cases

| Scenario | Expected Behavior |
|---|---|
| Advisor signal has `take_profit: null` (e.g. signal `#11`) | `take_profit` resolves to `null`; UI shows `TP TRAIL` in muted ink; Telegram Open Book alert omits `| TP:`. |
| `signal_id` is `NULL` or `advisor_signals` row missing / malformed `parsed_json` | `LEFT JOIN` returns `NULL`; `extractTakeProfit` safely returns `null` without throwing. |
| `advisor.sqlite` lacks `advisor_signals` table (partial/fresh DB) | `route.ts` checks `tableExists(db, "advisor_signals")` and skips join gracefully; `take_profit` resolves to `null`. |
| Telegram channel uses Telethon `chat.usernames` collectible list instead of/in addition to `chat.username` | `extract_chat_usernames(chat)` collects both primary and collectible handles so `is_watched_chat` matches any of them case-insensitively. |
| Telethon user account has **not joined** `@cryptozipsy` in Telegram | Telegram servers do not emit `NewMessage` events for unjoined channels/groups. Because `advisor` is strictly read-only (never auto-joins), the user must be joined in Telegram with the logged-in Telethon account. |
| Daemon running stale pre-merge code (`PID 6592`) | Must be restarted once changes ship so Python loads the updated `advisor` modules and restarts `OpenBookWatcher` + `TelethonSignalProcessor`. |

---

## 4. Frozen Boundaries

- **Strictly forbidden to modify:**
  - `engine/` (including `engine/strategy/`, `engine/execution/`, `engine/learning/`)
  - `config/default.json`
  - Live `data/` files inside git commits
  - `FROZEN_CODE_HASH` in `tests/test_advisor_guardrails.py` (must remain unchanged)
- **Advisor / Telethon Guardrails:**
  - `tests/test_advisor_guardrails.py` AST checks must continue to pass (`advisor/` has zero execution imports; `telethon` modules contain zero Telethon write calls).

---

## 5. All 4 UI States (`frontend-ui-engineering`)

1. **Empty State:** Open Book shows empty-desk message when zero Core and zero Advisor positions exist.
2. **Initial Skeleton Loading:** `AdvisorSectionContainer` displays monospace loading skeleton while `/api/advisor` hydrates.
3. **Silent Background Refresh:** 15-second background polling refreshes `open_paper_positions` (including `take_profit`) without unmounting or resetting UI panel open/close state.
4. **Non-Blocking Error:** API failures show an inline dismissible error banner while keeping rendered Open Book rows intact.

---

## 6. Operational Note: Process Restarts

Once changes are approved and implemented/shipped (or on user instruction):
- Restart `python -m advisor.cli daemon` (currently stale `PID 6592` from `2026-12-05 08:46:55`) and verify the startup log prints `Watching: @AstronomerZero, @cryptozipsy`.
- Restart the `main` Next.js dashboard server (`PID 8240`/`7412` on port `3000`, also running from `2026-12-05 08:46:46`) if needed so the live UI reflects all merged changes.
