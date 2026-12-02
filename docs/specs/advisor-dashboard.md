# Advisor Sidecar Dashboard Specification (`advisor-dashboard`)

> **Architecture Boundary (Soak Isolation):** The Advisor dashboard is strictly isolated from the frozen `v3.2-cta-core` engine. It reads `data/advisor.sqlite` for telemetry and restricts local paper execution mutations (`POST /api/advisor/positions`, `PATCH /api/advisor/positions/[id]`) **exclusively** to the `advisor_paper_positions` table inside `data/advisor.sqlite`. It **never** writes to `state.sqlite` or `paper_state.json`, never spawns Python execution subprocesses, and never modifies `engine/` or `config/default.json`.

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
- `IGNORED` / `NEUTRAL` / `CLOSED_MANUAL`: `border-[#dde1e7] bg-[#f4f5f7] text-[#5c6370]`
- `OPEN`: `border-cyan-300 bg-cyan-50 text-cyan-800`
- `ADVISOR` / `MIXED` / `DRY_RUN` / `HOLD`: `border-amber-300 bg-amber-50 text-amber-800`

### Anti-Slop Guardrails
- No purple/neon gradients, no glassmorphic blur cards, and no `rounded-xl` / `rounded-2xl` card corners.
- Keep copy concise and dense like the existing `v3.2-cta-core` Live Paper Desk.
- No fake live indicators or guessed numbers; surface missing data cleanly as `—` or explicit empty states.

---

## 2. Advisor Data & Local Paper Book APIs

### 2.1 `GET /api/advisor` (Read-Only Telemetry + Live Mark Enrichment)

Implemented in `web/src/app/api/advisor/route.ts` with `export const runtime = "nodejs"` and `export const dynamic = "force-dynamic"`.

