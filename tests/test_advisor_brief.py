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
            donchian24_high=62400.0 if symbol == "BTCUSDT" else 104.0,
            donchian24_low=59200.0 if symbol == "BTCUSDT" else 96.0,
            vah_7d=61800.0 if symbol == "BTCUSDT" else 102.5,
            val_7d=59800.0 if symbol == "BTCUSDT" else 97.5,
            poc_7d=60800.0 if symbol == "BTCUSDT" else 100.0,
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
    def __init__(self, *, active_risk_pct: float = 5.0, h1_tier: str = "NORMAL_5PCT") -> None:
        self.active_risk_pct = active_risk_pct
        self.h1_tier = h1_tier

    def load_snapshot(self, account_key: str = "v3.5-cta-core-h1", **kwargs: object) -> CoreStateSnapshot:
        is_primary = account_key in ("default", "v3.5-cta-core-h1")
        positions = (
            (
                CorePositionSnapshot(
                    symbol="BTCUSDT",
                    sleeve="CTA",
                    tier="CORE",
                    direction="LONG",
                    leverage=15.0,
                    entry=60000.0,
                    trail_stop=60400.0,
                    qty=0.03,
                    notional=1800.0,
                    risk_usdt=102.5,
                    margin_allocated_usdt=120.0,
                    unrealized_pnl_usdt=30.0,
                    legs_filled=2,
                    funding_pnl=1.25,
                    mark_price=61000.0,
                ),
            )
            if is_primary
            else ()
        )
        return CoreStateSnapshot(
            source="sqlite_ro",
            strategy_version="v3.5-cta-core-h1" if is_primary else account_key,
            mode="PAPER",
            equity_usdt=10250.0 if is_primary else 500.0,
            open_positions=positions,
            week_counts={},
            cb_locked=False,
            cb_reason=None,
            last_scan_utc="2026-12-02T12:00:00+00:00",
            macro_regime="ALLOW",
            active_risk_pct=self.active_risk_pct if is_primary else 1.5,
            h1_tier=self.h1_tier,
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
                    core_reader=_FakeCoreReader(active_risk_pct=5.0, h1_tier="NORMAL_5PCT"),
                    market_provider=_FakeContextProvider(fail_symbols={"LINKUSDT"}),
                    repo_root=Path(__file__).resolve().parent.parent,
                )
                payload = builder.build(now_utc=now, persist=False)
                self.assertEqual(payload.brief_date_ict, "2026-12-02")
                self.assertIn("📊 PRE-NYC BRIEF · 2026-12-02 19:15 ICT", payload.rendered_text)
                self.assertIn("Engine: v3.5-cta-core-h1 (PAPER · NORMAL_5PCT)", payload.rendered_text)
                # Exact 4 sections with crisp dividers, zero pipe tables, zero ACTIVE DROP-BOX INTEL
                self.assertIn("━━━━━━━━━━━━━━━━━━━━", payload.rendered_text)
                self.assertNotIn("|", payload.rendered_text)
                self.assertIn("1. MARKET ANALYSIS", payload.rendered_text)
                self.assertIn("2. THE PLAY", payload.rendered_text)
                self.assertIn("3. THE PLAN", payload.rendered_text)
                self.assertIn("4. CURRENT ENTRY", payload.rendered_text)
                self.assertNotIn("ACTIVE DROP-BOX INTEL", payload.rendered_text)
                self.assertNotIn("Fresh active SOL intel.", payload.rendered_text)
                self.assertNotIn("Expired stale ETH intel.", payload.rendered_text)

                # Section 1 bullets
                self.assertIn("• Macro Gate: ALLOW (1.0x)", payload.rendered_text)
                self.assertIn("↳ Next Tier-1: US NFP", payload.rendered_text)
                self.assertIn("• Trend (Core-6):", payload.rendered_text)
                self.assertIn("↳ Unavailable: LINKUSDT", payload.rendered_text)
                self.assertIn("• Spot vs. Perp ($12.50B OI):", payload.rendered_text)
                self.assertIn("↳ Basis:", payload.rendered_text)
                self.assertIn("↳ CB Prem:", payload.rendered_text)
                self.assertIn("↳ Short-Covering:", payload.rendered_text)
                self.assertIn("↳ Longs Rebuilding:", payload.rendered_text)
                self.assertIn("• 24h Signal Filter: 1 PASS / 1 REJECT (UNIVERSE_OUT_OF_SCOPE", payload.rendered_text)

                # Section 2 bullets & stacked coin cards
                self.assertIn("• Bias:", payload.rendered_text)
                self.assertIn("• Longs:", payload.rendered_text)
                self.assertIn("▸ BTCUSDT ·", payload.rendered_text)
                self.assertIn("• Short Fade:", payload.rendered_text)
                self.assertIn("• Short Break:", payload.rendered_text)
                self.assertIn("• Long Reclaim:", payload.rendered_text)

                # Section 3 bullets & capacity
                self.assertIn("• Active Trails:", payload.rendered_text)
                self.assertIn("• Next Entry Window:", payload.rendered_text)
                self.assertIn("15m lag", payload.rendered_text)
                self.assertIn("65 bps drift", payload.rendered_text)
                self.assertIn("• Risk & Capacity:", payload.rendered_text)
                self.assertIn("▸ Core H1 · $10k", payload.rendered_text)
                self.assertIn("▸ CTA S2 · $500", payload.rendered_text)
                self.assertIn("10.00% cap", payload.rendered_text)

                # Section 4 current entries
                self.assertIn("▸ [Core H1 · $10k]", payload.rendered_text)
                self.assertIn("BTCUSDT LONG · 15x (2/3 Legs)", payload.rendered_text)
                self.assertIn("• Avg Entry:", payload.rendered_text)
                self.assertIn("• Mark / uPnL:", payload.rendered_text)
                self.assertIn("• Size / Margin:", payload.rendered_text)
                self.assertIn("• Trail Stop:", payload.rendered_text)
                self.assertIn("▸ [CTA S2 · $500]", payload.rendered_text)
                self.assertIn("• Flat — 0/3 slots open ($500.00 available)", payload.rendered_text)
                self.assertIsNone(db.get_latest_brief())

                # On-demand header variant
                on_demand_text = builder.build(now_utc=now, persist=False, on_demand=True).rendered_text
                self.assertIn("📊 ON-DEMAND REPORT · 2026-12-02 19:15 ICT", on_demand_text)
                self.assertNotIn("📊 PRE-NYC BRIEF", on_demand_text)
                self.assertNotIn("|", on_demand_text)

                # BRAKE_2_5PCT switches H1 heat cap display from 10.00% to 5.00%
                builder_brake = PreNycBriefBuilder(
                    db=db,
                    core_reader=_FakeCoreReader(active_risk_pct=2.5, h1_tier="BRAKE_2_5PCT"),
                    market_provider=_FakeContextProvider(),
                    repo_root=Path(__file__).resolve().parent.parent,
                )
                brake_text = builder_brake.build(now_utc=now, persist=False).rendered_text
                self.assertIn("5.00% cap", brake_text)
                self.assertNotIn("10.00%", brake_text)

                for chunk in payload.chunks:
                    self.assertLessEqual(len(chunk), 4096)
            finally:
                db.close()

    def test_split_telegram_message_prefers_double_newline_and_caps_under_4096(self) -> None:
        paragraphs = [f"Paragraph {i:02d}\n" + ("x" * 900) for i in range(8)]
        long_text = "\n\n".join(paragraphs)
        chunks = split_telegram_message(long_text, max_len=3900)
        self.assertGreater(len(chunks), 1)
        for ch in chunks:
            self.assertLessEqual(len(ch), 3900)
            self.assertFalse(ch.endswith("Paragraph"))

        # Leading whitespace before \n\n must not emit empty chunks, and max_len < 1 raises ValueError
        ws_chunks = split_telegram_message("   \n\n" + ("a" * 4000), max_len=3900)
        self.assertTrue(all(len(c) > 0 for c in ws_chunks))
        with self.assertRaises(ValueError):
            split_telegram_message("hello", max_len=0)

    def test_market_context_computes_4h_donchian_and_7d_vp_levels(self) -> None:
        from advisor.market_context import MarketContextProvider
        from engine.models import Candle, FundingPoint, OpenInterestPoint

        now_ms = 1_796_200_000_000
        step_4h = 4 * 3600 * 1000
        candles_4h = [
            Candle(
                open_time_ms=now_ms - (170 - i) * step_4h,
                close_time_ms=now_ms - (170 - i) * step_4h + step_4h - 1,
                open=45000.0 + i * 10.0,
                high=45100.0 + i * 10.0,
                low=44900.0 + i * 10.0,
                close=45050.0 + i * 10.0,
                volume=1000.0 + i,
                taker_buy_volume=500.0,
            )
            for i in range(170)
        ]
        prov = MarketContextProvider(
            Path(__file__).resolve().parent.parent / "config" / "macro_calendar.json",
            klines_fetcher=lambda sym, interval, **kw: candles_4h if interval == "4h" else candles_4h[-60:],
            funding_fetcher=lambda sym, **kw: [FundingPoint(funding_time_ms=now_ms, funding_rate=0.0001)],
            oi_fetcher=lambda sym, **kw: [OpenInterestPoint(timestamp_ms=now_ms, open_interest=100.0, open_interest_value=1e6)],
            tickers_fetcher=lambda syms=None: {"BTCUSDT": {"last_price": 46700.0, "price_change_pct_24h": 1.2}},
        )
        snap = prov.get_symbol_context("BTCUSDT", now_utc=datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc))
        self.assertIsNotNone(snap.donchian24_high)
        self.assertIsNotNone(snap.donchian24_low)
        self.assertIsNotNone(snap.vah_7d)
        self.assertIsNotNone(snap.val_7d)
        self.assertGreater(snap.donchian24_high or 0.0, snap.donchian24_low or 0.0)
        self.assertGreaterEqual(snap.vah_7d or 0.0, snap.val_7d or 0.0)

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

                # Dry-run with persist=False leaves advisor_briefs completely empty
                r_nopersist = run_brief_once(
                    builder, db, bot, allowed_user_id="123456", send=False, now_utc=now, persist=False
                )
                self.assertEqual(r_nopersist["status"], "EPHEMERAL")
                self.assertIsNone(db.get_latest_brief())
                self.assertFalse(db.has_sent_brief("2026-12-02"))

                # send=True with persist=False sends DM without writing advisor_briefs
                r_send_nopersist = run_brief_once(
                    builder, db, bot, allowed_user_id="123456", send=True, now_utc=now, persist=False
                )
                self.assertEqual(r_send_nopersist["status"], "SENT")
                self.assertEqual(len(bot.sent), 1)
                self.assertIsNone(db.get_latest_brief())
                self.assertFalse(db.has_sent_brief("2026-12-02"))
                bot.sent.clear()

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

    def test_brief_warns_when_macro_calendar_coverage_under_14_days(self) -> None:
        class _ExpiringContextProvider(_FakeContextProvider):
            def calendar_coverage_days(self, now_utc: datetime | None = None) -> tuple[float | None, str | None]:
                _ = now_utc
                return 6.0, "2027-01-27"

        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            try:
                builder = PreNycBriefBuilder(
                    db=db,
                    core_reader=_FakeCoreReader(),
                    market_provider=_ExpiringContextProvider(),
                )
                payload = builder.build(now_utc=datetime(2027, 1, 21, 12, 15, tzinfo=timezone.utc))
                self.assertIn("Macro calendar coverage expires in 6d (2027-01-27)", payload.rendered_text)
            finally:
                db.close()

    def test_brief_includes_concise_attribution_line_when_counterfactual_exists(self) -> None:
        from advisor.models import ManualExecutionCard, ParsedSignal, PyramidLeg

        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            try:
                now = datetime(2026, 12, 2, 12, 15, tzinfo=timezone.utc)
                pass_id, _ = db.record_signal(
                    source_type="TELETHON",
                    source_chat_id="-10099",
                    source_chat_name="VIP Group",
                    source_message_id="m-pass-brief",
                    raw_text="ETH LONG",
                    parsed_signal=ParsedSignal(is_trade_signal=True, symbol="ETHUSDT", direction="LONG", confidence=0.9),
                    grade="PASS",
                    reject_reasons=[],
                    market_snapshot={"live_price": 3000.0},
                    created_at_utc=now - timedelta(hours=10),
                    expires_at_utc=now + timedelta(hours=10),
                )
                card = ManualExecutionCard(
                    card_id="card-brief-eth",
                    symbol="ETHUSDT",
                    tier="CORE",
                    direction="LONG",
                    entry_low=3000.0,
                    entry_high=3000.0,
                    entry_ref=3000.0,
                    initial_stop=2900.0,
                    sl_distance_pct=3.33,
                    atr14_pct=1.5,
                    suggested_leverage=10.0,
                    est_liq_price=2712.0,
                    equity_snapshot_usdt=10000.0,
                    risk_pct_applied=1.0,
                    macro_size_mult=1.0,
                    funding_size_mult=1.0,
                    risk_usdt=100.0,
                    full_notional_usdt=2000.0,
                    full_qty=0.666,
                    leg1_notional_usdt=1000.0,
                    leg1_qty=0.333,
                    leg1_margin_usdt=100.0,
                    pyramid_legs=(
                        PyramidLeg(1, 50, 3000.0, 0.333, 1000.0, 100.0),
                        PyramidLeg(2, 30, 3080.0, 0.195, 600.0, 60.0),
                        PyramidLeg(3, 20, 3160.0, 0.126, 400.0, 40.0),
                    ),
                    warnings=(),
                    gate_summary="OK",
                    source_label="VIP Group",
                    signal_tp_ref=None,
                    created_at_utc=now - timedelta(hours=10),
                    expires_at_utc=now + timedelta(hours=10),
                )
                db.record_manual_card(card, pass_id, "card")
                pos = db.approve_card_to_paper("card-brief-eth", fill_price=3000.0, opened_at_utc=now - timedelta(hours=10))
                db.close_paper_position(str(pos["position_id"]), exit_price=3300.0, closed_at_utc=now - timedelta(hours=1))

                sig_id, _ = db.record_signal(
                    source_type="TELETHON",
                    source_chat_id="-10099",
                    source_chat_name="VIP Group",
                    source_message_id="m-cf",
                    raw_text="BTC SHORT",
                    parsed_signal=ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="SHORT", confidence=0.9),
                    grade="REJECT",
                    reject_reasons=["COUNTER_TREND_4H_EMA"],
                    market_snapshot={"live_price": 95000.0},
                    created_at_utc=now - timedelta(hours=30),
                    expires_at_utc=now,
                )
                db.upsert_signal_counterfactual(
                    {
                        "signal_id": sig_id,
                        "symbol": "BTCUSDT",
                        "direction": "SHORT",
                        "entry_ref": 95000.0,
                        "initial_stop": 97000.0,
                        "reject_reasons_json": '["COUNTER_TREND_4H_EMA"]',
                        "signal_created_at_utc": (now - timedelta(hours=30)).isoformat().replace("+00:00", "Z"),
                        "eval_24h_price": 93000.0,
                        "eval_24h_r": 1.0,
                        "eval_24h_outcome": "WIN",
                        "status": "PENDING_72H",
                        "evaluated_at_utc": now.isoformat().replace("+00:00", "Z"),
                    }
                )
                builder = PreNycBriefBuilder(
                    db=db,
                    core_reader=_FakeCoreReader(),
                    market_provider=_FakeContextProvider(),
                )
                payload = builder.build(now_utc=now)
                self.assertIn("↳ Attribution: Top source VIP Group", payload.rendered_text)
                self.assertIn("Gate COUNTER_TREND_4H_EMA 24h +1.00R", payload.rendered_text)
                self.assertNotIn("|", payload.rendered_text)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
