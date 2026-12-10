from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from advisor.config import AdvisorConfig
from advisor.ingestors.telegram_bot import DropBoxBotService
from advisor.ingestors.telethon_listener import TelethonSignalProcessor
from advisor.models import CoreStateSnapshot, SymbolMarketSnapshot
from advisor.open_book_watcher import OpenBookWatcher
from advisor.position_monitor import AdvisorPositionMonitor
from advisor.storage import AdvisorDB, ReadOnlyCoreReader


class _FakeBotClient:
    def __init__(self, *, fail_on_substring: str | None = None) -> None:
        self.sent: list[tuple[str, str]] = []
        self.fail_on_substring = fail_on_substring
        self.fail_once = False

    def send_message(self, chat_id: str, text: str) -> str:
        if self.fail_on_substring and self.fail_on_substring in text and not self.fail_once:
            self.fail_once = True
            raise RuntimeError("Simulated Telegram send failure")
        self.sent.append((str(chat_id), text))
        return f"msg-{len(self.sent)}"

    def dispatch_dm(self, chat_id: str, text: str) -> str:
        return self.send_message(chat_id, text)


class _FakeContextProvider:
    def __init__(self, *, live_price: float = 61000.0) -> None:
        self.live_price = live_price

    def get_symbol_context(self, symbol: str, **kwargs: object) -> SymbolMarketSnapshot:
        return SymbolMarketSnapshot(
            symbol=symbol,
            live_price=self.live_price,
            change_24h_pct=1.8,
            ema50_4h=60500.0 if symbol == "BTCUSDT" else 105.0,
            ema150_4h=59000.0 if symbol == "BTCUSDT" else 95.0,
            trend_4h="BULL",
            atr14_4h_pct=1.5,
            ema20_1h=self.live_price * 1.001,
            ema50_1h=self.live_price * 0.995,
            rsi14_1h=56.0,
            trend_1h="BULL",
            funding_rate_8h=0.0001,
            fr_z=0.2,
            oi_change_24h_pct=2.0,
            as_of_utc="2026-12-04T12:00:00+00:00",
        )

    def get_macro_evaluation(self, **kwargs: object) -> dict[str, object]:
        return {"regime": "ALLOW", "size_multiplier": 1.0, "rationale": "OK", "next_event": None}


class _FakeCoreReader:
    def __init__(self, state_path: Path) -> None:
        self._ro = ReadOnlyCoreReader(state_path)

    def load_snapshot(self) -> CoreStateSnapshot:
        return CoreStateSnapshot(
            source="sqlite_ro",
            strategy_version="v3.2-cta-core",
            mode="PAPER",
            equity_usdt=10000.0,
            open_positions=(),
            week_counts={},
            cb_locked=False,
            cb_reason=None,
            last_scan_utc="2026-12-04T12:00:00+00:00",
            macro_regime="ALLOW",
        )


class _FakeLLM:
    def extract_json(self, system_prompt: str, user_content: str, *, max_chars: int = 8000) -> dict[str, object]:
        if "signal parser" in system_prompt:
            if "SOL" in user_content:
                return {
                    "is_trade_signal": True,
                    "ticker": "SOLUSDT",
                    "direction": "LONG",
                    "entry_low": 200.0,
                    "entry_high": 200.0,
                    "stop_loss": 190.0,
                    "take_profit": 230.0,
                    "leverage": 10.0,
                    "confidence": 0.95,
                    "notes": "SOL setup",
                }
            return {
                "is_trade_signal": True,
                "ticker": "BTCUSDT",
                "direction": "LONG",
                "entry_low": 61000.0,
                "entry_high": 61000.0,
                "stop_loss": 59500.0,
                "take_profit": 64500.0,
                "leverage": 10.0,
                "confidence": 0.95,
                "notes": "BTC setup",
            }
        return {
            "ticker": "BTCUSDT",
            "bias": "BULLISH",
            "key_levels": ["60500", "64500"],
            "timeframe": "4H",
            "summary": "BTCUSDT LONG entry 61000 sl 59500 tp 64500 10x.",
            "ttl_hours": 24,
        }

    def extract_json_from_youtube_url(self, youtube_url: str, system_prompt: str) -> dict[str, object]:
        return {
            "ticker": "SOLUSDT",
            "bias": "BULLISH",
            "key_levels": ["200", "190", "230"],
            "timeframe": "4H",
            "summary": "SOLUSDT LONG entry 200 sl 190 tp 230 10x.",
            "ttl_hours": 48,
        }


