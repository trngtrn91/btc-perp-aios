from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from engine.backtest import basket_4h
from engine.backtest.basket_4h import DATA_DIR as REPO_DATA_DIR, load_4h_symbol
from engine.execution import paper_loop
from engine.execution.circuit_breaker import CircuitBreaker
from engine.execution.parity_replay import replay_paper_vs_engine, verify_recorded_paper_db
from engine.models import Candle, FundingPoint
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

    def test_sqlite_multi_profile_isolation_and_peak_mtm_backfill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.sqlite"
            legacy_conn = sqlite3.connect(str(db_path))
            legacy_conn.executescript(
                """
                CREATE TABLE daily_risk_state (
                    date_utc TEXT PRIMARY KEY,
                    starting_equity REAL NOT NULL,
                    realized_pnl REAL NOT NULL DEFAULT 0.0,
                    consecutive_losses INTEGER NOT NULL DEFAULT 0,
                    locked INTEGER NOT NULL DEFAULT 0,
                    lock_reason TEXT
                );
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
                );
                CREATE TABLE paper_positions (
                    pos_key TEXT PRIMARY KEY,
                    account_key TEXT NOT NULL DEFAULT 'default',
                    symbol TEXT NOT NULL, sleeve TEXT NOT NULL, tier TEXT NOT NULL, direction TEXT NOT NULL,
                    strategy_version TEXT NOT NULL, git_sha TEXT NOT NULL, code_hash TEXT NOT NULL, config_hash TEXT NOT NULL,
                    leverage REAL NOT NULL, margin_allocated_usdt REAL NOT NULL, est_liq_price REAL NOT NULL,
                    opened_at_ms INTEGER NOT NULL, entry REAL NOT NULL, qty REAL NOT NULL, notional REAL NOT NULL,
                    risk_usdt REAL NOT NULL, trail_stop REAL NOT NULL, extreme REAL NOT NULL,
                    funding_pnl REAL NOT NULL DEFAULT 0.0, legs_filled INTEGER NOT NULL DEFAULT 1,
                    pending_legs_json TEXT NOT NULL DEFAULT '[]', payload_json TEXT NOT NULL, updated_at_utc TEXT NOT NULL
                );
                CREATE TABLE paper_trades (
                    trade_id TEXT PRIMARY KEY,
                    account_key TEXT NOT NULL DEFAULT 'default',
                    mode TEXT NOT NULL DEFAULT 'PAPER',
                    strategy_version TEXT NOT NULL, git_sha TEXT NOT NULL, code_hash TEXT NOT NULL, config_hash TEXT NOT NULL,
                    sleeve TEXT NOT NULL, symbol TEXT NOT NULL, direction TEXT NOT NULL,
                    leverage REAL NOT NULL, legs_filled INTEGER NOT NULL, opened_at_ms INTEGER NOT NULL, closed_at_ms INTEGER NOT NULL,
                    entry REAL NOT NULL, exit REAL NOT NULL, net_pnl REAL NOT NULL, net_r REAL NOT NULL,
                    fees REAL NOT NULL, funding REAL NOT NULL, equity_after REAL NOT NULL,
                    exit_reason TEXT NOT NULL, payload_json TEXT NOT NULL
                );
                INSERT INTO paper_account_state (
                    account_key, strategy_version, mode, initial_equity_usdt, equity_usdt,
                    closed_count, week_counts_json, last_bar_ms_json, version_identity_json, updated_at_utc
                ) VALUES ('v3.2-cta-core', 'v3.2-cta-core', 'PAPER', 10000.0, 10200.0, 1, '{}', '{}', '{}', '2026-12-01T00:00:00+00:00');
                """
            )
            legacy_conn.commit()
            legacy_conn.close()

            db = StateDB(db_path)
            try:
                loaded_legacy = db.load_paper_state(account_key="v3.2-cta-core")
                self.assertIsNotNone(loaded_legacy)
                assert loaded_legacy is not None
                # Backfilled from equity_usdt (10200.0), not hardcoded 10000.0
                self.assertAlmostEqual(loaded_legacy["peak_mtm_equity"], 10200.0, places=4)

                pos_v32 = {
                    "symbol": "BTCUSDT", "sleeve": "CTA", "tier": "CORE", "direction": "LONG",
                    "opened_at_ms": 1_760_000_000_000, "entry": 50000.0, "qty": 0.1, "notional": 5000.0,
                    "risk_usdt": 100.0, "trail_stop": 48000.0, "extreme": 50500.0,
                }
                trade_v32 = {
                    "trade_id": "paper_0001", "symbol": "BTCUSDT", "direction": "LONG",
                    "opened_at_ms": 1_759_000_000_000, "closed_at_ms": 1_759_500_000_000,
                    "entry": 48000.0, "exit": 49000.0, "net_pnl": 200.0, "net_r": 2.0,
                    "fees": 5.0, "funding": 0.0, "equity_after": 10200.0,
                }
                db.save_paper_state(
                    {
                        "strategy_version": "v3.2-cta-core",
                        "equity_usdt": 10200.0,
                        "peak_mtm_equity": 10200.0,
                        "open_positions": {"BTCUSDT": pos_v32},
                        "closed_count": 1,
                        "closed_trades": [trade_v32],
                    },
                    account_key="v3.2-cta-core",
                )

                pos_v35 = {
                    "symbol": "BTCUSDT", "sleeve": "CTA", "tier": "CORE", "direction": "SHORT",
                    "opened_at_ms": 1_761_000_000_000, "entry": 60000.0, "qty": 0.2, "notional": 12000.0,
                    "risk_usdt": 500.0, "trail_stop": 62000.0, "extreme": 59500.0,
                }
                trade_v35 = {
                    "trade_id": "paper_0001", "symbol": "ETHUSDT", "direction": "SHORT",
                    "opened_at_ms": 1_760_500_000_000, "closed_at_ms": 1_760_900_000_000,
                    "entry": 3000.0, "exit": 2800.0, "net_pnl": 400.0, "net_r": 0.8,
                    "fees": 6.0, "funding": 0.0, "equity_after": 10400.0,
                }
                db.save_paper_state(
                    {
                        "strategy_version": "v3.5-cta-core-h1",
                        "equity_usdt": 10400.0,
                        "peak_mtm_equity": 10400.0,
                        "h1_tier": H1_TIER_NORMAL,
                        "active_risk_pct": 5.0,
                        "open_positions": {"BTCUSDT": pos_v35},
                        "closed_count": 1,
                        "closed_trades": [trade_v35],
                    },
                    account_key="v3.5-cta-core-h1",
                )

                cb32 = CircuitBreaker(db, daily_dd_limit_pct=3.0, account_key="v3.2-cta-core")
                cb35 = CircuitBreaker(db, daily_dd_limit_pct=7.5, account_key="v3.5-cta-core-h1")
                day_ms = 1_764_201_600_000
                locked32, _ = cb32.record_trade_result(day_ms, 10200.0, -400.0)
                locked35, _ = cb35.is_locked(day_ms, 10400.0)
                self.assertTrue(locked32)
                self.assertFalse(locked35)

                s32 = db.load_paper_state(account_key="v3.2-cta-core")
                s35 = db.load_paper_state(account_key="v3.5-cta-core-h1")
                assert s32 is not None and s35 is not None
                self.assertEqual(s32["open_positions"]["BTCUSDT"]["direction"], "LONG")
                self.assertEqual(s35["open_positions"]["BTCUSDT"]["direction"], "SHORT")
                self.assertEqual(s32["closed_trades"][0]["symbol"], "BTCUSDT")
                self.assertEqual(s35["closed_trades"][0]["symbol"], "ETHUSDT")
            finally:
                db.close()

    def test_partial_kline_fetch_failure_fails_safe_without_false_brake_reset(self) -> None:
        profile = get_strategy_profile("v3.5-cta-core-h1")
        eth_p, eth_s, eth_f = _make_flat_series(total_bars=181, base_price=2000.0)
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                cb = CircuitBreaker(db, daily_dd_limit_pct=7.5, account_key=profile.name)
                rep = SheetsReporter(db)
                state = paper_loop._default_paper_state(
                    strategy_version=profile.strategy_version,
                    active_risk_pct=2.5,
                )
                state.update(
                    {
                        "equity_usdt": 10000.0,
                        "peak_mtm_equity": 10000.0,
                        "mtm_dd_pct": 16.5,
                        "h1_tier": H1_TIER_BRAKE,
                        "active_risk_pct": 2.5,
                    }
                )
                state["open_positions"]["BTCUSDT"] = {
                    "sleeve": "CTA",
                    "symbol": "BTCUSDT",
                    "tier": "CORE",
                    "direction": "LONG",
                    "leverage": 10.0,
                    "margin_allocated_usdt": 1000.0,
                    "est_liq_price": 45000.0,
                    "opened_at_ms": eth_p[175].close_time_ms,
                    "initial_stop": 47000.0,
                    "entry": 50000.0,
                    "qty": 0.5,
                    "notional": 25000.0,
                    "risk_usdt": 500.0,
                    "trail_stop": 47000.0,
                    "extreme": 50000.0,
                    "funding_pnl": 0.0,
                    "legs_filled": 1,
                    "pending_legs": [],
                }
                # BTCUSDT omitted (simulated kline fetch timeout) and live_tickers empty
                paper_loop.process_paper_bar_cycle(
                    state=state,
                    cb=cb,
                    reporter=rep,
                    profile=profile,
                    symbol_datasets={
                        "ETHUSDT": {
                            "perp": eth_p,
                            "spot_map": {c.open_time_ms: c for c in eth_s},
                            "funding": eth_f,
                        }
                    },
                    macro={"regime": "ALLOW", "size_multiplier": 1.0},
                    version_identity={"git_sha": "test", "code_hash": "a" * 64, "config_hash": "b" * 12},
                    now_utc=datetime.fromtimestamp(eth_p[-1].close_time_ms / 1000.0, tz=timezone.utc),
                    live_tickers={},
                )
                self.assertEqual(state["h1_tier"], H1_TIER_BRAKE)
                self.assertEqual(state["active_risk_pct"], 2.5)
                self.assertAlmostEqual(state["mtm_dd_pct"], 16.5, places=4)
                self.assertAlmostEqual(state["peak_mtm_equity"], 10000.0, places=4)
                self.assertEqual(cb.daily_dd_limit_pct, 7.5)
            finally:
                db.close()

    def test_run_profile_trial_v35_forwards_h1_dynamic_risk_mode(self) -> None:
        btc_p, btc_s, btc_f = _make_flat_series(total_bars=1280, base_price=50000.0)
        ds = {"perp_4h": btc_p, "spot_map": {c.open_time_ms: c for c in btc_s}, "funding": btc_f}
        captured_kwargs: list[dict] = []

        def fake_sim(*_args, **kwargs):
            captured_kwargs.append(kwargs)
            return {
                "trades": [],
                "trades_count": 0,
                "net_pct": 0.0,
                "pf": 0.0,
                "max_dd": 0.0,
                "max_dd_mtm": 0.0,
                "calmar": 0.0,
                "heat_cap_blocked": 0,
                "cb_blocked": 0,
            }

        with tempfile.TemporaryDirectory() as tmp:
            tmp_data = Path(tmp) / "data"
            tmp_data.mkdir(parents=True, exist_ok=True)
            with (
                patch.object(basket_4h, "DATA_DIR", tmp_data),
                patch.object(basket_4h, "load_4h_symbol", return_value=ds),
                patch.object(basket_4h, "simulate_portfolio", side_effect=fake_sim),
                patch(
                    "engine.learning.governance.compute_dataset_manifest",
                    return_value={
                        "dataset_version": "test-ds",
                        "sha256": "d" * 64,
                        "is_start_utc": "2025-01-01T00:00:00Z",
                        "split_utc": "2025-07-01T00:00:00Z",
                        "end_utc": "2026-01-01T00:00:00Z",
                    },
                ),
                patch(
                    "engine.learning.governance.build_reproducibility_stamp",
                    return_value={
                        "strategy_version": "v3.5-cta-core-h1",
                        "git_sha": "testsha",
                        "working_tree_status": "clean",
                        "config_hash": "abc",
                        "code_hash": "c" * 64,
                        "python_version": "3.12.0",
                        "stamped_at_utc": "2026-12-04T00:00:00+00:00",
                    },
                ),
                patch(
                    "engine.learning.governance.append_trial_registry_v2",
                    side_effect=lambda _d, entry, **_kw: {"trial_number": 99, **entry},
                ),
            ):
                res = basket_4h.run_profile_trial("v3.5-cta-core-h1", dataset="365d", status="exploratory")

        self.assertEqual(len(captured_kwargs), 3)
        for kw in captured_kwargs:
            self.assertEqual(kw["dynamic_risk_mode"], "h1")
            self.assertIsNotNone(kw["h1_config"])
        self.assertEqual(res["profile"], "v3.5-cta-core-h1")

    def test_verify_recorded_paper_db_defaults_to_v35_profile_account_key(self) -> None:
        profile = get_strategy_profile("v3.5-cta-core-h1")
        btc_p, btc_s, btc_f = _make_breakout_series(total_bars=195, breakout_idx=180, stop_out_idx=186, base_price=100.0)
        flat_p, flat_s, flat_f = _make_flat_series(total_bars=195)
        datasets = {
            "BTCUSDT": {"perp_4h": btc_p, "spot_map": {c.open_time_ms: c for c in btc_s}, "funding": btc_f},
            "ETHUSDT": {"perp_4h": flat_p, "spot_map": {c.open_time_ms: c for c in flat_s}, "funding": flat_f},
            "SOLUSDT": {"perp_4h": flat_p, "spot_map": {c.open_time_ms: c for c in flat_s}, "funding": flat_f},
            "BNBUSDT": {"perp_4h": flat_p, "spot_map": {c.open_time_ms: c for c in flat_s}, "funding": flat_f},
            "XRPUSDT": {"perp_4h": flat_p, "spot_map": {c.open_time_ms: c for c in flat_s}, "funding": flat_f},
            "LINKUSDT": {"perp_4h": flat_p, "spot_map": {c.open_time_ms: c for c in flat_s}, "funding": flat_f},
        }
        start_ms = btc_p[160].close_time_ms
        end_ms = btc_p[-1].close_time_ms

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.sqlite"
            db = StateDB(db_path)
            try:
                cb = CircuitBreaker(
                    db,
                    daily_dd_limit_pct=profile.daily_dd_limit_pct,
                    max_consecutive_losses=profile.max_consecutive_losses,
                    account_key=profile.name,
                )
                rep = SheetsReporter(db)
                state = paper_loop._default_paper_state(
                    strategy_version=profile.strategy_version,
                    active_risk_pct=profile.risk_pct,
                )
                ver = {"git_sha": "test", "code_hash": "a" * 64, "config_hash": "b" * 12}
                for idx in range(160, len(btc_p)):
                    bar_ds = {
                        sym: {
                            "perp": ds["perp_4h"][: idx + 1],
                            "spot_map": {
                                k: v for k, v in ds["spot_map"].items() if k <= ds["perp_4h"][idx].open_time_ms
                            },
                            "funding": ds["funding"],
                        }
                        for sym, ds in datasets.items()
                    }
                    paper_loop.process_paper_bar_cycle(
                        state=state,
                        cb=cb,
                        reporter=rep,
                        profile=profile,
                        symbol_datasets=bar_ds,
                        macro={"regime": "ALLOW", "size_multiplier": 1.0},
                        version_identity=ver,
                        now_utc=datetime.fromtimestamp(btc_p[idx].close_time_ms / 1000.0, tz=timezone.utc),
                    )
                db.save_paper_state(state, account_key=profile.name)
            finally:
                db.close()

            report = verify_recorded_paper_db(db_path, datasets, start_ms, end_ms)
            self.assertTrue(report["parity_passed"], msg=str(report["mismatches"]))
            self.assertEqual(report["account_key"], "v3.5-cta-core-h1")
            self.assertEqual(report["mismatches"], [])
            self.assertGreaterEqual(report["paper_closed_count"], 1)

    def test_parity_replay_synthetic_h1_brake_and_reset_cycle_zero_mismatches(self) -> None:
        # BTC & ETH whipsaw on bar 171 (-7.59% each = -15.17% DD) -> triggers BRAKE_2_5PCT.
        # SOL enters at bar 178 while in BRAKE_2_5PCT (2.5% risk, 5.0% heat) and wins enough
        # to recover < 10% MTM DD -> resets back to NORMAL_5PCT.
        def _make_whipsaw_loss(breakout_idx: int, total_bars: int = 220, base_price: float = 100.0):
            p, s, f = _make_breakout_series(
                total_bars=total_bars, breakout_idx=breakout_idx, stop_out_idx=None, base_price=base_price
            )
            b = p[breakout_idx + 1]
            p[breakout_idx + 1] = Candle(
                b.open_time_ms,
                b.close_time_ms,
                b.open,
                b.open * 1.20,
                b.open * 0.70,
                b.open * 0.75,
                b.volume,
                b.taker_buy_volume,
            )
            return p, s, f

        btc_p, btc_s, btc_f = _make_whipsaw_loss(170, 220, 100.0)
        eth_p, eth_s, eth_f = _make_whipsaw_loss(170, 220, 200.0)
        sol_p, sol_s, sol_f = _make_breakout_series(
            total_bars=220, breakout_idx=178, stop_out_idx=198, base_price=50.0
        )
        bnb_p, bnb_s, bnb_f = _make_breakout_series(
            total_bars=220, breakout_idx=202, stop_out_idx=216, base_price=300.0
        )
        flat_p, flat_s, flat_f = _make_flat_series(total_bars=220)
        datasets = {
            "BTCUSDT": {"perp_4h": btc_p, "spot_map": {c.open_time_ms: c for c in btc_s}, "funding": btc_f},
            "ETHUSDT": {"perp_4h": eth_p, "spot_map": {c.open_time_ms: c for c in eth_s}, "funding": eth_f},
            "SOLUSDT": {"perp_4h": sol_p, "spot_map": {c.open_time_ms: c for c in sol_s}, "funding": sol_f},
            "BNBUSDT": {"perp_4h": bnb_p, "spot_map": {c.open_time_ms: c for c in bnb_s}, "funding": bnb_f},
            "XRPUSDT": {"perp_4h": flat_p, "spot_map": {c.open_time_ms: c for c in flat_s}, "funding": flat_f},
            "LINKUSDT": {"perp_4h": flat_p, "spot_map": {c.open_time_ms: c for c in flat_s}, "funding": flat_f},
        }
        start_ms = btc_p[160].close_time_ms

        # Mid-window check: after BTC/ETH losses and SOL entry, tier must be BRAKE_2_5PCT (2.5%)
        mid_report = replay_paper_vs_engine(
            datasets,
            start_ms,
            btc_p[180].close_time_ms,
            profile_name="v3.5-cta-core-h1",
        )
        self.assertTrue(mid_report["parity_passed"], msg=str(mid_report["mismatches"]))
        self.assertEqual(mid_report["mismatches"], [])
        self.assertEqual(mid_report["paper_h1_state"]["h1_tier"], H1_TIER_BRAKE)
        self.assertEqual(mid_report["paper_h1_state"]["active_risk_pct"], 2.5)
        self.assertEqual(mid_report["engine_h1_state"]["h1_tier"], H1_TIER_BRAKE)

        # Full-window check: SOL & BNB rally recovers < 10% MTM DD -> resets to NORMAL_5PCT (5.0%)
        end_report = replay_paper_vs_engine(
            datasets,
            start_ms,
            btc_p[-1].close_time_ms,
            profile_name="v3.5-cta-core-h1",
        )
        self.assertTrue(end_report["parity_passed"], msg=str(end_report["mismatches"]))
        self.assertEqual(end_report["mismatches"], [])
        self.assertGreaterEqual(end_report["paper_closed_count"], 3)
        self.assertEqual(end_report["paper_h1_state"]["h1_tier"], H1_TIER_NORMAL)
        self.assertEqual(end_report["paper_h1_state"]["active_risk_pct"], 5.0)
        self.assertEqual(end_report["engine_h1_state"]["h1_tier"], H1_TIER_NORMAL)


if __name__ == "__main__":
    unittest.main()
