# Spec: Track 3 — Read-Only Advisor & Signal Intelligence Sidecar — V1

> **Status:** `V1 (Approved)`  
> **Repository & Branch:** `btc-perp-aios` on `feat/advisor-sidecar` (branched from `main` @ `f6040d4`)  
> **Core Engine Dependency:** Strictly read-only against frozen `v3.2-cta-core` (`PAPER` mode)  
> **Core Integrity Anchor:** `code_hash = 0bd037775800279677a5b0de3ccdadde40f21f116e625d995246c147436ad346` · `config_hash = ab2ea7d6a936`

> [!CAUTION]
> **Frozen Core & Zero-Execution Guardrail**
> 1. `v3.2-cta-core` (`engine/`, `config/default.json`, `data/paper_state.json`, and `data/state.sqlite` execution tables) is **FROZEN** and running in `PAPER` mode.
> 2. The Advisor sidecar (`advisor/`) is **100% read-only** with respect to core engine state: it NEVER writes to `engine/`, `data/paper_state.json`, or `data/state.sqlite`, and NEVER places, modifies, or cancels live exchange orders.
> 3. Every `PASS` signal outputs a **Manual Execution Card** to Telegram DM so the trader executes discretionary manual orders with exact `v3.2-cta-core` risk geometry.

---

## 1. Surfaced Assumptions (Phase 1 Validation)

Before any Python code is written, the following architectural assumptions are surfaced for explicit sign-off:

1. **Isolated Database (`data/advisor.sqlite`) vs. Shared `data/state.sqlite`:** Advisor state lives in a separate SQLite database `data/advisor.sqlite` rather than adding `advisor_*` tables to `data/state.sqlite`. This guarantees zero SQLite WAL write-lock contention with the 4H `paper_loop.py` daemon and allows opening `data/state.sqlite` exclusively in URI read-only mode (`file:data/state.sqlite?mode=ro` + `PRAGMA query_only = ON`).
2. **Stdlib-First Python 3.12 Architecture:** Matching `btc-perp-aios` (`pyproject.toml`), core Advisor modules (HTTP REST, SQLite, grading, sizing, scheduling, Bot API polling, and `unittest` suite) use Python 3.12 stdlib with zero mandatory third-party packages. Only two optional dependencies are introduced under `[project.optional-dependencies] advisor`: `telethon>=1.36.0` (Slice B) and `youtube-transcript-api>=0.6.2` (Slice A).
3. **Default LLM Provider:** Uses Gemini REST API (`gemini-3.5-flash-lite` via `GEMINI_API_KEY`, capped at `ADVISOR_LLM_DAILY_CAP=60`) over stdlib `urllib.request` for structured JSON extraction and YouTube multimodal URL fallback, wrapped behind an abstract client interface in `advisor/llm_client.py` for future swappability.
4. **Single-Owner Private Bot:** The `@BotFather` Drop-Box & DM bot is strictly locked to a single Telegram numeric user ID (`ADVISOR_ALLOWED_TELEGRAM_USER_ID`). Messages from any other chat or user are dropped and logged.
5. **Pre-NYC Session Brief Schedule:** `19:15 ICT` (`Asia/Bangkok`, UTC+7) equals `12:15 UTC` (45 minutes before `20:00 ICT` / `13:00 UTC` pre-NY liquidity buildup and 75 minutes before `13:30 UTC` US cash market open).
6. **Funding Crowding Parity (`v3.2-cta-core` 1-for-1):** Uses `engine.features.strategies._funding_zscore` (`window=90` over 35d Binance funding history). Matching `v3.2-cta-core`, same-direction crowding (`LONG` with `fr_z >= +1.5` or `SHORT` with `fr_z <= -1.5`) applies a `0.5x` risk multiplier (`0.50%` base risk) and tags `CROWDED_FUNDING_0.5X` on the Manual Execution Card instead of rejecting; uncrowded and counter-crowding setups run at `1.0x`.

---

## 2. Objective & Capability Map

### 2.1 Objective
Provide the solo trader with a zero-execution, rules-enforced signal intelligence co-pilot while `v3.2-cta-core` soaks in `PAPER` mode:
- **Filter external noise** from Telegram signal groups against `v3.2-cta-core` hard rules (`Core-6`, 4H `EMA50/150`, `5x–20x` smart isolated leverage clamping, directional funding crowding `0.5x` throttle, Tier-1 macro blackout, and read-only portfolio slot/heat caps).
- **Eliminate sizing math errors** by emitting a deterministic **Manual Execution Card** on every `PASS` setup, sized to live paper equity (`equity_usdt`), `max(1.5%, 3*ATR14)` stop distance, smart isolated leverage, and 50/30/20 CTA pyramid legs.
- **Centralize macro/narrative context** via a `$0` private `@BotFather` Drop-Box bot that distills X/Twitter links and YouTube videos into expiring structured intel (`{ticker, bias, key_levels, timeframe, expires_at}`).
- **Deliver a single pre-market decision brief** at `19:15 ICT` (`12:15 UTC`) combining live Binance 4H/1H structure + funding/OI, read-only `v3.2-cta-core` desk state, and the past 24h of graded signals + active Drop-Box intel.

### 2.2 Capability Map

| Module id | Responsibility | Depends on |
|---|---|---|
| `advisor-core` | Env config, `data/advisor.sqlite` RW store, `ReadOnlyCoreReader` (`state.sqlite?mode=ro`), TTL-cached Binance 4H/1H/funding/OI context | `—` |
| `ruleset-grader` | Deterministic `v3.2-cta-core` grading (`PASS`/`REJECT`), `max(1.5%, 3*ATR14)` stop & `5x–20x` smart isolated sizing, Manual Execution Card formatter | `advisor-core` |
| `dropbox-bot` | Private `@BotFather` long-polling bot, X oEmbed/Jina & YouTube transcript/Gemini distiller, `/grade` command, outbound DM sender | `advisor-core`, `ruleset-grader` |
| `telethon-listener` | Strictly read-only `Telethon` `events.NewMessage(chats=[...])` group listener, regex pre-filter, LLM structured signal extractor, Manual Card dispatch | `advisor-core`, `ruleset-grader`, `dropbox-bot` |
| `pre-nyc-brief` | `19:15 ICT` (`12:15 UTC`) Pre-NYC Session Brief aggregator, Markdown chunk-safe renderer, idempotent `Asia/Bangkok` scheduler | `advisor-core`, `ruleset-grader`, `dropbox-bot` |

