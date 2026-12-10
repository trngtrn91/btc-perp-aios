# Spec: Unified Mobile-First Telegram Formatting Overhaul (`advisor/`) — V1

> **Status:** `V1 (Approved)`
> **Repository & Branch:** `btc-perp-aios` on `feat/telegram-mobile-formatting` (worktree: `../btc-perp-aios-tg-format`, branched from `main` @ `7458008`)
> **Core Engine Dependency:** Strictly read-only against frozen `engine/` (`state.sqlite?mode=ro` + `PRAGMA query_only = ON`)

> [!CAUTION]
> **Frozen Core & Zero-Execution Guardrails**
> 1. `engine/`, `config/`, `web/`, `data/paper_state.json`, and `data/state.sqlite` are **FROZEN** and strictly read-only from `advisor/`.
> 2. Preserve `load_enabled_playbooks()`, `report` / `/report` routing (`persist=False`, `4,096`-char `\n\n` splitting), interactive `NEEDS_SL` pending flow, X/Telegram multimodal chart extraction, and 15s TP/Chandelier exit sweeps.
> 3. Zero Markdown pipe tables (`| ... |`) anywhere in Telegram outputs.

---

## 1. Objective & Actual File Map

Refactor all Telegram message templates across `advisor/` into a unified, mobile-scannable card layout using `━━━━━━━━━━━━━━━━━━━━` dividers, short `Label: Value` bullets, and post-close pool equity & free margin telemetry.

| Prompt Shorthand | Actual Repository File(s) | Responsibility |
|---|---|---|
| `advisor/nyc_brief.py` | `advisor/brief_builder.py`, `advisor/cli.py` | 4-section Pre-NYC & On-Demand `report` / `/report` cards, UTF-8 Windows stdio |
| `advisor/grader.py` | `advisor/models.py`, `advisor/grader.py`, `advisor/card_formatter.py` | 3-section `✅ PASS · MANUAL EXECUTION CARD` & clean URL source labels |
| `advisor/watchers/open_book_watcher.py` | `advisor/open_book_watcher.py`, `advisor/storage.py` | `🟢 OPENED`, `🟢 LEG ADDED`, `🔴 CLOSED` cards + Shared/Isolated Pool Equity & Free Margin |
| `advisor/paper_desk.py` | `advisor/storage.py` | `sum_advisor_realized_pnl()` + read-only `equity_usdt` / `initial_equity_usdt` snapshot |
| `advisor/ingestors/telegram_bot.py` | `advisor/ingestors/telegram_bot.py` | `on_demand=True` for `report`/`/report`, auto-book `Pool Free Margin`, safe DM prefix allowlist |

---

## 2. Exact Template Schemas

### 2.1 Pre-NYC Brief & On-Demand Report (`advisor/brief_builder.py`)
- **Header:**
  - Scheduled / `/brief` / `brief --dry-run`: `📊 PRE-NYC BRIEF · <YYYY-MM-DD HH:MM> ICT`
  - On-demand `report` / `/report`: `📊 ON-DEMAND REPORT · <YYYY-MM-DD HH:MM> ICT`
  - Subtitle: `Engine: <account_key> (<mode> · <h1_tier>)` (plus ` · Filter: <FILTER>` when filtered)
