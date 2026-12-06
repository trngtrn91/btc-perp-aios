# Specification: Multi-Playbook Paper Runner, Dashboard Tab Switcher & Telegram Briefs

**Branch:** `feat/multi-playbook-tabs` (Worktree: `../btc-perp-playbooks`)  
**Status:** DRAFT — Awaiting Human Approval (`AGENTS.md` Stage 1 `/spec`)  
**Constitution:** `AGENTS.md` (`spec-driven-development`, `frontend-ui-engineering`, Chaos Engineering Guardrails)

---

## 1. Purpose & Non-Goals

Enable **`cta-s2-500`** (`$500.00 USDT` Small-Account S2 · Canonical `1.5%` risk / `3-Slot` `4.5%` same-direction heat cap / `8x` leverage cap / `1.8x` liquidation buffer) as an isolated parallel automated paper playbook alongside the frozen primary **`v3.5-cta-core-h1`** (`$10,000.00 USDT` + Shared Advisor Pool) account inside `data/state.sqlite`, add a config-driven **Playbook Switcher Tab Bar + Compare All View** in `web/`, and wire multi-playbook alerts and reports into Telegram (`advisor/`).

### Non-Negotiable Preservation Rules
- Existing `v3.5-cta-core-h1` logic (`H1RiskConfig`, `V35_CTA_CORE_H1_PROFILE`, `process_paper_bar_cycle`), live `v3.5-cta-core-h1` SQLite state, `config/default.json`, and `advisor/grader.py` shared Advisor pool math MUST remain completely untouched.
- `cta-s2-500` has `shared_advisor_pool: false` — Drop-Box manual/Telethon Advisor positions NEVER consume `cta-s2-500` slots, heat, or equity.

---

## 2. Codebase Audit & Visual / Path Contracts

### Audited Module Map
| Layer | Audited Repository Path | Role & Audit Findings |
| --- | --- | --- |
| **Config** | `config/default.json`, `config/macro_calendar.json` | Static defaults & Tier-1 calendar. `config/playbooks.yaml` does not exist yet; `PyYAML` is not installed in the Python runtime (`pyyaml: False`). |
| **Engine Sizing & Loops** | `engine/strategy/sizing.py`, `engine/strategy/profiles.py`, `engine/execution/paper_loop.py`, `engine/execution/parity_replay.py` | Sizing lives in `engine/strategy/sizing.py`. `paper_loop.py` evaluates one `--profile` per run. `parity_replay.py` supports `--profile` only (needs `--account-key`). |
| **SQLite State** | `engine/storage/db.py` (`data/state.sqlite`) | `paper_account_state`, `paper_positions`, `paper_trades`, and `daily_risk_state` already have `account_key` primary keys (`v3.2-cta-core`, `v3.5-cta-core-h1`). `paper_cycles` and `paper_quote_telemetry` lack `account_key`; no dedicated time-series equity snapshot or per-playbook bar audit table exists yet. |
| **Advisor & Telegram** | `advisor/config.py`, `advisor/storage.py`, `advisor/open_book_watcher.py`, `advisor/brief_builder.py`, `advisor/scheduler.py`, `advisor/ingestors/telegram_bot.py` | Watcher lives in `advisor/open_book_watcher.py` (polls every 15s via `OPEN_BOOK_WATCHER_KV_KEY` scoped globally to single `core_open` map). `ReadOnlyCoreReader` has two scoping leaks: `paper_cycles` and fallback `daily_risk_state` queries lack `WHERE account_key = ?`. `brief_builder.py` formats a single Core Engine block; `telegram_bot.py` supports `/brief` and `/status` (needs `report` / `/report`). |
| **Web Frontend & API** | `web/src/app/globals.css`, `web/src/components/ui/TechPrimitives.tsx`, `web/src/app/page.tsx`, `web/src/lib/advisorDb.ts`, `web/src/components/advisor/useAdvisorData.ts`, `web/src/app/api/overview/route.ts` | `useAdvisorData.ts` polls `/api/advisor` every `15,000 ms`. `overview/route.ts` reads flat JSON files without DB fallback. |

