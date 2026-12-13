from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from engine.strategy.playbooks import PlaybookConfig, load_enabled_playbooks as _engine_load_enabled_playbooks
from engine.strategy.profiles import ACTIVE_PAPER_PROFILE

from advisor.models import (
    AdvisorEvent,
    CorePositionSnapshot,
    CoreStateSnapshot,
    ManualExecutionCard,
    ParsedSignal,
    parse_iso_utc,
    to_iso_utc,
)

ADVISOR_SIDE_FRICTION = 0.0006  # 0.04% taker fee + 0.02% slippage matching core paper loop
OPEN_BOOK_WATCHER_KV_KEY = "open_book_watcher_state_v1"
TELETHON_WATCH_CHATS_KV_KEY = "telethon_watch_chats_v1"
PENDING_GRADE_TTL_MINUTES = 30


class EventIdempotencyConflictError(ValueError):
    """Raised when an idempotency key is reused with different event identity or payload."""


def pending_grade_kv_key(chat_id: str) -> str:
    return f"pending_grade:{str(chat_id).strip()}"


def load_enabled_playbooks(
    repo_root: Path | None = None,
    *,
    config_path: Path | None = None,
) -> tuple[PlaybookConfig, ...]:
    """Load enabled playbooks from `config/playbooks.yaml` with `[v3.5-cta-core-h1]` fallback."""
    return _engine_load_enabled_playbooks(repo_root, config_path=config_path)

ADVISOR_SCHEMA_SQL = """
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
    grade TEXT NOT NULL CHECK (grade IN ('PASS', 'REJECT', 'IGNORED', 'NEEDS_SL')),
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

CREATE TABLE IF NOT EXISTS advisor_paper_positions (
    position_id TEXT PRIMARY KEY,
    card_id TEXT UNIQUE NOT NULL,
    signal_id INTEGER,
    symbol TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
    status TEXT NOT NULL CHECK (status IN ('OPEN', 'CLOSED_MANUAL', 'CLOSED_SL', 'CLOSED_LIQ', 'CLOSED_TP', 'CLOSED_TRAIL')),
    entry_price REAL NOT NULL,
    initial_stop REAL NOT NULL,
    trail_stop REAL NOT NULL,
    extreme_price REAL,
    last_trail_bar_ms INTEGER,
    est_liq_price REAL NOT NULL,
    leverage REAL NOT NULL,
    legs_filled INTEGER NOT NULL CHECK (legs_filled BETWEEN 1 AND 3),
    pyramid_legs_json TEXT NOT NULL,
    qty REAL NOT NULL,
    notional_usdt REAL NOT NULL,
    margin_allocated_usdt REAL NOT NULL,
    risk_usdt REAL NOT NULL,
    fees_paid_usdt REAL NOT NULL DEFAULT 0.0,
    funding_paid_usdt REAL NOT NULL DEFAULT 0.0,
    last_funding_ms INTEGER,
    opened_at_utc TEXT NOT NULL,
    closed_at_utc TEXT,
    exit_price REAL,
    exit_reason TEXT,
    realized_pnl_usdt REAL,
    realized_r_multiple REAL
);

CREATE INDEX IF NOT EXISTS idx_advisor_paper_status_opened
    ON advisor_paper_positions (status, opened_at_utc DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_advisor_paper_open_symbol
    ON advisor_paper_positions (symbol) WHERE status = 'OPEN';

CREATE TABLE IF NOT EXISTS advisor_signal_counterfactuals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id INTEGER UNIQUE NOT NULL REFERENCES advisor_signals(id) ON DELETE CASCADE,
    symbol TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
    entry_ref REAL NOT NULL,
    initial_stop REAL,
    reject_reasons_json TEXT NOT NULL DEFAULT '[]',
    signal_created_at_utc TEXT NOT NULL,
    eval_24h_price REAL,
    eval_24h_r REAL,
    eval_24h_outcome TEXT CHECK (eval_24h_outcome IN ('WIN', 'LOSS', 'STOPPED', 'PENDING') OR eval_24h_outcome IS NULL),
    eval_72h_price REAL,
    eval_72h_r REAL,
    eval_72h_outcome TEXT CHECK (eval_72h_outcome IN ('WIN', 'LOSS', 'STOPPED', 'PENDING') OR eval_72h_outcome IS NULL),
    status TEXT NOT NULL CHECK (status IN ('PENDING_72H', 'COMPLETE', 'SKIPPED')),
    skip_reason TEXT,
    evaluated_at_utc TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_advisor_cf_status
    ON advisor_signal_counterfactuals (status, signal_created_at_utc);


CREATE TABLE IF NOT EXISTS advisor_events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    event_type TEXT NOT NULL,
    schema_version INTEGER NOT NULL CHECK (schema_version > 0),
    aggregate_type TEXT NOT NULL,
    aggregate_id TEXT NOT NULL,
    occurred_at_utc TEXT NOT NULL,
    recorded_at_utc TEXT NOT NULL,
    source TEXT NOT NULL,
    actor TEXT NOT NULL,
    correlation_id TEXT,
    causation_id TEXT,
    idempotency_key TEXT,
    payload_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_advisor_events_occurred
    ON advisor_events (occurred_at_utc DESC, sequence DESC);
CREATE INDEX IF NOT EXISTS idx_advisor_events_type
    ON advisor_events (event_type, sequence DESC);
CREATE INDEX IF NOT EXISTS idx_advisor_events_aggregate
    ON advisor_events (aggregate_type, aggregate_id, sequence ASC);
CREATE INDEX IF NOT EXISTS idx_advisor_events_correlation
    ON advisor_events (correlation_id, sequence ASC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_advisor_events_idempotency
    ON advisor_events (source, idempotency_key);

CREATE TRIGGER IF NOT EXISTS advisor_events_no_update
BEFORE UPDATE ON advisor_events
BEGIN
    SELECT RAISE(ABORT, 'advisor_events are append-only');
END;

CREATE TRIGGER IF NOT EXISTS advisor_events_no_delete
BEFORE DELETE ON advisor_events
BEGIN
    SELECT RAISE(ABORT, 'advisor_events are append-only');
END;
"""


