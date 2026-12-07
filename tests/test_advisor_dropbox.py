from __future__ import annotations

import socket
import tempfile
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from advisor.config import AdvisorConfig
from advisor.ingestors.dropbox_parser import (
    ALLOWED_FETCH_HOSTS,
    ALLOWED_IMAGE_HOSTS,
    MAX_IMAGE_BYTES,
    _SafeImageRedirectHandler,
    _SafeRedirectHandler,
    _assert_safe_fetch_url,
    default_http_get_image_bytes,
    extract_urls,
    extract_x_image_urls,
    ingest_dropbox_url,
    validate_allowed_url,
)
from advisor.ingestors.telegram_bot import DropBoxBotService, TelegramBotClient
from advisor.llm_client import GeminiRESTClient, LLMQuotaExceededError
from advisor.models import (
    CoreStateSnapshot,
    SymbolMarketSnapshot,
)
from advisor.storage import AdvisorDB


class _FakeLLM:
    def extract_json(self, system_prompt: str, user_content: str, *, max_chars: int = 8000) -> dict[str, object]:
        if "signal parser" in system_prompt:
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
                "notes": "Test /grade",
            }
        return {
            "ticker": "BTCUSDT",
            "bias": "BULLISH",
            "key_levels": ["60500", "64000"],
            "timeframe": "4H",
            "summary": "Spot bid absorption above 60.5k support.",
            "ttl_hours": 24,
        }

    def extract_json_from_youtube_url(self, youtube_url: str, system_prompt: str) -> dict[str, object]:
        return {
            "ticker": "SOLUSDT",
            "bias": "BEARISH",
            "key_levels": ["75.0", "68.5"],
            "timeframe": "1D",
            "summary": "Macro liquidity sweep setup discussed in video.",
            "ttl_hours": 48,
        }


class _FakeBotClient:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send_message(self, chat_id: str, text: str) -> str:
        self.sent.append((str(chat_id), text))
        return f"msg-{len(self.sent)}"