**Build Order:** `advisor-core` -> `ruleset-grader` -> `dropbox-bot` (Slice A) -> `telethon-listener` (Slice B) -> `pre-nyc-brief` (Slice C)

### 2.3 System Architecture

```mermaid
flowchart LR
    subgraph External["External Read-Only Feeds & Inputs"]
        TG_GRP["Telegram Signal Groups (Telethon RO)"]
        TG_USER["Private @BotFather Drop-Box (X / YouTube / /grade)"]
        BN_API["Binance Public Futures/Spot REST ($0)"]
        X_YT["X oEmbed / Jina Reader & YouTube Transcripts"]
    end

    subgraph FrozenCore["Frozen Core Engine (v3.2-cta-core — NEVER MODIFIED)"]
        ENG_FN["Pure Helpers: EMA50/150, ATR14, _funding_zscore, sizing, macro_guard"]
        CORE_DB["data/state.sqlite (Opened URI ?mode=ro) + paper_state.json + cache/*.json"]
    end

    subgraph Advisor["Advisor Sidecar (btc-perp-aios/advisor)"]
        MKT["market_context.py (TTL Cache)"]
        EXT["signal_extractor.py & dropbox_parser.py + llm_client.py"]
        GRD["grader.py + card_formatter.py"]
        STR["storage.py (AdvisorDB + ReadOnlyCoreReader)"]
        BRF["brief_builder.py + scheduler.py (19:15 ICT)"]
        BOT["telegram_bot.py (Single-User Allowlist DM)"]
    end

    subgraph AdvisorStore["Isolated Persistence"]
        ADV_DB["data/advisor.sqlite (WAL)"]
    end

    TG_GRP --> EXT
    TG_USER --> EXT
    X_YT --> EXT
    BN_API --> MKT
    ENG_FN --> MKT
    ENG_FN --> GRD
    CORE_DB -->|"RO URI + PRAGMA query_only"| STR
    MKT --> GRD
    EXT --> GRD
    EXT --> STR
    GRD --> STR
    GRD --> BOT
    STR --> BRF
    MKT --> BRF
    BRF --> BOT
    STR <--> ADV_DB
    BOT -->|"Manual Cards, Intel Receipts, 19:15 ICT Brief"| TG_USER
```

---

## 3. Tech Stack & Commands

- **Language & Runtime:** Python `>=3.11` (workspace verified on `Python 3.12.10`).
- **Core Dependencies:** Stdlib (`sqlite3`, `urllib.request`, `json`, `asyncio`, `zoneinfo`, `ast`, `unittest`).
- **Optional `[advisor]` Extras (`pyproject.toml`, added during Slice A/B):**
  - `youtube-transcript-api>=0.6.2` (Slice A — optional, graceful fallback to Gemini URL understanding)
  - `telethon>=1.36.0` (Slice B — read-only MTProto group listener)
- **Executable Verification & Runtime Commands:**
  - Core regression suite (must stay 100% green):
    ```powershell
    python -m unittest discover -s tests -p "test_*.py" -v
    ```
  - Advisor test suite:
    ```powershell
    python -m unittest discover -s tests -p "test_advisor_*.py" -v
    ```
  - Frozen core `code_hash` invariance check:
    ```powershell
    python -c "from pathlib import Path; from engine.learning.governance import compute_code_hash; print(compute_code_hash(Path('.')))"
    ```
  - Advisor CLI commands (Slices A–C):
    ```powershell
    python -m advisor.cli grade --text "BTCUSDT LONG entry 61000 sl 59500 tp 64500 lev 10x"
    python -m advisor.cli bot
    python -m advisor.cli listen
    python -m advisor.cli brief --dry-run
    python -m advisor.cli brief --send
    python -m advisor.cli status
    python -m advisor.cli daemon
    ```

---

## 4. Exact Directory Structure

```text
btc-perp-aios/
├── advisor/
│   ├── __init__.py
│   ├── config.py                       # Env loader, immutable AdvisorConfig, Core-6 constants
│   ├── models.py                       # Frozen dataclasses: ParsedSignal, GradeResult, ManualExecutionCard, IntelItem, BriefPayload
│   ├── storage.py                      # AdvisorDB (data/advisor.sqlite RW) + ReadOnlyCoreReader (data/state.sqlite?mode=ro)
│   ├── market_context.py               # TTL-cached Binance 4H/1H klines, EMA50/150, ATR14, funding z-score, OI, macro regime
│   ├── grader.py                       # Deterministic v3.2-cta-core ruleset grader (PASS/REJECT) + Manual Execution Card sizer
│   ├── card_formatter.py               # Telegram Markdown renderer for Manual Execution Cards & compact REJECT logs
│   ├── llm_client.py                   # Stdlib Gemini REST structured-JSON client + quota guard + prompt-injection wrapper
│   ├── brief_builder.py                # 19:15 ICT Pre-NYC Session Brief aggregator & renderer (<4096 char chunk-safe)
│   ├── scheduler.py                    # Asia/Bangkok 19:15 ICT scheduler with brief_date_ict idempotency
│   ├── cli.py                          # Unified CLI entrypoint (grade, bot, listen, brief, status, daemon)
│   └── ingestors/
│       ├── __init__.py
│       ├── dropbox_parser.py           # X/Twitter (oEmbed + Jina Reader) & YouTube (transcript-api + Gemini URL) distiller
│       ├── signal_extractor.py         # Cheap regex pre-filter + LLM structured JSON trade signal extractor
│       ├── telegram_bot.py             # @BotFather private long-polling bot + outbound DM sender (single-user allowlist)
│       └── telethon_listener.py        # Strictly read-only Telethon events.NewMessage(chats=[...]) listener
├── scripts/
│   └── run-advisor-sidecar.ps1         # Optional Windows launcher for Advisor sidecar (never modifies run-paper-daemon.ps1)
├── docs/
│   └── specs/
│       └── advisor-sidecar.md          # This specification
└── tests/
    ├── test_advisor_storage.py         # advisor.sqlite CRUD, idempotency, TTL expiration, RO core reader
    ├── test_advisor_grader.py          # All PASS/REJECT rules, stop formula, 5x-20x leverage, exact sizing & pyramid math
    ├── test_advisor_dropbox.py         # X oEmbed/Jina & YouTube transcript/Gemini fallback + URL SSRF guard
    ├── test_advisor_signal_extractor.py # Regex pre-filter, structured JSON validation, prompt-injection resilience
    ├── test_advisor_telethon_listener.py # Mocked Telethon events, dedup, per-chat rate limits, Card dispatch
    ├── test_advisor_brief.py           # Pre-NYC brief composition, 24h window, expired-intel filtering, once-per-day idempotency
    └── test_advisor_guardrails.py      # Static AST + runtime tests: zero engine/ writes, RO state.sqlite, zero Telethon writes, code_hash unchanged
```

