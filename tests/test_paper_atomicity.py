from __future__ import annotations

from datetime import datetime, timedelta, timezone
import sqlite3
import tempfile
import unittest
from pathlib import Path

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
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
