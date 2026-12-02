# Advisor Sidecar Dashboard Specification (`advisor-dashboard`)

> **Architecture Boundary:** Strictly **read-only** monitoring and execution-card presentation layer inside `web/`. Reads `data/advisor.sqlite` via `node:sqlite` (`{ readOnly: true }`). Never writes to `advisor.sqlite` or `state.sqlite`, never spawns subprocesses, and never modifies `engine/` or `config/default.json`.

---

## 1. Audited Design Tokens & Visual Language

Audited directly from `web/src/app/globals.css`, `web/src/app/layout.tsx`, `web/src/components/ui/TechPrimitives.tsx`, and `web/src/app/page.tsx`:

| Token / Pattern | Value / Class | Usage |
|---|---|---|
| Canvas background | `--bg-canvas: #f4f5f7` (`bg-tech-grid`) | Page canvas & table header strips |
| Surface background | `--bg-surface: #ffffff` (`bg-white`) | Cards, bracket boxes, sticky header |
| Elevated / subtle strip | `#f8fafc` / `#f4f5f7` | Nested summary callouts, preformatted blocks |
| Primary ink | `--ink-primary: #0b0c0f` | Headings, primary metrics, focus rings |
| Muted ink | `--ink-muted: #5c6370` | Section kickers, metadata, timestamps |
| Hairline border | `--line-hairline: #dde1e7` | Card borders, table dividers, buttons |
| Primary accent | `--accent-cyan: #06b6d4` (`cyan-300`/`cyan-50`/`cyan-800`) | Active/info accents & baseline badges |
| Corner geometry | **0px sharp (`rounded-none`)** | `<TechBracketBox>`, `<TechButton>`, `<StatusBadge>`, tables (status dots only use `rounded-full`) |
| Typography | `Space Grotesk` (sans) + `JetBrains Mono` (`.font-mono-tech`) | UI chrome vs. kickers (`10px`, `tracking-[0.14em]`–`0.18em`, uppercase) & numeric telemetry |
| Numeric alignment | `tabular-nums` | Mandatory on all prices, stops, leverage, equity, allocations, R-multiples, and timestamps |
| Spacing scale | `space-y-8` outer stack, `space-y-3` sections, `p-4`–`p-5` cards, `gap-4` grids | Matches `LivePaperDashboardPage` rhythm |
| Container | `<TechBracketBox>` with 4 L-shaped `#0b0c0f` corner ticks | Primary card/panel wrapper |
| Focus ring | `focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#0b0c0f]` | Required on all interactive buttons, links, and `<summary>` toggles |

### Status Badges (`StatusBadge` in `TechPrimitives.tsx`)
All status badges pair uppercase mono labels with semantic non-color icons (`CheckCircle2`, `XCircle`, `AlertTriangle`, `TrendingUp`, `TrendingDown`) where appropriate:
- `PASS` / `LONG` / `BULLISH` / `SENT`: `border-emerald-300 bg-emerald-50 text-emerald-800`
- `REJECT` / `SHORT` / `BEARISH` / `FAILED`: `border-rose-300 bg-rose-50 text-rose-800`
- `IGNORED` / `NEUTRAL`: `border-[#dde1e7] bg-[#f4f5f7] text-[#5c6370]`
- `MIXED` / `DRY_RUN` / `HOLD`: `border-amber-300 bg-amber-50 text-amber-800`

### Anti-Slop Guardrails
- No purple/neon gradients, no glassmorphic blur cards, and no `rounded-xl` / `rounded-2xl` card corners.
- Keep copy concise and dense like the existing `v3.2-cta-core` Live Paper Desk.
- No fake live indicators or guessed numbers; surface missing data cleanly as `—` or explicit empty states.

---

## 2. Read-Only Data Contract (`GET /api/advisor`)

Implemented in `web/src/app/api/advisor/route.ts` with `export const runtime = "nodejs"` and `export const dynamic = "force-dynamic"`.