### Exact Recorded UI Design Tokens (`frontend-ui-engineering`)
- **Canvas & Grid:** `--bg-canvas: #f4f5f7` with `.bg-tech-grid` (`28px` radial `#cbd2dc` dots).
- **Cards & Containers:** `--bg-surface: #ffffff`, `.glass-panel` (`rgba(255, 255, 255, 0.88)`, `backdrop-filter: blur(8px)`), `1px solid #dde1e7` (`--line-hairline`), `0px` sharp border radius with `TechBracketBox` corner ticks.
- **Ink & Active Obsidian Controls:** `--ink-primary: #0b0c0f`, `--bg-obsidian: #07090f`, muted labels `#5c6370` (`--ink-muted`). Active tab/button uses solid `#0b0c0f` fill with `#ffffff` text.
- **Accents & Playbook Colors:** `--accent-cyan: #06b6d4` (`Core H1 · $10k`), `--accent-violet: #7c3aed` (`CTA S2 · $500`), emerald (`#059669`) for positive/PASS, amber (`#d97706`) for WARN/BRAKE, rose (`#e11d48`) for KILL/ERROR/negative.
- **Typography & Layout:** `Space Grotesk` headings + `JetBrains Mono` (`.font-mono-tech`, `10px–11px` uppercase tracked labels), strict `tabular-nums` alignment on all numeric cells and KPIs, `max-w-7xl` page container, `space-y-8` vertical sections, `gap-4` / `gap-6` responsive grids. Zero generic gradients.

### Worktree & Merged-`main` Read Path Resolution (`STATE_DB_PATH` / `ADVISOR_DB_PATH`)
In an isolated git worktree (`../btc-perp-playbooks`), gitignored `data/state.sqlite` and `data/advisor.sqlite` may not exist locally while live databases exist in sibling `../btc-perp-aios/data/`. Both **read-only** `web/` API routes and `advisor/` read-only loaders (`ReadOnlyCoreReader`) MUST apply this deterministic resolution order:
1. Explicit env var override (`STATE_DB_PATH` / `ADVISOR_STATE_DB_PATH` for core state DB; `ADVISOR_DB_PATH` for advisor DB), resolved against `PROJECT_ROOT` if relative.
2. Local `<PROJECT_ROOT>/data/state.sqlite` (and `data/advisor.sqlite`) if present on disk.
3. Sibling main checkout read-only fallback (`<PROJECT_ROOT>/../btc-perp-aios/data/state.sqlite` and `.../data/advisor.sqlite`) **only for read-only inspection** when the local worktree file does not exist.
4. Empty-state local target path (`<PROJECT_ROOT>/data/state.sqlite`) if neither exists.
- **Write Safety Rule:** Engine write commands (`paper_loop.py`) and Advisor write stores (`AdvisorDB`) NEVER implicitly fall back to writing `../btc-perp-aios/data/*.sqlite`; writes stay strictly inside `<PROJECT_ROOT>/data/` unless explicitly pointed elsewhere by env var.

---

## 3. Layer A — Single Source of Truth (`config/playbooks.yaml`)

Because `PyYAML` is absent in Python and no new npm dependencies may be added, `config/playbooks.yaml` uses a strict, deterministic YAML 1.2 subset (comments, top-level `playbooks:` list of objects, scalar strings/numbers/booleans, inline lists, and 1-level nested maps) parsed identically by zero-dependency parsers in Python (`engine/strategy/playbooks.py`) and TypeScript (`web/src/lib/playbooksConfig.ts`), rejecting tabs, duplicate `account_key`s, unknown strategy modules, and out-of-range risk parameters at load time.

### Playbook Configuration Schema (`playbooks[]`)

