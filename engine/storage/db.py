from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import sqlite3
from typing import Any
import uuid

STATEDB_SCHEMA_VERSION = 3

VALID_PAPER_AGGREGATE_TYPES = frozenset(
    {"paper_cycle", "paper_account", "paper_position", "risk_state"}
)

PAPER_EVENT_PAYLOAD_SCHEMAS: dict[str, dict[str, str]] = {
    "paper.cycle.completed.v1": {
        "account_key": "str",
        "strategy_version": "str",
        "bar_close_ms": "int",
        "closed_bar_digest": "str",
        "equity_usdt": "number",
        "open_positions_count": "int",
        "new_entries_count": "int",
        "closed_count": "int",
        "macro_regime": "str",
        "cb_locked": "bool",
    },
    "paper.cycle.failed.v1": {
        "account_key": "str",
        "bar_close_ms": "int|None",
        "error_stage": "str",
        "error_class": "str",
        "error_message": "str",
        "rollback_confirmed": "bool",
    },
    "paper.bar.catchup_replayed.v1": {
        "account_key": "str",
        "from_ms": "int",
        "to_ms": "int",
        "bars_replayed": "int",
        "closes_count": "int",
        "ambiguous_count": "int",
    },
    "paper.position.opened.v1": {
        "account_key": "str",
        "pos_key": "str",
        "symbol": "str",
        "sleeve": "str",
        "direction": "str",
        "entry": "number",
        "qty": "number",
        "trail_stop": "number",
        "risk_usdt": "number",
        "opened_at_ms": "int",
    },
    "paper.position.pyramid_filled.v1": {
        "account_key": "str",
        "pos_key": "str",
        "symbol": "str",
        "leg_num": "int",
        "fill_px": "number",
        "new_qty": "number",
        "legs_filled": "int",
    },
    "paper.position.closed.v1": {
        "account_key": "str",
        "trade_id": "str",
        "symbol": "str",
        "direction": "str",
        "exit_reason": "str",
        "net_pnl": "number",
        "net_r": "number",
        "equity_after": "number",
        "closed_at_ms": "int",
    },
    "paper.risk.guard_triggered.v1": {
        "account_key": "str",
        "guard_type": "str",
        "reason": "str",
        "active_risk_pct": "number",
    },
}

_PAPER_SECRET_KEY_TOKENS = frozenset(
    {
        "secret",
        "token",
        "password",
        "passwd",
        "apikey",
        "api_key",
        "private",
        "session",
        "cookie",
        "credential",
        "auth",
    }
)
_PAPER_SENSITIVE_VALUE_PATTERNS = (
    re.compile(r"(?i)\b(?:bearer|bot)\s+[a-z0-9._:-]{12,}"),
    re.compile(r"\bsk-[a-zA-Z0-9_-]{12,}"),
    re.compile(r"(?i)https?://\S*(?:token|secret|key|auth)=\S*"),
    re.compile(r"\b\d{7,12}:[A-Za-z0-9_-]{30,}\b"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
)


class PaperEventIdempotencyConflictError(ValueError):
    """Raised when a paper_events idempotency key is reused with different identity or payload."""


class CycleIdempotencyConflictError(ValueError):
    """Raised when closed-bar facts differ for an already COMPLETED (account_key, bar_close_ms)."""


@dataclass(frozen=True)
class PaperEvent:
    """Immutable validated envelope for a minimal PAPER operational fact in state.sqlite."""

    event_type: str
    aggregate_type: str
    aggregate_id: str
    occurred_at_utc: datetime
    source: str
    actor: str
    payload: dict[str, Any]
    schema_version: int = 1
    event_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    correlation_id: str | None = None
    causation_id: str | None = None
    idempotency_key: str | None = None


def _normalize_utc(dt: datetime) -> str:
    if not isinstance(dt, datetime) or dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("occurred_at_utc must be a timezone-aware datetime")
    return dt.astimezone(timezone.utc).isoformat()


def _parse_iso_utc(raw: str) -> str:
    dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"Timestamp must be timezone-aware: {raw!r}")
    return dt.astimezone(timezone.utc).isoformat()


def _sanitize_error_str(raw: str, max_len: int = 240) -> str:
    text = str(raw)
    for pat in _PAPER_SENSITIVE_VALUE_PATTERNS:
        text = pat.sub("[REDACTED]", text)
    cleaned = re.sub(r"[\r\n\t]+", " ", text).strip()
    return cleaned[:max_len] if len(cleaned) > max_len else cleaned


def _validate_paper_event_payload(event_type: str, payload: Any) -> str:
    schema = PAPER_EVENT_PAYLOAD_SCHEMAS.get(event_type)
    if schema is None:
        raise ValueError(f"Unknown paper event_type: {event_type!r}")
    if not isinstance(payload, Mapping):
        raise ValueError("PaperEvent payload must be a mapping")

    for k in payload:
        if not isinstance(k, str):
            raise ValueError("PaperEvent payload keys must be strings")
        norm_k = re.sub(r"[^a-zA-Z0-9]+", "_", k.strip()).strip("_").lower()
        if norm_k in _PAPER_SECRET_KEY_TOKENS or any(tok in _PAPER_SECRET_KEY_TOKENS for tok in norm_k.split("_")):
            raise ValueError(f"Secret-bearing key not allowed in paper event payload: {k!r}")

    unexpected = sorted(set(payload.keys()) - set(schema.keys()))
    if unexpected:
        raise ValueError(f"Unexpected fields in {event_type} payload: {', '.join(unexpected)}")
    missing = sorted(set(schema.keys()) - set(payload.keys()))
    if missing:
        raise ValueError(f"Missing required fields in {event_type} payload: {', '.join(missing)}")

    for fname, fspec in schema.items():
        val = payload[fname]
        nullable = fspec.endswith("|None")
        base = fspec[:-5] if nullable else fspec
        if val is None:
            if not nullable:
                raise ValueError(f"Payload field {fname!r} cannot be null")
            continue
        if base == "bool":
            if not isinstance(val, bool):
                raise ValueError(f"Payload field {fname!r} must be bool")
        elif base == "int":
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(f"Payload field {fname!r} must be int")
        elif base == "number":
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                raise ValueError(f"Payload field {fname!r} must be a finite number")
        elif base == "str":
            if not isinstance(val, str):
                raise ValueError(f"Payload field {fname!r} must be str")
            if len(val) > 256:
                raise ValueError(f"Payload string {fname!r} exceeds 256 chars")
            if "\n" in val or "\r" in val:
                raise ValueError(f"Multi-line raw text disallowed in payload field {fname!r}")
            for pat in _PAPER_SENSITIVE_VALUE_PATTERNS:
                if pat.search(val):
                    raise ValueError(f"Sensitive content disallowed in payload field {fname!r}")
        else:
            raise ValueError(f"Unsupported schema field type: {fspec!r}")

    canonical = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), allow_nan=False)
    if len(canonical.encode("utf-8")) > 16_384:
        raise ValueError("PaperEvent payload exceeds 16KB size limit")
    return canonical

SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS daily_risk_state (
        account_key TEXT NOT NULL DEFAULT 'default',
        date_utc TEXT NOT NULL,
        starting_equity REAL NOT NULL,
        realized_pnl REAL NOT NULL DEFAULT 0.0,
        consecutive_losses INTEGER NOT NULL DEFAULT 0,
        locked INTEGER NOT NULL DEFAULT 0,
        lock_reason TEXT,
        PRIMARY KEY (account_key, date_utc)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS trades (
        trade_id TEXT PRIMARY KEY,
        mode TEXT NOT NULL,
        direction TEXT NOT NULL,
        setup_type TEXT NOT NULL,
        opened_at_ms INTEGER NOT NULL,
        closed_at_ms INTEGER NOT NULL,
        entry_price REAL NOT NULL,
        exit_price REAL NOT NULL,
        stop_loss REAL NOT NULL,
        take_profit REAL NOT NULL,
        qty_btc REAL NOT NULL,
        notional_usdt REAL NOT NULL,
        leverage REAL NOT NULL,
        risk_usdt REAL NOT NULL,
        gross_pnl_usdt REAL NOT NULL,
        fees_usdt REAL NOT NULL,
        funding_pnl_usdt REAL NOT NULL,
        net_pnl_usdt REAL NOT NULL,
        net_r REAL NOT NULL,
        mae_r REAL NOT NULL,
        mfe_r REAL NOT NULL,
        exit_reason TEXT NOT NULL,
        confluence_count INTEGER NOT NULL,
        confluences_json TEXT NOT NULL,
        equity_after_usdt REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sheets_outbox (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tab_name TEXT NOT NULL,
        idempotency_key TEXT NOT NULL UNIQUE,
        payload_json TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING',
        attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        created_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS paper_cycles (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account_key TEXT NOT NULL DEFAULT 'v3.5-cta-core-h1',
        scanned_at_utc TEXT NOT NULL,
        bar_close_ms INTEGER,
        status TEXT NOT NULL DEFAULT 'COMPLETED' CHECK (status IN ('COMPLETED', 'NOOP', 'ERROR')),
        closed_bar_digest TEXT,
        strategy_version TEXT NOT NULL,
        git_sha TEXT NOT NULL,
        working_tree_status TEXT NOT NULL,
        allow_dirty INTEGER NOT NULL DEFAULT 0,
        config_hash TEXT NOT NULL,
        code_hash TEXT NOT NULL,
        equity_usdt REAL NOT NULL,
        macro_regime TEXT NOT NULL,
        cb_locked INTEGER NOT NULL DEFAULT 0,
        open_positions_count INTEGER NOT NULL DEFAULT 0,
        new_entries_count INTEGER NOT NULL DEFAULT 0,
        closed_count INTEGER NOT NULL DEFAULT 0,
        errors_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS paper_equity_snapshots (
        account_key TEXT NOT NULL,
        scanned_at_utc TEXT NOT NULL,
        bar_close_ms INTEGER NOT NULL,
        equity_usdt REAL NOT NULL,
        mtm_equity_usdt REAL NOT NULL,
        peak_mtm_equity REAL NOT NULL,
        mtm_dd_pct REAL NOT NULL DEFAULT 0.0,
        open_positions_count INTEGER NOT NULL DEFAULT 0,
        closed_count INTEGER NOT NULL DEFAULT 0,
        is_sample INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (account_key, scanned_at_utc)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_paper_equity_snapshots_key_ms
        ON paper_equity_snapshots (account_key, bar_close_ms ASC)
    """,
    """
    CREATE TABLE IF NOT EXISTS paper_bar_audits (
        account_key TEXT NOT NULL,
        scanned_at_utc TEXT NOT NULL,
        bar_close_ms INTEGER NOT NULL,
        strategy_version TEXT NOT NULL,
        macro_regime TEXT NOT NULL,
        cb_locked INTEGER NOT NULL DEFAULT 0,
        cb_reason TEXT,
        soak_status TEXT NOT NULL DEFAULT 'PASS',
        liquidations_count INTEGER NOT NULL DEFAULT 0,
        diagnostics_json TEXT NOT NULL DEFAULT '{}',
        filter_skips_json TEXT NOT NULL DEFAULT '{}',
        errors_json TEXT NOT NULL DEFAULT '[]',
        is_sample INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (account_key, scanned_at_utc)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_paper_bar_audits_key_scan
        ON paper_bar_audits (account_key, scanned_at_utc DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS paper_account_state (
        account_key TEXT PRIMARY KEY,
        strategy_version TEXT NOT NULL,
        mode TEXT NOT NULL DEFAULT 'PAPER',
        initial_equity_usdt REAL NOT NULL DEFAULT 10000.0,
        equity_usdt REAL NOT NULL DEFAULT 10000.0,
        peak_mtm_equity REAL NOT NULL DEFAULT 10000.0,
        mtm_dd_pct REAL NOT NULL DEFAULT 0.0,
        h1_tier TEXT NOT NULL DEFAULT 'NORMAL_5PCT',
        active_risk_pct REAL NOT NULL DEFAULT 1.0,
        closed_count INTEGER NOT NULL DEFAULT 0,
        week_counts_json TEXT NOT NULL DEFAULT '{}',
        last_bar_ms_json TEXT NOT NULL DEFAULT '{}',
        version_identity_json TEXT NOT NULL DEFAULT '{}',
        updated_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS paper_positions (
        pos_key TEXT NOT NULL,
        account_key TEXT NOT NULL DEFAULT 'default',
        symbol TEXT NOT NULL,
        sleeve TEXT NOT NULL,
        tier TEXT NOT NULL,
        direction TEXT NOT NULL,
        strategy_version TEXT NOT NULL,
        git_sha TEXT NOT NULL,
        code_hash TEXT NOT NULL,
        config_hash TEXT NOT NULL,
        leverage REAL NOT NULL,
        margin_allocated_usdt REAL NOT NULL,
        est_liq_price REAL NOT NULL,
        opened_at_ms INTEGER NOT NULL,
        entry REAL NOT NULL,
        qty REAL NOT NULL,
        notional REAL NOT NULL,
        risk_usdt REAL NOT NULL,
        trail_stop REAL NOT NULL,
        extreme REAL NOT NULL,
        funding_pnl REAL NOT NULL DEFAULT 0.0,
        legs_filled INTEGER NOT NULL DEFAULT 1,
        pending_legs_json TEXT NOT NULL DEFAULT '[]',
        payload_json TEXT NOT NULL,
        updated_at_utc TEXT NOT NULL,
        PRIMARY KEY (account_key, pos_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS paper_trades (
        trade_id TEXT NOT NULL,
        account_key TEXT NOT NULL DEFAULT 'default',
        mode TEXT NOT NULL DEFAULT 'PAPER',
        strategy_version TEXT NOT NULL,
        git_sha TEXT NOT NULL,
        code_hash TEXT NOT NULL,
        config_hash TEXT NOT NULL,
        sleeve TEXT NOT NULL,
        symbol TEXT NOT NULL,
        direction TEXT NOT NULL,
        leverage REAL NOT NULL,
        legs_filled INTEGER NOT NULL,
        opened_at_ms INTEGER NOT NULL,
        closed_at_ms INTEGER NOT NULL,
        entry REAL NOT NULL,
        exit REAL NOT NULL,
        net_pnl REAL NOT NULL,
        net_r REAL NOT NULL,
        fees REAL NOT NULL,
        funding REAL NOT NULL,
        equity_after REAL NOT NULL,
        exit_reason TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        PRIMARY KEY (account_key, trade_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS paper_quote_telemetry (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cycle_id INTEGER,
        account_key TEXT NOT NULL DEFAULT 'v3.5-cta-core-h1',
        scanned_at_utc TEXT NOT NULL,
        symbol TEXT NOT NULL,
        bar_close_ms INTEGER NOT NULL,
        event_type TEXT NOT NULL,
        direction TEXT,
        close_t REAL NOT NULL,
        best_bid REAL,
        best_ask REAL,
        mid_price REAL,
        spread_bps REAL,
        implementation_shortfall_bps REAL,
        strategy_version TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS paper_events (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT NOT NULL UNIQUE,
        event_type TEXT NOT NULL,
        schema_version INTEGER NOT NULL DEFAULT 1 CHECK (schema_version >= 1),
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
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_paper_events_occurred
        ON paper_events (occurred_at_utc DESC, sequence DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_paper_events_type
        ON paper_events (event_type, sequence DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_paper_events_aggregate
        ON paper_events (aggregate_type, aggregate_id, sequence ASC)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_paper_events_idempotency
        ON paper_events (source, idempotency_key)
    """,
    """
    CREATE TRIGGER IF NOT EXISTS paper_events_no_update
    BEFORE UPDATE ON paper_events
    BEGIN
        SELECT RAISE(ABORT, 'paper_events are append-only');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS paper_events_no_delete
    BEFORE DELETE ON paper_events
    BEGIN
        SELECT RAISE(ABORT, 'paper_events are append-only');
    END
    """,
)

SCHEMA_SQL = ";\n".join(SCHEMA_STATEMENTS) + ";\n"


class StateDB:
    """Single ACID SQLite source of truth for risk state, trades, live paper state, and Sheets outbox."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=30.0, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self._tx_depth = 0
        self._tx_aborted = False
        try:
            self.conn.execute("PRAGMA journal_mode=WAL;")
            self.conn.execute("PRAGMA busy_timeout=30000;")
            self.conn.execute("PRAGMA synchronous=NORMAL;")
            with self.transaction():
                for stmt in SCHEMA_STATEMENTS:
                    self.conn.execute(stmt)
            current_ver = int(self.conn.execute("PRAGMA user_version").fetchone()[0])
            if current_ver < STATEDB_SCHEMA_VERSION:
                self._migrate_schema()
            self.conn.execute("PRAGMA foreign_keys=ON;")
        except Exception:
            self.conn.close()
            raise

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Re-entrant BEGIN IMMEDIATE transaction boundary; inner blocks share the outer tx."""
        if self._tx_depth == 0:
            self.conn.execute("BEGIN IMMEDIATE")
            self._tx_aborted = False
        elif self._tx_aborted:
            raise RuntimeError("Cannot enter nested transaction after inner rollback")
        self._tx_depth += 1
        exc_raised = False
        try:
            yield
        except BaseException:
            exc_raised = True
            self._tx_aborted = True
            if self._tx_depth == 1 and self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
            raise
        finally:
            self._tx_depth -= 1
            if self._tx_depth == 0:
                aborted = self._tx_aborted
                self._tx_aborted = False
                if aborted:
                    if self.conn.in_transaction:
                        self.conn.execute("ROLLBACK")
                    if not exc_raised:
                        raise RuntimeError("Outer transaction rolled back due to inner transaction failure")
                elif self.conn.in_transaction:
                    try:
                        self.conn.execute("COMMIT")
                    except BaseException:
                        if self.conn.in_transaction:
                            self.conn.execute("ROLLBACK")
                        raise

    def _migrate_schema(self) -> None:
        with self.transaction():
            cols = {
                row["name"]
                for row in self.conn.execute("PRAGMA table_info(paper_account_state)").fetchall()
            }
            added_peak_mtm = False
            migrations = (
                ("peak_mtm_equity", "REAL NOT NULL DEFAULT 10000.0"),
                ("mtm_dd_pct", "REAL NOT NULL DEFAULT 0.0"),
                ("h1_tier", "TEXT NOT NULL DEFAULT 'NORMAL_5PCT'"),
                ("active_risk_pct", "REAL NOT NULL DEFAULT 1.0"),
            )
            for col_name, col_def in migrations:
                if col_name not in cols:
                    self.conn.execute(
                        f"ALTER TABLE paper_account_state ADD COLUMN {col_name} {col_def}"
                    )
                    if col_name == "peak_mtm_equity":
                        added_peak_mtm = True
            if added_peak_mtm:
                self.conn.execute("UPDATE paper_account_state SET peak_mtm_equity = equity_usdt")

            dr_cols = {
                row["name"]
                for row in self.conn.execute("PRAGMA table_info(daily_risk_state)").fetchall()
            }
            if "account_key" not in dr_cols:
                for stmt in (
                    """
                    CREATE TABLE daily_risk_state_new (
                        account_key TEXT NOT NULL DEFAULT 'default',
                        date_utc TEXT NOT NULL,
                        starting_equity REAL NOT NULL,
                        realized_pnl REAL NOT NULL DEFAULT 0.0,
                        consecutive_losses INTEGER NOT NULL DEFAULT 0,
                        locked INTEGER NOT NULL DEFAULT 0,
                        lock_reason TEXT,
                        PRIMARY KEY (account_key, date_utc)
                    )
                    """,
                    """
                    INSERT INTO daily_risk_state_new (
                        account_key, date_utc, starting_equity, realized_pnl, consecutive_losses, locked, lock_reason
                    )
                    SELECT 'default', date_utc, starting_equity, realized_pnl, consecutive_losses, locked, lock_reason
                    FROM daily_risk_state
                    """,
                    "DROP TABLE daily_risk_state",
                    "ALTER TABLE daily_risk_state_new RENAME TO daily_risk_state",
                ):
                    self.conn.execute(stmt)

            pos_pk_count = sum(
                1
                for row in self.conn.execute("PRAGMA table_info(paper_positions)").fetchall()
                if int(row["pk"]) > 0
            )
            if pos_pk_count == 1:
                for stmt in (
                    """
                    CREATE TABLE paper_positions_new (
                        pos_key TEXT NOT NULL,
                        account_key TEXT NOT NULL DEFAULT 'default',
                        symbol TEXT NOT NULL,
                        sleeve TEXT NOT NULL,
                        tier TEXT NOT NULL,
                        direction TEXT NOT NULL,
                        strategy_version TEXT NOT NULL,
                        git_sha TEXT NOT NULL,
                        code_hash TEXT NOT NULL,
                        config_hash TEXT NOT NULL,
                        leverage REAL NOT NULL,
                        margin_allocated_usdt REAL NOT NULL,
                        est_liq_price REAL NOT NULL,
                        opened_at_ms INTEGER NOT NULL,
                        entry REAL NOT NULL,
                        qty REAL NOT NULL,
                        notional REAL NOT NULL,
                        risk_usdt REAL NOT NULL,
                        trail_stop REAL NOT NULL,
                        extreme REAL NOT NULL,
                        funding_pnl REAL NOT NULL DEFAULT 0.0,
                        legs_filled INTEGER NOT NULL DEFAULT 1,
                        pending_legs_json TEXT NOT NULL DEFAULT '[]',
                        payload_json TEXT NOT NULL,
                        updated_at_utc TEXT NOT NULL,
                        PRIMARY KEY (account_key, pos_key)
                    )
                    """,
                    "INSERT INTO paper_positions_new SELECT * FROM paper_positions",
                    "DROP TABLE paper_positions",
                    "ALTER TABLE paper_positions_new RENAME TO paper_positions",
                ):
                    self.conn.execute(stmt)

            def _paper_trades_pk_cols() -> list[str]:
                return [
                    str(row["name"])
                    for row in sorted(
                        (
                            r
                            for r in self.conn.execute("PRAGMA table_info(paper_trades)").fetchall()
                            if int(r["pk"]) > 0
                        ),
                        key=lambda r: int(r["pk"]),
                    )
                ]

            pt_pks = _paper_trades_pk_cols()
            if pt_pks == ["trade_id"]:
                for stmt in (
                    """
                    CREATE TABLE paper_trades_new (
                        trade_id TEXT NOT NULL,
                        account_key TEXT NOT NULL DEFAULT 'default',
                        mode TEXT NOT NULL DEFAULT 'PAPER',
                        strategy_version TEXT NOT NULL,
                        git_sha TEXT NOT NULL,
                        code_hash TEXT NOT NULL,
                        config_hash TEXT NOT NULL,
                        sleeve TEXT NOT NULL,
                        symbol TEXT NOT NULL,
                        direction TEXT NOT NULL,
                        leverage REAL NOT NULL,
                        legs_filled INTEGER NOT NULL,
                        opened_at_ms INTEGER NOT NULL,
                        closed_at_ms INTEGER NOT NULL,
                        entry REAL NOT NULL,
                        exit REAL NOT NULL,
                        net_pnl REAL NOT NULL,
                        net_r REAL NOT NULL,
                        fees REAL NOT NULL,
                        funding REAL NOT NULL,
                        equity_after REAL NOT NULL,
                        exit_reason TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        PRIMARY KEY (account_key, trade_id)
                    )
                    """,
                    "INSERT INTO paper_trades_new SELECT * FROM paper_trades",
                    "DROP TABLE paper_trades",
                    "ALTER TABLE paper_trades_new RENAME TO paper_trades",
                ):
                    self.conn.execute(stmt)
                pt_pks = _paper_trades_pk_cols()
            if pt_pks != ["account_key", "trade_id"]:
                raise RuntimeError(
                    f"Incompatible paper_trades primary key {pt_pks}; expected ['account_key', 'trade_id']"
                )

            cyc_cols = {
                row["name"]
                for row in self.conn.execute("PRAGMA table_info(paper_cycles)").fetchall()
            }
            if "account_key" not in cyc_cols:
                self.conn.execute(
                    "ALTER TABLE paper_cycles ADD COLUMN account_key TEXT NOT NULL DEFAULT 'v3.5-cta-core-h1'"
                )
                self.conn.execute(
                    "UPDATE paper_cycles SET account_key = strategy_version WHERE strategy_version IS NOT NULL AND strategy_version != ''"
                )
            if "bar_close_ms" not in cyc_cols:
                self.conn.execute("ALTER TABLE paper_cycles ADD COLUMN bar_close_ms INTEGER")
            if "status" not in cyc_cols:
                self.conn.execute(
                    "ALTER TABLE paper_cycles ADD COLUMN status TEXT NOT NULL DEFAULT 'COMPLETED' CHECK (status IN ('COMPLETED', 'NOOP', 'ERROR'))"
                )
            if "closed_bar_digest" not in cyc_cols:
                self.conn.execute("ALTER TABLE paper_cycles ADD COLUMN closed_bar_digest TEXT")
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_paper_cycles_account ON paper_cycles (account_key, id DESC)"
            )
            self.conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_paper_cycles_settled_bar
                    ON paper_cycles (account_key, bar_close_ms)
                    WHERE status = 'COMPLETED' AND bar_close_ms IS NOT NULL
                """
            )

            qt_cols = {
                row["name"]
                for row in self.conn.execute("PRAGMA table_info(paper_quote_telemetry)").fetchall()
            }
            if "account_key" not in qt_cols:
                self.conn.execute(
                    "ALTER TABLE paper_quote_telemetry ADD COLUMN account_key TEXT NOT NULL DEFAULT 'v3.5-cta-core-h1'"
                )
                self.conn.execute(
                    "UPDATE paper_quote_telemetry SET account_key = strategy_version WHERE strategy_version IS NOT NULL AND strategy_version != ''"
                )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_paper_quote_telemetry_account ON paper_quote_telemetry (account_key, bar_close_ms DESC)"
            )

            snap_count = self.conn.execute("SELECT COUNT(*) FROM paper_equity_snapshots").fetchone()[0]
            if int(snap_count or 0) == 0:
                rows = self.conn.execute(
                    "SELECT account_key, scanned_at_utc, strategy_version, equity_usdt, open_positions_count, closed_count FROM paper_cycles ORDER BY id ASC"
                ).fetchall()
                peaks: dict[str, float] = {}
                for r in rows:
                    acc_k = str(r["account_key"] or r["strategy_version"] or "v3.5-cta-core-h1")
                    eq = float(r["equity_usdt"])
                    pk = max(peaks.get(acc_k, eq), eq)
                    peaks[acc_k] = pk
                    dd = max(0.0, ((pk - eq) / pk) * 100.0) if pk > 0 else 0.0
                    try:
                        dt = datetime.fromisoformat(str(r["scanned_at_utc"]).replace("Z", "+00:00"))
                        ms = int(dt.timestamp() * 1000)
                    except ValueError:
                        ms = 0
                    self.conn.execute(
                        """
                        INSERT OR IGNORE INTO paper_equity_snapshots (
                            account_key, scanned_at_utc, bar_close_ms, equity_usdt, mtm_equity_usdt,
                            peak_mtm_equity, mtm_dd_pct, open_positions_count, closed_count, is_sample
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                        """,
                        (
                            acc_k,
                            str(r["scanned_at_utc"]),
                            ms,
                            eq,
                            eq,
                            pk,
                            round(dd, 4),
                            int(r["open_positions_count"] or 0),
                            int(r["closed_count"] or 0),
                        ),
                    )

            fk_violations = self.conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_violations:
                raise RuntimeError(
                    f"Foreign key check failed during StateDB migration: {[tuple(r) for r in fk_violations]}"
                )
            self.conn.execute(f"PRAGMA user_version = {STATEDB_SCHEMA_VERSION}")

    def close(self) -> None:
        self.conn.close()

    def get_or_init_daily_state(
        self, date_utc: str, equity: float, account_key: str = "default"
    ) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM daily_risk_state WHERE account_key = ? AND date_utc = ?",
            (account_key, date_utc),
        ).fetchone()
        if row is None:
            with self.transaction():
                row = self.conn.execute(
                    "SELECT * FROM daily_risk_state WHERE account_key = ? AND date_utc = ?",
                    (account_key, date_utc),
                ).fetchone()
                if row is None:
                    self.conn.execute(
                        """
                        INSERT INTO daily_risk_state (
                            account_key, date_utc, starting_equity, realized_pnl, consecutive_losses, locked, lock_reason
                        )
                        VALUES (?, ?, ?, 0.0, 0, 0, NULL)
                        """,
                        (account_key, date_utc, equity),
                    )
                    row = self.conn.execute(
                        "SELECT * FROM daily_risk_state WHERE account_key = ? AND date_utc = ?",
                        (account_key, date_utc),
                    ).fetchone()
        return dict(row)

    def update_daily_state(
        self,
        date_utc: str,
        realized_pnl: float,
        consecutive_losses: int,
        locked: bool,
        lock_reason: str | None,
        account_key: str = "default",
    ) -> None:
        with self.transaction():
            self.conn.execute(
                """
                UPDATE daily_risk_state
                SET realized_pnl = ?, consecutive_losses = ?, locked = ?, lock_reason = ?
                WHERE account_key = ? AND date_utc = ?
                """,
                (realized_pnl, consecutive_losses, 1 if locked else 0, lock_reason, account_key, date_utc),
            )

    def replace_backtest_trades(self, trades: list[dict[str, Any]]) -> None:
        with self.transaction():
            self.conn.execute("DELETE FROM trades WHERE mode = 'BACKTEST'")
            for t in trades:
                self.conn.execute(
                    """
                    INSERT OR REPLACE INTO trades (
                        trade_id, mode, direction, setup_type, opened_at_ms, closed_at_ms,
                        entry_price, exit_price, stop_loss, take_profit, qty_btc, notional_usdt,
                        leverage, risk_usdt, gross_pnl_usdt, fees_usdt, funding_pnl_usdt,
                        net_pnl_usdt, net_r, mae_r, mfe_r, exit_reason, confluence_count,
                        confluences_json, equity_after_usdt
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        t["trade_id"],
                        t["mode"],
                        t["direction"],
                        t["setup_type"],
                        t["opened_at_ms"],
                        t["closed_at_ms"],
                        t["entry_price"],
                        t["exit_price"],
                        t["stop_loss"],
                        t["take_profit"],
                        t["qty_btc"],
                        t["notional_usdt"],
                        t["leverage"],
                        t["risk_usdt"],
                        t["gross_pnl_usdt"],
                        t["fees_usdt"],
                        t["funding_pnl_usdt"],
                        t["net_pnl_usdt"],
                        t["net_r"],
                        t["mae_r"],
                        t["mfe_r"],
                        t["exit_reason"],
                        t["confluence_count"],
                        json.dumps(t["confluences"]),
                        t["equity_after_usdt"],
                    ),
                )

    def enqueue_sheet_row(
        self, tab_name: str, idempotency_key: str, payload: dict[str, Any], created_at_utc: str
    ) -> None:
        with self.transaction():
            self.conn.execute(
                """
                INSERT OR IGNORE INTO sheets_outbox (tab_name, idempotency_key, payload_json, created_at_utc)
                VALUES (?, ?, ?, ?)
                """,
                (tab_name, idempotency_key, json.dumps(payload), created_at_utc),
            )

    def record_paper_cycle(self, cycle: dict[str, Any], account_key: str | None = None) -> int:
        resolved_key = str(account_key or cycle.get("account_key") or "v3.5-cta-core-h1")
        status = str(cycle.get("status", "COMPLETED"))
        if status not in ("COMPLETED", "NOOP", "ERROR"):
            raise ValueError(
                f"Invalid paper_cycles status {status!r}; expected 'COMPLETED', 'NOOP', or 'ERROR'"
            )
        bar_close_ms_raw = cycle.get("bar_close_ms")
        bar_close_ms = int(bar_close_ms_raw) if bar_close_ms_raw is not None else None
        closed_bar_digest = cycle.get("closed_bar_digest")
        with self.transaction():
            cur = self.conn.execute(
                """
                INSERT INTO paper_cycles (
                    account_key, scanned_at_utc, bar_close_ms, status, closed_bar_digest,
                    strategy_version, git_sha, working_tree_status, allow_dirty,
                    config_hash, code_hash, equity_usdt, macro_regime, cb_locked,
                    open_positions_count, new_entries_count, closed_count, errors_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    resolved_key,
                    cycle["scanned_at_utc"],
                    bar_close_ms,
                    status,
                    str(closed_bar_digest) if closed_bar_digest is not None else None,
                    cycle["strategy_version"],
                    cycle["git_sha"],
                    cycle["working_tree_status"],
                    1 if cycle.get("allow_dirty") else 0,
                    cycle["config_hash"],
                    cycle["code_hash"],
                    float(cycle["equity_usdt"]),
                    cycle["macro_regime"],
                    1 if cycle.get("cb_locked") else 0,
                    int(cycle.get("open_positions_count", 0)),
                    int(cycle.get("new_entries_count", 0)),
                    int(cycle.get("closed_count", 0)),
                    json.dumps(cycle.get("errors", [])),
                ),
            )
            return int(cur.lastrowid or 0)

    def get_completed_cycle_for_bar(
        self, account_key: str, bar_close_ms: int
    ) -> dict[str, Any] | None:
        row = self.conn.execute(
            """
            SELECT * FROM paper_cycles
            WHERE account_key = ? AND bar_close_ms = ? AND status = 'COMPLETED'
            LIMIT 1
            """,
            (account_key, int(bar_close_ms)),
        ).fetchone()
        return dict(row) if row is not None else None

    def verify_or_skip_settled_bar(
        self,
        *,
        account_key: str,
        bar_close_ms: int,
        closed_bar_digest: str,
    ) -> bool:
        """
        Return False if (account_key, bar_close_ms) has not completed yet (ignoring ERROR rows).
        Return True if already COMPLETED with identical closed-bar digest (idempotent no-op).
        Raise CycleIdempotencyConflictError if closed-bar facts differ.
        """
        existing = self.get_completed_cycle_for_bar(account_key, bar_close_ms)
        if existing is None:
            return False
        prior_digest = existing.get("closed_bar_digest")
        if prior_digest is None or str(prior_digest) != str(closed_bar_digest):
            raise CycleIdempotencyConflictError(
                f"Cycle conflict on ({account_key}, {bar_close_ms}): prior digest {prior_digest} != {closed_bar_digest}"
            )
        return True

    def load_paper_state(self, account_key: str = "default") -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM paper_account_state WHERE account_key = ?",
            (account_key,),
        ).fetchone()
        if row is None:
            return None

        pos_rows = self.conn.execute(
            "SELECT pos_key, payload_json FROM paper_positions WHERE account_key = ? ORDER BY opened_at_ms ASC, pos_key ASC",
            (account_key,),
        ).fetchall()
        open_positions = {r["pos_key"]: json.loads(r["payload_json"]) for r in pos_rows}

        trade_rows = self.conn.execute(
            "SELECT payload_json FROM paper_trades WHERE account_key = ? ORDER BY closed_at_ms ASC, trade_id ASC",
            (account_key,),
        ).fetchall()
        closed_trades = [json.loads(r["payload_json"]) for r in trade_rows]
        liquidations_count = sum(
            1
            for t in closed_trades
            if str(t.get("exit_reason", "")).upper() == "LIQUIDATION"
        )

        version_identity = json.loads(row["version_identity_json"])
        return {
            "strategy_version": row["strategy_version"],
            "mode": row["mode"],
            "initial_equity_usdt": float(row["initial_equity_usdt"]),
            "equity_usdt": float(row["equity_usdt"]),
            "peak_mtm_equity": float(row["peak_mtm_equity"])
            if row["peak_mtm_equity"] is not None
            else float(row["equity_usdt"]),
            "mtm_dd_pct": float(row["mtm_dd_pct"]) if row["mtm_dd_pct"] is not None else 0.0,
            "h1_tier": str(row["h1_tier"] or "NORMAL_5PCT"),
            "active_risk_pct": float(row["active_risk_pct"])
            if row["active_risk_pct"] is not None
            else 1.0,
            "open_positions": open_positions,
            "week_counts": json.loads(row["week_counts_json"]),
            "closed_count": int(row["closed_count"]),
            "closed_trades": closed_trades,
            "liquidations_count": liquidations_count,
            "last_bar_ms_by_symbol": json.loads(row["last_bar_ms_json"]),
            "version_identity": version_identity,
            **({"unsettled_funding": version_identity.get("unsettled_funding", {})}
               if "unsettled_funding" in version_identity else {}),
            "state_authority": "sqlite",
        }

    def save_paper_state(
        self,
        state: dict[str, Any],
        account_key: str = "default",
        *,
        new_closed_trades: list[dict[str, Any]] | None = None,
    ) -> None:
        now_utc = datetime.now(tz=timezone.utc).isoformat()
        open_positions = state.get("open_positions", {})
        closed_trades = state.get("closed_trades", [])
        equity_val = float(state.get("equity_usdt", 10000.0))
        peak_mtm = float(state.get("peak_mtm_equity", equity_val))
        mtm_dd = float(state.get("mtm_dd_pct", 0.0))
        h1_tier = str(state.get("h1_tier", "NORMAL_5PCT"))
        active_risk = float(state.get("active_risk_pct", 1.0))
        version_identity = dict(state.get("version_identity", {}))
        if "unsettled_funding" in state:
            version_identity["unsettled_funding"] = state["unsettled_funding"]

        with self.transaction():
            self.conn.execute(
                """
                INSERT INTO paper_account_state (
                    account_key, strategy_version, mode, initial_equity_usdt, equity_usdt,
                    peak_mtm_equity, mtm_dd_pct, h1_tier, active_risk_pct,
                    closed_count, week_counts_json, last_bar_ms_json, version_identity_json, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_key) DO UPDATE SET
                    strategy_version = excluded.strategy_version,
                    mode = excluded.mode,
                    initial_equity_usdt = excluded.initial_equity_usdt,
                    equity_usdt = excluded.equity_usdt,
                    peak_mtm_equity = excluded.peak_mtm_equity,
                    mtm_dd_pct = excluded.mtm_dd_pct,
                    h1_tier = excluded.h1_tier,
                    active_risk_pct = excluded.active_risk_pct,
                    closed_count = excluded.closed_count,
                    week_counts_json = excluded.week_counts_json,
                    last_bar_ms_json = excluded.last_bar_ms_json,
                    version_identity_json = excluded.version_identity_json,
                    updated_at_utc = excluded.updated_at_utc
                """,
                (
                    account_key,
                    str(state.get("strategy_version", "")),
                    str(state.get("mode", "PAPER")),
                    float(state.get("initial_equity_usdt", 10000.0)),
                    equity_val,
                    peak_mtm,
                    mtm_dd,
                    h1_tier,
                    active_risk,
                    int(state.get("closed_count", len(closed_trades))),
                    json.dumps(state.get("week_counts", {})),
                    json.dumps(state.get("last_bar_ms_by_symbol", {})),
                    json.dumps(version_identity),
                    now_utc,
                ),
            )

            existing_keys = {
                r["pos_key"]
                for r in self.conn.execute(
                    "SELECT pos_key FROM paper_positions WHERE account_key = ?",
                    (account_key,),
                ).fetchall()
            }
            for stale_key in existing_keys - set(open_positions.keys()):
                self.conn.execute(
                    "DELETE FROM paper_positions WHERE pos_key = ? AND account_key = ?",
                    (stale_key, account_key),
                )

            for pos_key, pos in open_positions.items():
                self.conn.execute(
                    """
                    INSERT INTO paper_positions (
                        pos_key, account_key, symbol, sleeve, tier, direction,
                        strategy_version, git_sha, code_hash, config_hash,
                        leverage, margin_allocated_usdt, est_liq_price, opened_at_ms,
                        entry, qty, notional, risk_usdt, trail_stop, extreme,
                        funding_pnl, legs_filled, pending_legs_json, payload_json, updated_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_key, pos_key) DO UPDATE SET
                        symbol = excluded.symbol,
                        sleeve = excluded.sleeve,
                        tier = excluded.tier,
                        direction = excluded.direction,
                        strategy_version = excluded.strategy_version,
                        git_sha = excluded.git_sha,
                        code_hash = excluded.code_hash,
                        config_hash = excluded.config_hash,
                        leverage = excluded.leverage,
                        margin_allocated_usdt = excluded.margin_allocated_usdt,
                        est_liq_price = excluded.est_liq_price,
                        opened_at_ms = excluded.opened_at_ms,
                        entry = excluded.entry,
                        qty = excluded.qty,
                        notional = excluded.notional,
                        risk_usdt = excluded.risk_usdt,
                        trail_stop = excluded.trail_stop,
                        extreme = excluded.extreme,
                        funding_pnl = excluded.funding_pnl,
                        legs_filled = excluded.legs_filled,
                        pending_legs_json = excluded.pending_legs_json,
                        payload_json = excluded.payload_json,
                        updated_at_utc = excluded.updated_at_utc
                    """,
                    (
                        pos_key,
                        account_key,
                        str(pos["symbol"]),
                        str(pos.get("sleeve", "CTA")),
                        str(pos.get("tier", "CORE")),
                        str(pos["direction"]),
                        str(pos.get("strategy_version", state.get("strategy_version", ""))),
                        str(pos.get("git_sha", "")),
                        str(pos.get("code_hash", "")),
                        str(pos.get("config_hash", "")),
                        float(pos.get("leverage", 5.0) or 0.0),
                        float(pos.get("margin_allocated_usdt") or 0.0),
                        float(pos.get("est_liq_price") or 0.0),
                        int(pos["opened_at_ms"]),
                        float(pos["entry"]),
                        float(pos["qty"]),
                        float(pos["notional"]),
                        float(pos["risk_usdt"]),
                        float(pos["trail_stop"]),
                        float(pos["extreme"]),
                        float(pos.get("funding_pnl", 0.0)),
                        int(pos.get("legs_filled", 1)),
                        json.dumps(pos.get("pending_legs", [])),
                        json.dumps(pos),
                        now_utc,
                    ),
                )

            if new_closed_trades is not None:
                trades_to_insert = list(new_closed_trades)
            else:
                existing_trade_ids = {
                    str(r["trade_id"])
                    for r in self.conn.execute(
                        "SELECT trade_id FROM paper_trades WHERE account_key = ?",
                        (account_key,),
                    ).fetchall()
                }
                trades_to_insert = [
                    tr for tr in closed_trades if str(tr["trade_id"]) not in existing_trade_ids
                ]

            for tr in trades_to_insert:
                self.conn.execute(
                    """
                    INSERT INTO paper_trades (
                        trade_id, account_key, mode, strategy_version, git_sha, code_hash, config_hash,
                        sleeve, symbol, direction, leverage, legs_filled, opened_at_ms, closed_at_ms,
                        entry, exit, net_pnl, net_r, fees, funding, equity_after, exit_reason, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(tr["trade_id"]),
                        account_key,
                        str(tr.get("mode", "PAPER")),
                        str(tr.get("strategy_version", state.get("strategy_version", ""))),
                        str(tr.get("git_sha", "")),
                        str(tr.get("code_hash", "")),
                        str(tr.get("config_hash", "")),
                        str(tr.get("sleeve", "CTA")),
                        str(tr["symbol"]),
                        str(tr["direction"]),
                        float(tr.get("leverage", 5.0) or 0.0),
                        int(tr.get("legs_filled", 1)),
                        int(tr["opened_at_ms"]),
                        int(tr["closed_at_ms"]),
                        float(tr["entry"]),
                        float(tr["exit"]),
                        float(tr["net_pnl"]),
                        float(tr["net_r"]),
                        float(tr["fees"]),
                        float(tr["funding"]),
                        float(tr["equity_after"]),
                        str(tr.get("exit_reason", "TRAIL_STOP")),
                        json.dumps(tr),
                    ),
                )

    def record_quote_telemetry(
        self,
        records: list[dict[str, Any]],
        cycle_id: int | None = None,
        account_key: str | None = None,
    ) -> int:
        if not records:
            return 0
        with self.transaction():
            for rec in records:
                resolved_key = str(rec.get("account_key") or account_key or "v3.5-cta-core-h1")
                self.conn.execute(
                    """
                    INSERT INTO paper_quote_telemetry (
                        cycle_id, account_key, scanned_at_utc, symbol, bar_close_ms, event_type, direction,
                        close_t, best_bid, best_ask, mid_price, spread_bps,
                        implementation_shortfall_bps, strategy_version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cycle_id,
                        resolved_key,
                        str(rec["scanned_at_utc"]),
                        str(rec["symbol"]),
                        int(rec["bar_close_ms"]),
                        str(rec.get("event_type", "SCAN")),
                        rec.get("direction"),
                        float(rec["close_t"]),
                        float(rec["best_bid"]) if rec.get("best_bid") is not None else None,
                        float(rec["best_ask"]) if rec.get("best_ask") is not None else None,
                        float(rec["mid_price"]) if rec.get("mid_price") is not None else None,
                        float(rec["spread_bps"]) if rec.get("spread_bps") is not None else None,
                        (
                            float(rec["implementation_shortfall_bps"])
                            if rec.get("implementation_shortfall_bps") is not None
                            else None
                        ),
                        str(rec.get("strategy_version", "")),
                    ),
                )
            return len(records)

    def record_equity_snapshot(
        self,
        *,
        account_key: str,
        scanned_at_utc: str,
        bar_close_ms: int,
        equity_usdt: float,
        mtm_equity_usdt: float,
        peak_mtm_equity: float,
        mtm_dd_pct: float,
        open_positions_count: int,
        closed_count: int,
        is_sample: bool = False,
    ) -> None:
        with self.transaction():
            self.conn.execute(
                """
                INSERT INTO paper_equity_snapshots (
                    account_key, scanned_at_utc, bar_close_ms, equity_usdt, mtm_equity_usdt,
                    peak_mtm_equity, mtm_dd_pct, open_positions_count, closed_count, is_sample
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_key, scanned_at_utc) DO UPDATE SET
                    bar_close_ms = excluded.bar_close_ms,
                    equity_usdt = excluded.equity_usdt,
                    mtm_equity_usdt = excluded.mtm_equity_usdt,
                    peak_mtm_equity = excluded.peak_mtm_equity,
                    mtm_dd_pct = excluded.mtm_dd_pct,
                    open_positions_count = excluded.open_positions_count,
                    closed_count = excluded.closed_count,
                    is_sample = excluded.is_sample
                """,
                (
                    account_key,
                    scanned_at_utc,
                    int(bar_close_ms),
                    float(equity_usdt),
                    float(mtm_equity_usdt),
                    float(peak_mtm_equity),
                    float(mtm_dd_pct),
                    int(open_positions_count),
                    int(closed_count),
                    1 if is_sample else 0,
                ),
            )

    def load_equity_snapshots(self, account_key: str, limit: int = 1000) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM paper_equity_snapshots
            WHERE account_key = ?
            ORDER BY bar_close_ms ASC, scanned_at_utc ASC
            LIMIT ?
            """,
            (account_key, int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    def record_bar_audit(
        self,
        *,
        account_key: str,
        scanned_at_utc: str,
        bar_close_ms: int,
        strategy_version: str,
        macro_regime: str,
        cb_locked: bool,
        cb_reason: str | None,
        soak_status: str = "PASS",
        liquidations_count: int = 0,
        diagnostics: dict[str, Any] | None = None,
        filter_skips: dict[str, Any] | None = None,
        errors: list[str] | None = None,
        is_sample: bool = False,
    ) -> None:
        with self.transaction():
            self.conn.execute(
                """
                INSERT INTO paper_bar_audits (
                    account_key, scanned_at_utc, bar_close_ms, strategy_version,
                    macro_regime, cb_locked, cb_reason, soak_status, liquidations_count,
                    diagnostics_json, filter_skips_json, errors_json, is_sample
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_key, scanned_at_utc) DO UPDATE SET
                    bar_close_ms = excluded.bar_close_ms,
                    strategy_version = excluded.strategy_version,
                    macro_regime = excluded.macro_regime,
                    cb_locked = excluded.cb_locked,
                    cb_reason = excluded.cb_reason,
                    soak_status = excluded.soak_status,
                    liquidations_count = excluded.liquidations_count,
                    diagnostics_json = excluded.diagnostics_json,
                    filter_skips_json = excluded.filter_skips_json,
                    errors_json = excluded.errors_json,
                    is_sample = excluded.is_sample
                """,
                (
                    account_key,
                    scanned_at_utc,
                    int(bar_close_ms),
                    strategy_version,
                    macro_regime,
                    1 if cb_locked else 0,
                    cb_reason,
                    soak_status,
                    int(liquidations_count),
                    json.dumps(diagnostics or {}),
                    json.dumps(filter_skips or {}),
                    json.dumps(errors or []),
                    1 if is_sample else 0,
                ),
            )

    def record_cycle_failure_audit(
        self,
        *,
        account_key: str,
        scanned_at_utc: str,
        bar_close_ms: int | None,
        strategy_version: str,
        git_sha: str,
        working_tree_status: str,
        allow_dirty: bool,
        config_hash: str,
        code_hash: str,
        equity_usdt: float,
        macro_regime: str,
        cb_locked: bool,
        cb_reason: str | None,
        open_positions_count: int,
        errors: list[str],
        liquidations_count: int = 0,
        diagnostics: dict[str, Any] | None = None,
        filter_skips: dict[str, Any] | None = None,
        error_stage: str = "tier1_cycle",
        error_class: str = "CycleError",
        error_message: str | None = None,
        soak_status: str = "ERROR",
        rollback_confirmed: bool = True,
    ) -> int:
        """Persist Tier-2 failure observability after Tier-1 rollback (never inside active Tier-1 tx)."""
        if self._tx_depth > 0 or self.conn.in_transaction:
            raise RuntimeError(
                "record_cycle_failure_audit must execute outside an active Tier-1 transaction"
            )
        audit_bar_ms = int(bar_close_ms or 0)
        occurred_dt = datetime.fromisoformat(str(scanned_at_utc).replace("Z", "+00:00"))
        sanitized_errors = [_sanitize_error_str(e) for e in errors]
        raw_err = error_message if error_message is not None else (errors[-1] if errors else "cycle failed")
        err_msg = _sanitize_error_str(raw_err) or "cycle failed"
        with self.transaction():
            cycle_id = self.record_paper_cycle(
                {
                    "account_key": account_key,
                    "scanned_at_utc": scanned_at_utc,
                    "bar_close_ms": bar_close_ms,
                    "status": "ERROR",
                    "closed_bar_digest": None,
                    "strategy_version": strategy_version,
                    "git_sha": git_sha,
                    "working_tree_status": working_tree_status,
                    "allow_dirty": allow_dirty,
                    "config_hash": config_hash,
                    "code_hash": code_hash,
                    "equity_usdt": equity_usdt,
                    "macro_regime": macro_regime,
                    "cb_locked": cb_locked,
                    "open_positions_count": open_positions_count,
                    "new_entries_count": 0,
                    "closed_count": 0,
                    "errors": sanitized_errors,
                },
                account_key=account_key,
            )
            self.record_bar_audit(
                account_key=account_key,
                scanned_at_utc=scanned_at_utc,
                bar_close_ms=audit_bar_ms,
                strategy_version=strategy_version,
                macro_regime=macro_regime,
                cb_locked=cb_locked,
                cb_reason=cb_reason,
                soak_status=str(soak_status or "ERROR"),
                liquidations_count=liquidations_count,
                diagnostics=diagnostics,
                filter_skips=filter_skips,
                errors=sanitized_errors,
            )
            self.append_paper_event(
                PaperEvent(
                    event_type="paper.cycle.failed.v1",
                    aggregate_type="paper_cycle",
                    aggregate_id=f"{account_key}:{audit_bar_ms}",
                    occurred_at_utc=occurred_dt,
                    source="engine.paper_loop",
                    actor="system",
                    idempotency_key=f"fail:{account_key}:{audit_bar_ms}:{cycle_id}",
                    payload={
                        "account_key": account_key,
                        "bar_close_ms": int(bar_close_ms) if bar_close_ms is not None else None,
                        "error_stage": _sanitize_error_str(error_stage, 64) or "tier1_cycle",
                        "error_class": _sanitize_error_str(error_class, 64) or "CycleError",
                        "error_message": err_msg,
                        "rollback_confirmed": bool(rollback_confirmed),
                    },
                )
            )
            return cycle_id

    @staticmethod
    def _row_to_paper_event(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "sequence": int(row["sequence"]),
            "event_id": str(row["event_id"]),
            "event_type": str(row["event_type"]),
            "schema_version": int(row["schema_version"]),
            "aggregate_type": str(row["aggregate_type"]),
            "aggregate_id": str(row["aggregate_id"]),
            "occurred_at_utc": str(row["occurred_at_utc"]),
            "recorded_at_utc": str(row["recorded_at_utc"]),
            "source": str(row["source"]),
            "actor": str(row["actor"]),
            "correlation_id": row["correlation_id"],
            "causation_id": row["causation_id"],
            "idempotency_key": row["idempotency_key"],
            "payload": json.loads(row["payload_json"]),
        }

    @staticmethod
    def _prepare_paper_event(event: PaperEvent) -> tuple[str, str, str]:
        if event.aggregate_type not in VALID_PAPER_AGGREGATE_TYPES:
            raise ValueError(f"Invalid aggregate_type: {event.aggregate_type!r}")
        if not event.aggregate_id or not str(event.aggregate_id).strip():
            raise ValueError("aggregate_id must be non-empty")
        if int(event.schema_version) < 1:
            raise ValueError("schema_version must be >= 1")
        if not event.source or not str(event.source).strip():
            raise ValueError("source must be non-empty")
        if not event.actor or not str(event.actor).strip():
            raise ValueError("actor must be non-empty")
        if event.idempotency_key is not None and not str(event.idempotency_key).strip():
            raise ValueError("idempotency_key must be non-empty when provided")
        uuid.UUID(str(event.event_id))
        occ_iso = _normalize_utc(event.occurred_at_utc)
        rec_iso = datetime.now(tz=timezone.utc).isoformat()
        canonical_payload = _validate_paper_event_payload(event.event_type, event.payload)
        return occ_iso, rec_iso, canonical_payload

    def append_paper_event(self, event: PaperEvent) -> dict[str, Any]:
        """Append one validated paper event; idempotency excludes correlation_id/event_id/recorded_at_utc."""
        return self.append_paper_events([event])[0]

    def append_paper_events(self, events: Sequence[PaperEvent]) -> list[dict[str, Any]]:
        """Atomically append a batch of validated paper events."""
        if not events:
            return []
        prepared = [(ev, *self._prepare_paper_event(ev)) for ev in events]
        out: list[dict[str, Any]] = []
        with self.transaction():
            for ev, occ_iso, rec_iso, canonical_payload in prepared:
                if ev.idempotency_key is not None:
                    existing = self.conn.execute(
                        "SELECT * FROM paper_events WHERE source = ? AND idempotency_key = ?",
                        (ev.source, ev.idempotency_key),
                    ).fetchone()
                    if existing is not None:
                        existing_canonical = json.dumps(
                            json.loads(existing["payload_json"]),
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                        existing_occ = _parse_iso_utc(existing["occurred_at_utc"])
                        same_fact = (
                            str(existing["event_type"]) == ev.event_type
                            and int(existing["schema_version"]) == int(ev.schema_version)
                            and str(existing["aggregate_type"]) == ev.aggregate_type
                            and str(existing["aggregate_id"]) == ev.aggregate_id
                            and existing_occ == occ_iso
                            and str(existing["actor"]) == ev.actor
                            and existing["causation_id"] == ev.causation_id
                            and existing_canonical == canonical_payload
                        )
                        if not same_fact:
                            raise PaperEventIdempotencyConflictError(
                                f"Idempotency conflict on ({ev.source}, {ev.idempotency_key})"
                            )
                        out.append(self._row_to_paper_event(existing))
                        continue

                self.conn.execute(
                    """
                    INSERT INTO paper_events (
                        event_id, event_type, schema_version, aggregate_type, aggregate_id,
                        occurred_at_utc, recorded_at_utc, source, actor,
                        correlation_id, causation_id, idempotency_key, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(ev.event_id),
                        ev.event_type,
                        int(ev.schema_version),
                        ev.aggregate_type,
                        str(ev.aggregate_id),
                        occ_iso,
                        rec_iso,
                        ev.source,
                        ev.actor,
                        ev.correlation_id,
                        ev.causation_id,
                        ev.idempotency_key,
                        canonical_payload,
                    ),
                )
                row = self.conn.execute(
                    "SELECT * FROM paper_events WHERE event_id = ?",
                    (str(ev.event_id),),
                ).fetchone()
                assert row is not None
                out.append(self._row_to_paper_event(row))
        return out

    def get_paper_event(self, event_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM paper_events WHERE event_id = ?",
            (str(event_id),),
        ).fetchone()
        return self._row_to_paper_event(row) if row is not None else None

    def list_paper_events(
        self,
        *,
        event_type: str | None = None,
        limit: int = 100,
        before_sequence: int | None = None,
    ) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 500))
        clauses: list[str] = []
        params: list[Any] = []
        if event_type is not None:
            clauses.append("event_type = ?")
            params.append(event_type)
        if before_sequence is not None:
            clauses.append("sequence < ?")
            params.append(int(before_sequence))
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(capped)
        rows = self.conn.execute(
            f"SELECT * FROM paper_events {where_sql} ORDER BY sequence DESC LIMIT ?",
            params,
        ).fetchall()
        return [self._row_to_paper_event(r) for r in rows]

    def list_paper_aggregate_events(
        self,
        aggregate_type: str,
        aggregate_id: str,
        *,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), 500))
        rows = self.conn.execute(
            """
            SELECT * FROM paper_events
            WHERE aggregate_type = ? AND aggregate_id = ?
            ORDER BY sequence ASC
            LIMIT ?
            """,
            (aggregate_type, aggregate_id, capped),
        ).fetchall()
        return [self._row_to_paper_event(r) for r in rows]

    def load_latest_bar_audit(self, account_key: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            """
            SELECT * FROM paper_bar_audits
            WHERE account_key = ?
            ORDER BY scanned_at_utc DESC
            LIMIT 1
            """,
            (account_key,),
        ).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["diagnostics"] = json.loads(out.pop("diagnostics_json", "{}") or "{}")
        out["filter_skips"] = json.loads(out.pop("filter_skips_json", "{}") or "{}")
        out["errors"] = json.loads(out.pop("errors_json", "[]") or "[]")
        out["cb_locked"] = bool(out.get("cb_locked", 0))
        return out

    def load_latest_operational_soak_status(self, account_key: str) -> str | None:
        """Return most recent operational soak status (PASS/WARN/KILL_TRIGGERED), skipping failure rows."""
        row = self.conn.execute(
            """
            SELECT soak_status FROM paper_bar_audits
            WHERE account_key = ?
              AND soak_status NOT IN ('ERROR', 'DEGRADED_DATA', 'GAP_EXCEEDS_WARMUP')
            ORDER BY scanned_at_utc DESC
            LIMIT 1
            """,
            (account_key,),
        ).fetchone()
        if row is None:
            return None
        return str(row["soak_status"])

    def load_max_audit_or_snapshot_ts(self, account_key: str) -> datetime | None:
        """Return max scanned_at_utc across bar audits and equity snapshots for monotonic ordering."""
        rows = self.conn.execute(
            """
            SELECT scanned_at_utc FROM (
                SELECT MAX(scanned_at_utc) AS scanned_at_utc FROM paper_bar_audits WHERE account_key = ?
                UNION ALL
                SELECT MAX(scanned_at_utc) AS scanned_at_utc FROM paper_equity_snapshots WHERE account_key = ?
            )
            WHERE scanned_at_utc IS NOT NULL
            """,
            (account_key, account_key),
        ).fetchall()
        parsed: list[datetime] = []
        for row in rows:
            raw = row["scanned_at_utc"]
            if not raw:
                continue
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            parsed.append(dt.astimezone(timezone.utc))
        return max(parsed) if parsed else None

    def peek_daily_cb_status(self, account_key: str, date_utc: str) -> tuple[bool, str | None]:
        """Read daily circuit breaker lock status without inserting a new daily_risk_state row."""
        row = self.conn.execute(
            "SELECT locked, lock_reason FROM daily_risk_state WHERE account_key = ? AND date_utc = ?",
            (account_key, str(date_utc)),
        ).fetchone()
        if row is None:
            return False, None
        return bool(row["locked"]), row["lock_reason"]

    def get_quote_telemetry(
        self,
        limit: int = 200,
        account_key: str | None = None,
    ) -> list[dict[str, Any]]:
        if account_key is not None:
            rows = self.conn.execute(
                "SELECT * FROM paper_quote_telemetry WHERE account_key = ? ORDER BY id DESC LIMIT ?",
                (account_key, int(limit)),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM paper_quote_telemetry ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [dict(r) for r in rows]