### Resolution & Safety
- Resolves `ADVISOR_DB_PATH` (default: `data/advisor.sqlite`) and `ADVISOR_LLM_DAILY_CAP` (default: `60`) from `process.env`, falling back to `../.env` relative to `web/`.
- Opens SQLite strictly via `node:sqlite` `DatabaseSync(dbPath, { readOnly: true, timeout: 5000 })`.
- **Zero `POST` routes, zero writes, zero Python subprocess calls.**
- If `advisor.sqlite` does not exist at the resolved path, returns **HTTP `200`** with:
  ```json
  {
    "available": false,
    "db_path": "<resolved path or relative display>",
    "generated_at_utc": "<ISO-8601 UTC>",
    "status": {
      "latest_brief_at_utc": null,
      "latest_brief_date_ict": null,
      "latest_brief_status": null,
      "llm_calls_today": 0,
      "llm_daily_cap": 60,
      "active_card_count": 0,
      "active_intel_count": 0,
      "recent_signal_count": 0
    },
    "active_cards": [],
    "recent_signals": [],
    "active_intel": [],
    "latest_brief": null
  }
  ```

### Query Scope when `advisor.sqlite` Exists
1. **`active_cards`**: Rows from `advisor_manual_cards` where `expires_at_utc > datetime('now')` (compared safely in SQLite/JS ISO-8601 UTC), ordered by `created_at_utc DESC`, joined optionally or paired with `warnings_json` and `pyramid_legs_json` parsed cleanly into typed JSON arrays.
   - Fields: `card_id`, `signal_id`, `symbol`, `direction`, `entry_low`, `entry_high`, `entry_ref`, `initial_stop`, `sl_distance_pct`, `atr14_pct`, `suggested_leverage`, `est_liq_price`, `equity_snapshot_usdt`, `risk_pct_applied`, `macro_size_mult`, `funding_size_mult`, `warnings`, `risk_usdt`, `full_notional_usdt`, `full_qty`, `leg1_notional_usdt`, `leg1_qty`, `leg1_margin_usdt`, `pyramid_legs`, `rendered_text`, `delivered_to_telegram`, `created_at_utc`, `expires_at_utc`.
2. **`recent_signals`**: Latest 25 rows from `advisor_signals`, ordered by `id DESC`, with `reject_reasons_json` parsed to `string[]`.
   - Fields: `id`, `source_type`, `source_chat_name`, `symbol`, `direction`, `grade`, `reject_reasons`, `confidence`, `created_at_utc`, `expires_at_utc`.
3. **`active_intel`**: Rows from `advisor_intel_items` where `expires_at_utc > now_utc`, ordered by `id DESC`, limit 20, with `key_levels_json` parsed safely.
   - Fields: `id`, `source_type`, `source_url`, `ticker`, `bias`, `key_levels`, `timeframe`, `summary`, `parser_backend`, `created_at_utc`, `expires_at_utc`.
4. **`latest_brief`**: Most recent row from `advisor_briefs` (`ORDER BY id DESC LIMIT 1`), or `null`.
   - Fields: `id`, `brief_date_ict`, `scheduled_for_utc`, `sent_at_utc`, `status`, `rendered_text`.
5. **`status`**:
   - `llm_calls_today`: Read from `advisor_kv_state` at key `llm_daily:YYYY-MM-DD` (today UTC). Parses JSON `{"count": N}` (or numeric string), defaulting to `0`.
   - `llm_daily_cap`: Parsed integer from `ADVISOR_LLM_DAILY_CAP` (default `60`).

---

## 3. Content-First Visual Hierarchy & Modular Architecture

Container / Presenter separation inside `web/src/components/advisor/`:

- **`AdvisorSectionContainer.tsx` (Container):**
  - Owns fetching `/api/advisor`, initial loading state, 15-second silent background polling (`setInterval` at `15_000` ms), manual refresh button, and non-blocking inline error state.
  - Preserves UI state across 15s background polls (`PreNycBriefDrawer` open/closed state, active `"Copied!"` button confirmation).
- **`AdvisorStatusBar.tsx` (Presenter — Zone 1: Top Status Strip):**
  - Displays Advisor online/available status badge, latest `19:15 ICT` brief badge (`date_ict` + `SENT`/`DRY_RUN`/`FAILED` status), active card/intel counters, and daily Gemini quota (`X / 60`).
