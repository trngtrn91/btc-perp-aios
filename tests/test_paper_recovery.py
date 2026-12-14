from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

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
from tests.test_session3_hardening import _make_flat_series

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


if __name__ == "__main__":
    unittest.main()
