from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from engine.execution.circuit_breaker import CircuitBreaker
from engine.reporting.sheets_reporter import SheetsReporter
from engine.storage.db import StateDB


def _sample_pos(symbol: str = "BTCUSDT") -> dict[str, object]:
    return {
        "symbol": symbol,
        "sleeve": "CTA",
        "tier": "CORE",
        "direction": "LONG",
        "strategy_version": "v3.5-cta-core-h1",
        "git_sha": "abc123",
        "code_hash": "codehash",
        "config_hash": "cfghash",
        "leverage": 10.0,
        "margin_allocated_usdt": 500.0,
        "est_liq_price": 80000.0,
        "opened_at_ms": 1_764_201_600_000,
        "entry": 90000.0,
        "qty": 0.05,
        "notional": 4500.0,
        "risk_usdt": 500.0,
        "trail_stop": 85000.0,
        "extreme": 91000.0,
        "funding_pnl": 0.0,
        "legs_filled": 1,
        "pending_legs": [],
    }


def _sample_trade(trade_id: str = "paper_0001", net_pnl: float = -120.0) -> dict[str, object]:
    return {
        "trade_id": trade_id,
        "mode": "PAPER",
        "strategy_version": "v3.5-cta-core-h1",
        "git_sha": "abc123",
        "code_hash": "codehash",
        "config_hash": "cfghash",
        "sleeve": "CTA",
        "symbol": "BTCUSDT",
        "direction": "LONG",
        "leverage": 10.0,
        "legs_filled": 1,
        "opened_at_ms": 1_764_201_600_000,
        "closed_at_ms": 1_764_216_000_000,
        "entry": 90000.0,
        "exit": 87600.0,
        "net_pnl": net_pnl,
        "net_r": -0.24,
        "fees": 4.5,
        "funding": 0.0,
        "equity_after": 10000.0 + net_pnl,
        "exit_reason": "TRAIL_STOP",
    }


