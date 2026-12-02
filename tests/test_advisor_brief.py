from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from advisor.brief_builder import PreNycBriefBuilder, split_telegram_message
from advisor.config import AdvisorConfig
from advisor.models import (
    CorePositionSnapshot,
    CoreStateSnapshot,
    ParsedSignal,
    SymbolMarketSnapshot,
)
from advisor.scheduler import is_brief_due, run_brief_once
from advisor.storage import AdvisorDB


class _FakeContextProvider:
    def __init__(self, fail_symbols: set[str] | None = None) -> None:
        self.fail_symbols = fail_symbols or set()

    def get_symbol_context(self, symbol: str, **kwargs: object) -> SymbolMarketSnapshot:
        if symbol in self.fail_symbols:
            raise RuntimeError(f"Binance timeout for {symbol}")
        return SymbolMarketSnapshot(
            symbol=symbol,
            live_price=61000.0 if symbol == "BTCUSDT" else 100.0,
            change_24h_pct=2.1,
            ema50_4h=60500.0 if symbol == "BTCUSDT" else 98.0,
            ema150_4h=59000.0 if symbol == "BTCUSDT" else 95.0,
            trend_4h="BULL",
            atr14_4h_pct=1.6,
            ema20_1h=60900.0 if symbol == "BTCUSDT" else 99.5,
            ema50_1h=60400.0 if symbol == "BTCUSDT" else 98.0,
            rsi14_1h=57.0,
            trend_1h="BULL",
            funding_rate_8h=0.0001,
            fr_z=0.45,
            oi_change_24h_pct=3.1,
            as_of_utc="2026-12-02T12:15:00+00:00",
        )

    def get_macro_evaluation(self, **kwargs: object) -> dict[str, object]:
        return {
            "regime": "ALLOW",
            "size_multiplier": 1.0,
            "rationale": "No Tier-1 event within window",
            "next_event": {
                "name": "US NFP",
                "region": "US",
                "timestamp_utc": "2026-12-04T13:30:00Z",
                "hours_until": 49.2,
            },
        }


class _FakeCoreReader:
    def load_snapshot(self) -> CoreStateSnapshot:
        return CoreStateSnapshot(
            source="sqlite_ro",
            strategy_version="v3.2-cta-core",
            mode="PAPER",
            equity_usdt=10250.0,
            open_positions=(
                CorePositionSnapshot(
                    symbol="BTCUSDT",
                    sleeve="CTA",
                    tier="CORE",
                    direction="LONG",
                    leverage=15.0,
                    entry=60000.0,
                    trail_stop=58800.0,
                    qty=0.03,
                    notional=1800.0,
                    risk_usdt=102.5,
                    margin_allocated_usdt=120.0,
                    unrealized_pnl_usdt=30.0,
                ),
            ),
            week_counts={},
            cb_locked=False,
            cb_reason=None,
            last_scan_utc="2026-12-02T12:00:00+00:00",
            macro_regime="ALLOW",
            positioning={
                "total_open_interest_usd": 12_500_000_000.0,
                "oi_weighted_funding_8h": 0.0001,
                "perp_spot_basis_bps": -4.5,
                "coinbase_premium_bps": -10.2,
            },
        )


class _FakeBotClient:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send_message(self, chat_id: str, text: str) -> str:
        self.sent.append((str(chat_id), text))
        return f"brief-msg-{len(self.sent)}"


