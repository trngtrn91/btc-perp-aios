import contextlib
import io
import math
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from engine.execution import paper_loop
from engine.execution.circuit_breaker import CircuitBreaker
from engine.models import FundingPoint
from engine.reporting.sheets_reporter import SheetsReporter
from engine.storage.db import StateDB
from tests.test_pr2c_paper_h1 import IDENTITY, PROFILE
from tests.test_session3_hardening import _make_breakout_series


class TestPR2CRestart(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.db_path = self.root / "paper.sqlite"
        self.perp, self.spot, self.funding = _make_breakout_series(total_bars=185, stop_out_idx=None)
        self.identity = IDENTITY | {"live_paper_cutover_ms": self.perp[180].close_time_ms}

    def use_aligned_funding(self, *, breakout_idx=180):
        start = datetime(2025, 1, 1, 4, tzinfo=timezone.utc)
        self.perp, self.spot, points = _make_breakout_series(
            start_open_ms=int(start.timestamp() * 1000), total_bars=185,
            breakout_idx=breakout_idx, stop_out_idx=None,
        )
        self.funding = [replace(point, funding_time_ms=point.funding_time_ms + 16, mark_price=150)
                        for point in points]
        self.identity["live_paper_cutover_ms"] = self.perp[180].close_time_ms

    def run_bar(self, db, index, *, state=None, identity=None, raises=True, funding=None):
        bar = self.perp[index]
        now_ms = bar.close_time_ms + 60_000
        if state is None:
            state = db.load_paper_state(PROFILE.name) or paper_loop._default_paper_state(
                PROFILE.strategy_version, PROFILE.risk_pct,
            )
        return paper_loop._run_account_catchup_cycle(
            db=db, reporter=SheetsReporter(db, env_path=self.root / "empty.env"),
            account_key=PROFILE.name, strategy_version=PROFILE.strategy_version, universe=("BTCUSDT",),
            is_s2=False, profile=PROFILE, playbook=None, state=state,
            cb=CircuitBreaker(db, account_key=PROFILE.name),
            market_bundle={"filter_provenance": {"source": "live"}, "live_tickers": {}, "book_tickers": {},
                           "symbol_datasets": {"BTCUSDT": {"perp": self.perp[:index+1],
                                                          "spot": self.spot[:index+1],
                                                          "funding": self.funding if funding is None else funding}}},
            macro={"regime": "ALLOW", "size_multiplier": 1},
            version_identity=self.identity if identity is None else identity,
            now_utc=datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc),
            now_ms=now_ms, allow_dirty=False, tree_info={"status": "clean"},
            git_sha="test", code_hash="abc", config_hash="xyz", max_entry_bar_age_sec=900, pb_errors=[],
            write_legacy_state_json=False, write_multi_playbook_files=False, is_primary_account=False,
            write_equity_snapshot=True, raise_on_tier1_error=raises, flush_outbox=False,
        )

    def test_policy_cutover_fees_exposure_and_funding_survive_reload_without_ddl(self):
        def schema(db):
            return (
                tuple(tuple(row) for row in db.conn.execute("SELECT name, sql FROM sqlite_master ORDER BY name")),
                db.conn.execute("PRAGMA user_version").fetchone()[0],
            )
        boundary = self.perp[181].close_time_ms + 1
        funding = [replace(f, mark_price=150) for f in self.funding if abs(f.funding_time_ms-boundary) > 60_000]
        funding.append(FundingPoint(boundary + 15, .000023, 150))
        with patch.object(paper_loop, "_write_account_derived_snapshots"):
            db = StateDB(self.db_path)
            self.addCleanup(db.close)
            before = schema(db)
            self.run_bar(db, 180, funding=funding)
            db.close()
            reopened = StateDB(self.db_path)
            self.addCleanup(reopened.close)
            self.run_bar(reopened, 181, identity=self.identity | {"git_sha": "new-sha"}, funding=funding)
            state = reopened.load_paper_state(PROFILE.name)
            self.assertEqual(schema(reopened), before)
            self.assertEqual(state["version_identity"]["execution_policy"], "pr2c-v1")
            self.assertEqual(state["version_identity"]["live_paper_cutover_ms"],
                             self.identity["live_paper_cutover_ms"])
            self.assertEqual(state["version_identity"]["git_sha"], "new-sha")
            pos = state["open_positions"]["BTCUSDT"]
            self.assertGreater(pos["fee_basis"]["booked_entry_fees"], 0)
            self.assertGreater(pos["exposure"]["nominal_risk_usdt"], 0)
            self.assertEqual(pos["funding_cursor_ms"], boundary + 15)
            audit = reopened.load_latest_bar_audit(PROFILE.name)
            rows = audit["diagnostics"]["BTCUSDT"]["execution_evidence"]["funding"]
            self.assertEqual(rows[-1]["funding_time_ms"], boundary + 15)
            self.assertIn(str(boundary + 15), rows[-1]["event_identity"])
            self.assertTrue(self.run_bar(reopened, 181, funding=funding)["idempotent_noop"])

    def test_legacy_cutover_settles_the_inherited_0800_tail_once(self):
        self.use_aligned_funding(breakout_idx=179)
        self.identity["live_paper_cutover_ms"] = self.perp[181].close_time_ms
        settlement = self.perp[180].close_time_ms + 16
        self.assertEqual(datetime.fromtimestamp(settlement / 1000, tz=timezone.utc).time().isoformat(),
                         "08:00:00.015000")
        db = StateDB(self.db_path)
        self.addCleanup(db.close)
        with patch.object(paper_loop, "_write_account_derived_snapshots"):
            self.run_bar(db, 179, identity={})
            self.run_bar(db, 180, identity={})
            before = db.load_paper_state(PROFILE.name)["open_positions"]["BTCUSDT"]
            db.close()
            reopened = StateDB(self.db_path)
            self.addCleanup(reopened.close)
            self.run_bar(reopened, 181)
            after = reopened.load_paper_state(PROFILE.name)["open_positions"]["BTCUSDT"]
            expected = before["funding_pnl"] - before["qty"] * 150 * .0001
            self.assertAlmostEqual(after["funding_pnl"], expected)
            self.assertEqual(after["funding_cursor_ms"], settlement)
            audit = reopened.load_latest_bar_audit(PROFILE.name)
            row, = audit["diagnostics"]["BTCUSDT"]["execution_evidence"]["funding"]
            self.assertEqual(row["quantity"], before["qty"])
            self.assertEqual(row["event_identity"],
                             f"{PROFILE.name}:BTCUSDT:{before['opened_at_ms']}:{settlement}")
            self.assertTrue(self.run_bar(reopened, 181)["idempotent_noop"])
            self.assertAlmostEqual(reopened.load_paper_state(PROFILE.name)["open_positions"]
                                   ["BTCUSDT"]["funding_pnl"], expected)

    def test_missing_interior_funding_blocks_adds_and_preserves_stop_through_catchup(self):
        self.use_aligned_funding()
        db = StateDB(self.db_path)
        self.addCleanup(db.close)
        with patch.object(paper_loop, "_write_account_derived_snapshots"):
            self.run_bar(db, 180)
            pos = db.load_paper_state(PROFILE.name)["open_positions"]["BTCUSDT"]
            entry, stop = pos["entry"], pos["trail_stop"]
            trigger = pos["pending_legs"][0]["px"]
            for index in (181, 182, 183):
                self.perp[index] = replace(self.perp[index], open=entry, high=entry,
                                           low=entry, close=entry)
            self.perp[184] = replace(self.perp[184], open=entry, high=trigger + .1,
                                       low=stop - .1, close=entry)
            missing = self.perp[182].close_time_ms + 16
            points = [point for point in self.funding if point.funding_time_ms != missing]
            result = self.run_bar(db, 184, funding=points)
            self.assertEqual(result["exit_code"], 4)
            trade, = result["closed_now"]
            self.assertEqual(trade["exit_reason"], "TRAIL_STOP")
            self.assertEqual(trade["qty"], pos["qty"])
            before = db.load_paper_state(PROFILE.name)["equity_usdt"]
            self.assertEqual(self.run_bar(db, 184)["exit_code"], 0)
            after = db.load_paper_state(PROFILE.name)
            self.assertEqual(after["unsettled_funding"], {})
            self.assertAlmostEqual(after["equity_usdt"], before - pos["qty"] * 150 * .0001)
            audit = db.load_latest_bar_audit(PROFILE.name)
            row, = audit["diagnostics"]["BTCUSDT"]["execution_evidence"]["funding_recovered"]
            self.assertEqual(row["funding_time_ms"], missing)
            self.assertEqual(row["quantity"], pos["qty"])
            self.assertTrue(self.run_bar(db, 184)["idempotent_noop"])

    def test_committed_digest_ignores_late_optional_mark_but_checks_rate(self):
        self.use_aligned_funding()
        db = StateDB(self.db_path)
        self.addCleanup(db.close)
        historical = self.perp[178].close_time_ms + 16
        points = [replace(point, mark_price=None) if point.funding_time_ms == historical else point
                  for point in self.funding]
        with patch.object(paper_loop, "_write_account_derived_snapshots"):
            self.assertEqual(self.run_bar(db, 180, funding=points)["exit_code"], 0)
            before = db.load_paper_state(PROFILE.name)
            self.assertTrue(self.run_bar(db, 180)["idempotent_noop"])
            after = db.load_paper_state(PROFILE.name)
            self.assertEqual(after["equity_usdt"], before["equity_usdt"])
            self.assertEqual(after["open_positions"], before["open_positions"])
            changed = [replace(point, funding_rate=.0002) if point.funding_time_ms == historical else point
                       for point in self.funding]
            with self.assertRaises(paper_loop.CycleIdempotencyConflictError):
                self.run_bar(db, 180, funding=changed)

    def test_forward_only_preserves_legacy_settlement_and_blocks_implicit_downgrade(self):
        db = StateDB(self.db_path)
        self.addCleanup(db.close)
        with patch.object(paper_loop, "_write_account_derived_snapshots"):
            legacy = self.run_bar(db, 179, identity={})
            self.assertEqual(legacy["exit_code"], 0)
            before = [tuple(r) for r in db.conn.execute("SELECT * FROM paper_cycles WHERE status='COMPLETED'")]
            with self.assertRaisesRegex(ValueError, "cutover"):
                self.run_bar(db, 180, identity=self.identity | {"live_paper_cutover_ms": self.perp[179].close_time_ms})
            self.run_bar(db, 180)
            self.assertEqual(before[0], tuple(db.conn.execute(
                "SELECT * FROM paper_cycles WHERE status='COMPLETED' ORDER BY id"
            ).fetchone()))
            with self.assertRaisesRegex(ValueError, "explicit"):
                self.run_bar(db, 181, identity={})

    def test_short_insufficient_state_persists_null_keeps_stop_and_suppresses_add(self):
        db = StateDB(self.db_path)
        self.addCleanup(db.close)
        state = paper_loop._default_paper_state(PROFILE.strategy_version, PROFILE.risk_pct)
        state["last_bar_ms_by_symbol"]["BTCUSDT"] = self.perp[179].close_time_ms
        pos = dict(symbol="BTCUSDT", direction="SHORT", qty=1, entry=170, notional=170,
                   initial_stop=200, trail_stop=200, extreme=170, risk_usdt=10,
                   margin_allocated_usdt=None, est_liq_price=0, legs_filled=1, funding_pnl=0.0,
                   pending_legs=[{"px": 165, "qty": 1, "filled": False}],
                   opened_at_ms=self.perp[179].close_time_ms)
        state["open_positions"]["BTCUSDT"] = pos
        self.perp[180] = replace(self.perp[180], open=169, high=170, low=160, close=168)
        self.perp[181] = replace(self.perp[181], open=210, high=212, low=208, close=211)
        with patch.object(paper_loop, "_write_account_derived_snapshots"):
            first = self.run_bar(db, 180, state=state)
            self.assertEqual(first["closed_now"], [])
            loaded = db.load_paper_state(PROFILE.name)["open_positions"]["BTCUSDT"]
            self.assertIsNone(loaded["est_liq_price"])
            self.assertEqual(loaded["est_liq_price_status"], "INSUFFICIENT_STATE")
            self.assertIsNone(loaded["exposure"]["gross_stop_exposure_usdt"])
            self.assertFalse(loaded["pending_legs"][0]["filled"])
            self.assertEqual(db.conn.execute("SELECT est_liq_price FROM paper_positions").fetchone()[0], 0)
            trade, = self.run_bar(db, 181)["closed_now"]
            self.assertEqual(trade["exit_reason"], "GAP_THROUGH_STOP")
            self.assertEqual(trade["qty"], 1)
            self.assertAlmostEqual(trade["exit"], 210 * 1.00015)

    def test_restart_and_uninterrupted_replay_agree_at_operator_tolerances(self):
        def replay(path, restart):
            state = None
            db = StateDB(path)
            try:
                for index in (180, 181, 182):
                    with patch.object(paper_loop, "_write_account_derived_snapshots",
                                      side_effect=lambda **kw: captures.append(kw["state"])):
                        self.run_bar(db, index, state=state)
                    if restart:
                        db.close()
                        db = StateDB(path)
                    else:
                        state = captures[-1]
                return db.load_paper_state(PROFILE.name)
            finally:
                db.close()

        captures = []
        self.perp[182] = replace(self.perp[182], open=100, high=105, low=95, close=100)
        uninterrupted = replay(self.root / "continuous.sqlite", False)
        restarted = replay(self.root / "restart.sqlite", True)
        self.assertTrue(math.isclose(uninterrupted["equity_usdt"], restarted["equity_usdt"],
                                     abs_tol=1e-8, rel_tol=1e-9))
        self.assertTrue(uninterrupted["closed_trades"])
        for key in ("net_pnl", "qty"):
            self.assertTrue(math.isclose(uninterrupted["closed_trades"][0][key],
                                         restarted["closed_trades"][0][key],
                                         abs_tol=1e-8, rel_tol=1e-9))

    def test_compound_snapshot_and_audit_slot_failure_keeps_snapshot_error(self):
        db = StateDB(self.db_path)
        self.addCleanup(db.close)
        old_lookup = db.load_max_audit_or_snapshot_ts
        snapshot_failed = False

        def fail_snapshot(**kwargs):
            nonlocal snapshot_failed
            snapshot_failed = True
            raise OSError("snapshot failed first")

        def audit_slot(account_key):
            if snapshot_failed:
                raise OSError("secondary timestamp failure")
            return old_lookup(account_key)

        stderr = io.StringIO()
        with (patch.object(paper_loop, "_write_account_derived_snapshots", side_effect=fail_snapshot),
              patch.object(db, "load_max_audit_or_snapshot_ts", side_effect=audit_slot),
              contextlib.redirect_stderr(stderr)):
            result = self.run_bar(db, 180, raises=False)
        self.assertEqual(result["exit_code"], 1)
        self.assertIn("snapshot failed first", result["errors"][-1])
        self.assertIn("secondary timestamp failure", stderr.getvalue())
        self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM paper_cycles WHERE status='COMPLETED'").fetchone()[0], 1)


    def test_missing_funding_mark_recovers_once_after_restart_without_rewriting_trade(self):
        db = StateDB(self.db_path)
        self.addCleanup(db.close)
        boundary = self.perp[181].close_time_ms + 1
        points = [f for f in self.funding if abs(f.funding_time_ms - boundary) > 60_000]
        missing = FundingPoint(boundary + 15, .0001)
        with patch.object(paper_loop, "_write_account_derived_snapshots"):
            self.run_bar(db, 180, funding=points)
            pos = db.load_paper_state(PROFILE.name)["open_positions"]["BTCUSDT"]
            stop = pos["trail_stop"]
            self.perp[181] = replace(self.perp[181], open=stop+.1, high=stop+.2, low=stop-.1, close=stop)
            failed = self.run_bar(db, 181, funding=points + [missing])
            self.assertEqual(failed["exit_code"], 4)
            self.assertEqual(len(failed["closed_now"]), 1)
            persisted_trade = db.conn.execute("SELECT payload_json FROM paper_trades").fetchone()[0]
            db.close()

            reopened = StateDB(self.db_path)
            self.addCleanup(reopened.close)
            before = reopened.load_paper_state(PROFILE.name)
            self.assertEqual(len(before["unsettled_funding"]), 1)
            points.append(replace(missing, mark_price=150))
            self.assertEqual(self.run_bar(reopened, 181, funding=points)["exit_code"], 0)
            after = reopened.load_paper_state(PROFILE.name)
            self.assertAlmostEqual(after["equity_usdt"], before["equity_usdt"] - pos["qty"] * 150 * .0001)
            self.assertEqual(after["unsettled_funding"], {})
            self.assertEqual(reopened.conn.execute("SELECT payload_json FROM paper_trades").fetchone()[0],
                             persisted_trade)
            self.assertTrue(self.run_bar(reopened, 181, funding=points)["idempotent_noop"])
            self.assertEqual(reopened.load_paper_state(PROFILE.name)["equity_usdt"], after["equity_usdt"])
