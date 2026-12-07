# Specification: Combined Text + Screenshot Multimodal Signal Extraction

**Branch:** `feat/tg-screenshot-vision` (Worktree: `../btc-perp-tg-vision`)  
**Base:** `main` (`e676b2d`, tag `v3.5-advisor-vision-report`)  
**Status:** APPROVED — In Implementation (`AGENTS.md` Stage 1 `/spec` approved)  
**Constitution:** `AGENTS.md` (`spec-driven-development`, `test-driven-development`, Chaos Engineering Guardrails)

---

## 1. Objective & Delta vs `v3.5-advisor-vision-report`

### Already Shipped on `main` (`e676b2d`)
- X (`x.com` / `twitter.com`) chart image extraction from `pbs.twimg.com/media/...` & `ton.twimg.com/...` with SSRF allowlist, `10s` timeout, `<= 5 MB` payload cap, magic-byte validation, and `UNPRICED_CHART` three-way handling (`advisor/ingestors/dropbox_parser.py`).
- Deterministic explicit `/grade` parser (`EP`/`SL`/`TP`, `:`, `=`, spaces, commas, `k`/`K` suffix scaling, `@handle` and `%`/`R` guards) (`advisor/ingestors/signal_extractor.py`).
- Directional stop-side guard (`INVALID_STOP_SIDE`) immediately before Gate G4 (`STOP_EXCEEDS_5X_LIQ_BUFFER`) (`advisor/grader.py`).

### New Scope in `feat/tg-screenshot-vision`
Extend Track 3 Advisor ingestion so **both** Telegram signal groups (Telethon read-only listener) and private Drop-Box DMs (`DropBoxBotService`) perform **combined text + screenshot extraction**:
1. **Shared Multimodal Signal Extractor (`advisor/ingestors/signal_extractor.py`):**
   - Provide `extract_signal_from_text_and_image(text, image_bytes, mime_type, ...)` supporting Binance Futures position screenshots (`Symbol`, `Long/Short`, `Entry Price`, `Mark Price`, `Isolated Xx`, `Est. Liq. Price`) and TradingView chart screenshots with legible price axis/labels.
   - Handle `@ CMP` / omitted primary entry captions (e.g., `"Long $BTC @ CMP\n2nd EP - 45600\n3rd EP - 44500"`) by binding `entry_price` from the screenshot (`46,880.6`) while preserving secondary entries (`45600`, `44500`) in `dca_levels` / `notes` instead of overwriting the primary entry.
   - Enforce strict anti-hallucination (`has_legible_price_axis` + explicit number check) so unlabeled-line screenshots return `null` levels (`image_unpriced=True` / `INTEL_ONLY`) and never auto-open.
2. **Telethon Group Listener Photo Ingestion (`advisor/ingestors/telethon_listener.py`):**
   - When a monitored group message carries `message.photo` (and text or photo passes basic crypto/trading pre-filter), download the photo in memory (`await message.download_media(file=bytes)`, capped at `<= 5 MB`, strictly read-only) and pass `(caption_text, image_bytes, "image/jpeg")` into the multimodal extractor before `grade_signal`.
3. **Drop-Box Bot Photo Ingestion (`advisor/ingestors/telegram_bot.py` & `advisor/ingestors/dropbox_parser.py`):**
   - Support forwarded or uploaded Telegram photos with captions (`message.photo`) in the private Drop-Box chat via `TelegramBotClient.download_file_bytes(file_id)` (`getFile` + `https://api.telegram.org/file/bot<token>/<file_path>`, `10s` timeout, `<= 5 MB`, magic-byte check, token redaction), alongside existing X (`x.com` / `twitter.com`) `pbs.twimg.com/media/...` chart extraction.
   - Unlabeled chart screenshots save strictly as `INTEL_ONLY` (`advisor_intel_items`) with a `/grade` hint and zero auto-open.
4. **Combined Out-of-Scope + Stop-Side Reporting (`advisor/grader.py`):**
   - When a non-Core-6 symbol (e.g., `"Long woo\nStops 0.0767"` + screenshot `Entry Price 0.00850`) fails Gate G1 (`UNIVERSE_OUT_OF_SCOPE`) and also carries an explicit entry + inverted stop, record `INVALID_STOP_SIDE` alongside `UNIVERSE_OUT_OF_SCOPE` so caption stop typos are always surfaced cleanly.