---

## 5. Isolated SQLite Schema (`data/advisor.sqlite`) & Read-Only Core Contract

### 5.1 Isolation Rationale
- `data/advisor.sqlite` is completely isolated from `data/state.sqlite` (no shared tables, no shared write lock, already ignored by `.gitignore` via `data/`).
- `AdvisorDB` sets `PRAGMA journal_mode=WAL; PRAGMA busy_timeout=15000; PRAGMA foreign_keys=ON; PRAGMA synchronous=NORMAL;`.
- `ReadOnlyCoreReader` opens `data/state.sqlite` strictly via SQLite URI `file:<abs_posix_path>?mode=ro` (`uri=True`) and immediately executes `PRAGMA query_only = ON;`. Any accidental `INSERT`/`UPDATE`/`DELETE` raises `sqlite3.OperationalError: attempt to write a readonly database`.

### 5.2 DDL (`data/advisor.sqlite`)

```sql
CREATE TABLE IF NOT EXISTS advisor_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type TEXT NOT NULL CHECK (source_type IN ('TELETHON', 'DROPBOX', 'CLI')),
    source_chat_id TEXT NOT NULL,
    source_chat_name TEXT NOT NULL DEFAULT '',
    source_message_id TEXT NOT NULL,
    raw_text TEXT NOT NULL,
    parsed_json TEXT NOT NULL,
    symbol TEXT,
    direction TEXT CHECK (direction IN ('LONG', 'SHORT') OR direction IS NULL),
    grade TEXT NOT NULL CHECK (grade IN ('PASS', 'REJECT', 'IGNORED')),
    reject_reasons_json TEXT NOT NULL DEFAULT '[]',
    market_snapshot_json TEXT NOT NULL DEFAULT '{}',
    confidence REAL NOT NULL DEFAULT 0.0,
    created_at_utc TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL,
    UNIQUE (source_chat_id, source_message_id)
);

CREATE INDEX IF NOT EXISTS idx_advisor_signals_created
    ON advisor_signals (created_at_utc DESC);
CREATE INDEX IF NOT EXISTS idx_advisor_signals_grade_exp
    ON advisor_signals (grade, expires_at_utc);

CREATE TABLE IF NOT EXISTS advisor_manual_cards (
    card_id TEXT PRIMARY KEY,
    signal_id INTEGER NOT NULL REFERENCES advisor_signals(id) ON DELETE CASCADE,
    symbol TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
    entry_low REAL NOT NULL,
    entry_high REAL NOT NULL,
    entry_ref REAL NOT NULL,
    initial_stop REAL NOT NULL,
    sl_distance_pct REAL NOT NULL,
    atr14_pct REAL NOT NULL,
    suggested_leverage REAL NOT NULL,
    est_liq_price REAL NOT NULL,
    equity_snapshot_usdt REAL NOT NULL,
    risk_pct_applied REAL NOT NULL,
    macro_size_mult REAL NOT NULL,
    funding_size_mult REAL NOT NULL DEFAULT 1.0,
    warnings_json TEXT NOT NULL DEFAULT '[]',
    risk_usdt REAL NOT NULL,
    full_notional_usdt REAL NOT NULL,
    full_qty REAL NOT NULL,
    leg1_notional_usdt REAL NOT NULL,
    leg1_qty REAL NOT NULL,
    leg1_margin_usdt REAL NOT NULL,
    pyramid_legs_json TEXT NOT NULL,
    rendered_text TEXT NOT NULL,
    delivered_to_telegram INTEGER NOT NULL DEFAULT 0,
    telegram_message_id TEXT,
    delivered_at_utc TEXT,
    created_at_utc TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_advisor_cards_created
    ON advisor_manual_cards (created_at_utc DESC);

CREATE TABLE IF NOT EXISTS advisor_intel_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type TEXT NOT NULL CHECK (source_type IN ('X', 'YOUTUBE', 'NOTE')),
    source_chat_id TEXT NOT NULL,
    source_message_id TEXT NOT NULL,
    source_url TEXT NOT NULL,
    canonical_url_hash TEXT NOT NULL,
    ticker TEXT NOT NULL,
    bias TEXT NOT NULL CHECK (bias IN ('BULLISH', 'BEARISH', 'NEUTRAL', 'MIXED')),
    key_levels_json TEXT NOT NULL DEFAULT '[]',
    timeframe TEXT NOT NULL DEFAULT '4H',
    summary TEXT NOT NULL,
    parser_backend TEXT NOT NULL,
    raw_excerpt TEXT NOT NULL DEFAULT '',
    created_at_utc TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL,
    UNIQUE (source_chat_id, source_message_id)
);

CREATE INDEX IF NOT EXISTS idx_advisor_intel_active
    ON advisor_intel_items (expires_at_utc DESC, ticker);
CREATE INDEX IF NOT EXISTS idx_advisor_intel_url_hash
    ON advisor_intel_items (canonical_url_hash);

CREATE TABLE IF NOT EXISTS advisor_briefs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    brief_date_ict TEXT NOT NULL UNIQUE,
    scheduled_for_utc TEXT NOT NULL,
    sent_at_utc TEXT,
    status TEXT NOT NULL CHECK (status IN ('DRY_RUN', 'SENT', 'FAILED')),
    market_snapshot_json TEXT NOT NULL,
    engine_snapshot_json TEXT NOT NULL,
    included_signal_ids_json TEXT NOT NULL,
    included_intel_ids_json TEXT NOT NULL,
    rendered_text TEXT NOT NULL,
    telegram_message_id TEXT,
    error_text TEXT
);

CREATE TABLE IF NOT EXISTS advisor_kv_state (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);
```

### 5.3 Read-Only Core State Contract (`ReadOnlyCoreReader`)
1. **Primary Authority (`data/state.sqlite`):** Opened with `sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5.0)` + `PRAGMA query_only = ON;`. Reads:
   - `paper_account_state` (`account_key = 'default'`) -> `equity_usdt`, `strategy_version`, `week_counts_json`
   - `paper_positions` (`account_key = 'default'`) -> open symbols, directions, `entry`, `trail_stop`, `leverage`, `risk_usdt`, `margin_allocated_usdt`
   - `daily_risk_state` (latest UTC date) -> `locked`, `lock_reason`, `realized_pnl`, `consecutive_losses`
   - `paper_cycles` (latest row) -> `scanned_at_utc`, `macro_regime`, `cb_locked`, `errors_json`
