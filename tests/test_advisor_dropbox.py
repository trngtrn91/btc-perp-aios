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
    _SafeRedirectHandler,
    _assert_safe_fetch_url,
    extract_urls,
    ingest_dropbox_url,
    validate_allowed_url,
)
from advisor.ingestors.telegram_bot import DropBoxBotService, TelegramBotClient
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

                # Authorized /grade command -> sends Manual Execution Card DM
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
                self.assertEqual(len(bot_client.sent), 1)
                self.assertIn("PASS | MANUAL EXECUTION CARD", bot_client.sent[0][1])

                # Authorized X link -> saves intel item and replies with confirmation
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
                self.assertEqual(len(bot_client.sent), 2)
                self.assertIn("INTEL SAVED", bot_client.sent[1][1])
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


if __name__ == "__main__":
    unittest.main()