### Non-Negotiable Frozen Boundaries
- **NEVER** modify `engine/`, `config/default.json`, `config/playbooks.yaml`, `web/`, `data/paper_state.json`, or write to `data/state.sqlite`.
- Keep `ReadOnlyCoreReader` strictly `?mode=ro` + `PRAGMA query_only = ON`.
- Keep `Telethon` strictly read-only (`events.NewMessage` + `download_media` only; zero write RPCs).

---

## 2. Audited Module Map

| Repository Path | Role & Planned Delta |
| --- | --- |
| `advisor/models.py` | Add optional `dca_levels: tuple[float, ...] = ()` and `image_unpriced: bool = False` fields on `ParsedSignal`. |
| `advisor/ingestors/signal_extractor.py` | Add `extract_signal_from_text_and_image(...)`, `_MULTIMODAL_SIGNAL_SYSTEM_PROMPT`, plural `stops?` support in `_SL_RE` / `_SETUP_CUE_RE`, DCA ordinal prefix guard (`2nd EP`, `3rd EP`) so DCA levels do not overwrite primary `@ CMP` entry, `entry_price` & `dca_levels` support in `validate_signal_payload()`, and `google.genai.types.Part.from_bytes` wrapping (with stdlib `(bytes, mime)` fallback for `GeminiRESTClient`). |
| `advisor/ingestors/dropbox_parser.py` | Reuse shared image MIME/magic-byte validation (`_detect_image_mime`, `MAX_IMAGE_BYTES`, `_build_image_parts_for_llm`) cleanly while preserving X URL SSRF allowlist (`pbs.twimg.com/media/`, `ton.twimg.com/`) and `UNPRICED_CHART` handling. |
| `advisor/ingestors/telethon_listener.py` | Extend `TelethonSignalProcessor.process_message(..., image_bytes=None, mime_type=None)` and update `run_telethon_listener` to detect `message.photo`, pre-filter, download photo in memory (`<= 5 MB`), degrade to text-only on download failure, and log `INTEL_ONLY` (`IGNORED`) silently when `image_unpriced=True`. |
| `advisor/ingestors/telegram_bot.py` | Add `TelegramBotClient.download_file_bytes(file_id)` (`getFile` + `/file/bot<token>/...`, `10s` timeout, `<= 5 MB`, magic-byte check, `<REDACTED>` error scrubbing). Update `DropBoxBotService.handle_update()` to ingest `message.photo` (largest resolution `photo[-1]`), route `image_unpriced` to `INTEL_ONLY` receipt + `/grade` hint (no grading/auto-open), and route actionable setups to `grade_signal` + auto-open. |
| `advisor/grader.py` | On `UNIVERSE_OUT_OF_SCOPE` in Gate G1, also check explicit stop-side validity (`INVALID_STOP_SIDE`) when `entry_low`/`entry_high` and `stop_loss` are both present so out-of-scope stop typos surface both codes cleanly. |

---

## 3. Detailed Contracts & Schemas

### 3.1 Multimodal Signal Extractor (`advisor/ingestors/signal_extractor.py`, `advisor/models.py`)
1. **Function Signature:**
   - `extract_signal_from_text_and_image(text: str, image_bytes: bytes | None = None, mime_type: str | None = None, *, llm_client: LLMClient | None = None, allow_deterministic_fallback: bool = True, reraise_quota_error: bool = False, prefer_deterministic: bool = False) -> ParsedSignal`
2. **Additive `ParsedSignal` Fields (`advisor/models.py`):**
   - `dca_levels: tuple[float, ...] = ()`
   - `image_unpriced: bool = False`
3. **Multimodal Prompt & Schema (`_MULTIMODAL_SIGNAL_SYSTEM_PROMPT`):**
   - Instructs Gemini to read **both** the caption/text and attached screenshot (supporting Binance Futures position cards showing `Symbol`, `Long/Short`, `Entry Price`, `Mark Price`, `Isolated Xx`, `Est. Liq. Price`, and TradingView charts with price axis/tool labels).
   - When caption specifies `@ CMP` or omits the primary entry price while listing DCA entries (`"2nd EP - 45600"`, `"3rd EP - 44500"`), bind `entry_price` (and `entry_low`/`entry_high`) from `Entry Price` in the screenshot and return additional DCA entries in `dca_levels` (array of positive numbers) / `notes`.
   - **Mandatory Anti-Hallucination Rule:** Extract `entry_price`, `stop_loss`, and `take_profit` ONLY from explicit numbers in the text or clearly legible price fields/axes in the image. Set `has_legible_price_axis: false` and missing levels to `null` if an image shows only unlabeled lines without readable price numbers—never guess pixel coordinates.