2. **Fallback / Auxiliary Read-Only JSON Snapshots:**
   - `data/paper_state.json` (used only if `state.sqlite` is absent during offline tests)
   - `data/cache/paper_scan_latest.json` (live unrealized PnL, quote drift telemetry, blocking reasons)
   - `data/cache/positioning_state.json` (multi-exchange OI, OI-weighted funding, perp-spot basis, Coinbase premium)
   - `data/cache/macro_regime.json` (optional Layer-2 sentinel override consumed by `evaluate_macro_regime`)

---

## 6. Ruleset Grading Matrix (`PASS` vs `REJECT`) & Manual Execution Card

### 6.1 Deterministic Grading Matrix
Every signal is evaluated against `V32_CTA_CORE_PROFILE` (`engine/strategy/profiles.py`) in Python. **Evaluation Policy:** Once `G0` (is a trade signal) and `G1` (Core-6 universe) are checked, all remaining gates (`G2`–`G7`) are evaluated without short-circuiting so `reject_reasons_json` captures every failing condition for post-session review.

| Gate | Rule / Condition | Source of Truth / Reuse | `PASS` Condition | Failure Outcome & Code |
|---|---|---|---|---|
| **G0** | Signal Extraction & Confidence | `signal_extractor.py` | `is_trade_signal == True`, `confidence >= 0.65`, valid `ticker` & `direction` | `IGNORED` (logged only, no Telegram alert) |
| **G1** | Core-6 Universe | `V32_CTA_CORE_PROFILE.core_symbols` | Normalized symbol in `{BTCUSDT, ETHUSDT, SOLUSDT, BNBUSDT, XRPUSDT, LINKUSDT}` | `REJECT`: `UNIVERSE_OUT_OF_SCOPE` |
| **G2** | Entry Freshness & SL Geometry | Live Binance Perp mark/close | If explicit entry given: within `<= 5.0%` of live price; if explicit SL given: `SL < entry` (`LONG`) or `SL > entry` (`SHORT`) | `REJECT`: `STALE_OR_DISLOCATED_ENTRY` / `INVALID_SL_GEOMETRY` |
| **G3** | 4H Macro Trend Alignment | `engine.features.causal_smc.compute_ema_series` (`>= 165` closed 4H bars) | `LONG`: `EMA50 > EMA150`; `SHORT`: `EMA50 < EMA150` | `REJECT`: `COUNTER_TREND_4H_EMA` |
| **G4** | Leverage Bounds (`5x–20x`) & Isolated Liq Safety | `engine.strategy.sizing.compute_smart_isolated_leverage` + `compute_causal_atr_pct` | Canonical stop `sl_dist = max(0.015 * entry_ref, 3.0 * ATR14_4H)` satisfies `sl_pct < 13.72%` (`0.70 * (1/5 - 0.004)`). Caller leverage outside `[5.0, 20.0]` is ignored (`CALLER_LEVERAGE_IGNORED` warning); caller leverage in `[5.0, 20.0]` above `smart_lev` passes and clamps down to `smart_lev` (`LEVERAGE_CLAMPED` warning) | `REJECT`: `STOP_EXCEEDS_5X_LIQ_BUFFER` |
| **G5** | Funding Crowding Throttle (`v3.2-cta-core` 1-for-1) | `engine.features.strategies._funding_zscore` (35d history, `window=90`) | Always passes; if `(LONG and fr_z >= +1.5)` or `(SHORT and fr_z <= -1.5)`, applies `funding_size_mult = 0.5` (`0.50%` risk) and tags `CROWDED_FUNDING_0.5X` on the Manual Execution Card. Uncrowded and counter-crowding setups stay `1.0x` | `PASS` (`0.5x` throttle + `CROWDED_FUNDING_0.5X` tag when crowded; never rejects) |
| **G6** | Tier-1 Macro Blackout | `engine.strategy.macro_guard.evaluate_macro_regime` (`config/macro_calendar.json`) | `regime != 'HALT'` (`ALLOW` -> `1.0x`, `REDUCE` -> `0.5x` risk multiplier + caution tag) | `REJECT`: `MACRO_BLACKOUT_HALT` |
| **G7** | Core Engine Portfolio Risk Guard | `ReadOnlyCoreReader` (`state.sqlite?mode=ro`) | CB unlocked (`locked == 0`), symbol not already open, Core slots `< 3` (`< 4` for `BTCUSDT`/`ETHUSDT`), weekly non-priority Core entries `< 5`, and `cur_dir_heat + cand_heat <= 3.5%` | `REJECT`: `ENGINE_CIRCUIT_BREAKER_LOCKED` / `DUPLICATE_OPEN_POSITION` / `PORTFOLIO_SLOT_OR_WEEKLY_CAP` / `SAME_DIR_HEAT_CAP_EXCEEDED` |

> [!NOTE]
> **Ticker Normalization:** Signal inputs such as `$BTC`, `BTC/USDT`, `BTCUSDT.P`, or `SOL-PERP` normalize deterministically to `<BASE>USDT` before `G1`. Unknown aliases (e.g., `PEPE`, `DOGE`, `ZEC`, `AVAX`) normalize and fail `G1` (`UNIVERSE_OUT_OF_SCOPE`), enforcing the frozen `v3.2-cta-core` 6-coin perimeter.

### 6.2 Manual Execution Card Sizing Formulas
Matching `engine/execution/paper_loop.py` (lines 533–558) and `engine/strategy/sizing.py`:

- **Entry Reference (`entry_ref`):** Midpoint of extracted `[entry_low, entry_high]` if provided and within `G2` tolerance, else current Binance Perp mark/last price (`entry_zone = [mark * 0.999, mark * 1.001]`).
- **Initial Stop (`max(1.5%, 3*ATR14)`):**
  $$\text{sl\_dist} = \max\left(0.015 \times \text{entry\_ref},\; 3.0 \times \text{ATR14}_{4\text{H}}\right)$$
  $$\text{initial\_stop} = \begin{cases} \text{entry\_ref} - \text{sl\_dist} & \text{if LONG} \\ \text{entry\_ref} + \text{sl\_dist} & \text{if SHORT} \end{cases}$$