class TestAdvisorBrief(unittest.TestCase):
    def _cfg(self, root: Path) -> AdvisorConfig:
        return AdvisorConfig(
            repo_root=root,
            advisor_db_path=root / "advisor.sqlite",
            state_db_path=root / "state.sqlite",
            core_data_dir=root,
            calendar_path=root / "macro_calendar.json",
            bot_token="fake-token",
            allowed_user_id="123456",
            gemini_api_key="",
            llm_model="gemini-3.5-flash-lite",
            llm_daily_cap=60,
            chat_hourly_cap=10,
            telethon_api_id=None,
            telethon_api_hash="",
            telethon_session_path=root / "sess",
            watch_chat_ids=(),
            brief_time_ict="19:15",
        )

    def test_brief_builder_filters_expired_intel_and_degrades_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                now = datetime(2026, 12, 2, 12, 15, tzinfo=timezone.utc)  # 19:15 ICT
                db.record_signal(
                    source_type="TELETHON",
                    source_chat_id="-1001",
                    source_chat_name="Alpha Desk",
                    source_message_id="1",
                    raw_text="BTCUSDT LONG",
                    parsed_signal=ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="LONG", confidence=0.9),
                    grade="PASS",
                    reject_reasons=[],
                    market_snapshot={},
                    created_at_utc=now - timedelta(hours=2),
                    expires_at_utc=now + timedelta(hours=22),
                )
                db.record_signal(
                    source_type="TELETHON",
                    source_chat_id="-1001",
                    source_message_id="2",
                    raw_text="DOGE LONG",
                    parsed_signal=ParsedSignal(is_trade_signal=True, symbol="DOGEUSDT", direction="LONG", confidence=0.9),
                    grade="REJECT",
                    reject_reasons=["UNIVERSE_OUT_OF_SCOPE"],
                    market_snapshot={},
                    created_at_utc=now - timedelta(hours=3),
                    expires_at_utc=now + timedelta(hours=21),
                )
                db.record_intel_item(
                    source_type="X",
                    source_chat_id="123",
                    source_message_id="10",
                    source_url="https://x.com/a/status/1",
                    ticker="SOLUSDT",
                    bias="BULLISH",
                    key_levels=["72.5", "78.0"],
                    timeframe="4H",
                    summary="Fresh active SOL intel.",
                    parser_backend="x_oembed",
                    raw_excerpt="x",
                    created_at_utc=now - timedelta(hours=1),
                    expires_at_utc=now + timedelta(hours=23),
                )
                db.record_intel_item(
                    source_type="YOUTUBE",
                    source_chat_id="123",
                    source_message_id="11",
                    source_url="https://youtu.be/old",
                    ticker="ETHUSDT",
                    bias="BEARISH",
                    key_levels=["1600"],
                    timeframe="1D",
                    summary="Expired stale ETH intel.",
                    parser_backend="youtube_transcript",
                    raw_excerpt="y",
                    created_at_utc=now - timedelta(days=3),
                    expires_at_utc=now - timedelta(minutes=1),
                )

                builder = PreNycBriefBuilder(
                    db=db,
                    core_reader=_FakeCoreReader(),
                    market_provider=_FakeContextProvider(fail_symbols={"LINKUSDT"}),
                )
                payload = builder.build(now_utc=now)
                self.assertEqual(payload.brief_date_ict, "2026-12-02")
                self.assertIn("PRE-NYC SESSION BRIEF", payload.rendered_text)
                self.assertIn("19:15 ICT", payload.rendered_text)
                self.assertIn("BTCUSDT", payload.rendered_text)
                self.assertIn("LINKUSDT: unavailable", payload.rendered_text)
                self.assertIn("Fresh active SOL intel.", payload.rendered_text)
                self.assertNotIn("Expired stale ETH intel.", payload.rendered_text)
                self.assertIn("UNIVERSE_OUT_OF_SCOPE", payload.rendered_text)
                for chunk in payload.chunks:
                    self.assertLessEqual(len(chunk), 3900)
            finally:
                db.close()

    def test_split_telegram_message_respects_max_len(self) -> None:
        long_text = "\n".join(f"Line {i:03d} " + ("x" * 60) for i in range(120))
        chunks = split_telegram_message(long_text, max_len=3900)
        self.assertGreater(len(chunks), 1)
        for ch in chunks:
            self.assertLessEqual(len(ch), 3900)

    def test_scheduler_due_window_and_once_per_day_idempotency(self) -> None:
        # 12:14 UTC = 19:14 ICT -> not due
        due_early, d1 = is_brief_due(datetime(2026, 12, 2, 12, 14, tzinfo=timezone.utc), "19:15")
        self.assertFalse(due_early)
        self.assertEqual(d1, "2026-12-02")

        # 12:15 UTC = 19:15 ICT -> due
        due_exact, d2 = is_brief_due(datetime(2026, 12, 2, 12, 15, tzinfo=timezone.utc), "19:15")
        self.assertTrue(due_exact)
        self.assertEqual(d2, "2026-12-02")

        # 12:50 UTC = 19:50 ICT -> past 30m catchup window
        due_late, _ = is_brief_due(datetime(2026, 12, 2, 12, 50, tzinfo=timezone.utc), "19:15")
        self.assertFalse(due_late)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                builder = PreNycBriefBuilder(
                    db=db,
                    core_reader=_FakeCoreReader(),
                    market_provider=_FakeContextProvider(),
                )
                bot = _FakeBotClient()
                now = datetime(2026, 12, 2, 12, 15, tzinfo=timezone.utc)

                # Dry-run does not send DM and allows send later
                r_dry = run_brief_once(builder, db, bot, allowed_user_id="123456", send=False, now_utc=now)
                self.assertEqual(r_dry["status"], "DRY_RUN")
                self.assertEqual(len(bot.sent), 0)

                # First send -> SENT
                r_send1 = run_brief_once(builder, db, bot, allowed_user_id="123456", send=True, now_utc=now)
                self.assertEqual(r_send1["status"], "SENT")
                self.assertEqual(len(bot.sent), 1)

                # Second send same ICT day -> skipped idempotently
                r_send2 = run_brief_once(builder, db, bot, allowed_user_id="123456", send=True, now_utc=now)
                self.assertEqual(r_send2["status"], "ALREADY_SENT")
                self.assertEqual(len(bot.sent), 1)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