| Key | `v3.5-cta-core-h1` Value | `cta-s2-500` Value | Validation Contract |
| --- | --- | --- | --- |
| `account_key` | `"v3.5-cta-core-h1"` | `"cta-s2-500"` | Unique slug `^[a-z0-9][a-z0-9._-]{1,47}$` |
| `label` | `"Core H1 · $10k"` | `"CTA S2 · $500"` | Non-empty display label for tabs, briefs, & alerts |
| `initial_equity` | `10000.0` | `500.0` | Finite float `> 0.0` |
| `enabled` | `true` | `true` | Boolean |
| `is_primary` | `true` | `false` | Exactly one enabled playbook may set `is_primary: true` |
| `shared_advisor_pool` | `true` | `false` | Controls whether Drop-Box / Advisor shared-pool checks apply |
| `strategy_module` | `"cta_h1_profile"` | `"cta_s2"` | Enum: `cta_h1_profile` \| `cta_s2` |
| `profile_name` | `"v3.5-cta-core-h1"` | `null` | Points to frozen `PROFILES["v3.5-cta-core-h1"]` when `cta_h1_profile` |
| `color_token` | `"cyan"` | `"violet"` | UI & multi-line chart series token (`cyan` \| `violet` \| `amber` \| `emerald`) |
| `universe` | `["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT"]` | `["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT"]` | Non-empty Core-6 symbol list |
| `risk_pct` | `5.0` (H1 base; `2.5` brake) | `1.5` | Float `(0.0, 10.0]` |
| `max_same_dir_heat_pct` | `10.0` (H1 dynamic `2x`) | `4.5` | Float `(0.0, 25.0]` (`4.5%` = 3 same-dir S2 slots at `1.5%`) |
| `pyramid_weights` | `[0.50, 0.30, 0.20]` | `[0.60, 0.40]` | Positive weights summing to `1.0` |
| `leg2_trigger_r` | `null` (H1 `0.8R`/`1.6R`) | `1.0` | Float `> 0.0` |
| `max_leverage` | `20` | `8` | Integer `[1, 20]` |
| `liq_buffer_mult` | `null` (`0.70` safety ratio) | `1.8` | Float `>= 1.2`; formula `lev = max(1, min(max_leverage, floor(1 / (liq_buffer_mult * sl_frac))))` |
| `daily_dd_limit_pct` | `-7.5` (H1 dynamic) | `-3.0` | Negative daily DD kill-switch threshold (`abs = 3.0%`) |
| `max_consecutive_losses` | `3` | `3` | Integer `>= 1` |
| `enforce_exchange_filters` | `false` (legacy H1 path) | `true` | Enforces live `exchangeInfo` `LOT_SIZE.stepSize`, `minQty`, and `MIN_NOTIONAL` flooring |
| `soak_kill_mtm_dd_pct` | `null` | `25.0` | Paper soak hard kill-switch MTM drawdown threshold |
| `soak_kill_liq_max` | `null` | `0` | Maximum allowed liquidation events (`0` = fail closed on any liquidation) |
| `fee_rt` | `0.0010` | `0.0010` | Round-trip taker baseline (`0.0007` optional maker entry sensitivity) |
| `slip_one_way` | `0.00015` | `0.00015` | Per-side slippage |

---

## 4. Layer B — Single-Pass Multi-Playbook Engine (`engine/`)

### SQLite Multi-Account Schema & Additive Migrations (`engine/storage/db.py`)
Existing `account_key`-partitioned tables (`paper_account_state`, `paper_positions`, `paper_trades`, `daily_risk_state`) already isolate per-account equity, positions, realized trades, and daily circuit breakers. Additive backward-compatible migrations:
1. **`paper_cycles`:** Add `account_key TEXT NOT NULL DEFAULT 'v3.5-cta-core-h1'` if absent + index `(account_key, id DESC)`. Existing unscoped rows belong to `'v3.5-cta-core-h1'`.
2. **`paper_quote_telemetry`:** Add `account_key TEXT NOT NULL DEFAULT 'v3.5-cta-core-h1'` if absent + index `(account_key, bar_close_ms)`.
3. **`paper_equity_snapshots` (new table):** `account_key`, `scanned_at_utc`, `bar_close_ms`, `equity_usdt`, `mtm_equity_usdt`, `peak_mtm_equity`, `mtm_dd_pct`, `open_positions_count`, `closed_count`, `PRIMARY KEY (account_key, scanned_at_utc)`, index `(account_key, bar_close_ms ASC)`. Seeds a baseline `0.00%` snapshot on initial account creation and backfills `v3.5-cta-core-h1` history once from existing `paper_cycles` if empty.
4. **`paper_bar_audits` (new table):** `account_key`, `scanned_at_utc`, `bar_close_ms`, `strategy_version`, `macro_regime`, `cb_locked`, `cb_reason`, `soak_status`, `liquidations_count`, `diagnostics_json`, `filter_skips_json`, `errors_json`, `PRIMARY KEY (account_key, scanned_at_utc)`, index `(account_key, scanned_at_utc DESC)`.

