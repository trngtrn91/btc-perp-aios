# Specification: Advisor Vision, Deterministic `/grade` Parser & 4-Section Multi-Playbook Brief

**Branch:** `feat/advisor-vision-and-report` (Worktree: `../btc-perp-advisor-patch`)  
**Status:** APPROVED — In Implementation (`AGENTS.md` Stage 2 `/plan` & Stage 3 `/build`)  
**Constitution:** `AGENTS.md` (`spec-driven-development`, `test-driven-development`, Chaos Engineering Guardrails)

---

## 1. Objective & Non-Goals

### Objective
Upgrade the Track 3 read-only Advisor sidecar across two coordinated workstreams:
1. **Part A — Multimodal X Chart Extraction, Deterministic `/grade` & Explicit-Level Parser, Directional Stop-Side Guard & Dynamic H1 Heat Cap:**
   - Extract X/Twitter chart image URLs (`pbs.twimg.com`, `ton.twimg.com`), fetch images safely under SSRF + size guards (`10s` timeout, `<= 5 MB`), and pass tweet text + image bytes into Gemini multimodal extraction with an explicit anti-hallucination rule and three-way handling (`EP`/`SL`/`TP` from text, exact price-axis numbers from image, or `UNPRICED_CHART` background save + `/grade` hint).
   - Add a deterministic explicit-level parser running **before** heuristic/LLM fallbacks across `/grade` and Drop-Box inputs (`ep`/`entry`/`entry_price`, `sl`/`stop`/`stoploss`/`stop_loss`, `tp`/`target`/`take_profit`, `k`/`K` suffix scaling, comma formatting, progressive verb direction tokens like `Shorting`, and never overwriting `stop_loss` with `take_profit`).
   - Enforce immediate directional stop-side validation (`INVALID_STOP_SIDE`) before Gate G4 (`STOP_EXCEEDS_5X_LIQ_BUFFER`) and replace any legacy `3.50%` hardcoded heat cap fallback with dynamic H1 scaling (`2.0 * active_risk_pct`: `10.00%` in `NORMAL_5PCT`, `5.00%` in `BRAKE_2_5PCT`).
2. **Part B — Side-by-Side Playbooks, 4-Section Brief & On-Demand `report` Command:**
   - Expose `load_enabled_playbooks()` from `advisor/storage.py` (with `[v3.5-cta-core-h1]` fallback), enrich `ReadOnlyCoreReader` read-only snapshots with `h1_tier`, `active_risk_pct`, `legs_filled`, `funding_pnl`, and `mark_price`, and verify/preserve multi-playbook `OpenBookWatcher` alerts (`[Core H1 · $10k]`, `[CTA S2 · $500]`).
   - Harden on-demand `report` / `/report` Telegram commands (`ADVISOR_OWNER_CHAT_ID` alias support, `persist=False` so the scheduled `19:15 ICT` `advisor_briefs` slot stays untouched, and `\n\n` splitting under `4,096` chars).
   - Refactor `advisor/brief_builder.py` (both scheduled `19:15 ICT` brief and on-demand `report`) to the exact 4-section format (`1. Market Analysis`, `2. The Play`, `3. The Plan`, `4. Current Entry`), removing `5) ACTIVE DROP-BOX INTEL` and replacing stale `3.50%` heat cap displays with dynamic H1 / configured playbook heat budgets.

### Non-Goals & Frozen Boundaries
- **NEVER** modify `engine/`, `config/default.json`, `config/playbooks.yaml`, `web/`, `data/paper_state.json`, or write to `data/state.sqlite`.
- Keep `ReadOnlyCoreReader` strictly read-only (`?mode=ro` + `PRAGMA query_only = ON`).
- Keep `grader.py` and Drop-Box auto-open anchored strictly to `v3.5-cta-core-h1` + `advisor.sqlite` so isolated benchmark playbooks (`cta-s2-500`, `shared_advisor_pool: false`) are never polluted by manual or Drop-Box signals.

---

## 2. Audited Module Map & Path Reconciliation

The user request references conceptual module paths; the audited repository maps them to these exact files:

| Conceptual Path (Request) | Audited Repository Path | Role & Current State |
| --- | --- | --- |
| `advisor/dropbox_parser.py` | `advisor/ingestors/dropbox_parser.py` | Currently text-only `x_oembed` / `r.jina.ai` & YouTube ingestion. Needs X media URL extraction, image SSRF/size guard, multimodal prompt + `UNPRICED_CHART` three-way handling. |
| `advisor/signal_extractor.py` | `advisor/ingestors/signal_extractor.py` | Currently runs LLM first with regex fallback. Needs deterministic explicit-level pre-parser (`k`/`K`, commas, `ep`/`sl`/`tp`, `Shorting`/`Longing`, explicit `SL` without `EP` binding). |
| `advisor/grader.py` & `advisor/validator.py` | `advisor/grader.py` | No `validator.py` exists; all grading & validation gates (`G0`–`G7`) live in `advisor/grader.py`. Needs `INVALID_STOP_SIDE` before G4, explicit SL handling, and dynamic `2.0 * active_risk_pct` heat cap. |
| — | `advisor/llm_client.py` | Stdlib `GeminiRESTClient` with daily quota guard and XML `<untrusted_content>` fencing. Note: `google-genai` SDK is **not** installed (`pyproject.toml` has zero required dependencies). Needs multimodal image helper (`extract_json_with_images`). |
| — | `advisor/models.py` | Immutable dataclasses (`IntelItem`, `CoreStateSnapshot`, `CorePositionSnapshot`, `SymbolMarketSnapshot`). Needs additive optional fields with defaults for backward compatibility. |
| `advisor/storage.py` | `advisor/storage.py` | `AdvisorDB` + `ReadOnlyCoreReader`. Needs `load_enabled_playbooks` helper re-export and read-only enrichment of `active_risk_pct`, `h1_tier`, `legs_filled`, `funding_pnl`, `mark_price`. |
| `advisor/watchers/open_book_watcher.py` | `advisor/open_book_watcher.py` | Multi-playbook polling (`<account_key>:<symbol>:<direction>`, silent per-`account_key` seeding, `[Playbook Label]` prefix) already landed in commit `f553906`. Verify & preserve. |
| `advisor/ingestors/telegram_bot.py` | `advisor/ingestors/telegram_bot.py` | Supports `report`/`/report` interception before signal extractor, but currently relies on `brief_runner` without explicit `persist=False` contract, lacks `\n\n`-prioritized `split_telegram_text`, and lacks `UNPRICED_CHART` auto-grade skip + `/grade` hint reply. |
| `advisor/nyc_brief.py` | `advisor/brief_builder.py` + `advisor/scheduler.py` | Currently renders 5 sections including `5) ACTIVE DROP-BOX INTEL` and lacks `2. The Play` live 4H structural watch levels, `3. The Plan` execution rules, and `4. Current Entry` profit floor/funding/pyramid status. |
| — | `advisor/market_context.py` | Fetches 4H/1H klines, funding, OI, tickers. Needs `donchian24_high`, `donchian24_low`, `vah_7d`, `val_7d`, `poc_7d` derived from already-fetched 4H klines via read-only `engine.features.volume_profile.compute_profile` (zero extra network requests). |
| — | `advisor/config.py` | Reads `ADVISOR_ALLOWED_TELEGRAM_USER_ID`. Needs fallback alias support for `ADVISOR_OWNER_CHAT_ID`. |

---

## 3. Detailed Contracts & Schemas

### Part A — Vision Extraction, Deterministic `/grade` Parser & Risk Guards

#### A.1 Multimodal X Chart Image Extraction & Unlabeled-Line Guardrail (`advisor/ingestors/dropbox_parser.py`, `advisor/llm_client.py`, `advisor/models.py`)
1. **Media URL Extraction:**
   - When ingesting an X/Twitter URL (`x.com` / `twitter.com`), extract image URLs matching `https://pbs.twimg.com/media/...` or `https://ton.twimg.com/...` from the `x_oembed` JSON/HTML payload and/or `r.jina.ai` markdown response.
   - If `x_oembed` succeeds on tweet text but contains no direct `pbs.twimg.com`/`ton.twimg.com` URL while referencing a media shortlink (`pic.twitter.com/`, `pic.x.com/`, or `t.co/`), opportunistically query `r.jina.ai` to recover image URLs, degrading silently if `r.jina.ai` fails.
   - Deduplicate discovered image URLs while preserving order (cap to first 4 images per post).