- **`ManualExecutionCard.tsx` (Presenter — Zone 2: Primary Focal Zone):**
  - Renders each non-expired `PASS` card (`expires_at_utc > now_utc`) inside `<TechBracketBox>`.
  - Displays `Symbol`, `Direction` (`LONG`/`SHORT` with trend icon), `Entry Zone` (`entry_low`–`entry_high`, ref `entry_ref`), `Initial Stop max(1.5%, 3*ATR14)` (`initial_stop`, `sl_distance_pct`, `atr14_pct`), `Isolated Leverage (5x–20x)` (`suggested_leverage` + `est_liq_price`), `50/30/20` pyramid legs table (`Leg`, `Alloc %`, `Price`, `Qty`, `Notional USDT`, `Margin USDT`), applied warnings (e.g., `CROWDED_FUNDING_0.5X`, clamped leverage notice), expiry countdown, and `Leg 1 risk: 0.50R | Max 3-leg initial-stop risk: 1.56R` disclosure footer.
  - **1-Click Copy Order Params:** Button copies clean structured execution parameters (symbol, direction, entry zone, initial stop, isolated leverage, Leg 1/2/3 quantities & prices) to `navigator.clipboard`, with a `role="status"` / `aria-live="polite"` `"Copied!"` confirmation that persists smoothly even if a 15s poll completes during the confirmation window.
- **`ActiveIntelList.tsx` & `SignalAuditTable.tsx` (Presenters — Zone 3: Secondary Split Zone):**
  - Responsive 2-column grid (`grid-cols-1 lg:grid-cols-2 gap-4`).
  - **Active X & YouTube Intel:** Displays `source_type`, `ticker`, `bias` badge, `timeframe`, `key_levels`, concise `summary`, link to `source_url`, and expiry countdown.
  - **Signal Audit Log:** Semantic `<table>` displaying `Time (UTC)`, `Source`, `Setup` (`symbol` + `direction`), `Grade` (`PASS` / `REJECT` / `IGNORED` badge with icon), and `Gate Reasons` (`reject_reasons`).
- **`PreNycBriefDrawer.tsx` (Presenter — Zone 4: Collapsible Section):**
  - Uses native accessible `<details>` / `<summary>` inside `<TechBracketBox>` with controlled `open` state held cleanly so 15s polling never collapses an open drawer.
  - Renders the full `rendered_text` of the latest `19:15 ICT` Pre-NYC Brief in crisp `.font-mono-tech` pre-wrap formatting.

---

## 4. Required UI States & Accessibility (WCAG 2.1 AA)

1. **Initial Loading:** Skeleton placeholders matching card/table geometry (`animate-pulse`, `aria-busy="true"`) on first load only.
2. **Empty State (`available: false` or zero cards/signals/intel/briefs):** Clean onboarding panel explaining `data/advisor.sqlite` is not initialized or has no entries yet, plus the CLI command hint (`python -m advisor.cli bot` / `pre-nyc-brief --dry-run`) without any write controls.
3. **15s Silent Background Poll:** Updates data quietly without flashing skeletons, without resetting scroll position, and without collapsing `<PreNycBriefDrawer>` or clearing `"Copied!"` feedback.
4. **Non-Blocking Error:** Inline error banner (`role="alert"`, `border-rose-300 bg-rose-50 text-rose-700`) with retry button while retaining the last valid snapshot beneath it if present.

### Accessibility Checklist
- Proper heading hierarchy (`<h2>` for Advisor section, `<h3>` for sub-panels).
- Native `<button type="button">` for Copy/Refresh actions and `<details>`/`<summary>` for the Pre-NYC Brief drawer.
- All numeric metrics use `tabular-nums`.
- Non-color indicators (icons + explicit text labels) on every `PASS`/`REJECT`/`LONG`/`SHORT`/`BULLISH`/`BEARISH` badge.
- Zero horizontal overflow at `1440x900` desktop and `390x844` mobile viewports.
