from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from advisor.storage import ReadOnlyCoreReader

from engine.execution import paper_loop
from engine.execution.circuit_breaker import CircuitBreaker
from engine.models import Candle, FundingPoint
from engine.providers import binance_rest
from engine.providers.binance_rest import (
    DEFAULT_EXCHANGE_FILTERS,
    FOUR_HOUR_MS,
    MAX_CATCHUP_BARS,
    MAX_FETCH_DAYS,
    fetch_exchange_filters,
    validate_symbol_dataset,
)
from engine.reporting.sheets_reporter import SheetsReporter
from engine.storage.db import StateDB
from engine.strategy.playbooks import PlaybookConfig
from engine.strategy.profiles import get_strategy_profile
from engine.strategy.s2_playbook import process_s2_bar_cycle
from tests.test_session3_hardening import _make_breakout_series, _make_flat_series

BAR_MS = 14_400_000


def _make_s2_playbook(account_key: str = "cta-s2-500") -> PlaybookConfig:
    return PlaybookConfig(
        account_key=account_key,
        label="S2 Test",
        initial_equity=500.0,
        enabled=True,
        is_primary=False,
        shared_advisor_pool=False,
        strategy_module="cta_s2",
        profile_name=None,
        color_token="amber",
        universe=("BTCUSDT", "ETHUSDT"),
        risk_pct=2.0,
        max_same_dir_heat_pct=4.0,
        pyramid_weights=(0.6, 0.4),
        leg2_trigger_r=1.0,
        max_leverage=8,
        liq_buffer_mult=1.8,
        daily_dd_limit_pct=6.0,
        max_consecutive_losses=3,
        enforce_exchange_filters=True,
        soak_kill_mtm_dd_pct=25.0,
        soak_kill_liq_max=0,
    )


class TestSlice2B1DatasetValidationAndProvenance(unittest.TestCase):
    def test_constants_match_approved_bounds(self) -> None:
        self.assertEqual(FOUR_HOUR_MS, 14_400_000)
        self.assertEqual(MAX_CATCHUP_BARS, 180)
        self.assertEqual(MAX_FETCH_DAYS, 72)

    def test_validate_symbol_dataset_cold_start_and_flat_series_compatible(self) -> None:
        perp, spot, funding = _make_flat_series(total_bars=185)
        now_ms = perp[-1].close_time_ms + 1_000
        res = validate_symbol_dataset(
            "BTCUSDT",
            perp,
            spot,
            funding,
            prev_seen_ms=None,
            now_ms=now_ms,
        )
        self.assertTrue(res.ok, res)
        self.assertEqual(res.status, "OK")
        self.assertTrue(res.cold_start)
        self.assertEqual(res.unseen_count, 1)
        self.assertEqual(res.first_unseen_idx, len(perp) - 1)
        self.assertEqual(res.unseen_close_times, (perp[-1].close_time_ms,))
        self.assertEqual(res.effective_prev_ms, perp[-2].close_time_ms)

    def test_validate_symbol_dataset_caught_up_and_regressed_feed(self) -> None:
        perp, spot, funding = _make_flat_series(total_bars=185)
        now_ms = perp[-1].close_time_ms + 1_000

        res_caught_up = validate_symbol_dataset(
            "BTCUSDT",
            perp,
            spot,
            funding,
            prev_seen_ms=perp[-1].close_time_ms - 1,
            now_ms=now_ms,
        )
        self.assertTrue(res_caught_up.ok)
        self.assertEqual(res_caught_up.unseen_count, 0)
        self.assertEqual(res_caught_up.unseen_close_times, ())

        res_regressed = validate_symbol_dataset(
            "BTCUSDT",
            perp,
            spot,
            funding,
            prev_seen_ms=perp[-1].close_time_ms + 5_000,
            now_ms=now_ms,
        )
        self.assertFalse(res_regressed.ok)
        self.assertEqual(res_regressed.status, "DEGRADED_DATA")

    def test_validate_symbol_dataset_excludes_unclosed_and_dedupes_or_rejects_conflicts(self) -> None:
        perp, spot, funding = _make_flat_series(total_bars=185)
        unclosed = Candle(
            open_time_ms=perp[-1].open_time_ms + BAR_MS,
            close_time_ms=perp[-1].close_time_ms + BAR_MS,
            open=500.0,
            high=501.0,
            low=499.0,
            close=500.5,
            volume=100.0,
            taker_buy_volume=50.0,
        )
        # Trailing candle still unclosed at now_ms -> excluded cleanly
        now_ms = perp[-1].close_time_ms + 60_000
        res_unclosed = validate_symbol_dataset(
            "BTCUSDT",
            perp + [unclosed, perp[10]],  # duplicate identical bar allowed
            spot + [spot[10]],
            funding,
            prev_seen_ms=perp[-2].close_time_ms,
            now_ms=now_ms,
        )
        self.assertTrue(res_unclosed.ok, res_unclosed)
        self.assertEqual(res_unclosed.latest_close_ms, perp[-1].close_time_ms)

        conflicting = Candle(
            open_time_ms=perp[10].open_time_ms,
            close_time_ms=perp[10].close_time_ms,
            open=perp[10].open,
            high=perp[10].high,
            low=perp[10].low,
            close=perp[10].close + 2.5,
            volume=perp[10].volume,
            taker_buy_volume=perp[10].taker_buy_volume,
        )
        res_conflict = validate_symbol_dataset(
            "BTCUSDT",
            perp + [conflicting],
            spot,
            funding,
            prev_seen_ms=perp[-2].close_time_ms,
            now_ms=now_ms,
        )
        self.assertFalse(res_conflict.ok)
        self.assertEqual(res_conflict.status, "DEGRADED_DATA")

    def test_validate_symbol_dataset_interior_hole_and_bridge_boundaries(self) -> None:
        perp, spot, funding = _make_flat_series(total_bars=185)
        now_ms = perp[-1].close_time_ms + 1_000

        # Interior hole in perp -> DEGRADED_DATA
        perp_holed = perp[:100] + perp[101:]
        res_hole = validate_symbol_dataset(
            "BTCUSDT",
            perp_holed,
            spot,
            funding,
            prev_seen_ms=perp[-2].close_time_ms,
            now_ms=now_ms,
        )
        self.assertFalse(res_hole.ok)
        self.assertEqual(res_hole.status, "DEGRADED_DATA")

        # Bridge at exact index 160 (160 warmup bars before first unseen bar) -> OK
        res_idx_160 = validate_symbol_dataset(
            "BTCUSDT",
            perp,
            spot,
            funding,
            prev_seen_ms=perp[159].close_time_ms,
            now_ms=now_ms,
        )
        self.assertTrue(res_idx_160.ok, res_idx_160)
        self.assertEqual(res_idx_160.first_unseen_idx, 160)
        self.assertEqual(res_idx_160.unseen_count, len(perp) - 160)

        # Bridge at index 159 (< 160 warmup bars) -> GAP_EXCEEDS_WARMUP
        res_idx_159 = validate_symbol_dataset(
            "BTCUSDT",
            perp,
            spot,
            funding,
            prev_seen_ms=perp[158].close_time_ms,
            now_ms=now_ms,
        )
        self.assertFalse(res_idx_159.ok)
        self.assertEqual(res_idx_159.status, "GAP_EXCEEDS_WARMUP")

        # Watermark > 180 bars old -> GAP_EXCEEDS_WARMUP
        res_gt_180 = validate_symbol_dataset(
            "BTCUSDT",
            perp,
            spot,
            funding,
            prev_seen_ms=perp[-1].close_time_ms - (181 * BAR_MS),
            now_ms=now_ms,
        )
        self.assertFalse(res_gt_180.ok)
        self.assertEqual(res_gt_180.status, "GAP_EXCEEDS_WARMUP")

        # Bridge timestamp misaligned (> 1ms off close_time_ms) -> DEGRADED_DATA
        res_misaligned = validate_symbol_dataset(
            "BTCUSDT",
            perp,
            spot,
            funding,
            prev_seen_ms=perp[170].close_time_ms - 5_000,
            now_ms=now_ms,
        )
        self.assertFalse(res_misaligned.ok)
        self.assertEqual(res_misaligned.status, "DEGRADED_DATA")

    def test_validate_symbol_dataset_spot_and_funding_failures(self) -> None:
        perp, spot, funding = _make_flat_series(total_bars=185)
        now_ms = perp[-1].close_time_ms + 1_000

        # Missing unseen spot bar -> DEGRADED_DATA
        spot_missing_last = spot[:-1]
        res_spot = validate_symbol_dataset(
            "BTCUSDT",
            perp,
            spot_missing_last,
            funding,
            prev_seen_ms=perp[-2].close_time_ms,
            now_ms=now_ms,
        )
        self.assertFalse(res_spot.ok)
        self.assertEqual(res_spot.status, "DEGRADED_DATA")

        # Stale funding (> 16h lag from perp[-1].close_time_ms) -> DEGRADED_DATA
        stale_funding = [f for f in funding if f.funding_time_ms <= perp[-1].close_time_ms - (20 * 3_600_000)]
        res_stale_f = validate_symbol_dataset(
            "BTCUSDT",
            perp,
            spot,
            stale_funding,
            prev_seen_ms=perp[-2].close_time_ms,
            now_ms=now_ms,
        )
        self.assertFalse(res_stale_f.ok)
        self.assertEqual(res_stale_f.status, "DEGRADED_DATA")

        # Grossly truncated funding -> DEGRADED_DATA
        tiny_funding = funding[-3:]
        res_trunc_f = validate_symbol_dataset(
            "BTCUSDT",
            perp,
            spot,
            tiny_funding,
            prev_seen_ms=perp[-2].close_time_ms,
            now_ms=now_ms,
        )
        self.assertFalse(res_trunc_f.ok)
        self.assertEqual(res_trunc_f.status, "DEGRADED_DATA")

        # Truncated perp HTTP 200 payload (< 161 bars with only 1 missed bar) -> DEGRADED_DATA (not GAP_EXCEEDS_WARMUP)
        res_trunc_p = validate_symbol_dataset(
            "BTCUSDT",
            perp[-50:],
            spot,
            funding,
            prev_seen_ms=perp[-2].close_time_ms,
            now_ms=now_ms,
        )
        self.assertFalse(res_trunc_p.ok)
        self.assertEqual(res_trunc_p.status, "DEGRADED_DATA")

        # Non-finite NaN funding rate -> DEGRADED_DATA
        bad_funding = list(funding[:-1]) + [FundingPoint(funding_time_ms=funding[-1].funding_time_ms, funding_rate=float("nan"))]
        res_nan_f = validate_symbol_dataset(
            "BTCUSDT",
            perp,
            spot,
            bad_funding,
            prev_seen_ms=perp[-2].close_time_ms,
            now_ms=now_ms,
        )
        self.assertFalse(res_nan_f.ok)
        self.assertEqual(res_nan_f.status, "DEGRADED_DATA")

    def test_fetch_exchange_filters_provenance_all_sources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "cache" / "exchange_filters.json"
            live_payload = {
                "symbols": [
                    {
                        "symbol": "BTCUSDT",
                        "filters": [
                            {"filterType": "LOT_SIZE", "stepSize": "0.002", "minQty": "0.004"},
                            {"filterType": "MIN_NOTIONAL", "notional": "75"},
                        ],
                    }
                ]
            }

            meta_live: dict[str, object] = {}
            with patch("engine.providers.binance_rest._http_get_json", return_value=live_payload):
                got_live = fetch_exchange_filters(["BTCUSDT"], cache_path=cache_path, meta_out=meta_live)
            self.assertEqual(meta_live["source"], "live")
            self.assertIsNone(meta_live["error"])
            self.assertIsInstance(meta_live["fetched_at_epoch_sec"], float)
            self.assertEqual(got_live["BTCUSDT"]["stepSize"], "0.002")
            self.assertTrue(cache_path.is_file())

            # Fresh cache hit (no HTTP call)
            meta_cache: dict[str, object] = {}
            with patch("engine.providers.binance_rest._http_get_json", side_effect=AssertionError("unexpected http")):
                got_cache = fetch_exchange_filters(["BTCUSDT"], cache_path=cache_path, ttl_sec=3600.0, meta_out=meta_cache)
            self.assertEqual(meta_cache["source"], "cache")
            self.assertEqual(got_cache["BTCUSDT"]["minNotional"], 75.0)

            # Force cache stale -> live fails -> stale_cache returned with sanitized error
            stale_doc = {
                "fetched_at_epoch_sec": time.time() - 100_000.0,
                "filters": {"BTCUSDT": {"stepSize": "0.005", "minQty": "0.005", "minNotional": 80.0}},
            }
            cache_path.write_text(json.dumps(stale_doc), encoding="utf-8")
            meta_stale: dict[str, object] = {}
            with patch(
                "engine.providers.binance_rest._http_get_json",
                side_effect=RuntimeError("Bearer supersecrettoken12345 failed"),
            ):
                got_stale = fetch_exchange_filters(["BTCUSDT"], cache_path=cache_path, ttl_sec=60.0, meta_out=meta_stale)
            self.assertEqual(meta_stale["source"], "stale_cache")
            self.assertNotIn("supersecrettoken12345", str(meta_stale["error"]))
            self.assertEqual(got_stale["BTCUSDT"]["stepSize"], "0.005")

            # No cache + HTTP fails -> default_fallback with sanitized error
            missing_cache = Path(tmp) / "cache" / "missing.json"
            meta_def: dict[str, object] = {}
            with patch(
                "engine.providers.binance_rest._http_get_json",
                side_effect=OSError("apikey=secretkeyvalue connection timeout"),
            ):
                got_def = fetch_exchange_filters(["BTCUSDT"], cache_path=missing_cache, meta_out=meta_def)
            self.assertEqual(meta_def["source"], "default_fallback")
            self.assertIsNone(meta_def["fetched_at_epoch_sec"])
            self.assertNotIn("secretkeyvalue", str(meta_def["error"]))
            self.assertEqual(got_def["BTCUSDT"], DEFAULT_EXCHANGE_FILTERS["BTCUSDT"])

    def test_db_operational_soak_lookup_and_gap_failure_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                base_ts = datetime(2026, 3, 1, 0, 0, tzinfo=timezone.utc)
                with db.transaction():
                    db.record_bar_audit(
                        account_key="v3.5-cta-core-h1",
                        scanned_at_utc=base_ts.isoformat(),
                        bar_close_ms=1_772_323_199_999,
                        strategy_version="v3.5-cta-core-h1",
                        macro_regime="ALLOW",
                        cb_locked=False,
                        cb_reason=None,
                        soak_status="WARN",
                        liquidations_count=0,
                        errors=[],
                        diagnostics={},
                    )
                    db.record_bar_audit(
                        account_key="v3.5-cta-core-h1",
                        scanned_at_utc=(base_ts + timedelta(hours=4)).isoformat(),
                        bar_close_ms=1_772_337_599_999,
                        strategy_version="v3.5-cta-core-h1",
                        macro_regime="ALLOW",
                        cb_locked=False,
                        cb_reason=None,
                        soak_status="DEGRADED_DATA",
                        liquidations_count=0,
                        errors=["partial fetch"],
                        diagnostics={},
                    )
                db.record_cycle_failure_audit(
                    account_key="v3.5-cta-core-h1",
                    scanned_at_utc=(base_ts + timedelta(hours=8)).isoformat(),
                    bar_close_ms=1_772_351_999_999,
                    strategy_version="v3.5-cta-core-h1",
                    git_sha="testsha",
                    working_tree_status="clean",
                    allow_dirty=True,
                    config_hash="cfghash",
                    code_hash="codehash",
                    equity_usdt=10000.0,
                    macro_regime="ALLOW",
                    cb_locked=False,
                    cb_reason=None,
                    open_positions_count=1,
                    errors=["GAP_EXCEEDS_WARMUP"],
                    error_stage="catchup_gap",
                    error_class="GapExceedsWarmup",
                    error_message="missed 181 bars",
                    soak_status="GAP_EXCEEDS_WARMUP",
                    rollback_confirmed=False,
                )

                self.assertEqual(db.load_latest_operational_soak_status("v3.5-cta-core-h1"), "WARN")
                latest = db.load_latest_bar_audit("v3.5-cta-core-h1")
                self.assertIsNotNone(latest)
                self.assertEqual(latest["soak_status"], "GAP_EXCEEDS_WARMUP")
                self.assertEqual(
                    db.load_max_audit_or_snapshot_ts("v3.5-cta-core-h1"),
                    base_ts + timedelta(hours=8),
                )
                events = db.conn.execute(
                    "SELECT event_type, payload_json FROM paper_events WHERE aggregate_id LIKE 'v3.5-cta-core-h1:%' ORDER BY sequence ASC"
                ).fetchall()
                failed_payload = json.loads(events[-1]["payload_json"])
                self.assertFalse(failed_payload["rollback_confirmed"])
            finally:
                db.close()

    def test_s2_missing_open_mark_freezes_mtm_without_entry_fallback(self) -> None:
        perp, spot, funding = _make_flat_series(total_bars=185, base_price=500.0)
        # Healthy dataset only for ETHUSDT; open position is BTCUSDT (missing from symbol_datasets & live_tickers)
        symbol_datasets = {
            "ETHUSDT": {
                "perp": perp,
                "spot": spot,
                "spot_map": {c.open_time_ms: c for c in spot},
                "funding": funding,
            }
        }
        playbook = _make_s2_playbook()
        state: dict[str, object] = {
            "equity_usdt": 500.0,
            "initial_equity_usdt": 500.0,
            "peak_mtm_equity": 520.0,
            "mtm_dd_pct": 3.8462,
            "liquidations_count": 0,
            "open_positions": {
                "BTCUSDT:CTA:CORE": {
                    "symbol": "BTCUSDT",
                    "sleeve": "CTA",
                    "tier": "CORE",
                    "direction": "LONG",
                    "entry": 90000.0,
                    "qty": 0.01,
                    "notional": 900.0,
                    "risk_usdt": 10.0,
                    "initial_stop": 88000.0,
                    "trail_stop": 88000.0,
                    "extreme": 90000.0,
                    "est_liq_price": 80000.0,
                    "leverage": 5.0,
                    "margin_allocated_usdt": 180.0,
                    "funding_pnl": 0.0,
                    "legs_filled": 1,
                    "pending_legs": [],
                    "opened_at_ms": perp[-5].close_time_ms,
                }
            },
            "closed_trades": [],
            "week_counts": {},
            "filter_skips_total": {},
            "last_bar_ms_by_symbol": {},
        }
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                cb = CircuitBreaker(db=db, account_key=playbook.account_key, daily_dd_limit_pct=6.0)
                reporter = SheetsReporter(db=db, env_path=Path(tmp) / "empty.env")
                now_utc = datetime.fromtimestamp((perp[-1].close_time_ms + 60_000) / 1000.0, tz=timezone.utc)
                res = process_s2_bar_cycle(
                    playbook=playbook,
                    state=state,
                    cb=cb,
                    reporter=reporter,
                    symbol_datasets=symbol_datasets,
                    exchange_filters={},
                    macro={"regime": "ALLOW"},
                    version_identity={"git_sha": "testsha", "code_hash": "codehash", "config_hash": "cfghash"},
                    now_utc=now_utc,
                    live_tickers={},
                    book_tickers={},
                )
                # Must freeze prior peak_mtm_equity & mtm_dd_pct and report closed equity instead of pos["entry"] fallback
                self.assertEqual(res["mtm_equity_usdt"], 500.0)
                self.assertEqual(res["peak_mtm_equity"], 520.0)
                self.assertEqual(res["mtm_dd_pct"], 3.8462)
                self.assertEqual(state["peak_mtm_equity"], 520.0)
                self.assertEqual(state["mtm_dd_pct"], 3.8462)
            finally:
                db.close()


