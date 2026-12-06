from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from types import SimpleNamespace

from advisor.config import AdvisorConfig
from advisor.ingestors.telethon_listener import (
    TelethonSignalProcessor,
    extract_chat_usernames,
    find_unmatched_watch_chats,
    is_watched_chat,
)
from advisor.models import CoreStateSnapshot, SymbolMarketSnapshot
from advisor.storage import AdvisorDB


class _FakeBotNotifier:
    def __init__(self) -> None:
        self.dms: list[tuple[str, str]] = []

    def dispatch_dm(self, chat_id: str, text: str) -> str:
        self.dms.append((str(chat_id), text))
        return f"dm-{len(self.dms)}"


class _FakeLLM:
    def __init__(self) -> None:
        self.calls = 0

    def extract_json(self, system_prompt: str, user_content: str, *, max_chars: int = 2000) -> dict[str, object]:
        self.calls += 1
        if "DOGE" in user_content:
            return {
                "is_trade_signal": True,
                "ticker": "DOGE",
                "direction": "LONG",
                "confidence": 0.9,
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
            "confidence": 0.94,
        }


class _FakeContextProvider:
    def get_symbol_context(self, symbol: str, **kwargs: object) -> SymbolMarketSnapshot:
        return SymbolMarketSnapshot(
            symbol=symbol,
            live_price=61000.0,
            change_24h_pct=1.2,
            ema50_4h=60500.0,
            ema150_4h=59000.0,
            trend_4h="BULL",
            atr14_4h_pct=1.5,
            ema20_1h=60900.0,
            ema50_1h=60400.0,
            rsi14_1h=55.0,
            trend_1h="BULL",
            funding_rate_8h=0.0001,
            fr_z=0.3,
            oi_change_24h_pct=2.0,
            as_of_utc="2026-12-02T12:00:00+00:00",
        )

    def get_macro_evaluation(self, **kwargs: object) -> dict[str, object]:
        return {"regime": "ALLOW", "size_multiplier": 1.0, "rationale": "OK", "next_event": None}


class _FakeCoreReader:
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
            last_scan_utc="2026-12-02T12:00:00+00:00",
            macro_regime="ALLOW",
        )