### Exchange Filters & Exact Decimal Quantity Flooring (`cta-s2-500`)
- Once per cycle, `paper_loop.py` loads `exchangeInfo` filters (`LOT_SIZE.stepSize`, `LOT_SIZE.minQty`, `MIN_NOTIONAL.notional`) from Binance `/fapi/v1/exchangeInfo` with a local 24h file cache (`data/cache/exchange_info_filters.json`) and strict conservative fallback floors (`BTCUSDT: step 0.001 / minQty 0.001 / minNotional $100` — or configured Binance 2026 floor `$50/$20/$5` overridden upward whenever live `exchangeInfo` reports a higher exchange minimum).
- Using exact `Decimal` floor arithmetic (`floor(raw_qty / stepSize) * stepSize`), every Leg 1 entry (`60%`) and Leg 2 add (`40%`) MUST satisfy `floored_qty >= minQty` AND `floored_qty * entry_price >= min_notional`.
- If either check fails, **skip that leg cleanly** and increment `filter_skips[symbol]` in `paper_bar_audits` (keeping Leg 1 open if Leg 2 is skipped). **Never round risk upward** to satisfy `MIN_NOTIONAL` or `stepSize`.

### Single-Pass Market Fetch & Playbook Execution Flow (`paper_loop.py`)
1. Startup loads and validates `config/playbooks.yaml` (plus working-tree governance check unless `--allow-dirty`), then acquires `execution_lock(DATA_DIR, "paper_cycle")` once.
2. Compute the union of symbols across all `enabled: true` playbooks, fetch Binance `klines` (`perp` + `spot`), `bookTicker`, `24hr` tickers, `funding`, `exchangeInfo` filters (cached 24h), and `evaluate_macro_regime(...)` **once**.
3. Evaluate each enabled playbook inside its own isolated `try/except` and atomic `BEGIN IMMEDIATE` transaction:
   - **`v3.5-cta-core-h1`:** Dispatches directly to the untouched `process_paper_bar_cycle(...)` function with `V35_CTA_CORE_H1_PROFILE`, writing SQLite under `account_key='v3.5-cta-core-h1'`, derived `data/paper_state_v3.5-cta-core-h1.json`, `data/paper_state.json`, and `data/cache/paper_scan_latest.json`.
   - **`cta-s2-500`:** Dispatches to `engine/strategy/s2_playbook.py` using the read-only shared market snapshot, enforcing `1.5%` risk, `4.5%` same-dir heat cap, `60/40` legs (`+1.0R` trigger), `lev = clamp(floor(1 / (1.8 * sl_frac)), 1, 8)`, exact `stepSize`/`MIN_NOTIONAL` flooring, `-3.0%` daily CB / `3` losses, stale-bar guard (`> 15m` / `900s` bar lag OR `> 65 bps` adverse quote drift vs bar close), and Soak Guard (`PASS` / `WARN >= 18% MTM DD` / `KILL_TRIGGERED` if `mtm_dd_pct >= 25.0%` or `liquidations_count > 0`, which halts new entries while continuing to trail/close open positions). Writes SQLite under `account_key='cta-s2-500'` and derived `data/paper_state_cta-s2-500.json`.
4. **CLI & API Invocation:**
   - Default CLI with `--all-playbooks` evaluates every `enabled: true` playbook; `--profile <name>` remains backward-compatible for single-profile invocation.
   - `POST /api/paper-scan` executes `--all-playbooks --lock-timeout 2` synchronously via `spawnSync` (never detached background spawning).