- **Four Exact Sections (Omit `ACTIVE DROP-BOX INTEL`, Zero `|` Pipe Tables):**
  1. `1. MARKET ANALYSIS` (wrapped in `━━━━━━━━━━━━━━━━━━━━` above and below):
     - `• Macro Gate: <ALLOW/REDUCE/HALT> (<mult>x)` + `  ↳ Next Tier-1: <event> in <hours>h`
     - `• Trend (Core-6): <4H/1H alignment summary & 1H RSI range>` (with `  ↳ Unavailable: ...` if any symbol failed)
     - `• Spot vs. Perp ($<global_oi>B OI): <flow summary>` with `  ↳` sub-bullets for `Basis`, `CB Prem`, `Short-Covering`, `Longs Rebuilding`
     - `• 24h Signal Filter: <PASS> PASS / <REJECT> REJECT (<top_reject_summary>)`
  2. `2. THE PLAY` (wrapped in `━━━━━━━━━━━━━━━━━━━━` above and below):
     - `• Bias: <directional bias & 4H close discipline>`
     - `• Longs: <LOCKED / ACTIVE / SELECTIVE status>`
     - Stacked coin cards (top 2–3 focus symbols from live 4H bars `EMA50`, `EMA150`, `Donchian24`, `VAH`/`VAL`):
       - `▸ <SYMBOL> · $<mark> (<24h_pct>) — <setup_driver>`
       - `  • Short Fade: $<low> – $<high> (EMA50 / VAH / D24H)`
       - `  • Short Break: 4H Close < $<level> (D24L / VAL)`
       - `  • Long Reclaim: 4H Close > $<level> (EMA50/150)`
  3. `3. THE PLAN` (wrapped in `━━━━━━━━━━━━━━━━━━━━` above and below):
     - `• Active Trails: Hands-off — let Chandelier stops manage exits`
     - `• Next Entry Window: <next_4h_close> ICT (<utc> UTC) 4H close (≤15m lag, ≤65 bps drift)`
     - `• Risk & Capacity:` grouped by enabled playbook (`▸ <pb.label> (...)`, without brackets so playbook filter isolation stays exact) showing closed equity, return %, DD %, dynamic same-direction heat (`<used>% / <cap>% cap`, using `2.0 * active_risk_pct` for H1), and slot counts.
  4. `4. CURRENT ENTRY` (wrapped in `━━━━━━━━━━━━━━━━━━━━` above and below):
     - Grouped by `▸ [<pb.label>]` (and `▸ [ADVISOR]` when shared-pool Advisor positions are open):
     - If open: `<SYMBOL> <SIDE> · <lev>x (<legs>/<max_legs> Legs)` with stacked `• Avg Entry`, `• Mark / uPnL`, `• Size / Margin`, `• Trail Stop` (with buffer % and locked gross/net profit floor).
     - If flat: `  • Flat — <open>/<max> slots open ($<available> available)`.

### 2.2 Manual Execution Card (`advisor/card_formatter.py`, `advisor/grader.py`, `advisor/models.py`)
- **Header:**
  - `✅ PASS · MANUAL EXECUTION CARD`
  - `Engine: <account_key> · <bucket>`
- **Three Sections (`━━━━━━━━━━━━━━━━━━━━`):**
  1. `1. SETUP & LEVELS`: `• Pair`, `• Entry` (single price if `entry_low == entry_high`, else `$low – $high (Ref: $ref)`), `• Stop Loss` (`-<sl_pct>% · floor <floor_pct>%`), `• Take Profit` (`+$tp (+<tp_pct>% · <rr>R)` or `Trailing Only (No fixed TP)`), `• Est. Liq` (`-<liq_buffer_pct>%`).
  2. `2. POSITION SIZING (50 / 30 / 20)`: `• Equity / Risk`, `• Full Target`, indented `▸ Leg 1 (50%)`, `▸ Leg 2 (30%)`, `▸ Leg 3 (20%)`, `• Risk Profile: Leg 1 = 0.50R · Full 3-Leg = 1.56R`.
  3. `3. GATES & SOURCE`: `• Gates: Core-6 ✓ · 4H EMA ✓ · Lev <lev>x ✓ · Macro <regime>`, `• Flow / Heat: fr_z <val> (<mult>x) · Heat <used>% / <cap>% cap`, `• Warnings: <warnings_or_None>`, `• Source: <clean_source_label> · Expires <YYYY-MM-DD HH:MM> UTC` (query parameters stripped).
- **Footer:** `⚠️ ADVISORY ONLY — Verify mark price & isolated margin before submitting.`

### 2.3 Open-Book & Close-Position Alerts (`advisor/open_book_watcher.py`, `advisor/storage.py`, `advisor/ingestors/telegram_bot.py`)
- **Silenced Noise:** `STALE_BAR_MISSED_CLOSE` and `ADVERSE_QUOTE_DRIFT_SKIP` remain silent in SQLite KV and DM diagnostic filter (`is_silenced_diagnostic_message`).
- **`OPENED` & `LEG ADDED` Cards:**
  - `🟢 OPENED · [<PLAYBOOK_OR_ADVISOR>]` / `🟢 LEG ADDED · [<PLAYBOOK_OR_ADVISOR>]`
  - `<SYMBOL> · <DIRECTION> · <lev>x ISOLATED (Leg <filled>/<max>)`
  - `━━━━━━━━━━━━━━━━━━━━`
  - `• Entry`, `• Stop Loss`, optional `• Take Profit` (when present for `ADVISOR`), `• Size`, `• Margin / Risk`, `• Pool Free Margin`, optional `• Card ID` (for `ADVISOR`).