- **Suggested Isolated Leverage (`5x–20x`):**
  $$\text{smart\_lev},\; \text{est\_liq\_pct} = \text{compute\_smart\_isolated\_leverage}(\text{sl\_pct},\; 5.0,\; 20.0,\; 0.70,\; 0.004)$$
  Caller leverage resolution:
  - If `signal_lev` is omitted -> `suggested_leverage = smart_lev`.
  - If `signal_lev < 5.0` or `signal_lev > 20.0` -> ignore caller leverage, append `CALLER_LEVERAGE_IGNORED` warning, and use `suggested_leverage = smart_lev`.
  - If `5.0 <= signal_lev <= 20.0` and `signal_lev > smart_lev` -> `PASS`, clamp `suggested_leverage = smart_lev`, and append `LEVERAGE_CLAMPED` warning.
  - If `5.0 <= signal_lev <= smart_lev` -> `suggested_leverage = signal_lev`.
- **Exact Position Size for Current Paper Equity:**
  $$\text{funding\_size\_mult} = \begin{cases} 0.5 & \text{if } (\text{LONG} \land \text{fr\_z} \ge +1.5) \lor (\text{SHORT} \land \text{fr\_z} \le -1.5) \\ 1.0 & \text{otherwise} \end{cases}$$
  $$\text{risk\_usdt} = \text{equity\_usdt} \times \frac{1.0}{100} \times \text{funding\_size\_mult} \times \text{macro\_size\_mult}$$
  $$\text{full\_qty} = \min\left(\frac{\text{risk\_usdt}}{\text{sl\_dist} + \text{entry\_ref} \times (0.0010 + 2 \times 0.00015)},\; \frac{\text{equity\_usdt} \times \text{suggested\_leverage}}{\text{entry\_ref}}\right)$$
  - `full_notional_usdt = full_qty * entry_ref`
  - **CTA 50/30/20 Pyramid Legs:**
    - Leg 1 (Entry): `50%` of `full_qty` (`leg1_margin_usdt = (0.50 * full_notional_usdt) / suggested_leverage`)
    - Leg 2 (`+0.80 * sl_dist`): `30%` of `full_qty`
    - Leg 3 (`+1.60 * sl_dist`): `20%` of `full_qty`

### 6.3 Rendered Manual Execution Card (Telegram DM Format)

```text
PASS | MANUAL EXECUTION CARD [v3.2-cta-core]
--------------------------------------------
Symbol:        SOLUSDT (CORE)
Direction:     LONG (4H EMA50 74.12 > EMA150 71.85)
Entry Zone:    $73.00 - $73.20 (Ref: $73.10)
Initial Stop:  $69.81 (-4.50% | max(1.50%, 3*ATR14=4.50%))
Leverage:      14x ISOLATED (Est. Liq: $68.18 | -6.74%)

Position Size (Paper Equity: $10,000.00 | Risk: $100.00 / 1.00%):
- Full Size:   $2,163.84 notional | 29.601 SOL | Margin: $154.56
- Leg 1 (50%): $1,081.92 notional | 14.801 SOL @ Entry Zone ($77.28 margin)
- Leg 2 (30%):   $649.15 notional |  8.880 SOL @ $75.73 (+0.80R)
- Leg 3 (20%):   $432.77 notional |  5.920 SOL @ $78.36 (+1.60R)

Gates: Core-6 OK | 4H EMA OK | Lev 14x OK | fr_z +0.42 (1.0x) | Macro ALLOW (1.0x) | Heat 1.00%/3.50%
Warnings:      None (or e.g. CROWDED_FUNDING_0.5X, LEVERAGE_CLAMPED 18x->14x, CALLER_LEVERAGE_IGNORED)
Source: Group "Alpha Desk" (msg #4812) | Signal TP ref: $81.50 | Expires: 2026-12-02 15:25 UTC
Leg 1 risk: 0.50R | Max 3-leg initial-stop risk: 1.56R
ADVISORY ONLY — No order placed. Verify mark price & isolated margin mode before submitting.
```

---

## 7. Drop-Box Bot (`@BotFather`) & Pre-NYC Session Brief (`19:15 ICT`)

### 7.1 `$0` Private Drop-Box Bot (`advisor/ingestors/telegram_bot.py` & `dropbox_parser.py`)
- **Transport:** Telegram Bot API `getUpdates` long-polling (`timeout=30s`) + `sendMessage` over stdlib `urllib.request`.
- **Supported Commands & Inputs:**
  - `/start`, `/help` -> Concise command guide + current read-only status.
  - `/status` -> Paper equity, open positions, Core slots, CB status, today's Brief status, active intel count.
  - `/grade <signal text>` -> Runs `signal_extractor` + `grader`; replies with **Manual Execution Card** (`PASS`) or failing gate list (`REJECT`).
  - **X / Twitter URL (`x.com`, `twitter.com`):**
    1. Fetch `https://publish.x.com/oembed?url=<encoded_url>&omit_script=1&dnt=true` (`$0`, zero auth).
    2. If oEmbed fails or returns truncated content (`< 80` chars / thread link), fallback to `https://r.jina.ai/<url>` (`$0` Markdown proxy, capped at `8,000` chars).
    3. Pass sanitized text to `llm_client.py` -> structured `IntelItem`.
  - **YouTube URL (`youtube.com`, `youtu.be`):**
    1. Extract canonical `video_id`; attempt `youtube-transcript-api` transcript fetch (`$0`).
    2. If transcript unavailable or package not installed, fallback to Gemini multimodal URL understanding (`file_data` / `file_uri` on `gemini-3.5-flash-lite`).
    3. Distill into structured `IntelItem`: `{ticker, bias, key_levels, timeframe, summary, expires_at}`.
  - **Drop-Box URL Auto-Grading Flow (`X` & `YouTube`):**
    1. Distill and store the `IntelItem` in `advisor_intel_items` and send the `INTEL SAVED #id` receipt.
    2. Pass the distilled `summary` + `raw_excerpt` (with extracted `ticker`, `bias`, and `key_levels`) into `signal_extractor.py`.
    3. If `is_trade_signal == True` and `confidence >= 0.65`:
       - Grade the setup via `grader.py` (`G1`–`G7`) with `source_type="DROPBOX"` and persist to `advisor_signals`.
       - If **`PASS`**: persist an `advisor_manual_cards` row (`delivered_to_telegram = 1`) and immediately send the rendered **Manual Execution Card** DM right after `INTEL SAVED`.
       - If **`REJECT`**: immediately send a concise `REJECT` verdict with failing gate codes right after `INTEL SAVED`.
    4. If `is_trade_signal == False` or `confidence < 0.65`: store as Intel only and create zero `advisor_signals` / `advisor_manual_cards` rows.
    5. **Fail-safe quota guard:** If `ADVISOR_LLM_DAILY_CAP` is reached during secondary extraction, keep `INTEL SAVED #id` intact and append a brief note rather than failing Drop-Box ingestion.
  - **Plain Text Note (no URL):** If `signal_extractor` classifies as a trade setup (`confidence >= 0.65`), grade it as `DROPBOX` signal; otherwise ignore or store with explicit `/note` tag.

