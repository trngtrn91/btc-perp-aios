from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS daily_risk_state (
    account_key TEXT NOT NULL DEFAULT 'default',
    date_utc TEXT NOT NULL,
    starting_equity REAL NOT NULL,
    realized_pnl REAL NOT NULL DEFAULT 0.0,
    consecutive_losses INTEGER NOT NULL DEFAULT 0,
    locked INTEGER NOT NULL DEFAULT 0,
    lock_reason TEXT,
    PRIMARY KEY (account_key, date_utc)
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
);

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
);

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
);

CREATE TABLE IF NOT EXISTS paper_quote_telemetry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    cycle_id INTEGER,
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
);
"""


class StateDB:
    """Single ACID SQLite source of truth for risk state, trades, live paper state, and Sheets outbox."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA busy_timeout=30000;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self.conn.executescript(SCHEMA_SQL)
        self._migrate_schema()
        self.conn.commit()

    def _migrate_schema(self) -> None:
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
            self.conn.executescript(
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
                );
                INSERT INTO daily_risk_state_new (
                    account_key, date_utc, starting_equity, realized_pnl, consecutive_losses, locked, lock_reason
                )
                SELECT 'default', date_utc, starting_equity, realized_pnl, consecutive_losses, locked, lock_reason
                FROM daily_risk_state;
                DROP TABLE daily_risk_state;
                ALTER TABLE daily_risk_state_new RENAME TO daily_risk_state;
                """
            )

        pos_pk_count = sum(
            1
            for row in self.conn.execute("PRAGMA table_info(paper_positions)").fetchall()
            if int(row["pk"]) > 0
        )
        if pos_pk_count == 1:
            self.conn.executescript(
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
                );
                INSERT INTO paper_positions_new SELECT * FROM paper_positions;
                DROP TABLE paper_positions;
                ALTER TABLE paper_positions_new RENAME TO paper_positions;
                """
            )

        trade_pk_count = sum(
            1
            for row in self.conn.execute("PRAGMA table_info(paper_trades)").fetchall()
            if int(row["pk"]) > 0
        )
        if trade_pk_count == 1:
            self.conn.executescript(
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
                );
                INSERT INTO paper_trades_new SELECT * FROM paper_trades;
                DROP TABLE paper_trades;
                ALTER TABLE paper_trades_new RENAME TO paper_trades;
                """
            )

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
            self.conn.execute(
                """
                INSERT INTO daily_risk_state (
                    account_key, date_utc, starting_equity, realized_pnl, consecutive_losses, locked, lock_reason
                )
                VALUES (?, ?, ?, 0.0, 0, 0, NULL)
                """,
                (account_key, date_utc, equity),
            )
            self.conn.commit()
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
        self.conn.execute(
            """
            UPDATE daily_risk_state
            SET realized_pnl = ?, consecutive_losses = ?, locked = ?, lock_reason = ?
            WHERE account_key = ? AND date_utc = ?
            """,
            (realized_pnl, consecutive_losses, 1 if locked else 0, lock_reason, account_key, date_utc),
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
            "last_bar_ms_by_symbol": json.loads(row["last_bar_ms_json"]),
            "version_identity": json.loads(row["version_identity_json"]),
            "state_authority": "sqlite",
        }

    def save_paper_state(self, state: dict[str, Any], account_key: str = "default") -> None:
        now_utc = datetime.now(tz=timezone.utc).isoformat()
        open_positions = state.get("open_positions", {})
        closed_trades = state.get("closed_trades", [])
        equity_val = float(state.get("equity_usdt", 10000.0))
        peak_mtm = float(state.get("peak_mtm_equity", equity_val))
        mtm_dd = float(state.get("mtm_dd_pct", 0.0))
        h1_tier = str(state.get("h1_tier", "NORMAL_5PCT"))
        active_risk = float(state.get("active_risk_pct", 1.0))

        with self.conn:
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
                    json.dumps(state.get("version_identity", {})),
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
                        float(pos.get("leverage", 5.0)),
                        float(pos.get("margin_allocated_usdt", 0.0)),
                        float(pos.get("est_liq_price", 0.0)),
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

            for tr in closed_trades:
                self.conn.execute(
                    """
                    INSERT INTO paper_trades (
                        trade_id, account_key, mode, strategy_version, git_sha, code_hash, config_hash,
                        sleeve, symbol, direction, leverage, legs_filled, opened_at_ms, closed_at_ms,
                        entry, exit, net_pnl, net_r, fees, funding, equity_after, exit_reason, payload_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_key, trade_id) DO UPDATE SET
                        mode = excluded.mode,
                        strategy_version = excluded.strategy_version,
                        git_sha = excluded.git_sha,
                        code_hash = excluded.code_hash,
                        config_hash = excluded.config_hash,
                        sleeve = excluded.sleeve,
                        symbol = excluded.symbol,
                        direction = excluded.direction,
                        leverage = excluded.leverage,
                        legs_filled = excluded.legs_filled,
                        opened_at_ms = excluded.opened_at_ms,
                        closed_at_ms = excluded.closed_at_ms,
                        entry = excluded.entry,
                        exit = excluded.exit,
                        net_pnl = excluded.net_pnl,
                        net_r = excluded.net_r,
                        fees = excluded.fees,
                        funding = excluded.funding,
                        equity_after = excluded.equity_after,
                        exit_reason = excluded.exit_reason,
                        payload_json = excluded.payload_json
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
                        float(tr.get("leverage", 5.0)),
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
        self, records: list[dict[str, Any]], cycle_id: int | None = None
    ) -> int:
        if not records:
            return 0
        with self.conn:
            for rec in records:
                self.conn.execute(
                    """
                    INSERT INTO paper_quote_telemetry (
                        cycle_id, scanned_at_utc, symbol, bar_close_ms, event_type, direction,
                        close_t, best_bid, best_ask, mid_price, spread_bps,
                        implementation_shortfall_bps, strategy_version
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cycle_id,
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

    def get_quote_telemetry(self, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM paper_quote_telemetry ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]