2. **SSRF & Size Guard:**
   - Maintain a dedicated image allowlist: `ALLOWED_IMAGE_HOSTS = frozenset({"pbs.twimg.com", "ton.twimg.com"})`.
   - Enforce `https://` scheme, port `443` only, zero URL credentials, no direct IP hosts, global-only resolved DNS IPs, and a safe redirect handler whose target host must also belong to `ALLOWED_IMAGE_HOSTS`.
   - Fetch with `10s` timeout and read at most `5 * 1024 * 1024 + 1` bytes (`MAX_IMAGE_BYTES = 5 MB`); reject any payload exceeding `5 MB` before decoding or forwarding to the LLM.
   - Validate image MIME type / magic bytes (`image/png`, `image/jpeg`, `image/webp`, `image/gif`).
3. **Multimodal LLM Extraction & Anti-Hallucination Rule:**
   - When one or more valid chart images are fetched, pass both the tweet text (wrapped in `<untrusted_content>`) and image bytes (`inline_data` base64 + `mime_type` in `GeminiRESTClient.extract_json_with_images(...)`, or `google.genai.types.Part.from_bytes` when a `google-genai`-backed client is injected) with this mandatory verbatim rule in the system prompt:
     - *"Extract `entry_price`, `stop_loss`, and `take_profit` ONLY if exact numeric prices are explicitly written in the post text or clearly legible on the chart's price axis or position tool labels. If the chart only shows unlabeled lines, zones, or arrows without readable price numbers, set missing levels to `null`—NEVER estimate or interpolate prices visually from candlesticks."*
   - Expected JSON response schema extends existing intel fields (`ticker`, `bias`, `key_levels`, `timeframe`, `summary`, `ttl_hours`) with optional structured chart fields:
     - `has_chart_image` (bool), `has_legible_price_axis` (bool), `direction` (`"LONG" | "SHORT" | null`), `entry_price` (number | null), `stop_loss` (number | null), `take_profit` (number | null).
4. **Additive `IntelItem` Fields (`advisor/models.py`):**
   - Preserve all existing fields and defaults; append:
     - `chart_image_urls: tuple[str, ...] = ()`
     - `chart_status: Literal["NONE", "PRICED_CHART", "UNPRICED_CHART"] = "NONE"`
     - `extracted_direction: Direction | None = None`
     - `extracted_entry: float | None = None`
     - `extracted_stop_loss: float | None = None`
     - `extracted_take_profit: float | None = None`
5. **Three-Way Handling:**
   - **Case 1 — Text has explicit levels (`EP`, `SL`, `TP`):** Deterministic parser + text/vision fields populate `entry_price`, `stop_loss`, `take_profit`; auto-grade via `grader.py` and auto-open on `PASS`.
   - **Case 2 — Text omits `EP` (or `SL`/`TP`), image has legible price axis/labels (e.g., `45,883.0`):** Merge exact legible numbers read from the image with explicit text levels (text explicit levels always take precedence over vision values if both are present so text `SL: $48.8K, TP: $38.5K` + image `EP: 45883.0` resolves cleanly); set `chart_status = "PRICED_CHART"` and run `grader.py`.
   - **Case 3 — Image has unlabeled lines/zones/arrows only (no readable price numbers in text OR image):** Set `chart_status = "UNPRICED_CHART"`, save strictly as background `INTEL SAVED` in `advisor_intel_items`, **skip** `grader.py` and auto-open (zero signal/card rows created), and include the exact Telegram reply hint:
     - `"Chart has unlabeled lines (no price axis). Reply with /grade <SYMBOL> <LONG|SHORT> EP: <price> SL: <price> TP: <price> to grade."`
6. **Graceful Degradation:**
   - If image download fails (timeout, HTTP error, SSRF/size violation) or daily LLM quota is reached (`LLMQuotaExceededError`), degrade cleanly to text-only extraction without failing the Drop-Box ingestion.