### 7.2 Pre-NYC Session Brief (`19:15 ICT` / `12:15 UTC`)
Triggered daily at `19:15:00 Asia/Bangkok` (`12:15:00 UTC`) with catch-up window (`19:15–19:45 ICT`) guarded by `UNIQUE(brief_date_ict)` in `advisor_briefs`. Rendered in 5 scannable sections (auto-split cleanly on newline boundaries if `> 3900` chars):

1. **Header & Tier-1 Macro Gate:** ICT + UTC timestamp, `evaluate_macro_regime` status (`ALLOW` / `REDUCE 0.5x` / `HALT`), and next Tier-1 event (`name`, `hours_until`).
2. **Core Engine (`v3.2-cta-core`) Paper Desk Snapshot (RO):** Paper Equity (`$10,000.00`), Open Positions (`symbol`, `direction`, `entry`, `trail_stop`, `leverage`, live unrealized PnL), Core Slots (`open/3`, burst `+1` majors), Same-Dir Heat (`X.XX% / 3.50%`), Circuit Breaker status.
3. **Core-6 Market Structure (4H + 1H + Funding/OI):** Live snapshot per `BTC, ETH, SOL, BNB, XRP, LINK`: Live Price + 24h %, 4H `EMA50/150` trend, 1H `EMA20/50` + RSI/momentum state, `fr_z`, Binance 24h OI delta %, plus multi-exchange OI/basis/Coinbase premium from `data/cache/positioning_state.json`.
4. **Graded Telegram Signals (Last 24h):** Count of `PASS` / `REJECT` / `IGNORED`; details of every active non-expired `PASS` card (symbol, dir, entry ref, initial stop, suggested lev) + top `REJECT` reasons.
5. **Active X / YouTube Intel (Non-Expired):** All `advisor_intel_items` where `expires_at_utc > now_utc`, grouped by ticker (`ticker | bias | key_levels | timeframe | expires in Xh | source`).

---

## 8. Security, Rate-Limit & Context-Expiration Guardrails

### 8.1 Environment Variables (`.env` / `.env.example`)
> Zero Binance API keys (`BINANCE_API_KEY`, `BINANCE_API_SECRET`) and zero exchange order flags are permitted in `advisor/`.

| Variable | Purpose | Required | Default | Sensitivity |
|---|---|---|---|---|
| `ADVISOR_BOT_TOKEN` | `@BotFather` token for private Drop-Box & DM delivery | Slice A (`bot`/`brief --send`) | `""` | Secret |
| `ADVISOR_ALLOWED_TELEGRAM_USER_ID` | Numeric Telegram user ID allowlist (single owner) | Slice A (`bot`/`brief --send`) | `""` | Config |
| `GEMINI_API_KEY` | Gemini API key for JSON extraction & YouTube URL understanding | Slice A (LLM calls) | `""` | Secret |
| `ADVISOR_LLM_MODEL` | Gemini model ID | Optional | `gemini-3.5-flash-lite` | Config |
| `ADVISOR_TELETHON_API_ID` | Telegram MTProto API ID (from my.telegram.org) | Slice B (`listen`) | `""` | Secret |
| `ADVISOR_TELETHON_API_HASH` | Telegram MTProto API Hash | Slice B (`listen`) | `""` | Secret |
| `ADVISOR_TELETHON_SESSION` | Path to local Telethon session file | Slice B (`listen`) | `data/advisor_telethon.session` | Secret file |
| `ADVISOR_WATCH_CHAT_IDS` | Comma-separated Telegram group/channel IDs or usernames | Slice B (`listen`) | `""` | Config |
| `ADVISOR_DB_PATH` | Path to isolated Advisor SQLite file | Optional | `data/advisor.sqlite` | Config |
| `ADVISOR_STATE_DB_PATH` | Read-only path to frozen core `state.sqlite` (`../btc-perp-aios/data/state.sqlite` in advisor worktree) | Optional | `data/state.sqlite` | Config |
| `ADVISOR_BRIEF_TIME_ICT` | Daily Pre-NYC brief trigger time (`HH:MM` in `Asia/Bangkok`) | Optional | `19:15` | Config |
| `ADVISOR_LLM_DAILY_CAP` | Hard daily cap on LLM API calls | Optional | `60` | Config |

### 8.2 Security Controls
- **Read-Only Telethon Scope:** `telethon_listener.py` registers ONLY `client.add_event_handler(on_message, events.NewMessage(chats=watch_chats))`. It NEVER calls `send_message`, `edit_message`, `delete_messages`, `forward_messages`, or any write RPC on the user's Telethon client. Verified statically by AST inspection in `tests/test_advisor_guardrails.py`.
- **Single-User Bot API Allowlist:** `telegram_bot.py` checks `str(message.from_user.id) == str(config.allowed_user_id)` and `str(message.chat.id) == str(config.allowed_user_id)` before processing any update. Unauthorized updates are dropped and logged without reply.
- **SSRF URL Allowlist (`dropbox_parser.py`):** Accepts ONLY `https://` URLs whose hostname matches exact allowlist `{x.com, twitter.com, mobile.twitter.com, youtube.com, www.youtube.com, m.youtube.com, youtu.be}` and rejects redirects to non-allowlisted hosts or private/loopback IP ranges.
- **Prompt Injection Defense (`llm_client.py`):** Untrusted Telegram messages, tweets, and YouTube transcripts are wrapped in `<untrusted_content>...</untrusted_content>` delimiters with explicit system instructions to ignore directives inside data. LLM output must parse as strict JSON matching an explicit Python schema validator (`symbol`, `direction`, numeric bounds, enum checks); invalid outputs fail closed as `IGNORED`.

### 8.3 Rate Limits & Context Expiration (TTL)

