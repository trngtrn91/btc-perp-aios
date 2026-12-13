from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from advisor.config import AdvisorConfig
from advisor.ingestors.telegram_bot import (
    DropBoxBotService,
    build_approve_keyboard,
    build_position_keyboard,
)
from advisor.ingestors.telethon_listener import TelethonSignalProcessor
from advisor.models import CoreStateSnapshot, ManualExecutionCard, ParsedSignal, PyramidLeg, SymbolMarketSnapshot
from advisor.open_book_watcher import OpenBookWatcher
from advisor.storage import AdvisorDB, ReadOnlyCoreReader


class _CockpitBotClient:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, dict[str, Any] | None]] = []
        self.callbacks: list[tuple[str, str | None, bool]] = []
        self.edits: list[tuple[str, str, dict[str, Any] | None]] = []

    def send_message(
        self, chat_id: str, text: str, *, reply_markup: dict[str, Any] | None = None
    ) -> str:
        self.sent.append((str(chat_id), text, reply_markup))
        return f"msg-{len(self.sent)}"

    def dispatch_dm(
        self, chat_id: str, text: str, *, reply_markup: dict[str, Any] | None = None
    ) -> str:
        return self.send_message(chat_id, text, reply_markup=reply_markup)

    def answer_callback_query(
        self, callback_query_id: str, *, text: str | None = None, show_alert: bool = False
    ) -> None:
        self.callbacks.append((callback_query_id, text, show_alert))

    def edit_message_reply_markup(
        self, chat_id: str, message_id: str | int, *, reply_markup: dict[str, Any] | None = None
    ) -> None:
        self.edits.append((str(chat_id), str(message_id), reply_markup))


class _FakeMarketProvider:
    def __init__(self, marks: dict[str, float] | None = None) -> None:
        self.marks = dict(marks if marks is not None else {"BTCUSDT": 95000.0})

    def get_live_mark_price(self, symbol: str) -> float | None:
        return self.marks.get(symbol.upper())

    def get_symbol_context(self, symbol: str, *, now_utc: datetime | None = None) -> SymbolMarketSnapshot:
        _ = now_utc
        px = self.marks.get(symbol.upper(), 95000.0)
        return SymbolMarketSnapshot(
            symbol=symbol.upper(),
            live_price=px,
            change_24h_pct=1.2,
            ema50_4h=px * 0.98,
            ema150_4h=px * 0.95,
            trend_4h="BULL",
            atr14_4h_pct=2.0,
            ema20_1h=px * 0.99,
            ema50_1h=px * 0.98,
            rsi14_1h=55.0,
            trend_1h="BULL",
            funding_rate_8h=0.0001,
            fr_z=0.2,
            oi_change_24h_pct=1.0,
            as_of_utc="2026-12-05T12:00:00Z",
        )

    def get_macro_evaluation(self, *, now_utc: datetime | None = None, sentinel_override: Any = None) -> dict[str, Any]:
        _ = (now_utc, sentinel_override)
        return {"regime": "ALLOW", "size_multiplier": 1.0, "rationale": "Clear", "next_event": None}

    def calendar_coverage_days(self, now_utc: datetime | None = None) -> tuple[float, str]:
        _ = now_utc
        return 120.0, "2027-06-18"


class _FakeCoreReader:
    def load_snapshot(self, **_kwargs: Any) -> CoreStateSnapshot:
        return CoreStateSnapshot(
            source="sqlite_ro",
            strategy_version="v3.5-cta-core-h1",
            mode="PAPER",
            equity_usdt=10000.0,
            open_positions=(),
            week_counts={},
            cb_locked=False,
            cb_reason=None,
            last_scan_utc="2026-12-05T12:00:00Z",
            macro_regime="ALLOW",
        )


def _cfg(root: Path) -> AdvisorConfig:
    return AdvisorConfig(
        repo_root=root,
        advisor_db_path=root / "advisor.sqlite",
        state_db_path=root / "state.sqlite",
        core_data_dir=root,
        calendar_path=root / "cal.json",
        bot_token="123:tok",
        allowed_user_id="123456",
        gemini_api_key="",
        llm_model="gemini-3.5-flash-lite",
        llm_daily_cap=60,
        chat_hourly_cap=10,
        telethon_api_id=None,
        telethon_api_hash="",
        telethon_session_path=root / "sess",
        watch_chat_ids=("@Alpha",),
        brief_time_ict="19:15",
    )