4. **Deterministic Regex & Payload Validation Enhancements:**
   - Broaden `_SL_RE` and `_SETUP_CUE_RE` to match plural `stops?` (`"Stops 0.0767"`).
   - Guard `_ENTRY_SINGLE_RE` / `_ENTRY_RANGE_RE` against ordinal DCA prefixes (`(?<!\b2nd\s)(?<!\b3rd\s)(?<!\b4th\s)(?<!\bdca\s)`) and collect DCA levels (`2nd EP - 45600`, `3rd EP - 44500`) into `dca_levels` so `"Long $BTC @ CMP\n2nd EP - 45600"` never binds `45600` as the primary entry in deterministic fallback.
   - In `validate_signal_payload(raw)`:
     - Accept either `entry_price` or `entry_low`/`entry_high` from LLM JSON (when `entry_low`/`entry_high` are absent and `entry_price` is positive, set `entry_low = entry_high = entry_price`).
     - Enforce `has_legible_price_axis` when an image was supplied: if `has_legible_price_axis is False`, discard any LLM-emitted `entry_low`/`entry_high`/`stop_loss`/`take_profit` that do not explicitly appear in the caption text, and set `image_unpriced = True` if no concrete price levels exist in text either (`is_trade_signal = False`).
     - Parse `dca_levels` into a `tuple[float, ...]` of finite positive floats.
5. **Fallback & Quota Resilience:**
   - If `image_bytes` is `None`/empty, invalid magic bytes, `> 5 MB`, or `llm_client` lacks `extract_json_with_images`, degrade cleanly to text-only `extract_trade_signal(...)`.
   - If `LLMQuotaExceededError` is raised: re-raise when `reraise_quota_error=True`; otherwise fall back to deterministic text parsing if `allow_deterministic_fallback=True`, or fail closed (`is_trade_signal=False`).

### 3.2 Telethon Group Photo Ingestion (`advisor/ingestors/telethon_listener.py`)
1. **Prefilter & Memory-Bounded Download:**
   - In `run_telethon_listener`: accept messages that have non-empty `text` OR `message.photo`.
   - Before downloading any media, verify `watch_chats` match AND check basic crypto/trading pre-filter (`passes_signal_prefilter(text)` when text is non-empty, or allow empty/short-caption photos only when a ticker/trade cue or photo is present from a watched signal group — wait: if caption is pure non-crypto chatter like `"Good morning traders!"` without photo, prefilter drops it; if `has_photo` is True on a watched signal chat and caption either passes prefilter or is short/empty caption on a chart/screenshot, download in memory).
   - Download via `await event.message.download_media(file=bytes)` (or `client.download_media(event.message, file=bytes)`), enforcing `<= 5 MB` (`MAX_IMAGE_BYTES`) and `_detect_image_mime(data)` (defaulting to `"image/jpeg"` / detected PNG/JPEG/WEBP). On download exception or oversized payload, log `[advisor.listen] photo download degraded (...)` and continue with `image_bytes=None`.
2. **Processor Pipeline (`TelethonSignalProcessor.process_message`):**
   - Accept optional `image_bytes: bytes | None = None` and `mime_type: str | None = None`.
   - Skip `passes_signal_prefilter` drop ONLY when `image_bytes` is present AND (`passes_signal_prefilter(text)` or not `text.strip()` or `_TICKER_HINT_RE.search(text)` or `_SETUP_CUE_RE.search(text)`). Pure chatter with no photo still drops at `0` LLM calls.
   - When `image_bytes` is provided, call `extract_signal_from_text_and_image(text, image_bytes, mime_type, llm_client=self.llm_client)`.
   - If `parsed.image_unpriced` is True (unlabeled chart screenshot without prices), record `IGNORED` (`notes="INTEL_ONLY: unlabeled chart screenshot"`) silently with zero DM alerts.
   - Otherwise proceed to `grade_signal(...)`, persist to `advisor_signals`, and DM Manual Execution Card on `PASS` only (never auto-opening from Telethon groups).