- **`CLOSED` Card:**
  - `🔴 CLOSED · [<PLAYBOOK_OR_ADVISOR>] (<EXIT_REASON>)`
  - `<SYMBOL> · <DIRECTION> · <lev>x ISOLATED`
  - `━━━━━━━━━━━━━━━━━━━━`
  - `• Entry → Exit`, `• Realized PnL`, `• Hold Time` (or `Pending trade log sync` if `exit_price` missing)
  - `• Pool Equity: $<updated_closed_equity> (<+/-return_pct>%)`
  - `• Free Margin: $<updated_free_margin>`

---

## 3. Post-Close Shared vs. Isolated Equity & Free Margin Math

- **Shared Advisor Pool (`shared_advisor_pool == true`, e.g., `Core H1 · $10k` and `[ADVISOR]`):**
  - `Pool Equity` = `core_closed_equity_usdt + sum_advisor_realized_pnl()` (equals `starting_equity + core_realized_pnl + advisor_realized_pnl`)
  - `Pool Return %` = `((Pool Equity - initial_equity_usdt) / initial_equity_usdt) * 100`
  - `Free Margin` = `max(0.0, Pool Equity - core_open_margin - advisor_open_margin)`
- **Isolated Playbook (`shared_advisor_pool == false`, e.g., `CTA S2 · $500`):**
  - `Pool Equity` = `playbook_closed_equity_usdt` (unaffected by Advisor PnL)
  - `Pool Return %` = `((Pool Equity - initial_equity_usdt) / initial_equity_usdt) * 100`
  - `Free Margin` = `max(0.0, Pool Equity - playbook_open_margin)`

---

## 4. Chaos & Failure Modes (`AGENTS.md` Section 4)

| Failure Mode | Impact | Mitigation |
|---|---|---|
| **1. Network Drops / Market API Outage** | Missing live mark or 4H snapshot during brief generation | Per-symbol exception isolation in `PreNycBriefBuilder` logs `↳ Unavailable: <SYM>` and preserves remaining Core-6 symbols; never silently invents prices. |
| **2. Stale Data / Missing Trade Log Sync** | Core position closes before `paper_trades` row commits, or `equity_usdt` unavailable | Fallback `EXIT_RECORD_PENDING` omits `Realized PnL` / `Hold Time` cleanly without crashing; `Pool Equity` falls back to `initial_equity` only when state row is absent and is deterministic. |
| **3. Double-Clicks / Concurrency** | Duplicate `OPENED` DM between Drop-Box auto-book and 15s `OpenBookWatcher` | Preserve `record_notified_advisor_open` atomic KV update (`BEGIN IMMEDIATE`) and 30s `ADVISOR_OPEN_GRACE_SEC`. |
| **4. Config / OS Hygiene (Windows cp1252)** | Printing `📊`, `✅`, `🟢`, `🔴`, `━` to Windows console raises `UnicodeEncodeError` | Call `reconfigure(encoding="utf-8", errors="replace")` on `stdout`/`stderr` in `advisor/cli.py`. |
| **5. Zero Silent Failures & Silenced Noise** | Diagnostic stale-bar spam or accidental suppression of new emoji headers | Keep `is_silenced_diagnostic_message()` blocking `STALE_BAR_MISSED_CLOSE` / `ADVERSE_QUOTE_DRIFT_SKIP`, and whitelist all new emoji card prefixes in `_SAFE_USER_MESSAGE_PREFIXES`. |

---

## 5. Frozen Boundaries & Verification Gate

- **Never Edit:** `engine/`, `config/`, `web/`, `data/paper_state.json`, `data/state.sqlite`.
- **Commands:**
  - `python -m unittest discover -s tests -p "test_advisor_*.py" -v`
  - `python -m unittest discover -s tests -v`
  - `python -m advisor.cli brief --dry-run`
  - `git diff main -- engine/ config/ web/` (must be empty)
