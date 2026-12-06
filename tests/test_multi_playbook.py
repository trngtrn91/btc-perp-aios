from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from engine.storage.db import StateDB


class TestPlaybooksConfigAndMultiAccountDB(unittest.TestCase):
    def test_load_repo_playbooks_yaml(self) -> None:
        from engine.strategy.playbooks import load_enabled_playbooks, match_playbook_filter

        repo_root = Path(__file__).resolve().parent.parent
        playbooks = load_enabled_playbooks(repo_root)
        keys = [p.account_key for p in playbooks]
        self.assertEqual(keys, ["v3.5-cta-core-h1", "cta-s2-500"])

        h1 = playbooks[0]
        self.assertEqual(h1.label, "Core H1 · $10k")
        self.assertEqual(h1.initial_equity, 10000.0)
        self.assertTrue(h1.is_primary)
        self.assertTrue(h1.shared_advisor_pool)
        self.assertEqual(h1.strategy_module, "cta_h1_profile")

        s2 = playbooks[1]
        self.assertEqual(s2.label, "CTA S2 · $500")
        self.assertEqual(s2.initial_equity, 500.0)
        self.assertFalse(s2.is_primary)
        self.assertFalse(s2.shared_advisor_pool)
        self.assertEqual(s2.strategy_module, "cta_s2")
        self.assertEqual(s2.risk_pct, 1.5)
        self.assertEqual(s2.max_same_dir_heat_pct, 4.5)
        self.assertEqual(s2.pyramid_weights, (0.6, 0.4))
        self.assertEqual(s2.leg2_trigger_r, 1.0)
        self.assertEqual(s2.max_leverage, 8)
        self.assertEqual(s2.liq_buffer_mult, 1.8)
        self.assertEqual(s2.daily_dd_limit_pct, -3.0)
        self.assertEqual(s2.max_consecutive_losses, 3)
        self.assertTrue(s2.enforce_exchange_filters)
        self.assertEqual(s2.soak_kill_mtm_dd_pct, 25.0)
        self.assertEqual(s2.soak_kill_liq_max, 0)

        self.assertEqual([p.account_key for p in match_playbook_filter(playbooks, "500")], ["cta-s2-500"])
        self.assertEqual([p.account_key for p in match_playbook_filter(playbooks, "s2")], ["cta-s2-500"])
        self.assertEqual([p.account_key for p in match_playbook_filter(playbooks, "H1")], ["v3.5-cta-core-h1"])

    def test_parse_rejects_duplicate_keys_tabs_and_invalid_bounds(self) -> None:
        from engine.strategy.playbooks import parse_playbooks_yaml

        bad_dup = """
playbooks:
  - account_key: "a-1"
    label: "One"
    initial_equity: 500.0
    enabled: true
    is_primary: true
    shared_advisor_pool: false
    strategy_module: "cta_s2"
    universe: ["BTCUSDT"]
    risk_pct: 1.5
    max_same_dir_heat_pct: 4.5
    pyramid_weights: [0.6, 0.4]
    max_leverage: 8
    liq_buffer_mult: 1.8
    daily_dd_limit_pct: -3.0
    max_consecutive_losses: 3
  - account_key: "a-1"
    label: "Dup"
    initial_equity: 500.0
    enabled: true
    is_primary: false
    shared_advisor_pool: false
    strategy_module: "cta_s2"
    universe: ["BTCUSDT"]
    risk_pct: 1.5
    max_same_dir_heat_pct: 4.5
    pyramid_weights: [0.6, 0.4]
    max_leverage: 8
    liq_buffer_mult: 1.8
    daily_dd_limit_pct: -3.0
    max_consecutive_losses: 3
"""
        with self.assertRaises(ValueError):
            parse_playbooks_yaml(bad_dup)
        with self.assertRaises(ValueError):
            parse_playbooks_yaml("playbooks:\n\t- account_key: x\n")

    def test_statedb_migrates_legacy_cycles_and_isolates_accounts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.sqlite"
            # Simulate pre-migration legacy StateDB without account_key on paper_cycles
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE daily_risk_state (
                    account_key TEXT NOT NULL DEFAULT 'default',
                    date_utc TEXT NOT NULL,
                    starting_equity REAL NOT NULL,
                    realized_pnl REAL NOT NULL DEFAULT 0.0,
                    consecutive_losses INTEGER NOT NULL DEFAULT 0,
                    locked INTEGER NOT NULL DEFAULT 0,
                    lock_reason TEXT,
                    PRIMARY KEY (account_key, date_utc)
                );
                CREATE TABLE paper_cycles (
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
                CREATE TABLE paper_quote_telemetry (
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
                CREATE TABLE paper_account_state (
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
                INSERT INTO paper_account_state (account_key, strategy_version, initial_equity_usdt, equity_usdt, updated_at_utc)
                VALUES ('v3.5-cta-core-h1', 'v3.5-cta-core-h1', 10000.0, 10123.45, '2026-12-01T00:00:00+00:00');
                INSERT INTO paper_cycles (
                    scanned_at_utc, strategy_version, git_sha, working_tree_status,
                    allow_dirty, config_hash, code_hash, equity_usdt, macro_regime,
                    cb_locked, open_positions_count, new_entries_count, closed_count, errors_json
                ) VALUES (
                    '2026-12-01T00:00:00+00:00', 'v3.5-cta-core-h1', 'abc123', 'clean',
                    0, 'cfg', 'code', 10123.45, 'ALLOW', 0, 0, 0, 0, '[]'
                );
                """
            )
            conn.commit()
            conn.close()

            db = StateDB(db_path)
            try:
                # H1 account state & backfilled snapshot untouched
                h1_state = db.load_paper_state("v3.5-cta-core-h1")
                self.assertIsNotNone(h1_state)
                self.assertEqual(h1_state["equity_usdt"], 10123.45)

                snaps_h1 = db.load_equity_snapshots("v3.5-cta-core-h1")
                self.assertEqual(len(snaps_h1), 1)
                self.assertEqual(snaps_h1[0]["equity_usdt"], 10123.45)

                # Save separate $500 snapshot & audit without disturbing H1
                db.record_equity_snapshot(
                    account_key="cta-s2-500",
                    scanned_at_utc="2026-12-01T04:00:00+00:00",
                    bar_close_ms=1_796_100_000_000,
                    equity_usdt=500.0,
                    mtm_equity_usdt=505.5,
                    peak_mtm_equity=505.5,
                    mtm_dd_pct=0.0,
                    open_positions_count=1,
                    closed_count=0,
                )
                db.record_bar_audit(
                    account_key="cta-s2-500",
                    scanned_at_utc="2026-12-01T04:00:00+00:00",
                    bar_close_ms=1_796_100_000_000,
                    strategy_version="cta-s2-500",
                    macro_regime="ALLOW",
                    cb_locked=False,
                    cb_reason=None,
                    soak_status="PASS",
                    liquidations_count=0,
                    diagnostics={"BTCUSDT": {"blocking_reason": "BELOW_MIN_NOTIONAL"}},
                    filter_skips={"BTCUSDT": 1},
                    errors=[],
                )
                self.assertEqual(len(db.load_equity_snapshots("cta-s2-500")), 1)
                self.assertEqual(len(db.load_equity_snapshots("v3.5-cta-core-h1")), 1)
                audit = db.load_latest_bar_audit("cta-s2-500")
                self.assertIsNotNone(audit)
                self.assertEqual(audit["filter_skips"]["BTCUSDT"], 1)
                self.assertIsNone(db.load_latest_bar_audit("v3.5-cta-core-h1"))
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