def _make_cfg(root: Path) -> AdvisorConfig:
    return AdvisorConfig(
        repo_root=root,
        advisor_db_path=root / "advisor.sqlite",
        state_db_path=root / "state.sqlite",
        core_data_dir=root,
        calendar_path=root / "macro_calendar.json",
        bot_token="fake-token",
        allowed_user_id="123456",
        gemini_api_key="fake-key",
        llm_model="gemini-3.5-flash-lite",
        llm_daily_cap=60,
        chat_hourly_cap=10,
        telethon_api_id=12345,
        telethon_api_hash="hash",
        telethon_session_path=root / "sess",
        watch_chat_ids=("-100111",),
        brief_time_ict="19:15",
        open_book_poll_sec=15,
    )


class TestAdvisorAutoBook(unittest.TestCase):
    def test_grade_and_plain_text_auto_book_and_suppress_duplicate_watcher(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot = _FakeBotClient()
                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(root / "state.sqlite"),
                    bot_client=bot,
                    allowed_user_id="123456",
                )
                watcher.poll_once()

                svc = DropBoxBotService(
                    config=_make_cfg(root),
                    db=db,
                    bot_client=bot,
                    core_reader=_FakeCoreReader(root / "state.sqlite"),
                    market_provider=_FakeContextProvider(live_price=61100.0),
                    llm_client=_FakeLLM(),
                )
                now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)

                # 1) /grade PASS -> card delivered + auto-opened at live market price + confirmation DM
                svc.handle_update(
                    {
                        "update_id": 1,
                        "message": {
                            "message_id": 10,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "/grade BTCUSDT LONG entry 61000 sl 59500 tp 64500 lev 10x",
                        },
                    },
                    now_utc=now,
                )
                self.assertEqual(len(bot.sent), 2)
                self.assertIn("✅ PASS · MANUAL EXECUTION CARD", bot.sent[0][1])
                self.assertIn("🟢 OPENED · [ADVISOR]", bot.sent[1][1])
                self.assertIn("• Pool Free Margin:", bot.sent[1][1])
                open_pos = db.list_open_paper_positions()
                self.assertEqual(len(open_pos), 1)
                self.assertEqual(open_pos[0]["symbol"], "BTCUSDT")
                self.assertAlmostEqual(open_pos[0]["entry_price"], 61100.0)
                cards = db.list_active_cards(now)
                self.assertEqual(cards[0]["delivered_to_telegram"], 1)

                # Watcher poll must NOT re-emit OPENED for already-notified position
                self.assertEqual(watcher.poll_once(now_utc=now), [])
                self.assertEqual(len(bot.sent), 2)

                # 2) Duplicate BTCUSDT setup via plain text -> REJECT DUPLICATE_OPEN_POSITION by combined G7
                svc.handle_update(
                    {
                        "update_id": 2,
                        "message": {
                            "message_id": 11,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "BTCUSDT LONG entry 61050 sl 59500 tp 64500 lev 10x",
                        },
                    },
                    now_utc=now,
                )
                self.assertEqual(len(bot.sent), 3)
                self.assertIn("DUPLICATE_OPEN_POSITION", bot.sent[2][1])
                self.assertEqual(len(db.list_open_paper_positions()), 1)

                # 3) Plain-text SOLUSDT PASS -> auto-opened + confirmation DM + no duplicate watcher alert
                svc_sol = DropBoxBotService(
                    config=_make_cfg(root),
                    db=db,
                    bot_client=bot,
                    core_reader=_FakeCoreReader(root / "state.sqlite"),
                    market_provider=_FakeContextProvider(live_price=200.0),
                    llm_client=_FakeLLM(),
                )
                svc_sol.handle_update(
                    {
                        "update_id": 3,
                        "message": {
                            "message_id": 12,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "SOLUSDT LONG entry 200 sl 190 tp 230 lev 10x",
                        },
                    },
                    now_utc=now,
                )
                self.assertEqual(len(bot.sent), 5)
                self.assertIn("✅ PASS · MANUAL EXECUTION CARD", bot.sent[3][1])
                self.assertIn("🟢 OPENED · [ADVISOR]", bot.sent[4][1])
                self.assertEqual(len(db.list_open_paper_positions()), 2)
                self.assertEqual(watcher.poll_once(now_utc=now), [])
            finally:
                db.close()

    def test_x_and_youtube_url_auto_grade_books_leg1_and_telethon_stays_manual(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot = _FakeBotClient()
                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(root / "state.sqlite"),
                    bot_client=bot,
                    allowed_user_id="123456",
                )
                watcher.poll_once()

                svc_x = DropBoxBotService(
                    config=_make_cfg(root),
                    db=db,
                    bot_client=bot,
                    core_reader=_FakeCoreReader(root / "state.sqlite"),
                    market_provider=_FakeContextProvider(live_price=61000.0),
                    llm_client=_FakeLLM(),
                    http_get_text=lambda url: '{"html": "<blockquote>BTCUSDT LONG entry 61000 sl 59500 tp 64500 10x</blockquote>"}',
                )
                now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
                svc_x.handle_update(
                    {
                        "update_id": 10,
                        "message": {
                            "message_id": 100,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "https://x.com/desk/status/100",
                        },
                    },
                    now_utc=now,
                )
                # INTEL SAVED + Manual Card + 🟢 OPENED · [ADVISOR]
                self.assertEqual(len(bot.sent), 3)
                self.assertIn("INTEL SAVED", bot.sent[0][1])
                self.assertIn("✅ PASS · MANUAL EXECUTION CARD", bot.sent[1][1])
                self.assertIn("🟢 OPENED · [ADVISOR]", bot.sent[2][1])
                self.assertEqual(len(db.list_open_paper_positions()), 1)
                self.assertEqual(watcher.poll_once(now_utc=now), [])

                # YouTube URL auto-grade PASS for SOLUSDT
                svc_yt = DropBoxBotService(
                    config=_make_cfg(root),
                    db=db,
                    bot_client=bot,
                    core_reader=_FakeCoreReader(root / "state.sqlite"),
                    market_provider=_FakeContextProvider(live_price=200.0),
                    llm_client=_FakeLLM(),
                    transcript_fetcher=lambda vid: "SOLUSDT LONG entry 200 sl 190 tp 230 10x",
                )
                svc_yt.handle_update(
                    {
                        "update_id": 11,
                        "message": {
                            "message_id": 101,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "https://youtu.be/dQw4w9WgXcQ",
                        },
                    },
                    now_utc=now,
                )
                self.assertEqual(len(bot.sent), 6)
                self.assertIn("🟢 OPENED · [ADVISOR]", bot.sent[5][1])
                self.assertEqual(len(db.list_open_paper_positions()), 2)
                self.assertEqual(watcher.poll_once(now_utc=now), [])

                # Passive Telethon group PASS -> card DM only, NOT auto-booked
                # (Use a fresh symbol XRPUSDT after closing one slot so slot cap isn't hit)
                open_pos = db.list_open_paper_positions()
                db.close_paper_position(open_pos[0]["position_id"], exit_price=205.0, closed_at_utc=now)
                watcher.poll_once(now_utc=now)

                class _XrpLLM:
                    def extract_json(self, system_prompt: str, user_content: str, *, max_chars: int = 2000) -> dict[str, object]:
                        return {
                            "is_trade_signal": True,
                            "ticker": "XRPUSDT",
                            "direction": "LONG",
                            "entry_low": 2.0,
                            "entry_high": 2.0,
                            "stop_loss": 1.9,
                            "take_profit": 2.3,
                            "leverage": 10.0,
                            "confidence": 0.94,
                        }

                proc = TelethonSignalProcessor(
                    config=_make_cfg(root),
                    db=db,
                    bot_notifier=bot,
                    core_reader=_FakeCoreReader(root / "state.sqlite"),
                    market_provider=_FakeContextProvider(live_price=2.0),
                    llm_client=_XrpLLM(),
                )
                res = proc.process_message(
                    chat_id="-100111",
                    chat_name="Alpha Desk",
                    message_id="900",
                    text="XRPUSDT LONG entry 2.0 sl 1.9 tp 2.3 10x",
                    now_utc=now,
                )
                self.assertEqual(res["grade"], "PASS")
                # Still only 1 open Advisor position (XRPUSDT was NOT auto-booked)
                self.assertEqual(len(db.list_open_paper_positions()), 1)
                self.assertNotEqual(db.list_open_paper_positions()[0]["symbol"], "XRPUSDT")
            finally:
                db.close()

    def test_auto_book_fails_safely_on_stop_breach_and_retries_on_dm_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)

                # Case A: Simulated stop breach during fill -> card sent + AUTO-BOOK SKIPPED
                bot_a = _FakeBotClient()
                svc_a = DropBoxBotService(
                    config=_make_cfg(root),
                    db=db,
                    bot_client=bot_a,
                    core_reader=_FakeCoreReader(root / "state.sqlite"),
                    market_provider=_FakeContextProvider(live_price=61000.0),
                    llm_client=_FakeLLM(),
                )
                original_approve = db.approve_card_to_paper

                def _fail_stop(*args: object, **kwargs: object) -> dict[str, object]:
                    raise ValueError("Fill price 58000 already breached initial stop 58200")

                db.approve_card_to_paper = _fail_stop  # type: ignore[method-assign]
                svc_a.handle_update(
                    {
                        "update_id": 1,
                        "message": {
                            "message_id": 200,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "/grade BTCUSDT LONG entry 61000 sl 59500 10x",
                        },
                    },
                    now_utc=now,
                )
                db.approve_card_to_paper = original_approve  # type: ignore[method-assign]
                self.assertEqual(len(bot_a.sent), 2)
                self.assertIn("✅ PASS · MANUAL EXECUTION CARD", bot_a.sent[0][1])
                self.assertIn("AUTO-BOOK SKIPPED | BTCUSDT", bot_a.sent[1][1])
                self.assertEqual(db.list_open_paper_positions(), [])

                # Case B: Confirmation DM send failure -> position remains open, watcher sends on next poll
                bot_b = _FakeBotClient(fail_on_substring="🟢 OPENED")
                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(root / "state.sqlite"),
                    bot_client=bot_b,
                    allowed_user_id="123456",
                )
                watcher.poll_once(now_utc=now)

                svc_b = DropBoxBotService(
                    config=_make_cfg(root),
                    db=db,
                    bot_client=bot_b,
                    core_reader=_FakeCoreReader(root / "state.sqlite"),
                    market_provider=_FakeContextProvider(live_price=61000.0),
                    llm_client=_FakeLLM(),
                )
                svc_b.handle_update(
                    {
                        "update_id": 2,
                        "message": {
                            "message_id": 201,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "/grade BTCUSDT LONG entry 61000 sl 59500 10x",
                        },
                    },
                    now_utc=now,
                )
                # Card sent, confirmation DM failed once -> position IS open, watcher retries & sends
                self.assertEqual(len(db.list_open_paper_positions()), 1)
                self.assertEqual(len(bot_b.sent), 1)
                self.assertIn("✅ PASS · MANUAL EXECUTION CARD", bot_b.sent[0][1])

                events = watcher.poll_once(now_utc=now + timedelta(seconds=31))
                self.assertEqual(len(events), 1)
                self.assertEqual(len(bot_b.sent), 2)
                self.assertIn("🟢 OPENED · [ADVISOR]", bot_b.sent[1][1])

                # Case C: Missing live price fails closed (does not book at stale card entry_ref)
                bot_c = _FakeBotClient()
                svc_c = DropBoxBotService(
                    config=_make_cfg(root),
                    db=db,
                    bot_client=bot_c,
                    core_reader=_FakeCoreReader(root / "state.sqlite"),
                    market_provider=_FakeContextProvider(live_price=200.0),
                    llm_client=_FakeLLM(),
                )
                _, card_c, _ = svc_c._grade_and_format(
                    "/grade SOLUSDT LONG entry 200 sl 190 10x",
                    "202",
                    "123456",
                    now + timedelta(minutes=1),
                )
                assert card_c is not None
                svc_c._auto_book_and_notify(
                    card=card_c,
                    live_price=None,
                    chat_id="123456",
                    now=now + timedelta(minutes=1),
                )
                self.assertEqual(len(db.list_open_paper_positions()), 1)
                self.assertEqual(len(bot_c.sent), 1)
                self.assertIn("AUTO-BOOK SKIPPED | SOLUSDT", bot_c.sent[0][1])
                self.assertIn("Live mark price unavailable", bot_c.sent[0][1])
            finally:
                db.close()

    def test_needs_sl_interactive_reply_grades_and_auto_opens_and_expires_ttl(self) -> None:
        from unittest.mock import patch
        from advisor.ingestors.telegram_bot import TelegramBotClient
        from advisor.storage import pending_grade_kv_key

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot = _FakeBotClient()
                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(root / "state.sqlite"),
                    bot_client=bot,
                    allowed_user_id="123456",
                )
                watcher.poll_once()

                class _MissingSlLLM:
                    def extract_json(self, system_prompt: str, user_content: str, *, max_chars: int = 8000) -> dict[str, object]:
                        if "signal parser" in system_prompt:
                            if "AAVE" in user_content:
                                return {
                                    "is_trade_signal": True,
                                    "ticker": "AAVEUSDT",
                                    "direction": "LONG",
                                    "entry_low": 100.0,
                                    "entry_high": 100.0,
                                    "stop_loss": 95.0,
                                    "take_profit": 120.0,
                                    "confidence": 0.92,
                                }
                            if "ETH" in user_content:
                                return {
                                    "is_trade_signal": True,
                                    "ticker": "ETHUSDT",
                                    "direction": "LONG",
                                    "entry_low": 61000.0,
                                    "entry_high": 61000.0,
                                    "stop_loss": None,
                                    "take_profit": 65000.0,
                                    "leverage": 10.0,
                                    "confidence": 0.92,
                                }
                            if "SOL" in user_content:
                                return {
                                    "is_trade_signal": True,
                                    "ticker": "SOLUSDT",
                                    "direction": "LONG",
                                    "entry_low": 200.0,
                                    "entry_high": 200.0,
                                    "stop_loss": 190.0,
                                    "take_profit": 230.0,
                                    "leverage": 10.0,
                                    "confidence": 0.94,
                                }
                            if "46880.6" in user_content:
                                return {
                                    "is_trade_signal": True,
                                    "ticker": "BTCUSDT",
                                    "direction": "LONG",
                                    "entry_low": 46880.6,
                                    "entry_high": 46880.6,
                                    "stop_loss": None,
                                    "take_profit": None,
                                    "leverage": 10.0,
                                    "confidence": 0.92,
                                }
                            return {
                                "is_trade_signal": True,
                                "ticker": "BTCUSDT",
                                "direction": "LONG",
                                "entry_low": 61000.0,
                                "entry_high": 61000.0,
                                "stop_loss": None,
                                "take_profit": 65000.0,
                                "leverage": 10.0,
                                "confidence": 0.92,
                            }
                        return {
                            "ticker": "BTCUSDT",
                            "bias": "BULLISH",
                            "key_levels": ["46880.6"],
                            "timeframe": "4H",
                            "summary": "Long BTC @ CMP",
                            "ttl_hours": 24,
                        }

                    def extract_json_with_images(
                        self, system_prompt: str, user_content: str, images: list[object], *, max_chars: int = 8000
                    ) -> dict[str, object]:
                        return {
                            "ticker": "BTCUSDT",
                            "bias": "BULLISH",
                            "key_levels": ["46880.6"],
                            "timeframe": "4H",
                            "summary": "Binance Futures LONG BTC @ 46,880.6",
                            "ttl_hours": 24,
                            "has_legible_price_axis": True,
                            "direction": "LONG",
                            "entry_price": 46880.6,
                            "stop_loss": None,
                            "take_profit": None,
                        }

                svc = DropBoxBotService(
                    config=_make_cfg(root),
                    db=db,
                    bot_client=bot,
                    core_reader=_FakeCoreReader(root / "state.sqlite"),
                    market_provider=_FakeContextProvider(live_price=61000.0),
                    llm_client=_MissingSlLLM(),
                )
                now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)

                # 1) Signal without SL -> saves Intel, stores pending_grade:<chat_id>, replies NEEDS STOP-LOSS
                svc.handle_update(
                    {
                        "update_id": 1,
                        "message": {
                            "message_id": 300,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "BTCUSDT LONG EP: 61000 TP: 65000",
                        },
                    },
                    now_utc=now,
                )
                self.assertEqual(len(bot.sent), 1)
                self.assertIn("INTEL SAVED #", bot.sent[0][1])
                self.assertIn("NEEDS STOP-LOSS | BTCUSDT LONG @ $61,000.00 (TP: $65,000.00)", bot.sent[0][1])
                self.assertIn("Reply with SL: <price> (optional TP: <price>) within 30m", bot.sent[0][1])
                self.assertEqual(len(db.list_open_paper_positions()), 0)
                self.assertIsNotNone(db.get_pending_grade("123456", now_utc=now))

                # 2) New full signal while pending_grade is active does not hijack pending_grade as an SL reply
                svc_sol = DropBoxBotService(
                    config=_make_cfg(root),
                    db=db,
                    bot_client=bot,
                    core_reader=_FakeCoreReader(root / "state.sqlite"),
                    market_provider=_FakeContextProvider(live_price=200.0),
                    llm_client=_MissingSlLLM(),
                )
                svc_sol.handle_update(
                    {
                        "update_id": 2,
                        "message": {
                            "message_id": 301,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "SOLUSDT LONG EP: 200 SL: 190 TP: 230",
                        },
                    },
                    now_utc=now + timedelta(minutes=1),
                )
                self.assertEqual(len(db.list_open_paper_positions()), 1)
                self.assertEqual(db.list_open_paper_positions()[0]["symbol"], "SOLUSDT")
                self.assertIsNotNone(db.get_pending_grade("123456", now_utc=now + timedelta(minutes=1)))

                # 3) Owner replies with SL: 59500 TP: 66000 within 30m -> PASS + auto-open LEG1_50 BTCUSDT
                sent_before = len(bot.sent)
                svc.handle_update(
                    {
                        "update_id": 3,
                        "message": {
                            "message_id": 302,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "SL: 59500 TP: 66000",
                        },
                    },
                    now_utc=now + timedelta(minutes=5),
                )
                self.assertEqual(len(bot.sent), sent_before + 2)
                self.assertIn("✅ PASS · MANUAL EXECUTION CARD", bot.sent[-2][1])
                self.assertIn("$66,000.00", bot.sent[-2][1])
                self.assertIn("🟢 OPENED · [ADVISOR]", bot.sent[-1][1])
                self.assertIsNone(db.get_kv(pending_grade_kv_key("123456")))
                open_pos = db.list_open_paper_positions()
                self.assertEqual(len(open_pos), 2)
                btc_pos = next(p for p in open_pos if p["symbol"] == "BTCUSDT")
                self.assertEqual(btc_pos["legs_filled"], 1)
                self.assertAlmostEqual(btc_pos["take_profit"] or 0.0, 66000.0)
                self.assertEqual(watcher.poll_once(now_utc=now + timedelta(minutes=5)), [])

                # 4) Expired pending_grade (>30m) fails cleanly without opening position
                svc.handle_update(
                    {
                        "update_id": 4,
                        "message": {
                            "message_id": 303,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "ETHUSDT LONG EP: 61000 TP: 65000",
                        },
                    },
                    now_utc=now + timedelta(minutes=10),
                )
                svc.handle_update(
                    {
                        "update_id": 5,
                        "message": {
                            "message_id": 304,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "SL: 59500",
                        },
                    },
                    now_utc=now + timedelta(minutes=45),
                )
                self.assertIn("expired", bot.sent[-1][1].lower())
                self.assertEqual(len(db.list_open_paper_positions()), 2)

                # 5) X URL + Binance screenshot without SL -> INTEL SAVED + NEEDS STOP-LOSS @ $46,880.60
                png_bytes = b"\x89PNG\r\n\x1a\n" + b"binance-card"
                svc_x = DropBoxBotService(
                    config=_make_cfg(root),
                    db=db,
                    bot_client=bot,
                    core_reader=_FakeCoreReader(root / "state.sqlite"),
                    market_provider=_FakeContextProvider(live_price=46900.0),
                    llm_client=_MissingSlLLM(),
                    http_get_text=lambda url: (
                        '{"html": "<blockquote>Long $BTC @ CMP '
                        '<img src=\\"https://pbs.twimg.com/media/cmp.png\\"></blockquote>"}'
                    ),
                    http_get_bytes=lambda url: (png_bytes, "image/png"),
                )
                svc_x.handle_update(
                    {
                        "update_id": 6,
                        "message": {
                            "message_id": 305,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "https://x.com/desk/status/305",
                        },
                    },
                    now_utc=now + timedelta(minutes=50),
                )
                self.assertIn("INTEL SAVED #", bot.sent[-2][1])
                self.assertIn("NEEDS STOP-LOSS | BTCUSDT LONG @ $46,880.60 (TP: none)", bot.sent[-1][1])

                # 6) Bare non-listed ticker setup while pending_grade is active MUST NOT hijack pending_grade
                svc.handle_update(
                    {
                        "update_id": 7,
                        "message": {
                            "message_id": 306,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "Long AAVE entry 100 SL 95 TP 120",
                        },
                    },
                    now_utc=now + timedelta(minutes=51),
                )
                # BTCUSDT pending_grade must still be intact, and AAVEUSDT must be REJECTed as UNIVERSE_OUT_OF_SCOPE
                self.assertIsNotNone(db.get_pending_grade("123456", now_utc=now + timedelta(minutes=51)))
                self.assertIn("UNIVERSE_OUT_OF_SCOPE", bot.sent[-1][1])
                self.assertEqual(len(db.list_open_paper_positions()), 2)

                # 7) Transient MARKET_DATA_UNAVAILABLE on SL reply restores pending_grade for retry; duplicate SL after success does not double-open
                class _FlakyMarketProvider(_FakeContextProvider):
                    def __init__(self) -> None:
                        super().__init__(live_price=46900.0)
                        self.fail = True

                    def get_symbol_context(self, symbol: str, **kwargs: object) -> SymbolMarketSnapshot:
                        if self.fail:
                            raise RuntimeError("Transient Binance timeout")
                        return super().get_symbol_context(symbol, **kwargs)

                flaky_mkt = _FlakyMarketProvider()
                svc_flaky = DropBoxBotService(
                    config=_make_cfg(root),
                    db=db,
                    bot_client=bot,
                    core_reader=_FakeCoreReader(root / "state.sqlite"),
                    market_provider=flaky_mkt,
                    llm_client=_MissingSlLLM(),
                )
                svc_flaky.handle_update(
                    {
                        "update_id": 8,
                        "message": {
                            "message_id": 307,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "SL: 44500",
                        },
                    },
                    now_utc=now + timedelta(minutes=52),
                )
                self.assertIn("MARKET_DATA_UNAVAILABLE", bot.sent[-1][1])
                self.assertIsNotNone(db.get_pending_grade("123456", now_utc=now + timedelta(minutes=52)))

                # Duplicate SL reply while no active pending (after closing BTCUSDT first so duplicate symbol doesn't block)
                btc_open = next(p for p in db.list_open_paper_positions() if p["symbol"] == "BTCUSDT")
                db.close_paper_position(btc_open["position_id"], exit_price=62000.0, closed_at_utc=now + timedelta(minutes=53))
                flaky_mkt.fail = False
                svc_flaky.handle_update(
                    {
                        "update_id": 9,
                        "message": {
                            "message_id": 308,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "SL: 44500",
                        },
                    },
                    now_utc=now + timedelta(minutes=54),
                )
                self.assertIn("🟢 OPENED · [ADVISOR]", bot.sent[-1][1])
                self.assertEqual(len(db.list_open_paper_positions()), 2)

                # Duplicate SL reply must NOT open a second position
                svc_flaky.handle_update(
                    {
                        "update_id": 10,
                        "message": {
                            "message_id": 309,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "SL: 44500",
                        },
                    },
                    now_utc=now + timedelta(minutes=55),
                )
                self.assertIn("No active pending setup", bot.sent[-1][1])
                self.assertEqual(len(db.list_open_paper_positions()), 2)

                # 8) TelegramBotClient silences diagnostic alerts ONLY, never normal INTEL SAVED / PASS DMs
                from advisor.ingestors.telegram_bot import is_silenced_diagnostic_message
                self.assertTrue(is_silenced_diagnostic_message("[Core H1] CORE SCAN | STALE BAR SKIPPED\nBTCUSDT | STALE_BAR_MISSED_CLOSE"))
                self.assertTrue(is_silenced_diagnostic_message("BTCUSDT | STALE_BAR_MISSED_CLOSE (90m old)"))
                self.assertTrue(is_silenced_diagnostic_message("BTCUSDT | ADVERSE_QUOTE_DRIFT_SKIP (+80 bps)"))
                self.assertFalse(is_silenced_diagnostic_message("INTEL SAVED #1 [X/x_oembed]\nDiscusses STALE_BAR_MISSED_CLOSE"))
                self.assertFalse(is_silenced_diagnostic_message("🟢 OPENED · [ADVISOR]\nBTCUSDT"))
                self.assertFalse(is_silenced_diagnostic_message("🔴 CLOSED · [ADVISOR] (TAKE_PROFIT)"))
                self.assertFalse(is_silenced_diagnostic_message("📊 ON-DEMAND REPORT · 2026-12-08 19:15 ICT"))
                self.assertFalse(is_silenced_diagnostic_message("✅ PASS · MANUAL EXECUTION CARD"))

                tg_client = TelegramBotClient("dummy-token")
                with patch("advisor.ingestors.telegram_bot.urllib.request.urlopen") as mock_urlopen:
                    self.assertIsNone(tg_client.send_message("123456", "[Core H1] CORE SCAN | STALE BAR SKIPPED"))
                    self.assertIsNone(tg_client.send_message("123456", "BTCUSDT | STALE_BAR_MISSED_CLOSE (90m old)"))
                    self.assertIsNone(tg_client.send_message("123456", "BTCUSDT | ADVERSE_QUOTE_DRIFT_SKIP (+80 bps)"))
                    mock_urlopen.assert_not_called()
            finally:
                db.close()

    def test_auto_book_short_tp_full_exit_and_chandelier_trail_e2e(self) -> None:
        from engine.models import Candle

        class _ShortSetupLLM:
            def extract_json(self, system_prompt: str, user_content: str, *, max_chars: int = 8000) -> dict[str, object]:
                tp_val: float | None = None
                if "tp 47000" in user_content.lower():
                    tp_val = 47000.0
                elif "tp 42000" in user_content.lower():
                    tp_val = 42000.0
                return {
                    "is_trade_signal": True,
                    "ticker": "BTCUSDT",
                    "direction": "SHORT",
                    "entry_low": 50000.0,
                    "entry_high": 50000.0,
                    "stop_loss": 52000.0,
                    "take_profit": tp_val,
                    "leverage": 10.0,
                    "confidence": 0.95,
                }

        class _BearContextProvider(_FakeContextProvider):
            def get_symbol_context(self, symbol: str, **kwargs: object) -> SymbolMarketSnapshot:
                return SymbolMarketSnapshot(
                    symbol=symbol,
                    live_price=self.live_price,
                    change_24h_pct=-1.8,
                    ema50_4h=49500.0,
                    ema150_4h=51000.0,
                    trend_4h="BEAR",
                    atr14_4h_pct=1.2,
                    ema20_1h=self.live_price * 0.999,
                    ema50_1h=self.live_price * 1.005,
                    rsi14_1h=42.0,
                    trend_1h="BEAR",
                    funding_rate_8h=0.0001,
                    fr_z=0.1,
                    oi_change_24h_pct=1.0,
                    as_of_utc="2026-12-04T12:00:00+00:00",
                )

        def _bars(rows: list[tuple[float, float, float, float]], start_utc: datetime) -> list[Candle]:
            bar_ms = 4 * 60 * 60 * 1000
            start_ms = int(start_utc.timestamp() * 1000)
            return [
                Candle(
                    open_time_ms=start_ms + i * bar_ms,
                    close_time_ms=start_ms + (i + 1) * bar_ms - 1,
                    open=o,
                    high=h,
                    low=l,
                    close=c,
                    volume=100.0,
                    taker_buy_volume=50.0,
                )
                for i, (o, h, l, c) in enumerate(rows)
            ]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot = _FakeBotClient()
                live_marks = {"BTCUSDT": 50000.0}
                bars_store: list[Candle] = []
                monitor = AdvisorPositionMonitor(
                    db=db,
                    price_fetcher=lambda syms: {s: live_marks[s] for s in syms if s in live_marks},
                    klines_fetcher=lambda sym, end_ms: bars_store,
                )
                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(root / "state.sqlite"),
                    bot_client=bot,
                    allowed_user_id="123456",
                    position_monitor=monitor,
                )
                t0 = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
                watcher.poll_once(now_utc=t0)

                svc = DropBoxBotService(
                    config=_make_cfg(root),
                    db=db,
                    bot_client=bot,
                    core_reader=_FakeCoreReader(root / "state.sqlite"),
                    market_provider=_BearContextProvider(live_price=50000.0),
                    llm_client=_ShortSetupLLM(),
                )

                # 1) Auto-open SHORT with TP=47000 -> closes 100% on 15s poll at mark=46566
                svc.handle_update(
                    {
                        "update_id": 100,
                        "message": {
                            "message_id": 500,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "/grade BTCUSDT SHORT entry 50000 sl 52000 tp 47000 10x",
                        },
                    },
                    now_utc=t0,
                )
                pos1 = db.list_open_paper_positions()[0]
                self.assertAlmostEqual(pos1["trail_stop"], 52000.0)
                self.assertAlmostEqual(pos1["extreme_price"], 50000.0)

                live_marks["BTCUSDT"] = 46566.0
                ev1 = watcher.poll_once(now_utc=t0 + timedelta(seconds=15))
                self.assertEqual(len(ev1), 1)
                self.assertEqual(db.list_open_paper_positions(), [])
                self.assertEqual(db.list_closed_paper_positions(limit=5)[0]["exit_reason"], "TAKE_PROFIT")

                # 2) Auto-open SHORT without TP -> 4H Chandelier ratchet + close on rebound
                t1 = datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc)
                live_marks["BTCUSDT"] = 50000.0
                svc.handle_update(
                    {
                        "update_id": 101,
                        "message": {
                            "message_id": 501,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "/grade BTCUSDT SHORT entry 50000 sl 52000 10x",
                        },
                    },
                    now_utc=t1,
                )
                bars_store[:] = _bars(
                    [(50000.0, 50200.0, 49800.0, 50000.0)] * 14
                    + [(50000.0, 50050.0, 47000.0, 47400.0)],
                    start_utc=t1 - timedelta(hours=14 * 4),
                )
                live_marks["BTCUSDT"] = 47400.0
                watcher.poll_once(now_utc=t1 + timedelta(hours=4, seconds=15))
                pos2 = db.list_open_paper_positions()[0]
                self.assertLess(pos2["trail_stop"], 50000.0)
                live_marks["BTCUSDT"] = pos2["trail_stop"] + 5.0
                ev2 = watcher.poll_once(now_utc=t1 + timedelta(hours=4, seconds=30))
                self.assertEqual(len(ev2), 1)
                self.assertEqual(db.list_closed_paper_positions(limit=5)[0]["exit_reason"], "CHANDELIER_TRAIL")

                # 3) Auto-open SHORT with TP=42000 (not reached) -> ratchets below entry & locks profit on reversal
                t2 = datetime(2026, 12, 6, 0, 0, tzinfo=timezone.utc)
                live_marks["BTCUSDT"] = 50000.0
                svc.handle_update(
                    {
                        "update_id": 102,
                        "message": {
                            "message_id": 502,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "/grade BTCUSDT SHORT entry 50000 sl 52000 tp 42000 10x",
                        },
                    },
                    now_utc=t2,
                )
                bars_store[:] = _bars(
                    [(50000.0, 50200.0, 49800.0, 50000.0)] * 14
                    + [(50000.0, 50050.0, 43500.0, 44000.0)],
                    start_utc=t2 - timedelta(hours=14 * 4),
                )
                live_marks["BTCUSDT"] = 44000.0
                watcher.poll_once(now_utc=t2 + timedelta(hours=4, seconds=15))
                pos3 = db.list_open_paper_positions()[0]
                self.assertLess(pos3["trail_stop"], 50000.0)
                live_marks["BTCUSDT"] = pos3["trail_stop"] + 5.0
                ev3 = watcher.poll_once(now_utc=t2 + timedelta(hours=4, seconds=30))
                self.assertEqual(len(ev3), 1)
                c3 = db.list_closed_paper_positions(limit=5)[0]
                self.assertEqual(c3["exit_reason"], "CHANDELIER_TRAIL")
                self.assertGreater(c3["realized_pnl_usdt"], 0.0)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
