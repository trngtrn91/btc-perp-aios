from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import copy
from datetime import datetime, timedelta, timezone
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from advisor.storage import ReadOnlyCoreReader
from engine.execution import paper_loop
from engine.execution.circuit_breaker import CircuitBreaker
from engine.models import Candle, FundingPoint
from engine.reporting.sheets_reporter import SheetsReporter
from engine.storage.db import (
    CycleIdempotencyConflictError,
    PaperEvent,
    PaperEventIdempotencyConflictError,
    StateDB,
)
from tests.test_session3_hardening import _make_breakout_series, _make_flat_series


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

    def test_paper_trades_incompatible_pk_raises_runtime_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy_bad_pk.sqlite"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                """
                CREATE TABLE paper_trades (
                    trade_id TEXT NOT NULL,
                    account_key TEXT NOT NULL DEFAULT 'default',
                    mode TEXT NOT NULL DEFAULT 'PAPER',
                    strategy_version TEXT NOT NULL,
                    git_sha TEXT NOT NULL,
                    code_hash TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    sleeve TEXT NOT NULL,
                    symbol TEXT PRIMARY KEY,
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


class TestMinimalPaperEventsLedger(unittest.TestCase):
    def _cycle_event(
        self,
        *,
        bar_close_ms: int = 1_764_216_000_000,
        correlation_id: str | None = "corr-run-1",
        occurred_at_utc: datetime | None = None,
        equity_usdt: float = 10000.0,
        event_type: str = "paper.cycle.completed.v1",
        aggregate_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> PaperEvent:
        occ = occurred_at_utc or datetime(2025, 11, 27, 4, 0, tzinfo=timezone.utc)
        agg = aggregate_id or f"v3.5-cta-core-h1:{bar_close_ms}"
        idem = idempotency_key or f"cycle:v3.5-cta-core-h1:{bar_close_ms}"
        payload = {
            "account_key": "v3.5-cta-core-h1",
            "strategy_version": "v3.5-cta-core-h1",
            "bar_close_ms": bar_close_ms,
            "closed_bar_digest": "a" * 64,
            "equity_usdt": equity_usdt,
            "open_positions_count": 0,
            "new_entries_count": 0,
            "closed_count": 0,
            "macro_regime": "ALLOW",
            "cb_locked": False,
        }
        return PaperEvent(
            event_type=event_type,
            aggregate_type="paper_cycle",
            aggregate_id=agg,
            occurred_at_utc=occ,
            source="engine.paper_loop",
            actor="system",
            correlation_id=correlation_id,
            idempotency_key=idem,
            payload=payload,
        )

    def test_append_only_triggers_block_update_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                stored = db.append_paper_event(self._cycle_event())
                self.assertEqual(stored["sequence"], 1)
                with self.assertRaises(sqlite3.DatabaseError):
                    db.conn.execute(
                        "UPDATE paper_events SET actor = 'tamper' WHERE event_id = ?",
                        (stored["event_id"],),
                    )
                with self.assertRaises(sqlite3.DatabaseError):
                    db.conn.execute(
                        "DELETE FROM paper_events WHERE event_id = ?",
                        (stored["event_id"],),
                    )
            finally:
                db.close()

    def test_validates_all_seven_event_types_and_rejects_secrets_or_unexpected_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                now = datetime(2025, 11, 27, 4, 0, tzinfo=timezone.utc)
                valid_events = [
                    self._cycle_event(),
                    PaperEvent(
                        event_type="paper.cycle.failed.v1",
                        aggregate_type="paper_cycle",
                        aggregate_id="v3.5-cta-core-h1:1764216000000",
                        occurred_at_utc=now,
                        source="engine.paper_loop",
                        actor="system",
                        idempotency_key="fail:1",
                        payload={
                            "account_key": "v3.5-cta-core-h1",
                            "bar_close_ms": 1_764_216_000_000,
                            "error_stage": "tier1_commit",
                            "error_class": "RuntimeError",
                            "error_message": "db write failure",
                            "rollback_confirmed": True,
                        },
                    ),
                    PaperEvent(
                        event_type="paper.bar.catchup_replayed.v1",
                        aggregate_type="paper_account",
                        aggregate_id="v3.5-cta-core-h1",
                        occurred_at_utc=now,
                        source="engine.paper_loop",
                        actor="system",
                        idempotency_key="catchup:1",
                        payload={
                            "account_key": "v3.5-cta-core-h1",
                            "from_ms": 1_764_201_600_000,
                            "to_ms": 1_764_216_000_000,
                            "bars_replayed": 1,
                            "closes_count": 0,
                            "ambiguous_count": 0,
                        },
                    ),
                    PaperEvent(
                        event_type="paper.position.opened.v1",
                        aggregate_type="paper_position",
                        aggregate_id="v3.5-cta-core-h1:BTCUSDT:1764216000000",
                        occurred_at_utc=now,
                        source="engine.paper_loop",
                        actor="system",
                        idempotency_key="open:1",
                        payload={
                            "account_key": "v3.5-cta-core-h1",
                            "pos_key": "BTCUSDT",
                            "symbol": "BTCUSDT",
                            "sleeve": "CTA",
                            "direction": "LONG",
                            "entry": 90000.0,
                            "qty": 0.05,
                            "trail_stop": 85000.0,
                            "risk_usdt": 500.0,
                            "opened_at_ms": 1_764_216_000_000,
                        },
                    ),
                    PaperEvent(
                        event_type="paper.position.pyramid_filled.v1",
                        aggregate_type="paper_position",
                        aggregate_id="v3.5-cta-core-h1:BTCUSDT:1764216000000",
                        occurred_at_utc=now,
                        source="engine.paper_loop",
                        actor="system",
                        idempotency_key="leg:1:2",
                        payload={
                            "account_key": "v3.5-cta-core-h1",
                            "pos_key": "BTCUSDT",
                            "symbol": "BTCUSDT",
                            "leg_num": 2,
                            "fill_px": 94000.0,
                            "new_qty": 0.08,
                            "legs_filled": 2,
                        },
                    ),
                    PaperEvent(
                        event_type="paper.position.closed.v1",
                        aggregate_type="paper_position",
                        aggregate_id="v3.5-cta-core-h1:BTCUSDT:1764216000000",
                        occurred_at_utc=now,
                        source="engine.paper_loop",
                        actor="system",
                        idempotency_key="close:1",
                        payload={
                            "account_key": "v3.5-cta-core-h1",
                            "trade_id": "paper_0001",
                            "symbol": "BTCUSDT",
                            "direction": "LONG",
                            "exit_reason": "TRAIL_STOP",
                            "net_pnl": 420.0,
                            "net_r": 0.84,
                            "equity_after": 10420.0,
                            "closed_at_ms": 1_764_230_400_000,
                        },
                    ),
                    PaperEvent(
                        event_type="paper.risk.guard_triggered.v1",
                        aggregate_type="risk_state",
                        aggregate_id="v3.5-cta-core-h1:2025-11-27",
                        occurred_at_utc=now,
                        source="engine.paper_loop",
                        actor="system",
                        idempotency_key="guard:1",
                        payload={
                            "account_key": "v3.5-cta-core-h1",
                            "guard_type": "H1_TIER_CHANGED",
                            "reason": "MTM_DD_15.20%>=15.0%",
                            "active_risk_pct": 2.5,
                        },
                    ),
                ]
                saved = db.append_paper_events(valid_events)
                self.assertEqual(len(saved), 7)

                # Reject unknown event type
                with self.assertRaises(ValueError):
                    db.append_paper_event(self._cycle_event(event_type="paper.entry.blocked.v1", idempotency_key="bad:1"))

                # Reject unexpected field
                bad_extra = self._cycle_event(idempotency_key="bad:2")
                bad_extra.payload["raw_candle_blob"] = "bad"
                with self.assertRaises(ValueError):
                    db.append_paper_event(bad_extra)

                # Reject secret value / multi-line injection inside valid field
                bad_multiline = PaperEvent(
                    event_type="paper.cycle.failed.v1",
                    aggregate_type="paper_cycle",
                    aggregate_id="v3.5-cta-core-h1:1",
                    occurred_at_utc=now,
                    source="engine.paper_loop",
                    actor="system",
                    idempotency_key="bad:3",
                    payload={
                        "account_key": "v3.5-cta-core-h1",
                        "bar_close_ms": 1,
                        "error_stage": "fetch",
                        "error_class": "RuntimeError",
                        "error_message": "line1\nline2",
                        "rollback_confirmed": True,
                    },
                )
                with self.assertRaises(ValueError):
                    db.append_paper_event(bad_multiline)
            finally:
                db.close()

    def test_idempotency_excludes_correlation_id_and_rolls_back_on_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                ev1 = self._cycle_event(correlation_id="corr-uuid-1111")
                stored = db.append_paper_event(ev1)

                # Retry with DIFFERENT correlation_id and equivalent UTC offset -> must return existing cleanly
                plus7 = timezone(timedelta(hours=7))
                ev_retry = self._cycle_event(
                    correlation_id="corr-uuid-2222",
                    occurred_at_utc=datetime(2025, 11, 27, 11, 0, tzinfo=plus7),
                )
                retried = db.append_paper_event(ev_retry)
                self.assertEqual(retried["event_id"], stored["event_id"])
                self.assertEqual(retried["correlation_id"], "corr-uuid-1111")
                self.assertEqual(len(db.list_paper_events(limit=20)), 1)

                # Reuse same idempotency key with altered payload inside tx -> raises & rolls back enclosing mutation
                initial = {
                    "strategy_version": "v3.5-cta-core-h1",
                    "mode": "PAPER",
                    "initial_equity_usdt": 10000.0,
                    "equity_usdt": 10000.0,
                    "open_positions": {},
                    "closed_count": 0,
                    "closed_trades": [],
                }
                db.save_paper_state(initial, account_key="v3.5-cta-core-h1")

                with self.assertRaises(PaperEventIdempotencyConflictError):
                    with db.transaction():
                        mutated = dict(initial)
                        mutated["equity_usdt"] = 10999.0
                        db.save_paper_state(mutated, account_key="v3.5-cta-core-h1")
                        db.append_paper_event(self._cycle_event(equity_usdt=10999.0, correlation_id="corr-uuid-3333"))

                reloaded = db.load_paper_state("v3.5-cta-core-h1")
                assert reloaded is not None
                self.assertEqual(reloaded["equity_usdt"], 10000.0)

                # Query helpers
                self.assertIsNotNone(db.get_paper_event(stored["event_id"]))
                agg_rows = db.list_paper_aggregate_events("paper_cycle", "v3.5-cta-core-h1:1764216000000")
                self.assertEqual(len(agg_rows), 1)
            finally:
                db.close()

    def test_record_cycle_failure_audit_writes_failed_event_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                db.record_cycle_failure_audit(
                    account_key="v3.5-cta-core-h1",
                    scanned_at_utc="2025-11-27T04:05:00+00:00",
                    bar_close_ms=1_764_216_000_000,
                    strategy_version="v3.5-cta-core-h1",
                    git_sha="abc123",
                    working_tree_status="clean",
                    allow_dirty=False,
                    config_hash="cfg",
                    code_hash="code",
                    equity_usdt=10000.0,
                    macro_regime="ALLOW",
                    cb_locked=False,
                    cb_reason=None,
                    open_positions_count=0,
                    errors=["simulated crash"],
                    error_stage="tier1_commit",
                    error_class="RuntimeError",
                )
                failed_events = db.list_paper_events(event_type="paper.cycle.failed.v1")
                self.assertEqual(len(failed_events), 1)
                self.assertTrue(failed_events[0]["payload"]["rollback_confirmed"])
            finally:
                db.close()


class TestCycleIdempotencyAndBarConflict(unittest.TestCase):
    @staticmethod
    def _dataset(close_px: float = 90000.0, fr_rate: float = 0.0001) -> dict[str, dict[str, object]]:
        bar_ms = 14_400_000
        start_ms = 1_764_000_000_000
        candles = []
        for i in range(30):
            o_ms = start_ms + i * bar_ms
            c_ms = o_ms + bar_ms - 1
            px = close_px if i == 29 else 89000.0 + i * 10.0
            candles.append(
                Candle(
                    open_time_ms=o_ms,
                    close_time_ms=c_ms,
                    open=px - 50.0,
                    high=px + 80.0,
                    low=px - 90.0,
                    close=px,
                    volume=1000.0 + i,
                    taker_buy_volume=520.0,
                )
            )
        target_ms = candles[-1].close_time_ms
        funding = [
            FundingPoint(funding_time_ms=target_ms - 8 * 3_600_000, funding_rate=fr_rate),
            FundingPoint(funding_time_ms=target_ms, funding_rate=fr_rate),
        ]
        return {"BTCUSDT": {"perp": candles, "spot": candles, "funding": funding}}

    def test_closed_bar_digest_anchored_to_bar_close_ms_and_ignores_future_or_stale_windows(self) -> None:
        ds1 = self._dataset(close_px=90000.0, fr_rate=0.0001)
        bar_ms = ds1["BTCUSDT"]["perp"][-1].close_time_ms  # type: ignore[index]
        d1 = paper_loop.compute_closed_bar_digest(ds1, ("BTCUSDT",), bar_ms)

        # Adding funding strictly > bar_close_ms must NOT change the digest for bar_ms
        ds2 = self._dataset(close_px=90000.0, fr_rate=0.0001)
        ds2["BTCUSDT"]["funding"].append(  # type: ignore[attr-defined]
            FundingPoint(funding_time_ms=bar_ms + 8 * 3_600_000, funding_rate=0.0099)
        )
        d2 = paper_loop.compute_closed_bar_digest(ds2, ("BTCUSDT",), bar_ms)
        self.assertEqual(d1, d2)

        # Altering closed candle or funding <= bar_close_ms MUST change the digest
        ds_alt_bar = self._dataset(close_px=90100.0, fr_rate=0.0001)
        self.assertNotEqual(d1, paper_loop.compute_closed_bar_digest(ds_alt_bar, ("BTCUSDT",), bar_ms))

        ds_alt_fr = self._dataset(close_px=90000.0, fr_rate=0.0005)
        self.assertNotEqual(d1, paper_loop.compute_closed_bar_digest(ds_alt_fr, ("BTCUSDT",), bar_ms))

    def test_verify_or_skip_settled_bar_conflict_vs_noop_vs_retry_after_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                account_key = "v3.5-cta-core-h1"
                ds1 = self._dataset(close_px=90000.0, fr_rate=0.0001)
                bar_ms = ds1["BTCUSDT"]["perp"][-1].close_time_ms  # type: ignore[index]
                digest1 = paper_loop.compute_closed_bar_digest(ds1, ("BTCUSDT",), bar_ms)

                # Prior Tier-2 ERROR row on the bar must allow a clean retry (returns False)
                db.record_cycle_failure_audit(
                    account_key=account_key,
                    scanned_at_utc="2025-11-27T04:01:00+00:00",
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
                    errors=["transient error"],
                )
                self.assertFalse(
                    db.verify_or_skip_settled_bar(
                        account_key=account_key,
                        bar_close_ms=bar_ms,
                        closed_bar_digest=digest1,
                    )
                )

                # Record COMPLETED settlement for (account_key, bar_ms)
                db.record_paper_cycle(
                    {
                        "account_key": account_key,
                        "scanned_at_utc": "2025-11-27T04:02:00+00:00",
                        "bar_close_ms": bar_ms,
                        "status": "COMPLETED",
                        "closed_bar_digest": digest1,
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

                # Identical closed-bar digest -> clean idempotent no-op (True)
                self.assertTrue(
                    db.verify_or_skip_settled_bar(
                        account_key=account_key,
                        bar_close_ms=bar_ms,
                        closed_bar_digest=digest1,
                    )
                )

                # Altered closed OHLCV/funding digest inside a tx -> raises CycleIdempotencyConflictError & rolls back
                ds_altered = self._dataset(close_px=91500.0, fr_rate=0.0001)
                digest_altered = paper_loop.compute_closed_bar_digest(ds_altered, ("BTCUSDT",), bar_ms)
                db.save_paper_state(
                    {
                        "strategy_version": account_key,
                        "mode": "PAPER",
                        "initial_equity_usdt": 10000.0,
                        "equity_usdt": 10000.0,
                        "open_positions": {},
                        "closed_count": 0,
                        "closed_trades": [],
                    },
                    account_key=account_key,
                )
                with self.assertRaises(CycleIdempotencyConflictError):
                    with db.transaction():
                        db.save_paper_state(
                            {
                                "strategy_version": account_key,
                                "mode": "PAPER",
                                "initial_equity_usdt": 10000.0,
                                "equity_usdt": 12345.0,
                                "open_positions": {},
                                "closed_count": 0,
                                "closed_trades": [],
                            },
                            account_key=account_key,
                        )
                        db.verify_or_skip_settled_bar(
                            account_key=account_key,
                            bar_close_ms=bar_ms,
                            closed_bar_digest=digest_altered,
                        )
                st = db.load_paper_state(account_key)
                assert st is not None
                self.assertEqual(st["equity_usdt"], 10000.0)

                # COMPLETED row with closed_bar_digest IS NULL MUST fail closed with CycleIdempotencyConflictError
                null_digest_bar = bar_ms + 14_400_000
                db.record_paper_cycle(
                    {
                        "account_key": account_key,
                        "scanned_at_utc": "2025-11-27T08:02:00+00:00",
                        "bar_close_ms": null_digest_bar,
                        "status": "COMPLETED",
                        "closed_bar_digest": None,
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
                with self.assertRaises(CycleIdempotencyConflictError):
                    db.verify_or_skip_settled_bar(
                        account_key=account_key,
                        bar_close_ms=null_digest_bar,
                        closed_bar_digest=digest1,
                    )
            finally:
                db.close()


class TestAtomicCycleWiringAndTier2(unittest.TestCase):
    @staticmethod
    def _build_stopout_datasets() -> tuple[dict[str, dict[str, list[Any]]], int]:
        btc_perp, btc_spot, btc_fr = _make_flat_series(total_bars=185, base_price=90000.0)
        b_last = btc_perp[-1]
        # Force stop-out on last bar (trail_stop at 88000)
        btc_perp[-1] = Candle(
            open_time_ms=b_last.open_time_ms,
            close_time_ms=b_last.close_time_ms,
            open=90000.0,
            high=90100.0,
            low=86500.0,
            close=87000.0,
            volume=5000.0,
            taker_buy_volume=1000.0,
        )
        datasets: dict[str, dict[str, list[Any]]] = {
            "BTCUSDT": {"perp": btc_perp, "spot": btc_spot, "funding": btc_fr},
        }
        for sym in ("ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT"):
            fp, fs, ff = _make_flat_series(total_bars=185, base_price=100.0)
            datasets[sym] = {"perp": fp, "spot": fs, "funding": ff}
        return datasets, int(b_last.close_time_ms)

    @staticmethod
    def _seed_open_position(
        db_path: Path,
        *,
        account_key: str,
        initial_equity: float,
        prev_bar_ms: int,
    ) -> None:
        db = StateDB(db_path)
        try:
            pos = _sample_pos("BTCUSDT")
            pos["strategy_version"] = account_key
            pos["opened_at_ms"] = prev_bar_ms - 14_400_000
            pos["trail_stop"] = 88000.0
            db.save_paper_state(
                {
                    "strategy_version": account_key,
                    "mode": "PAPER",
                    "initial_equity_usdt": initial_equity,
                    "equity_usdt": initial_equity,
                    "peak_mtm_equity": initial_equity,
                    "mtm_dd_pct": 0.0,
                    "h1_tier": "NORMAL_5PCT",
                    "active_risk_pct": 5.0 if initial_equity >= 1000.0 else 1.5,
                    "open_positions": {"BTCUSDT": pos},
                    "week_counts": {},
                    "closed_count": 0,
                    "closed_trades": [],
                    "last_bar_ms_by_symbol": {"BTCUSDT": prev_bar_ms},
                },
                account_key=account_key,
            )
        finally:
            db.close()

    def test_cta_fault_injection_rolls_back_writes_tier2_error_and_recovers_on_retry(self) -> None:
        datasets, bar_ms = self._build_stopout_datasets()
        prev_bar_ms = datasets["BTCUSDT"]["perp"][-2].close_time_ms
        tickers = {s: {"last_price": float(datasets[s]["perp"][-1].close), "price_change_pct_24h": 0.0} for s in datasets}
        books = {
            s: {
                "bid_price": float(datasets[s]["perp"][-1].close) * 0.9999,
                "ask_price": float(datasets[s]["perp"][-1].close) * 1.0001,
                "mid_price": float(datasets[s]["perp"][-1].close),
            }
            for s in datasets
        }

        def fake_klines(sym: str, interval: str, days: int = 35, market: str = "perp", end_time_ms: int | None = None):
            return datasets[sym]["perp"] if market == "perp" else datasets[sym]["spot"]

        def fake_funding(sym: str, days: int = 60, end_time_ms: int | None = None):
            return datasets[sym]["funding"]

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            db_path = data_dir / "state.sqlite"
            self._seed_open_position(
                db_path,
                account_key="v3.5-cta-core-h1",
                initial_equity=10000.0,
                prev_bar_ms=prev_bar_ms,
            )

            orig_save = StateDB.save_paper_state

            def crash_after_manage(self_db: StateDB, state: dict, account_key: str = "default", **kwargs):
                orig_save(self_db, state, account_key=account_key, **kwargs)
                raise RuntimeError("injected tier1 crash after save_paper_state")

            repo_root = Path(__file__).resolve().parent.parent
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", data_dir / "paper_state.json"),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="c" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value=tickers),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value=books),
                patch.object(paper_loop, "fetch_klines", side_effect=fake_klines),
                patch.object(paper_loop, "fetch_funding_history", side_effect=fake_funding),
            ):
                with patch.object(StateDB, "save_paper_state", crash_after_manage):
                    with self.assertRaises(RuntimeError):
                        paper_loop.run_paper_cycle(
                            allow_dirty=True,
                            repo_root=repo_root,
                            profile_name="v3.5-cta-core-h1",
                            max_entry_bar_age_sec=None,
                        )

                # Verify full Tier-1 rollback + Tier-2 ERROR audit + integrity ok
                db = StateDB(db_path)
                try:
                    self.assertEqual(db.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    st = db.load_paper_state("v3.5-cta-core-h1")
                    assert st is not None
                    self.assertEqual(list(st["open_positions"].keys()), ["BTCUSDT"])
                    self.assertEqual(st["equity_usdt"], 10000.0)
                    self.assertEqual(st["closed_count"], 0)
                    self.assertEqual(st["closed_trades"], [])
                    day_utc = datetime.fromtimestamp(bar_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
                    dr = db.get_or_init_daily_state(day_utc, 10000.0, account_key="v3.5-cta-core-h1")
                    self.assertEqual(dr["realized_pnl"], 0.0)
                    self.assertEqual(dr["consecutive_losses"], 0)
                    self.assertEqual(SheetsReporter(db, env_path=Path(tmp) / ".env").get_outbox_stats()["pending"], 0)
                    cyc_err = db.conn.execute(
                        "SELECT status, bar_close_ms FROM paper_cycles WHERE account_key = ?",
                        ("v3.5-cta-core-h1",),
                    ).fetchall()
                    self.assertEqual([(r["status"], r["bar_close_ms"]) for r in cyc_err], [("ERROR", bar_ms)])
                    latest_audit = db.load_latest_bar_audit("v3.5-cta-core-h1")
                    assert latest_audit is not None
                    self.assertEqual(latest_audit["soak_status"], "ERROR")
                    failed_ev = db.list_paper_events(event_type="paper.cycle.failed.v1")
                    self.assertEqual(len(failed_ev), 1)
                    self.assertEqual(db.list_paper_events(event_type="paper.cycle.completed.v1"), [])
                    self.assertFalse((data_dir / "paper_state.json").exists())
                finally:
                    db.close()

                # Clean retry on the same bar MUST succeed cleanly with exact 1 close, post-commit JSON,
                # and recovery paper_bar_audits soak_status == 'PASS'
                summary = paper_loop.run_paper_cycle(
                    allow_dirty=True,
                    repo_root=repo_root,
                    profile_name="v3.5-cta-core-h1",
                    max_entry_bar_age_sec=None,
                )
                self.assertEqual(len(summary["closed_now"]), 1)
                self.assertTrue((data_dir / "paper_state.json").is_file())
                db_recovered = StateDB(db_path)
                try:
                    rec_audit = db_recovered.load_latest_bar_audit("v3.5-cta-core-h1")
                    assert rec_audit is not None
                    self.assertEqual(rec_audit["soak_status"], "PASS")
                finally:
                    db_recovered.close()
                rec_reader = ReadOnlyCoreReader(db_path, core_data_dir=data_dir)
                self.assertEqual(rec_reader.load_playbook_telemetry("v3.5-cta-core-h1")["soak_status"], "PASS")

                # Repeat run with altered live quotes MUST be a clean idempotent no-op
                alt_tickers = {s: {"last_price": float(v["last_price"]) + 50.0, "price_change_pct_24h": 5.0} for s, v in tickers.items()}
                with patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value=alt_tickers):
                    noop_summary = paper_loop.run_paper_cycle(
                        allow_dirty=True,
                        repo_root=repo_root,
                        profile_name="v3.5-cta-core-h1",
                        max_entry_bar_age_sec=None,
                    )
                self.assertTrue(noop_summary.get("idempotent_noop"))
                self.assertEqual(noop_summary["closed_now"], [])

                # Altered closed OHLCV on same settled bar MUST trigger Tier-2 ERROR + non-zero CLI exit
                altered_datasets = copy.deepcopy(datasets)
                b_alt = altered_datasets["BTCUSDT"]["perp"][-1]
                altered_datasets["BTCUSDT"]["perp"][-1] = Candle(
                    open_time_ms=b_alt.open_time_ms,
                    close_time_ms=b_alt.close_time_ms,
                    open=b_alt.open,
                    high=b_alt.high,
                    low=b_alt.low,
                    close=b_alt.close + 250.0,
                    volume=b_alt.volume,
                    taker_buy_volume=b_alt.taker_buy_volume,
                )
                with (
                    patch.object(
                        paper_loop,
                        "fetch_klines",
                        side_effect=lambda sym, interval, days=35, market="perp", end_time_ms=None: (
                            altered_datasets[sym]["perp"] if market == "perp" else altered_datasets[sym]["spot"]
                        ),
                    ),
                    patch.object(sys, "argv", ["paper_loop", "--allow-dirty", "--profile", "v3.5-cta-core-h1"]),
                ):
                    with self.assertRaises(SystemExit) as sys_exc:
                        paper_loop.main()
                    self.assertNotEqual(sys_exc.exception.code, 0)

                db2 = StateDB(db_path)
                try:
                    self.assertEqual(db2.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    self.assertEqual(len(db2.list_paper_events(event_type="paper.cycle.completed.v1")), 1)
                    self.assertEqual(len(db2.list_paper_events(event_type="paper.cycle.failed.v1")), 2)
                    self.assertEqual(len(db2.load_paper_state("v3.5-cta-core-h1")["closed_trades"]), 1)
                finally:
                    db2.close()

    def test_s2_fault_injection_cli_nonzero_and_unmocked_readonly_core_reader_seam(self) -> None:
        datasets, bar_ms = self._build_stopout_datasets()
        prev_bar_ms = datasets["BTCUSDT"]["perp"][-2].close_time_ms
        tickers = {s: {"last_price": float(datasets[s]["perp"][-1].close), "price_change_pct_24h": 0.0} for s in datasets}
        books = {
            s: {
                "bid_price": float(datasets[s]["perp"][-1].close) * 0.9999,
                "ask_price": float(datasets[s]["perp"][-1].close) * 1.0001,
                "mid_price": float(datasets[s]["perp"][-1].close),
            }
            for s in datasets
        }
        filters = {
            "BTCUSDT": {"stepSize": "0.001", "minQty": "0.001", "minNotional": 50.0},
            "ETHUSDT": {"stepSize": "0.001", "minQty": "0.001", "minNotional": 20.0},
            "SOLUSDT": {"stepSize": "0.01", "minQty": "0.01", "minNotional": 5.0},
            "BNBUSDT": {"stepSize": "0.01", "minQty": "0.01", "minNotional": 5.0},
            "XRPUSDT": {"stepSize": "0.1", "minQty": "0.1", "minNotional": 5.0},
            "LINKUSDT": {"stepSize": "0.01", "minQty": "0.01", "minNotional": 20.0},
        }

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            db_path = data_dir / "state.sqlite"
            self._seed_open_position(
                db_path,
                account_key="v3.5-cta-core-h1",
                initial_equity=10000.0,
                prev_bar_ms=prev_bar_ms,
            )
            self._seed_open_position(
                db_path,
                account_key="cta-s2-500",
                initial_equity=500.0,
                prev_bar_ms=prev_bar_ms,
            )

            orig_save = StateDB.save_paper_state

            def crash_only_s2(self_db: StateDB, state: dict, account_key: str = "default", **kwargs):
                orig_save(self_db, state, account_key=account_key, **kwargs)
                if account_key == "cta-s2-500":
                    raise RuntimeError("injected s2 tier1 crash")

            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", data_dir / "paper_state.json"),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="c" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value=tickers),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value=books),
                patch.object(paper_loop, "fetch_exchange_filters", return_value=filters),
                patch.object(
                    paper_loop,
                    "fetch_klines",
                    side_effect=lambda sym, interval, days=35, market="perp", end_time_ms=None: (
                        datasets[sym]["perp"] if market == "perp" else datasets[sym]["spot"]
                    ),
                ),
                patch.object(
                    paper_loop,
                    "fetch_funding_history",
                    side_effect=lambda sym, days=60, end_time_ms=None: datasets[sym]["funding"],
                ),
            ):
                # 1) Fault-inject S2 via CLI main() -> exits non-zero, S2 rolls back & writes Tier-2 ERROR,
                #    while H1 committed cleanly!
                with (
                    patch.object(StateDB, "save_paper_state", crash_only_s2),
                    patch.object(sys, "argv", ["paper_loop", "--all-playbooks", "--allow-dirty"]),
                ):
                    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                        with self.assertRaises(SystemExit) as s2_exit:
                            paper_loop.main()
                        self.assertNotEqual(s2_exit.exception.code, 0)

                db = StateDB(db_path)
                try:
                    self.assertEqual(db.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    st_h1 = db.load_paper_state("v3.5-cta-core-h1")
                    st_s2 = db.load_paper_state("cta-s2-500")
                    assert st_h1 is not None and st_s2 is not None
                    self.assertEqual(st_h1["closed_count"], 1)
                    self.assertEqual(st_s2["closed_count"], 0)
                    self.assertEqual(list(st_s2["open_positions"].keys()), ["BTCUSDT"])
                    self.assertEqual(db.load_latest_bar_audit("cta-s2-500")["soak_status"], "ERROR")  # type: ignore[index]
                    day_utc = datetime.fromtimestamp(bar_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
                    dr_s2 = db.get_or_init_daily_state(day_utc, 500.0, account_key="cta-s2-500")
                    self.assertEqual(dr_s2["realized_pnl"], 0.0)
                finally:
                    db.close()

                # Unmocked cross-module ReadOnlyCoreReader seam BEFORE retry AND after ERROR audit!
                reader = ReadOnlyCoreReader(db_path, core_data_dir=data_dir)
                snap_h1 = reader.load_snapshot(account_key="v3.5-cta-core-h1", default_equity=10000.0)
                snap_s2 = reader.load_snapshot(account_key="cta-s2-500", default_equity=500.0)
                self.assertEqual(snap_h1.open_positions, ())
                self.assertLess(snap_h1.equity_usdt, 10000.0)
                self.assertEqual(len(snap_s2.open_positions), 1)
                self.assertEqual(snap_s2.open_positions[0].symbol, "BTCUSDT")
                self.assertEqual(snap_s2.equity_usdt, 500.0)
                book_s2 = reader.load_open_book_state(account_key="cta-s2-500")
                self.assertEqual(len(book_s2["open_positions"]), 1)

                # 2) Multi-account clean retry on same bar settles S2 cleanly without colliding
                summary = paper_loop.run_all_playbooks_cycle(
                    allow_dirty=True,
                    max_entry_bar_age_sec=None,
                )
                self.assertFalse(summary["has_failures"])
                db_check = StateDB(db_path)
                try:
                    self.assertEqual(db_check.load_paper_state("cta-s2-500")["closed_count"], 1)  # type: ignore[index]
                    # Check both H1 and S2 trades enqueued cleanly with account-scoped keys
                    outbox_rows = db_check.conn.execute(
                        "SELECT idempotency_key FROM sheets_outbox ORDER BY id ASC"
                    ).fetchall()
                    keys = [str(r["idempotency_key"]) for r in outbox_rows]
                    self.assertEqual(len(keys), 2)
                    self.assertTrue(any(k.startswith("trade:v3.5-cta-core-h1:") for k in keys))
                    self.assertTrue(any(k.startswith("trade:cta-s2-500:") for k in keys))
                finally:
                    db_check.close()

                # 3) When Tier-2 audit write ALSO fails on Tier-1 rollback -> writes stderr fallback AND exits non-zero
                next_bar_ms = bar_ms + 14_400_000
                self._seed_open_position(
                    db_path,
                    account_key="cta-s2-500",
                    initial_equity=500.0,
                    prev_bar_ms=bar_ms,
                )
                datasets_next = copy.deepcopy(datasets)
                b_n = datasets_next["BTCUSDT"]["perp"][-1]
                datasets_next["BTCUSDT"]["perp"].append(
                    Candle(
                        open_time_ms=b_n.close_time_ms + 1,
                        close_time_ms=next_bar_ms,
                        open=90000.0,
                        high=90050.0,
                        low=86500.0,
                        close=87000.0,
                        volume=4000.0,
                        taker_buy_volume=1000.0,
                    )
                )
                datasets_next["BTCUSDT"]["spot"].append(datasets_next["BTCUSDT"]["perp"][-1])
                stderr_buf = io.StringIO()
                with (
                    patch.object(
                        paper_loop,
                        "fetch_klines",
                        side_effect=lambda sym, interval, days=35, market="perp", end_time_ms=None: (
                            datasets_next[sym]["perp"] if market == "perp" else datasets_next[sym]["spot"]
                        ),
                    ),
                    patch.object(StateDB, "save_paper_state", crash_only_s2),
                    patch.object(StateDB, "record_cycle_failure_audit", side_effect=OSError("disk full")),
                    patch.object(sys, "argv", ["paper_loop", "--all-playbooks", "--allow-dirty"]),
                    redirect_stdout(io.StringIO()),
                    redirect_stderr(stderr_buf),
                ):
                    with self.assertRaises(SystemExit) as both_fail_exit:
                        paper_loop.main()
                    self.assertNotEqual(both_fail_exit.exception.code, 0)
                self.assertIn("tier2_audit_write_failed", stderr_buf.getvalue())

    def test_transaction_commit_failure_clears_tx_and_caught_inner_abort_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "tx_hardening.sqlite")
            try:
                # 1) Caught inner transaction failure inside outer tx must roll back AND raise RuntimeError
                db.save_paper_state(
                    {
                        "strategy_version": "v3.5-cta-core-h1",
                        "mode": "PAPER",
                        "initial_equity_usdt": 10000.0,
                        "equity_usdt": 10000.0,
                        "open_positions": {},
                        "closed_count": 0,
                        "closed_trades": [],
                    },
                    account_key="v3.5-cta-core-h1",
                )
                with self.assertRaises(RuntimeError) as inner_ctx:
                    with db.transaction():
                        db.save_paper_state(
                            {
                                "strategy_version": "v3.5-cta-core-h1",
                                "mode": "PAPER",
                                "initial_equity_usdt": 10000.0,
                                "equity_usdt": 15000.0,
                                "open_positions": {},
                                "closed_count": 0,
                                "closed_trades": [],
                            },
                            account_key="v3.5-cta-core-h1",
                        )
                        try:
                            with db.transaction():
                                raise ValueError("inner failure caught silently")
                        except ValueError:
                            pass
                self.assertIn("inner transaction failure", str(inner_ctx.exception))
                self.assertFalse(db.conn.in_transaction)
                self.assertEqual(db.load_paper_state("v3.5-cta-core-h1")["equity_usdt"], 10000.0)  # type: ignore[index]

                # 2) Failed COMMIT must roll back and leave conn.in_transaction == False so Tier-2 can execute
                class _FailCommitConn:
                    def __init__(self, real_conn: sqlite3.Connection) -> None:
                        self._real = real_conn

                    def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
                        if sql.strip().upper() == "COMMIT":
                            raise sqlite3.OperationalError("simulated SQLITE_BUSY on COMMIT")
                        return self._real.execute(sql, *args, **kwargs)

                    def __getattr__(self, name: str) -> Any:
                        return getattr(self._real, name)

                real_conn = db.conn
                db.conn = _FailCommitConn(real_conn)  # type: ignore[assignment]
                try:
                    with self.assertRaises(sqlite3.OperationalError):
                        with db.transaction():
                            db.save_paper_state(
                                {
                                    "strategy_version": "v3.5-cta-core-h1",
                                    "mode": "PAPER",
                                    "initial_equity_usdt": 10000.0,
                                    "equity_usdt": 19999.0,
                                    "open_positions": {},
                                    "closed_count": 0,
                                    "closed_trades": [],
                                },
                                account_key="v3.5-cta-core-h1",
                            )
                finally:
                    db.conn = real_conn

                self.assertFalse(db.conn.in_transaction)
                self.assertEqual(db.load_paper_state("v3.5-cta-core-h1")["equity_usdt"], 10000.0)  # type: ignore[index]
                # Tier-2 failure audit must succeed cleanly right after COMMIT failure
                cid = db.record_cycle_failure_audit(
                    account_key="v3.5-cta-core-h1",
                    scanned_at_utc="2026-12-14T00:05:00+00:00",
                    bar_close_ms=1_764_216_000_000,
                    strategy_version="v3.5-cta-core-h1",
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
                    errors=["simulated SQLITE_BUSY on COMMIT"],
                )
                self.assertGreater(cid, 0)
            finally:
                db.close()

    def test_partial_fetch_recovery_same_bar_does_not_conflict_and_settles_remaining_symbol(self) -> None:
        datasets, bar_ms = self._build_stopout_datasets()
        prev_bar_ms = datasets["BTCUSDT"]["perp"][-2].close_time_ms
        # Move the open position onto SOLUSDT so SOLUSDT settles when recovered on Run 2
        tickers = {s: {"last_price": float(datasets[s]["perp"][-1].close), "price_change_pct_24h": 0.0} for s in datasets}
        books = {
            s: {
                "bid_price": float(datasets[s]["perp"][-1].close) * 0.9999,
                "ask_price": float(datasets[s]["perp"][-1].close) * 1.0001,
                "mid_price": float(datasets[s]["perp"][-1].close),
            }
            for s in datasets
        }
        # Force SOLUSDT stop-out on bar_ms while BTCUSDT stays flat
        datasets["BTCUSDT"]["perp"][-1] = Candle(
            open_time_ms=datasets["BTCUSDT"]["perp"][-1].open_time_ms,
            close_time_ms=bar_ms,
            open=90000.0,
            high=90050.0,
            low=89950.0,
            close=90000.0,
            volume=1000.0,
            taker_buy_volume=500.0,
        )
        sol_last = datasets["SOLUSDT"]["perp"][-1]
        datasets["SOLUSDT"]["perp"][-1] = Candle(
            open_time_ms=sol_last.open_time_ms,
            close_time_ms=bar_ms,
            open=100.0,
            high=100.5,
            low=90.0,
            close=92.0,
            volume=5000.0,
            taker_buy_volume=1000.0,
        )

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            db_path = data_dir / "state.sqlite"
            db = StateDB(db_path)
            try:
                sol_pos = _sample_pos("SOLUSDT")
                sol_pos["opened_at_ms"] = prev_bar_ms - 14_400_000
                sol_pos["entry"] = 100.0
                sol_pos["qty"] = 50.0
                sol_pos["notional"] = 5000.0
                sol_pos["trail_stop"] = 95.0
                sol_pos["extreme"] = 101.0
                sol_pos["est_liq_price"] = 85.0
                db.save_paper_state(
                    {
                        "strategy_version": "v3.5-cta-core-h1",
                        "mode": "PAPER",
                        "initial_equity_usdt": 10000.0,
                        "equity_usdt": 10000.0,
                        "peak_mtm_equity": 10000.0,
                        "mtm_dd_pct": 0.0,
                        "h1_tier": "NORMAL_5PCT",
                        "active_risk_pct": 5.0,
                        "open_positions": {"SOLUSDT": sol_pos},
                        "week_counts": {},
                        "closed_count": 0,
                        "closed_trades": [],
                        "last_bar_ms_by_symbol": {"BTCUSDT": prev_bar_ms, "SOLUSDT": prev_bar_ms},
                    },
                    account_key="v3.5-cta-core-h1",
                )
            finally:
                db.close()

            fail_sol = {"flag": True}

            def flaky_klines(sym: str, interval: str, days: int = 35, market: str = "perp", end_time_ms: int | None = None):
                if fail_sol["flag"] and sym == "SOLUSDT":
                    raise RuntimeError("transient timeout on SOLUSDT")
                return datasets[sym]["perp"] if market == "perp" else datasets[sym]["spot"]

            repo_root = Path(__file__).resolve().parent.parent
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", data_dir / "paper_state.json"),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="c" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value=tickers),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value=books),
                patch.object(paper_loop, "fetch_klines", side_effect=flaky_klines),
                patch.object(
                    paper_loop,
                    "fetch_funding_history",
                    side_effect=lambda sym, days=60, end_time_ms=None: datasets[sym]["funding"],
                ),
            ):
                # Run 1: partial fetch (5/6 succeed, SOLUSDT fails) -> must NOT lock bar_ms as COMPLETED
                res1 = paper_loop.run_paper_cycle(
                    allow_dirty=True,
                    repo_root=repo_root,
                    profile_name="v3.5-cta-core-h1",
                    max_entry_bar_age_sec=None,
                )
                self.assertEqual(res1["closed_now"], [])
                self.assertEqual(res1["open_positions"], ["SOLUSDT"])

                # Run 2: SOLUSDT recovers on the SAME bar_ms -> must NOT raise CycleIdempotencyConflictError
                fail_sol["flag"] = False
                res2 = paper_loop.run_paper_cycle(
                    allow_dirty=True,
                    repo_root=repo_root,
                    profile_name="v3.5-cta-core-h1",
                    max_entry_bar_age_sec=None,
                )
                self.assertEqual(len(res2["closed_now"]), 1)
                self.assertEqual(res2["closed_now"][0]["symbol"], "SOLUSDT")
                self.assertEqual(res2["open_positions"], [])

                # Run 3: full synchronized repeat -> clean idempotent NOOP
                res3 = paper_loop.run_paper_cycle(
                    allow_dirty=True,
                    repo_root=repo_root,
                    profile_name="v3.5-cta-core-h1",
                    max_entry_bar_age_sec=None,
                )
                self.assertTrue(res3.get("idempotent_noop"))
                self.assertEqual(res3["closed_now"], [])

                # Run 4: post-NOOP flush_pending failure must NOT record bogus tier1_cycle ERROR
                with patch.object(paper_loop.SheetsReporter, "flush_pending", side_effect=OSError("sheets flush down")):
                    with self.assertRaises(OSError):
                        paper_loop.run_paper_cycle(
                            allow_dirty=True,
                            repo_root=repo_root,
                            profile_name="v3.5-cta-core-h1",
                            max_entry_bar_age_sec=None,
                        )
                db_noop_err = StateDB(db_path)
                try:
                    err_cnt = db_noop_err.conn.execute(
                        "SELECT COUNT(*) FROM paper_cycles WHERE account_key = ? AND status = 'ERROR'",
                        ("v3.5-cta-core-h1",),
                    ).fetchone()[0]
                    self.assertEqual(int(err_cnt), 0)
                finally:
                    db_noop_err.close()

    def test_tier2_failure_selects_fatal_error_redacts_secrets_and_preserves_cb_lock(self) -> None:
        datasets, bar_ms = self._build_stopout_datasets()
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            db_path = data_dir / "state.sqlite"
            db = StateDB(db_path)
            try:
                account_key = "v3.5-cta-core-h1"
                cb = CircuitBreaker(db, daily_dd_limit_pct=3.0, max_consecutive_losses=2, account_key=account_key)
                cb.record_trade_result(bar_ms, 10000.0, -500.0)
                locked, _ = cb.is_locked(bar_ms, 9500.0)
                self.assertTrue(locked)
                state = paper_loop._default_paper_state(account_key, active_risk_pct=1.0)
                state["equity_usdt"] = 9500.0
                fatal_exc = RuntimeError(
                    "webhook POST https://hooks.example.com/notify?token=supersecret99 failed Bearer abcd1234efgh5678"
                )
                paper_loop._record_tier2_failure(
                    db,
                    account_key=account_key,
                    scanned_at_utc="2025-11-27T04:05:00+00:00",
                    bar_close_ms=bar_ms,
                    strategy_version=account_key,
                    git_sha="abc",
                    working_tree_status="clean",
                    allow_dirty=False,
                    config_hash="cfg",
                    code_hash="code",
                    state=state,
                    macro_regime="ALLOW",
                    errors=["live_tickers: harmless transient warning", f"{account_key}: {fatal_exc}"],
                    exc=fatal_exc,
                    cb_locked=True,
                    cb_reason="DAILY_DD_LIMIT",
                )
                failed = db.list_paper_events(event_type="paper.cycle.failed.v1")
                self.assertEqual(len(failed), 1)
                msg = failed[0]["payload"]["error_message"]
                self.assertNotIn("harmless transient warning", msg)
                self.assertNotIn("supersecret99", msg)
                self.assertNotIn("abcd1234efgh5678", msg)
                self.assertIn("[REDACTED]", msg)

                audit = db.load_latest_bar_audit(account_key)
                assert audit is not None
                self.assertEqual(audit["soak_status"], "ERROR")
                self.assertEqual(audit["cb_locked"], 1)
                self.assertEqual(audit["cb_reason"], "DAILY_DD_LIMIT")
                cyc_err_row = db.conn.execute(
                    "SELECT errors_json FROM paper_cycles WHERE account_key = ? AND status = 'ERROR' ORDER BY id DESC LIMIT 1",
                    (account_key,),
                ).fetchone()
                aud_err_row = db.conn.execute(
                    "SELECT errors_json FROM paper_bar_audits WHERE account_key = ? AND soak_status = 'ERROR' ORDER BY scanned_at_utc DESC LIMIT 1",
                    (account_key,),
                ).fetchone()
                assert cyc_err_row is not None and aud_err_row is not None
                for raw_json in (str(cyc_err_row["errors_json"]), str(aud_err_row["errors_json"])):
                    self.assertIn("[REDACTED]", raw_json)
                    self.assertNotIn("supersecret99", raw_json)
                    self.assertNotIn("abcd1234efgh5678", raw_json)

                # Verify stderr fallback also redacts sensitive tokens when DB write raises
                stderr_buf = io.StringIO()
                with (
                    patch.object(db, "record_cycle_failure_audit", side_effect=OSError("bot 123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef12")),
                    redirect_stderr(stderr_buf),
                ):
                    paper_loop._record_tier2_failure(
                        db,
                        account_key=account_key,
                        scanned_at_utc="2025-11-27T04:06:00+00:00",
                        bar_close_ms=bar_ms,
                        strategy_version=account_key,
                        git_sha="abc",
                        working_tree_status="clean",
                        allow_dirty=False,
                        config_hash="cfg",
                        code_hash="code",
                        state=state,
                        macro_regime="ALLOW",
                        errors=[f"{account_key}: {fatal_exc}"],
                        exc=fatal_exc,
                    )
                err_out = stderr_buf.getvalue()
                self.assertIn("tier2_audit_write_failed", err_out)
                self.assertNotIn("supersecret99", err_out)
                self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdef12", err_out)
            finally:
                db.close()

    def test_paper_events_position_lifecycle_linkage_and_soak_kill_transition(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "events_lifecycle.sqlite")
            try:
                account_key = "cta-s2-500"
                opened_ms = 1_764_201_600_000
                bar_close_1 = 1_764_216_000_000
                bar_close_2 = 1_764_230_400_000

                # Whitespace idempotency_key must be rejected
                with self.assertRaises(ValueError):
                    db.append_paper_event(
                        PaperEvent(
                            event_type="paper.cycle.failed.v1",
                            aggregate_type="paper_cycle",
                            aggregate_id=f"{account_key}:{bar_close_1}",
                            occurred_at_utc=datetime(2025, 11, 27, 4, 0, tzinfo=timezone.utc),
                            source="engine.paper_loop",
                            actor="system",
                            idempotency_key="   ",
                            payload={
                                "account_key": account_key,
                                "bar_close_ms": bar_close_1,
                                "error_stage": "tier1_cycle",
                                "error_class": "RuntimeError",
                                "error_message": "x",
                                "rollback_confirmed": True,
                            },
                        )
                    )

                # Lifecycle emission across opened -> pyramid_filled -> closed + initial SOAK_KILL_TRIGGERED
                state = {
                    "equity_usdt": 520.0,
                    "active_risk_pct": 1.5,
                    "open_positions": {
                        "BTCUSDT": {
                            "symbol": "BTCUSDT",
                            "sleeve": "CTA",
                            "direction": "LONG",
                            "entry": 90000.0,
                            "qty": 0.01,
                            "trail_stop": 88000.0,
                            "risk_usdt": 7.5,
                            "opened_at_ms": opened_ms,
                        }
                    },
                }
                paper_loop._emit_cycle_tier1_events(
                    db,
                    account_key=account_key,
                    strategy_version=account_key,
                    bar_close_ms=bar_close_1,
                    closed_bar_digest="d1" * 32,
                    state=state,
                    cycle_res={
                        "new_entries": [{"symbol": "BTCUSDT", "sleeve": "CTA"}],
                        "pyramid_fills": [
                            {
                                "pos_key": "BTCUSDT",
                                "symbol": "BTCUSDT",
                                "leg_num": 2,
                                "fill_px": 92000.0,
                                "new_qty": 0.016,
                                "legs_filled": 2,
                                "opened_at_ms": opened_ms,
                            }
                        ],
                        "closed_now": [
                            {
                                "trade_id": "paper_0001",
                                "symbol": "BTCUSDT",
                                "sleeve": "CTA",
                                "direction": "LONG",
                                "exit_reason": "TRAIL_STOP",
                                "opened_at_ms": opened_ms,
                                "closed_at_ms": bar_close_1,
                                "net_pnl": 20.0,
                                "net_r": 2.67,
                                "equity_after": 520.0,
                            }
                        ],
                        "cb_locked": False,
                        "h1_tier": "NORMAL_5PCT",
                        "active_risk_pct": 1.5,
                        "soak_status": "KILL_TRIGGERED",
                        "soak_reason": "MTM_DD_BREACH",
                    },
                    prev_h1_tier="NORMAL_5PCT",
                    prev_cb_locked=False,
                    macro_regime="ALLOW",
                    now_utc=datetime(2025, 11, 27, 4, 5, tzinfo=timezone.utc),
                    prev_soak_status="PASS",
                )

                agg_events = db.list_paper_aggregate_events(
                    "paper_position", f"{account_key}:BTCUSDT:{opened_ms}"
                )
                self.assertEqual(
                    [e["event_type"] for e in agg_events],
                    [
                        "paper.position.opened.v1",
                        "paper.position.pyramid_filled.v1",
                        "paper.position.closed.v1",
                    ],
                )
                self.assertEqual(len(db.list_paper_events(event_type="paper.risk.guard_triggered.v1")), 1)

                # Subsequent bar while still KILL_TRIGGERED MUST NOT re-emit SOAK_KILL_TRIGGERED
                paper_loop._emit_cycle_tier1_events(
                    db,
                    account_key=account_key,
                    strategy_version=account_key,
                    bar_close_ms=bar_close_2,
                    closed_bar_digest="d2" * 32,
                    state={"equity_usdt": 520.0, "active_risk_pct": 1.5, "open_positions": {}},
                    cycle_res={
                        "new_entries": [],
                        "pyramid_fills": [],
                        "closed_now": [],
                        "cb_locked": False,
                        "h1_tier": "NORMAL_5PCT",
                        "active_risk_pct": 1.5,
                        "soak_status": "KILL_TRIGGERED",
                        "soak_reason": "MTM_DD_BREACH",
                    },
                    prev_h1_tier="NORMAL_5PCT",
                    prev_cb_locked=False,
                    macro_regime="ALLOW",
                    now_utc=datetime(2025, 11, 27, 8, 5, tzinfo=timezone.utc),
                    prev_soak_status="KILL_TRIGGERED",
                )
                self.assertEqual(len(db.list_paper_events(event_type="paper.risk.guard_triggered.v1")), 1)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