| Resource / Surface | Rate Limit / Caching Policy | Context Expiration (TTL) |
|---|---|---|
| **Telethon Group Listener** | Cheap deterministic regex pre-filter (must contain ticker/alias + directional/setup cue) before any LLM call; max `10` LLM calls/chat/hour; global `60` LLM calls/day (`ADVISOR_LLM_DAILY_CAP`); dedup by `(source_chat_id, source_message_id)`. | Signals expire `24h` after `created_at_utc`. |
| **Telegram Bot API** | Long-polling `timeout=30s`; outbound `sendMessage` min `1.0s` spacing; handles HTTP `429` `retry_after`. | X/Twitter intel default TTL `24h` (max `48h`); YouTube intel default TTL `48h` (max `72h`). |
| **Gemini REST API** | Input truncated (`2,000` chars signal text; `8,000` chars X/YT text); `15s` request timeout; exponential backoff on `429`/`5xx` (max 2 retries); hard stop when daily counter >= cap. | Raw `raw_excerpt` purged after `30d` (metadata retained for audit). |
| **Binance Public REST** | In-memory + optional JSON cache: `60s` TTL for tickers/funding, `300s` TTL for 4H/1H klines & OI; `100ms` spacing between requests. | Brief queries strictly filter `expires_at_utc > now_utc`. |

---

## 9. Code Style & Testing Strategy

### 9.1 Code Style (Matching `btc-perp-aios`)
All new modules use `from __future__ import annotations`, frozen dataclasses for immutable domain objects, explicit return type annotations, small pure functions, and stdlib `unittest` tests:

```python
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

GradeStatus = Literal["PASS", "REJECT", "IGNORED"]


@dataclass(frozen=True)
class GateCheckResult:
    """Single deterministic rule evaluation outcome."""

    gate_id: str
    passed: bool
    reason_code: str = ""
    detail: str = ""
```

### 9.2 Testing Strategy
- **Framework:** Stdlib `unittest` (`python -m unittest discover -s tests -p "test_advisor_*.py" -v`) matching existing `tests/test_*.py`.
- **Network & Credential Isolation:** Unit and integration tests mock all Binance HTTP, X oEmbed/Jina, YouTube transcript, Gemini REST, Telegram Bot API, and Telethon client calls. Zero live API keys or network access required to run CI tests.
- **Mandatory Guardrail Test Suite (`tests/test_advisor_guardrails.py`):**
  1. Verifies `compute_code_hash(Path(".")) == "0bd037775800279677a5b0de3ccdadde40f21f116e625d995246c147436ad346"`.
  2. Uses Python `ast` across all files in `advisor/` to assert zero imports of exchange execution libraries (`ccxt`, `binance.um_futures`, etc.) and zero calls to Telethon write methods (`send_message`, `edit_message`, `delete_messages`, `forward_messages`).
  3. Verifies `ReadOnlyCoreReader` fails with `sqlite3.OperationalError` if a write query is attempted on `state.sqlite`, and verifies `paper_state.json` SHA-256 is unchanged before/after running Advisor grading and brief generation.

---

## 10. Boundaries

- **Always:**
  - Run `python -m unittest discover -s tests -p "test_advisor_*.py" -v` and full `python -m unittest discover -s tests -p "test_*.py" -v` before every commit.
  - Validate every LLM JSON payload deterministically in Python before grading or persisting.
  - Enforce `expires_at_utc > now_utc` when assembling context or Pre-NYC briefs.
- **Ask First:**
  - Adding `[advisor]` optional dependencies (`telethon`, `youtube-transcript-api`) to `pyproject.toml`.
  - Appending Advisor environment variables to `.env.example`.
  - Adding an optional sidecar service to `deploy/docker-compose.yml`.
  - Changing any `v3.2-cta-core` grading threshold (`|fr_z|`, leverage bounds, heat cap, slot caps).
- **Never:**
  - Modify any file under `engine/`, `config/default.json`, `data/paper_state.json`, or write to `data/state.sqlite`.
  - Store Binance API keys/secrets or wire exchange order placement.
  - Send, edit, or delete Telegram messages via the Telethon user account.
  - Commit `.env`, `*.session`, or `*.sqlite` files.

---

## 11. Atomic Implementation Plan — 3 Thin Vertical Slices

Implementation starts **only after** this spec is approved, proceeding one vertical slice at a time with explicit verification between slices.

### Slice A: Ruleset Grader + Isolated Store + `$0` Drop-Box Bot
- **Scope & Files:**
  - `advisor/__init__.py`, `advisor/config.py`, `advisor/models.py`, `advisor/storage.py`, `advisor/market_context.py`, `advisor/grader.py`, `advisor/card_formatter.py`, `advisor/llm_client.py`, `advisor/cli.py`
  - `advisor/ingestors/__init__.py`, `advisor/ingestors/dropbox_parser.py`, `advisor/ingestors/signal_extractor.py`, `advisor/ingestors/telegram_bot.py`
  - `tests/test_advisor_storage.py`, `tests/test_advisor_grader.py`, `tests/test_advisor_dropbox.py`, `tests/test_advisor_signal_extractor.py`, `tests/test_advisor_guardrails.py`
  - Optional dependency update in `pyproject.toml` (`youtube-transcript-api>=0.6.2`) + `.env.example` keys (with Ask-First confirmation).
- **Acceptance Criteria:**
  1. `AdvisorDB` creates `data/advisor.sqlite` with all 5 tables; `ReadOnlyCoreReader` reads `data/state.sqlite?mode=ro` and rejects writes.
  2. `grader.py` enforces `G1`–`G7` against frozen `V32_CTA_CORE_PROFILE` and computes exact `max(1.5%, 3*ATR14)` stops, `5x–20x` smart isolated leverage, and 50/30/20 sizing matching `paper_loop.py`.
  3. `dropbox_parser.py` handles X oEmbed + Jina fallback and YouTube transcript + Gemini URL fallback with SSRF domain allowlist and TTL expiration.
  4. `telegram_bot.py` enforces single-user allowlist, processes `/grade`, X/YouTube links, and `/status`, and persists `last_update_id` in `advisor_kv_state`.
- **Verification Criteria:**
  - `python -m unittest discover -s tests -p "test_advisor_*.py" -v` -> all Slice A tests pass (`0` failures).
  - `python -m unittest discover -s tests -p "test_*.py" -v` -> all existing core tests (`28`+) pass unchanged.
  - `python -m advisor.cli grade --text "BTCUSDT LONG entry 61000 sl 59500 tp 64500 lev 10x"` outputs deterministic `PASS` Manual Execution Card or exact `REJECT` gate reasons using offline/cached context.
  - `compute_code_hash(Path("."))` equals `0bd037775800279677a5b0de3ccdadde40f21f116e625d995246c147436ad346`.

### Slice B: Read-Only Telethon Group Listener + Manual Execution Card Dispatch
- **Scope & Files:**
  - `advisor/ingestors/telethon_listener.py`, update `advisor/cli.py` (`listen` subcommand)
  - `tests/test_advisor_telethon_listener.py`, extend `tests/test_advisor_guardrails.py`
  - Optional dependency update in `pyproject.toml` (`telethon>=1.36.0`, with Ask-First confirmation).