class TestSlice2B2CharacterizationAndFlags(unittest.TestCase):
    @staticmethod
    def _build_custom_last_bar_dataset(
        *,
        open_px: float,
        high_px: float,
        low_px: float,
        close_px: float,
        include_future_bar_and_funding: bool = False,
    ) -> tuple[dict[str, dict[str, object]], int]:
        perp, spot, funding = _make_flat_series(total_bars=185, base_price=500.0)
        b_last = perp[-1]
        custom_last = Candle(
            open_time_ms=b_last.open_time_ms,
            close_time_ms=b_last.close_time_ms,
            open=open_px,
            high=high_px,
            low=low_px,
            close=close_px,
            volume=b_last.volume,
            taker_buy_volume=b_last.taker_buy_volume,
        )
        perp[-1] = custom_last
        target_ms = custom_last.close_time_ms
        # Clear any funding at or after bar[-2].close_time_ms except an optional future point beyond target_ms
        funding = [f for f in funding if f.funding_time_ms <= perp[-2].close_time_ms]
        if include_future_bar_and_funding:
            next_open = custom_last.open_time_ms + BAR_MS
            next_close = custom_last.close_time_ms + BAR_MS
            perp.append(Candle(next_open, next_close, 999.0, 1005.0, 995.0, 1000.0, 800.0, 400.0))
            spot.append(Candle(next_open, next_close, 999.0, 1005.0, 995.0, 1000.0, 800.0, 400.0))
            funding.append(FundingPoint(funding_time_ms=next_close, funding_rate=0.05))
        ds = {
            "BTCUSDT": {
                "perp": perp,
                "spot": spot,
                "spot_map": {c.open_time_ms: c for c in spot},
                "funding": funding,
            }
        }
        return ds, target_ms

    @staticmethod
    def _sample_long_pos(opened_at_ms: int, *, trail_stop: float = 490.0, est_liq_price: float = 400.0, pending_legs: list[dict[str, object]] | None = None) -> dict[str, object]:
        return {
            "symbol": "BTCUSDT",
            "sleeve": "CTA",
            "tier": "CORE",
            "direction": "LONG",
            "leverage": 5.0,
            "margin_allocated_usdt": 100.0,
            "est_liq_price": est_liq_price,
            "opened_at_ms": opened_at_ms,
            "entry": 500.0,
            "qty": 1.0,
            "notional": 500.0,
            "risk_usdt": 10.0,
            "initial_stop": trail_stop,
            "trail_stop": trail_stop,
            "extreme": 500.0,
            "funding_pnl": 0.0,
            "legs_filled": 1,
            "pending_legs": list(pending_legs or []),
        }

    def test_characterize_same_bar_add_and_stop_cta_and_s2(self) -> None:
        ds, target_ms = self._build_custom_last_bar_dataset(
            open_px=500.0,
            high_px=525.0,
            low_px=480.0,
            close_px=495.0,
            include_future_bar_and_funding=True,
        )
        opened_at_ms = target_ms - (2 * BAR_MS)
        prev_seen = target_ms - BAR_MS
        pending = [{"px": 510.0, "qty": 0.6, "filled": False}]
        now_utc = datetime.fromtimestamp((target_ms + 60_000) / 1000.0, tz=timezone.utc)

        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                # 1. CTA / H1 characterization
                cta_profile = get_strategy_profile("v3.5-cta-core-h1")
                cta_state: dict[str, object] = {
                    "equity_usdt": 10000.0,
                    "peak_mtm_equity": 10000.0,
                    "mtm_dd_pct": 0.0,
                    "h1_tier": "NORMAL",
                    "active_risk_pct": 1.0,
                    "closed_count": 0,
                    "open_positions": {"BTCUSDT": self._sample_long_pos(opened_at_ms, pending_legs=pending)},
                    "closed_trades": [],
                    "week_counts": {},
                    "last_bar_ms_by_symbol": {"BTCUSDT": prev_seen},
                }
                cb_cta = CircuitBreaker(db=db, account_key="v3.5-cta-core-h1", daily_dd_limit_pct=6.0)
                rep = SheetsReporter(db=db, env_path=Path(tmp) / "empty.env")
                res_cta = paper_loop.process_paper_bar_cycle(
                    state=cta_state,
                    cb=cb_cta,
                    reporter=rep,
                    profile=cta_profile,
                    symbol_datasets=ds,
                    macro={"regime": "ALLOW", "size_multiplier": 1.0},
                    version_identity={"git_sha": "testsha", "code_hash": "c", "config_hash": "k"},
                    now_utc=now_utc,
                    allow_entries=False,
                    target_close_ms=target_ms,
                )
                self.assertEqual(len(res_cta["closed_now"]), 1)
                cta_exit = res_cta["closed_now"][0]
                self.assertEqual(cta_exit["exit_reason"], "TRAIL_STOP")
                self.assertEqual(cta_exit["legs_filled"], 2)
                self.assertAlmostEqual(cta_exit["qty"], 1.6, places=6)
                self.assertEqual(cta_exit["funding"], 0.0)
                self.assertEqual(cta_exit["closed_at_ms"], target_ms)
                self.assertTrue(res_cta["diagnostics"]["BTCUSDT"]["ambiguous_same_bar_add_stop"])
                self.assertFalse(res_cta["diagnostics"]["BTCUSDT"]["gap_through_stop"])
                self.assertEqual(res_cta["ambiguous_count"], 1)
                self.assertEqual(res_cta["new_entries"], [])

                # 2. S2 characterization
                s2_pb = _make_s2_playbook()
                s2_state: dict[str, object] = {
                    "equity_usdt": 500.0,
                    "initial_equity_usdt": 500.0,
                    "peak_mtm_equity": 500.0,
                    "mtm_dd_pct": 0.0,
                    "liquidations_count": 0,
                    "closed_count": 0,
                    "open_positions": {
                        "BTCUSDT": self._sample_long_pos(
                            opened_at_ms,
                            pending_legs=[{"px": 510.0, "qty": 0.6, "filled": False}],
                        )
                    },
                    "closed_trades": [],
                    "week_counts": {},
                    "filter_skips_total": {},
                    "last_bar_ms_by_symbol": {"BTCUSDT": prev_seen},
                }
                cb_s2 = CircuitBreaker(db=db, account_key=s2_pb.account_key, daily_dd_limit_pct=6.0)
                res_s2 = process_s2_bar_cycle(
                    state=s2_state,
                    cb=cb_s2,
                    reporter=rep,
                    playbook=s2_pb,
                    symbol_datasets=ds,
                    exchange_filters={"BTCUSDT": {"stepSize": "0.001", "minQty": "0.001", "minNotional": 5.0}},
                    macro={"regime": "ALLOW", "size_multiplier": 1.0},
                    version_identity={"git_sha": "testsha", "code_hash": "c", "config_hash": "k"},
                    now_utc=now_utc,
                    allow_entries=False,
                    target_close_ms=target_ms,
                )
                self.assertEqual(len(res_s2["closed_now"]), 1)
                s2_exit = res_s2["closed_now"][0]
                self.assertEqual(s2_exit["exit_reason"], "TRAIL_STOP")
                self.assertEqual(s2_exit["legs_filled"], 2)
                self.assertAlmostEqual(s2_exit["qty"], 1.6, places=6)
                self.assertEqual(s2_exit["funding"], 0.0)
                self.assertTrue(res_s2["diagnostics"]["BTCUSDT"]["ambiguous_same_bar_add_stop"])
                self.assertFalse(res_s2["diagnostics"]["BTCUSDT"]["gap_through_stop"])
                self.assertEqual(res_s2["ambiguous_count"], 1)
                self.assertEqual(res_s2["new_entries"], [])
            finally:
                db.close()

    def test_characterize_gap_through_stop_long_short_and_s2_liq_non_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                cta_profile = get_strategy_profile("v3.5-cta-core-h1")
                s2_pb = _make_s2_playbook()
                rep = SheetsReporter(db=db, env_path=Path(tmp) / "empty.env")

                # A. LONG gap down: open 480 < trail_stop 490
                ds_long, t_ms = self._build_custom_last_bar_dataset(
                    open_px=480.0, high_px=485.0, low_px=475.0, close_px=482.0
                )
                prev_seen = ds_long["BTCUSDT"]["perp"][-2].close_time_ms
                opened_at = ds_long["BTCUSDT"]["perp"][-3].close_time_ms
                now_utc = datetime.fromtimestamp((t_ms + 60_000) / 1000.0, tz=timezone.utc)

                for is_s2 in (False, True):
                    pos = self._sample_long_pos(opened_at, trail_stop=490.0, est_liq_price=400.0)
                    st = {
                        "equity_usdt": 500.0 if is_s2 else 10000.0,
                        "peak_mtm_equity": 500.0 if is_s2 else 10000.0,
                        "mtm_dd_pct": 0.0,
                        "closed_count": 0,
                        "liquidations_count": 0,
                        "open_positions": {"BTCUSDT": pos},
                        "closed_trades": [],
                        "week_counts": {},
                        "filter_skips_total": {},
                        "last_bar_ms_by_symbol": {"BTCUSDT": prev_seen},
                    }
                    cb = CircuitBreaker(db=db, account_key=("s2_long" if is_s2 else "cta_long"), daily_dd_limit_pct=6.0)
                    res = (
                        process_s2_bar_cycle(
                            state=st, cb=cb, reporter=rep, playbook=s2_pb, symbol_datasets=ds_long,
                            exchange_filters=None, macro={"regime": "ALLOW"}, version_identity={},
                            now_utc=now_utc, allow_entries=False, target_close_ms=t_ms,
                        )
                        if is_s2
                        else paper_loop.process_paper_bar_cycle(
                            state=st, cb=cb, reporter=rep, profile=cta_profile, symbol_datasets=ds_long,
                            macro={"regime": "ALLOW"}, version_identity={}, now_utc=now_utc,
                            allow_entries=False, target_close_ms=t_ms,
                        )
                    )
                    self.assertEqual(res["closed_now"][0]["exit"], round(490.0 * (1.0 - cta_profile.slip_one_way), 6))
                    self.assertTrue(res["diagnostics"]["BTCUSDT"]["gap_through_stop"])
                    self.assertLess(res["diagnostics"]["BTCUSDT"]["open_vs_stop_delta_bps"], 0.0)
                    self.assertAlmostEqual(
                        res["diagnostics"]["BTCUSDT"]["open_vs_stop_delta_bps"],
                        round(((480.0 - 490.0) / 490.0) * 10000.0, 2),
                    )

                # B. SHORT gap up: open 520 > trail_stop 510
                ds_short, t_short = self._build_custom_last_bar_dataset(
                    open_px=520.0, high_px=525.0, low_px=515.0, close_px=518.0
                )
                short_pos = self._sample_long_pos(opened_at, trail_stop=510.0, est_liq_price=600.0)
                short_pos["direction"] = "SHORT"
                st_short = {
                    "equity_usdt": 10000.0,
                    "peak_mtm_equity": 10000.0,
                    "mtm_dd_pct": 0.0,
                    "closed_count": 0,
                    "open_positions": {"BTCUSDT": short_pos},
                    "closed_trades": [],
                    "week_counts": {},
                    "last_bar_ms_by_symbol": {"BTCUSDT": prev_seen},
                }
                res_short = paper_loop.process_paper_bar_cycle(
                    state=st_short,
                    cb=CircuitBreaker(db=db, account_key="cta_short", daily_dd_limit_pct=6.0),
                    reporter=rep,
                    profile=cta_profile,
                    symbol_datasets=ds_short,
                    macro={"regime": "ALLOW"},
                    version_identity={},
                    now_utc=now_utc,
                    allow_entries=False,
                    target_close_ms=t_short,
                )
                self.assertEqual(res_short["closed_now"][0]["exit"], round(510.0 * (1.0 + cta_profile.slip_one_way), 6))
                self.assertTrue(res_short["diagnostics"]["BTCUSDT"]["gap_through_stop"])
                self.assertGreater(res_short["diagnostics"]["BTCUSDT"]["open_vs_stop_delta_bps"], 0.0)

                # C. S2 LIQUIDATION gap bar -> gap_through_stop=False & open_vs_stop_delta_bps=None
                ds_liq, t_liq = self._build_custom_last_bar_dataset(
                    open_px=440.0, high_px=445.0, low_px=435.0, close_px=442.0
                )
                st_liq = {
                    "equity_usdt": 500.0,
                    "peak_mtm_equity": 500.0,
                    "mtm_dd_pct": 0.0,
                    "closed_count": 0,
                    "liquidations_count": 0,
                    "open_positions": {"BTCUSDT": self._sample_long_pos(opened_at, trail_stop=490.0, est_liq_price=450.0)},
                    "closed_trades": [],
                    "week_counts": {},
                    "filter_skips_total": {},
                    "last_bar_ms_by_symbol": {"BTCUSDT": prev_seen},
                }
                res_liq = process_s2_bar_cycle(
                    state=st_liq,
                    cb=CircuitBreaker(db=db, account_key="s2_liq_gap", daily_dd_limit_pct=6.0),
                    reporter=rep,
                    playbook=s2_pb,
                    symbol_datasets=ds_liq,
                    exchange_filters=None,
                    macro={"regime": "ALLOW"},
                    version_identity={},
                    now_utc=now_utc,
                    allow_entries=False,
                    target_close_ms=t_liq,
                )
                self.assertEqual(res_liq["closed_now"][0]["exit_reason"], "LIQUIDATION")
                self.assertFalse(res_liq["diagnostics"]["BTCUSDT"]["gap_through_stop"])
                self.assertIsNone(res_liq["diagnostics"]["BTCUSDT"]["open_vs_stop_delta_bps"])
            finally:
                db.close()

    def test_characterize_liquidation_vs_stop_touch_s2_vs_cta(self) -> None:
        ds, target_ms = self._build_custom_last_bar_dataset(
            open_px=495.0, high_px=496.0, low_px=445.0, close_px=492.0
        )
        prev_seen = ds["BTCUSDT"]["perp"][-2].close_time_ms
        opened_at = ds["BTCUSDT"]["perp"][-3].close_time_ms
        now_utc = datetime.fromtimestamp((target_ms + 60_000) / 1000.0, tz=timezone.utc)

        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                cta_profile = get_strategy_profile("v3.5-cta-core-h1")
                s2_pb = _make_s2_playbook()
                rep = SheetsReporter(db=db, env_path=Path(tmp) / "empty.env")

                st_s2 = {
                    "equity_usdt": 500.0,
                    "peak_mtm_equity": 500.0,
                    "mtm_dd_pct": 0.0,
                    "closed_count": 0,
                    "liquidations_count": 0,
                    "open_positions": {"BTCUSDT": self._sample_long_pos(opened_at, trail_stop=490.0, est_liq_price=450.0)},
                    "closed_trades": [],
                    "week_counts": {},
                    "filter_skips_total": {},
                    "last_bar_ms_by_symbol": {"BTCUSDT": prev_seen},
                }
                res_s2 = process_s2_bar_cycle(
                    state=st_s2,
                    cb=CircuitBreaker(db=db, account_key="s2_wick", daily_dd_limit_pct=6.0),
                    reporter=rep,
                    playbook=s2_pb,
                    symbol_datasets=ds,
                    exchange_filters=None,
                    macro={"regime": "ALLOW"},
                    version_identity={},
                    now_utc=now_utc,
                    allow_entries=False,
                    target_close_ms=target_ms,
                )
                self.assertEqual(res_s2["closed_now"][0]["exit_reason"], "LIQUIDATION")
                self.assertEqual(res_s2["closed_now"][0]["exit"], 450.0)
                self.assertEqual(res_s2["liquidations_count"], 1)

                st_cta = {
                    "equity_usdt": 10000.0,
                    "peak_mtm_equity": 10000.0,
                    "mtm_dd_pct": 0.0,
                    "closed_count": 0,
                    "open_positions": {"BTCUSDT": self._sample_long_pos(opened_at, trail_stop=490.0, est_liq_price=450.0)},
                    "closed_trades": [],
                    "week_counts": {},
                    "last_bar_ms_by_symbol": {"BTCUSDT": prev_seen},
                }
                res_cta = paper_loop.process_paper_bar_cycle(
                    state=st_cta,
                    cb=CircuitBreaker(db=db, account_key="cta_wick", daily_dd_limit_pct=6.0),
                    reporter=rep,
                    profile=cta_profile,
                    symbol_datasets=ds,
                    macro={"regime": "ALLOW"},
                    version_identity={},
                    now_utc=now_utc,
                    allow_entries=False,
                    target_close_ms=target_ms,
                )
                self.assertEqual(res_cta["closed_now"][0]["exit_reason"], "TRAIL_STOP")
                self.assertEqual(res_cta["closed_now"][0]["exit"], round(490.0 * (1.0 - cta_profile.slip_one_way), 6))
                self.assertFalse(res_cta["diagnostics"]["BTCUSDT"]["gap_through_stop"])
            finally:
                db.close()