#### A.2 Deterministic Explicit-Level Parser (`advisor/ingestors/signal_extractor.py`)
1. **Execution Precedence:**
   - Run deterministic explicit-level extraction **before** any heuristic or LLM fallback.
   - When `llm_client` is present and text contains explicit labeled prices (`EP`/`SL`/`TP`), deterministic explicit matches anchor those fields so an LLM response cannot drop `EP`, invent an omitted `EP`, or overwrite `stop_loss` with `take_profit`.
2. **Case-Insensitive Level & Direction Patterns:**
   - Direction: `\b(long(?:ing)?|short(?:ing)?|buy(?:ing)?|sell(?:ing)?)\b` -> maps `long`/`longing`/`buy`/`buying` to `LONG` and `short`/`shorting`/`sell`/`selling` to `SHORT`.
   - Entry range (`EP: 46000-46600`) and explicit single Entry:
     - `(?:ep|entry_price|entry(?:\s+points?)?(?:\s+at)?|enter|@)\s*[:=\s]\s*\$?([0-9][0-9.,]*k?)`
   - Stop-Loss:
     - `(?:sl|stop_loss|stoploss|stop\s+loss|stop)\s*[:=\s]\s*\$?([0-9][0-9.,]*k?)`
   - Take-Profit:
     - `(?:tp1?|take_profit|take\s+profit|target)\s*[:=\s]\s*\$?([0-9][0-9.,]*k?)`
3. **Numeric Normalization (`_to_pos_float`):**
   - Strip leading `$` and `,` separators (`46,600` -> `46600.0`).
   - Support trailing `k` / `K` suffix multiplier (`48.8K` -> `48800.0`, `38.5k` -> `38500.0`).
   - Reject non-finite, `<= 0`, or unparseable tokens (`None`).
4. **Omitted `EP` Binding:**
   - When `SL` (and optionally `TP`) is explicitly matched and `EP` is omitted (e.g., `"Shorting $BTC now. SL: $48.8K, TP: $38.5K"`), bind `stop_loss = 48800.0`, `take_profit = 38500.0`, and `entry_low = None, entry_high = None` so `grader.py` evaluates against live Binance mark price without ever overwriting `stop_loss` with `take_profit`.

#### A.3 Directional Stop-Side Guard & Dynamic H1 Heat Cap (`advisor/grader.py`)
1. **Directional Stop-Side Validation (`INVALID_STOP_SIDE`):**
   - Immediately before Gate G4 (`STOP_EXCEEDS_5X_LIQ_BUFFER`), validate explicit `parsed.stop_loss` against `entry_ref` (resolved explicit entry or live Binance mark):
     - If `direction == "SHORT"` and `stop_loss <= entry_ref`: reject immediately with reason code `INVALID_STOP_SIDE`.
     - If `direction == "LONG"` and `stop_loss >= entry_ref`: reject immediately with reason code `INVALID_STOP_SIDE`.
   - Emit `GateCheckResult(gate_id="G4_STOP_SIDE", passed=False, reason_code="INVALID_STOP_SIDE", ...)` and return `REJECT` cleanly without computing invalid leverage/liquidation bounds.
2. **Stop Distance & Leverage Sizing in Gate G4:**
   - When `parsed.stop_loss` is explicitly provided and passes stop-side validation, use exact stop distance `sl_dist = abs(parsed.stop_loss - entry_ref)` and `sl_pct = (sl_dist / entry_ref) * 100.0`, `initial_stop = float(parsed.stop_loss)`.
   - When `parsed.stop_loss` is `None`, retain canonical CTA Core stop distance `sl_dist = max(0.015 * entry_ref, 3.0 * atr14_abs)`.
   - Both paths feed into the existing `MAX_5X_SAFE_SL_PCT` (`13.72%`) check (`STOP_EXCEEDS_5X_LIQ_BUFFER`) and `compute_smart_isolated_leverage(...)`.