#### Resolution & Safety
- Resolves `ADVISOR_DB_PATH` (default: `data/advisor.sqlite`) and `ADVISOR_LLM_DAILY_CAP` (default: `60`) from `process.env`, falling back to `../.env` relative to `web/`.
- Opens SQLite strictly via `node:sqlite` `DatabaseSync(dbPath, { readOnly: true, timeout: 5000 })`.
- Checks `sqlite_master` for `advisor_paper_positions` before querying it so older DB files remain backward-compatible.
- Fetches live Binance Futures mark prices (`https://fapi.binance.com/fapi/v1/ticker/price?symbol=...`, 5s cache, 4s timeout) for open Advisor positions to compute live `mark_price`, `unrealized_pnl_usdt`, and `unrealized_r`.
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
      "recent_signal_count": 0,
      "open_paper_count": 0,
      "closed_paper_count": 0,
      "advisor_realized_pnl_usdt": 0
    },
    "active_cards": [],
    "recent_signals": [],
    "active_intel": [],
    "latest_brief": null,
    "open_paper_positions": [],
    "closed_paper_positions": [],
    "approved_card_ids": []
  }
  ```

#### Additional Query Fields when `advisor.sqlite` Exists
6. **`open_paper_positions`**: Rows from `advisor_paper_positions` where `status = 'OPEN'`, ordered by `opened_at_utc DESC`, enriched with `mark_price`, `unrealized_pnl_usdt`, and `unrealized_r`.
7. **`closed_paper_positions`**: Latest 20 rows from `advisor_paper_positions` where `status != 'OPEN'`, ordered by `closed_at_utc DESC`.
8. **`approved_card_ids`**: Distinct `card_id` values present in `advisor_paper_positions` so cards already approved render `IN PAPER BOOK` instead of duplicate approve buttons.

---

### 2.2 `POST /api/advisor/positions` (Approve Card → Open Leg 1)
- Body: `{ card_id: string }`.
- Opens `advisor.sqlite` RW (`timeout: 15000`, `busy_timeout = 15000`), ensuring `advisor_paper_positions` table exists.
- Validates `card_id` exists in `advisor_manual_cards` (HTTP `404` if missing), is non-expired (HTTP `400` if expired), and has not already been approved (`UNIQUE(card_id)` → HTTP `409`).
- Resolves live Binance Futures mark price for `card.symbol` (graceful fallback to `card.entry_ref`).
- Opens **Leg 1 (50%)** using `leg1_notional_usdt` at `fill_price`:
  - `qty = leg1_notional_usdt / fill_price`
  - `margin_allocated_usdt = leg1_notional_usdt / suggested_leverage`
  - `fees_paid_usdt = leg1_notional_usdt * 0.0006` (`0.04%` taker + `0.02%` slippage matching core)
- Inserts row into `advisor_paper_positions` with `status = 'OPEN'`, `legs_filled = 1` and returns **HTTP `201`** `{ ok: true, position }`.

---

### 2.3 `PATCH /api/advisor/positions/[id]` (Pyramid Add or Manual Close)
- Body: `{ action: "ADD_LEG" | "CLOSE", exit_price?: number }`.
- Verifies `position_id` exists (`404`) and `status === 'OPEN'` (`409`).
- **`ADD_LEG`**:
  - Rejects (`400`) if `legs_filled >= 3`.
  - Reads next planned leg (`legs_filled + 1`) from `pyramid_legs_json` (`30%` for Leg 2, `20%` for Leg 3), fetches live Binance mark price (fallback to leg's planned `price`), calculates incremental `qty`, `notional_usdt`, `margin_allocated_usdt`, and `fees_paid_usdt` (`* 0.0006`), and updates weighted-average `entry_price = (oldEntry * oldQty + fillPrice * addQty) / (oldQty + addQty)`.
- **`CLOSE`**:
  - Uses explicit positive finite `exit_price` if provided, otherwise live Binance mark price (fallback `entry_price`).
  - Computes `exitFees = exitPrice * qty * 0.0006`, `totalFees = fees_paid_usdt + exitFees`, `grossPnl = direction === 'LONG' ? (exitPrice - entry_price) * qty : (entry_price - exitPrice) * qty`, `realized_pnl_usdt = grossPnl - totalFees`, and `realized_r_multiple = risk_usdt > 0 ? realized_pnl_usdt / risk_usdt : 0`.
  - Marks `status = 'CLOSED_MANUAL'` with `closed_at_utc` and returns **HTTP `200`** `{ ok: true, position }`.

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

Container / Presenter separation inside `web/src/components/advisor/` + unified Open Book sync in `web/src/app/page.tsx`:

- **`useAdvisorData.ts` (Shared Hook / Controller):**
  - Owns `/api/advisor` fetching, 15-second silent background polling (`setInterval` at `15_000` ms), `approveCard(cardId)`, `addLeg(positionId)`, and `closePosition(positionId)` mutations with per-item busy tracking and inline error state.
  - Shared by `web/src/app/page.tsx` (`ACTIVE PAPER POSITIONS`) and `AdvisorSectionContainer` so approving, pyramiding, or closing immediately updates both sections.
- **`AdvisorPaperPositionRow.tsx` (Presenter — Unified Open Book Row):**
  - Rendered inside `#active-paper-positions` (`ACTIVE PAPER POSITIONS`) below frozen `CTA`/`WICK` core rows with a distinct **`ADVISOR`** amber badge.
  - Shows live `uPnL`, `MARGIN`, `ENTRY`, `MARK`, `SL`, `LIQ`, `RISK`, plus inline `+ LEG 2` / `+ LEG 3` and `CLOSE` buttons (`ADVISOR` rows only; core rows remain strictly untouched).
- **`AdvisorSectionContainer.tsx` (Container):**
  - Renders Advisor status strip, active Manual Execution Cards, secondary split intel/audit panels, Pre-NYC Brief drawer, and closed Advisor paper trades while preserving open drawers and `"Copied!"` feedback across polls.
- **`ManualExecutionCard.tsx` (Presenter — Zone 2: Primary Focal Zone):**
  - Displays `Symbol`, `Direction`, Entry Zone, Initial Stop, Isolated Leverage, `50/30/20` legs, `1.56R` footer, **Copy Order Params**, and **`Approve → Paper`** button (which switches to **`IN PAPER BOOK`** anchor linking to `#active-paper-positions` once approved).
- **`ClosedAdvisorTradesPanel.tsx` (Presenter — Collapsible Trade Log):**
  - Collapsible `<details>` log showing closed Advisor paper trades (`Closed UTC`, `Symbol`, `Direction`, `Legs`, `Entry → Exit`, `Net PnL`, `Net R`, `Status`) and aggregate realized PnL.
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
