from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from engine.backtest.basket_4h import DATA_DIR as REPO_DATA_DIR, load_4h_symbol
from engine.execution import paper_loop
from engine.execution.circuit_breaker import CircuitBreaker
from engine.execution.parity_replay import replay_paper_vs_engine
from engine.reporting.sheets_reporter import SheetsReporter
from engine.storage.db import StateDB
from engine.strategy.h1_risk import H1_TIER_BRAKE, H1_TIER_NORMAL
from engine.strategy.profiles import get_strategy_profile
from tests.test_session3_hardening import _make_breakout_series, _make_flat_series


class TestH1PaperAndParity(unittest.TestCase):
    def test_sqlite_migration_and_atomic_persistence_of_h1_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            db_path = data_dir / "state.sqlite"
            json_path = data_dir / "paper_state.json"

            # Create a legacy paper_account_state table WITHOUT H1 columns
            legacy_conn = sqlite3.connect(str(db_path))
            legacy_conn.execute(
                """
                CREATE TABLE paper_account_state (
                    account_key TEXT PRIMARY KEY,
                    strategy_version TEXT NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'PAPER',
                    initial_equity_usdt REAL NOT NULL DEFAULT 10000.0,
                    equity_usdt REAL NOT NULL DEFAULT 10000.0,
                    closed_count INTEGER NOT NULL DEFAULT 0,
                    week_counts_json TEXT NOT NULL DEFAULT '{}',
                    last_bar_ms_json TEXT NOT NULL DEFAULT '{}',
                    version_identity_json TEXT NOT NULL DEFAULT '{}',
                    updated_at_utc TEXT NOT NULL
                )
                """
            )
            legacy_conn.execute(
                """
                INSERT INTO paper_account_state (
                    account_key, strategy_version, mode, initial_equity_usdt, equity_usdt,
                    closed_count, week_counts_json, last_bar_ms_json, version_identity_json, updated_at_utc
                ) VALUES ('legacy', 'v3.2-cta-core', 'PAPER', 10000.0, 10200.0, 0, '{}', '{}', '{}', '2026-12-01T00:00:00+00:00')
                """
            )
            legacy_conn.commit()
            legacy_conn.close()

            db = StateDB(db_path)
            try:
                cols = {
                    row["name"]
                    for row in db.conn.execute("PRAGMA table_info(paper_account_state)").fetchall()
                }
                self.assertTrue(
                    {"peak_mtm_equity", "mtm_dd_pct", "h1_tier", "active_risk_pct"}.issubset(cols)
                )

                h1_state = {
                    "strategy_version": "v3.5-cta-core-h1",
                    "mode": "PAPER",
                    "initial_equity_usdt": 10000.0,
                    "equity_usdt": 10345.0,
                    "peak_mtm_equity": 12345.67,
                    "mtm_dd_pct": 16.25,
                    "h1_tier": H1_TIER_BRAKE,
                    "active_risk_pct": 2.5,
                    "open_positions": {},
                    "week_counts": {},
                    "closed_count": 0,
                    "closed_trades": [],
                    "last_bar_ms_by_symbol": {},
                    "version_identity": {"profile": "v3.5-cta-core-h1"},
                    "state_authority": "sqlite",
                }
                db.save_paper_state(h1_state, account_key="v3.5-cta-core-h1")
                with patch.object(paper_loop, "PAPER_STATE_PATH", json_path):
                    paper_loop._save_paper_state(h1_state)
            finally:
                db.close()

            db2 = StateDB(db_path)
            try:
                loaded = db2.load_paper_state(account_key="v3.5-cta-core-h1")
                self.assertIsNotNone(loaded)
                assert loaded is not None
                self.assertAlmostEqual(loaded["peak_mtm_equity"], 12345.67, places=4)
                self.assertAlmostEqual(loaded["mtm_dd_pct"], 16.25, places=4)
                self.assertEqual(loaded["h1_tier"], H1_TIER_BRAKE)
                self.assertEqual(loaded["active_risk_pct"], 2.5)
            finally:
                db2.close()

            saved_json = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertAlmostEqual(saved_json["peak_mtm_equity"], 12345.67, places=4)
            self.assertAlmostEqual(saved_json["mtm_dd_pct"], 16.25, places=4)
            self.assertEqual(saved_json["h1_tier"], H1_TIER_BRAKE)
            self.assertEqual(saved_json["active_risk_pct"], 2.5)

    def test_paper_loop_h1_transitions_sizing_heat_cap_and_hysteresis_reset(self) -> None:
        profile = get_strategy_profile("v3.5-cta-core-h1")
        btc_p, btc_s, btc_f = _make_breakout_series(total_bars=185, breakout_idx=180, stop_out_idx=None, base_price=100.0)
        eth_p, eth_s, eth_f = _make_breakout_series(total_bars=185, breakout_idx=180, stop_out_idx=None, base_price=200.0)
        sol_p, sol_s, sol_f = _make_breakout_series(total_bars=185, breakout_idx=180, stop_out_idx=None, base_price=50.0)
        bnb_p, bnb_s, bnb_f = _make_breakout_series(total_bars=185, breakout_idx=181, stop_out_idx=None, base_price=300.0)
        xrp_p, xrp_s, xrp_f = _make_breakout_series(total_bars=185, breakout_idx=181, stop_out_idx=None, base_price=1.0)
        lnk_p, lnk_s, lnk_f = _make_breakout_series(total_bars=185, breakout_idx=181, stop_out_idx=None, base_price=10.0)

        def datasets_at(idx: int) -> dict[str, dict]:
            raw = {
                "BTCUSDT": (btc_p, btc_s, btc_f),
                "ETHUSDT": (eth_p, eth_s, eth_f),
                "SOLUSDT": (sol_p, sol_s, sol_f),
                "BNBUSDT": (bnb_p, bnb_s, bnb_f),
                "XRPUSDT": (xrp_p, xrp_s, xrp_f),
                "LINKUSDT": (lnk_p, lnk_s, lnk_f),
            }
            return {
                sym: {
                    "perp": p[: idx + 1],
                    "spot_map": {c.open_time_ms: c for c in s[: idx + 1]},
                    "funding": f,
                }
                for sym, (p, s, f) in raw.items()
            }

        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                cb = CircuitBreaker(
                    db,
                    daily_dd_limit_pct=profile.daily_dd_limit_pct,
                    max_consecutive_losses=profile.max_consecutive_losses,
                )
                rep = SheetsReporter(db)
                state = paper_loop._default_paper_state(
                    strategy_version=profile.strategy_version,
                    active_risk_pct=profile.risk_pct,
                )
                ver = {"git_sha": "test", "code_hash": "a" * 64, "config_hash": "b" * 12}

                # 1. Normal 5.0% tier: 3 coins break out on bar 180 -> 2 enter (10.0% heat), 3rd blocked
                res1 = paper_loop.process_paper_bar_cycle(
                    state=state,
                    cb=cb,
                    reporter=rep,
                    profile=profile,
                    symbol_datasets=datasets_at(180),
                    macro={"regime": "ALLOW", "size_multiplier": 1.0},
                    version_identity=ver,
                    now_utc=datetime.fromtimestamp(btc_p[180].close_time_ms / 1000.0, tz=timezone.utc),
                )
                self.assertEqual(state["h1_tier"], H1_TIER_NORMAL)
                self.assertEqual(state["active_risk_pct"], 5.0)
                self.assertEqual(len(res1["new_entries"]), 2)
                self.assertAlmostEqual(res1["new_entries"][0]["risk_usdt"], 500.0, places=2)
                self.assertAlmostEqual(res1["new_entries"][1]["risk_usdt"], 500.0, places=2)

                # Clear positions and simulate a 15%+ equity drawdown -> brake triggers at 2.5%
                state["open_positions"].clear()
                state["peak_mtm_equity"] = 10000.0
                state["equity_usdt"] = 8500.0  # 15.0% DD
                res2 = paper_loop.process_paper_bar_cycle(
                    state=state,
                    cb=cb,
                    reporter=rep,
                    profile=profile,
                    symbol_datasets=datasets_at(181),
                    macro={"regime": "ALLOW", "size_multiplier": 1.0},
                    version_identity=ver,
                    now_utc=datetime.fromtimestamp(btc_p[181].close_time_ms / 1000.0, tz=timezone.utc),
                )
                self.assertEqual(state["h1_tier"], H1_TIER_BRAKE)
                self.assertEqual(state["active_risk_pct"], 2.5)
                self.assertEqual(cb.daily_dd_limit_pct, 7.5)
                # 3 symbols break out on bar 181 -> 2 enter at 2.5% of 8500 = 212.5, 3rd blocked by 5.0% heat cap
                self.assertEqual(len(res2["new_entries"]), 2)
                self.assertAlmostEqual(res2["new_entries"][0]["risk_usdt"], 212.5, places=2)
                self.assertAlmostEqual(res2["new_entries"][1]["risk_usdt"], 212.5, places=2)

                # 3. Hysteresis: recover to 11% DD -> stays BRAKE_2_5PCT
                state["open_positions"].clear()
                state["peak_mtm_equity"] = 10000.0
                state["equity_usdt"] = 8900.0
                paper_loop.process_paper_bar_cycle(
                    state=state,
                    cb=cb,
                    reporter=rep,
                    profile=profile,
                    symbol_datasets=datasets_at(182),
                    macro={"regime": "ALLOW", "size_multiplier": 1.0},
                    version_identity=ver,
                    now_utc=datetime.fromtimestamp(btc_p[182].close_time_ms / 1000.0, tz=timezone.utc),
                )
                self.assertEqual(state["h1_tier"], H1_TIER_BRAKE)
                self.assertEqual(state["active_risk_pct"], 2.5)

                # 4. Recovery < 10% DD -> resets to NORMAL_5PCT
                state["open_positions"].clear()
                state["peak_mtm_equity"] = 10000.0
                state["equity_usdt"] = 9050.0  # 9.5% DD
                paper_loop.process_paper_bar_cycle(
                    state=state,
                    cb=cb,
                    reporter=rep,
                    profile=profile,
                    symbol_datasets=datasets_at(183),
                    macro={"regime": "ALLOW", "size_multiplier": 1.0},
                    version_identity=ver,
                    now_utc=datetime.fromtimestamp(btc_p[183].close_time_ms / 1000.0, tz=timezone.utc),
                )
                self.assertEqual(state["h1_tier"], H1_TIER_NORMAL)
                self.assertEqual(state["active_risk_pct"], 5.0)
            finally:
                db.close()

    def test_parity_replay_synthetic_v35_cta_core_h1_zero_mismatches(self) -> None:
        btc_p, btc_s, btc_f = _make_breakout_series(total_bars=200, breakout_idx=180, stop_out_idx=186, base_price=100.0)
        sol_p, sol_s, sol_f = _make_breakout_series(total_bars=200, breakout_idx=188, stop_out_idx=194, base_price=50.0)
        flat_p, flat_s, flat_f = _make_flat_series(total_bars=200)

        datasets = {
            "BTCUSDT": {"perp_4h": btc_p, "spot_map": {c.open_time_ms: c for c in btc_s}, "funding": btc_f},
            "SOLUSDT": {"perp_4h": sol_p, "spot_map": {c.open_time_ms: c for c in sol_s}, "funding": sol_f},
            "ETHUSDT": {"perp_4h": flat_p, "spot_map": {c.open_time_ms: c for c in flat_s}, "funding": flat_f},
            "BNBUSDT": {"perp_4h": flat_p, "spot_map": {c.open_time_ms: c for c in flat_s}, "funding": flat_f},
            "XRPUSDT": {"perp_4h": flat_p, "spot_map": {c.open_time_ms: c for c in flat_s}, "funding": flat_f},
            "LINKUSDT": {"perp_4h": flat_p, "spot_map": {c.open_time_ms: c for c in flat_s}, "funding": flat_f},
        }
        report = replay_paper_vs_engine(
            datasets,
            btc_p[160].close_time_ms,
            btc_p[-1].close_time_ms,
            profile_name="v3.5-cta-core-h1",
        )
        self.assertTrue(report["parity_passed"], msg=str(report["mismatches"]))
        self.assertEqual(report["mismatches"], [])
        self.assertGreaterEqual(report["paper_closed_count"], 2)
        self.assertEqual(report["paper_closed_count"], report["engine_closed_count"])
        self.assertEqual(report["paper_h1_state"]["h1_tier"], report["engine_h1_state"]["h1_tier"])
        self.assertEqual(report["paper_h1_state"]["active_risk_pct"], report["engine_h1_state"]["active_risk_pct"])

    def test_parity_replay_real_cached_365d_v35_cta_core_h1_zero_mismatches(self) -> None:
        cache_btc = REPO_DATA_DIR / "historical" / "btcusdt_4h_cta_carry_365d.json"
        if not cache_btc.is_file():
            self.skipTest("Cached 365d dataset not present")
        profile = get_strategy_profile("v3.5-cta-core-h1")
        datasets = {sym: load_4h_symbol(sym, days=365) for sym in profile.universe}
        btc_perp = datasets["BTCUSDT"]["perp_4h"]
        start_ms = btc_perp[-360].close_time_ms
        end_ms = btc_perp[-1].close_time_ms

        report = replay_paper_vs_engine(datasets, start_ms, end_ms, profile_name="v3.5-cta-core-h1")
        self.assertTrue(report["parity_passed"], msg=str(report["mismatches"]))
        self.assertEqual(report["mismatches"], [])
        self.assertGreaterEqual(report["paper_closed_count"], 1)
        self.assertEqual(report["paper_closed_count"], report["engine_closed_count"])
        self.assertEqual(report["paper_h1_state"]["h1_tier"], report["engine_h1_state"]["h1_tier"])
        self.assertEqual(report["paper_h1_state"]["active_risk_pct"], report["engine_h1_state"]["active_risk_pct"])


if __name__ == "__main__":
    unittest.main()