3. **Dynamic H1 Heat Cap & Risk Pct:**
   - Read `active_risk_pct` and `h1_tier` from `CoreStateSnapshot` (defaults: `active_risk_pct = 5.0`, `h1_tier = "NORMAL_5PCT"`).
   - Compute dynamic H1 heat cap: `max_heat = 2.0 * active_risk_pct` (`10.00%` when `NORMAL_5PCT` / `5.0%` risk; `5.00%` when `BRAKE_2_5PCT` / `2.5%` risk).
   - Apply `active_risk_pct` (instead of legacy `V32_CTA_CORE_PROFILE.risk_pct = 1.0%`) when computing `risk_pct_applied = active_risk_pct * funding_size_mult * macro_size_mult` and `risk_usdt`, removing all legacy `3.50%` (`0.035`) heat cap fallbacks.

---

### Part B — Side-by-Side Playbooks, 4-Section Brief & On-Demand `report` Command

#### B.4 Multi-Playbook Discovery & Open-Book Alerts (`advisor/storage.py`, `advisor/open_book_watcher.py`, `advisor/models.py`)
1. **`load_enabled_playbooks()` in `advisor/storage.py`:**
   - Export `load_enabled_playbooks(repo_root: Path | None = None, *, config_path: Path | None = None)` in `advisor/storage.py` delegating to `engine.strategy.playbooks.load_enabled_playbooks` so callers importing from either `advisor.storage` or `engine.strategy.playbooks` get identical validated `PlaybookConfig` records (`account_key`, `label`, `initial_equity`, `max_same_dir_heat_pct`, `max_concurrent` / slot limits) with fallback to `[{"account_key": "v3.5-cta-core-h1", "label": "Core H1 · $10k", "initial_equity": 10000.0}]` when `config/playbooks.yaml` is absent.
2. **Read-Only Core State Enrichment (`ReadOnlyCoreReader`):**
   - Preserve `?mode=ro` + `PRAGMA query_only = ON` on every SQLite connection.
   - Populate additive fields on `CoreStateSnapshot`: `active_risk_pct: float = 5.0`, `h1_tier: str = "NORMAL_5PCT"` (read from `paper_account_state` / `paper_state.json`, defaulting safely to `5.0` / `"NORMAL_5PCT"` if columns are absent on legacy fixtures).
   - Populate additive fields on `CorePositionSnapshot`: `legs_filled: int = 1`, `funding_pnl: float = 0.0`, `mark_price: float | None = None` (from `paper_positions` / `paper_state.json` + `paper_scan_*.json` diagnostics).
3. **Multi-Playbook `OpenBookWatcher`:**
   - Preserve per-`account_key` polling (`"<account_key>:<symbol>:<direction>"`), silent first-run seeding per `account_key`, and `[Playbook Label]` alert prefixes (`[Core H1 · $10k]`, `[CTA S2 · $500]`).
   - Keep `grader.py` and Drop-Box auto-open anchored strictly to `v3.5-cta-core-h1` + `advisor.sqlite`.

#### B.5 On-Demand `report` / `/report` Telegram Command (`advisor/ingestors/telegram_bot.py`, `advisor/config.py`, `advisor/cli.py`)
1. **Owner Authorization Alias (`advisor/config.py`):**
   - Resolve `allowed_user_id` from `ADVISOR_ALLOWED_TELEGRAM_USER_ID` with fallback to `ADVISOR_OWNER_CHAT_ID`.
2. **Command Interception & `persist=False`:**
   - Restricted strictly to authorized owner (`from_id == allowed_user_id and chat_id == allowed_user_id`).
   - Intercept plain-text `report`, `/report`, `report <filter>`, `/report <filter>` (case-insensitive filter tokens such as `h1`, `500`, `s2`, `all`) **before** `signal_extractor.py` / `grader.py`.
   - Invoke `brief_builder` with `persist=False` (and never call `db.record_brief(...)`) so on-demand `report` queries never mark the scheduled `19:15 ICT` `advisor_briefs` row as sent/dry-run.
3. **Clean `\n\n` Splitting:**
   - Update `split_telegram_text(text, max_len=3900)` (always strictly `< 4096`) to prefer splitting on `\n\n` paragraph boundaries first, falling back to `\n` and then hard-splitting only if a single block exceeds `max_len`.