class TestAdvisorTelethonListener(unittest.TestCase):
    def _make_config(self, root: Path, *, chat_hourly_cap: int = 10) -> AdvisorConfig:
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
            chat_hourly_cap=chat_hourly_cap,
            telethon_api_id=12345,
            telethon_api_hash="hash",
            telethon_session_path=root / "telethon.session",
            watch_chat_ids=("-100111",),
            brief_time_ict="19:15",
        )

    def test_chatter_ignored_reject_silent_pass_dispatches_dm_and_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot = _FakeBotNotifier()
                llm = _FakeLLM()
                proc = TelethonSignalProcessor(
                    config=self._make_config(root),
                    db=db,
                    bot_notifier=bot,
                    core_reader=_FakeCoreReader(),
                    market_provider=_FakeContextProvider(),
                    llm_client=llm,
                )
                now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)

                # 1. Non-signal chatter -> IGNORED with 0 LLM calls, 0 DMs
                r_chat = proc.process_message(
                    chat_id="-100111",
                    chat_name="Alpha Desk",
                    message_id="1",
                    text="Good morning traders!",
                    now_utc=now,
                )
                self.assertEqual(r_chat["grade"], "IGNORED")
                self.assertEqual(llm.calls, 0)
                self.assertEqual(len(bot.dms), 0)

                # 2. Out-of-scope DOGE setup -> REJECT logged silently, 0 DMs
                r_rej = proc.process_message(
                    chat_id="-100111",
                    chat_name="Alpha Desk",
                    message_id="2",
                    text="DOGE LONG entry 0.25 sl 0.23 tp 0.30 10x",
                    now_utc=now,
                )
                self.assertEqual(r_rej["grade"], "REJECT")
                self.assertEqual(len(bot.dms), 0)

                # 3. Valid Core-6 BTC setup -> PASS + Manual Execution Card DM
                r_pass = proc.process_message(
                    chat_id="-100111",
                    chat_name="Alpha Desk",
                    message_id="3",
                    text="BTCUSDT LONG entry 61000 sl 59500 tp 64500 lev 10x",
                    now_utc=now,
                )
                self.assertEqual(r_pass["grade"], "PASS")
                self.assertEqual(len(bot.dms), 1)
                self.assertEqual(bot.dms[0][0], "123456")
                self.assertIn("PASS | MANUAL EXECUTION CARD", bot.dms[0][1])

                # 4. Duplicate message_id -> idempotent skip, no extra LLM call or DM
                calls_before = llm.calls
                r_dup = proc.process_message(
                    chat_id="-100111",
                    chat_name="Alpha Desk",
                    message_id="3",
                    text="BTCUSDT LONG entry 61000 sl 59500 tp 64500 lev 10x",
                    now_utc=now,
                )
                self.assertEqual(r_dup["status"], "DUPLICATE")
                self.assertEqual(llm.calls, calls_before)
                self.assertEqual(len(bot.dms), 1)
            finally:
                db.close()

    def test_per_chat_hourly_rate_limit_blocks_excess_llm_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot = _FakeBotNotifier()
                llm = _FakeLLM()
                proc = TelethonSignalProcessor(
                    config=self._make_config(root, chat_hourly_cap=1),
                    db=db,
                    bot_notifier=bot,
                    core_reader=_FakeCoreReader(),
                    market_provider=_FakeContextProvider(),
                    llm_client=llm,
                )
                now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
                r1 = proc.process_message(
                    chat_id="-100111",
                    chat_name="Alpha Desk",
                    message_id="10",
                    text="BTCUSDT LONG entry 61000 sl 59500 10x",
                    now_utc=now,
                )
                self.assertEqual(r1["grade"], "PASS")

                r2 = proc.process_message(
                    chat_id="-100111",
                    chat_name="Alpha Desk",
                    message_id="11",
                    text="ETHUSDT LONG entry 1700 sl 1600 10x",
                    now_utc=now,
                )
                self.assertEqual(r2["status"], "RATE_LIMITED")
                self.assertEqual(llm.calls, 1)
            finally:
                db.close()

    def test_is_watched_chat_matches_numeric_id_and_username(self) -> None:
        watch = ("-100111", "@Alpha_Desk")
        self.assertTrue(is_watched_chat(-100111, None, watch))
        self.assertTrue(is_watched_chat("-100111", None, watch))
        self.assertTrue(is_watched_chat(999, "alpha_desk", watch))
        self.assertTrue(is_watched_chat(999, "@Alpha_Desk", watch))
        self.assertTrue(is_watched_chat(999, ["other_handle", "alpha_desk"], watch))
        self.assertFalse(is_watched_chat(999, "other_group", watch))
        self.assertFalse(is_watched_chat(999, None, ()))

    def test_extract_chat_usernames_and_find_unmatched_dialogs(self) -> None:
        chat = SimpleNamespace(
            username="PrimaryHandle",
            usernames=[
                SimpleNamespace(username="primaryhandle", active=True),
                SimpleNamespace(username="cryptozipsy", active=True),
                SimpleNamespace(username="retired_handle", active=False),
                SimpleNamespace(username=None),
            ],
        )
        self.assertEqual(extract_chat_usernames(chat), ["PrimaryHandle", "cryptozipsy"])

        dialogs = [
            SimpleNamespace(id=-100111, entity=SimpleNamespace(username="Alpha_Desk", usernames=[])),
            SimpleNamespace(
                id=-100222,
                entity=SimpleNamespace(
                    username=None,
                    usernames=[SimpleNamespace(username="cryptozipsy")],
                ),
            ),
        ]
        self.assertEqual(
            find_unmatched_watch_chats(dialogs, ("-100111", "@cryptozipsy", "@missing_chan")),
            ["@missing_chan"],
        )
        self.assertEqual(
            find_unmatched_watch_chats(dialogs, ("@alpha_desk", "@CryptoZipsy")),
            [],
        )


if __name__ == "__main__":
    unittest.main()