class TestStateDBTransactionsAndHygiene(unittest.TestCase):
    def test_statedb_uses_manual_isolation_foreign_keys_and_integrity_ok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                self.assertIsNone(db.conn.isolation_level)
                fk = db.conn.execute("PRAGMA foreign_keys").fetchone()[0]
                self.assertEqual(fk, 1)
                integrity = db.conn.execute("PRAGMA integrity_check").fetchone()[0]
                self.assertEqual(integrity, "ok")
            finally:
                db.close()

    def test_nested_transaction_rolls_back_all_domain_and_risk_writes_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                account_key = "v3.5-cta-core-h1"
                initial_state = {
                    "strategy_version": account_key,
                    "mode": "PAPER",
                    "initial_equity_usdt": 10000.0,
                    "equity_usdt": 10000.0,
                    "open_positions": {"BTCUSDT": _sample_pos("BTCUSDT")},
                    "closed_count": 0,
                    "closed_trades": [],
                    "week_counts": {},
                    "last_bar_ms_by_symbol": {"BTCUSDT": 1_764_201_600_000},
                }
                db.save_paper_state(initial_state, account_key=account_key)
                cb = CircuitBreaker(db, daily_dd_limit_pct=7.5, max_consecutive_losses=3, account_key=account_key)
                rep = SheetsReporter(db, env_path=Path(tmp) / ".env")
                cb.is_locked(1_764_216_000_000, 10000.0)

                class _CrashAfterPartialWork(RuntimeError):
                    pass

                with self.assertRaises(_CrashAfterPartialWork):
                    with db.transaction():
                        with db.transaction():
                            cb.record_trade_result(1_764_216_000_000, 10000.0, -300.0)
                            closed = _sample_trade("paper_0001", -300.0)
                            rep.enqueue_trade(closed, account_key=account_key)
                            mutated = dict(initial_state)
                            mutated["equity_usdt"] = 9700.0
                            mutated["open_positions"] = {}
                            mutated["closed_count"] = 1
                            mutated["closed_trades"] = [closed]
                            db.save_paper_state(mutated, account_key=account_key, new_closed_trades=[closed])
                        raise _CrashAfterPartialWork("simulated crash before outer commit")

                self.assertFalse(db.conn.in_transaction)
                loaded = db.load_paper_state(account_key)
                self.assertIsNotNone(loaded)
                assert loaded is not None
                self.assertEqual(loaded["equity_usdt"], 10000.0)
                self.assertEqual(list(loaded["open_positions"].keys()), ["BTCUSDT"])
                self.assertEqual(loaded["closed_count"], 0)
                self.assertEqual(loaded["closed_trades"], [])
                dr = db.get_or_init_daily_state("2025-11-27", 10000.0, account_key=account_key)
                self.assertEqual(dr["realized_pnl"], 0.0)
                self.assertEqual(dr["consecutive_losses"], 0)
                self.assertEqual(rep.get_outbox_stats()["pending"], 0)
            finally:
                db.close()

    def test_paper_trades_pk_mismatch_raises_runtime_error_without_dead_rebuild(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy_bad_pk.sqlite"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE paper_trades (
                    trade_id TEXT PRIMARY KEY,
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
                    payload_json TEXT NOT NULL
                )
                """
            )
            conn.commit()
            conn.close()

            with self.assertRaises(RuntimeError):
                StateDB(db_path)

    def test_migration_runs_foreign_key_check_once_and_raises_runtime_error_on_violations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "fk_broken.sqlite"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE parent_acc (id TEXT PRIMARY KEY);
                CREATE TABLE child_ref (
                    id INTEGER PRIMARY KEY,
                    parent_id TEXT NOT NULL REFERENCES parent_acc(id)
                );
                INSERT INTO child_ref (id, parent_id) VALUES (1, 'missing_parent');
                """
            )
            conn.commit()
            conn.close()

            with self.assertRaises(RuntimeError) as ctx:
                StateDB(db_path)
            self.assertIn("child_ref", str(ctx.exception))

    def test_paper_cycles_partial_unique_completed_bar_and_paper_bar_audits_soak_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                audit_cols = {
                    row["name"]
                    for row in db.conn.execute("PRAGMA table_info(paper_bar_audits)").fetchall()
                }
                self.assertIn("soak_status", audit_cols)
                self.assertNotIn("status", audit_cols)

                bar_ms = 1_764_216_000_000
                account_key = "v3.5-cta-core-h1"

                # Multiple ERROR attempts on the same bar are allowed by the partial unique index
                err1 = db.record_cycle_failure_audit(
                    account_key=account_key,
                    scanned_at_utc="2026-12-14T00:05:00+00:00",
                    bar_close_ms=bar_ms,
                    strategy_version=account_key,
                    git_sha="abc",
                    working_tree_status="clean",
                    allow_dirty=False,
                    config_hash="cfg",
                    code_hash="code",
                    equity_usdt=10000.0,
                    macro_regime="ALLOW",
                    cb_locked=False,
                    cb_reason=None,
                    open_positions_count=0,
                    errors=["transient network error 1"],
                )
                err2 = db.record_cycle_failure_audit(
                    account_key=account_key,
                    scanned_at_utc="2026-12-14T00:06:00+00:00",
                    bar_close_ms=bar_ms,
                    strategy_version=account_key,
                    git_sha="abc",
                    working_tree_status="clean",
                    allow_dirty=False,
                    config_hash="cfg",
                    code_hash="code",
                    equity_usdt=10000.0,
                    macro_regime="ALLOW",
                    cb_locked=False,
                    cb_reason=None,
                    open_positions_count=0,
                    errors=["transient network error 2"],
                )
                self.assertGreater(err2, err1)

                # Clean retry after ERROR succeeds as COMPLETED on the same bar
                cid = db.record_paper_cycle(
                    {
                        "account_key": account_key,
                        "scanned_at_utc": "2026-12-14T00:07:00+00:00",
                        "bar_close_ms": bar_ms,
                        "status": "COMPLETED",
                        "closed_bar_digest": "digest_abc",
                        "strategy_version": account_key,
                        "git_sha": "abc",
                        "working_tree_status": "clean",
                        "allow_dirty": False,
                        "config_hash": "cfg",
                        "code_hash": "code",
                        "equity_usdt": 10000.0,
                        "macro_regime": "ALLOW",
                        "cb_locked": False,
                        "open_positions_count": 0,
                        "new_entries_count": 0,
                        "closed_count": 0,
                        "errors": [],
                    },
                    account_key=account_key,
                )
                self.assertGreater(cid, err2)

                # Second COMPLETED row for the exact same (account_key, bar_close_ms) is blocked
                with self.assertRaises(sqlite3.IntegrityError):
                    db.record_paper_cycle(
                        {
                            "account_key": account_key,
                            "scanned_at_utc": "2026-12-14T00:08:00+00:00",
                            "bar_close_ms": bar_ms,
                            "status": "COMPLETED",
                            "closed_bar_digest": "digest_abc",
                            "strategy_version": account_key,
                            "git_sha": "abc",
                            "working_tree_status": "clean",
                            "allow_dirty": False,
                            "config_hash": "cfg",
                            "code_hash": "code",
                            "equity_usdt": 10000.0,
                            "macro_regime": "ALLOW",
                            "cb_locked": False,
                            "open_positions_count": 0,
                            "new_entries_count": 0,
                            "closed_count": 0,
                            "errors": [],
                        },
                        account_key=account_key,
                    )

                # Must reject failure audit calls inside an open Tier-1 transaction
                with self.assertRaises(RuntimeError):
                    with db.transaction():
                        db.record_cycle_failure_audit(
                            account_key=account_key,
                            scanned_at_utc="2026-12-14T00:09:00+00:00",
                            bar_close_ms=bar_ms + 14_400_000,
                            strategy_version=account_key,
                            git_sha="abc",
                            working_tree_status="clean",
                            allow_dirty=False,
                            config_hash="cfg",
                            code_hash="code",
                            equity_usdt=10000.0,
                            macro_regime="ALLOW",
                            cb_locked=False,
                            cb_reason=None,
                            open_positions_count=0,
                            errors=["called inside tx"],
                        )
            finally:
                db.close()

    def test_append_only_paper_trades_and_account_scoped_sheets_outbox(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                t1 = _sample_trade("paper_0001", 250.0)
                state = {
                    "strategy_version": "v3.5-cta-core-h1",
                    "mode": "PAPER",
                    "initial_equity_usdt": 10000.0,
                    "equity_usdt": 10250.0,
                    "open_positions": {},
                    "closed_count": 1,
                    "closed_trades": [t1],
                }
                db.save_paper_state(state, account_key="v3.5-cta-core-h1", new_closed_trades=[t1])

                # Duplicate explicit append of the exact same trade_id must fail loudly
                with self.assertRaises(sqlite3.IntegrityError):
                    db.save_paper_state(state, account_key="v3.5-cta-core-h1", new_closed_trades=[t1])

                # Legacy save_paper_state(state) without new_closed_trades must not overwrite existing rows
                mutated = dict(t1)
                mutated["net_pnl"] = 9999.0
                state["closed_trades"] = [mutated]
                db.save_paper_state(state, account_key="v3.5-cta-core-h1")
                reloaded = db.load_paper_state("v3.5-cta-core-h1")
                assert reloaded is not None
                self.assertEqual(reloaded["closed_trades"][0]["net_pnl"], 250.0)

                # Two accounts closing paper_0001 enqueue without outbox idempotency collision
                rep = SheetsReporter(db, env_path=Path(tmp) / ".env")
                rep.enqueue_trade(t1, account_key="v3.5-cta-core-h1")
                rep.enqueue_trade(t1, account_key="v3.2-cta-core")
                self.assertEqual(rep.get_outbox_stats()["pending"], 2)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