### Deterministic Parity Replay (`engine/execution/parity_replay.py`)
- Add `--account-key <key>` CLI argument and `replay_playbook_vs_engine(account_key=...)` entry point:
  - `--account-key v3.5-cta-core-h1` (default) preserves the exact existing `H1` `basket_4h` parity test with 0 mismatches.
  - `--account-key cta-s2-500` replays Core-6 bars through `s2_playbook.py` (`$500` start, `1.5%` risk, `4.5%` heat cap, `60/40` legs, `8x` / `1.8x` liq buffer, `stepSize` + `MIN_NOTIONAL` filters) against an independent reference simulation with **0 mismatches** on entries, quantities, trailing stops, closed PnL, and liquidation count.

---

## 5. Layer C — Read-Only API & Dashboard Tab Switcher (`web/`)

### Read-Only Route: `GET /api/playbooks?account_key=<key>` (`web/src/app/api/playbooks/route.ts`)
- Opens resolved `state.sqlite` strictly read-only (`new DatabaseSync(dbPath, { readOnly: true, timeout: 5000 })` AND executes `PRAGMA query_only = ON;`).
- Reads enabled playbook metadata dynamically from `config/playbooks.yaml` via `web/src/lib/playbooksConfig.ts`.
- Supports two query modes:
  1. **Compare Mode (`account_key` omitted or `all`):** Returns `200 OK` with `playbooks[]` array (each entry containing `account_key`, `label`, `enabled`, `is_primary`, `shared_advisor_pool`, `strategy_module`, `color_token`, `start_equity_usdt`, `equity_usdt`, `mtm_equity_usdt`, `net_return_pct`, `mtm_dd_pct`, `soak_guard` `{ status, kill_mtm_dd_pct, liquidations_count, reason }`, `profit_factor`, `win_rate_pct`, `trades_count`, `open_positions_count`, `cb_locked`, `last_scanned_at_utc`, `status`, `last_error`) plus `equity_series` (`Record<account_key, Array<{ timestamp_ms, equity_usdt, mtm_equity_usdt, return_pct }>>`).
  2. **Single-Playbook Mode (`account_key=<key>`):** Validates slug (`400` on malformed key, `404` if unknown in `config/playbooks.yaml` & SQLite) and returns `200 OK` with `summary`, safe read-only `config`, `state` (`PaperStatePayload` filtered strictly by `account_key`), `latest_audit` (`paper_bar_audits` row), and `equity_series`.

### Dashboard Segmented Tab Bar & Views (`web/src/app/page.tsx`)
- **Segmented Switcher Bar:** Positioned directly below the header bar inside `.glass-panel` / `1px solid #dde1e7` border container, URL-synced via `?tab=compare` | `?tab=<account_key>` | `?tab=advisor`:
  - **`Compare All`**
  - One dynamic tab per enabled playbook in `config/playbooks.yaml` (e.g., **`Core H1 · $10k`**, **`CTA S2 · $500`**) displaying its color indicator dot and live `tabular-nums` Net `%` badge
  - **`Advisor Desk`** (renders `AdvisorSectionContainer`)
  - Desktop (`1440x900`) renders a single hairline strip; Mobile (`390x844`) uses `overflow-x-auto whitespace-nowrap` with zero page horizontal overflow.
- **`Compare All` View (`web/src/components/PlaybookCompareView.tsx`):**
  - **Side-by-Side Comparison Table:** Exact columns in order: `Playbook`, `Start $`, `Equity $`, `Net %`, `MTM DD %`, `Soak Guard`, `Profit Factor`, `Win %`, `Trades`, `Open Positions`. Clicking a row selects that playbook tab.
  - **Normalized `% Return` Comparison Chart (`web/src/components/NormalizedReturnChart.tsx`):** Zero-dependency responsive SVG plotting `(mtm_equity / start_equity - 1) * 100` for every playbook from `0.00%` dashed baseline in distinct strokes (`#06b6d4` vs `#7c3aed`) with interactive toggle legend.
- **Single-Playbook View:**
  - Renders KPI stat cards, Active Paper Positions, Equity/Drawdown chart, Watchlist Diagnostics, and Closed Trade Log filtered strictly to the active `account_key`.
  - Shared Advisor Pool breakdown (`Advisor $ + Core $` combined heat/slots) is displayed **only** on playbooks with `shared_advisor_pool: true` (`v3.5-cta-core-h1`), never on `cta-s2-500`.