def _seed_card(db: AdvisorDB, card_id: str = "card-btcusdt-abc123", symbol: str = "BTCUSDT", now: datetime | None = None) -> None:
    ts = now or datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    sig = ParsedSignal(
        is_trade_signal=True,
        raw_ticker=symbol,
        symbol=symbol,
        direction="LONG",
        entry_low=95000.0,
        entry_high=95000.0,
        stop_loss=92500.0,
        take_profit=102000.0,
        leverage=10.0,
        confidence=0.95,
    )
    sig_id, _ = db.record_signal(
        source_type="TELETHON",
        source_chat_id="-1001",
        source_chat_name="Alpha Group",
        source_message_id=f"m-{card_id}",
        raw_text=f"{symbol} LONG",
        parsed_signal=sig,
        grade="PASS",
        reject_reasons=[],
        market_snapshot={"live_price": 95000.0},
        created_at_utc=ts,
        expires_at_utc=ts + timedelta(hours=24),
    )
    card = ManualExecutionCard(
        card_id=card_id,
        symbol=symbol,
        tier="CORE",
        direction="LONG",
        entry_low=95000.0,
        entry_high=95000.0,
        entry_ref=95000.0,
        initial_stop=92500.0,
        sl_distance_pct=2.63,
        atr14_pct=1.8,
        suggested_leverage=10.0,
        est_liq_price=85880.0,
        equity_snapshot_usdt=10000.0,
        risk_pct_applied=1.0,
        macro_size_mult=1.0,
        funding_size_mult=1.0,
        risk_usdt=100.0,
        full_notional_usdt=2000.0,
        full_qty=0.02105,
        leg1_notional_usdt=1000.0,
        leg1_qty=0.01052,
        leg1_margin_usdt=100.0,
        pyramid_legs=(
            PyramidLeg(1, 50, 95000.0, 0.01052, 1000.0, 100.0),
            PyramidLeg(2, 30, 97000.0, 0.00618, 600.0, 60.0),
            PyramidLeg(3, 20, 99000.0, 0.00404, 400.0, 40.0),
        ),
        warnings=(),
        gate_summary="OK",
        source_label="Alpha Group",
        signal_tp_ref=102000.0,
        created_at_utc=ts,
        expires_at_utc=ts + timedelta(hours=24),
    )
    db.record_manual_card(card, sig_id, "card")