#### B.6 4-Section Brief Output (`advisor/brief_builder.py`, `advisor/market_context.py`)
1. **Structural Levels from Live 4H Bars (`advisor/market_context.py`):**
   - Extend `SymbolMarketSnapshot` with optional structural fields (defaulting to `None` so existing unit test fixtures stay valid):
     - `donchian24_high: float | None = None` (24-bar 4H Donchian high excluding/across latest closed window)
     - `donchian24_low: float | None = None` (24-bar 4H Donchian low)
     - `vah_7d: float | None = None` (7-day = 42 × 4H bars Value Area High via read-only `engine.features.volume_profile.compute_profile`)
     - `val_7d: float | None = None` (7-day Value Area Low)
     - `poc_7d: float | None = None` (7-day Point of Control)
   - Computed solely from the already-fetched 4H klines inside `get_symbol_context()` — zero hardcoded prices and zero additional HTTP requests.
2. **Exact 4-Section Brief Layout (`advisor/brief_builder.py`):**
   - Remove `5) ACTIVE DROP-BOX INTEL` completely from both scheduled `19:15 ICT` briefs and on-demand `report` outputs.
   - Add explicit `persist: bool = False` awareness (handled cleanly via `PreNycBriefBuilder.build(..., persist=False)` / `run_brief_once` separation so `build()` remains side-effect-free while `run_brief_once(..., send=True)` persists `SENT`).
   - Render these exact 4 sections:
     1. **`1. Market Analysis`**:
        - Macro Gate status + next Tier-1 event countdown (`FOMC`/`CPI`/`NFP`/`PCE`/`BoJ`).
        - Core-6 (`BTC, ETH, SOL, BNB, XRP, LINK`) live price, 24h %, 4H/1H trend alignment, 1H RSI, `fr_z`, and 24h OI %.
        - Multi-exchange positioning (`Global OI`, `Perp-Spot Basis`, `Coinbase Premium`) and 24h signal `PASS` / `REJECT` counts (+ top reject reasons).
     2. **`2. The Play`**:
        - Primary directional bias derived dynamically from Core-6 4H trend alignment + perp-spot basis / Coinbase premium flow.
        - **Short & Long Entry Watch** for the top 2–3 setups computing structural levels strictly from live 4H bars (`EMA50`, `EMA150`, `Donchian24` high/low, 7d `VAH`/`VAL` — zero hardcoded prices):
          - **SHORT Entry Watch:** Fade resistance zone (`EMA50` / `VAH` / `Donchian24` high) and `4H` breakdown trigger (`Donchian24` low / `VAL` close).
          - **LONG Entry Watch:** Reversal reclaim level (`4H` close above `EMA50/150` & `Donchian24` high).
     3. **`3. The Plan`**:
        - Hands-off Chandelier `3*ATR14` trailing stop discipline.
        - Next `4H` bar-close window rules (`<= 15m` bar-close lag, `<= 65 bps` adverse quote drift guard).
        - Per-playbook capacity & dynamic risk/heat budget (`Core H1 · $10k` dynamic `2.0 * active_risk_pct` = `10.00%` in `NORMAL_5PCT` or `5.00%` in `BRAKE_2_5PCT`, `CTA S2 · $500` `4.50%`, etc., filtered when `playbook_filter` is given).
     4. **`4. Current Entry`**:
        - Active open positions grouped by `[Playbook Label]` (symbol, direction, leverage, `legs_filled` pyramid status `L1/L3` or `L1/L2`, qty, notional, margin, avg entry price, current mark & uPnL + accrued funding, Chandelier `trail_stop`, and locked-in gross/net profit floor at `trail_stop`; or `Flat` per playbook if no positions are open).

---

## 4. UI States Note

`web/` is explicitly frozen by the Hard Guardrails (`N/A — no web/ UI changes`). Operational Telegram Bot response states cover:
1. **Priced Actionable Signal:** `INTEL SAVED` + `PASS | MANUAL EXECUTION CARD` (or `REJECT` summary) + Advisor `[ADVISOR] OPEN BOOK | OPENED`.
2. **Unpriced Chart (`UNPRICED_CHART`):** `INTEL SAVED` + explicit `/grade` command hint; zero card/position writes.
3. **Degraded / Partial Data:** Text-only fallback if X image download or LLM quota fails; per-symbol `unavailable` line in Brief Section 1 if a single Binance symbol errors.
4. **Rate-Limited / Unauthorized:** Silent drop for unauthorized Telegram user IDs; explicit `Note: Auto-grade skipped (daily LLM cap reached).` when quota is hit.