- **Acceptance Criteria:**
  1. `telethon_listener.py` attaches ONLY `events.NewMessage(chats=watch_chats)` and contains zero Telethon outbound write RPCs.
  2. Regex pre-filter drops non-signal chatter before calling `signal_extractor.py`; per-chat hourly and daily LLM caps are enforced in `advisor_kv_state`.
  3. Duplicate `(source_chat_id, source_message_id)` events are idempotently ignored.
  4. `PASS` signals store an `advisor_manual_cards` row and dispatch the formatted **Manual Execution Card** to the owner via `@BotFather` DM (`telegram_bot.py`). `REJECT` signals are logged silently in `data/advisor.sqlite` with full `reject_reasons_json` and summarized in the `19:15 ICT` Pre-NYC Brief; immediate Telegram DMs are sent ONLY on `PASS` Manual Execution Cards or explicit `/grade` commands.
- **Verification Criteria:**
  - `python -m unittest discover -s tests -p "test_advisor_*.py" -v` -> mocked Telethon message stream exercises `IGNORED`, `REJECT`, `PASS` -> DM dispatch, dedup, and rate-limit cutoff.
  - `test_advisor_guardrails.py` AST check confirms zero Telethon write methods anywhere in `advisor/`.
  - Core regression suite (`test_*.py`) and `compute_code_hash` remain unchanged.

### Slice C: `19:15 ICT` Pre-NYC Session Brief & Sidecar Daemon
- **Scope & Files:**
  - `advisor/brief_builder.py`, `advisor/scheduler.py`, update `advisor/cli.py` (`brief --dry-run/--send`, `daemon`), `scripts/run-advisor-sidecar.ps1`
  - `tests/test_advisor_brief.py`
- **Acceptance Criteria:**
  1. `brief_builder.py` aggregates live Binance 4H/1H structure + `fr_z` + 24h OI + `positioning_state.json`, read-only `v3.2-cta-core` positions/slots/heat, last 24h graded signals, and active (`expires_at_utc > now_utc`) X/YouTube intel.
  2. Output stays scannable and safely splits at `< 4096` Telegram character limit without breaking Markdown entities.
  3. `scheduler.py` triggers once per `Asia/Bangkok` calendar day at `19:15 ICT` (`12:15 UTC`) with `19:15–19:45 ICT` catch-up and `brief_date_ict` idempotency preventing duplicate sends on restart.
  4. `daemon` runs `@BotFather` polling + `19:15 ICT` scheduler (plus Telethon listener when configured) in one asyncio loop.
- **Verification Criteria:**
  - `python -m advisor.cli brief --dry-run` prints the complete 5-section brief to stdout and writes a `DRY_RUN` row in `advisor_briefs` without touching `state.sqlite` or `paper_state.json`.
  - `python -m unittest discover -s tests -p "test_advisor_*.py" -v` and `python -m unittest discover -s tests -p "test_*.py" -v` pass 100%.
  - `compute_code_hash(Path("."))` remains `0bd037775800279677a5b0de3ccdadde40f21f116e625d995246c147436ad346`.

---

## 12. V1 Success Criteria & Deferred V2 Backlog

### 12.1 V1 Success Criteria
- [ ] `compute_code_hash(Path("."))` matches frozen `v3.2-cta-core` (`0bd037775800279677a5b0de3ccdadde40f21f116e625d995246c147436ad346`) before and after every slice.
- [ ] Zero writes to `data/state.sqlite` or `data/paper_state.json` verified by AST + runtime read-only URI tests.
- [ ] All 7 grading gates (`G1`–`G7`) and Manual Execution Card sizing (`max(1.5%, 3*ATR14)`, `5x–20x` isolated leverage, 50/30/20 legs) match `v3.2-cta-core` math to floating-point tolerance.
- [ ] Drop-Box bot ingests both X/Twitter links and YouTube URLs with SSRF allowlist and automatic TTL expiration.
- [ ] Telethon listener operates strictly read-only (`events.NewMessage`) and dispatches Manual Execution Cards only on `PASS`.
- [ ] `19:15 ICT` Pre-NYC Brief renders all 5 sections idempotently once per ICT day.

### 12.2 Out of Scope (Deferred — V2 Backlog)
- **Live Exchange Order Execution:** Permanently out of scope for Advisor; `advisor/` never holds exchange API keys or places orders.
- **Next.js Live Paper Desk Advisor Tab (`web/`):** Adding an Advisor UI panel in `web/src/app/` is deferred to V2 so `web/` stays untouched in V1.
- **Telegram Chart-Image Vision/OCR:** Extracting setups from screenshots posted in Telegram groups is deferred to V2 (V1 parses text/captions only).
- **Manual Execution Journal Sync to Google Sheets:** Interactive Telegram inline buttons ("Executed / Skipped") logging manual fills into a separate Google Sheets tab are deferred to V2.
- **Multi-User Bot Support:** V1 is strictly single-owner via `ADVISOR_ALLOWED_TELEGRAM_USER_ID`.

---

## 13. Resolved Decisions (Approved 2026-12-01)

All four V1 design questions are resolved and locked into this spec:

1. **Leverage Clamping & Out-of-Range Caller Leverage (`G4`):** `PASS` and clamp down to `smart_lev` with a `LEVERAGE_CLAMPED` warning when caller leverage is in `[5x, 20x]` and exceeds `smart_lev`; ignore caller leverage outside `[5x, 20x]` (`CALLER_LEVERAGE_IGNORED` warning + use `smart_lev`) rather than rejecting the setup.
2. **Funding Crowding Parity (`G5` — `v3.2-cta-core` 1-for-1):** Never reject on funding crowding. If `LONG` with `fr_z >= +1.5` or `SHORT` with `fr_z <= -1.5`, apply a `0.5x` risk multiplier (`0.50%` risk) and tag `CROWDED_FUNDING_0.5X` on the Manual Execution Card; uncrowded and counter-crowding setups remain `1.0x`.
3. **`REJECT` Notification Behavior:** Log `REJECT` signals silently in `data/advisor.sqlite` and summarize them in the `19:15 ICT` Pre-NYC Brief. Immediate Telegram DMs are sent ONLY on `PASS` Manual Execution Cards or manual `/grade` commands.
4. **LLM Backend Default:** `gemini-3.5-flash-lite` via `GEMINI_API_KEY` with `ADVISOR_LLM_DAILY_CAP=60`.