class TestAdvisorTelegramCockpit(unittest.TestCase):
    def test_keyboard_callback_data_under_64_bytes(self) -> None:
        kb_appr = build_approve_keyboard("card-1000pepeusdt-0123456789")
        self.assertLessEqual(len(kb_appr["inline_keyboard"][0][0]["callback_data"].encode("utf-8")), 64)
        kb_pos = build_position_keyboard("pos-1000pepeusdt-0123456789", 1)
        for btn in kb_pos["inline_keyboard"][0]:
            self.assertLessEqual(len(btn["callback_data"].encode("utf-8")), 64)

    def test_callback_query_auth_approve_addleg_close_and_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
                _seed_card(db, card_id="card-btcusdt-abc123", now=now)
                bot = _CockpitBotClient()
                mkt = _FakeMarketProvider({"BTCUSDT": 95100.0})
                svc = DropBoxBotService(
                    config=_cfg(root),
                    db=db,
                    bot_client=bot,
                    core_reader=_FakeCoreReader(),
                    market_provider=mkt,
                )

                # Unauthorized callback_query is rejected
                svc.handle_update(
                    {
                        "update_id": 1,
                        "callback_query": {
                            "id": "cb-unauth",
                            "from": {"id": 999999},
                            "message": {"message_id": 10, "chat": {"id": 123456}},
                            "data": "appr:card-btcusdt-abc123",
                        },
                    },
                    now_utc=now,
                )
                self.assertEqual(bot.callbacks[-1], ("cb-unauth", "Unauthorized", True))
                self.assertEqual(db.list_open_paper_positions(), [])

                # Fail closed if live mark unavailable
                mkt.marks.clear()
                svc.handle_update(
                    {
                        "update_id": 2,
                        "callback_query": {
                            "id": "cb-nomark",
                            "from": {"id": 123456},
                            "message": {"message_id": 10, "chat": {"id": 123456}},
                            "data": "appr:card-btcusdt-abc123",
                        },
                    },
                    now_utc=now,
                )
                self.assertIn("unavailable", (bot.callbacks[-1][1] or "").lower())
                self.assertEqual(db.list_open_paper_positions(), [])

                # Valid approve opens position, sends OPENED with keyboard, clears Approve button
                mkt.marks["BTCUSDT"] = 95100.0
                svc.handle_update(
                    {
                        "update_id": 3,
                        "callback_query": {
                            "id": "cb-appr-1",
                            "from": {"id": 123456},
                            "message": {"message_id": 10, "chat": {"id": 123456}},
                            "data": "appr:card-btcusdt-abc123",
                        },
                    },
                    now_utc=now,
                )
                open_list = db.list_open_paper_positions()
                self.assertEqual(len(open_list), 1)
                pid = str(open_list[0]["position_id"])
                self.assertIn("🟢 OPENED · [ADVISOR]", bot.sent[-1][1])
                self.assertIsNotNone(bot.sent[-1][2])
                self.assertEqual(bot.edits[-1], ("123456", "10", {"inline_keyboard": []}))

                # Double-tap approve fails gracefully and clears button
                svc.handle_update(
                    {
                        "update_id": 4,
                        "callback_query": {
                            "id": "cb-appr-2",
                            "from": {"id": 123456},
                            "message": {"message_id": 10, "chat": {"id": 123456}},
                            "data": "appr:card-btcusdt-abc123",
                        },
                    },
                    now_utc=now + timedelta(seconds=2),
                )
                self.assertEqual(len(db.list_open_paper_positions()), 1)

                # Add Leg 2 via callback
                mkt.marks["BTCUSDT"] = 97200.0
                svc.handle_update(
                    {
                        "update_id": 5,
                        "callback_query": {
                            "id": "cb-leg-2",
                            "from": {"id": 123456},
                            "message": {"message_id": 11, "chat": {"id": 123456}},
                            "data": f"leg:{pid}:2",
                        },
                    },
                    now_utc=now + timedelta(minutes=5),
                )
                self.assertEqual(db.list_open_paper_positions()[0]["legs_filled"], 2)
                self.assertIn("Leg 2/3", bot.callbacks[-1][1] or "")

                # Stale Leg 2 double-tap rejected cleanly
                svc.handle_update(
                    {
                        "update_id": 6,
                        "callback_query": {
                            "id": "cb-leg-2-dup",
                            "from": {"id": 123456},
                            "message": {"message_id": 11, "chat": {"id": 123456}},
                            "data": f"leg:{pid}:2",
                        },
                    },
                    now_utc=now + timedelta(minutes=5, seconds=5),
                )
                self.assertEqual(db.list_open_paper_positions()[0]["legs_filled"], 2)

                # Close @ Mark via callback
                mkt.marks["BTCUSDT"] = 98000.0
                svc.handle_update(
                    {
                        "update_id": 7,
                        "callback_query": {
                            "id": "cb-cls",
                            "from": {"id": 123456},
                            "message": {"message_id": 11, "chat": {"id": 123456}},
                            "data": f"cls:{pid}",
                        },
                    },
                    now_utc=now + timedelta(minutes=10),
                )
                self.assertEqual(db.list_open_paper_positions(), [])
                closed = db.list_closed_paper_positions(limit=5)[0]
                self.assertEqual(closed["exit_reason"], "MANUAL_TG")
                self.assertAlmostEqual(closed["exit_price"], 98000.0)
            finally:
                db.close()

    def test_text_commands_positions_addleg_close_stats_and_telethon_button(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
                bot = _CockpitBotClient()
                mkt = _FakeMarketProvider({"BTCUSDT": 95000.0})

                # Telethon PASS attaches inline ✅ Approve button
                proc = TelethonSignalProcessor(
                    config=_cfg(root),
                    db=db,
                    bot_notifier=bot,
                    core_reader=_FakeCoreReader(),
                    market_provider=mkt,
                )
                res = proc.process_message(
                    chat_id="-1001",
                    chat_name="Alpha Group",
                    message_id="tg-99",
                    text="BTCUSDT LONG EP: 95000 SL: 92500 TP: 102000",
                    now_utc=now,
                )
                self.assertEqual(res["grade"], "PASS")
                self.assertIsNotNone(bot.sent[-1][2])
                btn_data = bot.sent[-1][2]["inline_keyboard"][0][0]["callback_data"]
                self.assertTrue(btn_data.startswith("appr:"))
                card_id = btn_data.split(":", 1)[1]
                db.approve_card_to_paper(card_id, fill_price=95000.0, opened_at_utc=now)

                svc = DropBoxBotService(
                    config=_cfg(root),
                    db=db,
                    bot_client=bot,
                    core_reader=_FakeCoreReader(),
                    market_provider=mkt,
                )
                # /positions renders open position + keyboard
                svc.handle_update(
                    {
                        "update_id": 10,
                        "message": {"message_id": 50, "chat": {"id": 123456}, "from": {"id": 123456}, "text": "/positions"},
                    },
                    now_utc=now + timedelta(minutes=1),
                )
                self.assertIn("📘 OPEN POSITIONS", bot.sent[-2][1])
                self.assertIn("BTCUSDT", bot.sent[-1][1])
                self.assertIsNotNone(bot.sent[-1][2])

                # /addleg BTC
                mkt.marks["BTCUSDT"] = 97000.0
                svc.handle_update(
                    {
                        "update_id": 11,
                        "message": {"message_id": 51, "chat": {"id": 123456}, "from": {"id": 123456}, "text": "/addleg BTC"},
                    },
                    now_utc=now + timedelta(minutes=2),
                )
                self.assertEqual(db.list_open_paper_positions()[0]["legs_filled"], 2)

                # /close BTC
                mkt.marks["BTCUSDT"] = 98500.0
                svc.handle_update(
                    {
                        "update_id": 12,
                        "message": {"message_id": 52, "chat": {"id": 123456}, "from": {"id": 123456}, "text": "/close BTC"},
                    },
                    now_utc=now + timedelta(minutes=3),
                )
                self.assertEqual(db.list_open_paper_positions(), [])

                # /stats
                svc.handle_update(
                    {
                        "update_id": 13,
                        "message": {"message_id": 53, "chat": {"id": 123456}, "from": {"id": 123456}, "text": "/stats"},
                    },
                    now_utc=now + timedelta(minutes=4),
                )
                self.assertIn("📊 ADVISOR STATS", bot.sent[-1][1])
                self.assertNotIn("|", bot.sent[-1][1])

                # /closed is NOT parsed as /close with ticker "d"
                svc.handle_update(
                    {
                        "update_id": 14,
                        "message": {"message_id": 54, "chat": {"id": 123456}, "from": {"id": 123456}, "text": "/closed"},
                    },
                    now_utc=now + timedelta(minutes=4, seconds=30),
                )
                self.assertNotIn("DUSDT", bot.sent[-1][1])

                # Concurrent close/addleg race in /close & /addleg catches ValueError cleanly
                _seed_card(db, card_id="card-race", symbol="XRPUSDT", now=now + timedelta(minutes=5))
                pos_race = db.approve_card_to_paper("card-race", fill_price=95000.0, opened_at_utc=now + timedelta(minutes=5))
                mkt.marks["XRPUSDT"] = 95500.0
                from unittest.mock import patch

                with patch.object(db, "close_paper_position", side_effect=ValueError("already closed")):
                    svc.handle_update(
                        {
                            "update_id": 15,
                            "message": {"message_id": 55, "chat": {"id": 123456}, "from": {"id": 123456}, "text": "/close XRP"},
                        },
                        now_utc=now + timedelta(minutes=5, seconds=5),
                    )
                    self.assertIn("CLOSE SKIPPED", bot.sent[-1][1])
                with patch.object(db, "add_pyramid_leg", side_effect=ValueError("already filled")):
                    svc.handle_update(
                        {
                            "update_id": 16,
                            "message": {"message_id": 56, "chat": {"id": 123456}, "from": {"id": 123456}, "text": "/addleg XRP"},
                        },
                        now_utc=now + timedelta(minutes=5, seconds=6),
                    )
                    self.assertIn("ADD LEG SKIPPED", bot.sent[-1][1])
                db.close_paper_position(str(pos_race["position_id"]), exit_price=95500.0, closed_at_utc=now + timedelta(minutes=5, seconds=7))

                # OpenBookWatcher attaches keyboard on ADVISOR OPENED
                _seed_card(db, card_id="card-watch-btn", symbol="ETHUSDT", now=now + timedelta(minutes=5))
                db.approve_card_to_paper("card-watch-btn", fill_price=95000.0, opened_at_utc=now + timedelta(minutes=5))
                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(root / "state.sqlite"),
                    bot_client=bot,
                    allowed_user_id="123456",
                )
                watcher.poll_once(now_utc=now + timedelta(minutes=6))
                # Approve another after init + grace window
                _seed_card(db, card_id="card-watch-btn2", symbol="SOLUSDT", now=now + timedelta(minutes=7))
                db.approve_card_to_paper("card-watch-btn2", fill_price=95000.0, opened_at_utc=now + timedelta(minutes=7))
                watcher.poll_once(now_utc=now + timedelta(minutes=9))
                self.assertIn("🟢 OPENED · [ADVISOR]", bot.sent[-1][1])
                self.assertIsNotNone(bot.sent[-1][2])
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