### 3.3 Drop-Box Bot Photo Ingestion (`advisor/ingestors/telegram_bot.py`)
1. **`TelegramBotClient.download_file_bytes(file_id: str, *, max_bytes: int = MAX_IMAGE_BYTES, timeout: int = 10) -> tuple[bytes, str]`:**
   - Call Bot API `getFile` (`file_id`), validate `file_path` (must be relative, no `..` or scheme), download from `https://api.telegram.org/file/bot<token>/<file_path>` with `10s` timeout, read `max_bytes + 1` bytes, reject `> 5 MB`, validate magic bytes via `_detect_image_mime`, and scrub `self.bot_token` as `<REDACTED>` from any error strings.
2. **`DropBoxBotService.handle_update()` Photo Handling:**
   - Extract `photos = msg.get("photo")` (Telegram sends sorted sizes; pick `photos[-1]["file_id"]`).
   - Accept `msg` if `text` OR `photos` is present (after `_is_authorized(msg)` check).
   - If `photos` is present (and message is not `/start`, `/help`, `/status`, `/brief`, `report`, `/report`, or `/grade`, and contains no X/YouTube URL):
     - Download photo bytes via `self.bot_client.download_file_bytes(file_id)` (degrading gracefully to text-only if download fails).
     - Run `extract_signal_from_text_and_image(text, image_bytes, mime_type, llm_client=self.llm_client, reraise_quota_error=True)` (preserving clean `LLMQuotaExceededError` handling).
     - If `parsed.image_unpriced` is True (or no levels and unlabeled chart): save strictly as background `INTEL_ONLY` in `advisor_intel_items` (`source_type="NOTE"`, `parser_backend="telegram_photo_unpriced"`), skip grading & auto-open, and reply with `INTEL SAVED` (`INTEL_ONLY`) + `"Chart has unlabeled lines (no price axis). Reply with /grade <SYMBOL> <LONG|SHORT> EP: <price> SL: <price> TP: <price> to grade."`.
     - Otherwise grade via `grade_signal(...)`, record in `advisor_signals`, send `PASS | MANUAL EXECUTION CARD` (+ auto-open Leg 1) or `REJECT` summary.

### 3.4 Grader Stop-Side Reporting on Out-of-Scope Symbols (`advisor/grader.py`)
- In Gate G1 (`UNIVERSE_OUT_OF_SCOPE`), if `parsed.entry_low` (or `entry_high`) and `parsed.stop_loss` are both explicitly present and the stop direction is inverted (`LONG` with `stop_loss >= entry_ref`, or `SHORT` with `stop_loss <= entry_ref`), append Gate `G4_STOP_SIDE` (`INVALID_STOP_SIDE`) to `gates` and `reject_reasons` before returning `REJECT`. Core-6 symbols continue to evaluate G2/G3 first and reject immediately with `INVALID_STOP_SIDE` right before Gate G4.

---

## 4. UI States Note

`N/A — no web/ UI changes` (`web/` is untouched). Telegram response states cover:
1. **Actionable Screenshot + Caption:** `PASS | MANUAL EXECUTION CARD` (+ `[ADVISOR] OPEN BOOK | OPENED` in Drop-Box) or `REJECT` summary (`INVALID_STOP_SIDE` / `UNIVERSE_OUT_OF_SCOPE`).
2. **Unlabeled Screenshot (`INTEL_ONLY`):** `INTEL SAVED` (`INTEL_ONLY`) + `/grade` hint in Drop-Box; silent `IGNORED` (`INTEL_ONLY`) in Telethon groups.
3. **Degraded Download / Quota:** Logs `[advisor.listen]` / `[advisor.bot]` degradation notice and falls back cleanly to text-only extraction (or notifies owner on Drop-Box quota limit).
4. **Unauthorized Sender:** Silently dropped.

---

## 5. Chaos & Failure Modes Table (`AGENTS.md` Section 4)

