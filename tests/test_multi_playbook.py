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


class TestS2PlaybookEngineAndSingleFetchRunner(unittest.TestCase):
    @staticmethod
    def _make_trend_candles(
        *,
        start_price: float = 100.0,
        n_bars: int = 190,
        breakout: bool = True,
        end_ms: int = 1_796_515_200_000,
    ):
        from engine.models import Candle

        step_ms = 4 * 3600 * 1000
        start_ms = end_ms - (n_bars - 1) * step_ms
        perp = []
        spot = []
        px = start_price
        for i in range(n_bars):
            open_ms = start_ms + i * step_ms - step_ms
            close_ms = start_ms + i * step_ms
            if i < 160:
                px = start_price * (1.0 + 0.0012 * i)
                o = px * 0.998
                h = px * 1.004
                l = px * 0.994
                vol = 1000.0
                cvd_buy = 550.0
            elif breakout and i >= n_bars - 1:
                o = px
                px = px * 1.045
                h = px * 1.005
                l = o * 0.998
                vol = 2600.0
                cvd_buy = 2100.0
            else:
                px = px * 1.0005
                o = px * 0.999
                h = px * 1.002
                l = px * 0.997
                vol = 1000.0
                cvd_buy = 560.0
            perp.append(
                Candle(
                    open_time_ms=open_ms,
                    close_time_ms=close_ms,
                    open=round(o, 4),
                    high=round(h, 4),
                    low=round(l, 4),
                    close=round(px, 4),
                    volume=vol,
                    taker_buy_volume=cvd_buy,
                )
            )
            spot.append(
                Candle(
                    open_time_ms=open_ms,
                    close_time_ms=close_ms,
                    open=round(o, 4),
                    high=round(h, 4),
                    low=round(l, 4),
                    close=round(px, 4),
                    volume=vol * 0.8,
                    taker_buy_volume=cvd_buy * 0.8,
                )
            )
        return perp, spot

    def test_btc_stepsize_and_min_notional_floors_without_rounding_risk_up(self) -> None:
        from engine.strategy.s2_playbook import compute_s2_leverage, floor_qty_to_exchange_filters

        # Exact Decimal stepSize flooring: never round up
        flt_btc = {"stepSize": "0.001", "minQty": "0.001", "minNotional": 50.0}
        qty, reason = floor_qty_to_exchange_filters(0.0019, 95000.0, flt_btc)
        self.assertIsNone(reason)
        self.assertEqual(qty, 0.001)  # floored to stepSize, NOT 0.002

        # Below min_notional ($50 for BTC) -> skip cleanly
        qty_low, reason_low = floor_qty_to_exchange_filters(0.0005, 95000.0, flt_btc)
        self.assertEqual(qty_low, 0.0)
        self.assertEqual(reason_low, "BELOW_MIN_QTY")

        qty_min_not, reason_not = floor_qty_to_exchange_filters(0.001, 45000.0, flt_btc)
        self.assertEqual(qty_min_not, 0.0)
        self.assertEqual(reason_not, "BELOW_MIN_NOTIONAL")

        # Leverage cap = 8x, liq_buffer_mult = 1.8
        lev, liq_pct = compute_s2_leverage(sl_dist=2000.0, entry=100000.0, max_leverage=8, liq_buffer_mult=1.8)
        self.assertEqual(lev, 8.0)
        self.assertGreater(liq_pct, 10.0)
        lev_wide, _ = compute_s2_leverage(sl_dist=10000.0, entry=100000.0, max_leverage=8, liq_buffer_mult=1.8)
        self.assertEqual(lev_wide, 5.0)  # floor(1 / (1.8 * 0.10)) = 5

    def test_stale_bar_and_adverse_quote_drift_fail_closed(self) -> None:
        from datetime import datetime, timezone
        from engine.execution.circuit_breaker import CircuitBreaker
        from engine.models import FundingPoint
        from engine.reporting.sheets_reporter import SheetsReporter
        from engine.strategy.playbooks import load_enabled_playbooks
        from engine.strategy.s2_playbook import process_s2_bar_cycle

        pb = [p for p in load_enabled_playbooks() if p.account_key == "cta-s2-500"][0]
        bar_close_ms = 1_796_515_200_000
        perp, spot = self._make_trend_candles(end_ms=bar_close_ms)
        funding = [FundingPoint(funding_time_ms=perp[i].close_time_ms, funding_rate=0.0001) for i in range(0, len(perp), 2)]
        datasets = {
            "BTCUSDT": {"perp": perp, "spot": spot, "spot_map": {c.open_time_ms: c for c in spot}, "funding": funding}
        }
        filters = {"BTCUSDT": {"stepSize": "0.001", "minQty": "0.001", "minNotional": 50.0}}

        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "s2.sqlite")
            try:
                cb = CircuitBreaker(db, daily_dd_limit_pct=3.0, max_consecutive_losses=3, account_key=pb.account_key)
                reporter = SheetsReporter(db)

                # 1. Stale bar (> 900s lag) must block entries
                state1 = {
                    "strategy_version": pb.account_key,
                    "mode": "PAPER",
                    "initial_equity_usdt": 500.0,
                    "equity_usdt": 500.0,
                    "peak_mtm_equity": 500.0,
                    "mtm_dd_pct": 0.0,
                    "open_positions": {},
                    "week_counts": {},
                    "closed_count": 0,
                    "closed_trades": [],
                    "last_bar_ms_by_symbol": {},
                    "liquidations_count": 0,
                }
                stale_now = datetime.fromtimestamp((bar_close_ms + 1200_000) / 1000.0, tz=timezone.utc)
                res_stale = process_s2_bar_cycle(
                    state=state1,
                    cb=cb,
                    reporter=reporter,
                    playbook=pb,
                    symbol_datasets=datasets,
                    exchange_filters=filters,
                    macro={"regime": "ALLOW", "size_multiplier": 1.0},
                    version_identity={"git_sha": "test", "code_hash": "c", "config_hash": "cfg"},
                    now_utc=stale_now,
                )
                self.assertEqual(len(res_stale["new_entries"]), 0)
                self.assertTrue(res_stale["diagnostics"]["BTCUSDT"]["blocking_reason"].startswith("STALE_BAR_MISSED_CLOSE"))

                # 2. Fresh bar but +80 bps adverse quote drift on ask must fail closed
                state2 = dict(state1)
                state2["open_positions"] = {}
                state2["last_bar_ms_by_symbol"] = {}
                fresh_now = datetime.fromtimestamp((bar_close_ms + 30_000) / 1000.0, tz=timezone.utc)
                close_px = perp[-1].close
                res_drift = process_s2_bar_cycle(
                    state=state2,
                    cb=cb,
                    reporter=reporter,
                    playbook=pb,
                    symbol_datasets=datasets,
                    exchange_filters=filters,
                    macro={"regime": "ALLOW", "size_multiplier": 1.0},
                    version_identity={"git_sha": "test", "code_hash": "c", "config_hash": "cfg"},
                    now_utc=fresh_now,
                    book_tickers={"BTCUSDT": {"bid_price": close_px * 1.007, "ask_price": close_px * 1.0085, "mid_price": close_px * 1.0078}},
                )
                self.assertEqual(len(res_drift["new_entries"]), 0)
                self.assertIn("ADVERSE_QUOTE_DRIFT_SKIP", res_drift["diagnostics"]["BTCUSDT"]["blocking_reason"])
            finally:
                db.close()

    def test_single_pass_runner_fetches_once_and_isolates_playbooks(self) -> None:
        from unittest.mock import patch
        from engine.execution import paper_loop
        from engine.models import FundingPoint

        bar_close_ms = 1_796_515_200_000
        perp, spot = self._make_trend_candles(start_price=200.0, end_ms=bar_close_ms)
        funding = [FundingPoint(funding_time_ms=perp[i].close_time_ms, funding_rate=0.0001) for i in range(0, len(perp), 2)]
        kline_calls: list[tuple[str, str]] = []

        def fake_fetch_klines(sym: str, interval: str, days: int = 35, market: str = "perp", end_time_ms: int | None = None):
            kline_calls.append((sym, market))
            return perp if market == "perp" else spot

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            old_data, old_cache, old_state_json = paper_loop.DATA_DIR, paper_loop.CACHE_DIR, paper_loop.PAPER_STATE_PATH
            paper_loop.DATA_DIR = data_dir
            paper_loop.CACHE_DIR = cache_dir
            paper_loop.PAPER_STATE_PATH = data_dir / "paper_state.json"
            try:
                with (
                    patch("engine.execution.paper_loop.fetch_klines", side_effect=fake_fetch_klines),
                    patch("engine.execution.paper_loop.fetch_funding_history", return_value=funding),
                    patch("engine.execution.paper_loop.fetch_perp_24hr_tickers", return_value={s: {"last_price": perp[-1].close, "price_change_pct_24h": 1.0} for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT")}),
                    patch("engine.execution.paper_loop.fetch_perp_book_tickers", return_value={s: {"bid_price": perp[-1].close * 0.9999, "ask_price": perp[-1].close * 1.0001, "mid_price": perp[-1].close} for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT")}),
                    patch("engine.execution.paper_loop.fetch_exchange_filters", return_value={"BTCUSDT": {"stepSize": "0.001", "minQty": "0.001", "minNotional": 50.0}}),
                    patch("engine.execution.paper_loop.require_clean_working_tree", return_value={"status": "clean"}),
                    patch("engine.execution.paper_loop.get_git_sha", return_value="testsha"),
                ):
                    summary = paper_loop.run_all_playbooks_cycle(
                        allow_dirty=True,
                        max_entry_bar_age_sec=None,
                    )
                self.assertIn("v3.5-cta-core-h1", summary["playbooks"])
                self.assertIn("cta-s2-500", summary["playbooks"])
                # Must fetch perp & spot ONCE per symbol (12 calls total across 6 shared Core-6 symbols, NOT 24!)
                self.assertEqual(len(kline_calls), 12)
                db = StateDB(data_dir / "state.sqlite")
                try:
                    s_h1 = db.load_paper_state("v3.5-cta-core-h1")
                    s_500 = db.load_paper_state("cta-s2-500")
                    self.assertIsNotNone(s_h1)
                    self.assertIsNotNone(s_500)
                    self.assertEqual(s_h1["initial_equity_usdt"], 10000.0)
                    self.assertEqual(s_500["initial_equity_usdt"], 500.0)
                    self.assertTrue((data_dir / "paper_state_cta-s2-500.json").is_file())
                    self.assertEqual(len(db.load_equity_snapshots("cta-s2-500")), 1)
                finally:
                    db.close()
            finally:
                paper_loop.DATA_DIR, paper_loop.CACHE_DIR, paper_loop.PAPER_STATE_PATH = old_data, old_cache, old_state_json

    def test_parity_replay_cta_s2_500_zero_mismatches(self) -> None:
        from engine.execution.parity_replay import replay_playbook_vs_engine
        from engine.models import FundingPoint

        perp, spot = self._make_trend_candles(start_price=200.0, n_bars=210, breakout=True)
        funding = [FundingPoint(funding_time_ms=perp[i].close_time_ms, funding_rate=0.0001) for i in range(0, len(perp), 2)]
        datasets = {
            sym: {
                "perp_4h": perp,
                "spot_map": {c.open_time_ms: c for c in spot},
                "funding": funding,
            }
            for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT")
        }
        start_ms = perp[160].close_time_ms
        end_ms = perp[-1].close_time_ms
        rep = replay_playbook_vs_engine(
            datasets,
            start_ms,
            end_ms,
            account_key="cta-s2-500",
            exchange_filters={
                "BTCUSDT": {"stepSize": "0.001", "minQty": "0.001", "minNotional": 50.0},
                "ETHUSDT": {"stepSize": "0.001", "minQty": "0.001", "minNotional": 20.0},
                "LINKUSDT": {"stepSize": "0.01", "minQty": "0.01", "minNotional": 20.0},
                "SOLUSDT": {"stepSize": "0.01", "minQty": "0.01", "minNotional": 5.0},
                "BNBUSDT": {"stepSize": "0.01", "minQty": "0.01", "minNotional": 5.0},
                "XRPUSDT": {"stepSize": "0.1", "minQty": "0.1", "minNotional": 5.0},
            },
        )
        self.assertTrue(rep["parity_passed"], rep["mismatches"])


class TestAdvisorMultiPlaybookAndTelegram(unittest.TestCase):
    def test_readonly_core_reader_strictly_isolates_500_from_primary(self) -> None:
        from advisor.storage import ReadOnlyCoreReader

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            state_path = data_dir / "state.sqlite"
            sdb = StateDB(state_path)
            sdb.save_paper_state(
                {
                    "strategy_version": "v3.5-cta-core-h1",
                    "mode": "PAPER",
                    "initial_equity_usdt": 10000.0,
                    "equity_usdt": 10200.0,
                    "open_positions": {},
                    "closed_trades": [],
                },
                account_key="v3.5-cta-core-h1",
            )
            sdb.get_or_init_daily_state("2026-12-06", 10200.0, account_key="v3.5-cta-core-h1")
            sdb.update_daily_state("2026-12-06", -400.0, 3, True, "H1_DAILY_LOCK", account_key="v3.5-cta-core-h1")
            sdb.close()

            reader = ReadOnlyCoreReader(state_path, core_data_dir=data_dir)
            snap_500 = reader.load_snapshot(account_key="cta-s2-500", default_equity=500.0)
            self.assertEqual(snap_500.equity_usdt, 500.0)
            self.assertFalse(snap_500.cb_locked)
            self.assertEqual(len(snap_500.open_positions), 0)

            book_500 = reader.load_open_book_state(account_key="cta-s2-500")
            self.assertTrue(book_500["healthy"])
            self.assertEqual(book_500["open_positions"], [])

    def test_open_book_watcher_silent_seed_and_playbook_prefixes(self) -> None:
        from engine.strategy.playbooks import load_enabled_playbooks
        from advisor.open_book_watcher import OpenBookWatcher
        from advisor.storage import AdvisorDB, OPEN_BOOK_WATCHER_KV_KEY, ReadOnlyCoreReader

        playbooks = load_enabled_playbooks(Path(__file__).resolve().parent.parent)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "state.sqlite"
            sdb = StateDB(state_path)
            try:
                sdb.save_paper_state(
                    {
                        "strategy_version": "v3.5-cta-core-h1",
                        "mode": "PAPER",
                        "initial_equity_usdt": 10000.0,
                        "equity_usdt": 10000.0,
                        "open_positions": {},
                        "closed_trades": [],
                    },
                    account_key="v3.5-cta-core-h1",
                )
                # Pre-seed cta-s2-500 with an already-open SOLUSDT position BEFORE watcher first sees cta-s2-500
                sdb.save_paper_state(
                    {
                        "strategy_version": "cta-s2-500",
                        "mode": "PAPER",
                        "initial_equity_usdt": 500.0,
                        "equity_usdt": 500.0,
                        "open_positions": {
                            "SOLUSDT": {
                                "symbol": "SOLUSDT",
                                "sleeve": "CTA",
                                "tier": "CORE",
                                "direction": "LONG",
                                "leverage": 7.0,
                                "margin_allocated_usdt": 30.0,
                                "opened_at_ms": 1_796_100_000_000,
                                "entry": 200.0,
                                "extreme": 202.0,
                                "qty": 1.0,
                                "notional": 200.0,
                                "risk_usdt": 7.5,
                                "trail_stop": 192.5,
                                "legs_filled": 1,
                            }
                        },
                        "closed_trades": [],
                    },
                    account_key="cta-s2-500",
                )
            finally:
                sdb.close()

            db = AdvisorDB(root / "advisor.sqlite")
            try:
                sent: list[tuple[str, str]] = []

                class _Bot:
                    def send_message(self, cid: str, txt: str) -> str:
                        sent.append((cid, txt))
                        return f"m-{len(sent)}"

                # Pre-existing initialized KV state from before cta-s2-500 existed!
                from datetime import datetime, timezone
                db.set_kv(
                    OPEN_BOOK_WATCHER_KV_KEY,
                    {
                        "initialized": True,
                        "seeded_account_keys": ["v3.5-cta-core-h1"],
                        "core_open": {},
                        "core_closed_ids": [],
                        "advisor_open": {},
                        "advisor_closed_ids": [],
                        "playbooks": {"v3.5-cta-core-h1": {"open": {}, "closed_ids": []}},
                    },
                    datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc),
                )

                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(state_path),
                    bot_client=_Bot(),
                    allowed_user_id="123456",
                    playbooks=playbooks,
                )
                # Poll 1: cta-s2-500 joins -> silent first-run seed! Zero backlog DMs!
                ev_seed = watcher.poll_once()
                self.assertEqual(ev_seed, [])
                self.assertEqual(sent, [])

                # Poll 2: Open new ETHUSDT on cta-s2-500 and XRPUSDT on v3.5-cta-core-h1
                sdb = StateDB(state_path)
                try:
                    sdb.save_paper_state(
                        {
                            "strategy_version": "cta-s2-500",
                            "mode": "PAPER",
                            "initial_equity_usdt": 500.0,
                            "equity_usdt": 500.0,
                            "open_positions": {
                                "SOLUSDT": {
                                    "symbol": "SOLUSDT",
                                    "sleeve": "CTA",
                                    "tier": "CORE",
                                    "direction": "LONG",
                                    "leverage": 7.0,
                                    "margin_allocated_usdt": 30.0,
                                    "opened_at_ms": 1_796_100_000_000,
                                    "entry": 200.0,
                                    "extreme": 202.0,
                                    "qty": 1.0,
                                    "notional": 200.0,
                                    "risk_usdt": 7.5,
                                    "trail_stop": 192.5,
                                    "legs_filled": 1,
                                },
                                "ETHUSDT": {
                                    "symbol": "ETHUSDT",
                                    "sleeve": "CTA",
                                    "tier": "CORE",
                                    "direction": "LONG",
                                    "leverage": 8.0,
                                    "margin_allocated_usdt": 25.0,
                                    "opened_at_ms": 1_796_200_000_000,
                                    "entry": 3500.0,
                                    "extreme": 3520.0,
                                    "qty": 0.05,
                                    "notional": 175.0,
                                    "risk_usdt": 7.5,
                                    "trail_stop": 3350.0,
                                    "legs_filled": 1,
                                },
                            },
                            "closed_trades": [],
                        },
                        account_key="cta-s2-500",
                    )
                    sdb.save_paper_state(
                        {
                            "strategy_version": "v3.5-cta-core-h1",
                            "mode": "PAPER",
                            "initial_equity_usdt": 10000.0,
                            "equity_usdt": 10000.0,
                            "open_positions": {
                                "XRPUSDT": {
                                    "symbol": "XRPUSDT",
                                    "sleeve": "CTA",
                                    "tier": "CORE",
                                    "direction": "SHORT",
                                    "leverage": 7.0,
                                    "margin_allocated_usdt": 150.0,
                                    "opened_at_ms": 1_796_200_000_000,
                                    "entry": 0.7859,
                                    "extreme": 0.7500,
                                    "qty": 1400.0,
                                    "notional": 1100.26,
                                    "risk_usdt": 150.0,
                                    "trail_stop": 0.7611,
                                    "legs_filled": 1,
                                }
                            },
                            "closed_trades": [],
                        },
                        account_key="v3.5-cta-core-h1",
                    )
                finally:
                    sdb.close()

                ev_new = watcher.poll_once()
                self.assertEqual(len(ev_new), 2)
                texts = [m for _, m in sent]
                self.assertTrue(any("[Core H1 · $10k]" in t and "XRPUSDT" in t for t in texts))
                self.assertTrue(any("[CTA S2 · $500]" in t and "ETHUSDT" in t for t in texts))
            finally:
                db.close()

    def test_brief_builder_and_report_filter_commands(self) -> None:
        from datetime import datetime, timezone
        from advisor.brief_builder import PreNycBriefBuilder
        from advisor.config import AdvisorConfig
        from advisor.ingestors.telegram_bot import DropBoxBotService
        from advisor.models import SymbolMarketSnapshot
        from advisor.storage import AdvisorDB, ReadOnlyCoreReader

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "state.sqlite"
            sdb = StateDB(state_path)
            try:
                sdb.save_paper_state(
                    {
                        "strategy_version": "v3.5-cta-core-h1",
                        "mode": "PAPER",
                        "initial_equity_usdt": 10000.0,
                        "equity_usdt": 10485.2,
                        "open_positions": {
                            "XRPUSDT": {
                                "symbol": "XRPUSDT",
                                "sleeve": "CTA",
                                "direction": "SHORT",
                                "leverage": 7.0,
                                "margin_allocated_usdt": 150.0,
                                "opened_at_ms": 1_796_200_000_000,
                                "entry": 0.7859,
                                "extreme": 0.7500,
                                "qty": 1400.0,
                                "notional": 1100.26,
                                "risk_usdt": 150.0,
                                "trail_stop": 0.7611,
                                "legs_filled": 1,
                            }
                        },
                        "closed_trades": [],
                    },
                    account_key="v3.5-cta-core-h1",
                )
                sdb.save_paper_state(
                    {
                        "strategy_version": "cta-s2-500",
                        "mode": "PAPER",
                        "initial_equity_usdt": 500.0,
                        "equity_usdt": 542.6,
                        "open_positions": {
                            "ETHUSDT": {
                                "symbol": "ETHUSDT",
                                "sleeve": "CTA",
                                "direction": "LONG",
                                "leverage": 8.0,
                                "margin_allocated_usdt": 30.0,
                                "opened_at_ms": 1_796_200_000_000,
                                "entry": 3400.0,
                                "extreme": 3450.0,
                                "qty": 0.06,
                                "notional": 204.0,
                                "risk_usdt": 7.5,
                                "trail_stop": 3320.0,
                                "legs_filled": 2,
                            }
                        },
                        "closed_trades": [],
                    },
                    account_key="cta-s2-500",
                )
            finally:
                sdb.close()

            class _FakeMarket:
                def get_macro_evaluation(self, **kwargs):
                    return {"regime": "ALLOW", "size_multiplier": 1.0, "next_event": None}

                def get_symbol_context(self, sym: str, **kwargs):
                    return SymbolMarketSnapshot(
                        symbol=sym,
                        live_price=100.0,
                        change_24h_pct=1.0,
                        ema50_4h=99.0,
                        ema150_4h=95.0,
                        trend_4h="BULL",
                        atr14_4h_pct=2.0,
                        ema20_1h=99.5,
                        ema50_1h=98.0,
                        rsi14_1h=55.0,
                        trend_1h="BULL",
                        funding_rate_8h=0.0001,
                        fr_z=0.1,
                        oi_change_24h_pct=2.0,
                        as_of_utc="2026-12-06T12:00:00+00:00",
                    )

            db = AdvisorDB(root / "advisor.sqlite")
            try:
                repo_root = Path(__file__).resolve().parent.parent
                builder = PreNycBriefBuilder(
                    db=db,
                    core_reader=ReadOnlyCoreReader(state_path, core_data_dir=root),
                    market_provider=_FakeMarket(),
                    repo_root=repo_root,
                )
                full_text = builder.build(now_utc=datetime(2026, 12, 6, 12, 15, tzinfo=timezone.utc)).rendered_text
                self.assertIn("[Core H1 · $10k]", full_text)
                self.assertIn("[CTA S2 · $500]", full_text)
                self.assertIn("XRPUSDT SHORT", full_text)
                self.assertIn("ETHUSDT LONG", full_text)

                only_500 = builder.build(
                    now_utc=datetime(2026, 12, 6, 12, 15, tzinfo=timezone.utc),
                    playbook_filter="500",
                ).rendered_text
                self.assertIn("[CTA S2 · $500]", only_500)
                self.assertNotIn("[Core H1 · $10k]", only_500)
                self.assertNotIn("XRPUSDT SHORT", only_500)

                sent: list[tuple[str, str]] = []

                class _Bot:
                    def send_message(self, cid: str, txt: str) -> str:
                        sent.append((cid, txt))
                        return "m1"

                cfg = AdvisorConfig(
                    repo_root=repo_root,
                    advisor_db_path=root / "advisor.sqlite",
                    state_db_path=state_path,
                    core_data_dir=root,
                    calendar_path=repo_root / "config" / "macro_calendar.json",
                    bot_token="fake",
                    allowed_user_id="123456",
                    gemini_api_key="",
                    llm_model="gemini-3.5-flash-lite",
                    llm_daily_cap=60,
                    chat_hourly_cap=10,
                    telethon_api_id=None,
                    telethon_api_hash="",
                    telethon_session_path=root / "t.session",
                    watch_chat_ids=(),
                    brief_time_ict="19:15",
                )
                svc = DropBoxBotService(
                    config=cfg,
                    db=db,
                    bot_client=_Bot(),
                    core_reader=ReadOnlyCoreReader(state_path, core_data_dir=root),
                    market_provider=_FakeMarket(),
                    brief_runner=lambda flt=None, on_demand=False: builder.build(
                        playbook_filter=flt, on_demand=on_demand
                    ).rendered_text,
                )
                svc.handle_update({"update_id": 1, "message": {"message_id": 1, "from": {"id": 123456}, "chat": {"id": 123456}, "text": "report s2"}})
                svc.handle_update({"update_id": 2, "message": {"message_id": 2, "from": {"id": 123456}, "chat": {"id": 123456}, "text": "/report h1"}})
                svc.handle_update({"update_id": 3, "message": {"message_id": 3, "from": {"id": 123456}, "chat": {"id": 123456}, "text": "REPORT"}})
                svc.handle_update({"update_id": 4, "message": {"message_id": 4, "from": {"id": 123456}, "chat": {"id": 123456}, "text": "/report 500"}})
                self.assertEqual(len(sent), 4)
                self.assertIn("[CTA S2 · $500]", sent[0][1])
                self.assertNotIn("[Core H1 · $10k]", sent[0][1])
                self.assertIn("[Core H1 · $10k]", sent[1][1])
                self.assertNotIn("[CTA S2 · $500]", sent[1][1])
                for _, body in sent:
                    self.assertIn("📊 ON-DEMAND REPORT ·", body)
                    self.assertIn("1. MARKET ANALYSIS", body)
                    self.assertIn("2. THE PLAY", body)
                    self.assertIn("3. THE PLAN", body)
                    self.assertIn("4. CURRENT ENTRY", body)
                    self.assertNotIn("|", body)
                    self.assertNotIn("ACTIVE DROP-BOX INTEL", body)
                # On-demand report MUST NOT touch advisor_briefs (persist=False)
                self.assertIsNone(db.get_latest_brief())
                self.assertFalse(db.has_sent_brief("2026-12-06"))

                # ADVISOR_OWNER_CHAT_ID alias works when ADVISOR_ALLOWED_TELEGRAM_USER_ID is unset
                from advisor.config import load_config
                alias_cfg = load_config(env={"ADVISOR_OWNER_CHAT_ID": "777888"}, repo_root=repo_root)
                self.assertEqual(alias_cfg.allowed_user_id, "777888")
            finally:
                db.close()


class TestSamplePlaybooksSeeder(unittest.TestCase):
    def test_safety_guard_refuses_primary_repo_data_dir(self) -> None:
        from scripts.sample_playbooks_data import validate_worktree_target

        with self.assertRaises(ValueError):
            validate_worktree_target(Path(r"C:\Users\Admin\AIOS\btc-perp-aios\data\state.sqlite"))

    def test_seed_and_clear_lifecycle_inside_isolated_dir(self) -> None:
        import json
        import sqlite3
        from scripts.sample_playbooks_data import clear_sample_data, seed_sample_data

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            summary = seed_sample_data(data_dir, allow_temp_dir=True)
            self.assertEqual(summary["bars_per_playbook"], 84)
            state_db = data_dir / "state.sqlite"
            self.assertTrue(state_db.is_file())
            self.assertTrue((data_dir / "paper_state_cta-s2-500.json").is_file())
            self.assertTrue((data_dir / "paper_state_v3.5-cta-core-h1.json").is_file())

            conn = sqlite3.connect(str(state_db))
            conn.row_factory = sqlite3.Row
            try:
                h1_snaps = conn.execute(
                    "SELECT COUNT(*) AS n FROM paper_equity_snapshots WHERE account_key='v3.5-cta-core-h1' AND is_sample=1"
                ).fetchone()["n"]
                s2_snaps = conn.execute(
                    "SELECT COUNT(*) AS n FROM paper_equity_snapshots WHERE account_key='cta-s2-500' AND is_sample=1"
                ).fetchone()["n"]
                self.assertEqual(h1_snaps, 84)
                self.assertEqual(s2_snaps, 84)

                h1_latest = conn.execute(
                    "SELECT mtm_equity_usdt, mtm_dd_pct FROM paper_equity_snapshots WHERE account_key='v3.5-cta-core-h1' ORDER BY bar_close_ms DESC LIMIT 1"
                ).fetchone()
                self.assertAlmostEqual(float(h1_latest["mtm_equity_usdt"]), 10485.20, places=2)
                self.assertAlmostEqual(float(h1_latest["mtm_dd_pct"]), 3.10, places=2)

                h1_trades = conn.execute(
                    "SELECT COUNT(*) AS n FROM paper_trades WHERE account_key='v3.5-cta-core-h1'"
                ).fetchone()["n"]
                h1_pos = conn.execute(
                    "SELECT * FROM paper_positions WHERE account_key='v3.5-cta-core-h1'"
                ).fetchall()
                self.assertEqual(h1_trades, 8)
                self.assertEqual(len(h1_pos), 1)
                self.assertEqual(h1_pos[0]["symbol"], "XRPUSDT")
                self.assertEqual(h1_pos[0]["direction"], "SHORT")
                self.assertAlmostEqual(float(h1_pos[0]["entry"]), 0.7859, places=4)
                self.assertAlmostEqual(float(h1_pos[0]["trail_stop"]), 0.7611, places=4)

                s2_latest = conn.execute(
                    "SELECT mtm_equity_usdt, mtm_dd_pct FROM paper_equity_snapshots WHERE account_key='cta-s2-500' ORDER BY bar_close_ms DESC LIMIT 1"
                ).fetchone()
                self.assertAlmostEqual(float(s2_latest["mtm_equity_usdt"]), 542.60, places=2)
                self.assertAlmostEqual(float(s2_latest["mtm_dd_pct"]), 4.20, places=2)

                s2_trades = conn.execute(
                    "SELECT COUNT(*) AS n FROM paper_trades WHERE account_key='cta-s2-500'"
                ).fetchone()["n"]
                s2_pos = conn.execute(
                    "SELECT symbol, direction, legs_filled FROM paper_positions WHERE account_key='cta-s2-500' ORDER BY symbol"
                ).fetchall()
                s2_audit = conn.execute(
                    "SELECT liquidations_count, filter_skips_json FROM paper_bar_audits WHERE account_key='cta-s2-500' ORDER BY bar_close_ms DESC LIMIT 1"
                ).fetchone()
                self.assertEqual(s2_trades, 6)
                self.assertEqual(len(s2_pos), 2)
                self.assertEqual(s2_pos[0]["symbol"], "ETHUSDT")
                self.assertEqual(int(s2_pos[0]["legs_filled"]), 2)
                self.assertEqual(s2_pos[1]["symbol"], "SOLUSDT")
                self.assertEqual(int(s2_pos[1]["legs_filled"]), 1)
                self.assertEqual(int(s2_audit["liquidations_count"]), 0)
                self.assertEqual(json.loads(s2_audit["filter_skips_json"]).get("BTCUSDT"), 1)
            finally:
                conn.close()

            cleared = clear_sample_data(data_dir, allow_temp_dir=True)
            self.assertEqual(cleared["remaining_sample_rows"], 0)
            self.assertFalse((data_dir / "paper_state_cta-s2-500.json").exists())
            self.assertFalse((data_dir / "paper_state_v3.5-cta-core-h1.json").exists())


class TestReviewAuditRegressions(unittest.TestCase):
    def test_liquidation_kill_switch_persists_across_reload_and_cycles(self) -> None:
        from datetime import datetime, timezone
        from engine.execution.circuit_breaker import CircuitBreaker
        from engine.models import Candle
        from engine.reporting.sheets_reporter import SheetsReporter
        from engine.storage.db import StateDB
        from engine.strategy.playbooks import load_enabled_playbooks
        from engine.strategy.s2_playbook import process_s2_bar_cycle

        s2_pb = next(p for p in load_enabled_playbooks() if p.account_key == "cta-s2-500")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = StateDB(root / "state.sqlite")
            try:
                perp, spot = TestS2PlaybookEngineAndSingleFetchRunner._make_trend_candles(
                    start_price=200.0, n_bars=190, breakout=True, end_ms=1_796_515_200_000
                )
                bar_close_ms = perp[-1].close_time_ms
                # Replace final bar with a severe low spike below est_liq_price (175.0)
                last = perp[-1]
                perp[-1] = Candle(
                    open_time_ms=last.open_time_ms,
                    close_time_ms=last.close_time_ms,
                    open=last.open,
                    high=last.high,
                    low=165.0,
                    close=170.0,
                    volume=last.volume,
                    taker_buy_volume=last.taker_buy_volume,
                )
                state = {
                    "strategy_version": "cta-s2-500",
                    "mode": "PAPER",
                    "initial_equity_usdt": 500.0,
                    "equity_usdt": 500.0,
                    "peak_mtm_equity": 500.0,
                    "mtm_dd_pct": 0.0,
                    "open_positions": {
                        "SOLUSDT": {
                            "symbol": "SOLUSDT",
                            "sleeve": "CTA",
                            "tier": "CORE",
                            "direction": "LONG",
                            "leverage": 8.0,
                            "margin_allocated_usdt": 50.0,
                            "est_liq_price": 175.0,
                            "opened_at_ms": bar_close_ms - 4 * 3600 * 1000,
                            "entry": 200.0,
                            "extreme": 202.0,
                            "qty": 2.0,
                            "notional": 400.0,
                            "risk_usdt": 7.5,
                            "trail_stop": 188.0,
                            "funding_pnl": 0.0,
                            "legs_filled": 1,
                            "pending_legs": [],
                        }
                    },
                    "closed_trades": [],
                    "closed_count": 0,
                    "last_bar_ms_by_symbol": {"SOLUSDT": bar_close_ms - 4 * 3600 * 1000},
                    "week_counts": {},
                    "version_identity": {},
                }
                cb = CircuitBreaker(db, daily_dd_limit_pct=3.0, max_consecutive_losses=3, account_key="cta-s2-500")
                reporter = SheetsReporter(db)
                datasets = {
                    "SOLUSDT": {"perp": perp, "spot": spot, "funding": []},
                    "ETHUSDT": {
                        "perp": TestS2PlaybookEngineAndSingleFetchRunner._make_trend_candles(
                            start_price=200.0, n_bars=190, breakout=True, end_ms=bar_close_ms
                        )[0],
                        "spot": TestS2PlaybookEngineAndSingleFetchRunner._make_trend_candles(
                            start_price=200.0, n_bars=190, breakout=True, end_ms=bar_close_ms
                        )[1],
                        "funding": [],
                    },
                }
                now_utc = datetime.fromtimestamp(bar_close_ms / 1000.0, tz=timezone.utc)
                res1 = process_s2_bar_cycle(
                    state=state,
                    cb=cb,
                    reporter=reporter,
                    playbook=s2_pb,
                    symbol_datasets=datasets,
                    exchange_filters=None,
                    macro={"regime": "ALLOW", "size_multiplier": 1.0},
                    version_identity={},
                    now_utc=now_utc,
                    book_tickers={
                        "SOLUSDT": {"bid_price": 170.0, "ask_price": 170.1},
                        "ETHUSDT": {"bid_price": datasets["ETHUSDT"]["perp"][-1].close, "ask_price": datasets["ETHUSDT"]["perp"][-1].close * 1.0002},
                    },
                )
                self.assertEqual(res1["soak_status"], "KILL_TRIGGERED")
                self.assertEqual(res1["liquidations_count"], 1)
                db.save_paper_state(state, account_key="cta-s2-500")

                # Re-load on next bar: liquidations_count must persist and keep KILL_TRIGGERED
                reloaded = db.load_paper_state(account_key="cta-s2-500")
                self.assertIsNotNone(reloaded)
                self.assertEqual(reloaded["liquidations_count"], 1)

                next_ms = bar_close_ms + 4 * 3600 * 1000
                eth_p2, eth_s2 = TestS2PlaybookEngineAndSingleFetchRunner._make_trend_candles(
                    start_price=200.0, n_bars=190, breakout=True, end_ms=next_ms
                )
                res2 = process_s2_bar_cycle(
                    state=reloaded,
                    cb=cb,
                    reporter=reporter,
                    playbook=s2_pb,
                    symbol_datasets={"ETHUSDT": {"perp": eth_p2, "spot": eth_s2, "funding": []}},
                    exchange_filters=None,
                    macro={"regime": "ALLOW", "size_multiplier": 1.0},
                    version_identity={},
                    now_utc=datetime.fromtimestamp(next_ms / 1000.0, tz=timezone.utc),
                    book_tickers={
                        "ETHUSDT": {"bid_price": eth_p2[-1].close, "ask_price": eth_p2[-1].close * 1.0002},
                    },
                )
                self.assertEqual(res2["soak_status"], "KILL_TRIGGERED")
                self.assertEqual(res2["liquidations_count"], 1)
                self.assertEqual(res2["new_entries"], [])
            finally:
                db.close()

    def test_missing_book_ticker_and_short_adverse_drift_fail_closed(self) -> None:
        from datetime import datetime, timezone
        from engine.execution.circuit_breaker import CircuitBreaker
        from engine.reporting.sheets_reporter import SheetsReporter
        from engine.storage.db import StateDB
        from engine.strategy.playbooks import load_enabled_playbooks
        from engine.strategy.s2_playbook import process_s2_bar_cycle

        s2_pb = next(p for p in load_enabled_playbooks() if p.account_key == "cta-s2-500")
        perp, spot = TestS2PlaybookEngineAndSingleFetchRunner._make_trend_candles(
            start_price=200.0, n_bars=190, breakout=True, end_ms=1_796_515_200_000
        )
        bar_close_ms = perp[-1].close_time_ms
        now_utc = datetime.fromtimestamp(bar_close_ms / 1000.0, tz=timezone.utc)

        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                state = {
                    "strategy_version": "cta-s2-500",
                    "mode": "PAPER",
                    "initial_equity_usdt": 500.0,
                    "equity_usdt": 500.0,
                    "peak_mtm_equity": 500.0,
                    "mtm_dd_pct": 0.0,
                    "open_positions": {},
                    "closed_trades": [],
                    "closed_count": 0,
                    "last_bar_ms_by_symbol": {},
                    "week_counts": {},
                    "version_identity": {},
                }
                cb = CircuitBreaker(db, daily_dd_limit_pct=3.0, max_consecutive_losses=3, account_key="cta-s2-500")
                reporter = SheetsReporter(db)
                res = process_s2_bar_cycle(
                    state=state,
                    cb=cb,
                    reporter=reporter,
                    playbook=s2_pb,
                    symbol_datasets={"ETHUSDT": {"perp": perp, "spot": spot, "funding": []}},
                    exchange_filters=None,
                    macro={"regime": "ALLOW", "size_multiplier": 1.0},
                    version_identity={},
                    now_utc=now_utc,
                    book_tickers={},
                )
                self.assertEqual(res["new_entries"], [])
                self.assertEqual(
                    res["diagnostics"]["ETHUSDT"]["blocking_reason"],
                    "MISSING_LIVE_BOOK_TICKER_SKIP",
                )
            finally:
                db.close()

    def test_legacy_cycles_migration_preserves_strategy_version_account_key(self) -> None:
        import sqlite3
        from engine.storage.db import StateDB

        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.sqlite"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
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
                INSERT INTO paper_cycles VALUES (
                    1, '2026-10-01T00:00:00+00:00', 'v3.2-cta-core', 'abc', 'clean', 0,
                    'cfg', 'cod', 9850.0, 'ALLOW', 0, 0, 0, 1, '[]'
                );
                """
            )
            conn.commit()
            conn.close()

            sdb = StateDB(db_path)
            try:
                row = sdb.conn.execute("SELECT account_key FROM paper_cycles WHERE id=1").fetchone()
                self.assertEqual(row["account_key"], "v3.2-cta-core")
                self.assertEqual(len(sdb.load_equity_snapshots("v3.2-cta-core")), 1)
                self.assertEqual(len(sdb.load_equity_snapshots("v3.5-cta-core-h1")), 0)
            finally:
                sdb.close()

    def test_open_book_watcher_legacy_kv_upgrade_and_stale_seed(self) -> None:
        from datetime import datetime, timezone
        from advisor.open_book_watcher import OpenBookWatcher
        from advisor.storage import AdvisorDB, OPEN_BOOK_WATCHER_KV_KEY, ReadOnlyCoreReader
        from engine.storage.db import StateDB
        from engine.strategy.playbooks import load_enabled_playbooks

        playbooks = load_enabled_playbooks()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "state.sqlite"
            sdb = StateDB(state_path)
            try:
                # Primary has 0 positions initially; secondary has a stale-bar audit already logged
                sdb.save_paper_state(
                    {"strategy_version": "v3.5-cta-core-h1", "initial_equity_usdt": 10000.0, "equity_usdt": 10000.0, "open_positions": {}, "closed_trades": []},
                    account_key="v3.5-cta-core-h1",
                )
                sdb.save_paper_state(
                    {"strategy_version": "cta-s2-500", "initial_equity_usdt": 500.0, "equity_usdt": 500.0, "open_positions": {}, "closed_trades": []},
                    account_key="cta-s2-500",
                )
                sdb.record_bar_audit(
                    account_key="cta-s2-500",
                    scanned_at_utc="2026-12-06T04:00:00+00:00",
                    bar_close_ms=1_796_200_000_000,
                    strategy_version="cta-s2-500",
                    macro_regime="ALLOW",
                    cb_locked=False,
                    cb_reason=None,
                    soak_status="PASS",
                    liquidations_count=0,
                    diagnostics={"BTCUSDT": {"blocking_reason": "STALE_BAR_MISSED_CLOSE (22m old)", "bar_close_ms": 1_796_200_000_000}},
                )
            finally:
                sdb.close()

            db = AdvisorDB(root / "advisor.sqlite")
            try:
                sent: list[tuple[str, str]] = []

                class _Bot:
                    def send_message(self, cid: str, txt: str) -> str:
                        sent.append((cid, txt))
                        return f"m-{len(sent)}"

                # Pre-multi-playbook legacy KV without seeded_account_keys
                db.set_kv(
                    OPEN_BOOK_WATCHER_KV_KEY,
                    {
                        "initialized": True,
                        "core_open": {},
                        "core_closed_ids": [],
                        "advisor_open": {},
                        "advisor_closed_ids": [],
                    },
                    datetime(2026, 12, 6, 4, 0, tzinfo=timezone.utc),
                )

                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(state_path),
                    bot_client=_Bot(),
                    allowed_user_id="123456",
                    playbooks=playbooks,
                )
                # Poll 1: upgrades legacy H1 KV + silently seeds cta-s2-500 (INCLUDING its stale skip!)
                self.assertEqual(watcher.poll_once(), [])
                self.assertEqual(sent, [])

                # Poll 2: H1 opens XRPUSDT SHORT -> MUST fire (was NOT re-seeded!) and cta-s2-500 stale skip stays silent
                sdb = StateDB(state_path)
                try:
                    sdb.save_paper_state(
                        {
                            "strategy_version": "v3.5-cta-core-h1",
                            "initial_equity_usdt": 10000.0,
                            "equity_usdt": 10000.0,
                            "open_positions": {
                                "XRPUSDT": {
                                    "symbol": "XRPUSDT",
                                    "sleeve": "CTA",
                                    "tier": "CORE",
                                    "direction": "SHORT",
                                    "leverage": 7.0,
                                    "margin_allocated_usdt": 485.0,
                                    "opened_at_ms": 1_796_250_000_000,
                                    "entry": 0.7859,
                                    "extreme": 0.78,
                                    "qty": 4140.0,
                                    "notional": 3253.0,
                                    "risk_usdt": 500.0,
                                    "trail_stop": 0.7611,
                                    "legs_filled": 1,
                                }
                            },
                            "closed_trades": [],
                        },
                        account_key="v3.5-cta-core-h1",
                    )
                finally:
                    sdb.close()

                ev2 = watcher.poll_once()
                self.assertEqual(len(ev2), 1)
                self.assertEqual(ev2[0].account_key, "v3.5-cta-core-h1")
                self.assertEqual(ev2[0].event_type, "OPENED")
                self.assertIn("[Core H1 · $10k]", sent[0][1])
            finally:
                db.close()

    def test_playbook_telemetry_preserves_zero_mtm_dd_on_peak_recovery(self) -> None:
        from advisor.storage import ReadOnlyCoreReader
        from engine.storage.db import StateDB

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.sqlite"
            sdb = StateDB(state_path)
            try:
                sdb.save_paper_state(
                    {
                        "strategy_version": "cta-s2-500",
                        "initial_equity_usdt": 500.0,
                        "equity_usdt": 550.0,
                        "peak_mtm_equity": 550.0,
                        "mtm_dd_pct": 6.5,
                        "open_positions": {},
                        "closed_trades": [],
                    },
                    account_key="cta-s2-500",
                )
                sdb.record_equity_snapshot(
                    account_key="cta-s2-500",
                    scanned_at_utc="2026-12-06T08:00:00+00:00",
                    bar_close_ms=1_796_200_000_000,
                    equity_usdt=550.0,
                    mtm_equity_usdt=550.0,
                    peak_mtm_equity=550.0,
                    mtm_dd_pct=0.0,
                    open_positions_count=0,
                    closed_count=1,
                )
            finally:
                sdb.close()

            tel = ReadOnlyCoreReader(state_path).load_playbook_telemetry("cta-s2-500", initial_equity=500.0)
            self.assertEqual(tel["mtm_dd_pct"], 0.0)


if __name__ == "__main__":
    unittest.main()