---

## 5. Chaos & Failure Modes Table (`AGENTS.md` Section 4)

| Chaos Vector | Failure Mode | Guardrail & Recovery |
| --- | --- | --- |
| **1. Laptop Sleep & Network Drops** | Image CDN (`pbs.twimg.com`), `r.jina.ai`, or Binance REST times out or drops mid-poll. | `10s` image fetch timeout; failure degrades gracefully to text-only Drop-Box extraction; `MarketContextProvider` per-symbol errors render `unavailable` in Brief without aborting other symbols; daemon workers remain isolated under `supervise_async_task` backoff. |
| **2. Stale Data & Fail-Closed Execution** | Unlabeled chart lines tempt LLM price guessing; inverted SL (`SL <= entry` on `SHORT`); oversized/non-image HTTP payload; missing live mark during auto-book. | Mandatory anti-hallucination prompt + `UNPRICED_CHART` skip + `/grade` hint; `INVALID_STOP_SIDE` immediate reject before G4; `ALLOWED_IMAGE_HOSTS` + `<= 5 MB` + magic-byte check fails closed before LLM; `get_live_mark_price` returning `None` skips auto-book safely. |
| **3. Double-Clicks & Concurrency** | Repeated `/report` commands corrupt `19:15 ICT` `advisor_briefs` state; duplicate webhook/update replay double-books or double-alerts. | On-demand `report` passes `persist=False` and never writes `advisor_briefs`; `AdvisorDB` uses `BEGIN IMMEDIATE` + unique `(source_chat_id, source_message_id)` / `card_id`; `OpenBookWatcher` uses `update_kv_atomic` + silent per-`account_key` seeding. |
| **4. Config & Process Hygiene** | Worktree runs against missing/alternate `config/playbooks.yaml` or `ADVISOR_OWNER_CHAT_ID`; `ReadOnlyCoreReader` attempts writes to `state.sqlite`. | `load_enabled_playbooks` falls back cleanly to `[v3.5-cta-core-h1]`; `ReadOnlyCoreReader` enforces `?mode=ro` + `PRAGMA query_only = ON`; `ADVISOR_OWNER_CHAT_ID` alias supported; single-instance `advisor_daemon_lock` preserved. |
| **5. Zero Silent Failures** | Quota exhaustion, invalid stop side, oversized image, or missing playbook filter match silently drops user feedback. | Every failure emits an explicit Telegram reply or brief line (`UNPRICED_CHART` `/grade` hint, `INVALID_STOP_SIDE`, `daily LLM cap reached`, `No enabled playbook matched`). |

---

## 6. Commands, Testing Strategy & Boundaries

### Executable Verification Commands
- Focused Advisor tests: `python -m unittest discover -s tests -p "test_advisor_*.py" -v`
- Multi-playbook & full repository suite: `python -m unittest discover -s tests -v`
- Live brief dry-run inspection: `python -m advisor.cli brief --dry-run`
- Frozen boundary check: `git diff main -- engine/ config/ web/` (must produce empty output)

### Testing Strategy (`test-driven-development`)
- Write failing unit tests first (RED -> GREEN -> REFACTOR) in `tests/test_advisor_dropbox.py`, `tests/test_advisor_signal_extractor.py`, `tests/test_advisor_grader.py`, `tests/test_advisor_brief.py`, and `tests/test_multi_playbook.py` using fake/mocked HTTP, LLM, Binance market, and temporary SQLite fixtures (zero live network or LLM calls in tests).
- Preserve all AST & hash guardrail assertions in `tests/test_advisor_guardrails.py`.

### Boundaries
- **Always:** Work strictly inside `../btc-perp-advisor-patch` on `feat/advisor-vision-and-report`; run full `unittest` suite before completion; validate all untrusted URLs/images against SSRF rules.
- **Ask First:** Adding any external Python package dependency; changing `advisor.sqlite` schema if needed (currently additive dataclass/JSON changes suffice without schema migration).
- **Never:** Modify `engine/`, `config/`, `web/`, `data/paper_state.json`, or write to `data/state.sqlite`; commit `.env`, `*.sqlite*`, `*.session`, or `*.patch`.