| Chaos Vector | Failure Mode | Guardrail & Recovery |
| --- | --- | --- |
| **1. Laptop Sleep & Network Drops** | Telegram `getFile` / file CDN or Telethon `download_media` times out or disconnects mid-event. | `10s` HTTP timeout on Bot API file fetch; exception caught around photo download in both `run_telethon_listener` and `DropBoxBotService`, degrading cleanly to text-only extraction without crashing worker loops. |
| **2. Stale Data & Fail-Closed Execution** | Unlabeled chart screenshot triggers hallucinated levels; oversized (`> 5 MB`) or corrupt photo payload; caption typo (`Stops 0.0767` on `0.00850` entry). | `has_legible_price_axis` anti-hallucination check discards guessed levels (`INTEL_ONLY`, zero auto-open); `<= 5 MB` + magic-byte check fails closed before LLM; `INVALID_STOP_SIDE` catches inverted stops before Gate G4 (and on G1 out-of-scope typos). |
| **3. Double-Clicks & Concurrency** | Duplicate Telegram updates or group message replays re-download/re-book. | `TelethonSignalProcessor` checks `db.has_signal(cid, mid)` *before* rate-limit & extraction; `AdvisorDB` enforces unique `(source_chat_id, source_message_id)` and `BEGIN IMMEDIATE` locks. |
| **4. Config & Process Hygiene** | Bot token leaked in Telegram file download error traceback; Telethon performs accidental write RPC. | `TelegramBotClient._redact()` scrubs `bot_token` from all file-download error messages; `test_advisor_guardrails.py` AST check enforces zero Telethon write methods (`download_media` is strictly read-only). |
| **5. Zero Silent Failures** | Photo download failure, quota limit, or unlabeled chart silently drops user feedback in Drop-Box. | All degraded downloads log `[advisor.listen]` / `[advisor.bot]`; unlabeled Drop-Box charts reply with explicit `INTEL_ONLY` + `/grade` hint; quota limits emit explicit non-crashing note. |

---

## 6. Verification Commands, TDD Matrix & Boundaries

### Commands
- `python -m unittest discover -s tests -p "test_advisor_*.py" -v`
- `python -m unittest discover -s tests -v`
- `git diff main -- engine/ config/ web/` (must be empty)

### TDD Test Matrix
1. Caption `"Long $BTC @ CMP\n2nd EP - 45600\n3rd EP - 44500"` + mocked Binance Futures screenshot (`Entry Price 46,880.6`) -> `symbol="BTCUSDT"`, `direction="LONG"`, `entry_low=entry_high=46880.6`, `dca_levels=(45600.0, 44500.0)` (via `extract_signal_from_text_and_image`, Telethon listener, and Drop-Box `message.photo`).
2. Caption typo `"Long woo\nStops 0.0767"` + screenshot `Entry Price 0.00850` -> `entry_low=0.00850`, `stop_loss=0.0767`, and `grade_signal` rejects with `UNIVERSE_OUT_OF_SCOPE` + `INVALID_STOP_SIDE`.
3. Unlabeled-line chart screenshot without price numbers -> levels `None`, `image_unpriced=True`, Drop-Box saves `INTEL_ONLY` with zero signals/cards/open positions, Telethon logs `IGNORED` silently with zero DMs.
4. `/grade BTCUSDT SHORT EP: 46600, SL: 48800, TP: 38500` -> exact levels (`SL% = 4.72%`) and passes Gate G4.

### Boundaries
- **Always:** Work strictly in `../btc-perp-tg-vision` on `feat/tg-screenshot-vision`; run full `unittest` suite before completion.
- **Ask First:** Adding new external dependencies; modifying `advisor.sqlite` schema.
- **Never:** Modify `engine/`, `config/`, `web/`, `data/paper_state.json`, or write to `data/state.sqlite`.

---

## 7. Assumptions & Open Questions (For Human Confirmation)
1. **Zero New Pip Dependencies (`google-genai` vs stdlib REST):** `google-genai` is not installed in the current Python runtime (`pyproject.toml` has zero required dependencies). The spec wraps `(image_bytes, mime_type)` with `google.genai.types.Part.from_bytes` when `google-genai` is installed and seamlessly passes `(bytes, mime)` tuples to `GeminiRESTClient.extract_json_with_images` (`inline_data` base64 parts) otherwise. Confirm?
2. **Unlabeled Chart Persistence in Drop-Box vs Telethon:** For an unlabeled chart screenshot (`image_unpriced=True`), Drop-Box saves an `INTEL_ONLY` item in `advisor_intel_items` (`source_type="NOTE"`) and replies with the `/grade` hint (no auto-open), whereas Telethon group messages log `IGNORED` (`INTEL_ONLY`) silently with no DM spam. Confirm?