### Mandatory 4 UI States (`AGENTS.md` Section 3)
| UI State | Condition | Rendered Behavior |
| --- | --- | --- |
| **1. Empty** | `cta-s2-500` initialized at `$500.00` with `0` trades or `0` scans | Table displays `$500.00` Start/Equity, `0.00%` Net, `0.00%` MTM DD, `PASS` Soak Guard, `—` PF/Win %, `0` Trades/Open Positions with `AWAITING SCAN` badge; single-tab Open Book & Normalized Chart render dashed bordered placeholders with preserved height. |
| **2. Initial Skeleton Loading** | Initial mount before `/api/playbooks` resolves | Pulsing `#dde1e7`/`#ffffff` skeleton (`aria-busy="true"`) matching exact tab bar, 10-column comparison table, and chart container dimensions (zero CLS). |
| **3. Silent 15s Background Poll** | Background 15-second `setInterval` poll (matching `useAdvisorData.ts`) or manual `SYNC OVERVIEW` | Updates data in place with subtle spinning sync indicator; retains existing DOM, scroll position, and SVG curves with zero flash or skeleton reset. |
| **4. Non-Blocking Error** | Network failure, `500` on `/api/playbooks`, or `409` mutex conflict on `POST /api/paper-scan` | Renders dismissible rose hairline banner with exact error message and retry button while keeping last known valid data visible. |

---

## 6. Layer D — Telegram Multi-Playbook Support (`advisor/`)

### Dynamic Playbook Loader (`load_enabled_playbooks()`)
- Provided in `engine/strategy/playbooks.py` (or a pure stdlib config helper in `advisor/playbooks.py` — ensuring zero `advisor/` imports of forbidden execution/storage modules per `test_advisor_guardrails.py`), reading `config/playbooks.yaml` from `repo_root` with clean fallback to `[v3.5-cta-core-h1]` if `playbooks.yaml` is absent.

### `ReadOnlyCoreReader` Account Isolation (`advisor/storage.py`)
- Fix `load_snapshot(account_key=...)`, `load_open_book_state(account_key=...)`, and `load_stale_bar_skips(account_key=...)` to filter `paper_cycles`, `daily_risk_state`, `paper_positions`, `paper_trades`, and `paper_bar_audits` strictly with `WHERE account_key = ?` (never falling back to an unscoped `ORDER BY` across accounts).
- Fallback JSON lookup uses `data/paper_state_<account_key>.json`, reading `data/paper_state.json` ONLY for primary `v3.5-cta-core-h1`.

### Multi-Playbook `OpenBookWatcher` (`advisor/open_book_watcher.py`)
- Loops over every playbook returned by `load_enabled_playbooks()`, keeping Advisor Paper Book (`[ADVISOR]`) preserved alongside Core playbooks.
- Stores watcher state in `OPEN_BOOK_WATCHER_KV_KEY` keyed under `playbooks[account_key]` (tracking open keys by `<account_key>:<symbol>:<direction>` plus `opened_at_ms` disambiguation for re-entries, `closed_ids`, and `stale_bar_alerted_keys`) with an explicit `seeded_account_keys` set.
- **Silent First-Run Seed per `account_key`:** Whenever a new enabled `account_key` (such as `cta-s2-500`) appears for the first time in KV state, `OpenBookWatcher` records its current open/closed baseline silently without sending backlog alerts, then alerts immediately on subsequent transitions.
- Prefixes every lifecycle Telegram message (`OPENED`, `LEG ADDED`, `CLOSED`, `STALE BAR SKIPPED`) with the playbook label badge: `[Core H1 · $10k]` vs `[CTA S2 · $500]`.

