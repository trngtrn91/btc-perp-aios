from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from engine.backtest import basket_4h
from engine.backtest.basket_4h import (
    DATA_DIR as REPO_DATA_DIR,
    UNIVERSE,
    build_canonical_basket_config,
    load_4h_symbol,
    simulate_portfolio,
)
from engine.execution import paper_loop
from engine.execution.circuit_breaker import CircuitBreaker
from engine.execution.parity_replay import replay_paper_vs_engine
from engine.learning.governance import compute_config_hash
from engine.models import Candle, FundingPoint
from engine.reporting.sheets_reporter import SheetsReporter
from engine.storage.atomic import atomic_write_json, atomic_write_text
from engine.storage.db import StateDB
from engine.storage.locks import LockAcquisitionError, execution_lock
from engine.strategy.profiles import get_strategy_profile

BAR_MS = 14_400_000


def _make_breakout_series(
    *,
    start_open_ms: int = 1_760_000_000_000,
    total_bars: int = 200,
    breakout_idx: int = 180,
    stop_out_idx: int | None = 186,
    base_price: float = 100.0,
) -> tuple[list[Candle], list[Candle], list[FundingPoint]]:
    """
    Deterministic synthetic 4H perp + spot + funding series:
    - Bars 0..159: uptrend so EMA50 > EMA150.
    - Bars 160..breakout_idx-1: bounded oscillation so StochRSI is NOT pinned >= 95.
    - Bar `breakout_idx`: high-volume breakout above 24-bar high & 7d VAH with positive spot CVD.
    - Subsequent bars rise to trigger pyramid Leg 2 / Leg 3, then optionally drop to stop out.
    """
    perp: list[Candle] = []
    spot: list[Candle] = []
    funding: list[FundingPoint] = []
    px = base_price

    for i in range(total_bars):
        open_ms = start_open_ms + i * BAR_MS
        close_ms = open_ms + BAR_MS - 1

        if i < 155:
            o = px
            c = px * 1.003
            h = c * 1.001
            l = o * 0.999
            vol = 1000.0
            tbv = 560.0
        elif i < breakout_idx:
            # Oscillate slightly around current plateau to reset StochRSI & define clean 24-bar high
            step = -0.002 if (i % 2 == 0) else 0.0015
            o = px
            c = px * (1.0 + step)
            h = max(o, c) * 1.001
            l = min(o, c) * 0.999
            vol = 900.0
            tbv = 480.0
        elif i == breakout_idx:
            recent_hi = max(b.high for b in perp[i - 24 : i])
            o = px
            c = recent_hi * 1.035
            h = c * 1.002
            l = o * 0.998
            vol = 2500.0
            tbv = 1900.0
        elif stop_out_idx is not None and i >= stop_out_idx:
            o = px
            c = px * 0.88
            h = o * 1.001
            l = c * 0.995
            vol = 1500.0
            tbv = 400.0
        else:
            # Rally strongly after breakout to trigger pyramid adds
            o = px
            c = px * 1.03
            h = c * 1.005
            l = o * 0.999
            vol = 1300.0
            tbv = 800.0

        perp.append(
            Candle(
                open_time_ms=open_ms,
                close_time_ms=close_ms,
                open=o,
                high=h,
                low=l,
                close=c,
                volume=vol,
                taker_buy_volume=tbv,
            )
        )
        spot.append(
            Candle(
                open_time_ms=open_ms,
                close_time_ms=close_ms,
                open=o,
                high=h,
                low=l,
                close=c,
                volume=vol,
                taker_buy_volume=tbv,
            )
        )
        if i % 2 == 0:
            funding.append(FundingPoint(funding_time_ms=close_ms, funding_rate=0.0001))
        px = c

    return perp, spot, funding


def _make_flat_series(
    *,
    start_open_ms: int = 1_760_000_000_000,
    total_bars: int = 200,
    base_price: float = 500.0,
) -> tuple[list[Candle], list[Candle], list[FundingPoint]]:
    perp: list[Candle] = []
    spot: list[Candle] = []
    funding: list[FundingPoint] = []
    for i in range(total_bars):
        open_ms = start_open_ms + i * BAR_MS
        close_ms = open_ms + BAR_MS - 1
        delta = 0.0005 if i % 2 == 0 else -0.0005
        o = base_price
        c = base_price * (1.0 + delta)
        h = max(o, c) * 1.001
        l = min(o, c) * 0.999
        perp.append(Candle(open_ms, close_ms, o, h, l, c, 800.0, 400.0))
        spot.append(Candle(open_ms, close_ms, o, h, l, c, 800.0, 400.0))
        if i % 2 == 0:
            funding.append(FundingPoint(funding_time_ms=close_ms, funding_rate=0.0001))
    return perp, spot, funding