class AdvisorDB:
    """Isolated SQLite store (`data/advisor.sqlite`) owned exclusively by the Advisor sidecar."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL;")
            self.conn.execute("PRAGMA busy_timeout=15000;")
            self.conn.execute("PRAGMA foreign_keys=ON;")
            self.conn.execute("PRAGMA synchronous=NORMAL;")
            self.conn.executescript(ADVISOR_SCHEMA_SQL)
            self.conn.commit()
            self._migrate_signals_grade_check()
            self._migrate_paper_positions_schema()

    def _migrate_signals_grade_check(self) -> None:
        row = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'advisor_signals'"
        ).fetchone()
        if row is None or "'NEEDS_SL'" in str(row["sql"] or ""):
            return
        self.conn.commit()
        self.conn.execute("PRAGMA foreign_keys = OFF;")
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            inner_row = self.conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'advisor_signals'"
            ).fetchone()
            if inner_row is None or "'NEEDS_SL'" in str(inner_row["sql"] or ""):
                self.conn.commit()
                return
            self.conn.execute(
                """
                CREATE TABLE advisor_signals_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_type TEXT NOT NULL CHECK (source_type IN ('TELETHON', 'DROPBOX', 'CLI')),
                    source_chat_id TEXT NOT NULL,
                    source_chat_name TEXT NOT NULL DEFAULT '',
                    source_message_id TEXT NOT NULL,
                    raw_text TEXT NOT NULL,
                    parsed_json TEXT NOT NULL,
                    symbol TEXT,
                    direction TEXT CHECK (direction IN ('LONG', 'SHORT') OR direction IS NULL),
                    grade TEXT NOT NULL CHECK (grade IN ('PASS', 'REJECT', 'IGNORED', 'NEEDS_SL')),
                    reject_reasons_json TEXT NOT NULL DEFAULT '[]',
                    market_snapshot_json TEXT NOT NULL DEFAULT '{}',
                    confidence REAL NOT NULL DEFAULT 0.0,
                    created_at_utc TEXT NOT NULL,
                    expires_at_utc TEXT NOT NULL,
                    UNIQUE (source_chat_id, source_message_id)
                )
                """
            )
            self.conn.execute(
                """
                INSERT INTO advisor_signals_new (
                    id, source_type, source_chat_id, source_chat_name, source_message_id,
                    raw_text, parsed_json, symbol, direction, grade,
                    reject_reasons_json, market_snapshot_json, confidence,
                    created_at_utc, expires_at_utc
                )
                SELECT
                    id, source_type, source_chat_id, source_chat_name, source_message_id,
                    raw_text, parsed_json, symbol, direction, grade,
                    reject_reasons_json, market_snapshot_json, confidence,
                    created_at_utc, expires_at_utc
                FROM advisor_signals
                """
            )
            self.conn.execute("DROP TABLE advisor_signals")
            self.conn.execute("ALTER TABLE advisor_signals_new RENAME TO advisor_signals")
            self.conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_advisor_signals_created
                    ON advisor_signals (created_at_utc DESC)
                """
            )
            self.conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_advisor_signals_grade_exp
                    ON advisor_signals (grade, expires_at_utc)
                """
            )
            self.conn.commit()
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise
        finally:
            self.conn.execute("PRAGMA foreign_keys = ON;")
        fk_violations = self.conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_violations:
            raise sqlite3.IntegrityError(
                f"Foreign key check failed after advisor_signals migration: {fk_violations}"
            )

    def _migrate_paper_positions_schema(self) -> None:
        cols = {
            str(r["name"])
            for r in self.conn.execute("PRAGMA table_info(advisor_paper_positions)").fetchall()
        }
        if not cols:
            return
        added_col = False
        if "trail_stop" not in cols:
            self.conn.execute("ALTER TABLE advisor_paper_positions ADD COLUMN trail_stop REAL")
            added_col = True
        if "extreme_price" not in cols:
            self.conn.execute("ALTER TABLE advisor_paper_positions ADD COLUMN extreme_price REAL")
            added_col = True
        if "last_trail_bar_ms" not in cols:
            self.conn.execute(
                "ALTER TABLE advisor_paper_positions ADD COLUMN last_trail_bar_ms INTEGER"
            )
            added_col = True
        if "exit_reason" not in cols:
            self.conn.execute("ALTER TABLE advisor_paper_positions ADD COLUMN exit_reason TEXT")
            added_col = True
        if "funding_paid_usdt" not in cols:
            self.conn.execute(
                "ALTER TABLE advisor_paper_positions ADD COLUMN funding_paid_usdt REAL NOT NULL DEFAULT 0.0"
            )
            added_col = True
        if "last_funding_ms" not in cols:
            self.conn.execute(
                "ALTER TABLE advisor_paper_positions ADD COLUMN last_funding_ms INTEGER"
            )
            added_col = True
        if added_col:
            self.conn.commit()

        self.conn.execute(
            "UPDATE advisor_paper_positions SET trail_stop = initial_stop WHERE trail_stop IS NULL"
        )
        self.conn.execute(
            "UPDATE advisor_paper_positions SET extreme_price = entry_price WHERE extreme_price IS NULL"
        )
        if self.conn.in_transaction:
            self.conn.commit()

        row = self.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'advisor_paper_positions'"
        ).fetchone()
        ddl_sql = str(row["sql"] or "") if row is not None else ""
        if row is None or ("'CLOSED_TP'" in ddl_sql and "'CLOSED_TRAIL'" in ddl_sql):
            return

        self.conn.commit()
        self.conn.execute("PRAGMA foreign_keys = OFF;")
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            inner_row = self.conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'advisor_paper_positions'"
            ).fetchone()
            inner_sql = str(inner_row["sql"] or "") if inner_row is not None else ""
            if inner_row is None or ("'CLOSED_TP'" in inner_sql and "'CLOSED_TRAIL'" in inner_sql):
                self.conn.commit()
                return
            self.conn.execute(
                """
                CREATE TABLE advisor_paper_positions_new (
                    position_id TEXT PRIMARY KEY,
                    card_id TEXT UNIQUE NOT NULL,
                    signal_id INTEGER,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
                    status TEXT NOT NULL CHECK (status IN ('OPEN', 'CLOSED_MANUAL', 'CLOSED_SL', 'CLOSED_LIQ', 'CLOSED_TP', 'CLOSED_TRAIL')),
                    entry_price REAL NOT NULL,
                    initial_stop REAL NOT NULL,
                    trail_stop REAL NOT NULL,
                    extreme_price REAL,
                    last_trail_bar_ms INTEGER,
                    est_liq_price REAL NOT NULL,
                    leverage REAL NOT NULL,
                    legs_filled INTEGER NOT NULL CHECK (legs_filled BETWEEN 1 AND 3),
                    pyramid_legs_json TEXT NOT NULL,
                    qty REAL NOT NULL,
                    notional_usdt REAL NOT NULL,
                    margin_allocated_usdt REAL NOT NULL,
                    risk_usdt REAL NOT NULL,
                    fees_paid_usdt REAL NOT NULL DEFAULT 0.0,
                    funding_paid_usdt REAL NOT NULL DEFAULT 0.0,
                    last_funding_ms INTEGER,
                    opened_at_utc TEXT NOT NULL,
                    closed_at_utc TEXT,
                    exit_price REAL,
                    exit_reason TEXT,
                    realized_pnl_usdt REAL,
                    realized_r_multiple REAL
                )
                """
            )
            self.conn.execute(
                """
                INSERT INTO advisor_paper_positions_new (
                    position_id, card_id, signal_id, symbol, direction, status,
                    entry_price, initial_stop, trail_stop, extreme_price, last_trail_bar_ms,
                    est_liq_price, leverage, legs_filled, pyramid_legs_json, qty,
                    notional_usdt, margin_allocated_usdt, risk_usdt, fees_paid_usdt,
                    opened_at_utc, closed_at_utc, exit_price, exit_reason,
                    realized_pnl_usdt, realized_r_multiple
                )
                SELECT
                    position_id, card_id, signal_id, symbol, direction, status,
                    entry_price, initial_stop,
                    COALESCE(trail_stop, initial_stop),
                    COALESCE(extreme_price, entry_price),
                    last_trail_bar_ms,
                    est_liq_price, leverage, legs_filled, pyramid_legs_json, qty,
                    notional_usdt, margin_allocated_usdt, risk_usdt, fees_paid_usdt,
                    opened_at_utc, closed_at_utc, exit_price, exit_reason,
                    realized_pnl_usdt, realized_r_multiple
                FROM advisor_paper_positions
                """
            )
            self.conn.execute("DROP TABLE advisor_paper_positions")
            self.conn.execute(
                "ALTER TABLE advisor_paper_positions_new RENAME TO advisor_paper_positions"
            )
            self.conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_advisor_paper_status_opened
                    ON advisor_paper_positions (status, opened_at_utc DESC)
                """
            )
            self.conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_advisor_paper_open_symbol
                    ON advisor_paper_positions (symbol) WHERE status = 'OPEN'
                """
            )
            self.conn.commit()
        except Exception:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise
        finally:
            self.conn.execute("PRAGMA foreign_keys = ON;")
        fk_violations = self.conn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_violations:
            raise sqlite3.IntegrityError(
                f"Foreign key check failed after advisor_paper_positions migration: {fk_violations}"
            )


    EVENT_TYPE_VERSIONS: dict[str, int] = {
        "advisor.signal.recorded.v1": 1,
        "advisor.signal.graded.v1": 1,
        "advisor.intel.recorded.v1": 1,
        "advisor.manual_card.created.v1": 1,
        "advisor.paper_position.opened.v1": 1,
        "advisor.paper_position.updated.v1": 1,
        "advisor.paper_position.closed.v1": 1,
        "advisor.brief.generated.v1": 1,
        "advisor.brief.delivery_status_changed.v1": 1,
    }
    EVENT_TYPES = frozenset(EVENT_TYPE_VERSIONS.keys())
    EVENT_PAGE_MAX = 500
    EVENT_PAYLOAD_MAX_BYTES = 64 * 1024
    _EVENT_SECRET_KEYS = frozenset({
        "api_key", "apikey", "api_secret", "bot_token", "gemini_api_key",
        "access_token", "refresh_token", "password", "passwd", "secret",
        "private_key", "cookie", "cookies", "authorization",
        "telethon_session", "session", "session_string", "allowed_user_id",
        "private_user_id",
    })
    _EVENT_SECRET_TOKENS = frozenset({
        "password", "passwd", "secret", "cookie", "cookies",
        "authorization", "apikey", "session",
    })
    _EVENT_SECRET_SUFFIXES = (
        "_api_key", "_apikey", "_private_key", "_token", "_secret",
        "_password", "_passwd", "_cookie", "_cookies", "_session",
    )
    _EVENT_SECRET_PREFIXES = (
        "api_key_", "private_key_", "bot_token_", "access_token_",
        "refresh_token_", "session_",
    )
    _EVENT_SENSITIVE_VALUE_PATTERNS = (
        re.compile(r"https?://\S+", re.IGNORECASE),
        re.compile(r"tg://\S+", re.IGNORECASE),
        re.compile(r"(?<!\d)-100\d{7,}(?!\d)"),
        re.compile(r"\bBearer\s+[A-Za-z0-9._-]{10,}", re.IGNORECASE),
        re.compile(r"\b\d{7,12}:[A-Za-z0-9_-]{30,}\b"),
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
        re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
        re.compile(r"\bsk-[0-9A-Za-z_-]{12,}\b"),
        re.compile(r"\bgh[pousr]_[0-9A-Za-z]{20,}\b"),
    )
    _SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
    _EVENT_PAYLOAD_SCHEMAS: dict[str, dict[str, str]] = {
        "advisor.signal.recorded.v1": {
            "signal_id": "int",
            "source_type": "str",
            "symbol": "str|None",
            "direction": "str|None",
            "grade": "str",
            "confidence": "number",
            "created_at_utc": "iso_utc",
            "expires_at_utc": "iso_utc",
        },
        "advisor.signal.graded.v1": {
            "signal_id": "int",
            "grade": "str",
            "reject_reasons": "str_list",
            "confidence": "number",
        },
        "advisor.intel.recorded.v1": {
            "intel_id": "int",
            "source_type": "str",
            "canonical_url_hash": "sha256_hex",
            "ticker": "str",
            "bias": "str",
            "timeframe": "str",
            "parser_backend": "str",
            "created_at_utc": "iso_utc",
            "expires_at_utc": "iso_utc",
        },
        "advisor.manual_card.created.v1": {
            "card_id": "str",
            "signal_id": "int",
            "symbol": "str",
            "direction": "str",
            "entry_low": "number",
            "entry_high": "number",
            "initial_stop": "number",
            "risk_usdt": "number",
            "full_notional_usdt": "number",
            "created_at_utc": "iso_utc",
            "expires_at_utc": "iso_utc",
        },
        "advisor.paper_position.opened.v1": {
            "position_id": "str",
            "card_id": "str",
            "signal_id": "int|None",
            "symbol": "str",
            "direction": "str",
            "entry_price": "number",
            "initial_stop": "number",
            "qty": "number",
            "notional_usdt": "number",
            "risk_usdt": "number",
            "opened_at_utc": "iso_utc",
        },
        "advisor.paper_position.closed.v1": {
            "position_id": "str",
            "symbol": "str",
            "direction": "str",
            "status": "str",
            "exit_price": "number",
            "exit_reason": "str|None",
            "realized_pnl_usdt": "number",
            "realized_r_multiple": "number",
            "fees_paid_usdt": "number",
            "funding_paid_usdt": "number",
            "closed_at_utc": "iso_utc",
        },
        "advisor.brief.generated.v1": {
            "brief_id": "int",
            "brief_date_ict": "str",
            "previous_status": "str|None",
            "status": "str",
            "scheduled_for_utc": "iso_utc",
            "sent_at_utc": "iso_utc|None",
        },
        "advisor.brief.delivery_status_changed.v1": {
            "brief_id": "int",
            "brief_date_ict": "str",
            "previous_status": "str|None",
            "status": "str",
            "scheduled_for_utc": "iso_utc",
            "sent_at_utc": "iso_utc|None",
        },
    }
    _PAPER_POSITION_UPDATE_SCHEMAS: dict[str, dict[str, str]] = {
        "PYRAMID_LEG_FILLED": {
            "position_id": "str",
            "change": "str",
            "legs_filled": "int",
            "fill_price": "number",
            "entry_price": "number",
            "qty": "number",
            "notional_usdt": "number",
            "margin_allocated_usdt": "number",
            "fees_paid_usdt": "number",
        },
        "TRAIL_UPDATED": {
            "position_id": "str",
            "change": "str",
            "extreme_price": "number",
            "trail_stop": "number",
            "last_trail_bar_ms": "int|None",
        },
        "FUNDING_APPLIED": {
            "position_id": "str",
            "change": "str",
            "funding_delta_usdt": "number",
            "funding_paid_usdt": "number",
            "last_funding_ms": "int",
        },
    }

    @classmethod
    def _normalize_secret_key(cls, key: str) -> str:
        split_camel = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key.strip())
        normalized = re.sub(r"[^a-zA-Z0-9]+", "_", split_camel).strip("_").lower()
        return normalized

    @classmethod
    def _is_secret_key(cls, key: str) -> bool:
        norm = cls._normalize_secret_key(key)
        if not norm:
            return False
        if norm in cls._EVENT_SECRET_KEYS or norm == "token":
            return True
        if any(tok in cls._EVENT_SECRET_TOKENS for tok in norm.split("_")):
            return True
        if norm.endswith(cls._EVENT_SECRET_SUFFIXES):
            return True
        if norm.startswith(cls._EVENT_SECRET_PREFIXES):
            return True
        return False

    @classmethod
    def _validate_safe_string_value(cls, val: str, path: str, *, max_len: int = 256) -> None:
        if len(val) > max_len:
            raise ValueError(f"Event payload string exceeds {max_len} characters at {path}")
        if "\n" in val or "\r" in val:
            raise ValueError(f"Multi-line raw text is not allowed in event payload at {path}")
        for pattern in cls._EVENT_SENSITIVE_VALUE_PATTERNS:
            if pattern.search(val):
                raise ValueError(f"Sensitive or external raw content is not allowed in event payload at {path}")

    @classmethod
    def _validate_schema_field(cls, val: Any, spec: str, path: str) -> None:
        nullable = spec.endswith("|None")
        base_spec = spec[:-5] if nullable else spec
        if val is None:
            if not nullable:
                raise ValueError(f"Event payload field {path} cannot be null")
            return
        if base_spec == "int":
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(f"Event payload field {path} must be an integer")
            return
        if base_spec == "number":
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                raise ValueError(f"Event payload field {path} must be a finite number")
            return
        if base_spec == "str":
            if not isinstance(val, str):
                raise ValueError(f"Event payload field {path} must be a string")
            cls._validate_safe_string_value(val, path)
            return
        if base_spec == "iso_utc":
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"Event payload field {path} must be an ISO-8601 UTC timestamp string")
            cls._validate_safe_string_value(val, path)
            try:
                parsed = parse_iso_utc(val)
            except ValueError as exc:
                raise ValueError(f"Event payload field {path} must be a valid ISO-8601 UTC timestamp") from exc
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                raise ValueError(f"Event payload field {path} must be timezone-aware")
            return
        if base_spec == "sha256_hex":
            if not isinstance(val, str) or not cls._SHA256_HEX_RE.fullmatch(val):
                raise ValueError(f"Event payload field {path} must be a 64-character lowercase SHA-256 hex digest")
            return
        if base_spec == "str_list":
            if not isinstance(val, (list, tuple)):
                raise ValueError(f"Event payload field {path} must be a list of strings")
            for idx, item in enumerate(val):
                if not isinstance(item, str):
                    raise ValueError(f"Event payload field {path}[{idx}] must be a string")
                cls._validate_safe_string_value(item, f"{path}[{idx}]", max_len=512)
            return
        raise ValueError(f"Unsupported event schema field type: {spec}")

    @classmethod
    def _resolve_payload_schema(cls, event_type: str, payload: Mapping[str, Any]) -> dict[str, str]:
        if event_type == "advisor.paper_position.updated.v1":
            change = payload.get("change")
            if not isinstance(change, str) or change not in cls._PAPER_POSITION_UPDATE_SCHEMAS:
                raise ValueError(f"Unsupported paper_position.updated change variant: {change!r}")
            return cls._PAPER_POSITION_UPDATE_SCHEMAS[change]
        schema = cls._EVENT_PAYLOAD_SCHEMAS.get(event_type)
        if schema is None:
            raise ValueError(f"No payload schema registered for event type: {event_type}")
        return schema

    @classmethod
    def _validate_event_payload(
        cls,
        value: Any,
        path: str = "payload",
        *,
        event_type: str | None = None,
    ) -> None:
        if isinstance(value, Mapping):
            for key, child in value.items():
                if not isinstance(key, str):
                    raise ValueError(f"Event payload object keys must be strings: {path}")
                if cls._is_secret_key(key):
                    raise ValueError(f"Secret-bearing field is not allowed in event payload: {path}.{key}")
                cls._validate_event_payload(child, f"{path}.{key}")
            if event_type is not None:
                schema = cls._resolve_payload_schema(event_type, value)
                unexpected = sorted(set(value.keys()) - set(schema.keys()))
                if unexpected:
                    raise ValueError(
                        f"Unexpected fields in {event_type} payload: {', '.join(unexpected)}"
                    )
                missing = sorted(set(schema.keys()) - set(value.keys()))
                if missing:
                    raise ValueError(
                        f"Missing required fields in {event_type} payload: {', '.join(missing)}"
                    )
                for field_name, field_spec in schema.items():
                    cls._validate_schema_field(value[field_name], field_spec, f"{path}.{field_name}")
        elif isinstance(value, (list, tuple)):
            for index, child in enumerate(value):
                cls._validate_event_payload(child, f"{path}[{index}]")
        elif isinstance(value, str):
            cls._validate_safe_string_value(value, path, max_len=512)

    @classmethod
    def _event_payload_json(cls, payload: Any, *, event_type: str | None = None) -> str:
        if not isinstance(payload, Mapping):
            raise ValueError("Advisor event payload must be a JSON object")
        cls._validate_event_payload(payload, event_type=event_type)
        try:
            encoded = json.dumps(
                dict(payload),
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Advisor event payload is not valid JSON: {exc}") from exc
        if len(encoded.encode("utf-8")) > cls.EVENT_PAYLOAD_MAX_BYTES:
            raise ValueError("Advisor event payload exceeds 64 KiB")
        return encoded

    @classmethod
    def _event_values(cls, event: AdvisorEvent) -> tuple[Any, ...]:
        if not isinstance(event, AdvisorEvent):
            raise TypeError("event must be an AdvisorEvent")
        if event.event_type not in cls.EVENT_TYPE_VERSIONS:
            raise ValueError(f"Unsupported Advisor event type: {event.event_type}")
        expected_version = cls.EVENT_TYPE_VERSIONS[event.event_type]
        if (
            isinstance(event.schema_version, bool)
            or not isinstance(event.schema_version, int)
            or event.schema_version < 1
            or event.schema_version != expected_version
        ):
            raise ValueError(
                f"event schema_version for {event.event_type} must be {expected_version}"
            )
        for name, value in (
            ("aggregate_type", event.aggregate_type),
            ("aggregate_id", event.aggregate_id),
            ("source", event.source),
            ("actor", event.actor),
        ):
            if not isinstance(value, str) or not value.strip() or len(value) > 256:
                raise ValueError(f"event {name} must be a non-empty string of at most 256 characters")
        try:
            event_id = str(uuid.UUID(event.event_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("event_id must be a valid UUID") from exc
        occurred_at = event.occurred_at_utc
        if not isinstance(occurred_at, datetime) or occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
            raise ValueError("occurred_at_utc must be a timezone-aware datetime")
        optional_values: list[str | None] = []
        for name, value in (
            ("correlation_id", event.correlation_id),
            ("causation_id", event.causation_id),
            ("idempotency_key", event.idempotency_key),
        ):
            if value is None:
                optional_values.append(None)
                continue
            if not isinstance(value, str) or not value.strip() or len(value) > 256:
                raise ValueError(f"event {name} must be null or a non-empty string of at most 256 characters")
            optional_values.append(value.strip())
        payload_json = cls._event_payload_json(event.payload, event_type=event.event_type)
        return (
            event_id,
            event.event_type,
            event.schema_version,
            event.aggregate_type.strip(),
            event.aggregate_id.strip(),
            to_iso_utc(occurred_at),
            to_iso_utc(datetime.now(timezone.utc)),
            event.source.strip(),
            event.actor.strip(),
            optional_values[0],
            optional_values[1],
            optional_values[2],
            payload_json,
        )

    @staticmethod
    def _source_message_key(source_chat_id: str, source_message_id: str) -> str:
        raw = json.dumps([str(source_chat_id), str(source_message_id)], separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _paper_position_correlation_id(position: Mapping[str, Any], position_id: str) -> str:
        signal_id = position.get("signal_id")
        return f"signal:{signal_id}" if signal_id is not None else f"paper-position:{position_id}"

    @staticmethod
    def _event_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["payload"] = json.loads(result.pop("payload_json"))
        return result

    def _append_event_on_connection(self, event: AdvisorEvent) -> dict[str, Any]:
        """Append one validated event on the active connection.

        Idempotency comparison includes normalized UTC `occurred_at_utc` alongside
        `(event_type, schema_version, aggregate_type, aggregate_id, actor,
        correlation_id, causation_id, canonical payload_json)` because
        `occurred_at_utc` is a domain fact, whereas per-attempt `event_id` and
        ledger-assigned `recorded_at_utc` are write-attempt metadata excluded so
        legitimate retries succeed.
        """
        values = self._event_values(event)
        cur = self.conn.execute(
            """
            INSERT INTO advisor_events (
                event_id, event_type, schema_version, aggregate_type, aggregate_id,
                occurred_at_utc, recorded_at_utc, source, actor, correlation_id,
                causation_id, idempotency_key, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source, idempotency_key) DO NOTHING
            """,
            values,
        )
        if cur.rowcount == 0 and values[11] is not None:
            row = self.conn.execute(
                "SELECT * FROM advisor_events WHERE source = ? AND idempotency_key = ?",
                (values[7], values[11]),
            ).fetchone()
            if row is not None:
                existing_identity = (
                    str(row["event_type"]),
                    int(row["schema_version"]),
                    str(row["aggregate_type"]),
                    str(row["aggregate_id"]),
                    str(row["occurred_at_utc"]),
                    str(row["actor"]),
                    row["correlation_id"],
                    row["causation_id"],
                    str(row["payload_json"]),
                )
                incoming_identity = (
                    values[1],
                    values[2],
                    values[3],
                    values[4],
                    values[5],
                    values[8],
                    values[9],
                    values[10],
                    values[12],
                )
                if existing_identity != incoming_identity:
                    raise EventIdempotencyConflictError(
                        f"Idempotency key conflict for source={values[7]!r} key={values[11]!r}"
                    )
                return self._event_row_to_dict(row)
        row = self.conn.execute(
            "SELECT * FROM advisor_events WHERE event_id = ?",
            (values[0],),
        ).fetchone()
        if row is None:
            raise sqlite3.IntegrityError("Advisor event insert did not produce a persisted row")
        return self._event_row_to_dict(row)

    def append_event(self, event: AdvisorEvent) -> dict[str, Any]:
        """Append one immutable event; matching retries return the original row, conflicts raise EventIdempotencyConflictError."""
        return self.append_events([event])[0]

    def append_events(self, events: Sequence[AdvisorEvent]) -> list[dict[str, Any]]:
        """Append a batch atomically, using the same connection and SQLite write lock."""
        if not events:
            return []
        with self._lock:
            if self.conn.in_transaction:
                raise RuntimeError("append_events cannot start inside an unrelated open transaction")
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                persisted = [self._append_event_on_connection(event) for event in events]
                self.conn.commit()
                return persisted
            except Exception:
                self.conn.rollback()
                raise

    def get_event(self, event_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM advisor_events WHERE event_id = ?",
                (str(event_id),),
            ).fetchone()
            return self._event_row_to_dict(row) if row is not None else None

    def list_events(
        self,
        *,
        limit: int = 100,
        before_sequence: int | None = None,
        event_type: str | None = None,
        aggregate_type: str | None = None,
        aggregate_id: str | None = None,
        correlation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= self.EVENT_PAGE_MAX:
            raise ValueError(f"event query limit must be between 1 and {self.EVENT_PAGE_MAX}")
        clauses: list[str] = []
        params: list[Any] = []
        for column, value in (
            ("event_type", event_type),
            ("aggregate_type", aggregate_type),
            ("aggregate_id", aggregate_id),
            ("correlation_id", correlation_id),
        ):
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        if before_sequence is not None:
            if isinstance(before_sequence, bool) or not isinstance(before_sequence, int) or before_sequence < 1:
                raise ValueError("before_sequence must be a positive integer")
            clauses.append("sequence < ?")
            params.append(before_sequence)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self.conn.execute(
                f"SELECT * FROM advisor_events {where_sql} ORDER BY sequence DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
            return [self._event_row_to_dict(row) for row in rows]

    def list_aggregate_events(
        self,
        aggregate_type: str,
        aggregate_id: str,
        *,
        limit: int = 100,
        after_sequence: int | None = None,
    ) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= self.EVENT_PAGE_MAX:
            raise ValueError(f"event query limit must be between 1 and {self.EVENT_PAGE_MAX}")
        clauses = ["aggregate_type = ?", "aggregate_id = ?"]
        params: list[Any] = [aggregate_type, aggregate_id]
        if after_sequence is not None:
            if isinstance(after_sequence, bool) or not isinstance(after_sequence, int) or after_sequence < 1:
                raise ValueError("after_sequence must be a positive integer")
            clauses.append("sequence > ?")
            params.append(after_sequence)
        where_sql = " AND ".join(clauses)
        with self._lock:
            rows = self.conn.execute(
                f"""
                SELECT * FROM advisor_events
                WHERE {where_sql}
                ORDER BY sequence ASC LIMIT ?
                """,
                (*params, limit),
            ).fetchall()
            return [self._event_row_to_dict(row) for row in rows]

    def checkpoint_wal(self, mode: str = "TRUNCATE") -> tuple[int, int, int]:
        """Run a SQLite WAL checkpoint (`PASSIVE`, `FULL`, `RESTART`, or `TRUNCATE`) under lock."""
        clean_mode = str(mode or "TRUNCATE").strip().upper()
        if clean_mode not in {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}:
            raise ValueError(f"Unsupported WAL checkpoint mode: {mode}")
        with self._lock:
            row = self.conn.execute(f"PRAGMA wal_checkpoint({clean_mode});").fetchone()
            if row is None:
                return (0, 0, 0)
            return (int(row[0] or 0), int(row[1] or 0), int(row[2] or 0))

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def has_signal(self, source_chat_id: str, source_message_id: str) -> bool:
        with self._lock:
            row = self.conn.execute(
                "SELECT 1 FROM advisor_signals WHERE source_chat_id = ? AND source_message_id = ?",
                (str(source_chat_id), str(source_message_id)),
            ).fetchone()
            return row is not None

    def record_signal(
        self,
        *,
        source_type: str,
        source_chat_id: str,
        source_message_id: str,
        raw_text: str,
        parsed_signal: ParsedSignal,
        grade: str,
        reject_reasons: list[str] | tuple[str, ...],
        market_snapshot: dict[str, Any],
        created_at_utc: datetime,
        expires_at_utc: datetime,
        source_chat_name: str = "",
    ) -> tuple[int, bool]:
        with self._lock, self.conn:
            cur = self.conn.execute(
                """
                INSERT OR IGNORE INTO advisor_signals (
                    source_type, source_chat_id, source_chat_name, source_message_id,
                    raw_text, parsed_json, symbol, direction, grade,
                    reject_reasons_json, market_snapshot_json, confidence,
                    created_at_utc, expires_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_type,
                    str(source_chat_id),
                    source_chat_name,
                    str(source_message_id),
                    raw_text,
                    json.dumps(parsed_signal.to_dict()),
                    parsed_signal.symbol,
                    parsed_signal.direction,
                    grade,
                    json.dumps(list(reject_reasons)),
                    json.dumps(market_snapshot),
                    float(parsed_signal.confidence),
                    to_iso_utc(created_at_utc),
                    to_iso_utc(expires_at_utc),
                ),
            )
            inserted = cur.rowcount > 0
            row = self.conn.execute(
                "SELECT id FROM advisor_signals WHERE source_chat_id = ? AND source_message_id = ?",
                (str(source_chat_id), str(source_message_id)),
            ).fetchone()
            signal_id = int(row["id"])
            if inserted:
                correlation_id = f"signal:{signal_id}"
                source_message_key = self._source_message_key(source_chat_id, source_message_id)
                event_base = {
                    "signal_id": signal_id,
                    "source_type": source_type,
                    "symbol": parsed_signal.symbol,
                    "direction": parsed_signal.direction,
                    "grade": grade,
                    "confidence": float(parsed_signal.confidence),
                    "created_at_utc": to_iso_utc(created_at_utc),
                    "expires_at_utc": to_iso_utc(expires_at_utc),
                }
                recorded_event = self._append_event_on_connection(AdvisorEvent(
                    event_type="advisor.signal.recorded.v1",
                    aggregate_type="signal",
                    aggregate_id=str(signal_id),
                    occurred_at_utc=created_at_utc,
                    source="advisor.storage",
                    actor="system",
                    correlation_id=correlation_id,
                    idempotency_key=f"signal:{source_message_key}:recorded",
                    payload=event_base,
                ))
                self._append_event_on_connection(AdvisorEvent(
                    event_type="advisor.signal.graded.v1",
                    aggregate_type="signal",
                    aggregate_id=str(signal_id),
                    occurred_at_utc=created_at_utc,
                    source="advisor.storage",
                    actor="system",
                    correlation_id=correlation_id,
                    causation_id=recorded_event["event_id"],
                    idempotency_key=f"signal:{source_message_key}:graded",
                    payload={
                        "signal_id": signal_id,
                        "grade": grade,
                        "reject_reasons": list(reject_reasons),
                        "confidence": float(parsed_signal.confidence),
                    },
                ))
            return signal_id, inserted

    def record_manual_card(
        self, card: ManualExecutionCard, signal_id: int, rendered_text: str
    ) -> str:
        with self._lock, self.conn:
            cur = self.conn.execute(
                """
                INSERT OR IGNORE INTO advisor_manual_cards (
                    card_id, signal_id, symbol, direction,
                    entry_low, entry_high, entry_ref, initial_stop,
                    sl_distance_pct, atr14_pct, suggested_leverage, est_liq_price,
                    equity_snapshot_usdt, risk_pct_applied, macro_size_mult,
                    funding_size_mult, warnings_json, risk_usdt,
                    full_notional_usdt, full_qty,
                    leg1_notional_usdt, leg1_qty, leg1_margin_usdt,
                    pyramid_legs_json, rendered_text,
                    created_at_utc, expires_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    card.card_id,
                    int(signal_id),
                    card.symbol,
                    card.direction,
                    float(card.entry_low),
                    float(card.entry_high),
                    float(card.entry_ref),
                    float(card.initial_stop),
                    float(card.sl_distance_pct),
                    float(card.atr14_pct),
                    float(card.suggested_leverage),
                    float(card.est_liq_price),
                    float(card.equity_snapshot_usdt),
                    float(card.risk_pct_applied),
                    float(card.macro_size_mult),
                    float(card.funding_size_mult),
                    json.dumps(list(card.warnings)),
                    float(card.risk_usdt),
                    float(card.full_notional_usdt),
                    float(card.full_qty),
                    float(card.leg1_notional_usdt),
                    float(card.leg1_qty),
                    float(card.leg1_margin_usdt),
                    json.dumps([leg.to_dict() for leg in card.pyramid_legs]),
                    rendered_text,
                    to_iso_utc(card.created_at_utc),
                    to_iso_utc(card.expires_at_utc),
                ),
            )
            if cur.rowcount > 0:
                self._append_event_on_connection(AdvisorEvent(
                    event_type="advisor.manual_card.created.v1",
                    aggregate_type="manual_card",
                    aggregate_id=card.card_id,
                    occurred_at_utc=card.created_at_utc,
                    source="advisor.storage",
                    actor="system",
                    correlation_id=f"signal:{signal_id}",
                    idempotency_key=f"manual-card:{card.card_id}:created",
                    payload={
                        "card_id": card.card_id,
                        "signal_id": int(signal_id),
                        "symbol": card.symbol,
                        "direction": card.direction,
                        "entry_low": float(card.entry_low),
                        "entry_high": float(card.entry_high),
                        "initial_stop": float(card.initial_stop),
                        "risk_usdt": float(card.risk_usdt),
                        "full_notional_usdt": float(card.full_notional_usdt),
                        "created_at_utc": to_iso_utc(card.created_at_utc),
                        "expires_at_utc": to_iso_utc(card.expires_at_utc),
                    },
                ))
        return card.card_id

    def mark_card_delivered(
        self, card_id: str, telegram_message_id: str | None, delivered_at_utc: datetime
    ) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                """
                UPDATE advisor_manual_cards
                SET delivered_to_telegram = 1, telegram_message_id = ?, delivered_at_utc = ?
                WHERE card_id = ?
                """,
                (telegram_message_id, to_iso_utc(delivered_at_utc), card_id),
            )

    def get_manual_card(self, card_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM advisor_manual_cards WHERE card_id = ? LIMIT 1",
                (str(card_id),),
            ).fetchone()
            return dict(row) if row is not None else None

    def record_intel_item(
        self,
        *,
        source_type: str,
        source_chat_id: str,
        source_message_id: str,
        source_url: str,
        ticker: str,
        bias: str,
        key_levels: list[str] | tuple[str, ...],
        timeframe: str,
        summary: str,
        parser_backend: str,
        raw_excerpt: str,
        created_at_utc: datetime,
        expires_at_utc: datetime,
    ) -> tuple[int, bool]:
        url_hash = hashlib.sha256(source_url.strip().encode("utf-8")).hexdigest()
        with self._lock, self.conn:
            cur = self.conn.execute(
                """
                INSERT OR IGNORE INTO advisor_intel_items (
                    source_type, source_chat_id, source_message_id, source_url,
                    canonical_url_hash, ticker, bias, key_levels_json,
                    timeframe, summary, parser_backend, raw_excerpt,
                    created_at_utc, expires_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_type,
                    str(source_chat_id),
                    str(source_message_id),
                    source_url,
                    url_hash,
                    ticker,
                    bias,
                    json.dumps(list(key_levels)),
                    timeframe,
                    summary,
                    parser_backend,
                    raw_excerpt,
                    to_iso_utc(created_at_utc),
                    to_iso_utc(expires_at_utc),
                ),
            )
            inserted = cur.rowcount > 0
            row = self.conn.execute(
                "SELECT id FROM advisor_intel_items WHERE source_chat_id = ? AND source_message_id = ?",
                (str(source_chat_id), str(source_message_id)),
            ).fetchone()
            intel_id = int(row["id"])
            if inserted:
                source_message_key = self._source_message_key(source_chat_id, source_message_id)
                self._append_event_on_connection(AdvisorEvent(
                    event_type="advisor.intel.recorded.v1",
                    aggregate_type="intel",
                    aggregate_id=str(intel_id),
                    occurred_at_utc=created_at_utc,
                    source="advisor.storage",
                    actor="system",
                    idempotency_key=f"intel:{source_message_key}:recorded",
                    payload={
                        "intel_id": intel_id,
                        "source_type": source_type,
                        "canonical_url_hash": url_hash,
                        "ticker": ticker,
                        "bias": bias,
                        "timeframe": timeframe,
                        "parser_backend": parser_backend,
                        "created_at_utc": to_iso_utc(created_at_utc),
                        "expires_at_utc": to_iso_utc(expires_at_utc),
                    },
                ))
            return intel_id, inserted

    def list_recent_signals(self, since_utc: datetime, now_utc: datetime) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT * FROM advisor_signals
                WHERE created_at_utc >= ? AND expires_at_utc > ?
                ORDER BY created_at_utc DESC, id DESC
                """,
                (to_iso_utc(since_utc), to_iso_utc(now_utc)),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_active_cards(self, now_utc: datetime) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT * FROM advisor_manual_cards
                WHERE expires_at_utc > ?
                ORDER BY created_at_utc DESC
                """,
                (to_iso_utc(now_utc),),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_active_intel(self, now_utc: datetime) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT * FROM advisor_intel_items
                WHERE expires_at_utc > ?
                ORDER BY ticker ASC, created_at_utc DESC
                """,
                (to_iso_utc(now_utc),),
            ).fetchall()
            return [dict(r) for r in rows]

    def purge_expired_raw_excerpts(self, cutoff_utc: datetime) -> int:
        with self._lock, self.conn:
            cur = self.conn.execute(
                """
                UPDATE advisor_intel_items
                SET raw_excerpt = ''
                WHERE created_at_utc < ? AND raw_excerpt != ''
                """,
                (to_iso_utc(cutoff_utc),),
            )
            return int(cur.rowcount)

    def has_sent_brief(self, brief_date_ict: str) -> bool:
        with self._lock:
            row = self.conn.execute(
                "SELECT 1 FROM advisor_briefs WHERE brief_date_ict = ? AND status = 'SENT'",
                (brief_date_ict,),
            ).fetchone()
            return row is not None

    def get_latest_brief(self) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM advisor_briefs ORDER BY id DESC LIMIT 1"
            ).fetchone()
            return dict(row) if row is not None else None

    def record_brief(
        self,
        *,
        brief_date_ict: str,
        scheduled_for_utc: datetime,
        sent_at_utc: datetime | None,
        status: str,
        market_snapshot: dict[str, Any],
        engine_snapshot: dict[str, Any],
        included_signal_ids: list[int] | tuple[int, ...],
        included_intel_ids: list[int] | tuple[int, ...],
        rendered_text: str,
        telegram_message_id: str | None = None,
        error_text: str | None = None,
    ) -> int:
        sent_iso = to_iso_utc(sent_at_utc) if sent_at_utc is not None else None
        sched_iso = to_iso_utc(scheduled_for_utc)
        occurred_at = sent_at_utc or scheduled_for_utc
        correlation_id = f"brief:{brief_date_ict}"
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self.conn.execute(
                    "SELECT id, status FROM advisor_briefs WHERE brief_date_ict = ?",
                    (brief_date_ict,),
                ).fetchone()
                if existing is not None:
                    brief_id = int(existing["id"])
                    if existing["status"] == "SENT":
                        self.conn.commit()
                        return brief_id
                    previous_status = str(existing["status"])
                    cur = self.conn.execute(
                        """
                        UPDATE advisor_briefs
                        SET scheduled_for_utc = ?, sent_at_utc = ?, status = ?,
                            market_snapshot_json = ?, engine_snapshot_json = ?,
                            included_signal_ids_json = ?, included_intel_ids_json = ?,
                            rendered_text = ?, telegram_message_id = ?, error_text = ?
                        WHERE brief_date_ict = ? AND status != 'SENT'
                        """,
                        (
                            sched_iso,
                            sent_iso,
                            status,
                            json.dumps(market_snapshot),
                            json.dumps(engine_snapshot),
                            json.dumps(list(included_signal_ids)),
                            json.dumps(list(included_intel_ids)),
                            rendered_text,
                            telegram_message_id,
                            error_text,
                            brief_date_ict,
                        ),
                    )
                    if cur.rowcount == 1 and previous_status != status:
                        prior_row = self.conn.execute(
                            """
                            SELECT COUNT(*) AS cnt FROM advisor_events
                            WHERE aggregate_type = 'brief'
                              AND aggregate_id = ?
                              AND event_type = 'advisor.brief.delivery_status_changed.v1'
                            """,
                            (str(brief_id),),
                        ).fetchone()
                        prior_changes = int(prior_row["cnt"]) if prior_row is not None else 0
                        idem_key = (
                            f"brief:{brief_date_ict}:status:SENT"
                            if status == "SENT"
                            else f"brief:{brief_date_ict}:transition:{prior_changes + 1}:{previous_status}:{status}"
                        )
                        self._append_event_on_connection(AdvisorEvent(
                            event_type="advisor.brief.delivery_status_changed.v1",
                            aggregate_type="brief",
                            aggregate_id=str(brief_id),
                            occurred_at_utc=occurred_at,
                            source="advisor.storage",
                            actor="system",
                            correlation_id=correlation_id,
                            idempotency_key=idem_key,
                            payload={
                                "brief_id": brief_id,
                                "brief_date_ict": brief_date_ict,
                                "previous_status": previous_status,
                                "status": status,
                                "scheduled_for_utc": sched_iso,
                                "sent_at_utc": sent_iso,
                            },
                        ))
                    self.conn.commit()
                    return brief_id

                cur = self.conn.execute(
                    """
                    INSERT INTO advisor_briefs (
                        brief_date_ict, scheduled_for_utc, sent_at_utc, status,
                        market_snapshot_json, engine_snapshot_json,
                        included_signal_ids_json, included_intel_ids_json,
                        rendered_text, telegram_message_id, error_text
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        brief_date_ict,
                        sched_iso,
                        sent_iso,
                        status,
                        json.dumps(market_snapshot),
                        json.dumps(engine_snapshot),
                        json.dumps(list(included_signal_ids)),
                        json.dumps(list(included_intel_ids)),
                        rendered_text,
                        telegram_message_id,
                        error_text,
                    ),
                )
                brief_id = int(cur.lastrowid or 0)
                generated_event = self._append_event_on_connection(AdvisorEvent(
                    event_type="advisor.brief.generated.v1",
                    aggregate_type="brief",
                    aggregate_id=str(brief_id),
                    occurred_at_utc=occurred_at,
                    source="advisor.storage",
                    actor="system",
                    correlation_id=correlation_id,
                    idempotency_key=f"brief:{brief_date_ict}:generated",
                    payload={
                        "brief_id": brief_id,
                        "brief_date_ict": brief_date_ict,
                        "previous_status": None,
                        "status": status,
                        "scheduled_for_utc": sched_iso,
                        "sent_at_utc": sent_iso,
                    },
                ))
                if status in {"SENT", "FAILED"}:
                    delivery_key = (
                        f"brief:{brief_date_ict}:status:SENT"
                        if status == "SENT"
                        else f"brief:{brief_date_ict}:transition:1:NONE:{status}"
                    )
                    self._append_event_on_connection(AdvisorEvent(
                        event_type="advisor.brief.delivery_status_changed.v1",
                        aggregate_type="brief",
                        aggregate_id=str(brief_id),
                        occurred_at_utc=occurred_at,
                        source="advisor.storage",
                        actor="system",
                        correlation_id=correlation_id,
                        causation_id=generated_event["event_id"],
                        idempotency_key=delivery_key,
                        payload={
                            "brief_id": brief_id,
                            "brief_date_ict": brief_date_ict,
                            "previous_status": None,
                            "status": status,
                            "scheduled_for_utc": sched_iso,
                            "sent_at_utc": sent_iso,
                        },
                    ))
                self.conn.commit()
                return brief_id
            except Exception:
                if self.conn.in_transaction:
                    self.conn.rollback()
                raise

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self.conn.execute(
                "SELECT value_json FROM advisor_kv_state WHERE key = ?",
                (key,),
            ).fetchone()
            return json.loads(row["value_json"]) if row is not None else default

    def set_kv(self, key: str, value: Any, now_utc: datetime) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                """
                INSERT INTO advisor_kv_state (key, value_json, updated_at_utc)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (key, json.dumps(value), to_iso_utc(now_utc)),
            )

    def delete_kv(self, key: str) -> None:
        with self._lock, self.conn:
            self.conn.execute("DELETE FROM advisor_kv_state WHERE key = ?", (key,))

    def set_pending_grade(
        self,
        chat_id: str,
        payload: Mapping[str, Any],
        *,
        now_utc: datetime,
        ttl_minutes: int = PENDING_GRADE_TTL_MINUTES,
    ) -> dict[str, Any]:
        ts = now_utc.astimezone(timezone.utc)
        expires = ts + timedelta(minutes=max(1, int(ttl_minutes)))
        record = dict(payload)
        record["created_at_utc"] = to_iso_utc(ts)
        record["expires_at_utc"] = to_iso_utc(expires)
        self.set_kv(pending_grade_kv_key(chat_id), record, ts)
        return record

    def get_pending_grade_status(
        self,
        chat_id: str,
        *,
        now_utc: datetime,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Return (active_payload, was_expired) for pending_grade:<chat_id>."""
        key = pending_grade_kv_key(chat_id)
        with self._lock:
            raw = self.get_kv(key)
            if not isinstance(raw, dict):
                return None, False
            exp_raw = raw.get("expires_at_utc")
            if not exp_raw:
                self.delete_kv(key)
                return None, False
            try:
                exp_dt = parse_iso_utc(str(exp_raw))
            except ValueError:
                self.delete_kv(key)
                return None, False
            if exp_dt <= now_utc.astimezone(timezone.utc):
                self.delete_kv(key)
                return None, True
            return dict(raw), False

    def get_pending_grade(self, chat_id: str, *, now_utc: datetime) -> dict[str, Any] | None:
        payload, _ = self.get_pending_grade_status(chat_id, now_utc=now_utc)
        return payload

    def consume_pending_grade(
        self,
        chat_id: str,
        *,
        now_utc: datetime,
    ) -> tuple[dict[str, Any] | None, bool]:
        """Atomically read, expiry-check, and delete pending_grade:<chat_id> in BEGIN IMMEDIATE."""
        key = pending_grade_kv_key(chat_id)
        now_dt = now_utc.astimezone(timezone.utc)
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                row = self.conn.execute(
                    "SELECT value_json FROM advisor_kv_state WHERE key = ?",
                    (key,),
                ).fetchone()
                if row is None:
                    self.conn.commit()
                    return None, False
                try:
                    raw = json.loads(row["value_json"])
                except Exception:
                    self.conn.execute("DELETE FROM advisor_kv_state WHERE key = ?", (key,))
                    self.conn.commit()
                    return None, False
                self.conn.execute("DELETE FROM advisor_kv_state WHERE key = ?", (key,))
                if not isinstance(raw, dict):
                    self.conn.commit()
                    return None, False
                exp_raw = raw.get("expires_at_utc")
                if not exp_raw:
                    self.conn.commit()
                    return None, False
                try:
                    exp_dt = parse_iso_utc(str(exp_raw))
                except ValueError:
                    self.conn.commit()
                    return None, False
                if exp_dt <= now_dt:
                    self.conn.commit()
                    return None, True
                self.conn.commit()
                return dict(raw), False
            except Exception:
                if self.conn.in_transaction:
                    self.conn.rollback()
                raise

    def restore_pending_grade(
        self,
        chat_id: str,
        record: Mapping[str, Any],
        *,
        now_utc: datetime,
    ) -> None:
        """Restore a consumed pending_grade:<chat_id> record without overwriting a newer one."""
        key = pending_grade_kv_key(chat_id)
        ts = now_utc.astimezone(timezone.utc)
        with self._lock, self.conn:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO advisor_kv_state (key, value_json, updated_at_utc)
                VALUES (?, ?, ?)
                """,
                (key, json.dumps(dict(record)), to_iso_utc(ts)),
            )

    def clear_pending_grade(self, chat_id: str) -> None:
        self.delete_kv(pending_grade_kv_key(chat_id))

    def update_kv_atomic(
        self,
        key: str,
        mutator: Callable[[Any], Any],
        now_utc: datetime | None = None,
    ) -> Any:
        ts = now_utc or datetime.now(tz=timezone.utc)
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                row = self.conn.execute(
                    "SELECT value_json FROM advisor_kv_state WHERE key = ?",
                    (key,),
                ).fetchone()
                current = json.loads(row["value_json"]) if row is not None else None
                updated = mutator(current)
                self.conn.execute(
                    """
                    INSERT INTO advisor_kv_state (key, value_json, updated_at_utc)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (key, json.dumps(updated), to_iso_utc(ts)),
                )
                self.conn.commit()
                return updated
            except Exception:
                self.conn.rollback()
                raise

    def record_notified_advisor_open(
        self,
        position: Mapping[str, Any],
        now_utc: datetime | None = None,
    ) -> None:
        position_id = str(position.get("position_id", "")).strip()
        if not position_id:
            return
        ts = now_utc or datetime.now(tz=timezone.utc)
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                row = self.conn.execute(
                    "SELECT value_json FROM advisor_kv_state WHERE key = ?",
                    (OPEN_BOOK_WATCHER_KV_KEY,),
                ).fetchone()
                current = json.loads(row["value_json"]) if row is not None else None
                if not isinstance(current, dict) or not current.get("initialized"):
                    self.conn.rollback()
                    return
                state = dict(current)
                advisor_open = dict(state.get("advisor_open") or {})
                advisor_open[position_id] = {
                    "position_id": position_id,
                    "card_id": str(position.get("card_id", "")),
                    "symbol": str(position.get("symbol", "")),
                    "direction": str(position.get("direction", "LONG")),
                    "legs_filled": int(position.get("legs_filled", 1) or 1),
                    "entry_price": float(position.get("entry_price", 0.0) or 0.0),
                    "initial_stop": float(position.get("initial_stop", 0.0) or 0.0),
                    "trail_stop": float(
                        position.get("trail_stop", position.get("initial_stop", 0.0)) or 0.0
                    ),
                    "leverage": float(position.get("leverage", 5.0) or 5.0),
                    "notional_usdt": float(position.get("notional_usdt", 0.0) or 0.0),
                    "margin_allocated_usdt": float(
                        position.get("margin_allocated_usdt", 0.0) or 0.0
                    ),
                    "risk_usdt": float(position.get("risk_usdt", 0.0) or 0.0),
                    "take_profit": AdvisorDB._extract_take_profit(
                        {"take_profit": position.get("take_profit")}
                    ),
                }
                state["advisor_open"] = advisor_open
                self.conn.execute(
                    """
                    INSERT INTO advisor_kv_state (key, value_json, updated_at_utc)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (OPEN_BOOK_WATCHER_KV_KEY, json.dumps(state), to_iso_utc(ts)),
                )
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise

    def get_daily_llm_count(self, date_utc: str) -> int:
        with self._lock:
            val = self.get_kv(f"llm_daily:{date_utc}", 0)
            return int(val or 0)

    def increment_daily_llm_count(self, date_utc: str, now_utc: datetime | None = None) -> int:
        with self._lock:
            count = self.get_daily_llm_count(date_utc) + 1
            self.set_kv(f"llm_daily:{date_utc}", count, now_utc or datetime.now(tz=timezone.utc))
            return count

    def check_and_record_chat_rate(
        self, chat_id: str, *, now_ts: float, max_per_hour: int = 10
    ) -> bool:
        with self._lock:
            key = f"chat_rate:{chat_id}"
            timestamps = [float(t) for t in (self.get_kv(key, []) or []) if (now_ts - float(t)) < 3600.0]
            if len(timestamps) >= max_per_hour:
                self.set_kv(key, timestamps, datetime.fromtimestamp(now_ts, tz=timezone.utc))
                return False
            timestamps.append(now_ts)
            self.set_kv(key, timestamps, datetime.fromtimestamp(now_ts, tz=timezone.utc))
            return True

    @staticmethod
    def _extract_take_profit(parsed_json: Any) -> float | None:
        if not parsed_json:
            return None
        try:
            data = json.loads(parsed_json) if isinstance(parsed_json, str) else parsed_json
            if not isinstance(data, Mapping):
                return None
            raw_tp = data.get("take_profit")
            if raw_tp is None or isinstance(raw_tp, bool):
                return None
            val = float(raw_tp)
            return val if math.isfinite(val) and val > 0.0 else None
        except Exception:
            return None

    _PAPER_POSITION_SELECT = (
        "SELECT p.*, s.parsed_json AS signal_parsed_json "
        "FROM advisor_paper_positions p "
        "LEFT JOIN advisor_signals s ON s.id = p.signal_id"
    )

    def _select_paper_position_by_id(self, position_id: str) -> sqlite3.Row | None:
        return self.conn.execute(
            f"{self._PAPER_POSITION_SELECT} WHERE p.position_id = ?",
            (position_id,),
        ).fetchone()

    @staticmethod
    def _row_to_paper_position(row: sqlite3.Row) -> dict[str, Any]:
        cols = row.keys()
        take_profit = (
            AdvisorDB._extract_take_profit(row["signal_parsed_json"])
            if "signal_parsed_json" in cols
            else None
        )
        return {
            "position_id": str(row["position_id"]),
            "card_id": str(row["card_id"]),
            "signal_id": int(row["signal_id"]) if row["signal_id"] is not None else None,
            "symbol": str(row["symbol"]),
            "direction": str(row["direction"]),
            "status": str(row["status"]),
            "entry_price": float(row["entry_price"]),
            "initial_stop": float(row["initial_stop"]),
            "trail_stop": (
                float(row["trail_stop"])
                if row["trail_stop"] is not None
                else float(row["initial_stop"])
            ),
            "extreme_price": (
                float(row["extreme_price"])
                if ("extreme_price" in cols and row["extreme_price"] is not None)
                else float(row["entry_price"])
            ),
            "last_trail_bar_ms": (
                int(row["last_trail_bar_ms"])
                if ("last_trail_bar_ms" in cols and row["last_trail_bar_ms"] is not None)
                else None
            ),
            "est_liq_price": float(row["est_liq_price"]),
            "leverage": float(row["leverage"]),
            "legs_filled": int(row["legs_filled"]),
            "pyramid_legs": json.loads(row["pyramid_legs_json"]),
            "qty": float(row["qty"]),
            "notional_usdt": float(row["notional_usdt"]),
            "margin_allocated_usdt": float(row["margin_allocated_usdt"]),
            "risk_usdt": float(row["risk_usdt"]),
            "fees_paid_usdt": float(row["fees_paid_usdt"]),
            "funding_paid_usdt": (
                float(row["funding_paid_usdt"])
                if ("funding_paid_usdt" in cols and row["funding_paid_usdt"] is not None)
                else 0.0
            ),
            "last_funding_ms": (
                int(row["last_funding_ms"])
                if ("last_funding_ms" in cols and row["last_funding_ms"] is not None)
                else None
            ),
            "opened_at_utc": str(row["opened_at_utc"]),
            "closed_at_utc": str(row["closed_at_utc"]) if row["closed_at_utc"] is not None else None,
            "exit_price": float(row["exit_price"]) if row["exit_price"] is not None else None,
            "exit_reason": (
                str(row["exit_reason"])
                if ("exit_reason" in cols and row["exit_reason"] is not None)
                else None
            ),
            "realized_pnl_usdt": (
                float(row["realized_pnl_usdt"]) if row["realized_pnl_usdt"] is not None else None
            ),
            "realized_r_multiple": (
                float(row["realized_r_multiple"]) if row["realized_r_multiple"] is not None else None
            ),
            "take_profit": take_profit,
        }

    def approve_card_to_paper(
        self,
        card_id: str,
        *,
        fill_price: float | None = None,
        opened_at_utc: datetime | None = None,
    ) -> dict[str, Any]:
        now_dt = opened_at_utc or datetime.now(tz=timezone.utc)
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                card = self.conn.execute(
                    "SELECT * FROM advisor_manual_cards WHERE card_id = ?",
                    (card_id,),
                ).fetchone()
                if card is None:
                    raise KeyError(f"Manual execution card not found: {card_id}")

                exp_dt = datetime.fromisoformat(str(card["expires_at_utc"]).replace("Z", "+00:00"))
                if exp_dt <= now_dt:
                    raise ValueError(f"Manual execution card {card_id} has expired")

                existing = self.conn.execute(
                    "SELECT 1 FROM advisor_paper_positions WHERE card_id = ?",
                    (card_id,),
                ).fetchone()
                if existing is not None:
                    raise ValueError(f"Manual execution card {card_id} is already in the paper book")

                dup_symbol = self.conn.execute(
                    "SELECT position_id FROM advisor_paper_positions WHERE symbol = ? AND status = 'OPEN' LIMIT 1",
                    (str(card["symbol"]),),
                ).fetchone()
                if dup_symbol is not None:
                    raise ValueError(
                        f"An open Advisor paper position already exists for {card['symbol']}"
                    )

                resolved_fill = (
                    float(fill_price)
                    if (fill_price is not None and float(fill_price) > 0.0)
                    else float(card["entry_ref"])
                )
                if resolved_fill <= 0.0:
                    raise ValueError("Resolved entry fill price must be positive")

                direction = str(card["direction"])
                initial_stop = float(card["initial_stop"])
                if (direction == "LONG" and resolved_fill <= initial_stop) or (
                    direction == "SHORT" and resolved_fill >= initial_stop
                ):
                    raise ValueError(
                        f"Fill price {resolved_fill} already breached initial stop {initial_stop}"
                    )

                notional = float(card["leg1_notional_usdt"] or 0.0)
                if notional <= 0.0:
                    notional = float(card["full_notional_usdt"]) * 0.5
                leverage = max(1.0, float(card["suggested_leverage"]))
                qty = notional / resolved_fill
                margin = notional / leverage
                fees = notional * ADVISOR_SIDE_FRICTION
                position_id = f"pos-{str(card['symbol']).lower()}-{uuid.uuid4().hex[:10]}"

                try:
                    self.conn.execute(
                        """
                        INSERT INTO advisor_paper_positions (
                            position_id, card_id, signal_id, symbol, direction, status,
                            entry_price, initial_stop, trail_stop, extreme_price, est_liq_price, leverage,
                            legs_filled, pyramid_legs_json, qty, notional_usdt,
                            margin_allocated_usdt, risk_usdt, fees_paid_usdt, opened_at_utc
                        ) VALUES (?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            position_id,
                            str(card["card_id"]),
                            card["signal_id"],
                            str(card["symbol"]),
                            str(card["direction"]),
                            resolved_fill,
                            float(card["initial_stop"]),
                            float(card["initial_stop"]),
                            resolved_fill,
                            float(card["est_liq_price"]),
                            leverage,
                            str(card["pyramid_legs_json"]),
                            qty,
                            notional,
                            margin,
                            float(card["risk_usdt"]),
                            fees,
                            to_iso_utc(now_dt),
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    raise ValueError(f"Duplicate open position or card: {exc}") from exc

                created = self._select_paper_position_by_id(position_id)
                assert created is not None
                result = self._row_to_paper_position(created)
                self._append_event_on_connection(AdvisorEvent(
                    event_type="advisor.paper_position.opened.v1",
                    aggregate_type="paper_position",
                    aggregate_id=position_id,
                    occurred_at_utc=now_dt,
                    source="advisor.storage",
                    actor="system",
                    correlation_id=self._paper_position_correlation_id(result, position_id),
                    idempotency_key=f"paper-position:{position_id}:opened",
                    payload={
                        "position_id": position_id,
                        "card_id": card_id,
                        "signal_id": int(card["signal_id"]) if card["signal_id"] is not None else None,
                        "symbol": result["symbol"],
                        "direction": result["direction"],
                        "entry_price": result["entry_price"],
                        "initial_stop": result["initial_stop"],
                        "qty": result["qty"],
                        "notional_usdt": result["notional_usdt"],
                        "risk_usdt": result["risk_usdt"],
                        "opened_at_utc": result["opened_at_utc"],
                    },
                ))
                self.conn.commit()
                return result
            except Exception:
                self.conn.rollback()
                raise

    @staticmethod
    def _normalize_watch_chat(raw_chat: str) -> str:
        cleaned = str(raw_chat or "").strip()
        if (
            not cleaned
            or len(cleaned) > 128
            or any(ord(ch) < 32 or ch.isspace() for ch in cleaned)
        ):
            raise ValueError(
                "Enter a numeric Telegram chat ID (e.g. -1001234567890) or valid @username (5-32 chars)"
            )
        if re.fullmatch(r"-?\d{4,20}", cleaned):
            return cleaned
        tme_match = re.fullmatch(
            r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/([^/?#]+)/?",
            cleaned,
            re.IGNORECASE,
        )
        if tme_match:
            slug = tme_match.group(1)
            if slug.startswith("+") or slug.lower() in {"joinchat", "c"}:
                raise ValueError(
                    "Private Telegram links cannot be watched by URL — enter the numeric chat ID (e.g. -1001234567890) instead"
                )
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", slug):
                return f"@{slug}"
            raise ValueError(
                "Enter a numeric Telegram chat ID (e.g. -1001234567890) or valid @username (5-32 chars)"
            )
        user_match = re.fullmatch(r"@([A-Za-z][A-Za-z0-9_]{4,31})", cleaned)
        if user_match:
            return f"@{user_match.group(1)}"
        raise ValueError(
            "Enter a numeric Telegram chat ID (e.g. -1001234567890) or valid @username (5-32 chars)"
        )

    @staticmethod
    def _watch_chat_key(item: str) -> str:
        if re.fullmatch(r"-?\d+", item):
            return item
        return item.lstrip("@").lower()

    def get_watch_chats(self, fallback: Sequence[str] = ()) -> list[str]:
        stored = self.get_kv(TELETHON_WATCH_CHATS_KV_KEY)
        if isinstance(stored, list):
            return [str(x).strip() for x in stored if str(x).strip()]
        return [str(x).strip() for x in fallback if str(x).strip()]

    def add_watch_chat(
        self,
        raw_chat: str,
        *,
        fallback: Sequence[str] = (),
        now_utc: datetime | None = None,
    ) -> list[str]:
        cleaned = self._normalize_watch_chat(raw_chat)
        target_key = self._watch_chat_key(cleaned)

        def _mut(current: Any) -> list[str]:
            base = (
                [str(x).strip() for x in current if str(x).strip()]
                if isinstance(current, list)
                else [str(x).strip() for x in fallback if str(x).strip()]
            )
            if any(self._watch_chat_key(item) == target_key for item in base):
                return base
            return [*base, cleaned]

        return list(self.update_kv_atomic(TELETHON_WATCH_CHATS_KV_KEY, _mut, now_utc=now_utc))

    def remove_watch_chat(
        self,
        raw_chat: str,
        *,
        fallback: Sequence[str] = (),
        now_utc: datetime | None = None,
    ) -> list[str]:
        raw_str = str(raw_chat or "").strip()
        if not raw_str or any(ord(ch) < 32 or ch.isspace() for ch in raw_str):
            raise ValueError(
                "Enter a numeric Telegram chat ID (e.g. -1001234567890) or valid @username (5-32 chars)"
            )
        try:
            cleaned = self._normalize_watch_chat(raw_str)
        except ValueError:
            cleaned = raw_str
        target_key = self._watch_chat_key(cleaned)

        def _mut(current: Any) -> list[str]:
            base = (
                [str(x).strip() for x in current if str(x).strip()]
                if isinstance(current, list)
                else [str(x).strip() for x in fallback if str(x).strip()]
            )
            return [item for item in base if self._watch_chat_key(item) != target_key]

        return list(self.update_kv_atomic(TELETHON_WATCH_CHATS_KV_KEY, _mut, now_utc=now_utc))

    def list_open_paper_positions(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                f"{self._PAPER_POSITION_SELECT} WHERE p.status = 'OPEN' ORDER BY p.opened_at_utc DESC"
            ).fetchall()
            return [self._row_to_paper_position(row) for row in rows]

    def get_paper_position(self, position_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._select_paper_position_by_id(str(position_id))
            return self._row_to_paper_position(row) if row is not None else None

    def get_open_paper_position_by_symbol(self, symbol: str) -> dict[str, Any] | None:
        clean_sym = str(symbol or "").upper().strip()
        with self._lock:
            row = self.conn.execute(
                f"{self._PAPER_POSITION_SELECT} WHERE p.symbol = ? AND p.status = 'OPEN' LIMIT 1",
                (clean_sym,),
            ).fetchone()
            return self._row_to_paper_position(row) if row is not None else None

    def list_closed_paper_positions(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                f"{self._PAPER_POSITION_SELECT} WHERE p.status != 'OPEN' ORDER BY p.closed_at_utc DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [self._row_to_paper_position(row) for row in rows]

    def sum_advisor_realized_pnl(self) -> float:
        with self._lock:
            row = self.conn.execute(
                "SELECT COALESCE(SUM(realized_pnl_usdt), 0.0) AS total_pnl FROM advisor_paper_positions WHERE status != 'OPEN'"
            ).fetchone()
            return float(row["total_pnl"] or 0.0) if row is not None else 0.0

    def add_pyramid_leg(
        self,
        position_id: str,
        *,
        fill_price: float | None = None,
        expected_leg: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                row = self.conn.execute(
                    "SELECT * FROM advisor_paper_positions WHERE position_id = ?",
                    (position_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(f"Advisor paper position not found: {position_id}")
                if str(row["status"]) != "OPEN":
                    raise ValueError(f"Position {position_id} is not OPEN")

                legs_filled = int(row["legs_filled"])
                if expected_leg is not None and int(expected_leg) != legs_filled + 1:
                    raise ValueError(
                        f"Expected Leg {expected_leg} but position is currently on Leg {legs_filled}"
                    )
                if legs_filled >= 3:
                    raise ValueError(f"Position {position_id} already has all 3 legs filled")

                legs = json.loads(str(row["pyramid_legs_json"]))
                next_leg_num = legs_filled + 1
                next_leg = next(
                    (leg for leg in legs if int(leg.get("leg_num", 0)) == next_leg_num),
                    legs[legs_filled] if legs_filled < len(legs) else None,
                )
                if next_leg is None:
                    raise ValueError(f"No pyramid leg definition found for leg {next_leg_num}")

                resolved_fill = (
                    float(fill_price)
                    if fill_price is not None
                    else float(next_leg["price"])
                )
                if not math.isfinite(resolved_fill) or resolved_fill <= 0.0:
                    raise ValueError("Resolved leg fill price must be positive")

                add_notional = float(next_leg["notional_usdt"])
                add_qty = add_notional / resolved_fill
                leverage = max(1.0, float(row["leverage"]))
                add_margin = add_notional / leverage
                add_fees = add_notional * ADVISOR_SIDE_FRICTION

                old_qty = float(row["qty"])
                old_entry = float(row["entry_price"])
                new_qty = old_qty + add_qty
                new_entry = ((old_entry * old_qty) + (resolved_fill * add_qty)) / new_qty

                cur = self.conn.execute(
                    """
                    UPDATE advisor_paper_positions
                    SET entry_price = ?,
                        legs_filled = ?,
                        qty = ?,
                        notional_usdt = notional_usdt + ?,
                        margin_allocated_usdt = margin_allocated_usdt + ?,
                        fees_paid_usdt = fees_paid_usdt + ?
                    WHERE position_id = ? AND status = 'OPEN' AND legs_filled = ?
                    """,
                    (
                        new_entry,
                        next_leg_num,
                        new_qty,
                        add_notional,
                        add_margin,
                        add_fees,
                        position_id,
                        legs_filled,
                    ),
                )
                if cur.rowcount != 1:
                    raise ValueError(f"Position {position_id} state changed concurrently")
                updated = self._select_paper_position_by_id(position_id)
                assert updated is not None
                result = self._row_to_paper_position(updated)
                self._append_event_on_connection(AdvisorEvent(
                    event_type="advisor.paper_position.updated.v1",
                    aggregate_type="paper_position",
                    aggregate_id=position_id,
                    occurred_at_utc=datetime.now(timezone.utc),
                    source="advisor.storage",
                    actor="system",
                    correlation_id=self._paper_position_correlation_id(result, position_id),
                    idempotency_key=f"paper-position:{position_id}:leg:{next_leg_num}",
                    payload={
                        "position_id": position_id,
                        "change": "PYRAMID_LEG_FILLED",
                        "legs_filled": result["legs_filled"],
                        "fill_price": resolved_fill,
                        "entry_price": result["entry_price"],
                        "qty": result["qty"],
                        "notional_usdt": result["notional_usdt"],
                        "margin_allocated_usdt": result["margin_allocated_usdt"],
                        "fees_paid_usdt": result["fees_paid_usdt"],
                    },
                ))
                self.conn.commit()
                return result
            except Exception:
                self.conn.rollback()
                raise

    def update_paper_position_trail(
        self,
        position_id: str,
        *,
        extreme_price: float,
        trail_stop: float,
        last_trail_bar_ms: int | None = None,
    ) -> dict[str, Any] | None:
        ext = float(extreme_price)
        stop = float(trail_stop)
        if not math.isfinite(ext) or ext <= 0.0:
            raise ValueError("extreme_price must be positive and finite")
        if not math.isfinite(stop) or stop <= 0.0:
            raise ValueError("trail_stop must be positive and finite")

        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                row = self.conn.execute(
                    "SELECT * FROM advisor_paper_positions WHERE position_id = ?",
                    (position_id,),
                ).fetchone()
                if row is None or str(row["status"]) != "OPEN":
                    self.conn.commit()
                    return None

                direction = str(row["direction"]).upper()
                initial_stop = float(row["initial_stop"])
                cur_extreme = (
                    float(row["extreme_price"])
                    if row["extreme_price"] is not None
                    else float(row["entry_price"])
                )
                cur_trail = (
                    float(row["trail_stop"])
                    if row["trail_stop"] is not None
                    else initial_stop
                )

                if direction == "SHORT":
                    next_extreme = min(cur_extreme, ext)
                    next_trail = min(cur_trail, initial_stop, stop)
                else:
                    next_extreme = max(cur_extreme, ext)
                    next_trail = max(cur_trail, initial_stop, stop)

                existing_bar_ms = row["last_trail_bar_ms"]
                if last_trail_bar_ms is not None:
                    prev_bar = int(existing_bar_ms) if existing_bar_ms is not None else 0
                    next_bar_ms: int | None = max(prev_bar, int(last_trail_bar_ms))
                else:
                    next_bar_ms = int(existing_bar_ms) if existing_bar_ms is not None else None

                cur = self.conn.execute(
                    """
                    UPDATE advisor_paper_positions
                    SET extreme_price = ?,
                        trail_stop = ?,
                        last_trail_bar_ms = ?
                    WHERE position_id = ? AND status = 'OPEN'
                    """,
                    (next_extreme, next_trail, next_bar_ms, position_id),
                )
                if cur.rowcount != 1:
                    raise ValueError(f"Position {position_id} state changed concurrently")
                updated = self._select_paper_position_by_id(position_id)
                assert updated is not None
                result = self._row_to_paper_position(updated)
                if next_extreme != cur_extreme or next_trail != cur_trail:
                    trail_key = (
                        f"paper-position:{position_id}:trail:{next_extreme:.17g}:{next_trail:.17g}"
                    )
                    self._append_event_on_connection(AdvisorEvent(
                        event_type="advisor.paper_position.updated.v1",
                        aggregate_type="paper_position",
                        aggregate_id=position_id,
                        occurred_at_utc=datetime.now(timezone.utc),
                        source="advisor.storage",
                        actor="system",
                        correlation_id=self._paper_position_correlation_id(result, position_id),
                        idempotency_key=trail_key,
                        payload={
                            "position_id": position_id,
                            "change": "TRAIL_UPDATED",
                            "extreme_price": next_extreme,
                            "trail_stop": next_trail,
                            "last_trail_bar_ms": next_bar_ms,
                        },
                    ))
                self.conn.commit()
                return result
            except Exception:
                self.conn.rollback()
                raise

    def apply_paper_position_funding(
        self,
        position_id: str,
        *,
        funding_delta_usdt: float,
        last_funding_ms: int,
        expected_last_funding_ms: int | None,
    ) -> dict[str, Any] | None:
        delta = float(funding_delta_usdt)
        next_ms = int(last_funding_ms)
        if not math.isfinite(delta):
            raise ValueError("funding_delta_usdt must be finite")
        if next_ms <= 0:
            raise ValueError("last_funding_ms must be positive")
        expected_val = int(expected_last_funding_ms) if expected_last_funding_ms is not None else 0
        if next_ms <= expected_val:
            raise ValueError("last_funding_ms must advance past expected_last_funding_ms")

        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self.conn.execute(
                    """
                    UPDATE advisor_paper_positions
                    SET funding_paid_usdt = funding_paid_usdt + ?,
                        last_funding_ms = ?
                    WHERE position_id = ? AND status = 'OPEN' AND COALESCE(last_funding_ms, 0) = ?
                    """,
                    (delta, next_ms, position_id, expected_val),
                )
                if cur.rowcount != 1:
                    self.conn.rollback()
                    return None
                updated = self._select_paper_position_by_id(position_id)
                result = self._row_to_paper_position(updated) if updated is not None else None
                if result is not None:
                    self._append_event_on_connection(AdvisorEvent(
                        event_type="advisor.paper_position.updated.v1",
                        aggregate_type="paper_position",
                        aggregate_id=position_id,
                        occurred_at_utc=datetime.now(timezone.utc),
                        source="advisor.storage",
                        actor="system",
                        correlation_id=self._paper_position_correlation_id(result, position_id),
                        idempotency_key=f"paper-position:{position_id}:funding:{next_ms}",
                        payload={
                            "position_id": position_id,
                            "change": "FUNDING_APPLIED",
                            "funding_delta_usdt": delta,
                            "funding_paid_usdt": result["funding_paid_usdt"],
                            "last_funding_ms": next_ms,
                        },
                    ))
                self.conn.commit()
                return result
            except Exception:
                self.conn.rollback()
                raise

    def close_paper_position(
        self,
        position_id: str,
        *,
        exit_price: float,
        status: str = "CLOSED_MANUAL",
        exit_reason: str | None = None,
        closed_at_utc: datetime | None = None,
    ) -> dict[str, Any]:
        default_exit_reasons = {
            "CLOSED_TP": "TAKE_PROFIT",
            "CLOSED_TRAIL": "CHANDELIER_TRAIL",
            "CLOSED_SL": "STOP_LOSS",
            "CLOSED_LIQ": "CLOSED_LIQ",
            "CLOSED_MANUAL": "CLOSED_MANUAL",
        }
        if status not in default_exit_reasons:
            raise ValueError(f"Invalid closed status: {status}")
        resolved_exit = float(exit_price)
        if not math.isfinite(resolved_exit) or resolved_exit <= 0.0:
            raise ValueError("exit_price must be positive")
        resolved_reason = (
            str(exit_reason).strip().upper()
            if exit_reason is not None and str(exit_reason).strip()
            else default_exit_reasons[status]
        )
        now_dt = closed_at_utc or datetime.now(tz=timezone.utc)

        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                row = self.conn.execute(
                    "SELECT * FROM advisor_paper_positions WHERE position_id = ?",
                    (position_id,),
                ).fetchone()
                if row is None:
                    raise KeyError(f"Advisor paper position not found: {position_id}")
                if str(row["status"]) != "OPEN":
                    raise ValueError(f"Position {position_id} is already closed ({row['status']})")

                qty = float(row["qty"])
                entry = float(row["entry_price"])
                risk_usdt = float(row["risk_usdt"])
                exit_fees = resolved_exit * qty * ADVISOR_SIDE_FRICTION
                total_fees = float(row["fees_paid_usdt"]) + exit_fees
                funding_paid = (
                    float(row["funding_paid_usdt"])
                    if ("funding_paid_usdt" in row.keys() and row["funding_paid_usdt"] is not None)
                    else 0.0
                )
                if str(row["direction"]) == "LONG":
                    gross_pnl = (resolved_exit - entry) * qty
                else:
                    gross_pnl = (entry - resolved_exit) * qty
                net_pnl = gross_pnl - total_fees - funding_paid
                net_r = (net_pnl / risk_usdt) if risk_usdt > 0.0 else 0.0

                cur = self.conn.execute(
                    """
                    UPDATE advisor_paper_positions
                    SET status = ?,
                        closed_at_utc = ?,
                        exit_price = ?,
                        exit_reason = ?,
                        fees_paid_usdt = ?,
                        realized_pnl_usdt = ?,
                        realized_r_multiple = ?
                    WHERE position_id = ? AND status = 'OPEN'
                    """,
                    (
                        status,
                        to_iso_utc(now_dt),
                        resolved_exit,
                        resolved_reason,
                        total_fees,
                        net_pnl,
                        net_r,
                        position_id,
                    ),
                )
                if cur.rowcount != 1:
                    raise ValueError(f"Position {position_id} was closed concurrently")
                updated = self._select_paper_position_by_id(position_id)
                assert updated is not None
                result = self._row_to_paper_position(updated)
                self._append_event_on_connection(AdvisorEvent(
                    event_type="advisor.paper_position.closed.v1",
                    aggregate_type="paper_position",
                    aggregate_id=position_id,
                    occurred_at_utc=now_dt,
                    source="advisor.storage",
                    actor="system",
                    correlation_id=self._paper_position_correlation_id(result, position_id),
                    idempotency_key=f"paper-position:{position_id}:closed",
                    payload={
                        "position_id": position_id,
                        "symbol": result["symbol"],
                        "direction": result["direction"],
                        "status": result["status"],
                        "exit_price": result["exit_price"],
                        "exit_reason": result["exit_reason"],
                        "realized_pnl_usdt": result["realized_pnl_usdt"],
                        "realized_r_multiple": result["realized_r_multiple"],
                        "fees_paid_usdt": result["fees_paid_usdt"],
                        "funding_paid_usdt": result["funding_paid_usdt"],
                        "closed_at_utc": result["closed_at_utc"],
                    },
                ))
                self.conn.commit()
                return result
            except Exception:
                self.conn.rollback()
                raise

    def list_pending_counterfactual_signals(
        self,
        *,
        now_utc: datetime,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        now_dt = now_utc.astimezone(timezone.utc)
        cutoff_24h = to_iso_utc(now_dt - timedelta(hours=24))
        cutoff_72h = to_iso_utc(now_dt - timedelta(hours=72))
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT s.id AS signal_id, s.symbol, s.direction, s.parsed_json,
                       s.reject_reasons_json, s.market_snapshot_json, s.created_at_utc,
                       cf.status AS cf_status, cf.eval_24h_price, cf.eval_24h_r, cf.eval_24h_outcome
                FROM advisor_signals s
                LEFT JOIN advisor_signal_counterfactuals cf ON cf.signal_id = s.id
                WHERE s.grade = 'REJECT'
                  AND s.symbol IS NOT NULL
                  AND s.direction IN ('LONG', 'SHORT')
                  AND s.created_at_utc <= ?
                  AND (
                      cf.signal_id IS NULL
                      OR (cf.status = 'PENDING_72H' AND s.created_at_utc <= ?)
                  )
                ORDER BY s.created_at_utc ASC, s.id ASC
                LIMIT ?
                """,
                (cutoff_24h, cutoff_72h, max(1, int(limit))),
            ).fetchall()
            return [dict(r) for r in rows]

    def upsert_signal_counterfactual(self, record: Mapping[str, Any]) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                """
                INSERT INTO advisor_signal_counterfactuals (
                    signal_id, symbol, direction, entry_ref, initial_stop,
                    reject_reasons_json, signal_created_at_utc,
                    eval_24h_price, eval_24h_r, eval_24h_outcome,
                    eval_72h_price, eval_72h_r, eval_72h_outcome,
                    status, skip_reason, evaluated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(signal_id) DO UPDATE SET
                    eval_24h_price = COALESCE(excluded.eval_24h_price, advisor_signal_counterfactuals.eval_24h_price),
                    eval_24h_r = COALESCE(excluded.eval_24h_r, advisor_signal_counterfactuals.eval_24h_r),
                    eval_24h_outcome = COALESCE(excluded.eval_24h_outcome, advisor_signal_counterfactuals.eval_24h_outcome),
                    eval_72h_price = COALESCE(excluded.eval_72h_price, advisor_signal_counterfactuals.eval_72h_price),
                    eval_72h_r = COALESCE(excluded.eval_72h_r, advisor_signal_counterfactuals.eval_72h_r),
                    eval_72h_outcome = COALESCE(excluded.eval_72h_outcome, advisor_signal_counterfactuals.eval_72h_outcome),
                    status = excluded.status,
                    skip_reason = excluded.skip_reason,
                    evaluated_at_utc = excluded.evaluated_at_utc
                """,
                (
                    int(record["signal_id"]),
                    str(record["symbol"]),
                    str(record["direction"]),
                    float(record["entry_ref"]),
                    record.get("initial_stop"),
                    str(record.get("reject_reasons_json") or "[]"),
                    str(record["signal_created_at_utc"]),
                    record.get("eval_24h_price"),
                    record.get("eval_24h_r"),
                    record.get("eval_24h_outcome"),
                    record.get("eval_72h_price"),
                    record.get("eval_72h_r"),
                    record.get("eval_72h_outcome"),
                    str(record["status"]),
                    record.get("skip_reason"),
                    str(record["evaluated_at_utc"]),
                ),
            )

    def list_signal_counterfactuals(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM advisor_signal_counterfactuals ORDER BY signal_created_at_utc DESC, id DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def list_all_signals_for_attribution(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT id, source_type, source_chat_name, grade, reject_reasons_json
                FROM advisor_signals
                ORDER BY id DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def list_closed_paper_positions_for_attribution(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT p.position_id, p.signal_id, p.realized_pnl_usdt, p.realized_r_multiple,
                       p.funding_paid_usdt, s.source_type, s.source_chat_name
                FROM advisor_paper_positions p
                LEFT JOIN advisor_signals s ON s.id = p.signal_id
                WHERE p.status != 'OPEN'
                ORDER BY p.closed_at_utc DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]


class ReadOnlyCoreReader:
    """Strictly read-only reader for frozen `v3.2-cta-core` (`state.sqlite?mode=ro` + JSON caches)."""

    def __init__(self, state_db_path: Path, core_data_dir: Path | None = None) -> None:
        self.state_db_path = Path(state_db_path)
        self.core_data_dir = Path(core_data_dir) if core_data_dir else self.state_db_path.parent

    def _connect_ro(self) -> sqlite3.Connection:
        uri = f"file:{self.state_db_path.resolve().as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
            return conn
        except Exception:
            conn.close()
            raise

    @staticmethod
    def _read_json_optional(path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    @staticmethod
    def _table_has_column(conn: sqlite3.Connection, table_name: str, col_name: str) -> bool:
        try:
            cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()}
            return col_name in cols
        except Exception:
            return False

    @staticmethod
    def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
        try:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
                (table_name,),
            ).fetchone()
            return row is not None
        except Exception:
            return False

    @staticmethod
    def _resolve_account_key(conn: sqlite3.Connection, requested_key: str) -> str:
        hit = conn.execute(
            "SELECT account_key FROM paper_account_state WHERE account_key = ? LIMIT 1",
            (requested_key,),
        ).fetchone()
        if hit is not None:
            return str(hit["account_key"])
        if requested_key == "default":
            active_hit = conn.execute(
                "SELECT account_key FROM paper_account_state WHERE account_key = ? LIMIT 1",
                (ACTIVE_PAPER_PROFILE,),
            ).fetchone()
            if active_hit is not None:
                return str(active_hit["account_key"])
            legacy_hit = conn.execute(
                "SELECT account_key FROM paper_account_state WHERE account_key IN ('v3.2-cta-core', 'default') ORDER BY updated_at_utc DESC LIMIT 1"
            ).fetchone()
            if legacy_hit is not None:
                return str(legacy_hit["account_key"])
        elif requested_key == ACTIVE_PAPER_PROFILE:
            default_hit = conn.execute(
                "SELECT account_key FROM paper_account_state WHERE account_key = 'default' LIMIT 1"
            ).fetchone()
            if default_hit is not None:
                return "default"
        return requested_key

    def load_snapshot(
        self,
        account_key: str = "default",
        *,
        now_utc: datetime | None = None,
        default_equity: float = 10000.0,
    ) -> CoreStateSnapshot:
        today_utc = (
            (now_utc or datetime.now(tz=timezone.utc))
            .astimezone(timezone.utc)
            .strftime("%Y-%m-%d")
        )
        cache_dir = self.core_data_dir / "cache"
        is_primary_req = account_key in ("default", ACTIVE_PAPER_PROFILE)
        scan_latest = (
            self._read_json_optional(cache_dir / f"paper_scan_{account_key}.json")
            or (self._read_json_optional(cache_dir / "paper_scan_latest.json") if is_primary_req else None)
            or {}
        )
        positioning = self._read_json_optional(cache_dir / "positioning_state.json") or {}
        macro_override = self._read_json_optional(cache_dir / "macro_regime.json")
        diag = scan_latest.get("diagnostics") or {}

        if self.state_db_path.is_file():
            conn = self._connect_ro()
            try:
                resolved_key = self._resolve_account_key(conn, account_key)
                acc = conn.execute(
                    "SELECT * FROM paper_account_state WHERE account_key = ?",
                    (resolved_key,),
                ).fetchone()
                pos_rows = conn.execute(
                    "SELECT pos_key, payload_json FROM paper_positions WHERE account_key = ? ORDER BY opened_at_ms ASC",
                    (resolved_key,),
                ).fetchall()
                dr_row = conn.execute(
                    "SELECT * FROM daily_risk_state WHERE account_key = ? ORDER BY date_utc DESC LIMIT 1",
                    (resolved_key,),
                ).fetchone()
                if self._table_has_column(conn, "paper_cycles", "account_key"):
                    cyc_row = conn.execute(
                        "SELECT * FROM paper_cycles WHERE account_key = ? ORDER BY id DESC LIMIT 1",
                        (resolved_key,),
                    ).fetchone()
                else:
                    cyc_row = (
                        conn.execute("SELECT * FROM paper_cycles ORDER BY id DESC LIMIT 1").fetchone()
                        if is_primary_req
                        else None
                    )

                positions: list[CorePositionSnapshot] = []
                for row in pos_rows:
                    p = json.loads(row["payload_json"])
                    sym = str(p["symbol"])
                    sym_diag = diag.get(sym) or {}
                    upnl = sym_diag.get("unrealized_pnl_usdt")
                    mark_raw = sym_diag.get("mark_price") or sym_diag.get("last_price")
                    positions.append(
                        CorePositionSnapshot(
                            symbol=sym,
                            sleeve=str(p.get("sleeve", "CTA")),
                            tier=str(p.get("tier", "CORE")),
                            direction=str(p["direction"]),
                            leverage=float(p.get("leverage", 5.0)),
                            entry=float(p["entry"]),
                            trail_stop=float(p["trail_stop"]),
                            qty=float(p["qty"]),
                            notional=float(p["notional"]),
                            risk_usdt=float(p["risk_usdt"]),
                            margin_allocated_usdt=float(p.get("margin_allocated_usdt", 0.0)),
                            unrealized_pnl_usdt=float(upnl) if upnl is not None else None,
                            legs_filled=int(p.get("legs_filled", 1) or 1),
                            funding_pnl=float(p.get("funding_pnl", 0.0) or 0.0),
                            mark_price=float(mark_raw) if mark_raw is not None else None,
                        )
                    )

                equity = float(acc["equity_usdt"]) if acc is not None else float(default_equity)
                strategy_version = (
                    str(acc["strategy_version"])
                    if acc is not None
                    else (ACTIVE_PAPER_PROFILE if is_primary_req else account_key)
                )
                mode = str(acc["mode"]) if acc is not None else "PAPER"
                week_counts_raw = json.loads(acc["week_counts_json"]) if acc is not None else {}
                week_counts = {str(k): int(v) for k, v in week_counts_raw.items()}
                acc_cols = set(acc.keys()) if acc is not None else set()
                h1_tier = (
                    str(acc["h1_tier"] or "NORMAL_5PCT")
                    if (acc is not None and "h1_tier" in acc_cols)
                    else "NORMAL_5PCT"
                )
                raw_risk = (
                    float(acc["active_risk_pct"])
                    if (acc is not None and "active_risk_pct" in acc_cols and acc["active_risk_pct"] is not None)
                    else None
                )
                if resolved_key == ACTIVE_PAPER_PROFILE or strategy_version == ACTIVE_PAPER_PROFILE:
                    if h1_tier == "BRAKE_2_5PCT" and (raw_risk is None or raw_risk <= 0.0 or raw_risk == 1.0):
                        active_risk_pct = 2.5
                    elif raw_risk is None or raw_risk <= 0.0 or (h1_tier == "NORMAL_5PCT" and raw_risk == 1.0):
                        active_risk_pct = 5.0
                    else:
                        active_risk_pct = raw_risk
                else:
                    active_risk_pct = raw_risk if (raw_risk is not None and raw_risk > 0.0) else 5.0

                cb_locked = (
                    bool(dr_row["locked"])
                    if (dr_row is not None and str(dr_row["date_utc"]) == today_utc)
                    else False
                )
                cb_reason = (
                    str(dr_row["lock_reason"])
                    if (cb_locked and dr_row is not None and dr_row["lock_reason"])
                    else None
                )
                if (
                    cyc_row is not None
                    and str(cyc_row["scanned_at_utc"]).startswith(today_utc)
                    and bool(cyc_row["cb_locked"])
                ):
                    cb_locked = True

                return CoreStateSnapshot(
                    source="sqlite_ro",
                    strategy_version=strategy_version,
                    mode=mode,
                    equity_usdt=equity,
                    open_positions=tuple(positions),
                    week_counts=week_counts,
                    cb_locked=cb_locked,
                    cb_reason=cb_reason,
                    last_scan_utc=(
                        str(cyc_row["scanned_at_utc"])
                        if cyc_row is not None
                        else scan_latest.get("scanned_at_utc")
                    ),
                    macro_regime=(
                        str(cyc_row["macro_regime"])
                        if cyc_row is not None
                        else str(scan_latest.get("macro_regime", "ALLOW"))
                    ),
                    positioning=positioning,
                    macro_sentinel_override=macro_override,
                    active_risk_pct=active_risk_pct,
                    h1_tier=h1_tier,
                )
            finally:
                conn.close()

        per_key_json = self.core_data_dir / f"paper_state_{account_key}.json"
        paper_json_path = per_key_json if per_key_json.is_file() else (
            self.core_data_dir / "paper_state.json" if is_primary_req else per_key_json
        )
        if paper_json_path.is_file():
            paper_json = self._read_json_optional(paper_json_path)
            if paper_json is None:
                return CoreStateSnapshot(
                    source="paper_state_json_error",
                    strategy_version=ACTIVE_PAPER_PROFILE if is_primary_req else account_key,
                    mode="PAPER",
                    equity_usdt=float(default_equity),
                    open_positions=(),
                    week_counts={},
                    cb_locked=False,
                    cb_reason=None,
                    last_scan_utc=None,
                    macro_regime="ALLOW",
                    positioning=positioning,
                    macro_sentinel_override=macro_override,
                )
        else:
            paper_json = None
        if paper_json is not None:
            positions_list: list[CorePositionSnapshot] = []
            for p in (paper_json.get("open_positions") or {}).values():
                sym = str(p["symbol"])
                sym_diag = diag.get(sym) or {}
                upnl = sym_diag.get("unrealized_pnl_usdt")
                mark_raw = sym_diag.get("mark_price") or sym_diag.get("last_price")
                positions_list.append(
                    CorePositionSnapshot(
                        symbol=sym,
                        sleeve=str(p.get("sleeve", "CTA")),
                        tier=str(p.get("tier", "CORE")),
                        direction=str(p["direction"]),
                        leverage=float(p.get("leverage", 5.0)),
                        entry=float(p["entry"]),
                        trail_stop=float(p["trail_stop"]),
                        qty=float(p["qty"]),
                        notional=float(p["notional"]),
                        risk_usdt=float(p["risk_usdt"]),
                        margin_allocated_usdt=float(p.get("margin_allocated_usdt", 0.0)),
                        unrealized_pnl_usdt=float(upnl) if upnl is not None else None,
                        legs_filled=int(p.get("legs_filled", 1) or 1),
                        funding_pnl=float(p.get("funding_pnl", 0.0) or 0.0),
                        mark_price=float(mark_raw) if mark_raw is not None else None,
                    )
                )
            json_tier = str(paper_json.get("h1_tier") or "NORMAL_5PCT")
            json_risk_raw = paper_json.get("active_risk_pct")
            parsed_json_risk = float(json_risk_raw) if json_risk_raw is not None else None
            json_strategy_ver = str(paper_json.get("strategy_version", account_key))
            if is_primary_req or json_strategy_ver == ACTIVE_PAPER_PROFILE:
                if json_tier == "BRAKE_2_5PCT" and (parsed_json_risk is None or parsed_json_risk <= 0.0 or parsed_json_risk == 1.0):
                    json_risk = 2.5
                elif parsed_json_risk is None or parsed_json_risk <= 0.0 or (json_tier == "NORMAL_5PCT" and parsed_json_risk == 1.0):
                    json_risk = 5.0
                else:
                    json_risk = parsed_json_risk
            elif parsed_json_risk is not None and parsed_json_risk > 0.0:
                json_risk = parsed_json_risk
            else:
                json_risk = 2.5 if json_tier == "BRAKE_2_5PCT" else 5.0
            return CoreStateSnapshot(
                source="paper_state_json",
                strategy_version=str(paper_json.get("strategy_version", account_key)),
                mode=str(paper_json.get("mode", "PAPER")),
                equity_usdt=float(paper_json.get("equity_usdt", default_equity)),
                open_positions=tuple(positions_list),
                week_counts={
                    str(k): int(v) for k, v in (paper_json.get("week_counts") or {}).items()
                },
                cb_locked=bool(scan_latest.get("circuit_breaker_locked", False)),
                cb_reason=scan_latest.get("circuit_breaker_reason"),
                last_scan_utc=scan_latest.get("scanned_at_utc"),
                macro_regime=str(scan_latest.get("macro_regime", "ALLOW")),
                positioning=positioning,
                macro_sentinel_override=macro_override,
                active_risk_pct=json_risk,
                h1_tier=json_tier,
            )

        return CoreStateSnapshot(
            source="default_fallback",
            strategy_version=ACTIVE_PAPER_PROFILE if is_primary_req else account_key,
            mode="PAPER",
            equity_usdt=float(default_equity),
            open_positions=(),
            week_counts={},
            cb_locked=False,
            cb_reason=None,
            last_scan_utc=None,
            macro_regime="ALLOW",
            positioning=positioning,
            macro_sentinel_override=macro_override,
        )

    def load_playbook_telemetry(
        self,
        account_key: str,
        *,
        initial_equity: float = 10000.0,
    ) -> dict[str, Any]:
        """Read-only summary metrics (`mtm_dd_pct`, `soak_status`, `trades_count`, etc.) for one playbook."""
        out: dict[str, Any] = {
            "account_key": account_key,
            "start_equity_usdt": float(initial_equity),
            "equity_usdt": float(initial_equity),
            "mtm_equity_usdt": float(initial_equity),
            "net_return_pct": 0.0,
            "mtm_dd_pct": 0.0,
            "soak_status": "PASS",
            "trades_count": 0,
            "cb_locked": False,
        }
        if not self.state_db_path.is_file():
            return out
        conn = self._connect_ro()
        try:
            resolved_key = self._resolve_account_key(conn, account_key)
            acc = conn.execute(
                "SELECT * FROM paper_account_state WHERE account_key = ?",
                (resolved_key,),
            ).fetchone()
            if acc is not None:
                start_eq = float(acc["initial_equity_usdt"] or initial_equity)
                eq = float(acc["equity_usdt"] or start_eq)
                mtm_eq = eq
                dd_pct = float(acc["mtm_dd_pct"] or 0.0) if "mtm_dd_pct" in acc.keys() else 0.0
                if self._table_exists(conn, "paper_equity_snapshots"):
                    snap_row = conn.execute(
                        "SELECT * FROM paper_equity_snapshots WHERE account_key = ? ORDER BY bar_close_ms DESC, scanned_at_utc DESC LIMIT 1",
                        (resolved_key,),
                    ).fetchone()
                    if snap_row is not None:
                        mtm_eq = (
                            float(snap_row["mtm_equity_usdt"])
                            if snap_row["mtm_equity_usdt"] is not None
                            else eq
                        )
                        dd_pct = (
                            float(snap_row["mtm_dd_pct"])
                            if snap_row["mtm_dd_pct"] is not None
                            else dd_pct
                        )
                out.update(
                    {
                        "start_equity_usdt": start_eq,
                        "equity_usdt": eq,
                        "mtm_equity_usdt": mtm_eq,
                        "net_return_pct": round(((mtm_eq - start_eq) / start_eq) * 100.0, 2) if start_eq > 0 else 0.0,
                        "mtm_dd_pct": dd_pct,
                        "trades_count": int(acc["closed_count"] or 0),
                    }
                )
            if self._table_exists(conn, "paper_bar_audits"):
                aud = conn.execute(
                    "SELECT soak_status, cb_locked FROM paper_bar_audits WHERE account_key = ? ORDER BY scanned_at_utc DESC LIMIT 1",
                    (resolved_key,),
                ).fetchone()
                if aud is not None:
                    out["soak_status"] = str(aud["soak_status"] or "PASS")
                    out["cb_locked"] = bool(aud["cb_locked"])
        finally:
            conn.close()
        return out

    def load_open_book_state(self, account_key: str = "default") -> dict[str, Any]:
        """Strictly read-only Core open positions + recent closed trades for lifecycle diffing."""
        if self.state_db_path.is_file():
            try:
                conn = self._connect_ro()
                try:
                    resolved_key = self._resolve_account_key(conn, account_key)
                    acc_row = conn.execute(
                        "SELECT initial_equity_usdt, equity_usdt FROM paper_account_state WHERE account_key = ? LIMIT 1",
                        (resolved_key,),
                    ).fetchone()
                    pos_rows = conn.execute(
                        """
                        SELECT pos_key, symbol, sleeve, tier, direction, leverage,
                               margin_allocated_usdt, opened_at_ms, entry, qty,
                               notional, risk_usdt, trail_stop, legs_filled, payload_json
                        FROM paper_positions
                        WHERE account_key = ?
                        ORDER BY opened_at_ms ASC, pos_key ASC
                        """,
                        (resolved_key,),
                    ).fetchall()
                    trade_rows = conn.execute(
                        """
                        SELECT trade_id, sleeve, symbol, direction, leverage, legs_filled,
                               opened_at_ms, closed_at_ms, entry, exit, net_pnl, net_r,
                               fees, funding, equity_after, exit_reason, payload_json
                        FROM paper_trades
                        WHERE account_key = ?
                        ORDER BY closed_at_ms DESC, trade_id DESC
                        LIMIT 100
                        """,
                        (resolved_key,),
                    ).fetchall()
                finally:
                    conn.close()

                open_positions: list[dict[str, Any]] = []
                for row in pos_rows:
                    payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
                    open_positions.append(
                        {
                            "pos_key": str(row["pos_key"]),
                            "symbol": str(row["symbol"]),
                            "sleeve": str(row["sleeve"] or payload.get("sleeve", "CTA")),
                            "tier": str(row["tier"] or payload.get("tier", "CORE")),
                            "direction": str(row["direction"]),
                            "leverage": float(row["leverage"] or 5.0),
                            "margin_allocated_usdt": float(row["margin_allocated_usdt"] or 0.0),
                            "opened_at_ms": int(row["opened_at_ms"] or payload.get("opened_at_ms", 0)),
                            "entry": float(row["entry"] or 0.0),
                            "qty": float(row["qty"] or 0.0),
                            "notional": float(row["notional"] or 0.0),
                            "risk_usdt": float(row["risk_usdt"] or 0.0),
                            "trail_stop": float(row["trail_stop"] or 0.0),
                            "legs_filled": int(row["legs_filled"] or payload.get("legs_filled", 1) or 1),
                        }
                    )

                recent_trades: list[dict[str, Any]] = []
                for row in trade_rows:
                    recent_trades.append(
                        {
                            "trade_id": str(row["trade_id"]),
                            "sleeve": str(row["sleeve"]),
                            "symbol": str(row["symbol"]),
                            "direction": str(row["direction"]),
                            "leverage": float(row["leverage"] or 5.0),
                            "legs_filled": int(row["legs_filled"] or 1),
                            "opened_at_ms": int(row["opened_at_ms"] or 0),
                            "closed_at_ms": int(row["closed_at_ms"] or 0),
                            "entry": float(row["entry"] or 0.0),
                            "exit": float(row["exit"] or 0.0),
                            "net_pnl": float(row["net_pnl"] or 0.0),
                            "net_r": float(row["net_r"] or 0.0),
                            "exit_reason": str(row["exit_reason"] or "CLOSED"),
                        }
                    )

                return {
                    "healthy": True,
                    "source": "sqlite_ro",
                    "initial_equity_usdt": (
                        float(acc_row["initial_equity_usdt"])
                        if (acc_row is not None and acc_row["initial_equity_usdt"] is not None)
                        else None
                    ),
                    "equity_usdt": (
                        float(acc_row["equity_usdt"])
                        if (acc_row is not None and acc_row["equity_usdt"] is not None)
                        else None
                    ),
                    "open_positions": open_positions,
                    "recent_trades": recent_trades,
                }
            except Exception as exc:
                return {
                    "healthy": False,
                    "source": "sqlite_error",
                    "error": str(exc),
                    "open_positions": [],
                    "recent_trades": [],
                }

        is_primary_req = account_key in ("default", ACTIVE_PAPER_PROFILE)
        per_key_json = self.core_data_dir / f"paper_state_{account_key}.json"
        paper_json_path = per_key_json if per_key_json.is_file() else (
            self.core_data_dir / "paper_state.json" if is_primary_req else per_key_json
        )
        if paper_json_path.is_file():
            paper_json = self._read_json_optional(paper_json_path)
            if paper_json is None:
                return {
                    "healthy": False,
                    "source": "paper_state_json_error",
                    "open_positions": [],
                    "recent_trades": [],
                }
        else:
            paper_json = None
        if paper_json is not None:
            open_positions = []
            for pos_key, p in (paper_json.get("open_positions") or {}).items():
                open_positions.append(
                    {
                        "pos_key": str(pos_key),
                        "symbol": str(p["symbol"]),
                        "sleeve": str(p.get("sleeve", "CTA")),
                        "tier": str(p.get("tier", "CORE")),
                        "direction": str(p["direction"]),
                        "leverage": float(p.get("leverage", 5.0)),
                        "margin_allocated_usdt": float(p.get("margin_allocated_usdt", 0.0)),
                        "opened_at_ms": int(p.get("opened_at_ms", 0)),
                        "entry": float(p["entry"]),
                        "qty": float(p["qty"]),
                        "notional": float(p["notional"]),
                        "risk_usdt": float(p["risk_usdt"]),
                        "trail_stop": float(p["trail_stop"]),
                        "legs_filled": int(p.get("legs_filled", 1) or 1),
                    }
                )
            recent_trades = [
                {
                    "trade_id": str(t.get("trade_id", f"{t.get('symbol', '')}:{t.get('closed_at_ms', 0)}")),
                    "sleeve": str(t.get("sleeve", "CTA")),
                    "symbol": str(t["symbol"]),
                    "direction": str(t["direction"]),
                    "leverage": float(t.get("leverage", 5.0)),
                    "legs_filled": int(t.get("legs_filled", 1) or 1),
                    "opened_at_ms": int(t.get("opened_at_ms", 0)),
                    "closed_at_ms": int(t.get("closed_at_ms", 0)),
                    "entry": float(t["entry"]),
                    "exit": float(t["exit"]),
                    "net_pnl": float(t.get("net_pnl", 0.0)),
                    "net_r": float(t.get("net_r", 0.0)),
                    "exit_reason": str(t.get("exit_reason", "CLOSED")),
                }
                for t in list(paper_json.get("closed_trades") or [])[-100:]
            ]
            return {
                "healthy": True,
                "source": "paper_state_json",
                "initial_equity_usdt": (
                    float(paper_json["initial_equity_usdt"])
                    if paper_json.get("initial_equity_usdt") is not None
                    else None
                ),
                "equity_usdt": (
                    float(paper_json["equity_usdt"])
                    if paper_json.get("equity_usdt") is not None
                    else None
                ),
                "open_positions": open_positions,
                "recent_trades": recent_trades,
            }

        return {
            "healthy": True,
            "source": "empty",
            "initial_equity_usdt": None,
            "equity_usdt": None,
            "open_positions": [],
            "recent_trades": [],
        }

    def load_stale_bar_skips(self, account_key: str | None = None) -> list[dict[str, Any]]:
        """Read-only inspection of bar audits or latest Core scan cache for STALE_BAR_MISSED_CLOSE blocks."""
        if account_key and self.state_db_path.is_file():
            try:
                conn = self._connect_ro()
                try:
                    if self._table_exists(conn, "paper_bar_audits"):
                        resolved_key = self._resolve_account_key(conn, account_key)
                        aud = conn.execute(
                            "SELECT scanned_at_utc, diagnostics_json FROM paper_bar_audits WHERE account_key = ? ORDER BY scanned_at_utc DESC LIMIT 1",
                            (resolved_key,),
                        ).fetchone()
                        if aud is not None:
                            diags = json.loads(aud["diagnostics_json"] or "{}")
                            skips: list[dict[str, Any]] = []
                            for sym, diag in sorted(diags.items()):
                                if not isinstance(diag, dict):
                                    continue
                                reason = str(diag.get("blocking_reason") or "")
                                if not reason.startswith(
                                    ("STALE_BAR_MISSED_CLOSE", "ADVERSE_QUOTE_DRIFT_SKIP")
                                ):
                                    continue
                                bar_close_ms = int(diag.get("bar_close_ms") or 0)
                                if bar_close_ms <= 0:
                                    continue
                                skips.append(
                                    {
                                        "account_key": account_key,
                                        "symbol": str(sym).upper().strip(),
                                        "bar_close_ms": bar_close_ms,
                                        "blocking_reason": reason,
                                        "scanned_at_utc": str(aud["scanned_at_utc"] or ""),
                                    }
                                )
                            return skips
                finally:
                    conn.close()
            except Exception:
                pass

        scan_path = (
            self.core_data_dir / "cache" / f"paper_scan_{account_key}.json"
            if account_key
            else self.core_data_dir / "cache" / "paper_scan_latest.json"
        )
        if not scan_path.is_file() and account_key in (None, "default", ACTIVE_PAPER_PROFILE):
            scan_path = self.core_data_dir / "cache" / "paper_scan_latest.json"
        scan_latest = self._read_json_optional(scan_path)
        if not isinstance(scan_latest, dict):
            return []
        diagnostics = scan_latest.get("diagnostics")
        if not isinstance(diagnostics, dict):
            return []
        scanned_at = str(scan_latest.get("scanned_at_utc") or "")
        skips = []
        for sym, diag in sorted(diagnostics.items()):
            if not isinstance(diag, dict):
                continue
            reason = str(diag.get("blocking_reason") or "")
            if not reason.startswith(("STALE_BAR_MISSED_CLOSE", "ADVERSE_QUOTE_DRIFT_SKIP")):
                continue
            try:
                bar_close_ms = int(diag.get("bar_close_ms") or 0)
            except (TypeError, ValueError):
                continue
            if bar_close_ms <= 0:
                continue
            skips.append(
                {
                    "account_key": account_key or ACTIVE_PAPER_PROFILE,
                    "symbol": str(sym).upper().strip(),
                    "bar_close_ms": bar_close_ms,
                    "blocking_reason": reason,
                    "scanned_at_utc": scanned_at,
                }
            )
        return skips

    def load_latest_scan_timestamp(self) -> datetime | None:
        """Read-only timestamp of latest paper scan (`paper_scan_latest.json` or `paper_bar_audits`)."""
        candidates: list[datetime] = []
        scan_latest = self._read_json_optional(self.core_data_dir / "cache" / "paper_scan_latest.json")
        if isinstance(scan_latest, dict):
            raw_ts = scan_latest.get("scanned_at_utc")
            if raw_ts:
                try:
                    candidates.append(parse_iso_utc(str(raw_ts)))
                except ValueError:
                    pass

        if self.state_db_path.is_file():
            try:
                conn = self._connect_ro()
                try:
                    for table_name in ("paper_bar_audits", "paper_cycles"):
                        if not self._table_exists(conn, table_name):
                            continue
                        if self._table_has_column(conn, table_name, "is_sample"):
                            row = conn.execute(
                                f"SELECT MAX(scanned_at_utc) AS ts FROM {table_name} WHERE is_sample = 0"
                            ).fetchone()
                        else:
                            row = conn.execute(
                                f"SELECT MAX(scanned_at_utc) AS ts FROM {table_name}"
                            ).fetchone()
                        if row is not None and row["ts"]:
                            try:
                                candidates.append(parse_iso_utc(str(row["ts"])))
                            except ValueError:
                                pass
                finally:
                    conn.close()
            except Exception:
                pass

        return max(candidates) if candidates else None
