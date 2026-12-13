from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from engine.storage.db import StateDB

from advisor.config import ict_tz, load_config, load_dotenv
from advisor.market_context import MarketContextProvider
from advisor.models import (
    AdvisorEvent,
    CoreStateSnapshot,
    ManualExecutionCard,
    ParsedSignal,
    PyramidLeg,
)
from advisor.storage import AdvisorDB, EventIdempotencyConflictError, ReadOnlyCoreReader


class TestAdvisorStorage(unittest.TestCase):
    def test_load_dotenv_and_config_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env_file = root / ".env"
            env_file.write_text(
                'ADVISOR_STATE_DB_PATH="../btc-perp-aios/data/state.sqlite"\n'
                "ADVISOR_LLM_MODEL=gemini-3.5-flash-lite\n"
                "ADVISOR_WATCH_CHAT_IDS=-1001, @alpha_desk \n"
                "ADVISOR_LLM_DAILY_CAP=45\n",
                encoding="utf-8",
            )
            parsed = load_dotenv(env_file)
            self.assertEqual(parsed["ADVISOR_STATE_DB_PATH"], "../btc-perp-aios/data/state.sqlite")
            cfg = load_config(env=parsed, repo_root=root)
            self.assertEqual(cfg.llm_model, "gemini-3.5-flash-lite")
            self.assertEqual(cfg.llm_daily_cap, 45)
            self.assertEqual(cfg.watch_chat_ids, ("-1001", "@alpha_desk"))
            self.assertEqual(
                cfg.state_db_path,
                (root / "../btc-perp-aios/data/state.sqlite").resolve(),
            )
            self.assertIsNotNone(ict_tz().utcoffset(datetime.now(timezone.utc)))

    def test_advisor_db_schema_idempotency_ttl_and_brief_dry_run_upsert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "data" / "advisor.sqlite"
            db = AdvisorDB(db_path)
            try:
                now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
                sig = ParsedSignal(
                    is_trade_signal=True,
                    raw_ticker="BTC",
                    symbol="BTCUSDT",
                    direction="LONG",
                    entry_low=60500.0,
                    entry_high=61000.0,
                    stop_loss=59000.0,
                    take_profit=64000.0,
                    leverage=10.0,
                    confidence=0.92,
                )
                sid1, inserted1 = db.record_signal(
                    source_type="TELETHON",
                    source_chat_id="-100999",
                    source_chat_name="Alpha Desk",
                    source_message_id="42",
                    raw_text="BTCUSDT LONG 60500-61000 sl 59000 tp 64000 10x",
                    parsed_signal=sig,
                    grade="PASS",
                    reject_reasons=[],
                    market_snapshot={"mark_price": 60800.0},
                    created_at_utc=now,
                    expires_at_utc=now + timedelta(hours=24),
                )
                self.assertTrue(inserted1)
                self.assertTrue(db.has_signal("-100999", "42"))

                sid2, inserted2 = db.record_signal(
                    source_type="TELETHON",
                    source_chat_id="-100999",
                    source_message_id="42",
                    raw_text="duplicate",
                    parsed_signal=sig,
                    grade="PASS",
                    reject_reasons=[],
                    market_snapshot={},
                    created_at_utc=now,
                    expires_at_utc=now + timedelta(hours=24),
                )
                self.assertFalse(inserted2)
                self.assertEqual(sid1, sid2)

                card = ManualExecutionCard(
                    card_id="card-btc-42",
                    symbol="BTCUSDT",
                    tier="CORE",
                    direction="LONG",
                    entry_low=60500.0,
                    entry_high=61000.0,
                    entry_ref=60750.0,
                    initial_stop=58000.0,
                    sl_distance_pct=4.53,
                    atr14_pct=1.51,
                    suggested_leverage=14.0,
                    est_liq_price=56649.38,
                    equity_snapshot_usdt=10000.0,
                    risk_pct_applied=1.0,
                    macro_size_mult=1.0,
                    funding_size_mult=1.0,
                    risk_usdt=100.0,
                    full_notional_usdt=2130.0,
                    full_qty=0.035,
                    leg1_notional_usdt=1065.0,
                    leg1_qty=0.0175,
                    leg1_margin_usdt=76.07,
                    pyramid_legs=(
                        PyramidLeg(leg_num=1, allocation_pct=50, price=60750.0, qty=0.0175, notional_usdt=1065.0, margin_usdt=76.07),
                        PyramidLeg(leg_num=2, allocation_pct=30, price=62950.0, qty=0.0105, notional_usdt=639.0, margin_usdt=45.64),
                        PyramidLeg(leg_num=3, allocation_pct=20, price=65150.0, qty=0.0070, notional_usdt=426.0, margin_usdt=30.43),
                    ),
                    warnings=(),
                    gate_summary="Core-6 OK",
                    source_label="Alpha Desk",
                    signal_tp_ref=64000.0,
                    created_at_utc=now,
                    expires_at_utc=now + timedelta(hours=24),
                )
                cid = db.record_manual_card(card, sid1, "CARD TEXT")
                self.assertEqual(cid, "card-btc-42")
                db.mark_card_delivered(cid, "9001", now)

                active_cards = db.list_active_cards(now + timedelta(hours=1))
                self.assertEqual(len(active_cards), 1)
                self.assertEqual(active_cards[0]["delivered_to_telegram"], 1)
                self.assertEqual(db.list_active_cards(now + timedelta(hours=25)), [])

                # Intel items + TTL + raw_excerpt purge
                iid_active, ok_active = db.record_intel_item(
                    source_type="X",
                    source_chat_id="12345",
                    source_message_id="100",
                    source_url="https://x.com/user/status/1",
                    ticker="BTCUSDT",
                    bias="BULLISH",
                    key_levels=["60000", "64000"],
                    timeframe="4H",
                    summary="Spot bids absorbing perp sells.",
                    parser_backend="x_oembed",
                    raw_excerpt="raw tweet content",
                    created_at_utc=now - timedelta(days=31),
                    expires_at_utc=now + timedelta(hours=12),
                )
                self.assertTrue(ok_active)
                self.assertGreater(iid_active, 0)

                _, ok_expired = db.record_intel_item(
                    source_type="YOUTUBE",
                    source_chat_id="12345",
                    source_message_id="101",
                    source_url="https://youtu.be/abc12345678",
                    ticker="ETHUSDT",
                    bias="BEARISH",
                    key_levels=["1800"],
                    timeframe="1D",
                    summary="Expired call.",
                    parser_backend="youtube_transcript",
                    raw_excerpt="old yt transcript",
                    created_at_utc=now - timedelta(days=4),
                    expires_at_utc=now - timedelta(hours=1),
                )
                self.assertTrue(ok_expired)

                active_intel = db.list_active_intel(now)
                self.assertEqual(len(active_intel), 1)
                self.assertEqual(active_intel[0]["ticker"], "BTCUSDT")

                purged = db.purge_expired_raw_excerpts(now - timedelta(days=30))
                self.assertEqual(purged, 1)

                # Brief: repeated DRY_RUN allowed, SENT is idempotent and not overwritten
                self.assertFalse(db.has_sent_brief("2026-12-02"))
                db.record_brief(
                    brief_date_ict="2026-12-02",
                    scheduled_for_utc=now,
                    sent_at_utc=None,
                    status="DRY_RUN",
                    market_snapshot={},
                    engine_snapshot={},
                    included_signal_ids=[sid1],
                    included_intel_ids=[iid_active],
                    rendered_text="dry run 1",
                )
                db.record_brief(
                    brief_date_ict="2026-12-02",
                    scheduled_for_utc=now,
                    sent_at_utc=None,
                    status="DRY_RUN",
                    market_snapshot={},
                    engine_snapshot={},
                    included_signal_ids=[sid1],
                    included_intel_ids=[iid_active],
                    rendered_text="dry run 2",
                )
                self.assertFalse(db.has_sent_brief("2026-12-02"))
                db.record_brief(
                    brief_date_ict="2026-12-02",
                    scheduled_for_utc=now,
                    sent_at_utc=now,
                    status="SENT",
                    market_snapshot={},
                    engine_snapshot={},
                    included_signal_ids=[sid1],
                    included_intel_ids=[iid_active],
                    rendered_text="final sent brief",
                    telegram_message_id="777",
                )
                self.assertTrue(db.has_sent_brief("2026-12-02"))

                # Subsequent dry run must not overwrite SENT status
                db.record_brief(
                    brief_date_ict="2026-12-02",
                    scheduled_for_utc=now,
                    sent_at_utc=None,
                    status="DRY_RUN",
                    market_snapshot={},
                    engine_snapshot={},
                    included_signal_ids=[],
                    included_intel_ids=[],
                    rendered_text="should not overwrite sent",
                )
                self.assertTrue(db.has_sent_brief("2026-12-02"))

                # KV + daily LLM count + sliding chat rate limit
                self.assertEqual(db.get_daily_llm_count("2026-12-02"), 0)
                self.assertEqual(db.increment_daily_llm_count("2026-12-02"), 1)
                self.assertEqual(db.increment_daily_llm_count("2026-12-02"), 2)
                self.assertTrue(db.check_and_record_chat_rate("-100999", now_ts=1000.0, max_per_hour=2))
                self.assertTrue(db.check_and_record_chat_rate("-100999", now_ts=1100.0, max_per_hour=2))
                self.assertFalse(db.check_and_record_chat_rate("-100999", now_ts=1200.0, max_per_hour=2))
                self.assertTrue(db.check_and_record_chat_rate("-100999", now_ts=4700.0, max_per_hour=2))
            finally:
                db.close()

    def test_read_only_core_reader_reads_state_sqlite_ro_and_rejects_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            cache_dir = data_dir / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)

            state_db_path = data_dir / "state.sqlite"
            sdb = StateDB(state_db_path)
            sdb.save_paper_state(
                {
                    "strategy_version": "v3.2-cta-core",
                    "mode": "PAPER",
                    "initial_equity_usdt": 10000.0,
                    "equity_usdt": 10450.25,
                    "week_counts": {"2026-W49": 2},
                    "open_positions": {
                        "BTCUSDT": {
                            "symbol": "BTCUSDT",
                            "sleeve": "CTA",
                            "tier": "CORE",
                            "direction": "LONG",
                            "leverage": 15.0,
                            "margin_allocated_usdt": 120.0,
                            "est_liq_price": 56000.0,
                            "opened_at_ms": 1796000000000,
                            "entry": 60000.0,
                            "qty": 0.03,
                            "notional": 1800.0,
                            "risk_usdt": 104.5,
                            "trail_stop": 58500.0,
                            "extreme": 61200.0,
                        }
                    },
                    "closed_count": 0,
                    "closed_trades": [],
                    "last_bar_ms_by_symbol": {},
                    "version_identity": {},
                }
            )
            sdb.get_or_init_daily_state("2026-12-02", 10450.25)
            sdb.update_daily_state("2026-12-02", -50.0, 1, False, None)
            sdb.close()

            (cache_dir / "positioning_state.json").write_text(
                json.dumps({"oi_weighted_funding_8h": 0.0001, "perp_spot_basis_bps": -4.2}),
                encoding="utf-8",
            )

            reader = ReadOnlyCoreReader(state_db_path)
            snap = reader.load_snapshot()
            self.assertEqual(snap.source, "sqlite_ro")
            self.assertAlmostEqual(snap.equity_usdt, 10450.25)
            self.assertEqual(snap.strategy_version, "v3.2-cta-core")
            self.assertEqual(len(snap.open_positions), 1)
            self.assertEqual(snap.open_positions[0].symbol, "BTCUSDT")
            self.assertFalse(snap.cb_locked)
            self.assertEqual(snap.week_counts.get("2026-W49"), 2)
            self.assertEqual(snap.positioning.get("perp_spot_basis_bps"), -4.2)

            # Verify URI ?mode=ro rejects writes
            conn = reader._connect_ro()
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    conn.execute("DELETE FROM paper_account_state")
            finally:
                conn.close()

    def test_advisor_db_is_thread_safe_and_cb_lock_resets_next_utc_day(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            errors: list[Exception] = []
            try:
                def worker(i: int) -> None:
                    try:
                        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
                        db.set_kv(f"thread_key_{i}", i, now)
                        _ = db.get_kv(f"thread_key_{i}")
                    except Exception as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                self.assertEqual(errors, [])
            finally:
                db.close()

            state_db_path = root / "state.sqlite"
            sdb = StateDB(state_db_path)
            sdb.save_paper_state({"strategy_version": "v3.2-cta-core", "mode": "PAPER", "equity_usdt": 10000.0})
            sdb.get_or_init_daily_state("2026-12-01", 10000.0)
            sdb.update_daily_state("2026-12-01", -350.0, 3, True, "DAILY_DD")
            sdb.close()

            reader = ReadOnlyCoreReader(state_db_path)
            same_day = reader.load_snapshot(now_utc=datetime(2026, 12, 1, 23, 0, tzinfo=timezone.utc))
            next_day = reader.load_snapshot(now_utc=datetime(2026, 12, 2, 0, 5, tzinfo=timezone.utc))
            self.assertTrue(same_day.cb_locked)
            self.assertFalse(next_day.cb_locked)

    def test_open_book_poll_sec_config_and_update_kv_atomic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_default = load_config(env={}, repo_root=root)
            self.assertEqual(cfg_default.open_book_poll_sec, 15)

            cfg_clamped = load_config(env={"ADVISOR_OPEN_BOOK_POLL_SEC": "2"}, repo_root=root)
            self.assertEqual(cfg_clamped.open_book_poll_sec, 5)

            cfg_custom = load_config(env={"ADVISOR_OPEN_BOOK_POLL_SEC": "30"}, repo_root=root)
            self.assertEqual(cfg_custom.open_book_poll_sec, 30)

            db = AdvisorDB(root / "advisor.sqlite")
            try:
                def inc(cur: object) -> dict[str, int]:
                    d = dict(cur) if isinstance(cur, dict) else {"count": 0}
                    d["count"] = int(d.get("count", 0)) + 1
                    return d

                r1 = db.update_kv_atomic("atomic_test", inc)
                r2 = db.update_kv_atomic("atomic_test", inc)
                self.assertEqual(r1, {"count": 1})
                self.assertEqual(r2, {"count": 2})
                self.assertEqual(db.get_kv("atomic_test"), {"count": 2})
            finally:
                db.close()

    def test_read_only_core_reader_resolves_v35_account_key_when_default_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_db_path = Path(tmp) / "state.sqlite"
            sdb = StateDB(state_db_path)
            sdb.save_paper_state(
                {
                    "strategy_version": "v3.5-cta-core-h1",
                    "mode": "PAPER",
                    "equity_usdt": 10000.0,
                    "open_positions": {
                        "XRPUSDT": {
                            "symbol": "XRPUSDT",
                            "sleeve": "CTA",
                            "tier": "CORE",
                            "direction": "SHORT",
                            "leverage": 7.0,
                            "margin_allocated_usdt": 489.0,
                            "est_liq_price": 0.89,
                            "opened_at_ms": 1796371199999,
                            "entry": 0.7859,
                            "qty": 4360.0,
                            "notional": 3426.0,
                            "risk_usdt": 250.0,
                            "trail_stop": 0.85,
                            "extreme": 0.77,
                        }
                    },
                },
                account_key="v3.5-cta-core-h1",
            )
            sdb.close()

            reader = ReadOnlyCoreReader(state_db_path)
            snap = reader.load_snapshot()
            self.assertEqual(snap.strategy_version, "v3.5-cta-core-h1")
            self.assertEqual(len(snap.open_positions), 1)
            self.assertEqual(snap.open_positions[0].symbol, "XRPUSDT")

            ob = reader.load_open_book_state()
            self.assertTrue(ob["healthy"])
            self.assertEqual(len(ob["open_positions"]), 1)
            self.assertEqual(ob["open_positions"][0]["symbol"], "XRPUSDT")

    def test_telethon_watch_chats_crud_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            try:
                fallback = ("-1001", "@alpha_desk")
                self.assertEqual(db.get_watch_chats(fallback=fallback), ["-1001", "@alpha_desk"])

                added = db.add_watch_chat(" @Beta_Desk ", fallback=fallback)
                self.assertEqual(added, ["-1001", "@alpha_desk", "@Beta_Desk"])
                # Case-insensitive dedup for usernames
                self.assertEqual(
                    db.add_watch_chat("@beta_desk", fallback=fallback),
                    ["-1001", "@alpha_desk", "@Beta_Desk"],
                )
                # t.me URL normalization
                added_url = db.add_watch_chat("https://t.me/Gamma_Signals/", fallback=fallback)
                self.assertEqual(
                    added_url,
                    ["-1001", "@alpha_desk", "@Beta_Desk", "@Gamma_Signals"],
                )
                for bad in (
                    "   ",
                    "bad\nchat",
                    "hello",
                    "@ab",
                    "123abc",
                    "https://t.me/+abcdef",
                    "https://t.me/joinchat/abc",
                ):
                    with self.assertRaises(ValueError):
                        db.add_watch_chat(bad, fallback=fallback)

                removed = db.remove_watch_chat("@ALPHA_DESK", fallback=fallback)
                self.assertEqual(removed, ["-1001", "@Beta_Desk", "@Gamma_Signals"])
                self.assertEqual(
                    db.get_watch_chats(fallback=fallback),
                    ["-1001", "@Beta_Desk", "@Gamma_Signals"],
                )
            finally:
                db.close()

    def test_paper_positions_join_take_profit_and_handle_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            try:
                now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
                sig_with_tp = ParsedSignal(
                    is_trade_signal=True,
                    raw_ticker="BTCUSDT",
                    symbol="BTCUSDT",
                    direction="SHORT",
                    entry_low=52600.0,
                    entry_high=52700.0,
                    stop_loss=55000.0,
                    take_profit=49380.0,
                    leverage=10.0,
                    confidence=0.9,
                )
                sig_id_tp, _ = db.record_signal(
                    source_type="DROPBOX",
                    source_chat_id="1",
                    source_message_id="tp-msg-1",
                    raw_text="BTC SHORT TP 49380",
                    parsed_signal=sig_with_tp,
                    grade="PASS",
                    reject_reasons=[],
                    market_snapshot={"mark_price": 52650.0},
                    created_at_utc=now,
                    expires_at_utc=now + timedelta(hours=24),
                )
                legs = (
                    PyramidLeg(1, 50, 52650.0, 0.01, 526.5, 52.65),
                    PyramidLeg(2, 30, 51500.0, 0.006, 309.0, 30.9),
                    PyramidLeg(3, 20, 50500.0, 0.004, 202.0, 20.2),
                )
                card_tp = ManualExecutionCard(
                    card_id="card-tp-1",
                    symbol="BTCUSDT",
                    tier="CORE",
                    direction="SHORT",
                    entry_low=52600.0,
                    entry_high=52700.0,
                    entry_ref=52650.0,
                    initial_stop=55000.0,
                    sl_distance_pct=4.46,
                    atr14_pct=1.5,
                    suggested_leverage=10.0,
                    est_liq_price=57500.0,
                    equity_snapshot_usdt=10000.0,
                    risk_pct_applied=1.0,
                    macro_size_mult=1.0,
                    funding_size_mult=1.0,
                    risk_usdt=100.0,
                    full_notional_usdt=1037.5,
                    full_qty=0.02,
                    leg1_notional_usdt=526.5,
                    leg1_qty=0.01,
                    leg1_margin_usdt=52.65,
                    pyramid_legs=legs,
                    warnings=(),
                    gate_summary="PASS",
                    source_label="Drop-Box",
                    signal_tp_ref=49380.0,
                    created_at_utc=now,
                    expires_at_utc=now + timedelta(hours=24),
                )
                db.record_manual_card(card_tp, sig_id_tp, "CARD")

                opened = db.approve_card_to_paper("card-tp-1", fill_price=52650.0, opened_at_utc=now)
                self.assertAlmostEqual(opened["take_profit"], 49380.0)
                listed_open = db.list_open_paper_positions()
                self.assertEqual(len(listed_open), 1)
                self.assertAlmostEqual(listed_open[0]["take_profit"], 49380.0)

                added = db.add_pyramid_leg(opened["position_id"], fill_price=51500.0)
                self.assertAlmostEqual(added["take_profit"], 49380.0)

                closed = db.close_paper_position(
                    opened["position_id"],
                    exit_price=49400.0,
                    closed_at_utc=now + timedelta(hours=4),
                )
                self.assertAlmostEqual(closed["take_profit"], 49380.0)
                listed_closed = db.list_closed_paper_positions()
                self.assertEqual(len(listed_closed), 1)
                self.assertAlmostEqual(listed_closed[0]["take_profit"], 49380.0)

                # Signal without take_profit & malformed parsed_json fallback -> None
                sig_no_tp = ParsedSignal(
                    is_trade_signal=True,
                    raw_ticker="ETHUSDT",
                    symbol="ETHUSDT",
                    direction="LONG",
                    entry_low=2000.0,
                    entry_high=2000.0,
                    stop_loss=1900.0,
                    take_profit=None,
                    leverage=10.0,
                    confidence=0.9,
                )
                sig_id_no_tp, _ = db.record_signal(
                    source_type="DROPBOX",
                    source_chat_id="1",
                    source_message_id="tp-msg-2",
                    raw_text="ETH LONG",
                    parsed_signal=sig_no_tp,
                    grade="PASS",
                    reject_reasons=[],
                    market_snapshot={"mark_price": 2000.0},
                    created_at_utc=now,
                    expires_at_utc=now + timedelta(hours=24),
                )
                card_no_tp = ManualExecutionCard(
                    card_id="card-tp-2",
                    symbol="ETHUSDT",
                    tier="CORE",
                    direction="LONG",
                    entry_low=2000.0,
                    entry_high=2000.0,
                    entry_ref=2000.0,
                    initial_stop=1900.0,
                    sl_distance_pct=5.0,
                    atr14_pct=1.6,
                    suggested_leverage=10.0,
                    est_liq_price=1820.0,
                    equity_snapshot_usdt=10000.0,
                    risk_pct_applied=1.0,
                    macro_size_mult=1.0,
                    funding_size_mult=1.0,
                    risk_usdt=100.0,
                    full_notional_usdt=1000.0,
                    full_qty=0.5,
                    leg1_notional_usdt=500.0,
                    leg1_qty=0.25,
                    leg1_margin_usdt=50.0,
                    pyramid_legs=legs,
                    warnings=(),
                    gate_summary="PASS",
                    source_label="Drop-Box",
                    signal_tp_ref=None,
                    created_at_utc=now,
                    expires_at_utc=now + timedelta(hours=24),
                )
                db.record_manual_card(card_no_tp, sig_id_no_tp, "CARD")
                pos_no_tp = db.approve_card_to_paper("card-tp-2", fill_price=2000.0, opened_at_utc=now)
                self.assertIsNone(pos_no_tp["take_profit"])
                self.assertIsNone(AdvisorDB._extract_take_profit("{broken json"))
            finally:
                db.close()

    def test_load_snapshot_malformed_paper_json_and_live_mark_failclosed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            (data_dir / "paper_state.json").write_text("{corrupt json", encoding="utf-8")

            reader = ReadOnlyCoreReader(data_dir / "state.sqlite", core_data_dir=data_dir)
            snap = reader.load_snapshot()
            self.assertIsInstance(snap, CoreStateSnapshot)
            self.assertEqual(snap.source, "paper_state_json_error")
            self.assertIsNone(snap.macro_sentinel_override)

            prov_err = MarketContextProvider(
                root / "macro_calendar.json",
                tickers_fetcher=lambda syms: (_ for _ in ()).throw(RuntimeError("timeout")),
            )
            self.assertIsNone(prov_err.get_live_mark_price("BTCUSDT"))
            prov_ok = MarketContextProvider(
                root / "macro_calendar.json",
                tickers_fetcher=lambda syms: {"BTCUSDT": {"last_price": 62500.5}},
            )
            self.assertEqual(prov_ok.get_live_mark_price("BTCUSDT"), 62500.5)

    def test_load_enabled_playbooks_and_h1_tier_snapshot_enrichment(self) -> None:
        from advisor.storage import load_enabled_playbooks

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Fallback when config/playbooks.yaml is absent
            fb = load_enabled_playbooks(root)
            self.assertEqual(len(fb), 1)
            self.assertEqual(fb[0].account_key, "v3.5-cta-core-h1")
            self.assertEqual(fb[0].label, "Core H1 · $10k")
            self.assertEqual(fb[0].initial_equity, 10000.0)

            # Repo playbooks.yaml discovery
            repo_pbs = load_enabled_playbooks(Path(__file__).resolve().parent.parent)
            self.assertEqual([p.account_key for p in repo_pbs], ["v3.5-cta-core-h1", "cta-s2-500"])

            state_path = root / "state.sqlite"
            sdb = StateDB(state_path)
            sdb.save_paper_state(
                {
                    "strategy_version": "v3.5-cta-core-h1",
                    "mode": "PAPER",
                    "equity_usdt": 8400.0,
                    "h1_tier": "BRAKE_2_5PCT",
                    "active_risk_pct": 2.5,
                    "open_positions": {
                        "BTCUSDT": {
                            "symbol": "BTCUSDT",
                            "sleeve": "CTA",
                            "tier": "CORE",
                            "direction": "SHORT",
                            "leverage": 11.0,
                            "margin_allocated_usdt": 143.86,
                            "est_liq_price": 59000.0,
                            "opened_at_ms": 1796000000000,
                            "entry": 54255.25,
                            "qty": 0.029,
                            "notional": 1582.45,
                            "risk_usdt": 210.0,
                            "trail_stop": 56062.0,
                            "extreme": 53000.0,
                            "legs_filled": 3,
                            "funding_pnl": 0.42,
                        }
                    },
                },
                account_key="v3.5-cta-core-h1",
            )
            sdb.close()

            reader = ReadOnlyCoreReader(state_path)
            snap = reader.load_snapshot(account_key="v3.5-cta-core-h1")
            self.assertEqual(snap.h1_tier, "BRAKE_2_5PCT")
            self.assertAlmostEqual(snap.active_risk_pct, 2.5)
            self.assertEqual(snap.open_positions[0].legs_filled, 3)
            self.assertAlmostEqual(snap.open_positions[0].funding_pnl, 0.42)

    def test_legacy_advisor_signals_migrates_needs_sl_check_without_cascading_cards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy_advisor.sqlite"
            now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                PRAGMA foreign_keys = ON;
                CREATE TABLE advisor_signals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_type TEXT NOT NULL CHECK (source_type IN ('TELETHON', 'DROPBOX', 'CLI')),
                    source_chat_id TEXT NOT NULL,
                    source_chat_name TEXT NOT NULL DEFAULT '',
                    source_message_id TEXT NOT NULL,
                    raw_text TEXT NOT NULL,
                    parsed_json TEXT NOT NULL,
                    symbol TEXT,
                    direction TEXT CHECK (direction IN ('LONG', 'SHORT') OR direction IS NULL),
                    grade TEXT NOT NULL CHECK (grade IN ('PASS', 'REJECT', 'IGNORED')),
                    reject_reasons_json TEXT NOT NULL DEFAULT '[]',
                    market_snapshot_json TEXT NOT NULL DEFAULT '{}',
                    confidence REAL NOT NULL DEFAULT 0.0,
                    created_at_utc TEXT NOT NULL,
                    expires_at_utc TEXT NOT NULL,
                    UNIQUE (source_chat_id, source_message_id)
                );
                CREATE TABLE advisor_manual_cards (
                    card_id TEXT PRIMARY KEY,
                    signal_id INTEGER NOT NULL REFERENCES advisor_signals(id) ON DELETE CASCADE,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
                    entry_low REAL NOT NULL,
                    entry_high REAL NOT NULL,
                    entry_ref REAL NOT NULL,
                    initial_stop REAL NOT NULL,
                    sl_distance_pct REAL NOT NULL,
                    atr14_pct REAL NOT NULL,
                    suggested_leverage REAL NOT NULL,
                    est_liq_price REAL NOT NULL,
                    equity_snapshot_usdt REAL NOT NULL,
                    risk_pct_applied REAL NOT NULL,
                    macro_size_mult REAL NOT NULL,
                    funding_size_mult REAL NOT NULL DEFAULT 1.0,
                    warnings_json TEXT NOT NULL DEFAULT '[]',
                    risk_usdt REAL NOT NULL,
                    full_notional_usdt REAL NOT NULL,
                    full_qty REAL NOT NULL,
                    leg1_notional_usdt REAL NOT NULL,
                    leg1_qty REAL NOT NULL,
                    leg1_margin_usdt REAL NOT NULL,
                    pyramid_legs_json TEXT NOT NULL,
                    rendered_text TEXT NOT NULL,
                    delivered_to_telegram INTEGER NOT NULL DEFAULT 0,
                    telegram_message_id TEXT,
                    delivered_at_utc TEXT,
                    created_at_utc TEXT NOT NULL,
                    expires_at_utc TEXT NOT NULL
                );
                INSERT INTO advisor_signals (
                    id, source_type, source_chat_id, source_chat_name, source_message_id,
                    raw_text, parsed_json, symbol, direction, grade,
                    reject_reasons_json, market_snapshot_json, confidence, created_at_utc, expires_at_utc
                ) VALUES (
                    42, 'DROPBOX', '123456', 'Drop-Box', 'm-42',
                    'BTCUSDT LONG', '{}', 'BTCUSDT', 'LONG', 'PASS',
                    '[]', '{}', 0.9, '2026-12-07T00:00:00+00:00', '2026-12-08T00:00:00+00:00'
                );
                INSERT INTO advisor_manual_cards (
                    card_id, signal_id, symbol, direction,
                    entry_low, entry_high, entry_ref, initial_stop,
                    sl_distance_pct, atr14_pct, suggested_leverage, est_liq_price,
                    equity_snapshot_usdt, risk_pct_applied, macro_size_mult,
                    risk_usdt, full_notional_usdt, full_qty,
                    leg1_notional_usdt, leg1_qty, leg1_margin_usdt,
                    pyramid_legs_json, rendered_text, created_at_utc, expires_at_utc
                ) VALUES (
                    'card-legacy-42', 42, 'BTCUSDT', 'LONG',
                    60000, 60000, 60000, 58000,
                    3.33, 1.5, 10, 54000,
                    10000, 5.0, 1.0,
                    500, 15000, 0.25,
                    7500, 0.125, 750,
                    '[]', 'CARD', '2026-12-07T00:00:00+00:00', '2026-12-08T00:00:00+00:00'
                );
                """
            )
            conn.commit()
            conn.close()

            db = AdvisorDB(db_path)
            try:
                # Existing parent signal + child card must survive migration intact
                cards = db.list_active_cards(now)
                self.assertEqual(len(cards), 1)
                self.assertEqual(cards[0]["card_id"], "card-legacy-42")
                self.assertEqual(cards[0]["signal_id"], 42)

                # New NEEDS_SL signal inserts cleanly
                sig_id, inserted = db.record_signal(
                    source_type="DROPBOX",
                    source_chat_id="123456",
                    source_message_id="m-43",
                    raw_text="BTCUSDT LONG EP: 61000",
                    parsed_signal=ParsedSignal(
                        is_trade_signal=True,
                        symbol="BTCUSDT",
                        direction="LONG",
                        entry_low=61000.0,
                        entry_high=61000.0,
                        confidence=0.9,
                    ),
                    grade="NEEDS_SL",
                    reject_reasons=["MISSING_STOP_LOSS"],
                    market_snapshot={},
                    created_at_utc=now,
                    expires_at_utc=now + timedelta(hours=24),
                )
                self.assertTrue(inserted)
                self.assertGreater(sig_id, 42)
            finally:
                db.close()

    def test_pending_grade_atomic_consume_ttl_and_restore(self) -> None:
        from advisor.storage import pending_grade_kv_key

        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "pending.sqlite")
            try:
                now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
                rec = db.set_pending_grade(
                    "123456",
                    {"symbol": "SOLUSDT", "direction": "LONG", "entry_low": 100.0},
                    now_utc=now,
                    ttl_minutes=30,
                )
                self.assertEqual(rec["symbol"], "SOLUSDT")

                # Atomic consume succeeds once; second consume immediately returns (None, False)
                consumed, expired = db.consume_pending_grade("123456", now_utc=now + timedelta(minutes=5))
                self.assertFalse(expired)
                assert consumed is not None
                self.assertEqual(consumed["symbol"], "SOLUSDT")

                consumed2, expired2 = db.consume_pending_grade("123456", now_utc=now + timedelta(minutes=5))
                self.assertIsNone(consumed2)
                self.assertFalse(expired2)

                # Restore preserves original expires_at_utc, and expires cleanly past 30m TTL
                db.restore_pending_grade("123456", consumed, now_utc=now + timedelta(minutes=5))
                exp_res, was_exp = db.consume_pending_grade("123456", now_utc=now + timedelta(minutes=31))
                self.assertIsNone(exp_res)
                self.assertTrue(was_exp)
                self.assertIsNone(db.get_kv(pending_grade_kv_key("123456")))

                # Malformed expiry fails closed and deletes key
                db.set_kv(pending_grade_kv_key("123456"), {"symbol": "SOLUSDT", "expires_at_utc": "not-a-date"}, now)
                bad_res, bad_exp = db.consume_pending_grade("123456", now_utc=now)
                self.assertIsNone(bad_res)
                self.assertFalse(bad_exp)
                self.assertIsNone(db.get_kv(pending_grade_kv_key("123456")))
            finally:
                db.close()

    def test_paper_positions_migration_backfills_trail_extreme_and_allows_tp_trail_close(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy_pos.sqlite"
            raw = sqlite3.connect(str(db_path))
            raw.executescript(
                """
                CREATE TABLE advisor_paper_positions (
                    position_id TEXT PRIMARY KEY,
                    card_id TEXT UNIQUE NOT NULL,
                    signal_id INTEGER,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
                    status TEXT NOT NULL CHECK (status IN ('OPEN', 'CLOSED_MANUAL', 'CLOSED_SL', 'CLOSED_LIQ')),
                    entry_price REAL NOT NULL,
                    initial_stop REAL NOT NULL,
                    est_liq_price REAL NOT NULL,
                    leverage REAL NOT NULL,
                    legs_filled INTEGER NOT NULL CHECK (legs_filled BETWEEN 1 AND 3),
                    pyramid_legs_json TEXT NOT NULL,
                    qty REAL NOT NULL,
                    notional_usdt REAL NOT NULL,
                    margin_allocated_usdt REAL NOT NULL,
                    risk_usdt REAL NOT NULL,
                    fees_paid_usdt REAL NOT NULL DEFAULT 0.0,
                    opened_at_utc TEXT NOT NULL,
                    closed_at_utc TEXT,
                    exit_price REAL,
                    realized_pnl_usdt REAL,
                    realized_r_multiple REAL
                );
                INSERT INTO advisor_paper_positions (
                    position_id, card_id, signal_id, symbol, direction, status,
                    entry_price, initial_stop, est_liq_price, leverage, legs_filled,
                    pyramid_legs_json, qty, notional_usdt, margin_allocated_usdt,
                    risk_usdt, fees_paid_usdt, opened_at_utc
                ) VALUES (
                    'pos-legacy-1', 'card-legacy-1', NULL, 'BTCUSDT', 'SHORT', 'OPEN',
                    50000.0, 52000.0, 54500.0, 10.0, 1,
                    '[]', 0.02, 1000.0, 100.0, 40.0, 0.6, '2026-12-01T00:00:00+00:00'
                );
                """
            )
            raw.commit()
            raw.close()

            db = AdvisorDB(db_path)
            try:
                cols = {
                    str(r["name"])
                    for r in db.conn.execute("PRAGMA table_info(advisor_paper_positions)").fetchall()
                }
                self.assertIn("trail_stop", cols)
                self.assertIn("extreme_price", cols)
                self.assertIn("last_trail_bar_ms", cols)
                self.assertIn("exit_reason", cols)

                open_rows = db.list_open_paper_positions()
                self.assertEqual(len(open_rows), 1)
                self.assertAlmostEqual(open_rows[0]["trail_stop"], 52000.0)
                self.assertAlmostEqual(open_rows[0]["extreme_price"], 50000.0)

                # Ratchet tighter for SHORT works and never widens
                tight = db.update_paper_position_trail(
                    "pos-legacy-1",
                    extreme_price=48000.0,
                    trail_stop=49500.0,
                    last_trail_bar_ms=1733100000000,
                )
                assert tight is not None
                self.assertAlmostEqual(tight["trail_stop"], 49500.0)
                self.assertAlmostEqual(tight["extreme_price"], 48000.0)

                wider = db.update_paper_position_trail(
                    "pos-legacy-1",
                    extreme_price=49000.0,
                    trail_stop=51000.0,
                    last_trail_bar_ms=1733114400000,
                )
                assert wider is not None
                self.assertAlmostEqual(wider["trail_stop"], 49500.0)
                self.assertAlmostEqual(wider["extreme_price"], 48000.0)

                # Close via CLOSED_TP succeeds after CHECK constraint migration
                closed = db.close_paper_position(
                    "pos-legacy-1",
                    exit_price=46566.0,
                    status="CLOSED_TP",
                    exit_reason="TAKE_PROFIT",
                )
                self.assertEqual(closed["status"], "CLOSED_TP")
                self.assertEqual(closed["exit_reason"], "TAKE_PROFIT")
            finally:
                db.close()

            # Re-opening DB is idempotent
            db2 = AdvisorDB(db_path)
            db2.close()


class TestAdvisorEventLedger(unittest.TestCase):
    @staticmethod
    def _signal_recorded_payload(signal_id: int = 1, *, symbol: str = "BTCUSDT", grade: str = "PASS") -> dict:
        return {
            "signal_id": signal_id,
            "source_type": "CLI",
            "symbol": symbol,
            "direction": "LONG",
            "grade": grade,
            "confidence": 0.85,
            "created_at_utc": "2026-12-13T12:00:00+00:00",
            "expires_at_utc": "2026-12-14T12:00:00+00:00",
        }

    @staticmethod
    def _signal_graded_payload(signal_id: int = 1, *, grade: str = "PASS", reject_reasons: list[str] | None = None) -> dict:
        return {
            "signal_id": signal_id,
            "grade": grade,
            "reject_reasons": reject_reasons if reject_reasons is not None else [],
            "confidence": 0.85,
        }

    def _event(
        self,
        key: str | None = None,
        *,
        payload: dict | None = None,
        event_type: str = "advisor.signal.recorded.v1",
        aggregate_type: str = "signal",
        aggregate_id: str | None = None,
        source: str = "test",
        actor: str = "system",
        correlation_id: str | None = None,
        causation_id: str | None = None,
        occurred_at_utc: datetime | None = None,
    ) -> AdvisorEvent:
        return AdvisorEvent(
            event_type=event_type,
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id if aggregate_id is not None else f"signal-{key or 'one'}",
            occurred_at_utc=occurred_at_utc or datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc),
            source=source,
            actor=actor,
            correlation_id=correlation_id,
            causation_id=causation_id,
            payload=payload if payload is not None else self._signal_recorded_payload(),
            idempotency_key=key,
        )

    def test_event_ledger_schema_migrates_existing_database_without_losing_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "advisor.sqlite"
            raw = sqlite3.connect(str(path))
            raw.executescript(
                """
                CREATE TABLE advisor_signals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_type TEXT NOT NULL CHECK (source_type IN ('TELETHON', 'DROPBOX', 'CLI')),
                    source_chat_id TEXT NOT NULL,
                    source_chat_name TEXT NOT NULL DEFAULT '',
                    source_message_id TEXT NOT NULL,
                    raw_text TEXT NOT NULL,
                    parsed_json TEXT NOT NULL,
                    symbol TEXT,
                    direction TEXT CHECK (direction IN ('LONG', 'SHORT') OR direction IS NULL),
                    grade TEXT NOT NULL CHECK (grade IN ('PASS', 'REJECT', 'IGNORED', 'NEEDS_SL')),
                    reject_reasons_json TEXT NOT NULL DEFAULT '[]',
                    market_snapshot_json TEXT NOT NULL DEFAULT '{}',
                    confidence REAL NOT NULL DEFAULT 0.0,
                    created_at_utc TEXT NOT NULL,
                    expires_at_utc TEXT NOT NULL,
                    UNIQUE (source_chat_id, source_message_id)
                );
                CREATE TABLE advisor_manual_cards (
                    card_id TEXT PRIMARY KEY,
                    signal_id INTEGER NOT NULL REFERENCES advisor_signals(id) ON DELETE CASCADE,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
                    entry_low REAL NOT NULL,
                    entry_high REAL NOT NULL,
                    entry_ref REAL NOT NULL,
                    initial_stop REAL NOT NULL,
                    sl_distance_pct REAL NOT NULL,
                    atr14_pct REAL NOT NULL,
                    suggested_leverage REAL NOT NULL,
                    est_liq_price REAL NOT NULL,
                    equity_snapshot_usdt REAL NOT NULL,
                    risk_pct_applied REAL NOT NULL,
                    macro_size_mult REAL NOT NULL,
                    funding_size_mult REAL NOT NULL DEFAULT 1.0,
                    warnings_json TEXT NOT NULL DEFAULT '[]',
                    risk_usdt REAL NOT NULL,
                    full_notional_usdt REAL NOT NULL,
                    full_qty REAL NOT NULL,
                    leg1_notional_usdt REAL NOT NULL,
                    leg1_qty REAL NOT NULL,
                    leg1_margin_usdt REAL NOT NULL,
                    pyramid_legs_json TEXT NOT NULL,
                    rendered_text TEXT NOT NULL,
                    delivered_to_telegram INTEGER NOT NULL DEFAULT 0,
                    telegram_message_id TEXT,
                    delivered_at_utc TEXT,
                    created_at_utc TEXT NOT NULL,
                    expires_at_utc TEXT NOT NULL
                );
                CREATE TABLE advisor_intel_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_type TEXT NOT NULL CHECK (source_type IN ('X', 'YOUTUBE', 'NOTE')),
                    source_chat_id TEXT NOT NULL,
                    source_message_id TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    canonical_url_hash TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    bias TEXT NOT NULL CHECK (bias IN ('BULLISH', 'BEARISH', 'NEUTRAL', 'MIXED')),
                    key_levels_json TEXT NOT NULL DEFAULT '[]',
                    timeframe TEXT NOT NULL DEFAULT '4H',
                    summary TEXT NOT NULL,
                    parser_backend TEXT NOT NULL,
                    raw_excerpt TEXT NOT NULL DEFAULT '',
                    created_at_utc TEXT NOT NULL,
                    expires_at_utc TEXT NOT NULL,
                    UNIQUE (source_chat_id, source_message_id)
                );
                CREATE TABLE advisor_briefs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    brief_date_ict TEXT NOT NULL UNIQUE,
                    scheduled_for_utc TEXT NOT NULL,
                    sent_at_utc TEXT,
                    status TEXT NOT NULL CHECK (status IN ('DRY_RUN', 'SENT', 'FAILED')),
                    market_snapshot_json TEXT NOT NULL,
                    engine_snapshot_json TEXT NOT NULL,
                    included_signal_ids_json TEXT NOT NULL,
                    included_intel_ids_json TEXT NOT NULL,
                    rendered_text TEXT NOT NULL,
                    telegram_message_id TEXT,
                    error_text TEXT
                );
                CREATE TABLE advisor_paper_positions (
                    position_id TEXT PRIMARY KEY,
                    card_id TEXT UNIQUE NOT NULL,
                    signal_id INTEGER,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
                    status TEXT NOT NULL CHECK (status IN ('OPEN', 'CLOSED_MANUAL', 'CLOSED_SL', 'CLOSED_LIQ', 'CLOSED_TP', 'CLOSED_TRAIL')),
                    entry_price REAL NOT NULL,
                    initial_stop REAL NOT NULL,
                    trail_stop REAL NOT NULL,
                    extreme_price REAL,
                    last_trail_bar_ms INTEGER,
                    est_liq_price REAL NOT NULL,
                    leverage REAL NOT NULL,
                    legs_filled INTEGER NOT NULL CHECK (legs_filled BETWEEN 1 AND 3),
                    pyramid_legs_json TEXT NOT NULL,
                    qty REAL NOT NULL,
                    notional_usdt REAL NOT NULL,
                    margin_allocated_usdt REAL NOT NULL,
                    risk_usdt REAL NOT NULL,
                    fees_paid_usdt REAL NOT NULL DEFAULT 0.0,
                    funding_paid_usdt REAL NOT NULL DEFAULT 0.0,
                    last_funding_ms INTEGER,
                    opened_at_utc TEXT NOT NULL,
                    closed_at_utc TEXT,
                    exit_price REAL,
                    exit_reason TEXT,
                    realized_pnl_usdt REAL,
                    realized_r_multiple REAL
                );
                INSERT INTO advisor_signals (
                    source_type, source_chat_id, source_chat_name, source_message_id,
                    raw_text, parsed_json, symbol, direction, grade,
                    reject_reasons_json, market_snapshot_json, confidence, created_at_utc, expires_at_utc
                ) VALUES (
                    'CLI', 'test-chat', 'CLI', 'existing-1',
                    'BTC long', '{}', 'BTCUSDT', 'LONG', 'PASS',
                    '[]', '{}', 0.9, '2026-12-13T00:00:00+00:00', '2026-12-14T00:00:00+00:00'
                );
                """
            )
            raw.commit()
            raw.close()

            reopened = AdvisorDB(path)
            try:
                self.assertIsNotNone(reopened.conn.execute(
                    "SELECT 1 FROM advisor_signals WHERE source_message_id = 'existing-1'"
                ).fetchone())
                self.assertIsNotNone(reopened.conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='advisor_events'"
                ).fetchone())
                indexes = {
                    r["name"]
                    for r in reopened.conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='advisor_events'"
                    ).fetchall()
                }
                self.assertTrue({
                    "idx_advisor_events_occurred",
                    "idx_advisor_events_type",
                    "idx_advisor_events_aggregate",
                    "idx_advisor_events_correlation",
                    "idx_advisor_events_idempotency",
                }.issubset(indexes))
                triggers = {
                    r["name"]
                    for r in reopened.conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='advisor_events'"
                    ).fetchall()
                }
                self.assertEqual(triggers, {"advisor_events_no_update", "advisor_events_no_delete"})
                # No historical backfill
                self.assertEqual(
                    reopened.conn.execute("SELECT COUNT(*) FROM advisor_events").fetchone()[0],
                    0,
                )

                reopened.record_signal(
                    source_type="CLI",
                    source_chat_id="test-chat",
                    source_message_id="new-1",
                    raw_text="ETH long",
                    parsed_signal=ParsedSignal(is_trade_signal=True, symbol="ETHUSDT", direction="LONG"),
                    grade="PASS",
                    reject_reasons=[],
                    market_snapshot={},
                    created_at_utc=datetime(2026, 12, 13, 1, tzinfo=timezone.utc),
                    expires_at_utc=datetime(2026, 12, 14, 1, tzinfo=timezone.utc),
                )
                reopened.close()
                reopened = AdvisorDB(path)
                self.assertEqual(
                    reopened.conn.execute("SELECT COUNT(*) FROM advisor_events").fetchone()[0],
                    2,
                )
                self.assertIsNotNone(reopened.conn.execute(
                    "SELECT 1 FROM advisor_signals WHERE source_message_id = 'existing-1'"
                ).fetchone())
            finally:
                reopened.close()

    def test_append_event_round_trip_and_sequence_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            try:
                bangkok = timezone(timedelta(hours=7))
                non_utc = datetime(2026, 12, 13, 19, 30, tzinfo=bangkok)
                expected_payload = self._signal_recorded_payload(signal_id=101)
                first = db.append_event(AdvisorEvent(
                    event_type="advisor.signal.recorded.v1",
                    aggregate_type="signal",
                    aggregate_id="signal-first",
                    occurred_at_utc=non_utc,
                    source="test.producer",
                    actor="operator",
                    payload=expected_payload,
                    schema_version=1,
                    correlation_id="corr-1",
                    causation_id="cause-1",
                    idempotency_key="first",
                ))
                second = db.append_event(self._event("second"))
                self.assertEqual(first["event_type"], "advisor.signal.recorded.v1")
                self.assertEqual(first["schema_version"], 1)
                self.assertEqual(first["source"], "test.producer")
                self.assertEqual(first["actor"], "operator")
                self.assertEqual(first["correlation_id"], "corr-1")
                self.assertEqual(first["causation_id"], "cause-1")
                self.assertEqual(first["idempotency_key"], "first")
                self.assertEqual(first["occurred_at_utc"], "2026-12-13T12:30:00+00:00")
                self.assertEqual(first["payload"], expected_payload)
                self.assertIsNotNone(first["recorded_at_utc"])
                self.assertLess(first["sequence"], second["sequence"])
                self.assertEqual(db.get_event(first["event_id"]), first)
                self.assertEqual(
                    [item["event_id"] for item in db.list_events(limit=1)],
                    [second["event_id"]],
                )
                self.assertEqual(
                    [item["event_id"] for item in db.list_aggregate_events("signal", "signal-first")],
                    [first["event_id"]],
                )
            finally:
                db.close()

    def test_event_idempotency_is_scoped_by_source_and_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            try:
                first = db.append_event(self._event("retry-1"))
                # Legitimate retry: new event_id + equivalent instant in another timezone (+07:00 == +00:00)
                same_instant_bangkok = datetime(2026, 12, 13, 19, 0, tzinfo=timezone(timedelta(hours=7)))
                duplicate = db.append_event(self._event(
                    "retry-1",
                    occurred_at_utc=same_instant_bangkok,
                ))
                trimmed = db.append_event(self._event(" retry-1 ", aggregate_id="signal-retry-1"))
                self.assertEqual(first["event_id"], duplicate["event_id"])
                self.assertEqual(first["sequence"], duplicate["sequence"])
                self.assertEqual(first["occurred_at_utc"], duplicate["occurred_at_utc"])
                self.assertEqual(first["event_id"], trimmed["event_id"])
                self.assertEqual(duplicate["payload"], first["payload"])

                # Same key with different payload -> explicit conflict
                with self.assertRaises(EventIdempotencyConflictError):
                    db.append_event(self._event(
                        "retry-1",
                        payload=self._signal_recorded_payload(signal_id=999, symbol="ETHUSDT"),
                    ))

                # Same key with different occurred_at_utc instant -> explicit conflict
                with self.assertRaises(EventIdempotencyConflictError):
                    db.append_event(self._event(
                        "retry-1",
                        occurred_at_utc=datetime(2026, 12, 13, 12, 5, tzinfo=timezone.utc),
                    ))

                # Same key with different event_type -> explicit conflict
                with self.assertRaises(EventIdempotencyConflictError):
                    db.append_event(self._event(
                        "retry-1",
                        event_type="advisor.signal.graded.v1",
                        payload=self._signal_graded_payload(),
                    ))

                # Same key with different aggregate_type / aggregate_id / actor / correlation_id -> explicit conflict
                with self.assertRaises(EventIdempotencyConflictError):
                    db.append_event(self._event("retry-1", aggregate_type="manual_card"))
                with self.assertRaises(EventIdempotencyConflictError):
                    db.append_event(self._event("retry-1", aggregate_id="signal-other"))
                with self.assertRaises(EventIdempotencyConflictError):
                    db.append_event(self._event("retry-1", actor="operator"))
                with self.assertRaises(EventIdempotencyConflictError):
                    db.append_event(self._event("retry-1", correlation_id="different-corr"))

                # Batch append containing a conflict rolls back the entire batch
                with self.assertRaises(EventIdempotencyConflictError):
                    db.append_events([
                        self._event("batch-new-ok"),
                        self._event("retry-1", aggregate_id="signal-conflict"),
                    ])
                self.assertEqual(
                    db.conn.execute(
                        "SELECT COUNT(*) FROM advisor_events WHERE idempotency_key = 'batch-new-ok'"
                    ).fetchone()[0],
                    0,
                )

                # Same key under a different source creates a separate event
                other_source = db.append_event(self._event(
                    "retry-1",
                    source="other-source",
                ))
                self.assertNotEqual(first["event_id"], other_source["event_id"])

                # Null idempotency_key allows multiple events from the same source
                no_key_1 = db.append_event(self._event(None))
                no_key_2 = db.append_event(self._event(None))
                self.assertNotEqual(no_key_1["event_id"], no_key_2["event_id"])

                self.assertEqual(
                    db.conn.execute("SELECT COUNT(*) FROM advisor_events").fetchone()[0],
                    4,
                )
            finally:
                db.close()

    def test_idempotency_conflict_rejects_different_event_type_and_aggregate_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            base_ts = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
            try:
                original = db.append_event(self._event(
                    "id-conflict-1",
                    aggregate_type="signal",
                    aggregate_id="sig-1",
                    occurred_at_utc=base_ts,
                ))
                with self.assertRaises(EventIdempotencyConflictError):
                    db.append_event(self._event(
                        "id-conflict-1",
                        event_type="advisor.signal.graded.v1",
                        aggregate_type="signal",
                        aggregate_id="sig-1",
                        occurred_at_utc=base_ts,
                        payload=self._signal_graded_payload(),
                    ))
                with self.assertRaises(EventIdempotencyConflictError):
                    db.append_event(self._event(
                        "id-conflict-1",
                        aggregate_type="manual_card",
                        aggregate_id="sig-1",
                        occurred_at_utc=base_ts,
                    ))
                with self.assertRaises(EventIdempotencyConflictError):
                    db.append_event(self._event(
                        "id-conflict-1",
                        aggregate_type="signal",
                        aggregate_id="sig-2",
                        occurred_at_utc=base_ts,
                    ))
                with self.assertRaises(EventIdempotencyConflictError):
                    db.append_event(self._event(
                        "id-conflict-1",
                        aggregate_type="signal",
                        aggregate_id="sig-1",
                        occurred_at_utc=base_ts + timedelta(seconds=1),
                    ))
                self.assertEqual(
                    db.conn.execute("SELECT COUNT(*) FROM advisor_events").fetchone()[0],
                    1,
                )
                self.assertEqual(db.get_event(original["event_id"]), original)
            finally:
                db.close()

    def test_domain_mutation_rolls_back_on_real_idempotency_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
            try:
                signal_id, _ = db.record_signal(
                    source_type="CLI",
                    source_chat_id="idem-chat",
                    source_message_id="idem-sig-1",
                    raw_text="BTC long",
                    parsed_signal=ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="LONG"),
                    grade="PASS",
                    reject_reasons=[],
                    market_snapshot={},
                    created_at_utc=now,
                    expires_at_utc=now + timedelta(days=1),
                )
                card = ManualExecutionCard(
                    card_id="idem-conflict-card",
                    symbol="BTCUSDT",
                    tier="CORE",
                    direction="LONG",
                    entry_low=60000.0,
                    entry_high=61000.0,
                    entry_ref=60500.0,
                    initial_stop=58000.0,
                    sl_distance_pct=4.13,
                    atr14_pct=1.2,
                    suggested_leverage=10.0,
                    est_liq_price=54000.0,
                    equity_snapshot_usdt=10000.0,
                    risk_pct_applied=1.0,
                    macro_size_mult=1.0,
                    funding_size_mult=1.0,
                    risk_usdt=100.0,
                    full_notional_usdt=2000.0,
                    full_qty=2000.0 / 60500.0,
                    leg1_notional_usdt=1000.0,
                    leg1_qty=1000.0 / 60500.0,
                    leg1_margin_usdt=100.0,
                    pyramid_legs=(
                        PyramidLeg(leg_num=1, allocation_pct=50, price=60500.0, qty=1000.0 / 60500.0, notional_usdt=1000.0, margin_usdt=100.0),
                    ),
                    warnings=(),
                    gate_summary="test fixture",
                    source_label="test",
                    signal_tp_ref=65000.0,
                    created_at_utc=now,
                    expires_at_utc=now + timedelta(days=1),
                )
                # Pre-insert conflicting event under the card's producer key
                db.append_event(AdvisorEvent(
                    event_type="advisor.manual_card.created.v1",
                    aggregate_type="manual_card",
                    aggregate_id=card.card_id,
                    occurred_at_utc=now,
                    source="advisor.storage",
                    actor="system",
                    correlation_id=f"signal:{signal_id}",
                    idempotency_key=f"manual-card:{card.card_id}:created",
                    payload={
                        "card_id": card.card_id,
                        "signal_id": signal_id,
                        "symbol": "ETHUSDT",
                        "direction": "SHORT",
                        "entry_low": 2000.0,
                        "entry_high": 2100.0,
                        "initial_stop": 2200.0,
                        "risk_usdt": 100.0,
                        "full_notional_usdt": 1000.0,
                        "created_at_utc": now.isoformat(),
                        "expires_at_utc": (now + timedelta(days=1)).isoformat(),
                    },
                ))
                with self.assertRaises(EventIdempotencyConflictError):
                    db.record_manual_card(card, signal_id, "card text")
                self.assertIsNone(db.get_manual_card(card.card_id))

                # Pre-insert conflicting brief event under brief:2026-12-25:generated
                db.append_event(AdvisorEvent(
                    event_type="advisor.brief.generated.v1",
                    aggregate_type="brief",
                    aggregate_id="999",
                    occurred_at_utc=now,
                    source="advisor.storage",
                    actor="system",
                    correlation_id="brief:2026-12-25",
                    idempotency_key="brief:2026-12-25:generated",
                    payload={
                        "brief_id": 999,
                        "brief_date_ict": "2026-12-25",
                        "previous_status": None,
                        "status": "DRY_RUN",
                        "scheduled_for_utc": now.isoformat(),
                        "sent_at_utc": None,
                    },
                ))
                with self.assertRaises(EventIdempotencyConflictError):
                    db.record_brief(
                        brief_date_ict="2026-12-25",
                        scheduled_for_utc=now,
                        sent_at_utc=None,
                        status="DRY_RUN",
                        market_snapshot={},
                        engine_snapshot={},
                        included_signal_ids=[],
                        included_intel_ids=[],
                        rendered_text="conflict brief",
                    )
                self.assertIsNone(
                    db.conn.execute(
                        "SELECT 1 FROM advisor_briefs WHERE brief_date_ict = '2026-12-25'"
                    ).fetchone()
                )

                # Pre-insert conflicting graded event under signal:<hash>:graded so record_signal fails on 2nd insert
                # and rolls back BOTH advisor_signals and the 1st advisor.signal.recorded.v1 event
                conflict_msg_key = AdvisorDB._source_message_key("idem-rb-chat", "idem-rb-msg")
                db.append_event(AdvisorEvent(
                    event_type="advisor.signal.graded.v1",
                    aggregate_type="signal",
                    aggregate_id="9999",
                    occurred_at_utc=now,
                    source="advisor.storage",
                    actor="system",
                    correlation_id="signal:9999",
                    idempotency_key=f"signal:{conflict_msg_key}:graded",
                    payload=self._signal_graded_payload(signal_id=9999, grade="REJECT", reject_reasons=["PREEXISTING"]),
                ))
                before_sig_events = db.conn.execute(
                    "SELECT COUNT(*) FROM advisor_events WHERE event_type = 'advisor.signal.recorded.v1'"
                ).fetchone()[0]
                with self.assertRaises(EventIdempotencyConflictError):
                    db.record_signal(
                        source_type="CLI",
                        source_chat_id="idem-rb-chat",
                        source_message_id="idem-rb-msg",
                        raw_text="BTC long",
                        parsed_signal=ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="LONG"),
                        grade="PASS",
                        reject_reasons=[],
                        market_snapshot={},
                        created_at_utc=now,
                        expires_at_utc=now + timedelta(days=1),
                    )
                self.assertFalse(db.has_signal("idem-rb-chat", "idem-rb-msg"))
                after_sig_events = db.conn.execute(
                    "SELECT COUNT(*) FROM advisor_events WHERE event_type = 'advisor.signal.recorded.v1'"
                ).fetchone()[0]
                self.assertEqual(after_sig_events, before_sig_events)
            finally:
                db.close()

    def test_invalid_event_envelopes_and_secret_payload_keys_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            try:
                now = datetime(2026, 12, 13, tzinfo=timezone.utc)
                with self.assertRaises(ValueError):
                    db.append_event(AdvisorEvent(
                        event_type="unknown.event.v1",
                        aggregate_type="signal",
                        aggregate_id="s1",
                        occurred_at_utc=now,
                        source="test",
                        actor="system",
                        payload=self._signal_recorded_payload(),
                    ))
                for bad_secret in (
                    {"api_key": "do-not-store"},
                    {"binance_api_key": "x"},
                    {"api_secret": "x"},
                    {"botToken": "x"},
                    {"accessToken": "x"},
                    {"telegram_bot_token": "x"},
                    {"private_key": "x"},
                    {"session_string": "x"},
                    {"nested": [{"auth_token": "x"}]},
                ):
                    bad_payload = dict(self._signal_recorded_payload())
                    bad_payload.update(bad_secret)
                    with self.assertRaises(ValueError, msg=f"Expected rejection for {bad_secret}"):
                        db.append_event(self._event("secret", payload=bad_payload))

                # Innocuous extra/unlisted fields are rejected by per-event payload schemas
                for extra_field in (
                    {"note": "freeform"},
                    {"extra": "data"},
                    {"raw_excerpt": "untrusted tweet text"},
                    {"raw_text": "raw telegram message"},
                    {"source_url": "https://x.com/user/status/1"},
                    {"source_chat_id": "-1001234567890"},
                    {"rendered_text": "brief body"},
                    {"summary": "intel summary"},
                    {"user_id": "123456789"},
                    {"chat_id": "999999"},
                ):
                    extra_payload = dict(self._signal_recorded_payload())
                    extra_payload.update(extra_field)
                    with self.assertRaises(ValueError, msg=f"Expected schema rejection for {extra_field}"):
                        db.append_event(self._event("extra-field", payload=extra_payload))

                # Missing required field or wrong field types rejected
                missing_field = dict(self._signal_recorded_payload())
                missing_field.pop("grade")
                with self.assertRaises(ValueError):
                    db.append_event(self._event("missing-field", payload=missing_field))

                bool_int_payload = dict(self._signal_recorded_payload())
                bool_int_payload["signal_id"] = True
                with self.assertRaises(ValueError):
                    db.append_event(self._event("bool-int", payload=bool_int_payload))

                bad_ts_payload = dict(self._signal_recorded_payload())
                bad_ts_payload["created_at_utc"] = "not-a-timestamp"
                with self.assertRaises(ValueError):
                    db.append_event(self._event("bad-ts", payload=bad_ts_payload))

                # Sensitive values smuggled inside allow-listed string fields are rejected
                for bad_value_payload in (
                    {
                        "intel_id": 1,
                        "source_type": "X",
                        "canonical_url_hash": "https://x.com/user/status/1",
                        "ticker": "BTCUSDT",
                        "bias": "BULLISH",
                        "timeframe": "4H",
                        "parser_backend": "x_oembed",
                        "created_at_utc": "2026-12-13T12:00:00+00:00",
                        "expires_at_utc": "2026-12-14T12:00:00+00:00",
                    },
                    self._signal_graded_payload(reject_reasons=["https://t.me/private_channel"]),
                    self._signal_graded_payload(reject_reasons=["-1001234567890"]),
                    self._signal_graded_payload(reject_reasons=["Bearer sk-secret1234567890"]),
                    self._signal_graded_payload(reject_reasons=["123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"]),
                    self._signal_graded_payload(reject_reasons=["line1\nline2"]),
                ):
                    ev_type = (
                        "advisor.intel.recorded.v1"
                        if "canonical_url_hash" in bad_value_payload
                        else "advisor.signal.graded.v1"
                    )
                    with self.assertRaises(ValueError, msg=f"Expected sensitive-value rejection for {bad_value_payload}"):
                        db.append_event(self._event("bad-val", event_type=ev_type, payload=bad_value_payload))

                # Unknown update variant rejected
                with self.assertRaises(ValueError):
                    db.append_event(self._event(
                        "bad-pos-change",
                        event_type="advisor.paper_position.updated.v1",
                        aggregate_type="paper_position",
                        aggregate_id="pos-1",
                        payload={"position_id": "pos-1", "change": "UNKNOWN_CHANGE"},
                    ))

                # All 9 event types (including all 3 paper_position.updated variants) succeed when schema-valid
                valid_samples = [
                    ("advisor.signal.recorded.v1", "signal", "s-1", self._signal_recorded_payload()),
                    ("advisor.signal.graded.v1", "signal", "s-1", self._signal_graded_payload(reject_reasons=["STOP_TOO_TIGHT_NOISE"])),
                    ("advisor.intel.recorded.v1", "intel", "i-1", {
                        "intel_id": 1,
                        "source_type": "X",
                        "canonical_url_hash": "a" * 64,
                        "ticker": "BTCUSDT",
                        "bias": "BULLISH",
                        "timeframe": "4H",
                        "parser_backend": "x_oembed",
                        "created_at_utc": "2026-12-13T12:00:00+00:00",
                        "expires_at_utc": "2026-12-14T12:00:00+00:00",
                    }),
                    ("advisor.manual_card.created.v1", "manual_card", "c-1", {
                        "card_id": "c-1",
                        "signal_id": 1,
                        "symbol": "BTCUSDT",
                        "direction": "LONG",
                        "entry_low": 60000.0,
                        "entry_high": 61000.0,
                        "initial_stop": 58000.0,
                        "risk_usdt": 100.0,
                        "full_notional_usdt": 2000.0,
                        "created_at_utc": "2026-12-13T12:00:00+00:00",
                        "expires_at_utc": "2026-12-14T12:00:00+00:00",
                    }),
                    ("advisor.paper_position.opened.v1", "paper_position", "p-1", {
                        "position_id": "p-1",
                        "card_id": "c-1",
                        "signal_id": None,
                        "symbol": "BTCUSDT",
                        "direction": "LONG",
                        "entry_price": 60500.0,
                        "initial_stop": 58000.0,
                        "qty": 0.02,
                        "notional_usdt": 1210.0,
                        "risk_usdt": 100.0,
                        "opened_at_utc": "2026-12-13T12:00:00+00:00",
                    }),
                    ("advisor.paper_position.updated.v1", "paper_position", "p-1", {
                        "position_id": "p-1",
                        "change": "PYRAMID_LEG_FILLED",
                        "legs_filled": 2,
                        "fill_price": 62000.0,
                        "entry_price": 61000.0,
                        "qty": 0.03,
                        "notional_usdt": 1830.0,
                        "margin_allocated_usdt": 183.0,
                        "fees_paid_usdt": 1.1,
                    }),
                    ("advisor.paper_position.updated.v1", "paper_position", "p-1", {
                        "position_id": "p-1",
                        "change": "TRAIL_UPDATED",
                        "extreme_price": 63000.0,
                        "trail_stop": 61500.0,
                        "last_trail_bar_ms": 1797163200000,
                    }),
                    ("advisor.paper_position.updated.v1", "paper_position", "p-1", {
                        "position_id": "p-1",
                        "change": "FUNDING_APPLIED",
                        "funding_delta_usdt": -1.25,
                        "funding_paid_usdt": -1.25,
                        "last_funding_ms": 1797163200000,
                    }),
                    ("advisor.paper_position.closed.v1", "paper_position", "p-1", {
                        "position_id": "p-1",
                        "symbol": "BTCUSDT",
                        "direction": "LONG",
                        "status": "CLOSED_MANUAL",
                        "exit_price": 63000.0,
                        "exit_reason": "CLOSED_MANUAL",
                        "realized_pnl_usdt": 50.0,
                        "realized_r_multiple": 0.5,
                        "fees_paid_usdt": 2.0,
                        "funding_paid_usdt": -1.25,
                        "closed_at_utc": "2026-12-13T13:00:00+00:00",
                    }),
                    ("advisor.brief.generated.v1", "brief", "b-1", {
                        "brief_id": 1,
                        "brief_date_ict": "2026-12-13",
                        "previous_status": None,
                        "status": "DRY_RUN",
                        "scheduled_for_utc": "2026-12-13T12:00:00+00:00",
                        "sent_at_utc": None,
                    }),
                    ("advisor.brief.delivery_status_changed.v1", "brief", "b-1", {
                        "brief_id": 1,
                        "brief_date_ict": "2026-12-13",
                        "previous_status": "DRY_RUN",
                        "status": "SENT",
                        "scheduled_for_utc": "2026-12-13T12:00:00+00:00",
                        "sent_at_utc": "2026-12-13T12:01:00+00:00",
                    }),
                ]
                for idx, (ev_type, agg_type, agg_id, payload) in enumerate(valid_samples):
                    persisted = db.append_event(self._event(
                        f"valid-schema-{idx}",
                        event_type=ev_type,
                        aggregate_type=agg_type,
                        aggregate_id=agg_id,
                        payload=payload,
                    ))
                    self.assertEqual(persisted["event_type"], ev_type)

                with self.assertRaises(ValueError):
                    db.append_event(self._event("non-string-key", payload={1: "not-json-object"}))
                with self.assertRaises(ValueError):
                    db.append_event(self._event(
                        "oversized",
                        event_type="advisor.signal.graded.v1",
                        payload=self._signal_graded_payload(reject_reasons=["X" * 400 for _ in range(200)]),
                    ))
                for bad_payload in (["not-an-object"], "raw-string", 123):
                    with self.assertRaises(ValueError):
                        db.append_event(self._event("bad-type", payload=bad_payload))  # type: ignore[arg-type]
                for bad_float in (float("nan"), float("inf")):
                    nan_payload = dict(self._signal_recorded_payload())
                    nan_payload["confidence"] = bad_float
                    with self.assertRaises(ValueError):
                        db.append_event(self._event("bad-float", payload=nan_payload))

                for bad_ver in (0, -1, True, 2):
                    with self.assertRaises(ValueError):
                        db.append_event(AdvisorEvent(
                            event_type="advisor.signal.recorded.v1",
                            schema_version=bad_ver,  # type: ignore[arg-type]
                            aggregate_type="signal",
                            aggregate_id="s1",
                            occurred_at_utc=now,
                            source="test",
                            actor="system",
                            payload=self._signal_recorded_payload(),
                        ))

                with self.assertRaises(ValueError):
                    db.append_event(AdvisorEvent(
                        event_type="advisor.signal.recorded.v1",
                        aggregate_type="signal",
                        aggregate_id="s1",
                        occurred_at_utc=now,
                        source="test",
                        actor="system",
                        payload=self._signal_recorded_payload(),
                        event_id="not-a-uuid",
                    ))

                for field_name in ("aggregate_type", "aggregate_id", "source", "actor", "correlation_id", "causation_id", "idempotency_key"):
                    for bad_val in ("   ", "x" * 257):
                        kwargs: dict = {
                            "event_type": "advisor.signal.recorded.v1",
                            "aggregate_type": "signal",
                            "aggregate_id": "s1",
                            "occurred_at_utc": now,
                            "source": "test",
                            "actor": "system",
                            "payload": self._signal_recorded_payload(),
                        }
                        kwargs[field_name] = bad_val
                        with self.assertRaises(ValueError):
                            db.append_event(AdvisorEvent(**kwargs))

                with self.assertRaises(ValueError):
                    db.append_event(AdvisorEvent(
                        event_type="advisor.signal.recorded.v1",
                        aggregate_type="signal",
                        aggregate_id="naive",
                        occurred_at_utc=datetime(2026, 12, 13),
                        source="test",
                        actor="system",
                        payload=self._signal_recorded_payload(),
                    ))
                with self.assertRaises(ValueError):
                    db.list_events(limit=501)
                for bad_limit in (0, -1, True):
                    with self.assertRaises(ValueError):
                        db.list_events(limit=bad_limit)  # type: ignore[arg-type]
                for bad_cursor in (0, -1, True):
                    with self.assertRaises(ValueError):
                        db.list_events(before_sequence=bad_cursor)  # type: ignore[arg-type]
                    with self.assertRaises(ValueError):
                        db.list_aggregate_events("signal", "s1", after_sequence=bad_cursor)  # type: ignore[arg-type]

                # Whitespace normalization on correlation_id
                corr_ev = db.append_event(AdvisorEvent(
                    event_type="advisor.signal.recorded.v1",
                    aggregate_type="signal",
                    aggregate_id="s-corr",
                    occurred_at_utc=now,
                    source="test",
                    actor="system",
                    payload=self._signal_recorded_payload(),
                    correlation_id=" c-trimmed ",
                    causation_id=" cause-trimmed ",
                ))
                self.assertEqual(corr_ev["correlation_id"], "c-trimmed")
                self.assertEqual(corr_ev["causation_id"], "cause-trimmed")
                self.assertEqual(
                    [e["event_id"] for e in db.list_events(correlation_id="c-trimmed")],
                    [corr_ev["event_id"]],
                )

                # append_events rejects running inside an unrelated open transaction
                db.conn.execute("BEGIN IMMEDIATE")
                try:
                    with self.assertRaises(RuntimeError):
                        db.append_events([self._event("inside-tx")])
                finally:
                    db.conn.rollback()
            finally:
                db.close()

    def test_event_queries_support_filters_and_cursor_pagination(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
            try:
                events = [
                    db.append_event(AdvisorEvent(
                        event_type="advisor.signal.recorded.v1" if i % 2 == 0 else "advisor.signal.graded.v1",
                        aggregate_type="signal",
                        aggregate_id="sig-10" if i < 3 else "sig-20",
                        occurred_at_utc=now,
                        source="test",
                        actor="system",
                        payload=(
                            self._signal_recorded_payload(signal_id=i)
                            if i % 2 == 0
                            else self._signal_graded_payload(signal_id=i)
                        ),
                        correlation_id="wf-a" if i in (0, 2, 4) else "wf-b",
                    ))
                    for i in range(5)
                ]
                page1 = db.list_events(limit=2)
                self.assertEqual([e["payload"]["signal_id"] for e in page1], [4, 3])
                page2 = db.list_events(limit=2, before_sequence=page1[-1]["sequence"])
                self.assertEqual([e["payload"]["signal_id"] for e in page2], [2, 1])
                page3 = db.list_events(limit=2, before_sequence=page2[-1]["sequence"])
                self.assertEqual([e["payload"]["signal_id"] for e in page3], [0])

                self.assertEqual(
                    [e["payload"]["signal_id"] for e in db.list_events(event_type="advisor.signal.graded.v1")],
                    [3, 1],
                )
                self.assertEqual(
                    [e["payload"]["signal_id"] for e in db.list_events(aggregate_type="signal", aggregate_id="sig-20")],
                    [4, 3],
                )
                self.assertEqual(
                    [e["payload"]["signal_id"] for e in db.list_events(correlation_id="wf-a")],
                    [4, 2, 0],
                )

                agg_p1 = db.list_aggregate_events("signal", "sig-10", limit=2)
                self.assertEqual([e["payload"]["signal_id"] for e in agg_p1], [0, 1])
                agg_p2 = db.list_aggregate_events(
                    "signal", "sig-10", limit=2, after_sequence=agg_p1[-1]["sequence"]
                )
                self.assertEqual([e["payload"]["signal_id"] for e in agg_p2], [2])
                self.assertEqual(len(events), 5)
            finally:
                db.close()

    def test_batch_append_is_atomic_and_event_rows_are_immutable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            try:
                duplicate_id = "c3b7e34b-0d8c-4e7b-8d75-8b4e2f90c6b1"
                first = AdvisorEvent(
                    event_type="advisor.signal.recorded.v1",
                    aggregate_type="signal",
                    aggregate_id="first",
                    occurred_at_utc=datetime(2026, 12, 13, tzinfo=timezone.utc),
                    source="test",
                    actor="system",
                    payload=self._signal_recorded_payload(signal_id=1),
                    event_id=duplicate_id,
                )
                second = AdvisorEvent(
                    event_type="advisor.signal.recorded.v1",
                    aggregate_type="signal",
                    aggregate_id="second",
                    occurred_at_utc=datetime(2026, 12, 13, tzinfo=timezone.utc),
                    source="test",
                    actor="system",
                    payload=self._signal_recorded_payload(signal_id=2),
                    event_id=duplicate_id,
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    db.append_events([first, second])
                self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM advisor_events").fetchone()[0], 0)

                stored = db.append_event(self._event("immutable"))
                with self.assertRaises(sqlite3.IntegrityError):
                    db.conn.execute(
                        "UPDATE advisor_events SET actor='operator' WHERE event_id=?",
                        (stored["event_id"],),
                    )
                db.conn.rollback()
                with self.assertRaises(sqlite3.IntegrityError):
                    db.conn.execute(
                        "DELETE FROM advisor_events WHERE event_id=?",
                        (stored["event_id"],),
                    )
                db.conn.rollback()
            finally:
                db.close()

    def test_concurrent_event_writers_preserve_unique_sequences(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "advisor.sqlite"
            db = AdvisorDB(db_path)
            failures: list[Exception] = []
            shared_ids: dict[int, set[str]] = {k: set() for k in range(5)}
            shared_lock = threading.Lock()
            barrier = threading.Barrier(4)

            def writer(worker: int) -> None:
                worker_db = AdvisorDB(db_path)
                try:
                    barrier.wait()
                    for k in range(5):
                        shared_ev = worker_db.append_event(AdvisorEvent(
                            event_type="advisor.signal.recorded.v1",
                            aggregate_type="signal",
                            aggregate_id=f"shared-{k}",
                            occurred_at_utc=datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc),
                            source="concurrent-shared",
                            actor="system",
                            payload=self._signal_recorded_payload(signal_id=1000 + k),
                            idempotency_key=f"shared-key-{k}",
                        ))
                        with shared_lock:
                            shared_ids[k].add(shared_ev["event_id"])
                    for index in range(10):
                        worker_db.append_event(self._event(f"worker-{worker}-{index}"))
                except Exception as exc:
                    failures.append(exc)
                finally:
                    worker_db.close()

            threads = [threading.Thread(target=writer, args=(worker,)) for worker in range(4)]
            try:
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join()
                self.assertEqual(failures, [])
                for k in range(5):
                    self.assertEqual(len(shared_ids[k]), 1)
                with self.assertRaises(EventIdempotencyConflictError):
                    db.append_event(AdvisorEvent(
                        event_type="advisor.signal.recorded.v1",
                        aggregate_type="signal",
                        aggregate_id="shared-0",
                        occurred_at_utc=datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc),
                        source="concurrent-shared",
                        actor="system",
                        payload=self._signal_recorded_payload(signal_id=9999),
                        idempotency_key="shared-key-0",
                    ))
                self.assertEqual(
                    db.conn.execute(
                        "SELECT COUNT(*) FROM advisor_events WHERE source='concurrent-shared'"
                    ).fetchone()[0],
                    5,
                )
                rows = db.conn.execute(
                    "SELECT sequence FROM advisor_events ORDER BY sequence"
                ).fetchall()
                sequences = [int(row["sequence"]) for row in rows]
                self.assertEqual(len(sequences), 45)
                self.assertEqual(len(set(sequences)), 45)
                self.assertEqual(sequences, sorted(sequences))
            finally:
                db.close()

    def test_brief_lifecycle_and_concurrent_status_transitions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "advisor.sqlite"
            db = AdvisorDB(db_path)
            now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
            try:
                # Direct SENT on fresh date emits generated + delivery_status_changed with causation chain
                b_sent = db.record_brief(
                    brief_date_ict="2026-12-10",
                    scheduled_for_utc=now,
                    sent_at_utc=now,
                    status="SENT",
                    market_snapshot={},
                    engine_snapshot={},
                    included_signal_ids=[],
                    included_intel_ids=[],
                    rendered_text="sent directly",
                    telegram_message_id="m1",
                )
                sent_events = db.list_aggregate_events("brief", str(b_sent))
                self.assertEqual(
                    [e["event_type"] for e in sent_events],
                    ["advisor.brief.generated.v1", "advisor.brief.delivery_status_changed.v1"],
                )
                self.assertEqual(sent_events[0]["correlation_id"], "brief:2026-12-10")
                self.assertEqual(sent_events[1]["correlation_id"], "brief:2026-12-10")
                self.assertEqual(sent_events[1]["causation_id"], sent_events[0]["event_id"])
                self.assertEqual(sent_events[1]["payload"]["status"], "SENT")

                # Direct FAILED -> SENT emits 3 events
                b_fail = db.record_brief(
                    brief_date_ict="2026-12-11",
                    scheduled_for_utc=now,
                    sent_at_utc=None,
                    status="FAILED",
                    market_snapshot={},
                    engine_snapshot={},
                    included_signal_ids=[],
                    included_intel_ids=[],
                    rendered_text="failed first",
                    error_text="network",
                )
                db.record_brief(
                    brief_date_ict="2026-12-11",
                    scheduled_for_utc=now,
                    sent_at_utc=now + timedelta(minutes=2),
                    status="SENT",
                    market_snapshot={},
                    engine_snapshot={},
                    included_signal_ids=[],
                    included_intel_ids=[],
                    rendered_text="sent retry",
                    telegram_message_id="m2",
                )
                fail_events = db.list_aggregate_events("brief", str(b_fail))
                self.assertEqual(
                    [(e["event_type"], e["payload"]["previous_status"], e["payload"]["status"]) for e in fail_events],
                    [
                        ("advisor.brief.generated.v1", None, "FAILED"),
                        ("advisor.brief.delivery_status_changed.v1", None, "FAILED"),
                        ("advisor.brief.delivery_status_changed.v1", "FAILED", "SENT"),
                    ],
                )

                # Revisit cycle DRY_RUN -> DRY_RUN (no extra event) -> FAILED -> DRY_RUN -> SENT -> DRY_RUN (no-op)
                b_revisit = db.record_brief(
                    brief_date_ict="2026-12-12",
                    scheduled_for_utc=now,
                    sent_at_utc=None,
                    status="DRY_RUN",
                    market_snapshot={},
                    engine_snapshot={},
                    included_signal_ids=[],
                    included_intel_ids=[],
                    rendered_text="dry 1",
                )
                db.record_brief(
                    brief_date_ict="2026-12-12",
                    scheduled_for_utc=now,
                    sent_at_utc=None,
                    status="DRY_RUN",
                    market_snapshot={},
                    engine_snapshot={},
                    included_signal_ids=[],
                    included_intel_ids=[],
                    rendered_text="dry 2",
                )
                db.record_brief(
                    brief_date_ict="2026-12-12",
                    scheduled_for_utc=now,
                    sent_at_utc=None,
                    status="FAILED",
                    market_snapshot={},
                    engine_snapshot={},
                    included_signal_ids=[],
                    included_intel_ids=[],
                    rendered_text="failed",
                    error_text="timeout",
                )
                db.record_brief(
                    brief_date_ict="2026-12-12",
                    scheduled_for_utc=now,
                    sent_at_utc=None,
                    status="DRY_RUN",
                    market_snapshot={},
                    engine_snapshot={},
                    included_signal_ids=[],
                    included_intel_ids=[],
                    rendered_text="dry 3",
                )
                db.record_brief(
                    brief_date_ict="2026-12-12",
                    scheduled_for_utc=now,
                    sent_at_utc=now,
                    status="SENT",
                    market_snapshot={},
                    engine_snapshot={},
                    included_signal_ids=[],
                    included_intel_ids=[],
                    rendered_text="sent final",
                    telegram_message_id="m3",
                )
                db.record_brief(
                    brief_date_ict="2026-12-12",
                    scheduled_for_utc=now,
                    sent_at_utc=None,
                    status="FAILED",
                    market_snapshot={},
                    engine_snapshot={},
                    included_signal_ids=[],
                    included_intel_ids=[],
                    rendered_text="ignored fail after sent",
                    error_text="late",
                )
                revisit_events = db.list_aggregate_events("brief", str(b_revisit))
                self.assertEqual(
                    [(e["event_type"], e["payload"]["previous_status"], e["payload"]["status"]) for e in revisit_events],
                    [
                        ("advisor.brief.generated.v1", None, "DRY_RUN"),
                        ("advisor.brief.delivery_status_changed.v1", "DRY_RUN", "FAILED"),
                        ("advisor.brief.delivery_status_changed.v1", "FAILED", "DRY_RUN"),
                        ("advisor.brief.delivery_status_changed.v1", "DRY_RUN", "SENT"),
                    ],
                )

                # Multi-connection concurrent brief updates never emit events after SENT
                statuses = ["DRY_RUN", "FAILED", "SENT", "DRY_RUN", "FAILED", "DRY_RUN"]
                barrier = threading.Barrier(len(statuses))
                errors: list[Exception] = []

                def brief_worker(st: str) -> None:
                    wdb = AdvisorDB(db_path)
                    try:
                        barrier.wait()
                        wdb.record_brief(
                            brief_date_ict="2026-12-14",
                            scheduled_for_utc=now,
                            sent_at_utc=now if st == "SENT" else None,
                            status=st,
                            market_snapshot={},
                            engine_snapshot={},
                            included_signal_ids=[],
                            included_intel_ids=[],
                            rendered_text=f"brief-{st}",
                            telegram_message_id="m4" if st == "SENT" else None,
                        )
                    except Exception as exc:
                        errors.append(exc)
                    finally:
                        wdb.close()

                threads = [threading.Thread(target=brief_worker, args=(st,)) for st in statuses]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
                self.assertEqual(errors, [])
                row = db.conn.execute(
                    "SELECT id, status FROM advisor_briefs WHERE brief_date_ict = '2026-12-14'"
                ).fetchone()
                assert row is not None
                self.assertEqual(row["status"], "SENT")
                conc_events = db.list_aggregate_events("brief", str(row["id"]))
                sent_indices = [i for i, e in enumerate(conc_events) if e["payload"]["status"] == "SENT" and e["event_type"] == "advisor.brief.delivery_status_changed.v1"]
                self.assertEqual(len(sent_indices), 1)
                self.assertEqual(sent_indices[0], len(conc_events) - 1)
            finally:
                db.close()


    def test_advisor_domain_writes_emit_atomic_events_and_ignore_duplicate_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
            try:
                parsed = ParsedSignal(
                    is_trade_signal=True,
                    symbol="BTCUSDT",
                    direction="LONG",
                    confidence=0.8,
                )
                signal_id, inserted = db.record_signal(
                    source_type="CLI",
                    source_chat_id="test-chat",
                    source_message_id="signal-1",
                    raw_text="BTC long",
                    parsed_signal=parsed,
                    grade="PASS",
                    reject_reasons=[],
                    market_snapshot={"mark_price": 90000.0},
                    created_at_utc=now,
                    expires_at_utc=now + timedelta(hours=24),
                )
                self.assertTrue(inserted)
                signal_events = db.list_aggregate_events("signal", str(signal_id))
                self.assertEqual(
                    [event["event_type"] for event in signal_events],
                    ["advisor.signal.recorded.v1", "advisor.signal.graded.v1"],
                )
                self.assertEqual(signal_events[1]["causation_id"], signal_events[0]["event_id"])
                self.assertTrue(all("test-chat" not in event["idempotency_key"] for event in signal_events))

                _, duplicate = db.record_signal(
                    source_type="CLI",
                    source_chat_id="test-chat",
                    source_message_id="signal-1",
                    raw_text="duplicate",
                    parsed_signal=parsed,
                    grade="PASS",
                    reject_reasons=[],
                    market_snapshot={},
                    created_at_utc=now,
                    expires_at_utc=now + timedelta(hours=24),
                )
                self.assertFalse(duplicate)
                self.assertEqual(
                    db.conn.execute("SELECT COUNT(*) FROM advisor_events WHERE aggregate_type='signal'").fetchone()[0],
                    2,
                )

                intel_id, intel_inserted = db.record_intel_item(
                    source_type="X",
                    source_chat_id="intel-chat",
                    source_message_id="intel-1",
                    source_url="https://x.com/example/status/1",
                    ticker="BTCUSDT",
                    bias="BULLISH",
                    key_levels=["90000", "92000"],
                    timeframe="4H",
                    summary="Spot demand remains firm.",
                    parser_backend="test",
                    raw_excerpt="untrusted raw excerpt is deliberately not copied to event payload",
                    created_at_utc=now,
                    expires_at_utc=now + timedelta(hours=24),
                )
                self.assertTrue(intel_inserted)
                intel_events = db.list_aggregate_events("intel", str(intel_id))
                self.assertEqual(len(intel_events), 1)
                self.assertNotIn("raw_excerpt", intel_events[0]["payload"])

                brief_id = db.record_brief(
                    brief_date_ict="2026-12-13",
                    scheduled_for_utc=now,
                    sent_at_utc=None,
                    status="DRY_RUN",
                    market_snapshot={},
                    engine_snapshot={},
                    included_signal_ids=[signal_id],
                    included_intel_ids=[intel_id],
                    rendered_text="private brief text",
                )
                db.record_brief(
                    brief_date_ict="2026-12-13",
                    scheduled_for_utc=now,
                    sent_at_utc=now + timedelta(minutes=1),
                    status="SENT",
                    market_snapshot={},
                    engine_snapshot={},
                    included_signal_ids=[signal_id],
                    included_intel_ids=[intel_id],
                    rendered_text="private brief text",
                    telegram_message_id="message-1",
                )
                brief_events = db.list_aggregate_events("brief", str(brief_id))
                self.assertEqual(
                    [event["event_type"] for event in brief_events],
                    [
                        "advisor.brief.generated.v1",
                        "advisor.brief.delivery_status_changed.v1",
                    ],
                )
            finally:
                db.close()


    def test_paper_position_lifecycle_emits_open_update_and_close_events(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
            try:
                signal_id, _ = db.record_signal(
                    source_type="CLI",
                    source_chat_id="paper-chat",
                    source_message_id="paper-signal",
                    raw_text="BTC long",
                    parsed_signal=ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="LONG"),
                    grade="PASS",
                    reject_reasons=[],
                    market_snapshot={},
                    created_at_utc=now,
                    expires_at_utc=now + timedelta(days=1),
                )
                card = ManualExecutionCard(
                    card_id="event-card-1",
                    symbol="BTCUSDT",
                    tier="CORE",
                    direction="LONG",
                    entry_low=60000.0,
                    entry_high=61000.0,
                    entry_ref=60500.0,
                    initial_stop=58000.0,
                    sl_distance_pct=4.13,
                    atr14_pct=1.2,
                    suggested_leverage=10.0,
                    est_liq_price=54000.0,
                    equity_snapshot_usdt=10000.0,
                    risk_pct_applied=1.0,
                    macro_size_mult=1.0,
                    funding_size_mult=1.0,
                    risk_usdt=100.0,
                    full_notional_usdt=2000.0,
                    full_qty=2000.0 / 60500.0,
                    leg1_notional_usdt=1000.0,
                    leg1_qty=1000.0 / 60500.0,
                    leg1_margin_usdt=100.0,
                    pyramid_legs=(
                        PyramidLeg(leg_num=1, allocation_pct=50, price=60500.0, qty=1000.0 / 60500.0, notional_usdt=1000.0, margin_usdt=100.0),
                        PyramidLeg(leg_num=2, allocation_pct=30, price=62500.0, qty=600.0 / 62500.0, notional_usdt=600.0, margin_usdt=60.0),
                        PyramidLeg(leg_num=3, allocation_pct=20, price=64500.0, qty=400.0 / 64500.0, notional_usdt=400.0, margin_usdt=40.0),
                    ),
                    warnings=(),
                    gate_summary="test fixture",
                    source_label="test",
                    signal_tp_ref=65000.0,
                    created_at_utc=now,
                    expires_at_utc=now + timedelta(days=1),
                )
                db.record_manual_card(card, signal_id, "card text")
                position = db.approve_card_to_paper(
                    card.card_id,
                    fill_price=60500.0,
                    opened_at_utc=now + timedelta(minutes=1),
                )
                position_id = position["position_id"]
                self.assertEqual(
                    db.list_aggregate_events("paper_position", position_id)[0]["event_type"],
                    "advisor.paper_position.opened.v1",
                )

                db.add_pyramid_leg(position_id, fill_price=62500.0, expected_leg=2)
                db.update_paper_position_trail(
                    position_id,
                    extreme_price=64000.0,
                    trail_stop=62000.0,
                    last_trail_bar_ms=1797163200000,
                )
                db.apply_paper_position_funding(
                    position_id,
                    funding_delta_usdt=-1.25,
                    last_funding_ms=1797163200000,
                    expected_last_funding_ms=None,
                )
                with self.assertRaises(ValueError):
                    db.apply_paper_position_funding(
                        position_id,
                        funding_delta_usdt=-1.25,
                        last_funding_ms=1797163200000,
                        expected_last_funding_ms=1797163200000,
                    )
                db.close_paper_position(
                    position_id,
                    exit_price=63000.0,
                    status="CLOSED_MANUAL",
                    closed_at_utc=now + timedelta(hours=1),
                )
                events = db.list_aggregate_events("paper_position", position_id)
                self.assertEqual(
                    [event["event_type"] for event in events],
                    [
                        "advisor.paper_position.opened.v1",
                        "advisor.paper_position.updated.v1",
                        "advisor.paper_position.updated.v1",
                        "advisor.paper_position.updated.v1",
                        "advisor.paper_position.closed.v1",
                    ],
                )
                self.assertEqual(events[1]["payload"]["change"], "PYRAMID_LEG_FILLED")
                self.assertEqual(events[2]["payload"]["change"], "TRAIL_UPDATED")
                self.assertEqual(events[3]["payload"]["change"], "FUNDING_APPLIED")
                self.assertEqual(events[4]["payload"]["status"], "CLOSED_MANUAL")

                workflow_events = list(reversed(db.list_events(correlation_id=f"signal:{signal_id}")))
                self.assertEqual(
                    [event["event_type"] for event in workflow_events],
                    [
                        "advisor.signal.recorded.v1",
                        "advisor.signal.graded.v1",
                        "advisor.manual_card.created.v1",
                        "advisor.paper_position.opened.v1",
                        "advisor.paper_position.updated.v1",
                        "advisor.paper_position.updated.v1",
                        "advisor.paper_position.updated.v1",
                        "advisor.paper_position.closed.v1",
                    ],
                )
            finally:
                db.close()

    def test_all_domain_producers_roll_back_together_on_event_ledger_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
            try:
                original_append = db._append_event_on_connection

                def fail_immediately(_event: AdvisorEvent) -> dict:
                    raise RuntimeError("simulated ledger write failure")

                # 1. record_signal failing on 2nd event rolls back both advisor_signals and 1st event
                calls = {"n": 0}

                def fail_second(ev: AdvisorEvent) -> dict:
                    calls["n"] += 1
                    if calls["n"] == 2:
                        raise RuntimeError("simulated second-event failure")
                    return original_append(ev)

                db._append_event_on_connection = fail_second
                with self.assertRaisesRegex(RuntimeError, "simulated second-event failure"):
                    db.record_signal(
                        source_type="CLI",
                        source_chat_id="rb-chat",
                        source_message_id="rb-sig",
                        raw_text="BTC long",
                        parsed_signal=ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="LONG"),
                        grade="PASS",
                        reject_reasons=[],
                        market_snapshot={},
                        created_at_utc=now,
                        expires_at_utc=now + timedelta(days=1),
                    )
                db._append_event_on_connection = original_append
                self.assertFalse(db.has_signal("rb-chat", "rb-sig"))
                self.assertEqual(db.conn.execute("SELECT COUNT(*) FROM advisor_events").fetchone()[0], 0)

                # Valid signal for subsequent tests
                signal_id, _ = db.record_signal(
                    source_type="CLI",
                    source_chat_id="rb-chat",
                    source_message_id="rb-sig-ok",
                    raw_text="BTC long",
                    parsed_signal=ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="LONG"),
                    grade="PASS",
                    reject_reasons=[],
                    market_snapshot={},
                    created_at_utc=now,
                    expires_at_utc=now + timedelta(days=1),
                )
                card = ManualExecutionCard(
                    card_id="rollback-card",
                    symbol="BTCUSDT",
                    tier="CORE",
                    direction="LONG",
                    entry_low=60000.0,
                    entry_high=61000.0,
                    entry_ref=60500.0,
                    initial_stop=58000.0,
                    sl_distance_pct=4.13,
                    atr14_pct=1.2,
                    suggested_leverage=10.0,
                    est_liq_price=54000.0,
                    equity_snapshot_usdt=10000.0,
                    risk_pct_applied=1.0,
                    macro_size_mult=1.0,
                    funding_size_mult=1.0,
                    risk_usdt=100.0,
                    full_notional_usdt=2000.0,
                    full_qty=2000.0 / 60500.0,
                    leg1_notional_usdt=1000.0,
                    leg1_qty=1000.0 / 60500.0,
                    leg1_margin_usdt=100.0,
                    pyramid_legs=(
                        PyramidLeg(leg_num=1, allocation_pct=50, price=60500.0, qty=1000.0 / 60500.0, notional_usdt=1000.0, margin_usdt=100.0),
                        PyramidLeg(leg_num=2, allocation_pct=30, price=62500.0, qty=600.0 / 62500.0, notional_usdt=600.0, margin_usdt=60.0),
                    ),
                    warnings=(),
                    gate_summary="test fixture",
                    source_label="test",
                    signal_tp_ref=65000.0,
                    created_at_utc=now,
                    expires_at_utc=now + timedelta(days=1),
                )

                # 2. record_manual_card rollback
                db._append_event_on_connection = fail_immediately
                with self.assertRaises(RuntimeError):
                    db.record_manual_card(card, signal_id, "card text")
                db._append_event_on_connection = original_append
                self.assertIsNone(db.get_manual_card("rollback-card"))

                # 3. record_intel_item rollback
                db._append_event_on_connection = fail_immediately
                with self.assertRaises(RuntimeError):
                    db.record_intel_item(
                        source_type="X",
                        source_chat_id="rb-intel-chat",
                        source_message_id="rb-intel-1",
                        source_url="https://x.com/a/status/1",
                        ticker="BTCUSDT",
                        bias="BULLISH",
                        key_levels=["60000"],
                        timeframe="4H",
                        summary="Summary",
                        parser_backend="test",
                        raw_excerpt="raw",
                        created_at_utc=now,
                        expires_at_utc=now + timedelta(hours=12),
                    )
                db._append_event_on_connection = original_append
                self.assertEqual(db.list_active_intel(now), [])

                # 4. record_brief INSERT and UPDATE rollback
                db._append_event_on_connection = fail_immediately
                with self.assertRaises(RuntimeError):
                    db.record_brief(
                        brief_date_ict="2026-12-20",
                        scheduled_for_utc=now,
                        sent_at_utc=None,
                        status="DRY_RUN",
                        market_snapshot={},
                        engine_snapshot={},
                        included_signal_ids=[],
                        included_intel_ids=[],
                        rendered_text="fail insert",
                    )
                db._append_event_on_connection = original_append
                self.assertIsNone(db.get_latest_brief())

                db.record_brief(
                    brief_date_ict="2026-12-20",
                    scheduled_for_utc=now,
                    sent_at_utc=None,
                    status="DRY_RUN",
                    market_snapshot={},
                    engine_snapshot={},
                    included_signal_ids=[],
                    included_intel_ids=[],
                    rendered_text="ok dry run",
                )
                db._append_event_on_connection = fail_immediately
                with self.assertRaises(RuntimeError):
                    db.record_brief(
                        brief_date_ict="2026-12-20",
                        scheduled_for_utc=now,
                        sent_at_utc=now,
                        status="SENT",
                        market_snapshot={},
                        engine_snapshot={},
                        included_signal_ids=[],
                        included_intel_ids=[],
                        rendered_text="fail update",
                    )
                db._append_event_on_connection = original_append
                self.assertFalse(db.has_sent_brief("2026-12-20"))

                # 5. approve_card_to_paper rollback
                db.record_manual_card(card, signal_id, "card text")
                db._append_event_on_connection = fail_immediately
                with self.assertRaisesRegex(RuntimeError, "simulated ledger write failure"):
                    db.approve_card_to_paper(
                        card.card_id,
                        fill_price=60500.0,
                        opened_at_utc=now + timedelta(minutes=1),
                    )
                db._append_event_on_connection = original_append
                self.assertEqual(db.list_open_paper_positions(), [])
                self.assertEqual(
                    db.conn.execute(
                        "SELECT COUNT(*) FROM advisor_events WHERE aggregate_type='paper_position'"
                    ).fetchone()[0],
                    0,
                )

                # Open valid position and test rollback of pyramid, trail, funding, close
                pos = db.approve_card_to_paper(
                    card.card_id,
                    fill_price=60500.0,
                    opened_at_utc=now + timedelta(minutes=1),
                )
                pid = pos["position_id"]

                db._append_event_on_connection = fail_immediately
                with self.assertRaises(RuntimeError):
                    db.add_pyramid_leg(pid, fill_price=62500.0, expected_leg=2)
                db._append_event_on_connection = original_append
                after_leg_fail = db.get_paper_position(pid)
                assert after_leg_fail is not None
                self.assertEqual(after_leg_fail["legs_filled"], 1)

                db._append_event_on_connection = fail_immediately
                with self.assertRaises(RuntimeError):
                    db.update_paper_position_trail(
                        pid, extreme_price=63000.0, trail_stop=61000.0, last_trail_bar_ms=1797163200000
                    )
                db._append_event_on_connection = original_append
                after_trail_fail = db.get_paper_position(pid)
                assert after_trail_fail is not None
                self.assertAlmostEqual(after_trail_fail["trail_stop"], 58000.0)
                self.assertIsNone(after_trail_fail["last_trail_bar_ms"])

                db._append_event_on_connection = fail_immediately
                with self.assertRaises(RuntimeError):
                    db.apply_paper_position_funding(
                        pid,
                        funding_delta_usdt=-2.5,
                        last_funding_ms=1797163200000,
                        expected_last_funding_ms=None,
                    )
                db._append_event_on_connection = original_append
                after_fund_fail = db.get_paper_position(pid)
                assert after_fund_fail is not None
                self.assertAlmostEqual(after_fund_fail["funding_paid_usdt"], 0.0)
                self.assertIsNone(after_fund_fail["last_funding_ms"])

                db._append_event_on_connection = fail_immediately
                with self.assertRaises(RuntimeError):
                    db.close_paper_position(pid, exit_price=62000.0, closed_at_utc=now + timedelta(hours=1))
                db._append_event_on_connection = original_append
                after_close_fail = db.get_paper_position(pid)
                assert after_close_fail is not None
                self.assertEqual(after_close_fail["status"], "OPEN")
                self.assertEqual(
                    len(db.list_aggregate_events("paper_position", pid)),
                    1,
                )
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