class TestSession3Hardening(unittest.TestCase):
    def test_atomic_write_uses_os_replace_and_preserves_prior_file_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "paper_state.json"
            atomic_write_json(target, {"equity_usdt": 10000.0, "seq": 1})
            self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["seq"], 1)

            with patch("engine.storage.atomic.os.replace", side_effect=RuntimeError("simulated disk error")):
                with self.assertRaises(RuntimeError):
                    atomic_write_text(target, '{"equity_usdt": 9999.0, "seq": 2}')

            # Prior contents remain intact and no orphan .tmp files remain
            self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["seq"], 1)
            leftover_tmps = list(Path(tmp).glob("*.tmp"))
            self.assertEqual(leftover_tmps, [])

    def test_sqlite_is_authoritative_over_paper_state_json_and_migrates_legacy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            json_path = data_dir / "paper_state.json"
            legacy_payload = {
                "strategy_version": "cta-wick-4h-v3.1",
                "mode": "PAPER",
                "initial_equity_usdt": 10000.0,
                "equity_usdt": 10420.5,
                "open_positions": {
                    "BTCUSDT": {
                        "sleeve": "CTA",
                        "symbol": "BTCUSDT",
                        "tier": "CORE",
                        "direction": "LONG",
                        "leverage": 10.0,
                        "margin_allocated_usdt": 100.0,
                        "est_liq_price": 45000.0,
                        "opened_at_ms": 1_760_100_000_000,
                        "entry": 50000.0,
                        "qty": 0.02,
                        "notional": 1000.0,
                        "risk_usdt": 100.0,
                        "trail_stop": 48000.0,
                        "extreme": 50500.0,
                        "funding_pnl": 0.0,
                        "legs_filled": 1,
                        "pending_legs": [],
                    }
                },
                "week_counts": {"2025-W41": 1},
                "closed_count": 0,
                "closed_trades": [],
                "last_bar_ms_by_symbol": {"BTCUSDT": 1_760_100_000_000},
            }
            json_path.write_text(json.dumps(legacy_payload), encoding="utf-8")

            db = StateDB(data_dir / "state.sqlite")
            try:
                with patch.object(paper_loop, "PAPER_STATE_PATH", json_path):
                    migrated = paper_loop._load_paper_state(db=db, strategy_version="cta-wick-4h-v3.1")
                    self.assertEqual(migrated["state_authority"], "sqlite")
                    self.assertEqual(migrated["equity_usdt"], 10420.5)
                    self.assertIn("BTCUSDT", migrated["open_positions"])

                    # Tamper/corrupt JSON snapshot on disk -> SQLite must remain authoritative
                    json_path.write_text("{CORRUPTED_OR_STALE", encoding="utf-8")
                    reloaded = paper_loop._load_paper_state(db=db, strategy_version="cta-wick-4h-v3.1")
                    self.assertEqual(reloaded["equity_usdt"], 10420.5)
                    self.assertIn("BTCUSDT", reloaded["open_positions"])

                    # Atomic regeneration restores valid JSON snapshot
                    paper_loop._save_paper_state(reloaded)
                    regenerated = json.loads(json_path.read_text(encoding="utf-8"))
                    self.assertEqual(regenerated["equity_usdt"], 10420.5)
                    self.assertEqual(regenerated["state_authority"], "sqlite")
            finally:
                db.close()

    def test_execution_lock_blocks_concurrent_in_process_and_cross_process(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            # 1. In-process contention
            with execution_lock(data_dir, "paper_execution", timeout_sec=0.2):
                with self.assertRaises(LockAcquisitionError):
                    with execution_lock(data_dir, "paper_execution", timeout_sec=0.05):
                        pass

            # 2. Cross-process contention (child holds lock, parent fails, then succeeds after exit)
            child_script = "\n".join(
                [
                    "import sys, time",
                    "from pathlib import Path",
                    "from engine.storage.locks import execution_lock",
                    "d = Path(sys.argv[1])",
                    "with execution_lock(d, 'paper_execution', timeout_sec=1.0):",
                    "    print('LOCKED', flush=True)",
                    "    time.sleep(0.8)",
                ]
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", child_script, str(data_dir)],
                cwd=str(repo_root),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                ready = proc.stdout.readline().strip() if proc.stdout else ""
                self.assertEqual(ready, "LOCKED")
                with self.assertRaises(LockAcquisitionError):
                    with execution_lock(data_dir, "paper_execution", timeout_sec=0.05):
                        pass
            finally:
                proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

            with execution_lock(data_dir, "paper_execution", timeout_sec=0.5):
                pass

    def test_paper_loop_and_basket_raise_lock_error_when_locked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            data_dir = tmp_root / "data"
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(basket_4h, "DATA_DIR", data_dir),
            ):
                with execution_lock(data_dir, "paper_execution", timeout_sec=0.2):
                    with self.assertRaises(LockAcquisitionError):
                        paper_loop.run_paper_cycle(allow_dirty=True, repo_root=tmp_root, lock_timeout_sec=0.05)

                with execution_lock(data_dir, "basket_backtest", timeout_sec=0.2):
                    with self.assertRaises(LockAcquisitionError):
                        basket_4h.run_basket_cli(lock_timeout_sec=0.05)

    def test_paper_loop_fetches_35d_funding_and_uses_bar_close_iso_week(self) -> None:
        # Bar 180 closes on Sunday 2026-11-29T23:59:59.999Z (2026-W48),
        # while now_utc is Monday 2026-11-30T00:05:00Z (2026-W49).
        sunday_bar180_close_dt = datetime(2026, 11, 29, 23, 59, 59, 999000, tzinfo=timezone.utc)
        sunday_bar180_open_ms = int(sunday_bar180_close_dt.timestamp() * 1000) - (BAR_MS - 1)
        start_open_ms = sunday_bar180_open_ms - 180 * BAR_MS
        monday_now_utc = datetime(2026, 11, 30, 0, 5, 0, tzinfo=timezone.utc)

        btc_perp, btc_spot, btc_fr = _make_breakout_series(
            start_open_ms=start_open_ms,
            total_bars=181,
            breakout_idx=180,
            stop_out_idx=None,
            base_price=100.0,
        )
        flat_perp, flat_spot, flat_fr = _make_flat_series(
            start_open_ms=start_open_ms,
            total_bars=181,
        )

        captured_funding_days: list[int] = []

        def fake_klines(sym: str, interval: str, days: int = 35, market: str = "perp", end_time_ms: int | None = None):
            if sym == "BTCUSDT":
                return btc_perp if market == "perp" else btc_spot
            return flat_perp if market == "perp" else flat_spot

        def fake_funding(sym: str, days: int = 60, end_time_ms: int | None = None):
            captured_funding_days.append(days)
            return btc_fr if sym == "BTCUSDT" else flat_fr

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return monday_now_utc

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            state_path = data_dir / "paper_state.json"
            repo_root = Path(__file__).resolve().parent.parent
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", state_path),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="a" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value={}),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value={}),
                patch.object(paper_loop, "fetch_klines", side_effect=fake_klines),
                patch.object(paper_loop, "fetch_funding_history", side_effect=fake_funding),
                patch.object(paper_loop, "datetime", FixedDateTime),
            ):
                res = paper_loop.run_paper_cycle(days_warmup=35, allow_dirty=True, repo_root=repo_root)

            self.assertTrue(captured_funding_days)
            self.assertTrue(all(d >= 35 for d in captured_funding_days))
            self.assertEqual(len(res["new_entries"]), 1)
            self.assertEqual(res["new_entries"][0]["symbol"], "BTCUSDT")

            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertIn("2026-W48", saved["week_counts"])
            self.assertNotIn("2026-W49", saved["week_counts"])

    def test_paper_loop_settles_all_exits_before_entries_and_refreshes_cb_locked(self) -> None:
        # BTCUSDT triggers a valid CTA breakout on bar 180; ETHUSDT (second in UNIVERSE)
        # stops out on bar 180, pushing daily consecutive_losses from 2 -> 3 (CB LOCKED).
        # Exits MUST settle before entries and refresh cb_locked, so BTCUSDT MUST NOT enter.
        btc_perp, btc_spot, btc_fr = _make_breakout_series(
            total_bars=181,
            breakout_idx=180,
            stop_out_idx=None,
            base_price=100.0,
        )
        eth_perp, eth_spot, eth_fr = _make_flat_series(total_bars=181, base_price=2000.0)
        # Make ETH bar 180 plunge to hit trail_stop at 1950.0
        b180 = eth_perp[180]
        eth_perp[180] = Candle(
            open_time_ms=b180.open_time_ms,
            close_time_ms=b180.close_time_ms,
            open=2000.0,
            high=2002.0,
            low=1900.0,
            close=1910.0,
            volume=2000.0,
            taker_buy_volume=500.0,
        )
        profile = get_strategy_profile("v3.2-cta-core")
        day_utc = datetime.fromtimestamp(b180.close_time_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")

        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                # Seed 2 consecutive losses earlier on the exact same UTC day
                db.get_or_init_daily_state(day_utc, 10000.0)
                db.update_daily_state(day_utc, -120.0, 2, False, None)
                cb = CircuitBreaker(db, daily_dd_limit_pct=3.0, max_consecutive_losses=3)
                reporter = SheetsReporter(db)

                state = paper_loop._default_paper_state(profile.strategy_version)
                state["last_bar_ms_by_symbol"] = {"ETHUSDT": eth_perp[179].close_time_ms}
                state["open_positions"]["ETHUSDT"] = {
                    "sleeve": "CTA",
                    "strategy_version": profile.strategy_version,
                    "symbol": "ETHUSDT",
                    "tier": "CORE",
                    "direction": "LONG",
                    "leverage": 10.0,
                    "margin_allocated_usdt": 100.0,
                    "est_liq_price": 1800.0,
                    "opened_at_ms": eth_perp[175].close_time_ms,
                    "initial_stop": 1950.0,
                    "entry": 2000.0,
                    "qty": 1.0,
                    "notional": 2000.0,
                    "risk_usdt": 100.0,
                    "trail_stop": 1950.0,
                    "extreme": 2005.0,
                    "funding_pnl": 0.0,
                    "legs_filled": 1,
                    "pending_legs": [],
                }

                symbol_datasets = {
                    "BTCUSDT": {"perp": btc_perp, "spot_map": {c.open_time_ms: c for c in btc_spot}, "funding": btc_fr},
                    "ETHUSDT": {"perp": eth_perp, "spot_map": {c.open_time_ms: c for c in eth_spot}, "funding": eth_fr},
                }
                res = paper_loop.process_paper_bar_cycle(
                    state=state,
                    cb=cb,
                    reporter=reporter,
                    profile=profile,
                    symbol_datasets=symbol_datasets,
                    macro={"regime": "ALLOW", "size_multiplier": 1.0},
                    version_identity={"git_sha": "test", "code_hash": "c" * 64, "config_hash": "cfg"},
                    now_utc=datetime.fromtimestamp(b180.close_time_ms / 1000.0, tz=timezone.utc),
                )

                self.assertEqual(len(res["closed_now"]), 1)
                self.assertEqual(res["closed_now"][0]["symbol"], "ETHUSDT")
                self.assertTrue(res["cb_locked"])
                self.assertEqual(res["new_entries"], [])
                self.assertNotIn("BTCUSDT", state["open_positions"])
            finally:
                db.close()

    def test_pyramid_keeps_chandelier_trail_and_does_not_move_sl_to_breakeven(self) -> None:
        perp, _, funding = _make_flat_series(total_bars=185, base_price=100.0)
        idx = 180
        b = perp[idx]
        # Bar rises enough to fill Leg 2 (+0.80 * sl_dist = 108.0) and slightly raise high to 109.0
        # With sl_dist=10.0 and ATR~0.2 -> Chandelier trail = 109.0 - max(109*0.015, 3*atr) ~ 107.37?
        # Wait: if ATR is small (0.2), Chandelier trail IS above 100, so make ATR = 4.0 (high range)!
        # Then 3.0 * ATR = 12.0, so Chandelier trail = 109.0 - 12.0 = 97.0 < entry (100.0),
        # proving trail_stop stays at Chandelier (< breakeven 102.0) and is NOT moved to breakeven.
        perp[idx] = Candle(b.open_time_ms, b.close_time_ms, 100.0, 109.0, 99.0, 106.0, 1000.0, 600.0)
        for k in range(idx - 14, idx):
            bk = perp[k]
            perp[k] = Candle(bk.open_time_ms, bk.close_time_ms, 100.0, 104.0, 99.0, 100.0, 1000.0, 500.0)

        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                cb = CircuitBreaker(db)
                rep = SheetsReporter(db)
                state = paper_loop._default_paper_state()
                pos = {
                    "sleeve": "CTA",
                    "symbol": "BTCUSDT",
                    "direction": "LONG",
                    "leverage": 10.0,
                    "margin_allocated_usdt": 50.0,
                    "opened_at_ms": perp[idx - 1].close_time_ms,
                    "initial_stop": 90.0,
                    "entry": 100.0,
                    "qty": 5.0,
                    "notional": 500.0,
                    "risk_usdt": 100.0,
                    "trail_stop": 90.0,
                    "extreme": 100.0,
                    "funding_pnl": 0.0,
                    "legs_filled": 1,
                    "pending_legs": [
                        {"px": 108.0, "qty": 3.0, "filled": False},
                        {"px": 116.0, "qty": 2.0, "filled": False},
                    ],
                }
                state["open_positions"]["BTCUSDT"] = pos
                closed_now: list[dict] = []
                paper_loop._manage_position_on_bar(
                    "BTCUSDT",
                    pos,
                    perp,
                    idx,
                    funding,
                    perp[idx - 1].close_time_ms,
                    state,
                    cb,
                    rep,
                    closed_now,
                )
                self.assertEqual(closed_now, [])
                self.assertEqual(pos["legs_filled"], 2)
                # Blended entry = (100*5 + 108*3)/8 = 103.0; trail_stop must NOT be snapped to breakeven (>= 103.0)
                self.assertAlmostEqual(pos["entry"], 103.0, places=6)
                self.assertLess(pos["trail_stop"], pos["entry"])
            finally:
                db.close()

    def test_quote_drift_telemetry_logged_to_sqlite_and_json_non_invasively(self) -> None:
        btc_perp, btc_spot, btc_fr = _make_breakout_series(total_bars=181, breakout_idx=180, stop_out_idx=None)
        flat_perp, flat_spot, flat_fr = _make_flat_series(total_bars=181)
        close_t = btc_perp[180].close

        book_tickers = {
            "BTCUSDT": {
                "bid_price": close_t * 1.0005,
                "ask_price": close_t * 1.0010,  # +10.0 bps adverse for LONG
                "mid_price": close_t * 1.00075,
                "spread_bps": 4.996,
            },
            "ETHUSDT": {
                "bid_price": flat_perp[180].close * 0.9990,  # +10.0 bps adverse if SHORT
                "ask_price": flat_perp[180].close * 0.9996,
                "mid_price": flat_perp[180].close * 0.9993,
                "spread_bps": 6.004,
            },
        }

        def fake_klines(sym: str, interval: str, days: int = 35, market: str = "perp", end_time_ms: int | None = None):
            if sym == "BTCUSDT":
                return btc_perp if market == "perp" else btc_spot
            return flat_perp if market == "perp" else flat_spot

        def fake_funding(sym: str, days: int = 60, end_time_ms: int | None = None):
            return btc_fr if sym == "BTCUSDT" else flat_fr

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            state_path = data_dir / "paper_state.json"
            repo_root = Path(__file__).resolve().parent.parent

            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", state_path),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="b" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value={}),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value=book_tickers),
                patch.object(paper_loop, "fetch_klines", side_effect=fake_klines),
                patch.object(paper_loop, "fetch_funding_history", side_effect=fake_funding),
            ):
                summary = paper_loop.run_paper_cycle(
                    allow_dirty=True,
                    repo_root=repo_root,
                    profile_name="v3.2-cta-core",
                    max_entry_bar_age_sec=None,
                )

            # Verify non-invasive: entry still uses close_t * (1 + SLIP_ONE_WAY), NOT bookTicker ask
            self.assertEqual(len(summary["new_entries"]), 1)
            expected_entry = round(close_t * (1.0 + paper_loop.SLIP_ONE_WAY), 6)
            self.assertAlmostEqual(summary["new_entries"][0]["entry"], expected_entry, places=6)
            self.assertAlmostEqual(summary["new_entries"][0]["implementation_shortfall_bps"], 10.0, places=2)

            # Verify paper_scan_latest.json telemetry section
            scan_json = json.loads((cache_dir / "paper_scan_latest.json").read_text(encoding="utf-8"))
            self.assertIn("quote_drift_telemetry", scan_json)
            self.assertEqual(scan_json["quote_drift_telemetry"]["samples"], 2)
            btc_diag_qt = scan_json["diagnostics"]["BTCUSDT"]["quote_telemetry"]
            self.assertAlmostEqual(btc_diag_qt["implementation_shortfall_bps"], 10.0, places=2)

            # Verify SQLite paper_quote_telemetry table
            db = StateDB(data_dir / "state.sqlite")
            try:
                rows = db.get_quote_telemetry(limit=20)
                by_sym = {r["symbol"]: r for r in rows}
                self.assertEqual(by_sym["BTCUSDT"]["event_type"], "ENTRY")
                self.assertAlmostEqual(by_sym["BTCUSDT"]["implementation_shortfall_bps"], 10.0, places=2)
                self.assertIn("ETHUSDT", by_sym)
            finally:
                db.close()

    def test_parity_replay_synthetic_multicoin_1_for_1(self) -> None:
        btc_perp, btc_spot, btc_fr = _make_breakout_series(
            total_bars=200, breakout_idx=180, stop_out_idx=186, base_price=100.0
        )
        sol_perp, sol_spot, sol_fr = _make_breakout_series(
            total_bars=200, breakout_idx=188, stop_out_idx=194, base_price=50.0
        )
        flat_perp, flat_spot, flat_fr = _make_flat_series(total_bars=200)

        datasets = {
            "BTCUSDT": {"perp_4h": btc_perp, "spot_map": {c.open_time_ms: c for c in btc_spot}, "funding": btc_fr},
            "SOLUSDT": {"perp_4h": sol_perp, "spot_map": {c.open_time_ms: c for c in sol_spot}, "funding": sol_fr},
            "ETHUSDT": {"perp_4h": flat_perp, "spot_map": {c.open_time_ms: c for c in flat_spot}, "funding": flat_fr},
            "BNBUSDT": {"perp_4h": flat_perp, "spot_map": {c.open_time_ms: c for c in flat_spot}, "funding": flat_fr},
            "XRPUSDT": {"perp_4h": flat_perp, "spot_map": {c.open_time_ms: c for c in flat_spot}, "funding": flat_fr},
            "LINKUSDT": {"perp_4h": flat_perp, "spot_map": {c.open_time_ms: c for c in flat_spot}, "funding": flat_fr},
        }
        report = replay_paper_vs_engine(
            datasets,
            btc_perp[160].close_time_ms,
            btc_perp[-1].close_time_ms,
            profile_name="v3.2-cta-core",
        )
        self.assertTrue(report["parity_passed"], msg=str(report["mismatches"]))
        self.assertEqual(report["mismatches"], [])
        self.assertGreaterEqual(report["paper_closed_count"], 2)
        self.assertEqual(report["paper_closed_count"], report["engine_closed_count"])

    def test_parity_replay_real_cached_window_v32_cta_core(self) -> None:
        cache_btc = REPO_DATA_DIR / "historical" / "btcusdt_4h_cta_carry_365d.json"
        if not cache_btc.is_file():
            self.skipTest("Cached 365d dataset not present")
        profile = get_strategy_profile("v3.2-cta-core")
        datasets = {sym: load_4h_symbol(sym, days=365) for sym in profile.universe}
        btc_perp = datasets["BTCUSDT"]["perp_4h"]
        start_ms = btc_perp[-240].close_time_ms
        end_ms = btc_perp[-1].close_time_ms

        report = replay_paper_vs_engine(datasets, start_ms, end_ms, profile_name="v3.2-cta-core")
        self.assertTrue(report["parity_passed"], msg=str(report["mismatches"]))
        self.assertEqual(report["mismatches"], [])
        self.assertGreaterEqual(report["paper_closed_count"], 1)

    def test_v32_cta_core_profile_enforces_6_core_no_wick_and_3_5pct_heat_cap(self) -> None:
        p31 = get_strategy_profile("v3.1")
        p32 = get_strategy_profile("v3.2-cta-core")
        self.assertEqual(
            p32.universe,
            ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT"),
        )
        self.assertEqual(p32.satellite_symbols, ())
        self.assertFalse(p32.enable_wick_sleeve)
        self.assertEqual(p32.max_same_dir_heat_pct, 3.5)
        self.assertTrue(p32.use_circuit_breaker)

        h31 = compute_config_hash(build_canonical_basket_config(profile=p31))
        h32 = compute_config_hash(build_canonical_basket_config(profile=p32))
        self.assertNotEqual(h31, h32)

        # Verify 3.5% same-direction heat cap blocks a 4th concurrent 1.0% same-direction entry
        # (3 Core Alts open 3 slots = 3.0% heat; Priority Major ETHUSDT on bar 181 passes burst slot=4
        #  but is blocked by the 3.5% same-direction heat cap).
        b_sol, s_sol, f_sol = _make_breakout_series(total_bars=190, breakout_idx=180, stop_out_idx=None, base_price=100.0)
        b_bnb, s_bnb, f_bnb = _make_breakout_series(total_bars=190, breakout_idx=180, stop_out_idx=None, base_price=200.0)
        b_xrp, s_xrp, f_xrp = _make_breakout_series(total_bars=190, breakout_idx=180, stop_out_idx=None, base_price=300.0)
        b_eth, s_eth, f_eth = _make_breakout_series(total_bars=190, breakout_idx=181, stop_out_idx=None, base_price=400.0)
        fl, fls, flf = _make_flat_series(total_bars=190)

        datasets = {
            "BTCUSDT": {"perp_4h": fl, "spot_map": {c.open_time_ms: c for c in fls}, "funding": flf},
            "ETHUSDT": {"perp_4h": b_eth, "spot_map": {c.open_time_ms: c for c in s_eth}, "funding": f_eth},
            "SOLUSDT": {"perp_4h": b_sol, "spot_map": {c.open_time_ms: c for c in s_sol}, "funding": f_sol},
            "BNBUSDT": {"perp_4h": b_bnb, "spot_map": {c.open_time_ms: c for c in s_bnb}, "funding": f_bnb},
            "XRPUSDT": {"perp_4h": b_xrp, "spot_map": {c.open_time_ms: c for c in s_xrp}, "funding": f_xrp},
            "LINKUSDT": {"perp_4h": fl, "spot_map": {c.open_time_ms: c for c in fls}, "funding": flf},
        }
        res = simulate_portfolio(
            datasets,
            b_sol[160].close_time_ms,
            b_sol[-1].close_time_ms,
            max_concurrent=p32.max_concurrent,
            max_per_week=p32.max_per_week,
            risk_pct=p32.risk_pct,
            enable_wick_sleeve=p32.enable_wick_sleeve,
            max_wick_slots=p32.max_wick_slots,
            wick_risk_pct=p32.wick_risk_pct,
            universe=p32.universe,
            core_symbols=p32.core_symbols,
            priority_majors=p32.priority_majors,
            satellite_symbols=p32.satellite_symbols,
            max_same_dir_heat_pct=p32.max_same_dir_heat_pct,
            use_circuit_breaker=p32.use_circuit_breaker,
            use_smart_leverage=p32.use_smart_leverage,
            force_close_end=False,
        )
        # 3 positions = 3.0% same-direction heat; 4th would be 4.0% > 3.5% -> blocked
        self.assertEqual(len(res["open_positions"]), 3)
        self.assertGreaterEqual(res["heat_cap_blocked"], 1)

    def test_v31_frozen_config_hash_and_365d_baseline_unchanged(self) -> None:
        self.assertEqual(paper_loop.ACTIVE_PAPER_PROFILE, "v3.5-cta-core-h1")
        self.assertEqual(compute_config_hash(build_canonical_basket_config()), "4aa2b0cfcc4d")
        self.assertEqual(compute_config_hash(paper_loop.PAPER_CANONICAL_CONFIG), "0ac22e3f1742")

        cache_btc = REPO_DATA_DIR / "historical" / "btcusdt_4h_cta_carry_365d.json"
        if not cache_btc.is_file():
            self.skipTest("Cached 365d dataset not present")
        datasets = {sym: load_4h_symbol(sym, days=365) for sym in UNIVERSE}
        btc_perp = datasets["BTCUSDT"]["perp_4h"]
        res = simulate_portfolio(datasets, btc_perp[160].close_time_ms, btc_perp[-1].close_time_ms)
        self.assertEqual(res["trades_count"], 285)
        self.assertEqual(res["ending_equity"], 14144.48)

    def test_process_paper_bar_cycle_skips_new_entries_when_bar_is_stale(self) -> None:
        btc_perp, btc_spot, btc_fr = _make_breakout_series(total_bars=181, breakout_idx=180, stop_out_idx=None)
        flat_perp, flat_spot, flat_fr = _make_flat_series(total_bars=181)
        datasets = {
            "BTCUSDT": {"perp": btc_perp, "spot": btc_spot, "spot_map": {c.open_time_ms: c for c in btc_spot}, "funding": btc_fr},
            "ETHUSDT": {"perp": flat_perp, "spot": flat_spot, "spot_map": {c.open_time_ms: c for c in flat_spot}, "funding": flat_fr},
        }
        profile = get_strategy_profile("v3.2-cta-core")
        bar_close_sec = btc_perp[-1].close_time_ms / 1000.0
        macro = {"regime": "ALLOW", "size_multiplier": 1.0, "rationale": "OK", "next_event": None}
        ver = {"strategy_version": profile.strategy_version, "git_sha": "test", "code_hash": "c" * 64, "config_hash": "d" * 12}

        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                cb = CircuitBreaker(db, daily_dd_limit_pct=3.0, max_consecutive_losses=3, account_key=profile.name)
                rep = SheetsReporter(db)

                # 1) Stale bar (2 hours after close_time_ms, > 900s) -> 0 entries, STALE_BAR_MISSED_CLOSE, last_bar_ms updated
                stale_state = paper_loop._default_paper_state(profile.strategy_version, active_risk_pct=profile.risk_pct)
                stale_now = datetime.fromtimestamp(bar_close_sec + 7200.0, tz=timezone.utc)
                stale_res = paper_loop.process_paper_bar_cycle(
                    state=stale_state,
                    cb=cb,
                    reporter=rep,
                    profile=profile,
                    symbol_datasets=datasets,
                    macro=macro,
                    version_identity=ver,
                    now_utc=stale_now,
                    max_entry_bar_age_sec=900.0,
                )
                self.assertEqual(stale_res["new_entries"], [])
                self.assertEqual(stale_state["open_positions"], {})
                self.assertEqual(stale_state["last_bar_ms_by_symbol"]["BTCUSDT"], btc_perp[-1].close_time_ms)
                self.assertIn("STALE_BAR_MISSED_CLOSE", stale_res["diagnostics"]["BTCUSDT"]["blocking_reason"])

                # 2) Fresh bar (5 minutes after close_time_ms, <= 900s) -> opens BTCUSDT entry normally
                fresh_state = paper_loop._default_paper_state(profile.strategy_version, active_risk_pct=profile.risk_pct)
                fresh_now = datetime.fromtimestamp(bar_close_sec + 300.0, tz=timezone.utc)
                fresh_res = paper_loop.process_paper_bar_cycle(
                    state=fresh_state,
                    cb=cb,
                    reporter=rep,
                    profile=profile,
                    symbol_datasets=datasets,
                    macro=macro,
                    version_identity=ver,
                    now_utc=fresh_now,
                    max_entry_bar_age_sec=900.0,
                )
                self.assertEqual(len(fresh_res["new_entries"]), 1)
                self.assertEqual(fresh_res["new_entries"][0]["symbol"], "BTCUSDT")

                # 3) Duplicate invocation on the SAME bar after BTCUSDT stopped out/exited or already seen
                #    MUST skip Phase 2A entry evaluation even within max_entry_bar_age_sec!
                del fresh_state["open_positions"]["BTCUSDT"]
                fresh_state["week_counts"] = {}
                dup_res = paper_loop.process_paper_bar_cycle(
                    state=fresh_state,
                    cb=cb,
                    reporter=rep,
                    profile=profile,
                    symbol_datasets=datasets,
                    macro=macro,
                    version_identity=ver,
                    now_utc=datetime.fromtimestamp(bar_close_sec + 360.0, tz=timezone.utc),
                    max_entry_bar_age_sec=900.0,
                )
                self.assertEqual(dup_res["new_entries"], [])
                self.assertEqual(fresh_state["open_positions"], {})
                self.assertEqual(fresh_state["week_counts"], {})

                # 4) Phase 2B (WICK) duplicate invocation on the SAME bar MUST also skip entry evaluation
                wick_state = paper_loop._default_paper_state(profile.strategy_version, active_risk_pct=profile.risk_pct)
                wick_state["last_bar_ms_by_symbol"] = {"BTCUSDT": btc_perp[-1].close_time_ms}
                wick_perp, wick_spot, wick_fr = _make_flat_series(total_bars=180, base_price=90000.0)
                w_last = wick_perp[-1]
                # Construct qualifying bullish WICK candle (lower wick >= 0.50, close in upper 35%, range >= 0.9*ATR)
                wick_perp[-1] = Candle(
                    open_time_ms=w_last.open_time_ms,
                    close_time_ms=btc_perp[-1].close_time_ms,
                    open=90800.0,
                    high=91000.0,
                    low=86000.0,
                    close=90900.0,
                    volume=3000.0,
                    taker_buy_volume=2400.0,
                )
                wick_datasets = dict(datasets)
                wick_datasets["BTCUSDT"] = {"perp": wick_perp, "spot": wick_spot, "funding": wick_fr}
                wick_dup_res = paper_loop.process_paper_bar_cycle(
                    state=wick_state,
                    cb=cb,
                    reporter=rep,
                    profile=profile,
                    symbol_datasets=wick_datasets,
                    macro=macro,
                    version_identity=ver,
                    now_utc=datetime.fromtimestamp(bar_close_sec + 360.0, tz=timezone.utc),
                    max_entry_bar_age_sec=900.0,
                )
                self.assertEqual(wick_dup_res["new_entries"], [])
                self.assertEqual(wick_state["open_positions"], {})
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
