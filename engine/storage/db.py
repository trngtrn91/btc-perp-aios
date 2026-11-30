from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS daily_risk_state (
    date_utc TEXT PRIMARY KEY,
    starting_equity REAL NOT NULL,
    realized_pnl REAL NOT NULL DEFAULT 0.0,
    consecutive_losses INTEGER NOT NULL DEFAULT 0,
    locked INTEGER NOT NULL DEFAULT 0,
    lock_reason TEXT
);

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
);

CREATE TABLE IF NOT EXISTS sheets_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tab_name TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_cycles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scanned_at_utc TEXT NOT NULL,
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
);
"""


class StateDB:
    """Single ACID SQLite source of truth for risk state, trades, and Sheets outbox."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def get_or_init_daily_state(self, date_utc: str, equity: float) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM daily_risk_state WHERE date_utc = ?", (date_utc,)
        ).fetchone()
        if row is None:
            self.conn.execute(
                """
                INSERT INTO daily_risk_state (date_utc, starting_equity, realized_pnl, consecutive_losses, locked, lock_reason)
                VALUES (?, ?, 0.0, 0, 0, NULL)
                """,
                (date_utc, equity),
            )
            self.conn.commit()
            row = self.conn.execute(
                "SELECT * FROM daily_risk_state WHERE date_utc = ?", (date_utc,)
            ).fetchone()
        return dict(row)

    def update_daily_state(
        self,
        date_utc: str,
        realized_pnl: float,
        consecutive_losses: int,
        locked: bool,
        lock_reason: str | None,
    ) -> None:
        self.conn.execute(
            """
            UPDATE daily_risk_state
            SET realized_pnl = ?, consecutive_losses = ?, locked = ?, lock_reason = ?
            WHERE date_utc = ?
            """,
            (realized_pnl, consecutive_losses, 1 if locked else 0, lock_reason, date_utc),
        )
        self.conn.commit()

    def replace_backtest_trades(self, trades: list[dict[str, Any]]) -> None:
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
        self.conn.commit()

    def enqueue_sheet_row(
        self, tab_name: str, idempotency_key: str, payload: dict[str, Any], created_at_utc: str
    ) -> None:
        self.conn.execute(
            """
            INSERT OR IGNORE INTO sheets_outbox (tab_name, idempotency_key, payload_json, created_at_utc)
            VALUES (?, ?, ?, ?)
            """,
            (tab_name, idempotency_key, json.dumps(payload), created_at_utc),
        )
        self.conn.commit()

    def record_paper_cycle(self, cycle: dict[str, Any]) -> int:
        cur = self.conn.execute(
            """
            INSERT INTO paper_cycles (
                scanned_at_utc, strategy_version, git_sha, working_tree_status, allow_dirty,
                config_hash, code_hash, equity_usdt, macro_regime, cb_locked,
                open_positions_count, new_entries_count, closed_count, errors_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cycle["scanned_at_utc"],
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
        self.conn.commit()
        return int(cur.lastrowid or 0)