class TestSlice2B3MultibarCatchupAndFailClosedRunner(unittest.TestCase):
    @staticmethod
    def _assert_diagnostics_ui_safe(test: unittest.TestCase, diag_map: dict[str, object]) -> None:
        test.assertNotIn("_meta", diag_map)
        for sym, entry in diag_map.items():
            test.assertIsInstance(entry, dict, f"non-dict diagnostics entry {sym}")
            close_val = entry.get("close")
            test.assertIsInstance(close_val, (int, float), f"missing numeric close on {sym}: {entry}")
            test.assertTrue(math.isfinite(float(close_val)), f"non-finite close on {sym}: {close_val}")

    def test_multibar_catchup_funding_and_cb_rollover_characterization(self) -> None:
        # 185-bar series anchored cleanly so bar[-4]..bar[-1] cross two 8h funding timestamps + 00:00 UTC rollover
        bar_181_open_dt = datetime(2026, 12, 1, 16, 0, 0, tzinfo=timezone.utc)
        start_open_ms = int(bar_181_open_dt.timestamp() * 1000) - 181 * BAR_MS
        perp_btc, spot_btc, _ = _make_flat_series(start_open_ms=start_open_ms, total_bars=185, base_price=500.0)
        perp_eth, spot_eth, fr_eth = _make_flat_series(start_open_ms=start_open_ms, total_bars=185, base_price=500.0)

        # Bar indices 181..184 are 4 unseen bars:
        # idx 181: 16:00-19:59:59.999 UTC (healthy)
        # idx 182: 20:00-23:59:59.999 UTC (STOP-OUT + funding #1 at close)
        # idx 183: 00:00-03:59:59.999 UTC next day (CB rollover + post-exit)
        # idx 184: 04:00-07:59:59.999 UTC (funding #2 at close -> 0 funding because already exited!)
        stop_bar = perp_btc[182]
        perp_btc[182] = Candle(
            open_time_ms=stop_bar.open_time_ms,
            close_time_ms=stop_bar.close_time_ms,
            open=495.0,
            high=496.0,
            low=480.0,
            close=485.0,
            volume=stop_bar.volume,
            taker_buy_volume=stop_bar.taker_buy_volume,
        )
        fr_btc = [FundingPoint(funding_time_ms=perp_btc[i].close_time_ms, funding_rate=0.001) for i in range(0, 185, 2)]
        # Ensure exact funding points exist at bar 182 and bar 184
        f_times = {fp.funding_time_ms: fp for fp in fr_btc}
        f_times[perp_btc[182].close_time_ms] = FundingPoint(perp_btc[182].close_time_ms, 0.01)
        f_times[perp_btc[184].close_time_ms] = FundingPoint(perp_btc[184].close_time_ms, 0.05)
        fr_btc = [f_times[k] for k in sorted(f_times)]

        profile = get_strategy_profile("v3.5-cta-core-h1")
        now_utc = datetime.fromtimestamp((perp_btc[-1].close_time_ms + 60_000) / 1000.0, tz=timezone.utc)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now_utc

        def fake_klines(sym: str, interval: str, days: int = 35, market: str = "perp", end_time_ms: int | None = None):
            if sym == "BTCUSDT":
                return perp_btc if market == "perp" else spot_btc
            base_p, base_s, _ = _make_flat_series(start_open_ms=start_open_ms, total_bars=185, base_price=500.0)
            return base_p if market == "perp" else base_s

        def fake_funding(sym: str, days: int = 35, end_time_ms: int | None = None):
            return fr_btc if sym == "BTCUSDT" else fr_eth

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            db = StateDB(data_dir / "state.sqlite")
            try:
                prev_seen = perp_btc[180].close_time_ms
                open_pos = {
                    "symbol": "BTCUSDT",
                    "sleeve": "CTA",
                    "tier": "CORE",
                    "direction": "LONG",
                    "leverage": 5.0,
                    "margin_allocated_usdt": 200.0,
                    "est_liq_price": 400.0,
                    "opened_at_ms": perp_btc[179].close_time_ms,
                    "entry": 500.0,
                    "qty": 2.0,
                    "notional": 1000.0,
                    "risk_usdt": 100.0,
                    "initial_stop": 490.0,
                    "trail_stop": 490.0,
                    "extreme": 500.0,
                    "funding_pnl": 0.0,
                    "legs_filled": 1,
                    "pending_legs": [],
                }
                db.save_paper_state(
                    {
                        "strategy_version": profile.strategy_version,
                        "initial_equity_usdt": 10000.0,
                        "equity_usdt": 10000.0,
                        "peak_mtm_equity": 10000.0,
                        "mtm_dd_pct": 0.0,
                        "h1_tier": "NORMAL_5PCT",
                        "active_risk_pct": 5.0,
                        "open_positions": {"BTCUSDT": open_pos},
                        "closed_trades": [],
                        "closed_count": 0,
                        "week_counts": {},
                        "last_bar_ms_by_symbol": {s: prev_seen for s in profile.universe},
                    },
                    account_key=profile.name,
                )
            finally:
                db.close()

            repo_root = Path(__file__).resolve().parent.parent
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", data_dir / "paper_state.json"),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="c" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value={}),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value={}),
                patch.object(paper_loop, "fetch_exchange_filters", return_value=DEFAULT_EXCHANGE_FILTERS),
                patch.object(paper_loop, "fetch_klines", side_effect=fake_klines),
                patch.object(paper_loop, "fetch_funding_history", side_effect=fake_funding),
                patch.object(paper_loop, "datetime", FixedDateTime),
            ):
                summary = paper_loop.run_paper_cycle(allow_dirty=True, repo_root=repo_root)

            self.assertEqual(summary.get("exit_code", 0), 0)
            self.assertEqual(summary["bars_replayed"], 4)
            self.assertEqual(len(summary["closed_now"]), 1)
            tr = summary["closed_now"][0]
            self.assertEqual(tr["closed_at_ms"], perp_btc[182].close_time_ms)
            # Only bar 182 funding (2.0 * 485.0 * 0.01 = 9.70) accrued; bar 184 funding (+0.05) was post-exit -> 0!
            self.assertAlmostEqual(tr["funding"], -9.7, places=2)

            db_check = StateDB(data_dir / "state.sqlite")
            try:
                cycles = db_check.conn.execute(
                    "SELECT bar_close_ms, status FROM paper_cycles WHERE account_key = ? ORDER BY id ASC",
                    (profile.name,),
                ).fetchall()
                self.assertEqual([(int(r["bar_close_ms"]), r["status"]) for r in cycles], [
                    (perp_btc[i].close_time_ms, "COMPLETED") for i in range(181, 185)
                ])
                # Exactly 3 catchup events for bars 181, 182, 183 (k < N - 1)
                catchup_evts = db_check.conn.execute(
                    "SELECT payload_json, idempotency_key FROM paper_events WHERE event_type = 'paper.bar.catchup_replayed.v1' ORDER BY sequence ASC"
                ).fetchall()
                self.assertEqual(len(catchup_evts), 3)
                for idx_e, row_e in enumerate(catchup_evts):
                    payload = json.loads(row_e["payload_json"])
                    self.assertEqual(payload["to_ms"], perp_btc[181 + idx_e].close_time_ms)
                    self.assertEqual(payload["from_ms"], perp_btc[181 + idx_e].close_time_ms - BAR_MS)
                # Verify Dec 1 recorded bar 182's realized loss, and CB day rolled cleanly to Dec 2 without locking false DD
                cb_dec1 = db_check.conn.execute(
                    "SELECT date_utc, realized_pnl, locked FROM daily_risk_state WHERE account_key = ? AND date_utc = '2026-12-01'",
                    (profile.name,),
                ).fetchone()
                self.assertIsNotNone(cb_dec1)
                self.assertAlmostEqual(float(cb_dec1["realized_pnl"]), float(tr["net_pnl"]), places=2)
                cb_row = db_check.conn.execute(
                    "SELECT date_utc, realized_pnl, locked FROM daily_risk_state WHERE account_key = ? ORDER BY date_utc DESC LIMIT 1",
                    (profile.name,),
                ).fetchone()
                self.assertEqual(cb_row["date_utc"], "2026-12-02")
                self.assertEqual(float(cb_row["realized_pnl"]), 0.0)
                self.assertEqual(int(cb_row["locked"]), 0)
            finally:
                db_check.close()

    def test_multibar_ambiguous_sequence_suppresses_retroactive_entries(self) -> None:
        bar_181_open_dt = datetime(2026, 12, 5, 0, 0, 0, tzinfo=timezone.utc)
        start_open_ms = int(bar_181_open_dt.timestamp() * 1000) - 181 * BAR_MS
        btc_p, btc_s, btc_f = _make_breakout_series(
            start_open_ms=start_open_ms, total_bars=184, breakout_idx=181, stop_out_idx=None, base_price=100.0
        )
        flat_p, flat_s, flat_f = _make_flat_series(start_open_ms=start_open_ms, total_bars=184, base_price=500.0)
        # Keep BTCUSDT flat on bars 181..183 EXCEPT breakout on 181..183 AND make now_utc 2000s > bar 183 close so even bar 183 is stale!
        now_utc = datetime.fromtimestamp((btc_p[-1].close_time_ms + 2000_000) / 1000.0, tz=timezone.utc)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now_utc

        profile = get_strategy_profile("v3.5-cta-core-h1")
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            db = StateDB(data_dir / "state.sqlite")
            try:
                db.save_paper_state(
                    {
                        "strategy_version": profile.strategy_version,
                        "initial_equity_usdt": 10000.0,
                        "equity_usdt": 10000.0,
                        "peak_mtm_equity": 10000.0,
                        "mtm_dd_pct": 0.0,
                        "h1_tier": "NORMAL_5PCT",
                        "active_risk_pct": 5.0,
                        "open_positions": {},
                        "closed_trades": [],
                        "closed_count": 0,
                        "week_counts": {},
                        "last_bar_ms_by_symbol": {s: btc_p[180].close_time_ms for s in profile.universe},
                    },
                    account_key=profile.name,
                )
            finally:
                db.close()

            def fk(sym: str, interval: str, days: int = 35, market: str = "perp", end_time_ms: int | None = None):
                if sym == "BTCUSDT":
                    return btc_p if market == "perp" else btc_s
                return flat_p if market == "perp" else flat_s

            repo_root = Path(__file__).resolve().parent.parent
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", data_dir / "paper_state.json"),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="c" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value={}),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value={}),
                patch.object(paper_loop, "fetch_exchange_filters", return_value=DEFAULT_EXCHANGE_FILTERS),
                patch.object(paper_loop, "fetch_klines", side_effect=fk),
                patch.object(paper_loop, "fetch_funding_history", side_effect=lambda sym, **kw: btc_f if sym == "BTCUSDT" else flat_f),
                patch.object(paper_loop, "datetime", FixedDateTime),
            ):
                summary = paper_loop.run_paper_cycle(allow_dirty=True, repo_root=repo_root)

            self.assertEqual(summary["bars_replayed"], 3)
            self.assertEqual(summary["new_entries"], [])
            self.assertEqual(summary["open_positions"], [])

    def test_cold_start_evaluates_only_latest_bar_and_empty_timeline_checks_conflict(self) -> None:
        perp, spot, funding = _make_flat_series(total_bars=185, base_price=500.0)
        now_utc = datetime.fromtimestamp((perp[-1].close_time_ms + 60_000) / 1000.0, tz=timezone.utc)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now_utc

        profile = get_strategy_profile("v3.5-cta-core-h1")
        altered_flag = {"on": False}

        def fk(sym: str, interval: str, days: int = 35, market: str = "perp", end_time_ms: int | None = None):
            series = list(perp if market == "perp" else spot)
            if altered_flag["on"] and market == "perp" and sym == "BTCUSDT":
                last = series[-1]
                series[-1] = Candle(
                    last.open_time_ms, last.close_time_ms, last.open, last.high + 5.0, last.low, last.close + 5.0, last.volume, last.taker_buy_volume
                )
            return series

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            repo_root = Path(__file__).resolve().parent.parent
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", data_dir / "paper_state.json"),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="c" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value={}),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value={}),
                patch.object(paper_loop, "fetch_exchange_filters", return_value=DEFAULT_EXCHANGE_FILTERS),
                patch.object(paper_loop, "fetch_klines", side_effect=fk),
                patch.object(paper_loop, "fetch_funding_history", return_value=funding),
                patch.object(paper_loop, "datetime", FixedDateTime),
            ):
                # Cold start with fresh empty DB -> evaluates only latest bar (bars_replayed=1, 0 catchup events)
                s1 = paper_loop.run_paper_cycle(allow_dirty=True, repo_root=repo_root)
                self.assertEqual(s1["bars_replayed"], 1)

                # Caught up (T == []) -> clean NOOP
                s2 = paper_loop.run_paper_cycle(allow_dirty=True, repo_root=repo_root)
                self.assertTrue(s2.get("idempotent_noop"))

                # Caught up (T == []) WITH altered OHLCV on settled bar -> MUST raise CycleIdempotencyConflictError & record ERROR!
                altered_flag["on"] = True
                with self.assertRaises(paper_loop.CycleIdempotencyConflictError):
                    paper_loop.run_paper_cycle(allow_dirty=True, repo_root=repo_root)

    def test_warmup_auto_expansion_and_per_account_gap_exceeds_warmup_isolation(self) -> None:
        # 200-bar series so a 20-bar catchup needs ~181 bars cleanly; also verify pre-fetch cap exclusion for >180 stale primary
        perp, spot, funding = _make_flat_series(total_bars=260, base_price=500.0)
        now_utc = datetime.fromtimestamp((perp[-1].close_time_ms + 60_000) / 1000.0, tz=timezone.utc)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now_utc

        fetched_days: list[int] = []

        def fk(sym: str, interval: str, days: int = 35, market: str = "perp", end_time_ms: int | None = None):
            fetched_days.append(int(days))
            return perp if market == "perp" else spot

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            db = StateDB(data_dir / "state.sqlite")
            try:
                # Primary lagged 185 bars (>180) vs now_utc, S2 lagged 20 bars (<=180)
                stale_185 = perp[-1].close_time_ms - (185 * BAR_MS)
                lag_20 = perp[-21].close_time_ms
                db.save_paper_state(
                    {
                        "strategy_version": "v3.5-cta-core-h1",
                        "equity_usdt": 10000.0,
                        "open_positions": {},
                        "closed_trades": [],
                        "last_bar_ms_by_symbol": {s: stale_185 for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT")},
                    },
                    account_key="v3.5-cta-core-h1",
                )
                db.save_paper_state(
                    {
                        "strategy_version": "cta-s2-500",
                        "equity_usdt": 500.0,
                        "initial_equity_usdt": 500.0,
                        "open_positions": {},
                        "closed_trades": [],
                        "last_bar_ms_by_symbol": {s: lag_20 for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT")},
                    },
                    account_key="cta-s2-500",
                )
            finally:
                db.close()

            repo_root = Path(__file__).resolve().parent.parent
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", data_dir / "paper_state.json"),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="c" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value={}),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value={}),
                patch.object(paper_loop, "fetch_exchange_filters", return_value=DEFAULT_EXCHANGE_FILTERS),
                patch.object(paper_loop, "fetch_klines", side_effect=fk),
                patch.object(paper_loop, "fetch_funding_history", return_value=funding),
                patch.object(paper_loop, "datetime", FixedDateTime),
            ):
                summary = paper_loop.run_all_playbooks_cycle(allow_dirty=True, repo_root=repo_root)

            # Shared pre-fetch did NOT inflate to 72d just because primary was >180 bars stale!
            self.assertTrue(fetched_days)
            self.assertLess(max(fetched_days), MAX_FETCH_DAYS)
            # Primary isolated as GAP_EXCEEDS_WARMUP (exit 5); S2 caught up cleanly all 20 bars!
            self.assertEqual(summary["playbooks"]["v3.5-cta-core-h1"]["exit_code"], 5)
            self.assertTrue(summary["playbooks"]["v3.5-cta-core-h1"]["gap_exceeded"])
            self.assertEqual(summary["playbooks"]["cta-s2-500"]["exit_code"], 0)
            self.assertEqual(summary["playbooks"]["cta-s2-500"]["bars_replayed"], 20)

            db_check = StateDB(data_dir / "state.sqlite")
            try:
                row = db_check.load_latest_bar_audit("v3.5-cta-core-h1")
                self.assertEqual(row["soak_status"], "GAP_EXCEEDS_WARMUP")
                self.assertEqual(int(row["bar_close_ms"]), int(perp[-1].close_time_ms))
                ev_row = db_check.conn.execute(
                    "SELECT payload_json FROM paper_events WHERE aggregate_id LIKE 'v3.5-cta-core-h1:%' ORDER BY sequence DESC LIMIT 1"
                ).fetchone()
                self.assertFalse(json.loads(ev_row["payload_json"])["rollback_confirmed"])
                # Read-only CB peek must insert 0 daily_risk_state rows for GAP_EXCEEDS_WARMUP account
                cb_cnt = db_check.conn.execute(
                    "SELECT COUNT(*) FROM daily_risk_state WHERE account_key = 'v3.5-cta-core-h1'"
                ).fetchone()[0]
                self.assertEqual(int(cb_cnt), 0)
            finally:
                db_check.close()

    def test_partial_outage_empty_200_and_stagger_degraded_cta_and_s2(self) -> None:
        perp, spot, funding = _make_flat_series(total_bars=185, base_price=500.0)
        # Healthy BTCUSDT stops out on last bar; SOLUSDT returns empty [] (HTTP 200 empty body); ETHUSDT caught up at bar[-2] (stagger)
        btc_perp = list(perp)
        btc_perp[-1] = Candle(
            btc_perp[-1].open_time_ms, btc_perp[-1].close_time_ms, 495.0, 496.0, 480.0, 485.0, 800.0, 400.0
        )
        now_utc = datetime.fromtimestamp((perp[-1].close_time_ms + 60_000) / 1000.0, tz=timezone.utc)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now_utc

        def fk(sym: str, interval: str, days: int = 35, market: str = "perp", end_time_ms: int | None = None):
            if sym == "SOLUSDT":
                return []  # Empty HTTP 200 body
            if sym == "BTCUSDT":
                return btc_perp if market == "perp" else spot
            return perp if market == "perp" else spot

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            db = StateDB(data_dir / "state.sqlite")
            try:
                prev_seen = perp[-2].close_time_ms
                btc_pos = {
                    "symbol": "BTCUSDT", "sleeve": "CTA", "tier": "CORE", "direction": "LONG",
                    "leverage": 5.0, "margin_allocated_usdt": 100.0, "est_liq_price": 400.0,
                    "opened_at_ms": perp[-4].close_time_ms, "entry": 500.0, "qty": 1.0, "notional": 500.0,
                    "risk_usdt": 10.0, "initial_stop": 490.0, "trail_stop": 490.0, "extreme": 500.0,
                    "funding_pnl": 0.0, "legs_filled": 1, "pending_legs": [],
                }
                for ak, eq in (("v3.5-cta-core-h1", 10000.0), ("cta-s2-500", 500.0)):
                    db.save_paper_state(
                        {
                            "strategy_version": ak,
                            "equity_usdt": eq,
                            "initial_equity_usdt": eq,
                            "open_positions": {"BTCUSDT": dict(btc_pos)},
                            "closed_trades": [],
                            "closed_count": 0,
                            "last_bar_ms_by_symbol": {s: prev_seen for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT")},
                        },
                        account_key=ak,
                    )
            finally:
                db.close()

            repo_root = Path(__file__).resolve().parent.parent
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", data_dir / "paper_state.json"),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="c" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value={}),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value={}),
                patch.object(paper_loop, "fetch_exchange_filters", return_value=DEFAULT_EXCHANGE_FILTERS),
                patch.object(paper_loop, "fetch_klines", side_effect=fk),
                patch.object(paper_loop, "fetch_funding_history", return_value=funding),
                patch.object(paper_loop, "datetime", FixedDateTime),
            ):
                summary = paper_loop.run_all_playbooks_cycle(allow_dirty=True, repo_root=repo_root)

            for ak in ("v3.5-cta-core-h1", "cta-s2-500"):
                pb_sum = summary["playbooks"][ak]
                self.assertEqual(pb_sum["exit_code"], 4)
                self.assertTrue(pb_sum["degraded_data"])
                # Phase 1 healthy BTCUSDT exit STILL executed!
                self.assertEqual(len(pb_sum["closed_now"]), 1)
                self.assertEqual(pb_sum["closed_now"][0]["symbol"], "BTCUSDT")
                self.assertEqual(pb_sum["new_entries"], [])

            db_check = StateDB(data_dir / "state.sqlite")
            try:
                for ak in ("v3.5-cta-core-h1", "cta-s2-500"):
                    cyc = db_check.conn.execute(
                        "SELECT bar_close_ms, status FROM paper_cycles WHERE account_key = ? ORDER BY id DESC LIMIT 1",
                        (ak,),
                    ).fetchone()
                    self.assertIsNone(cyc["bar_close_ms"])
                    self.assertEqual(cyc["status"], "COMPLETED")
                    aud = db_check.load_latest_bar_audit(ak)
                    self.assertEqual(aud["soak_status"], "DEGRADED_DATA")
                    self.assertEqual(int(aud["bar_close_ms"]), int(perp[-1].close_time_ms))
                    self._assert_diagnostics_ui_safe(self, aud["diagnostics"])
                # Zero false Tier-2 failed events
                failed_cnt = db_check.conn.execute(
                    "SELECT COUNT(*) FROM paper_events WHERE event_type = 'paper.cycle.failed.v1'"
                ).fetchone()[0]
                self.assertEqual(int(failed_cnt), 0)
            finally:
                db_check.close()

    def test_filter_provenance_no_false_degraded_and_soak_kill_no_duplication(self) -> None:
        perp, spot, funding = _make_flat_series(total_bars=185, base_price=500.0)
        now_utc = datetime.fromtimestamp((perp[-1].close_time_ms + 60_000) / 1000.0, tz=timezone.utc)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now_utc

        def fake_filters_default(symbols=None, *, cache_path=None, ttl_sec=86400.0, meta_out=None):
            if meta_out is not None:
                meta_out.update({"source": "default_fallback", "fetched_at_epoch_sec": None, "error": "TimeoutError: down"})
            return dict(DEFAULT_EXCHANGE_FILTERS)

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            db = StateDB(data_dir / "state.sqlite")
            try:
                # Seed cta-s2-500 with liquidations_count=1 -> already KILL_TRIGGERED, then DEGRADED_DATA most recent!
                base_ts = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
                with db.transaction():
                    db.record_bar_audit(
                        account_key="cta-s2-500",
                        scanned_at_utc=base_ts.isoformat(),
                        bar_close_ms=perp[-3].close_time_ms,
                        strategy_version="cta-s2-500",
                        macro_regime="ALLOW",
                        cb_locked=False,
                        cb_reason=None,
                        soak_status="KILL_TRIGGERED",
                        liquidations_count=1,
                        diagnostics={},
                        filter_skips={},
                        errors=[],
                    )
                    db.record_bar_audit(
                        account_key="cta-s2-500",
                        scanned_at_utc=(base_ts + timedelta(hours=4)).isoformat(),
                        bar_close_ms=perp[-2].close_time_ms,
                        strategy_version="cta-s2-500",
                        macro_regime="ALLOW",
                        cb_locked=False,
                        cb_reason=None,
                        soak_status="DEGRADED_DATA",
                        liquidations_count=1,
                        diagnostics={},
                        filter_skips={},
                        errors=["transient"],
                    )
                db.save_paper_state(
                    {
                        "strategy_version": "cta-s2-500",
                        "equity_usdt": 400.0,
                        "initial_equity_usdt": 500.0,
                        "liquidations_count": 1,
                        "open_positions": {},
                        "closed_trades": [],
                        "last_bar_ms_by_symbol": {s: perp[-2].close_time_ms for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT")},
                    },
                    account_key="cta-s2-500",
                )
            finally:
                db.close()

            repo_root = Path(__file__).resolve().parent.parent
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", data_dir / "paper_state.json"),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="c" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value={}),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value={}),
                patch.object(paper_loop, "fetch_exchange_filters", side_effect=fake_filters_default),
                patch.object(paper_loop, "fetch_klines", return_value=perp),
                patch.object(paper_loop, "fetch_funding_history", return_value=funding),
                patch.object(paper_loop, "datetime", FixedDateTime),
            ):
                summary = paper_loop.run_all_playbooks_cycle(allow_dirty=True, repo_root=repo_root)

            # default_fallback logs provenance but does NOT flip healthy cycle to exit 4 / DEGRADED_DATA
            self.assertEqual(summary["playbooks"]["v3.5-cta-core-h1"]["exit_code"], 0)
            self.assertEqual(summary["playbooks"]["cta-s2-500"]["exit_code"], 0)
            self.assertEqual(summary["exchange_filters_provenance"]["source"], "default_fallback")
            db_check = StateDB(data_dir / "state.sqlite")
            try:
                aud_h1 = db_check.load_latest_bar_audit("v3.5-cta-core-h1")
                self.assertEqual(aud_h1["soak_status"], "PASS")
                self._assert_diagnostics_ui_safe(self, aud_h1["diagnostics"])
                self.assertEqual(aud_h1["diagnostics"]["BTCUSDT"]["exchange_filters_source"], "default_fallback")
                # Must NOT emit duplicate SOAK_KILL_TRIGGERED when prior operational status was already KILL_TRIGGERED
                soak_kills = db_check.conn.execute(
                    "SELECT COUNT(*) FROM paper_events WHERE event_type = 'paper.risk.guard_triggered.v1' AND idempotency_key LIKE '%SOAK_KILL_TRIGGERED%'"
                ).fetchone()[0]
                self.assertEqual(int(soak_kills), 0)
            finally:
                db_check.close()

    def test_cli_exit_precedence_1_over_5_over_4_over_0(self) -> None:
        cases = [
            ({"has_failures": True, "failed_playbooks": ["a"], "playbooks": {"b": {"exit_code": 5}, "c": {"exit_code": 4}}}, 1),
            ({"has_failures": False, "playbooks": {"a": {"exit_code": 5}, "b": {"exit_code": 4}}}, 5),
            ({"has_failures": False, "playbooks": {"a": {"exit_code": 0}, "b": {"exit_code": 4}}}, 4),
            ({"has_failures": False, "playbooks": {"a": {"exit_code": 0}}}, None),
        ]
        for fake_summary, expected_code in cases:
            with (
                patch.object(paper_loop, "run_all_playbooks_cycle", return_value=fake_summary),
                patch.object(paper_loop.sys, "argv", ["paper_loop.py", "--all-playbooks", "--allow-dirty"]),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                if expected_code is None:
                    paper_loop.main()
                else:
                    with self.assertRaises(SystemExit) as cm:
                        paper_loop.main()
                    self.assertEqual(cm.exception.code, expected_code)

    def test_candle_stagger_settles_earlier_bars_and_marks_trailing_stagger_degraded(self) -> None:
        # Bars 181, 182 are unseen; ETHUSDT only closed up to bar 181 while BTCUSDT..LINKUSDT closed up to bar 182
        perp, spot, funding = _make_flat_series(total_bars=185, base_price=500.0)
        eth_perp = perp[:-1]
        eth_spot = spot[:-1]
        eth_funding = [f for f in funding if f.funding_time_ms <= eth_perp[-1].close_time_ms]
        now_utc = datetime.fromtimestamp((perp[-1].close_time_ms + 60_000) / 1000.0, tz=timezone.utc)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now_utc

        def fk(sym: str, interval: str, days: int = 35, market: str = "perp", end_time_ms: int | None = None):
            if sym == "ETHUSDT":
                return eth_perp if market == "perp" else eth_spot
            return perp if market == "perp" else spot

        def ff(sym: str, days: int = 35, end_time_ms: int | None = None):
            return eth_funding if sym == "ETHUSDT" else funding

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            db = StateDB(data_dir / "state.sqlite")
            try:
                prev_seen = perp[-3].close_time_ms
                profile = get_strategy_profile("v3.5-cta-core-h1")
                db.save_paper_state(
                    {
                        "strategy_version": profile.strategy_version,
                        "equity_usdt": 10000.0,
                        "open_positions": {},
                        "closed_trades": [],
                        "last_bar_ms_by_symbol": {s: prev_seen for s in profile.universe},
                    },
                    account_key=profile.name,
                )
            finally:
                db.close()

            repo_root = Path(__file__).resolve().parent.parent
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", data_dir / "paper_state.json"),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="c" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value={}),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value={}),
                patch.object(paper_loop, "fetch_exchange_filters", return_value=DEFAULT_EXCHANGE_FILTERS),
                patch.object(paper_loop, "fetch_klines", side_effect=fk),
                patch.object(paper_loop, "fetch_funding_history", side_effect=ff),
                patch.object(paper_loop, "datetime", FixedDateTime),
            ):
                summary = paper_loop.run_paper_cycle(allow_dirty=True, repo_root=repo_root)

            self.assertEqual(summary["bars_replayed"], 2)
            self.assertEqual(summary["exit_code"], 4)
            self.assertTrue(summary["degraded_data"])
            db_check = StateDB(data_dir / "state.sqlite")
            try:
                rows = db_check.conn.execute(
                    "SELECT bar_close_ms, status FROM paper_cycles WHERE account_key = ? ORDER BY id ASC",
                    ("v3.5-cta-core-h1",),
                ).fetchall()
                # Bar[-2] settled cleanly COMPLETED; bar[-1] staggered has bar_close_ms=None!
                self.assertEqual(rows[0]["bar_close_ms"], perp[-2].close_time_ms)
                self.assertIsNone(rows[1]["bar_close_ms"])
                aud = db_check.load_latest_bar_audit("v3.5-cta-core-h1")
                self.assertEqual(aud["soak_status"], "DEGRADED_DATA")
                self.assertEqual(int(aud["bar_close_ms"]), int(perp[-1].close_time_ms))
                self._assert_diagnostics_ui_safe(self, aud["diagnostics"])
            finally:
                db_check.close()

    def test_compute_required_lookback_days_auto_expands_and_caps_at_72(self) -> None:
        now_ms = 1_765_000_000_000
        # 170 missed bars (<= 180) -> expands above 35d cleanly up to <= 72d
        req_170 = paper_loop._compute_required_lookback_days(
            [({"last_bar_ms_by_symbol": {"BTCUSDT": now_ms - 170 * BAR_MS}}, ("BTCUSDT",))],
            base_days_warmup=35,
            now_ms=now_ms,
        )
        self.assertGreater(req_170, 35)
        self.assertLessEqual(req_170, MAX_FETCH_DAYS)

        # >180 missed bars excluded -> falls back to base_days_warmup=35
        req_190 = paper_loop._compute_required_lookback_days(
            [({"last_bar_ms_by_symbol": {"BTCUSDT": now_ms - 190 * BAR_MS}}, ("BTCUSDT",))],
            base_days_warmup=35,
            now_ms=now_ms,
        )
        self.assertEqual(req_190, 35)


class TestSlice2B4DaemonChaosAndSeam(unittest.TestCase):
    def test_powershell_daemon_once_banner_alert_and_lock_contention(self) -> None:
        if os.name != "nt":
            self.skipTest("PowerShell daemon integration test requires Windows")
        ps_exe = shutil.which("powershell.exe") or "powershell.exe"
        repo_root = Path(__file__).resolve().parent.parent
        src_ps1 = repo_root / "scripts" / "run-paper-daemon.ps1"
        src_yaml = repo_root / "config" / "playbooks.yaml"

        with tempfile.TemporaryDirectory() as tmp:
            sandbox = Path(tmp) / "sandbox"
            (sandbox / "scripts").mkdir(parents=True, exist_ok=True)
            (sandbox / "config").mkdir(parents=True, exist_ok=True)
            (sandbox / "bin").mkdir(parents=True, exist_ok=True)
            daemon_ps1 = sandbox / "scripts" / "run-paper-daemon.ps1"
            shutil.copy2(src_ps1, daemon_ps1)
            shutil.copy2(src_yaml, sandbox / "config" / "playbooks.yaml")

            log_file = sandbox / "python_calls.log"
            py_stub = sandbox / "bin" / "python.bat"
            py_stub.write_text(
                "\n".join(
                    [
                        "@echo off",
                        "echo %*>>\"%STUB_LOG_FILE%\"",
                        "echo %* | findstr /C:\"paper_loop\" >nul",
                        "if %ERRORLEVEL%==0 exit /b %STUB_PAPER_EXIT%",
                        "echo %* | findstr /C:\"positioning\" >nul",
                        "if %ERRORLEVEL%==0 exit /b %STUB_POS_EXIT%",
                        "exit /b 0",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

            env = os.environ.copy()
            env["PATH"] = f"{sandbox / 'bin'};{env.get('PATH', '')}"
            env["STUB_LOG_FILE"] = str(log_file)
            env["STUB_PAPER_EXIT"] = "0"
            env["STUB_POS_EXIT"] = "0"

            # 1. Clean -Once pass -> exit 0, startup banner + escaped $0, zero alert call
            proc_ok = subprocess.run(
                [ps_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(daemon_ps1), "-Once"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stderr + proc_ok.stdout)
            self.assertIn("Startup Identity", proc_ok.stdout)
            self.assertIn("state.sqlite", proc_ok.stdout)
            self.assertIn("playbooks.yaml", proc_ok.stdout)
            self.assertIn("v3.5-cta-core-h1", proc_ok.stdout)
            self.assertIn("cta-s2-500", proc_ok.stdout)
            self.assertIn("$0 positioning refresh", proc_ok.stdout)
            calls_ok = log_file.read_text(encoding="utf-8")
            self.assertIn("-m engine.execution.paper_loop --all-playbooks", calls_ok)
            self.assertNotIn("advisor.cli alert", calls_ok)

            # 2. Non-zero exit (4 DEGRADED_DATA) + positioning warning -> Telegram alert fires & daemon exits 4
            log_file.unlink(missing_ok=True)
            env["STUB_PAPER_EXIT"] = "4"
            env["STUB_POS_EXIT"] = "1"
            proc_deg = subprocess.run(
                [ps_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(daemon_ps1), "-Once"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc_deg.returncode, 4, proc_deg.stderr + proc_deg.stdout)
            calls_deg = log_file.read_text(encoding="utf-8")
            self.assertIn("advisor.cli alert", calls_deg)
            self.assertIn("exited with code 4 (DEGRADED_DATA)", calls_deg)

            # 3. Exclusive lock contention -> exits 3 without launching paper_loop
            log_file.unlink(missing_ok=True)
            lock_path = sandbox / "data" / "paper_daemon.lock"
            holder_cmd = (
                f"$fs=[System.IO.FileStream]::new('{lock_path}',[System.IO.FileMode]::OpenOrCreate,"
                "[System.IO.FileAccess]::ReadWrite,[System.IO.FileShare]::None);"
                "[Console]::Out.WriteLine('LOCKED');[Console]::Out.Flush();"
                "[Console]::In.ReadLine()|Out-Null;$fs.Dispose()"
            )
            holder = subprocess.Popen(
                [ps_exe, "-NoProfile", "-Command", holder_cmd],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                ready = holder.stdout.readline().strip() if holder.stdout else ""
                self.assertEqual(ready, "LOCKED")
                proc_locked = subprocess.run(
                    [ps_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(daemon_ps1), "-Once"],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(proc_locked.returncode, 3, proc_locked.stderr + proc_locked.stdout)
                self.assertFalse(log_file.exists())
            finally:
                if holder.stdin:
                    try:
                        holder.stdin.write("\n")
                        holder.stdin.flush()
                    except Exception:
                        pass
                for pipe in (holder.stdin, holder.stdout, holder.stderr):
                    if pipe is not None:
                        pipe.close()
                holder.wait(timeout=10)
                lock_path.unlink(missing_ok=True)

    def test_mid_catchup_crash_resume_and_unmocked_readonly_core_reader_seam(self) -> None:
        # 4 unseen bars: inject crash on bar 2 of 4 -> bar 1 stays committed, retry finishes bars 2..4 cleanly!
        bar_181_dt = datetime(2026, 12, 6, 0, 0, 0, tzinfo=timezone.utc)
        start_open_ms = int(bar_181_dt.timestamp() * 1000) - 181 * BAR_MS
        perp, spot, funding = _make_flat_series(start_open_ms=start_open_ms, total_bars=185, base_price=500.0)
        stop_b = perp[182]
        perp[182] = Candle(stop_b.open_time_ms, stop_b.close_time_ms, 495.0, 496.0, 480.0, 485.0, 800.0, 400.0)
        now_utc = datetime.fromtimestamp((perp[-1].close_time_ms + 60_000) / 1000.0, tz=timezone.utc)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now_utc

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            db_path = data_dir / "state.sqlite"
            db = StateDB(db_path)
            try:
                prev_seen = perp[180].close_time_ms
                pos = {
                    "symbol": "BTCUSDT", "sleeve": "CTA", "tier": "CORE", "direction": "LONG",
                    "leverage": 5.0, "margin_allocated_usdt": 100.0, "est_liq_price": 400.0,
                    "opened_at_ms": perp[179].close_time_ms, "entry": 500.0, "qty": 1.0, "notional": 500.0,
                    "risk_usdt": 10.0, "initial_stop": 490.0, "trail_stop": 490.0, "extreme": 500.0,
                    "funding_pnl": 0.0, "legs_filled": 1, "pending_legs": [],
                }
                for ak, eq in (("v3.5-cta-core-h1", 10000.0), ("cta-s2-500", 500.0)):
                    db.save_paper_state(
                        {
                            "strategy_version": ak,
                            "equity_usdt": eq,
                            "initial_equity_usdt": eq,
                            "open_positions": {"BTCUSDT": dict(pos)},
                            "closed_trades": [],
                            "closed_count": 0,
                            "last_bar_ms_by_symbol": {s: prev_seen for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT")},
                        },
                        account_key=ak,
                    )
            finally:
                db.close()

            orig_save = StateDB.save_paper_state
            s2_saves = {"n": 0}

            def crash_bar2_s2(self_db: StateDB, state: dict, account_key: str = "default", **kwargs):
                orig_save(self_db, state, account_key=account_key, **kwargs)
                if account_key == "cta-s2-500":
                    s2_saves["n"] += 1
                    if s2_saves["n"] == 2:
                        raise RuntimeError("mid-catchup simulated disk error on bar 2")

            repo_root = Path(__file__).resolve().parent.parent
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", data_dir / "paper_state.json"),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="c" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value={}),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value={}),
                patch.object(paper_loop, "fetch_exchange_filters", return_value=DEFAULT_EXCHANGE_FILTERS),
                patch.object(paper_loop, "fetch_klines", side_effect=lambda sym, interval, days=35, market="perp", end_time_ms=None: perp if market == "perp" else spot),
                patch.object(paper_loop, "fetch_funding_history", return_value=funding),
                patch.object(paper_loop, "datetime", FixedDateTime),
            ):
                with patch.object(StateDB, "save_paper_state", crash_bar2_s2):
                    sum_crash = paper_loop.run_all_playbooks_cycle(allow_dirty=True, repo_root=repo_root)

                self.assertEqual(sum_crash["playbooks"]["v3.5-cta-core-h1"]["bars_replayed"], 4)
                self.assertTrue(sum_crash["playbooks"]["cta-s2-500"]["failed"])
                # Bar 1 of S2 committed cleanly to derived JSON in finally: even though bar 2 rolled back!
                s2_json = json.loads((data_dir / "paper_state_cta-s2-500.json").read_text(encoding="utf-8"))
                self.assertEqual(s2_json["last_bar_ms_by_symbol"]["BTCUSDT"], perp[181].close_time_ms)
                self.assertEqual(len(s2_json["closed_trades"]), 0)

                # Retry resumes cta-s2-500 cleanly from bar 182..184 (3 remaining bars), primary is clean NOOP!
                sum_resume = paper_loop.run_all_playbooks_cycle(allow_dirty=True, repo_root=repo_root)
                self.assertFalse(sum_resume["has_failures"])
                self.assertTrue(sum_resume["playbooks"]["v3.5-cta-core-h1"]["idempotent_noop"])
                self.assertEqual(sum_resume["playbooks"]["cta-s2-500"]["bars_replayed"], 3)
                self.assertEqual(len(sum_resume["playbooks"]["cta-s2-500"]["closed_now"]), 1)

            # Simulate a subsequent DEGRADED_DATA cycle and verify unmocked ReadOnlyCoreReader across BOTH accounts
            db_deg = StateDB(db_path)
            try:
                max_ts = db_deg.load_max_audit_or_snapshot_ts("cta-s2-500") or now_utc
                with db_deg.transaction():
                    db_deg.record_bar_audit(
                        account_key="cta-s2-500",
                        scanned_at_utc=(max_ts + timedelta(microseconds=1)).isoformat(),
                        bar_close_ms=perp[-1].close_time_ms,
                        strategy_version="cta-s2-500",
                        macro_regime="ALLOW",
                        cb_locked=False,
                        cb_reason=None,
                        soak_status="DEGRADED_DATA",
                        liquidations_count=0,
                        diagnostics={"BTCUSDT": {"close": float(perp[-1].close), "blocking_reason": "DEGRADED_DATA"}},
                        filter_skips={},
                        errors=["SOLUSDT: transient timeout"],
                    )
                self.assertEqual(db_deg.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                trades_s2 = db_deg.conn.execute(
                    "SELECT COUNT(*) FROM paper_trades WHERE account_key = 'cta-s2-500'"
                ).fetchone()[0]
                self.assertEqual(int(trades_s2), 1)
            finally:
                db_deg.close()

            reader = ReadOnlyCoreReader(db_path, core_data_dir=data_dir)
            tel_h1 = reader.load_playbook_telemetry("v3.5-cta-core-h1", initial_equity=10000.0)
            tel_s2 = reader.load_playbook_telemetry("cta-s2-500", initial_equity=500.0)
            self.assertEqual(tel_h1["trades_count"], 1)
            self.assertEqual(tel_s2["trades_count"], 1)
            self.assertEqual(tel_s2["soak_status"], "DEGRADED_DATA")

    def test_divergent_per_symbol_watermarks_never_double_manage_or_regress(self) -> None:
        perp, spot, funding = _make_flat_series(total_bars=185, base_price=500.0)
        # Bar 182 has low 480 triggering stop-out on BTCUSDT, EXCEPT BTCUSDT is ALREADY caught up through bar 184!
        # Meanwhile ETHUSDT lags 3 bars behind (watermark at bar 181) and replays bars 182..184.
        b_stop = perp[182]
        perp[182] = Candle(b_stop.open_time_ms, b_stop.close_time_ms, 495.0, 496.0, 480.0, 485.0, 800.0, 400.0)
        now_utc = datetime.fromtimestamp((perp[-1].close_time_ms + 60_000) / 1000.0, tz=timezone.utc)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now_utc

        profile = get_strategy_profile("v3.5-cta-core-h1")
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            db = StateDB(data_dir / "state.sqlite")
            try:
                btc_pos = {
                    "symbol": "BTCUSDT", "sleeve": "CTA", "tier": "CORE", "direction": "LONG",
                    "leverage": 5.0, "margin_allocated_usdt": 100.0, "est_liq_price": 400.0,
                    "opened_at_ms": perp[184].close_time_ms, "entry": 500.0, "qty": 1.0, "notional": 500.0,
                    "risk_usdt": 10.0, "initial_stop": 490.0, "trail_stop": 490.0, "extreme": 500.0,
                    "funding_pnl": 0.0, "legs_filled": 1, "pending_legs": [],
                }
                watermarks = {s: perp[184].close_time_ms for s in profile.universe}
                watermarks["ETHUSDT"] = perp[181].close_time_ms  # ONLY ETHUSDT lags behind!
                db.save_paper_state(
                    {
                        "strategy_version": profile.strategy_version,
                        "equity_usdt": 10000.0,
                        "open_positions": {"BTCUSDT": btc_pos},
                        "closed_trades": [],
                        "closed_count": 0,
                        "last_bar_ms_by_symbol": watermarks,
                    },
                    account_key=profile.name,
                )
            finally:
                db.close()

            repo_root = Path(__file__).resolve().parent.parent
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", data_dir / "paper_state.json"),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="c" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value={}),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value={}),
                patch.object(paper_loop, "fetch_exchange_filters", return_value=DEFAULT_EXCHANGE_FILTERS),
                patch.object(paper_loop, "fetch_klines", side_effect=lambda sym, interval, days=35, market="perp", end_time_ms=None: perp if market == "perp" else spot),
                patch.object(paper_loop, "fetch_funding_history", return_value=funding),
                patch.object(paper_loop, "datetime", FixedDateTime),
            ):
                summary = paper_loop.run_paper_cycle(allow_dirty=True, repo_root=repo_root)

            # BTCUSDT watermark stayed >= perp[184] and BTCUSDT was NOT closed during ETHUSDT's replay!
            self.assertEqual(summary["bars_replayed"], 3)
            self.assertEqual(summary["closed_now"], [])
            self.assertEqual(summary["open_positions"], ["BTCUSDT"])
            db_check = StateDB(data_dir / "state.sqlite")
            try:
                loaded = db_check.load_paper_state(profile.name)
                self.assertEqual(loaded["last_bar_ms_by_symbol"]["BTCUSDT"], perp[184].close_time_ms)
                self.assertEqual(loaded["last_bar_ms_by_symbol"]["ETHUSDT"], perp[184].close_time_ms)
            finally:
                db_check.close()


class TestSlice2B5ReviewRegressionFixes(unittest.TestCase):
    def test_spot_included_in_digest_matches_pr2a_and_detects_spot_tampering(self) -> None:
        perp, spot, funding = _make_flat_series(total_bars=185, base_price=500.0)
        now_utc = datetime.fromtimestamp((perp[-1].close_time_ms + 60_000) / 1000.0, tz=timezone.utc)
        profile = get_strategy_profile("v3.5-cta-core-h1")

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now_utc

        tamper_spot = {"on": False}

        def fk(sym: str, interval: str, days: int = 35, market: str = "perp", end_time_ms: int | None = None):
            if market == "spot" and tamper_spot["on"] and sym == "BTCUSDT":
                mod = list(spot)
                last = mod[-1]
                mod[-1] = Candle(
                    last.open_time_ms,
                    last.close_time_ms,
                    last.open,
                    last.high,
                    last.low,
                    last.close,
                    last.volume + 500.0,
                    last.taker_buy_volume + 400.0,
                )
                return mod
            return list(perp if market == "perp" else spot)

        expected_datasets = {
            s: {"perp": perp, "spot": spot, "funding": funding}
            for s in profile.universe
        }
        expected_digest = paper_loop.compute_closed_bar_digest(
            expected_datasets, profile.universe, perp[-1].close_time_ms
        )

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            repo_root = Path(__file__).resolve().parent.parent
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", data_dir / "paper_state.json"),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="c" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value={}),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value={}),
                patch.object(paper_loop, "fetch_exchange_filters", return_value=DEFAULT_EXCHANGE_FILTERS),
                patch.object(paper_loop, "fetch_klines", side_effect=fk),
                patch.object(paper_loop, "fetch_funding_history", return_value=funding),
                patch.object(paper_loop, "datetime", FixedDateTime),
            ):
                paper_loop.run_paper_cycle(allow_dirty=True, repo_root=repo_root)
                db_check = StateDB(data_dir / "state.sqlite")
                try:
                    row = db_check.conn.execute(
                        "SELECT closed_bar_digest FROM paper_cycles WHERE account_key = ? ORDER BY id DESC LIMIT 1",
                        (profile.name,),
                    ).fetchone()
                    self.assertEqual(row["closed_bar_digest"], expected_digest)
                finally:
                    db_check.close()

                tamper_spot["on"] = True
                with self.assertRaises(paper_loop.CycleIdempotencyConflictError):
                    paper_loop.run_paper_cycle(allow_dirty=True, repo_root=repo_root)

    def test_open_position_missing_watermark_never_manages_entry_or_pre_entry_bars(self) -> None:
        perp, spot, funding = _make_flat_series(total_bars=185, base_price=500.0)
        # Put aggressive low=480 on BOTH bar 183 (pre-entry) and bar 184 (entry bar itself).
        for idx_hit in (183, 184):
            b = perp[idx_hit]
            perp[idx_hit] = Candle(b.open_time_ms, b.close_time_ms, 495.0, 496.0, 480.0, 485.0, 800.0, 400.0)
        now_utc = datetime.fromtimestamp((perp[-1].close_time_ms + 60_000) / 1000.0, tz=timezone.utc)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now_utc

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            db = StateDB(data_dir / "state.sqlite")
            try:
                btc_pos = {
                    "symbol": "BTCUSDT", "sleeve": "CTA", "tier": "CORE", "direction": "LONG",
                    "leverage": 5.0, "margin_allocated_usdt": 100.0, "est_liq_price": 400.0,
                    "opened_at_ms": perp[184].close_time_ms, "entry": 500.0, "qty": 1.0, "notional": 500.0,
                    "risk_usdt": 10.0, "initial_stop": 490.0, "trail_stop": 490.0, "extreme": 500.0,
                    "funding_pnl": 0.0, "legs_filled": 1, "pending_legs": [],
                }
                # BTCUSDT watermark missing (0), ETHUSDT lagged at bar 181 -> timeline=[182, 183, 184]
                wm = {s: perp[184].close_time_ms for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT")}
                wm["BTCUSDT"] = 0
                wm["ETHUSDT"] = perp[181].close_time_ms
                for ak, eq in (("v3.5-cta-core-h1", 10000.0), ("cta-s2-500", 500.0)):
                    db.save_paper_state(
                        {
                            "strategy_version": ak,
                            "equity_usdt": eq,
                            "initial_equity_usdt": eq,
                            "open_positions": {"BTCUSDT": dict(btc_pos)},
                            "closed_trades": [],
                            "closed_count": 0,
                            "last_bar_ms_by_symbol": dict(wm),
                        },
                        account_key=ak,
                    )
            finally:
                db.close()

            repo_root = Path(__file__).resolve().parent.parent
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", data_dir / "paper_state.json"),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="c" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value={}),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value={}),
                patch.object(paper_loop, "fetch_exchange_filters", return_value=DEFAULT_EXCHANGE_FILTERS),
                patch.object(paper_loop, "fetch_klines", side_effect=lambda sym, interval, days=35, market="perp", end_time_ms=None: perp if market == "perp" else spot),
                patch.object(paper_loop, "fetch_funding_history", return_value=funding),
                patch.object(paper_loop, "datetime", FixedDateTime),
            ):
                summary = paper_loop.run_all_playbooks_cycle(allow_dirty=True, repo_root=repo_root)

            for ak in ("v3.5-cta-core-h1", "cta-s2-500"):
                self.assertEqual(summary["playbooks"][ak]["closed_now"], [])
                self.assertEqual(summary["playbooks"][ak]["open_positions"], ["BTCUSDT"])

    def test_multibar_timeline_all_already_settled_returns_clean_noop(self) -> None:
        perp, spot, funding = _make_flat_series(total_bars=185, base_price=500.0)
        now_utc = datetime.fromtimestamp((perp[-1].close_time_ms + 60_000) / 1000.0, tz=timezone.utc)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now_utc

        repo_root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", data_dir / "paper_state.json"),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="c" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value={}),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value={}),
                patch.object(paper_loop, "fetch_exchange_filters", return_value=DEFAULT_EXCHANGE_FILTERS),
                patch.object(paper_loop, "fetch_klines", side_effect=lambda sym, interval, days=35, market="perp", end_time_ms=None: perp if market == "perp" else spot),
                patch.object(paper_loop, "fetch_funding_history", return_value=funding),
                patch.object(paper_loop, "datetime", FixedDateTime),
            ):
                # Rewind watermarks behind already-COMPLETED paper_cycles for bars 183 & 184 -> timeline has 2 already_settled bars!
                db = StateDB(data_dir / "state.sqlite")
                try:
                    for bar_ms in (perp[-2].close_time_ms, perp[-1].close_time_ms):
                        sliced = {
                            s: {
                                "perp": [c for c in perp if c.close_time_ms <= bar_ms],
                                "spot": [c for c in spot if c.close_time_ms <= bar_ms],
                                "funding": [f for f in funding if f.funding_time_ms <= bar_ms],
                            }
                            for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT")
                        }
                        dig = paper_loop.compute_closed_bar_digest(
                            sliced, ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT"), bar_ms
                        )
                        with db.transaction():
                            for ak in ("v3.5-cta-core-h1", "cta-s2-500"):
                                db.record_paper_cycle(
                                    {
                                        "account_key": ak,
                                        "scanned_at_utc": datetime.fromtimestamp(bar_ms / 1000.0, tz=timezone.utc).isoformat(),
                                        "bar_close_ms": bar_ms,
                                        "status": "COMPLETED",
                                        "closed_bar_digest": dig,
                                        "strategy_version": ak,
                                        "git_sha": "testsha",
                                        "working_tree_status": "clean",
                                        "allow_dirty": True,
                                        "config_hash": "cfg",
                                        "code_hash": "c" * 64,
                                        "equity_usdt": 10000.0 if ak == "v3.5-cta-core-h1" else 500.0,
                                        "macro_regime": "ALLOW",
                                        "cb_locked": False,
                                        "open_positions_count": 0,
                                        "new_entries_count": 0,
                                        "closed_count": 0,
                                        "errors": [],
                                    },
                                    account_key=ak,
                                )
                    for ak, eq in (("v3.5-cta-core-h1", 10000.0), ("cta-s2-500", 500.0)):
                        db.save_paper_state(
                            {
                                "strategy_version": ak,
                                "equity_usdt": eq,
                                "initial_equity_usdt": eq,
                                "open_positions": {},
                                "closed_trades": [],
                                "last_bar_ms_by_symbol": {s: perp[-3].close_time_ms for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT")},
                            },
                            account_key=ak,
                        )
                finally:
                    db.close()

                summary = paper_loop.run_all_playbooks_cycle(allow_dirty=True, repo_root=repo_root)
                self.assertEqual(summary["exit_code"], 0)
                self.assertFalse(summary["has_failures"])
                self.assertTrue(summary["playbooks"]["v3.5-cta-core-h1"]["idempotent_noop"])
                self.assertTrue(summary["playbooks"]["cta-s2-500"]["idempotent_noop"])

    def test_staggered_open_symbol_freezes_mtm_skips_catchup_telemetry_and_outer_err_slot(self) -> None:
        perp, spot, funding = _make_flat_series(total_bars=185, base_price=500.0)
        # BTCUSDT only closed through perp[-2], while siblings closed through perp[-1]; prev_seen=perp[-4] -> 3 bars (2 catchup + 1 live staggered)
        btc_perp = perp[:-1]
        btc_spot = spot[:-1]
        btc_funding = [f for f in funding if f.funding_time_ms <= btc_perp[-1].close_time_ms]
        now_utc = datetime.fromtimestamp((perp[-1].close_time_ms + 60_000) / 1000.0, tz=timezone.utc)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now_utc

        def fk(sym: str, interval: str, days: int = 35, market: str = "perp", end_time_ms: int | None = None):
            if sym == "BTCUSDT":
                return btc_perp if market == "perp" else btc_spot
            return perp if market == "perp" else spot

        def ff(sym: str, days: int = 35, end_time_ms: int | None = None):
            return btc_funding if sym == "BTCUSDT" else funding

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            db = StateDB(data_dir / "state.sqlite")
            try:
                pos = {
                    "symbol": "BTCUSDT", "sleeve": "CTA", "tier": "CORE", "direction": "LONG",
                    "leverage": 5.0, "margin_allocated_usdt": 100.0, "est_liq_price": 300.0,
                    "opened_at_ms": perp[-5].close_time_ms, "entry": 450.0, "qty": 1.0, "notional": 450.0,
                    "risk_usdt": 10.0, "initial_stop": 410.0, "trail_stop": 410.0, "extreme": 500.0,
                    "funding_pnl": 0.0, "legs_filled": 1, "pending_legs": [],
                }
                for ak, eq, pk, dd in (("v3.5-cta-core-h1", 10000.0, 10500.0, 4.7619), ("cta-s2-500", 500.0, 550.0, 9.0909)):
                    db.save_paper_state(
                        {
                            "strategy_version": ak,
                            "equity_usdt": eq,
                            "initial_equity_usdt": eq,
                            "peak_mtm_equity": pk,
                            "mtm_dd_pct": dd,
                            "open_positions": {"BTCUSDT": dict(pos)},
                            "closed_trades": [],
                            "closed_count": 0,
                            "last_bar_ms_by_symbol": {s: perp[-4].close_time_ms for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT")},
                        },
                        account_key=ak,
                    )
            finally:
                db.close()

            repo_root = Path(__file__).resolve().parent.parent
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", data_dir / "paper_state.json"),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="c" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value={}),
                patch.object(
                    paper_loop,
                    "fetch_perp_book_tickers",
                    return_value={
                        s: {"bid_price": 499.9, "ask_price": 500.1, "mid_price": 500.0}
                        for s in ("ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT")
                    },
                ),
                patch.object(paper_loop, "fetch_exchange_filters", return_value=DEFAULT_EXCHANGE_FILTERS),
                patch.object(paper_loop, "fetch_klines", side_effect=fk),
                patch.object(paper_loop, "fetch_funding_history", side_effect=ff),
                patch.object(paper_loop, "datetime", FixedDateTime),
            ):
                summary = paper_loop.run_all_playbooks_cycle(allow_dirty=True, repo_root=repo_root)

            db_check = StateDB(data_dir / "state.sqlite")
            try:
                for ak, eq, pk, dd in (("v3.5-cta-core-h1", 10000.0, 10500.0, 4.7619), ("cta-s2-500", 500.0, 550.0, 9.0909)):
                    snaps = db_check.load_equity_snapshots(ak)
                    # Final staggered snapshot must keep BTCUSDT open and freeze mtm_equity_usdt == closed equity (never stale bar[-2] close or pos['entry'])
                    self.assertEqual(snaps[-1]["open_positions_count"], 1)
                    self.assertEqual(snaps[-1]["mtm_equity_usdt"], eq)
                    self.assertGreaterEqual(snaps[-1]["peak_mtm_equity"], pk)
                    aud = db_check.load_latest_bar_audit(ak)
                    self.assertEqual(aud["soak_status"], "DEGRADED_DATA")
                    self.assertNotIn("BTCUSDT", aud["diagnostics"])
                    self.assertEqual(aud["diagnostics"]["ETHUSDT"]["blocking_reason"], "DEGRADED_DATA_MISSING_FEED")
                    # Quote telemetry persisted ONLY on final bar (5 covered symbols total, NOT 3 * 5 = 15)!
                    qt_cnt = db_check.conn.execute(
                        "SELECT COUNT(*) FROM paper_quote_telemetry WHERE account_key = ?", (ak,)
                    ).fetchone()[0]
                    self.assertEqual(int(qt_cnt), 5)
            finally:
                db_check.close()

    def test_outer_post_commit_error_uses_monotonic_slot_and_empty_exchangeinfo_rejected(self) -> None:
        perp, spot, funding = _make_flat_series(total_bars=185, base_price=500.0)
        now_utc = datetime.fromtimestamp((perp[-1].close_time_ms + 60_000) / 1000.0, tz=timezone.utc)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now_utc

        # 1. Empty / partial exchangeInfo HTTP 200 falls back WITHOUT poisoning cache as 'live'
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "ex.json"
            meta: dict[str, object] = {}
            with patch("engine.providers.binance_rest._http_get_json", return_value={"symbols": []}):
                fetch_exchange_filters(["BTCUSDT"], cache_path=cache_path, meta_out=meta)
            self.assertEqual(meta["source"], "default_fallback")
            self.assertIn("missing symbols", str(meta["error"]))
            self.assertFalse(cache_path.exists())

            # 2. Outer failure in finally: snapshot write uses strictly monotonic Tier-2 slot > committed audit
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            orig_write = paper_loop._write_account_derived_snapshots

            def fail_s2_json(**kwargs):
                if kwargs["account_key"] == "cta-s2-500":
                    raise OSError("simulated derived json write failure")
                orig_write(**kwargs)

            repo_root = Path(__file__).resolve().parent.parent
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", data_dir / "paper_state.json"),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="c" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value={}),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value={}),
                patch.object(paper_loop, "fetch_exchange_filters", return_value=DEFAULT_EXCHANGE_FILTERS),
                patch.object(paper_loop, "fetch_klines", side_effect=lambda sym, interval, days=35, market="perp", end_time_ms=None: perp if market == "perp" else spot),
                patch.object(paper_loop, "fetch_funding_history", return_value=funding),
                patch.object(paper_loop, "_write_account_derived_snapshots", side_effect=fail_s2_json),
                patch.object(paper_loop, "datetime", FixedDateTime),
            ):
                summary = paper_loop.run_all_playbooks_cycle(allow_dirty=True, repo_root=repo_root)

            self.assertEqual(summary["exit_code"], 1)
            db_check = StateDB(data_dir / "state.sqlite")
            try:
                aud_rows = db_check.conn.execute(
                    "SELECT scanned_at_utc, bar_close_ms, soak_status FROM paper_bar_audits WHERE account_key = 'cta-s2-500' ORDER BY scanned_at_utc ASC"
                ).fetchall()
                self.assertEqual([r["soak_status"] for r in aud_rows], ["PASS", "ERROR"])
                self.assertGreater(aud_rows[1]["scanned_at_utc"], aud_rows[0]["scanned_at_utc"])
                self.assertEqual(int(aud_rows[1]["bar_close_ms"]), int(perp[-1].close_time_ms))
                ev_row = db_check.conn.execute(
                    "SELECT payload_json FROM paper_events WHERE event_type = 'paper.cycle.failed.v1' AND aggregate_id LIKE 'cta-s2-500:%' ORDER BY sequence DESC LIMIT 1"
                ).fetchone()
                ev_payload = json.loads(ev_row["payload_json"])
                self.assertFalse(ev_payload["rollback_confirmed"])
                self.assertEqual(ev_payload["error_stage"], "post_commit_snapshot")
                self.assertEqual(int(ev_payload["bar_close_ms"]), int(perp[-1].close_time_ms))
            finally:
                db_check.close()

    def test_staggered_recovery_5_synced_1_lagging_forces_exit_4_and_catchup_no_live_telemetry(self) -> None:
        perp, spot, funding = _make_flat_series(total_bars=186, base_price=500.0)
        # Bar -2 = 04:00, Bar -1 = 08:00.
        # 5 symbols caught up at 08:00 (perp[-1]); LINKUSDT lagged at 00:00 (perp[-3]) and recovers 04:00 ONLY (perp[:-1]).
        link_perp = perp[:-1]
        link_spot = spot[:-1]
        link_funding = [f for f in funding if f.funding_time_ms <= link_perp[-1].close_time_ms]
        now_utc = datetime.fromtimestamp((perp[-1].close_time_ms + 60_000) / 1000.0, tz=timezone.utc)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now_utc

        def fk(sym: str, interval: str, days: int = 35, market: str = "perp", end_time_ms: int | None = None):
            if sym == "LINKUSDT":
                return link_perp if market == "perp" else link_spot
            return perp if market == "perp" else spot

        def ff(sym: str, days: int = 35, end_time_ms: int | None = None):
            return link_funding if sym == "LINKUSDT" else funding

        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            db = StateDB(data_dir / "state.sqlite")
            try:
                wm = {s: perp[-1].close_time_ms for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT")}
                wm["LINKUSDT"] = perp[-3].close_time_ms
                for ak, eq in (("v3.5-cta-core-h1", 10000.0), ("cta-s2-500", 500.0)):
                    db.save_paper_state(
                        {
                            "strategy_version": ak,
                            "equity_usdt": eq,
                            "initial_equity_usdt": eq,
                            "open_positions": {},
                            "closed_trades": [],
                            "last_bar_ms_by_symbol": dict(wm),
                        },
                        account_key=ak,
                    )
            finally:
                db.close()

            repo_root = Path(__file__).resolve().parent.parent
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", data_dir / "paper_state.json"),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="c" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value={s: {"last_price": 500.0} for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT")}),
                patch.object(
                    paper_loop,
                    "fetch_perp_book_tickers",
                    return_value={
                        s: {"bid_price": 499.9, "ask_price": 500.1, "mid_price": 500.0}
                        for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT")
                    },
                ),
                patch.object(paper_loop, "fetch_exchange_filters", return_value=DEFAULT_EXCHANGE_FILTERS),
                patch.object(paper_loop, "fetch_klines", side_effect=fk),
                patch.object(paper_loop, "fetch_funding_history", side_effect=ff),
                patch.object(paper_loop, "datetime", FixedDateTime),
            ):
                summary = paper_loop.run_all_playbooks_cycle(allow_dirty=True, repo_root=repo_root)

            self.assertEqual(summary["exit_code"], 4)
            db_check = StateDB(data_dir / "state.sqlite")
            try:
                for ak in ("v3.5-cta-core-h1", "cta-s2-500"):
                    self.assertEqual(summary["playbooks"][ak]["exit_code"], 4)
                    # 04:00 settled cleanly as COMPLETED (catch-up), 08:00 persisted DEGRADED_DATA (bar_close_ms=None in cycles, 08:00 in audit)
                    cycs = db_check.conn.execute(
                        "SELECT id, bar_close_ms, status FROM paper_cycles WHERE account_key = ? ORDER BY id ASC",
                        (ak,),
                    ).fetchall()
                    self.assertEqual(len(cycs), 2)
                    self.assertEqual(cycs[0]["bar_close_ms"], perp[-2].close_time_ms)
                    self.assertIsNone(cycs[1]["bar_close_ms"])
                    aud = db_check.load_latest_bar_audit(ak)
                    self.assertEqual(aud["soak_status"], "DEGRADED_DATA")
                    self.assertEqual(int(aud["bar_close_ms"]), int(perp[-1].close_time_ms))
                    # 04:00 catch-up bar MUST NOT write live quote telemetry! Only 08:00 bar writes telemetry for 5 covered symbols.
                    qt_cycle_0 = db_check.conn.execute(
                        "SELECT COUNT(*) FROM paper_quote_telemetry WHERE cycle_id = ?", (cycs[0]["id"],)
                    ).fetchone()[0]
                    qt_cycle_1 = db_check.conn.execute(
                        "SELECT COUNT(*) FROM paper_quote_telemetry WHERE cycle_id = ?", (cycs[1]["id"],)
                    ).fetchone()[0]
                    self.assertEqual(int(qt_cycle_0), 0)
                    self.assertEqual(int(qt_cycle_1), 5)
            finally:
                db_check.close()

    def test_catchup_allow_entries_suppressed_on_intermediate_bars_with_max_age_none(self) -> None:
        # Breakout occurs on intermediate bar 181 (out of unseen 181, 182, 183) while max_entry_bar_age_sec=None ->
        # intermediate bars STILL suppress entries via allow_entries=(k == N - 1)!
        start_open_ms = 1_760_000_000_000
        btc_p, btc_s, btc_f = _make_breakout_series(
            start_open_ms=start_open_ms, total_bars=184, breakout_idx=181, stop_out_idx=None, base_price=100.0
        )
        # Flatten bar 182 & 183 on BTC so breakout signal ONLY exists on bar 181!
        for k_flat in (182, 183):
            b = btc_p[k_flat]
            btc_p[k_flat] = Candle(b.open_time_ms, b.close_time_ms, b.close * 0.99, b.close * 0.995, b.close * 0.985, b.close * 0.99, 500.0, 200.0)
            btc_s[k_flat] = Candle(b.open_time_ms, b.close_time_ms, b.close * 0.99, b.close * 0.995, b.close * 0.985, b.close * 0.99, 500.0, 200.0)
        flat_p, flat_s, flat_f = _make_flat_series(start_open_ms=start_open_ms, total_bars=184, base_price=500.0)
        now_utc = datetime.fromtimestamp((btc_p[-1].close_time_ms + 60_000) / 1000.0, tz=timezone.utc)

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now_utc

        profile = get_strategy_profile("v3.5-cta-core-h1")
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            db = StateDB(data_dir / "state.sqlite")
            try:
                db.save_paper_state(
                    {
                        "strategy_version": profile.strategy_version,
                        "equity_usdt": 10000.0,
                        "open_positions": {},
                        "closed_trades": [],
                        "last_bar_ms_by_symbol": {s: btc_p[180].close_time_ms for s in profile.universe},
                    },
                    account_key=profile.name,
                )
            finally:
                db.close()

            def fk(sym: str, interval: str, days: int = 35, market: str = "perp", end_time_ms: int | None = None):
                if sym == "BTCUSDT":
                    return btc_p if market == "perp" else btc_s
                return flat_p if market == "perp" else flat_s

            repo_root = Path(__file__).resolve().parent.parent
            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", data_dir / "paper_state.json"),
                patch.object(paper_loop, "require_clean_working_tree", return_value={"status": "clean"}),
                patch.object(paper_loop, "get_git_sha", return_value="testsha"),
                patch.object(paper_loop, "compute_code_hash", return_value="c" * 64),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value={}),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value={}),
                patch.object(paper_loop, "fetch_exchange_filters", return_value=DEFAULT_EXCHANGE_FILTERS),
                patch.object(paper_loop, "fetch_klines", side_effect=fk),
                patch.object(paper_loop, "fetch_funding_history", side_effect=lambda sym, **kw: btc_f if sym == "BTCUSDT" else flat_f),
                patch.object(paper_loop, "datetime", FixedDateTime),
            ):
                summary = paper_loop.run_paper_cycle(allow_dirty=True, repo_root=repo_root, max_entry_bar_age_sec=None)

            self.assertEqual(summary["bars_replayed"], 3)
            self.assertEqual(summary["new_entries"], [])
            self.assertEqual(summary["open_positions"], [])


if __name__ == "__main__":
    unittest.main()