- **Scheduled & On-Demand Briefs (`advisor/brief_builder.py`, `advisor/scheduler.py`, `advisor/ingestors/telegram_bot.py`):**
  - Scheduled `19:15 ICT` Pre-NYC Brief (`PreNycBriefBuilder`) and on-demand Telegram owner commands `/brief`, `/report`, and plain text `report` iterate over `load_enabled_playbooks()` and render per-playbook Equity, MTM DD %, Soak Guard, slot & same-direction heat budgets, and open positions grouped by `[Core H1 · $10k]` and `[CTA S2 · $500]`.
  - Support optional case-insensitive filter tokens on `report` / `/report` (`report h1`, `report 500`, `report s2`, or `<account_key>`): filters Sections 3 & 4 (Playbook Desk & Open Positions / Capacity) to the matching playbook, while bare `report` / `/report` renders all enabled playbooks.
- **Strict Shared-Pool Isolation on Drop-Box:** `DropBoxBotService` (`/grade`, URL Drop-Box auto-grade/auto-open, `TelethonListener` signal grading) continues reading `core_reader.load_snapshot(account_key="v3.5-cta-core-h1")` exclusively so `cta-s2-500` stays 100% pure and uncontaminated.

---

## 7. Frozen Boundaries & File Allow-List

### Frozen / Untouched Files & State
- `engine/strategy/h1_risk.py`, `engine/strategy/profiles.py` (`V35_CTA_CORE_H1_PROFILE` values), `engine/backtest/basket_4h.py`, `engine/features/causal_smc.py`, `engine/features/strategies.py`, `config/default.json`, `advisor/grader.py` (shared-pool math), and all existing live `v3.5-cta-core-h1` / `v3.2-cta-core` SQLite rows.

### Explicit `/build` Allow-List
- Config & Docs: `config/playbooks.yaml`, `docs/specs/multi-playbook-dashboard.md`, `docs/specs/multi-playbook-dashboard.slices.json`
- Engine: `engine/strategy/playbooks.py` (new), `engine/strategy/s2_playbook.py` (new), `engine/providers/binance_rest.py` (read-only `exchangeInfo` filter fetcher + cache helper), `engine/storage/db.py`, `engine/execution/paper_loop.py`, `engine/execution/parity_replay.py`
- Advisor: `advisor/config.py`, `advisor/storage.py`, `advisor/open_book_watcher.py`, `advisor/brief_builder.py`, `advisor/ingestors/telegram_bot.py`, `advisor/cli.py` (if wiring config path)
- Web: `web/src/lib/playbooksConfig.ts` (new), `web/src/lib/stateDb.ts` (new read-only SQLite + worktree path resolver), `web/src/lib/advisorDb.ts`, `web/src/app/api/playbooks/route.ts` (new), `web/src/app/api/overview/route.ts` (worktree fallback compatibility), `web/src/app/api/paper-scan/route.ts`, `web/src/app/page.tsx`, `web/src/components/PlaybookCompareView.tsx` (new), `web/src/components/NormalizedReturnChart.tsx` (new), `web/src/components/PlaybookDetailView.tsx` (new)
- Tests: `tests/test_advisor_guardrails.py` (update `FROZEN_CODE_HASH` after proving 0-mismatch H1 parity + pin `V35_CORE_HASH` separately), `tests/test_multi_playbook.py` (new)
- Reversible Preview Seeder: `scripts/sample_playbooks_data.py` (`--seed` populates 14d / 84 4H bars of `SAMPLE_PREVIEW` data for `v3.5-cta-core-h1` `$10,000.00 -> $10,485.20`, 8 closed trades, 1 open `XRPUSDT SHORT 7x`, and `cta-s2-500` `$500.00 -> $542.60`, 6 closed trades, 2 open `ETHUSDT LONG 8x` + `SOLUSDT LONG 7x`, 1 `BTCUSDT 0.001 stepSize` skip; `--clear` removes all `SAMPLE_PREVIEW` rows cleanly; hard safety guard refuses execution if resolved paths touch `../btc-perp-aios/data/`).

---

## 8. Failure Modes, Edge Cases & Chaos Engineering Gate (`AGENTS.md` Section 4)