class _FakeContextProvider:
    def get_symbol_context(self, symbol: str, **kwargs: object) -> SymbolMarketSnapshot:
        return SymbolMarketSnapshot(
            symbol=symbol,
            live_price=61000.0,
            change_24h_pct=1.5,
            ema50_4h=60500.0,
            ema150_4h=59000.0,
            trend_4h="BULL",
            atr14_4h_pct=1.5,
            ema20_1h=60900.0,
            ema50_1h=60400.0,
            rsi14_1h=56.0,
            trend_1h="BULL",
            funding_rate_8h=0.0001,
            fr_z=0.2,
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


class TestAdvisorDropbox(unittest.TestCase):
    def test_ssrf_url_allowlist_blocks_unsafe_urls(self) -> None:
        self.assertEqual(validate_allowed_url("https://x.com/trader/status/12345"), "X")
        self.assertEqual(validate_allowed_url("https://twitter.com/trader/status/12345"), "X")
        self.assertEqual(validate_allowed_url("https://youtu.be/dQw4w9WgXcQ"), "YOUTUBE")
        self.assertEqual(validate_allowed_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ"), "YOUTUBE")

        for bad in (
            "http://x.com/trader/status/1",
            "https://127.0.0.1/secret",
            "https://169.254.169.254/latest/meta-data",
            "file:///etc/passwd",
            "https://evil.example.com/phish",
        ):
            with self.assertRaises(ValueError):
                validate_allowed_url(bad)

        self.assertEqual(
            extract_urls("Check https://x.com/a/status/1 and https://youtu.be/abc123def45"),
            ["https://x.com/a/status/1", "https://youtu.be/abc123def45"],
        )

    def test_x_oembed_primary_and_jina_fallback(self) -> None:
        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        seen_urls: list[str] = []

        def fake_fetch_oembed_ok(url: str) -> str:
            seen_urls.append(url)
            return '{"html": "<blockquote>BTC holding 60.5k support with strong spot CVD absorption ahead of NY open.</blockquote>"}'

        item_ok = ingest_dropbox_url(
            "https://x.com/desk/status/999",
            llm_client=_FakeLLM(),
            http_get_text=fake_fetch_oembed_ok,
            now_utc=now,
        )
        self.assertTrue(seen_urls[0].startswith("https://publish.x.com/oembed?"))
        self.assertIn("dnt=true", seen_urls[0])
        self.assertEqual(item_ok.source_type, "X")
        self.assertEqual(item_ok.parser_backend, "x_oembed")
        self.assertEqual(item_ok.ticker, "BTCUSDT")

        # Fallback to r.jina.ai when oEmbed fails
        seen_urls.clear()

        def fake_fetch_jina(url: str) -> str:
            seen_urls.append(url)
            if url.startswith("https://publish.x.com/oembed"):
                raise RuntimeError("oembed down")
            return "Full Jina Markdown thread: BTC spot bid absorption at 60500 and upside target 64000."

        item_fb = ingest_dropbox_url(
            "https://x.com/desk/status/999",
            llm_client=_FakeLLM(),
            http_get_text=fake_fetch_jina,
            now_utc=now,
        )
        self.assertEqual(item_fb.parser_backend, "x_jina_reader")
        self.assertTrue(any(u.startswith("https://r.jina.ai/https://x.com/") for u in seen_urls))

    def test_youtube_transcript_and_gemini_multimodal_fallback(self) -> None:
        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        item_tr = ingest_dropbox_url(
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            llm_client=_FakeLLM(),
            transcript_fetcher=lambda vid: f"Transcript for {vid}: BTC bullish above 60500.",
            now_utc=now,
        )
        self.assertEqual(item_tr.source_type, "YOUTUBE")
        self.assertEqual(item_tr.parser_backend, "youtube_transcript")

        item_mm = ingest_dropbox_url(
            "https://youtu.be/dQw4w9WgXcQ",
            llm_client=_FakeLLM(),
            transcript_fetcher=lambda vid: (_ for _ in ()).throw(RuntimeError("no captions")),
            now_utc=now,
        )
        self.assertEqual(item_mm.source_type, "YOUTUBE")
        self.assertEqual(item_mm.parser_backend, "gemini_multimodal_url")
        self.assertEqual(item_mm.ticker, "SOLUSDT")

    def test_dropbox_bot_allowlist_grade_and_url_handling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                cfg = AdvisorConfig(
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
                    telethon_api_id=None,
                    telethon_api_hash="",
                    telethon_session_path=root / "sess",
                    watch_chat_ids=(),
                    brief_time_ict="19:15",
                )
                bot_client = _FakeBotClient()
                svc = DropBoxBotService(
                    config=cfg,
                    db=db,
                    bot_client=bot_client,
                    core_reader=_FakeCoreReader(),
                    market_provider=_FakeContextProvider(),
                    llm_client=_FakeLLM(),
                    http_get_text=lambda url: '{"html": "<blockquote>BTC holding 60.5k support with strong spot CVD absorption ahead of NY open.</blockquote>"}',
                )

                # Unauthorized user must be dropped silently
                svc.handle_update(
                    {
                        "update_id": 1,
                        "message": {
                            "message_id": 10,
                            "from": {"id": 999999},
                            "chat": {"id": 999999},
                            "text": "/status",
                        },
                    }
                )
                self.assertEqual(bot_client.sent, [])

                # Authorized /grade command -> sends Manual Execution Card DM + auto-book OPENED DM
                svc.handle_update(
                    {
                        "update_id": 2,
                        "message": {
                            "message_id": 11,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "/grade BTCUSDT LONG entry 61000 sl 59500 tp 64500 lev 10x",
                        },
                    }
                )
                self.assertEqual(len(bot_client.sent), 2)
                self.assertIn("PASS | MANUAL EXECUTION CARD", bot_client.sent[0][1])
                self.assertIn("OPEN BOOK | OPENED [ADVISOR]", bot_client.sent[1][1])

                # Authorized X link -> saves intel item (no trade setup cue -> intel only)
                svc.handle_update(
                    {
                        "update_id": 3,
                        "message": {
                            "message_id": 12,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "https://x.com/desk/status/999",
                        },
                    }
                )
                self.assertEqual(len(bot_client.sent), 3)
                self.assertIn("INTEL SAVED", bot_client.sent[2][1])
                self.assertEqual(db.get_kv("bot_last_update_id"), 3)
            finally:
                db.close()

    def test_ssrf_blocks_redirects_private_dns_credentials_ports_and_redacts_token(self) -> None:
        # Credentials and non-443 ports blocked
        for bad in (
            "https://user:pass@x.com/desk/status/1",
            "https://x.com:8443/desk/status/1",
        ):
            with self.assertRaises(ValueError):
                validate_allowed_url(bad)

        # Redirect handler blocks redirects to loopback, metadata IP, or untrusted host
        handler = _SafeRedirectHandler()
        orig_req = urllib.request.Request("https://x.com/desk/status/1")
        for redir in (
            "http://127.0.0.1/admin",
            "https://169.254.169.254/latest/meta-data",
            "https://evil.example.com/steal",
            "http://x.com/downgrade",
        ):
            with self.assertRaises(ValueError):
                handler.redirect_request(orig_req, None, 302, "Found", {}, redir)

        # DNS resolution returning private IP is blocked even for allowlisted hostname
        with patch(
            "advisor.ingestors.dropbox_parser.socket.getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))],
        ):
            with self.assertRaises(ValueError):
                _assert_safe_fetch_url(
                    "https://x.com/desk/status/1",
                    allow_hosts=ALLOWED_FETCH_HOSTS,
                    resolve_dns=True,
                )

        # TelegramBotClient redacts bot token from network errors
        secret_tok = "999999:SECRET_TEST_TOKEN_XYZ"
        client = TelegramBotClient(secret_tok)
        with patch(
            "advisor.ingestors.telegram_bot.urllib.request.urlopen",
            side_effect=urllib.error.URLError(f"Failed connecting to https://api.telegram.org/bot{secret_tok}/sendMessage"),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                client.send_message("123456", "hello")
            self.assertNotIn(secret_tok, str(ctx.exception))
            self.assertIn("<REDACTED>", str(ctx.exception))

    def _make_cfg(self, root: Path) -> AdvisorConfig:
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
            telethon_api_id=None,
            telethon_api_hash="",
            telethon_session_path=root / "sess",
            watch_chat_ids=(),
            brief_time_ict="19:15",
        )

    def test_dropbox_x_url_with_valid_setup_saves_intel_and_dispatches_pass_card(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot_client = _FakeBotClient()

                class _SetupLLM:
                    def extract_json(self, system_prompt: str, user_content: str, *, max_chars: int = 8000) -> dict[str, object]:
                        if "signal parser" in system_prompt:
                            return {
                                "is_trade_signal": True,
                                "ticker": "BTC",
                                "direction": "LONG",
                                "entry_low": 59975.0,
                                "entry_high": 60200.0,
                                "stop_loss": 56000.0,
                                "take_profit": 68000.0,
                                "leverage": 10.0,
                                "confidence": 0.93,
                                "notes": "X setup",
                            }
                        return {
                            "ticker": "BTCUSDT",
                            "bias": "BULLISH",
                            "key_levels": ["59975", "56000", "68000"],
                            "timeframe": "4H",
                            "summary": "Long BTC setup with entry points at 59,975, sl 56,000, 10x.",
                            "ttl_hours": 24,
                        }

                    def extract_json_from_youtube_url(self, youtube_url: str, system_prompt: str) -> dict[str, object]:
                        raise AssertionError("Not expected")

                svc = DropBoxBotService(
                    config=self._make_cfg(root),
                    db=db,
                    bot_client=bot_client,
                    core_reader=_FakeCoreReader(),
                    market_provider=_FakeContextProvider(),
                    llm_client=_SetupLLM(),
                    http_get_text=lambda url: '{"html": "<blockquote>Long BTC setup with entry points at 59,975, sl 56,000, tp 68,000, 10x</blockquote>"}',
                )
                now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
                svc.handle_update(
                    {
                        "update_id": 10,
                        "message": {
                            "message_id": 200,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "https://x.com/trader/status/555",
                        },
                    },
                    now_utc=now,
                )

                self.assertEqual(len(db.list_active_intel(now)), 1)
                sigs = db.list_recent_signals(datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc), now)
                self.assertEqual(len(sigs), 1)
                self.assertEqual(sigs[0]["source_type"], "DROPBOX")
                self.assertEqual(sigs[0]["grade"], "PASS")

                cards = db.list_active_cards(now)
                self.assertEqual(len(cards), 1)
                self.assertEqual(cards[0]["delivered_to_telegram"], 1)

                self.assertEqual(len(bot_client.sent), 3)
                self.assertIn("INTEL SAVED", bot_client.sent[0][1])
                self.assertIn("PASS | MANUAL EXECUTION CARD", bot_client.sent[1][1])
                self.assertIn("OPEN BOOK | OPENED [ADVISOR]", bot_client.sent[2][1])
                self.assertEqual(len(db.list_open_paper_positions()), 1)
            finally:
                db.close()

    def test_dropbox_x_url_with_rule_violating_setup_saves_intel_and_sends_reject(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot_client = _FakeBotClient()

                class _RejectLLM:
                    def extract_json(self, system_prompt: str, user_content: str, *, max_chars: int = 8000) -> dict[str, object]:
                        if "signal parser" in system_prompt:
                            if "DOGE" in user_content:
                                return {
                                    "is_trade_signal": True,
                                    "ticker": "DOGE",
                                    "direction": "LONG",
                                    "entry_low": 0.25,
                                    "stop_loss": 0.22,
                                    "confidence": 0.9,
                                }
                            return {
                                "is_trade_signal": True,
                                "ticker": "BTCUSDT",
                                "direction": "SHORT",  # counter-trend against BULL 4H EMA
                                "entry_low": 61000.0,
                                "stop_loss": 63000.0,
                                "confidence": 0.9,
                            }
                        if "DOGE" in user_content:
                            return {
                                "ticker": "DOGEUSDT",
                                "bias": "BULLISH",
                                "key_levels": ["0.25"],
                                "timeframe": "4H",
                                "summary": "Long DOGE entry 0.25 sl 0.22.",
                                "ttl_hours": 24,
                            }
                        return {
                            "ticker": "BTCUSDT",
                            "bias": "BEARISH",
                            "key_levels": ["61000"],
                            "timeframe": "4H",
                            "summary": "Short BTC entry 61000 sl 63000.",
                            "ttl_hours": 24,
                        }

                    def extract_json_from_youtube_url(self, youtube_url: str, system_prompt: str) -> dict[str, object]:
                        raise AssertionError("Not expected")

                def fake_http(url: str) -> str:
                    if "111" in url:
                        return '{"html": "<blockquote>Long DOGE entry 0.25 sl 0.22 tp 0.32 10x</blockquote>"}'
                    return '{"html": "<blockquote>Short BTCUSDT entry 61000 sl 63000 tp 57000 10x</blockquote>"}'

                svc = DropBoxBotService(
                    config=self._make_cfg(root),
                    db=db,
                    bot_client=bot_client,
                    core_reader=_FakeCoreReader(),
                    market_provider=_FakeContextProvider(),
                    llm_client=_RejectLLM(),
                    http_get_text=fake_http,
                )
                now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)

                # Case A: Non-Core-6 ticker (DOGE)
                svc.handle_update(
                    {
                        "update_id": 11,
                        "message": {
                            "message_id": 201,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "https://x.com/trader/status/111",
                        },
                    },
                    now_utc=now,
                )
                # Case B: Counter-trend 4H EMA (SHORT BTC on BULL 4H EMA)
                svc.handle_update(
                    {
                        "update_id": 12,
                        "message": {
                            "message_id": 202,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "https://x.com/trader/status/222",
                        },
                    },
                    now_utc=now,
                )

                self.assertEqual(len(db.list_active_intel(now)), 2)
                self.assertEqual(len(db.list_active_cards(now)), 0)
                sigs = db.list_recent_signals(datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc), now)
                self.assertEqual(len(sigs), 2)
                self.assertTrue(all(s["grade"] == "REJECT" for s in sigs))

                self.assertEqual(len(bot_client.sent), 4)
                self.assertIn("INTEL SAVED", bot_client.sent[0][1])
                self.assertIn("UNIVERSE_OUT_OF_SCOPE", bot_client.sent[1][1])
                self.assertIn("INTEL SAVED", bot_client.sent[2][1])
                self.assertIn("COUNTER_TREND_4H_EMA", bot_client.sent[3][1])
            finally:
                db.close()

    def test_dropbox_macro_x_post_without_setup_saves_intel_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot_client = _FakeBotClient()

                class _MacroLLM:
                    def extract_json(self, system_prompt: str, user_content: str, *, max_chars: int = 8000) -> dict[str, object]:
                        if "signal parser" in system_prompt:
                            return {
                                "is_trade_signal": False,
                                "ticker": "BTCUSDT",
                                "direction": None,
                                "confidence": 0.25,
                                "notes": "Macro commentary, no setup",
                            }
                        return {
                            "ticker": "BTCUSDT",
                            "bias": "BULLISH",
                            "key_levels": ["60000"],
                            "timeframe": "1W",
                            "summary": "Long-term institutional ETF buy flows remain steady.",
                            "ttl_hours": 24,
                        }

                    def extract_json_from_youtube_url(self, youtube_url: str, system_prompt: str) -> dict[str, object]:
                        raise AssertionError("Not expected")

                svc = DropBoxBotService(
                    config=self._make_cfg(root),
                    db=db,
                    bot_client=bot_client,
                    core_reader=_FakeCoreReader(),
                    market_provider=_FakeContextProvider(),
                    llm_client=_MacroLLM(),
                    http_get_text=lambda url: '{"html": "<blockquote>Long-term institutional BTC buy flows steady into year-end.</blockquote>"}',
                )
                now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
                svc.handle_update(
                    {
                        "update_id": 13,
                        "message": {
                            "message_id": 203,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "https://x.com/macro/status/333",
                        },
                    },
                    now_utc=now,
                )

                self.assertEqual(len(db.list_active_intel(now)), 1)
                self.assertEqual(
                    db.list_recent_signals(datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc), now),
                    [],
                )
                self.assertEqual(db.list_active_cards(now), [])
                self.assertEqual(len(bot_client.sent), 1)
                self.assertIn("INTEL SAVED", bot_client.sent[0][1])
            finally:
                db.close()

    def test_dropbox_auto_grade_quota_exceeded_preserves_intel_saved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot_client = _FakeBotClient()

                class _QuotaLLM:
                    def extract_json(self, system_prompt: str, user_content: str, *, max_chars: int = 8000) -> dict[str, object]:
                        if "signal parser" in system_prompt:
                            raise LLMQuotaExceededError("Daily LLM cap reached (60/60)")
                        return {
                            "ticker": "BTCUSDT",
                            "bias": "BULLISH",
                            "key_levels": ["59975", "56000"],
                            "timeframe": "4H",
                            "summary": "Long BTC setup at 59,975 sl 56,000.",
                            "ttl_hours": 24,
                        }

                    def extract_json_from_youtube_url(self, youtube_url: str, system_prompt: str) -> dict[str, object]:
                        raise AssertionError("Not expected")

                svc = DropBoxBotService(
                    config=self._make_cfg(root),
                    db=db,
                    bot_client=bot_client,
                    core_reader=_FakeCoreReader(),
                    market_provider=_FakeContextProvider(),
                    llm_client=_QuotaLLM(),
                    http_get_text=lambda url: '{"html": "<blockquote>Long BTC setup entry 59,975 sl 56,000 10x</blockquote>"}',
                )
                now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
                svc.handle_update(
                    {
                        "update_id": 14,
                        "message": {
                            "message_id": 204,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "https://x.com/trader/status/444",
                        },
                    },
                    now_utc=now,
                )

                self.assertEqual(len(db.list_active_intel(now)), 1)
                self.assertEqual(
                    db.list_recent_signals(datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc), now),
                    [],
                )
                self.assertEqual(len(bot_client.sent), 1)
                self.assertIn("INTEL SAVED", bot_client.sent[0][1])
                self.assertNotIn("DROPBOX_ERROR", bot_client.sent[0][1])
                self.assertIn("LLM", bot_client.sent[0][1])
            finally:
                db.close()

    def test_image_ssrf_size_and_magic_bytes_guards(self) -> None:
        self.assertEqual(
            extract_x_image_urls(
                '<img src="https://pbs.twimg.com/media/AbCdEf123.jpg?format=jpg&amp;name=large"> '
                "https://pbs.twimg.com/profile_images/123/avatar.jpg "
                "https://pbs.twimg.com/profile_banners/123/banner.jpg "
                "https://pbs.twimg.com/card_img/123/x.jpg "
                "https://ton.twimg.com/dm_media/chart.png"
            ),
            [
                "https://pbs.twimg.com/media/AbCdEf123.jpg?format=jpg&name=large",
                "https://ton.twimg.com/dm_media/chart.png",
            ],
        )

        # Reject untrusted hosts, HTTP, credentials, private DNS, redirects
        for bad in (
            "https://evil.example.com/chart.png",
            "http://pbs.twimg.com/media/chart.png",
            "https://user:pass@pbs.twimg.com/media/chart.png",
            "https://127.0.0.1/chart.png",
        ):
            with self.assertRaises(ValueError):
                _assert_safe_fetch_url(bad, allow_hosts=ALLOWED_IMAGE_HOSTS, resolve_dns=False)

        img_redir = _SafeImageRedirectHandler()
        req = urllib.request.Request("https://pbs.twimg.com/media/chart.png")
        with self.assertRaises(ValueError):
            img_redir.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com/x.png")

        # Reject > 5MB payload and non-image bytes
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64

        class _FakeResp:
            def __init__(self, payload: bytes, ctype: str = "image/png") -> None:
                self._payload = payload
                self.headers = {"Content-Type": ctype}

            def __enter__(self):
                return self

            def __exit__(self, *args: object) -> bool:
                return False

            def read(self, n: int = -1) -> bytes:
                return self._payload if n < 0 else self._payload[:n]

        class _FakeOpener:
            def __init__(self, payload: bytes, ctype: str = "image/png") -> None:
                self._payload = payload
                self._ctype = ctype

            def open(self, req: object, timeout: int = 10) -> _FakeResp:
                return _FakeResp(self._payload, self._ctype)

        with (
            patch("advisor.ingestors.dropbox_parser._assert_safe_fetch_url", return_value=("https", "pbs.twimg.com")),
            patch(
                "advisor.ingestors.dropbox_parser.urllib.request.build_opener",
                return_value=_FakeOpener(b"\x89PNG\r\n\x1a\n" + b"a" * (MAX_IMAGE_BYTES + 1)),
            ),
        ):
            with self.assertRaises(ValueError):
                default_http_get_image_bytes("https://pbs.twimg.com/media/too_big.png")

        with (
            patch("advisor.ingestors.dropbox_parser._assert_safe_fetch_url", return_value=("https", "pbs.twimg.com")),
            patch(
                "advisor.ingestors.dropbox_parser.urllib.request.build_opener",
                return_value=_FakeOpener(b"<html>not an image</html>", "text/html"),
            ),
        ):
            with self.assertRaises(ValueError):
                default_http_get_image_bytes("https://pbs.twimg.com/media/fake.png")

        # Spoofed Content-Type: image/png with non-image bytes MUST still fail magic-byte check
        with (
            patch("advisor.ingestors.dropbox_parser._assert_safe_fetch_url", return_value=("https", "pbs.twimg.com")),
            patch(
                "advisor.ingestors.dropbox_parser.urllib.request.build_opener",
                return_value=_FakeOpener(b"<html>spoofed header</html>", "image/png"),
            ),
        ):
            with self.assertRaises(ValueError):
                default_http_get_image_bytes("https://pbs.twimg.com/media/spoofed.png")

        with (
            patch("advisor.ingestors.dropbox_parser._assert_safe_fetch_url", return_value=("https", "pbs.twimg.com")),
            patch(
                "advisor.ingestors.dropbox_parser.urllib.request.build_opener",
                return_value=_FakeOpener(png_bytes, "image/png"),
            ),
        ):
            raw_img, mime = default_http_get_image_bytes("https://pbs.twimg.com/media/ok.png")
            self.assertEqual(raw_img, png_bytes)
            self.assertEqual(mime, "image/png")

    def test_x_chart_image_legible_axis_extracts_ep_and_passes_g4(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot_client = _FakeBotClient()
                png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

                class _BearBTCProvider:
                    def get_symbol_context(self, symbol: str, **kwargs: object) -> SymbolMarketSnapshot:
                        return SymbolMarketSnapshot(
                            symbol=symbol,
                            live_price=46600.0,
                            change_24h_pct=-2.0,
                            ema50_4h=47000.0,
                            ema150_4h=49000.0,
                            trend_4h="BEAR",
                            atr14_4h_pct=1.4,
                            ema20_1h=46500.0,
                            ema50_1h=47100.0,
                            rsi14_1h=42.0,
                            trend_1h="BEAR",
                            funding_rate_8h=0.0001,
                            fr_z=0.1,
                            oi_change_24h_pct=-1.5,
                            as_of_utc="2026-12-02T12:00:00+00:00",
                        )

                    def get_macro_evaluation(self, **kwargs: object) -> dict[str, object]:
                        return {"regime": "ALLOW", "size_multiplier": 1.0, "rationale": "OK", "next_event": None}

                    def get_live_mark_price(self, symbol: str) -> float:
                        return 46600.0

                class _VisionLLM:
                    def __init__(self) -> None:
                        self.vision_calls = 0

                    def extract_json_with_images(
                        self,
                        system_prompt: str,
                        user_content: str,
                        images: list[tuple[bytes, str]],
                        *,
                        max_chars: int = 8000,
                    ) -> dict[str, object]:
                        self.vision_calls += 1
                        assert "NEVER estimate or interpolate prices visually" in system_prompt
                        assert len(images) == 1
                        return {
                            "ticker": "BTCUSDT",
                            "bias": "BEARISH",
                            "key_levels": ["45883.0", "48800", "38500"],
                            "timeframe": "4H",
                            "summary": "Short BTC setup from chart axis 45,883.0, SL 48.8K, TP 38.5K.",
                            "ttl_hours": 24,
                            "has_legible_price_axis": True,
                            "direction": "SHORT",
                            "entry_price": 45883.0,
                            "stop_loss": 48800.0,
                            "take_profit": 38500.0,
                        }

                    def extract_json(self, system_prompt: str, user_content: str, *, max_chars: int = 8000) -> dict[str, object]:
                        if "signal parser" in system_prompt:
                            return {
                                "is_trade_signal": True,
                                "ticker": "BTCUSDT",
                                "direction": "SHORT",
                                "entry_low": 45883.0,
                                "entry_high": 45883.0,
                                "stop_loss": 48800.0,
                                "take_profit": 38500.0,
                                "confidence": 0.94,
                            }
                        return {}

                    def extract_json_from_youtube_url(self, youtube_url: str, system_prompt: str) -> dict[str, object]:
                        raise AssertionError("Not expected")

                vision_llm = _VisionLLM()
                svc = DropBoxBotService(
                    config=self._make_cfg(root),
                    db=db,
                    bot_client=bot_client,
                    core_reader=_FakeCoreReader(),
                    market_provider=_BearBTCProvider(),
                    llm_client=vision_llm,
                    http_get_text=lambda url: (
                        '{"html": "<blockquote>Short $BTC setup. SL: $48.8K, TP: $38.5K '
                        '<img src=\\"https://pbs.twimg.com/media/chart_axis.png\\"></blockquote>"}'
                    ),
                    http_get_bytes=lambda url: (png_bytes, "image/png"),
                )
                now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
                svc.handle_update(
                    {
                        "update_id": 20,
                        "message": {
                            "message_id": 300,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "https://x.com/trader/status/777",
                        },
                    },
                    now_utc=now,
                )

                self.assertEqual(vision_llm.vision_calls, 1)
                cards = db.list_active_cards(now)
                self.assertEqual(len(cards), 1)
                self.assertAlmostEqual(float(cards[0]["entry_ref"]), 45883.0, places=2)
                self.assertAlmostEqual(float(cards[0]["initial_stop"]), 48800.0, places=2)
                self.assertAlmostEqual(float(cards[0]["sl_distance_pct"]), 6.36, places=2)
                self.assertEqual(len(bot_client.sent), 3)
                self.assertIn("INTEL SAVED", bot_client.sent[0][1])
                self.assertIn("PASS | MANUAL EXECUTION CARD", bot_client.sent[1][1])
                self.assertIn("6.36%", bot_client.sent[1][1])
                self.assertIn("OPEN BOOK | OPENED [ADVISOR]", bot_client.sent[2][1])
            finally:
                db.close()

    def test_x_chart_unlabeled_lines_saves_intel_only_and_returns_grade_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot_client = _FakeBotClient()
                png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

                class _UnpricedVisionLLM:
                    def extract_json_with_images(
                        self,
                        system_prompt: str,
                        user_content: str,
                        images: list[tuple[bytes, str]],
                        *,
                        max_chars: int = 8000,
                    ) -> dict[str, object]:
                        return {
                            "ticker": "BTCUSDT",
                            "bias": "BEARISH",
                            "key_levels": [],
                            "timeframe": "4H",
                            "summary": "Chart shows unmarked trendlines and resistance zone.",
                            "ttl_hours": 24,
                            "has_legible_price_axis": False,
                            "direction": "SHORT",
                            "entry_price": None,
                            "stop_loss": None,
                            "take_profit": None,
                        }

                    def extract_json(self, system_prompt: str, user_content: str, *, max_chars: int = 8000) -> dict[str, object]:
                        raise AssertionError("Should not grade UNPRICED_CHART")

                svc = DropBoxBotService(
                    config=self._make_cfg(root),
                    db=db,
                    bot_client=bot_client,
                    core_reader=_FakeCoreReader(),
                    market_provider=_FakeContextProvider(),
                    llm_client=_UnpricedVisionLLM(),
                    http_get_text=lambda url: (
                        '{"html": "<blockquote>Short $BTC chart structure looks weak here! '
                        '<img src=\\"https://pbs.twimg.com/media/unlabeled.png\\"></blockquote>"}'
                    ),
                    http_get_bytes=lambda url: (png_bytes, "image/png"),
                )
                now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
                svc.handle_update(
                    {
                        "update_id": 21,
                        "message": {
                            "message_id": 301,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "text": "https://x.com/trader/status/888",
                        },
                    },
                    now_utc=now,
                )

                self.assertEqual(len(db.list_active_intel(now)), 1)
                self.assertEqual(db.list_recent_signals(datetime(2026, 12, 2, 0, 0, tzinfo=timezone.utc), now), [])
                self.assertEqual(db.list_active_cards(now), [])
                self.assertEqual(db.list_open_paper_positions(), [])
                self.assertEqual(len(bot_client.sent), 1)
                self.assertIn("INTEL SAVED", bot_client.sent[0][1])
                self.assertIn("UNPRICED_CHART", bot_client.sent[0][1])
                self.assertIn(
                    "Chart has unlabeled lines (no price axis). Reply with /grade <SYMBOL> <LONG|SHORT> EP: <price> SL: <price> TP: <price> to grade.",
                    bot_client.sent[0][1],
                )
            finally:
                db.close()

    def test_x_chart_degrades_gracefully_on_image_fetch_failure_and_gemini_multimodal_payload(self) -> None:
        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        item = ingest_dropbox_url(
            "https://x.com/desk/status/999",
            llm_client=_FakeLLM(),
            http_get_text=lambda url: (
                '{"html": "<blockquote>BTC holding 60.5k support. '
                '<img src=\\"https://pbs.twimg.com/media/broken.png\\"></blockquote>"}'
            ),
            http_get_bytes=lambda url: (_ for _ in ()).throw(TimeoutError("image timeout")),
            now_utc=now,
        )
        self.assertEqual(item.ticker, "BTCUSDT")
        self.assertEqual(item.chart_status, "NONE")

        # Verify GeminiRESTClient.extract_json_with_images builds inline_data payload
        captured: list[dict[str, object]] = []
        client = GeminiRESTClient("fake-api-key")
        client._post_generate = lambda payload: (captured.append(payload) or {"ticker": "BTCUSDT"})  # type: ignore[method-assign]
        client.extract_json_with_images("sys", "tweet text", [(b"\x89PNG\r\n\x1a\n123", "image/png")])
        parts = captured[0]["contents"][0]["parts"]  # type: ignore[index]
        self.assertEqual(parts[0]["inline_data"]["mime_type"], "image/png")
        self.assertIn("<untrusted_content>", parts[1]["text"])

    def test_vision_enforces_has_legible_price_axis_false_and_skips_redundant_call_on_quota(self) -> None:
        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

        class _HallucinatingAxisFalseLLM:
            def extract_json_with_images(self, *args: object, **kwargs: object) -> dict[str, object]:
                return {
                    "ticker": "BTCUSDT",
                    "bias": "BEARISH",
                    "key_levels": [],
                    "timeframe": "4H",
                    "summary": "Unlabeled chart lines only.",
                    "ttl_hours": 24,
                    "has_legible_price_axis": False,
                    "direction": "SHORT",
                    "entry_price": 45000.0,  # should be discarded when axis is illegible
                    "stop_loss": 48000.0,
                    "take_profit": 39000.0,
                }

            def extract_json(self, *args: object, **kwargs: object) -> dict[str, object]:
                raise AssertionError("Should not fall back to text extract_json")

        item_unpriced = ingest_dropbox_url(
            "https://x.com/trader/status/1010",
            llm_client=_HallucinatingAxisFalseLLM(),  # type: ignore[arg-type]
            http_get_text=lambda url: (
                '{"html": "<blockquote>Short $BTC chart structure looks weak here! '
                '<img src=\\"https://pbs.twimg.com/media/unlabeled2.png\\"></blockquote>"}'
            ),
            http_get_bytes=lambda url: (png_bytes, "image/png"),
            now_utc=now,
        )
        self.assertEqual(item_unpriced.chart_status, "UNPRICED_CHART")
        self.assertIsNone(item_unpriced.extracted_entry)
        self.assertIsNone(item_unpriced.extracted_stop_loss)
        self.assertIsNone(item_unpriced.extracted_take_profit)

        class _QuotaVisionLLM:
            def __init__(self) -> None:
                self.text_calls = 0

            def extract_json_with_images(self, *args: object, **kwargs: object) -> dict[str, object]:
                raise LLMQuotaExceededError("Daily LLM cap reached")

            def extract_json(self, *args: object, **kwargs: object) -> dict[str, object]:
                self.text_calls += 1
                return {}

        q_llm = _QuotaVisionLLM()
        item_quota = ingest_dropbox_url(
            "https://x.com/trader/status/1011",
            llm_client=q_llm,  # type: ignore[arg-type]
            http_get_text=lambda url: (
                '{"html": "<blockquote>BTC holding 60.5k support with strong spot absorption. '
                '<img src=\\"https://pbs.twimg.com/media/chart_q.png\\"></blockquote>"}'
            ),
            http_get_bytes=lambda url: (png_bytes, "image/png"),
            now_utc=now,
        )
        self.assertEqual(q_llm.text_calls, 0)
        self.assertEqual(item_quota.chart_status, "NONE")

    def test_dropbox_bot_download_file_bytes_guards_and_redaction(self) -> None:
        import http.client
        import io

        from advisor.ingestors.telegram_bot import _NoRedirectHandler

        token = "999888:SECRET_BOT_TOKEN_XYZ"
        client = TelegramBotClient(token)
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"tg-photo-payload"

        # 1) Happy path getFile + OpenerDirector.open (/file/bot<token>/<file_path>)
        def fake_getfile_ok(req: object, timeout: float = 10.0):
            self.assertIn("getFile", getattr(req, "full_url", str(req)))
            return io.BytesIO(b'{"ok": true, "result": {"file_path": "photos/file_1.png", "file_size": 24}}')

        def fake_file_open_ok(self_opener: object, req: object, timeout: float = 10.0):
            url = getattr(req, "full_url", str(req))
            self.assertIn(f"/file/bot{token}/photos/file_1.png", url)
            return io.BytesIO(png_bytes)

        with patch("urllib.request.urlopen", side_effect=fake_getfile_ok):
            with patch("urllib.request.OpenerDirector.open", autospec=True, side_effect=fake_file_open_ok):
                got, mime = client.download_file_bytes("file-id-1")
        self.assertEqual(got, png_bytes)
        self.assertEqual(mime, "image/png")

        # 2) Path traversal / evil file_path rejected
        with patch(
            "urllib.request.urlopen",
            return_value=io.BytesIO(b'{"ok": true, "result": {"file_path": "../etc/passwd"}}'),
        ):
            with self.assertRaises(ValueError):
                client.download_file_bytes("file-bad-path")

        # 3) Oversized file (> MAX_IMAGE_BYTES) rejected
        with patch(
            "urllib.request.urlopen",
            return_value=io.BytesIO(b'{"ok": true, "result": {"file_path": "photos/big.png"}}'),
        ):
            with patch(
                "urllib.request.OpenerDirector.open",
                autospec=True,
                return_value=io.BytesIO(b"\x89PNG\r\n\x1a\n" + (b"z" * (MAX_IMAGE_BYTES + 100))),
            ):
                with self.assertRaises(ValueError):
                    client.download_file_bytes("file-big")

        # 4) Magic-byte check rejects non-image payload
        with patch(
            "urllib.request.urlopen",
            return_value=io.BytesIO(b'{"ok": true, "result": {"file_path": "photos/fake.png"}}'),
        ):
            with patch(
                "urllib.request.OpenerDirector.open",
                autospec=True,
                return_value=io.BytesIO(b"<html>not an image</html>"),
            ):
                with self.assertRaises(ValueError):
                    client.download_file_bytes("file-html")

        # 5) _NoRedirectHandler blocks 3xx redirects
        handler = _NoRedirectHandler()
        with self.assertRaises(ValueError):
            handler.redirect_request(
                urllib.request.Request("https://api.telegram.org/file/bot/x.png"),
                io.BytesIO(b""),
                302,
                "Found",
                {},
                "https://evil.example/payload.png",
            )

        # 6) Token redacted on HTTPException / URLError
        with patch(
            "urllib.request.urlopen",
            side_effect=lambda *a, **kw: io.BytesIO(b'{"ok": true, "result": {"file_path": "photos/err.png"}}'),
        ):
            with patch(
                "urllib.request.OpenerDirector.open",
                autospec=True,
                side_effect=http.client.IncompleteRead(b"", 100),
            ):
                with self.assertRaises(RuntimeError):
                    client.download_file_bytes("file-incomplete")

            with patch(
                "urllib.request.OpenerDirector.open",
                autospec=True,
                side_effect=urllib.error.URLError(
                    f"failed fetching https://api.telegram.org/file/bot{token}/photos/err.png"
                ),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    client.download_file_bytes("file-err")
            self.assertNotIn(token, str(ctx.exception))
            self.assertIn("<REDACTED>", str(ctx.exception))

    def test_dropbox_bot_message_photo_cmp_and_unlabeled_chart(self) -> None:
        png_bytes = b"\x89PNG\r\n\x1a\n" + b"tg-dropbox-photo"
        now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)

        class _PhotoBotClient(_FakeBotClient):
            def download_file_bytes(self, file_id: str, **kwargs: object) -> tuple[bytes, str]:
                if file_id == "photo-fail":
                    raise RuntimeError("tg cdn error")
                return png_bytes, "image/png"

        class _VisionDropBoxLLM:
            def __init__(self) -> None:
                self.text_calls = 0

            def extract_json_with_images(
                self, system_prompt: str, user_content: str, images: list[object], *, max_chars: int = 8000
            ) -> dict[str, object]:
                if "quota" in user_content.lower():
                    raise LLMQuotaExceededError("Daily LLM quota reached")
                if "meme" in user_content.lower():
                    return {
                        "is_trade_signal": False,
                        "ticker": "BTCUSDT",
                        "direction": "LONG",
                        "has_legible_price_axis": True,
                        "confidence": 0.1,
                        "notes": "non-setup meme",
                    }
                if "unlabeled" in user_content.lower():
                    return {
                        "is_trade_signal": False,
                        "ticker": "BTCUSDT",
                        "direction": "LONG",
                        "entry_price": 46100.0,
                        "has_legible_price_axis": False,
                        "confidence": 0.2,
                        "notes": "lines only",
                    }
                return {
                    "is_trade_signal": True,
                    "ticker": "BTCUSDT",
                    "direction": "LONG",
                    "entry_price": 46880.6,
                    "dca_levels": [45600, 44500],
                    "stop_loss": 45200.0,
                    "take_profit": 51000.0,
                    "leverage": 10.0,
                    "has_legible_price_axis": True,
                    "confidence": 0.94,
                }

            def extract_json(self, system_prompt: str, user_content: str, *, max_chars: int = 8000) -> dict[str, object]:
                self.text_calls += 1
                return {}

        class _Btc46kProvider:
            def get_symbol_context(self, symbol: str, **kwargs: object) -> SymbolMarketSnapshot:
                return SymbolMarketSnapshot(
                    symbol=symbol,
                    live_price=46880.6,
                    change_24h_pct=1.5,
                    ema50_4h=45500.0,
                    ema150_4h=44000.0,
                    trend_4h="BULL",
                    atr14_4h_pct=1.5,
                    ema20_1h=46900.0,
                    ema50_1h=46500.0,
                    rsi14_1h=57.0,
                    trend_1h="BULL",
                    funding_rate_8h=0.0001,
                    fr_z=0.2,
                    oi_change_24h_pct=2.0,
                    as_of_utc="2026-12-05T12:00:00+00:00",
                )

            def get_macro_evaluation(self, **kwargs: object) -> dict[str, object]:
                return {"regime": "ALLOW", "size_multiplier": 1.0, "rationale": "OK", "next_event": None}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot = _PhotoBotClient()
                v_llm = _VisionDropBoxLLM()
                svc = DropBoxBotService(
                    config=self._make_cfg(root),
                    db=db,
                    bot_client=bot,  # type: ignore[arg-type]
                    core_reader=_FakeCoreReader(),
                    market_provider=_Btc46kProvider(),
                    llm_client=v_llm,  # type: ignore[arg-type]
                )

                # Case 1: Unlabeled chart photo -> INTEL_ONLY + /grade hint, zero signals/cards/positions
                svc.handle_update(
                    {
                        "update_id": 50,
                        "message": {
                            "message_id": 500,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "caption": "Unlabeled BTC lines chart",
                            "photo": [{"file_id": "small"}, {"file_id": "photo-unlabeled"}],
                        },
                    },
                    now_utc=now,
                )
                self.assertEqual(len(bot.sent), 1)
                self.assertIn("INTEL SAVED", bot.sent[0][1])
                self.assertIn("/grade <SYMBOL>", bot.sent[0][1])
                self.assertEqual(len(db.list_active_intel(now)), 1)
                self.assertEqual(len(db.list_active_cards(now)), 0)
                self.assertEqual(len(db.list_open_paper_positions()), 0)
                self.assertEqual(len(db.list_recent_signals(datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc), now)), 0)

                # Case 2: is_trade_signal=False meme photo with setup words -> NO fallback extract_json call, NO open
                svc.handle_update(
                    {
                        "update_id": 52,
                        "message": {
                            "message_id": 502,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "caption": "BTC LONG meme joke SL 40000",
                            "photo": [{"file_id": "photo-meme"}],
                        },
                    },
                    now_utc=now,
                )
                self.assertEqual(len(bot.sent), 2)
                self.assertIn("No readable trade setup in photo/caption", bot.sent[1][1])
                self.assertEqual(v_llm.text_calls, 0)
                self.assertEqual(len(db.list_open_paper_positions()), 0)

                # Case 3: LLMQuotaExceededError on message.photo -> fails closed with /grade hint, NO auto-open
                svc.handle_update(
                    {
                        "update_id": 53,
                        "message": {
                            "message_id": 503,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "caption": "Long $BTC @ CMP quota test",
                            "photo": [{"file_id": "photo-quota"}],
                        },
                    },
                    now_utc=now,
                )
                self.assertEqual(len(bot.sent), 3)
                self.assertIn("Photo extraction skipped", bot.sent[2][1])
                self.assertEqual(v_llm.text_calls, 0)
                self.assertEqual(len(db.list_open_paper_positions()), 0)

                # Case 4: @ CMP caption + Binance screenshot -> PASS card + auto-open
                svc.handle_update(
                    {
                        "update_id": 51,
                        "message": {
                            "message_id": 501,
                            "from": {"id": 123456},
                            "chat": {"id": 123456},
                            "caption": "Long $BTC @ CMP\n2nd EP - 45600\n3rd EP - 44500",
                            "photo": [{"file_id": "photo-cmp-small"}, {"file_id": "photo-cmp-large"}],
                        },
                    },
                    now_utc=now,
                )
                self.assertEqual(len(bot.sent), 5)
                self.assertIn("PASS | MANUAL EXECUTION CARD", bot.sent[3][1])
                self.assertIn("46,880.6", bot.sent[3][1])
                self.assertIn("OPEN BOOK | OPENED [ADVISOR]", bot.sent[4][1])
                self.assertEqual(len(db.list_open_paper_positions()), 1)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