---

## 7. Success Criteria & Out of Scope

### Success Criteria
1. X chart image with legible `45,883.0` price axis + `SL: $48.8K, TP: $38.5K` extracts `EP=45883.0, SL=48800.0, TP=38500.0` and passes Gate G4 (`SL% = 6.36%`).
2. X chart image with unlabeled lines only saves `INTEL SAVED` (`UNPRICED_CHART`), skips grading/auto-open, and replies with the `/grade` hint.
3. `/grade BTCUSDT SHORT EP: 46600, SL: 48800, TP: 38500`, `/grade BTCUSDT SHORT entry=46600 sl=48800 tp=38500`, and `"Shorting $BTC now. SL: $48.8K, TP: $38.5K"` (at `$46,600` live mark) all extract exact levels (`SL% = 4.72%`) and return `PASS`.
4. Inverted stop (`SHORT` with `sl=38500` at `entry=46600`) rejects immediately with `INVALID_STOP_SIDE`.
5. H1 dynamic heat cap renders and enforces `10.00%` in `NORMAL_5PCT` and `5.00%` in `BRAKE_2_5PCT`.
6. Multi-playbook `OpenBookWatcher` alerts (`[Core H1 · $10k]` vs `[CTA S2 · $500]`) and on-demand `report` / `/report` / `report 500` commands (`persist=False`, `> 4,096`-char `\n\n` splitting, 4-section brief without `ACTIVE DROP-BOX INTEL`) pass all unit tests and `brief --dry-run`.
7. `git diff main -- engine/ config/ web/` is completely empty and all tests pass with 0 errors.

### Out of Scope (Deferred)
- YouTube frame/chart OCR beyond existing `gemini_multimodal_url` video support.
- Automated chart drawing or Playwright/browser screenshot rendering for Telegram briefs.
- Modifying `web/` UI components or `engine/` playbook strategies.

---

## 8. Assumptions & Open Questions (For Human Confirmation)

1. **Multimodal Transport (`GeminiRESTClient` vs `google-genai` SDK):** `google-genai` is not installed in this Python runtime (`pyproject.toml` has `dependencies = []`). **Assumption:** implement X chart vision in `GeminiRESTClient.extract_json_with_images(...)` via Gemini REST `inline_data` base64 parts, while also accepting `google.genai.types.Part.from_bytes` objects cleanly if `google-genai` is installed/injected in tests or runtime.
2. **Explicit Caller `stop_loss` Distance in Gate G4:** Currently `advisor/grader.py` ignores `parsed.stop_loss` distance in Gate G4 and always enforces `max(1.5%, 3*ATR14)`. However, Part C specifies `EP=46600, SL=48800` -> `SL% = 4.72%` and `EP=45883, SL=48800` -> `SL% = 6.36%`. **Assumption:** when `parsed.stop_loss` is explicitly provided and passes `INVALID_STOP_SIDE`, use the explicit stop distance `abs(parsed.stop_loss - entry_ref)` directly in Gate G4 (falling back to `max(1.5%, 3*ATR14)` when `stop_loss` is omitted), and update any legacy test expecting `3*ATR14` to override an explicit `stop_loss`.
3. **`INVALID_STOP_SIDE` & Dynamic H1 Heat Cap in Existing `test_advisor_grader.py`:** **Assumption:** replace `INVALID_SL_GEOMETRY` with `INVALID_STOP_SIDE` in `advisor/grader.py`, remove the legacy `3.50%` (`v3.2-cta-core`) heat-cap fallback in favor of dynamic H1 `2.0 * active_risk_pct` (`10.00%` / `5.00%`), and update the corresponding assertions in `tests/test_advisor_grader.py`.
4. **Section 5 Removal in Existing `test_advisor_brief.py`:** **Assumption:** update `tests/test_advisor_brief.py` (which currently asserts active Drop-Box intel appears in Section 5) to assert `ACTIVE DROP-BOX INTEL` is absent while asserting all 4 new brief sections (`1. Market Analysis`, `2. The Play`, `3. The Plan`, `4. Current Entry`).