| # | Failure Mode / Edge Case | Blast Radius if Unmitigated | Required Mitigation | Verification Check |
| --- | --- | --- | --- | --- |
| **1** | **Stale-Bar Wake-Up (`> 15m` / `900s` bar lag OR `> 65 bps` adverse quote drift vs bar close)** after laptop sleep/network stall | Strategy chases stale breakout far from bar close (`close_t`), violating backtest slippage envelope. | Enforce BOTH `bar_age_sec <= 900` AND directional quote drift `<= 65 bps` (`(ask - close)/close` for LONG, `(close - bid)/close` for SHORT) before opening any new entry in `s2_playbook.py`; log `STALE_BAR_MISSED_CLOSE` / `ADVERSE_QUOTE_DRIFT_SKIP` in `paper_bar_audits` and still manage stops/funding on open positions. | Unit test simulating 20-min stale bar and `+80 bps` adverse `bookTicker` ask: assert `0` entries opened, stop management runs normally, and audit + Telegram stale-skip alert fire once. |
| **2** | **`BTCUSDT 0.001 stepSize` & `MIN_NOTIONAL` Leg Flooring** on `$500` account (`$7.50` / `1.5%` risk) | Naive unfloored qty gets rejected by Binance, or rounding up risks `> 1.5%` per trade and distorts backtest parity. | Floor every Leg 1 (`60%`) and Leg 2 (`40%`) quantity with exact `Decimal` step-down (`floor(qty / step) * step`); if floored `qty < minQty` OR `floored_qty * price < MIN_NOTIONAL`, skip that leg cleanly without rounding risk up and record skip count per symbol in `paper_bar_audits`. | Unit test checking `$500` `BTCUSDT` Leg-2 add below `minQty` / `MIN_NOTIONAL` is skipped without raising or modifying Leg 1, with `filter_skips["BTCUSDT"] == 1`. |
| **3** | **First-Boot Empty `cta-s2-500` State & Worktree `../btc-perp-aios` DB Fallback** | `cta-s2-500` accidentally initializes with `$10,000` default balance, imports `data/paper_state.json`, or `web/` crashes / shows blank dashboard in worktree. | Bootstrap `cta-s2-500` strictly at `initial_equity: 500.0` with zero legacy JSON import; Next.js `/api/playbooks` & `/api/overview` fall back read-only (`?mode=ro` + `PRAGMA query_only = ON`) to `../btc-perp-aios/data/state.sqlite` when local worktree DB is absent, rendering `AWAITING SCAN` cleanly at `0` trades. | Unit test & live worktree browser check confirming `$500.00` initial row creation + read-only worktree fallback + Clean Empty State on `cta-s2-500`. |
| **4** | **Cross-Playbook State Contamination / Shared-Pool Bleed** between `v3.5-cta-core-h1` (`shared_advisor_pool: true`) and `cta-s2-500` (`shared_advisor_pool: false`) | Drop-Box signals or unscoped `daily_risk_state` / `paper_cycles` queries corrupt `cta-s2-500` equity, locks, or slot capacity (or vice versa). | Partition all SQLite queries (`WHERE account_key = ?`), isolate per-playbook execution inside independent `try/except` + `BEGIN IMMEDIATE` transactions, anchor Drop-Box `DropBoxBotService` strictly to `v3.5-cta-core-h1`, and hide Shared Advisor Pool UI when `shared_advisor_pool: false`. | Multi-account isolation tests: locking CB or opening positions on `cta-s2-500` leaves `v3.5-cta-core-h1` `equity_usdt`, slots, and CB unlocked & identical. |
| **5** | **`OpenBookWatcher` Duplicate/Burst Alerts on New Playbook & Double-Click Lock Concurrency** | Adding `cta-s2-500` blasts spam Telegram alerts on startup, or double-clicking `RUN 4H PAPER SCAN` races SQLite writes against polling readers. | Track `seeded_account_keys` in `OPEN_BOOK_WATCHER_KV_KEY` so every newly added `account_key` performs a silent first-run seed; namespace state keys as `<account_key>:<symbol>:<direction>`; enforce single-instance `execution_lock(DATA_DIR, "paper_cycle")` (`exit 3 -> HTTP 409`) paired with `PRAGMA query_only = ON` in Next.js readers. | Unit test verifying silent seed on new `account_key`, `[CTA S2 · $500]` prefix on subsequent open/add/close transitions, and `LockAcquisitionError` / read-only non-mutation under concurrent access. |
