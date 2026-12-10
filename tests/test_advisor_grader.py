from __future__ import annotations

import unittest
from datetime import datetime, timezone

from advisor.card_formatter import format_manual_card, format_reject_summary
from advisor.grader import grade_signal, normalize_symbol
from advisor.market_context import MarketContextProvider
from advisor.models import (
    CorePositionSnapshot,
    CoreStateSnapshot,
    ParsedSignal,
    SymbolMarketSnapshot,
)
from engine.models import Candle, FundingPoint, OpenInterestPoint
from pathlib import Path


def _market(
    symbol: str = "SOLUSDT",
    *,
    live_price: float = 100.0,
    ema50_4h: float = 105.0,
    ema150_4h: float = 95.0,
    atr14_4h_pct: float = 1.5,
    fr_z: float = 0.25,
) -> SymbolMarketSnapshot:
    return SymbolMarketSnapshot(
        symbol=symbol,
        live_price=live_price,
        change_24h_pct=2.1,
        ema50_4h=ema50_4h,
        ema150_4h=ema150_4h,
        trend_4h="BULL" if ema50_4h > ema150_4h else "BEAR",
        atr14_4h_pct=atr14_4h_pct,
        ema20_1h=live_price * 1.002,
        ema50_1h=live_price * 0.995,
        rsi14_1h=58.0,
        trend_1h="BULL",
        funding_rate_8h=0.0001,
        fr_z=fr_z,
        oi_change_24h_pct=3.4,
        as_of_utc="2026-12-02T12:00:00+00:00",
    )


def _core_state(
    *,
    equity_usdt: float = 10000.0,
    open_positions: tuple[CorePositionSnapshot, ...] = (),
    week_counts: dict[str, int] | None = None,
    cb_locked: bool = False,
    active_risk_pct: float = 5.0,
    h1_tier: str = "NORMAL_5PCT",
) -> CoreStateSnapshot:
    return CoreStateSnapshot(
        source="sqlite_ro",
        strategy_version="v3.5-cta-core-h1",
        mode="PAPER",
        equity_usdt=equity_usdt,
        open_positions=open_positions,
        week_counts=week_counts or {},
        cb_locked=cb_locked,
        cb_reason="DAILY_DD" if cb_locked else None,
        last_scan_utc="2026-12-02T12:00:00+00:00",
        macro_regime="ALLOW",
        active_risk_pct=active_risk_pct,
        h1_tier=h1_tier,
    )


def _macro(regime: str = "ALLOW") -> dict[str, object]:
    mult = 0.0 if regime == "HALT" else (0.5 if regime == "REDUCE" else 1.0)
    return {
        "regime": regime,
        "size_multiplier": mult,
        "rationale": f"Test macro {regime}",
        "next_event": None,
    }


class TestAdvisorGrader(unittest.TestCase):
    def test_normalize_symbol_variants(self) -> None:
        self.assertEqual(normalize_symbol("$BTC"), "BTCUSDT")
        self.assertEqual(normalize_symbol("eth/usdt"), "ETHUSDT")
        self.assertEqual(normalize_symbol("SOL-PERP"), "SOLUSDT")
        self.assertEqual(normalize_symbol("LINKUSDT.P"), "LINKUSDT")
        self.assertEqual(normalize_symbol("PEPE"), "PEPEUSDT")
        self.assertIsNone(normalize_symbol(""))

    def test_g0_ignored_and_g1_universe_reject(self) -> None:
        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        ignored = grade_signal(
            ParsedSignal(is_trade_signal=False, confidence=0.2),
            market=_market(),
            core_state=_core_state(),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
        )
        self.assertEqual(ignored.grade, "IGNORED")

        out_of_scope = grade_signal(
            ParsedSignal(
                is_trade_signal=True,
                raw_ticker="DOGE",
                symbol="DOGEUSDT",
                direction="LONG",
                confidence=0.95,
            ),
            market=_market("DOGEUSDT"),
            core_state=_core_state(),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
        )
        self.assertEqual(out_of_scope.grade, "REJECT")
        self.assertIn("UNIVERSE_OUT_OF_SCOPE", out_of_scope.reject_reasons)

    def test_pass_sizing_pyramid_and_card_footer(self) -> None:
        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        # Explicit SL 95.5 (4.5%) + H1 5.0% risk
        ev = grade_signal(
            ParsedSignal(
                is_trade_signal=True,
                raw_ticker="SOL",
                symbol="SOLUSDT",
                direction="LONG",
                entry_low=100.0,
                entry_high=100.0,
                stop_loss=95.5,
                take_profit=112.0,
                leverage=10.0,
                confidence=0.90,
            ),
            market=_market("SOLUSDT", live_price=100.0, atr14_4h_pct=1.5),
            core_state=_core_state(equity_usdt=10000.0, active_risk_pct=5.0),
            macro_eval=_macro("ALLOW"),
            source_label="Alpha Desk",
            now_utc=now,
        )
        self.assertEqual(ev.grade, "PASS")
        assert ev.card is not None
        card = ev.card
        # sl_dist = max(1.5%, 3*1.5%) = 4.5% -> 4.5 on 100.0
        self.assertAlmostEqual(card.initial_stop, 95.5, places=4)
        self.assertAlmostEqual(card.sl_distance_pct, 4.5, places=2)
        self.assertEqual(card.suggested_leverage, 10.0)
        self.assertAlmostEqual(card.risk_usdt, 500.0, places=2)
        # full_qty = 500 / (4.5 + 100 * 0.0013) = 500 / 4.63
        self.assertAlmostEqual(card.full_qty, 500.0 / 4.63, places=4)
        self.assertAlmostEqual(card.leg1_qty, card.full_qty * 0.50, places=4)
        self.assertEqual([l.allocation_pct for l in card.pyramid_legs], [50, 30, 20])
        self.assertAlmostEqual(card.pyramid_legs[1].price, 100.0 + 0.80 * 4.5, places=4)
        self.assertAlmostEqual(card.pyramid_legs[2].price, 100.0 + 1.60 * 4.5, places=4)

        rendered = format_manual_card(card)
        self.assertNotIn("|", rendered)
        self.assertIn("✅ PASS · MANUAL EXECUTION CARD", rendered)
        self.assertIn("Engine: v3.5-cta-core-h1 · Shared Pool", rendered)
        self.assertIn("━━━━━━━━━━━━━━━━━━━━", rendered)
        self.assertIn("1. SETUP & LEVELS", rendered)
        self.assertIn("• Pair: SOLUSDT · LONG · 10x ISOLATED", rendered)
        self.assertIn("• Entry: $100.00", rendered)
        self.assertIn("• Stop Loss: $95.50 (-4.50% · floor 1.50%)", rendered)
        self.assertIn("• Take Profit: $112.00 (+12.00% · 2.67R)", rendered)
        self.assertIn("• Est. Liq: $90.40 (-9.60%)", rendered)
        self.assertIn("2. POSITION SIZING (50 / 30 / 20)", rendered)
        self.assertIn("• Equity / Risk: $10,000.00 · $500.00 (5.00%)", rendered)
        self.assertIn("• Full Target:", rendered)
        self.assertIn("▸ Leg 1 (50%):", rendered)
        self.assertIn("▸ Leg 2 (30%):", rendered)
        self.assertIn("▸ Leg 3 (20%):", rendered)
        self.assertIn("• Risk Profile: Leg 1 = 0.50R · Full 3-Leg = 1.56R", rendered)
        self.assertIn("3. GATES & SOURCE", rendered)
        self.assertIn("• Gates: Core-6 ✓ · 4H EMA ✓ · Lev 10x ✓ · Macro ALLOW", rendered)
        self.assertIn("• Flow / Heat: fr_z +0.25 (1.0x) · Heat 5.00% / 10.00% cap", rendered)
        self.assertIn("• Warnings: None", rendered)
        self.assertIn("• Source: Alpha Desk · Expires 2026-12-03 12:00 UTC", rendered)
        self.assertIn("⚠️ ADVISORY ONLY — Verify mark price & isolated margin before submitting.", rendered)

    def test_g4_clamping_and_out_of_bounds_caller_leverage_and_5x_buffer_reject(self) -> None:
        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        # 1) Caller leverage 20x > smart_lev for 4.5% SL (14x) -> PASS & clamp down to 14x
        ev_clamp = grade_signal(
            ParsedSignal(
                is_trade_signal=True,
                symbol="SOLUSDT",
                direction="LONG",
                stop_loss=95.5,
                leverage=20.0,
                confidence=0.90,
            ),
            market=_market("SOLUSDT", live_price=100.0, atr14_4h_pct=1.5),
            core_state=_core_state(),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
        )
        self.assertEqual(ev_clamp.grade, "PASS")
        assert ev_clamp.card is not None
        self.assertEqual(ev_clamp.card.suggested_leverage, 14.0)
        self.assertTrue(any("LEVERAGE_CLAMPED" in w for w in ev_clamp.warnings))

        # 2) Caller leverage 50x (outside [5, 20]) -> NEVER reject, ignore and use smart_lev + warning
        ev_oob = grade_signal(
            ParsedSignal(
                is_trade_signal=True,
                symbol="SOLUSDT",
                direction="LONG",
                stop_loss=95.5,
                leverage=50.0,
                confidence=0.90,
            ),
            market=_market("SOLUSDT", live_price=100.0, atr14_4h_pct=1.5),
            core_state=_core_state(),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
        )
        self.assertEqual(ev_oob.grade, "PASS")
        assert ev_oob.card is not None
        self.assertEqual(ev_oob.card.suggested_leverage, 14.0)
        self.assertTrue(any("CALLER_LEVERAGE_IGNORED" in w for w in ev_oob.warnings))

        # 3) Wide explicit SL 15% >= 13.72% -> REJECT STOP_EXCEEDS_5X_LIQ_BUFFER
        ev_wide = grade_signal(
            ParsedSignal(
                is_trade_signal=True,
                symbol="SOLUSDT",
                direction="LONG",
                stop_loss=85.0,
                leverage=5.0,
                confidence=0.90,
            ),
            market=_market("SOLUSDT", live_price=100.0, atr14_4h_pct=5.0),
            core_state=_core_state(),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
        )
        self.assertEqual(ev_wide.grade, "REJECT")
        self.assertIn("STOP_EXCEEDS_5X_LIQ_BUFFER", ev_wide.reject_reasons)

    def test_g5_crowded_funding_0_5x_throttle_vs_counter_crowding_1_0x(self) -> None:
        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        # Same-direction crowded LONG (fr_z >= +1.5) -> PASS with 0.5x risk and tag
        ev_crowded = grade_signal(
            ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="LONG", stop_loss=57300.0, confidence=0.9),
            market=_market("BTCUSDT", live_price=60000.0, ema50_4h=61000.0, ema150_4h=59000.0, fr_z=1.8),
            core_state=_core_state(equity_usdt=10000.0, active_risk_pct=5.0),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
        )
        self.assertEqual(ev_crowded.grade, "PASS")
        assert ev_crowded.card is not None
        self.assertEqual(ev_crowded.card.funding_size_mult, 0.5)
        self.assertAlmostEqual(ev_crowded.card.risk_usdt, 250.0, places=2)
        self.assertIn("CROWDED_FUNDING_0.5X", ev_crowded.warnings)

        # Counter-crowding LONG when fr_z <= -1.5 -> 1.0x risk, no crowding tag
        ev_counter = grade_signal(
            ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="LONG", stop_loss=57300.0, confidence=0.9),
            market=_market("BTCUSDT", live_price=60000.0, ema50_4h=61000.0, ema150_4h=59000.0, fr_z=-1.8),
            core_state=_core_state(equity_usdt=10000.0, active_risk_pct=5.0),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
        )
        self.assertEqual(ev_counter.grade, "PASS")
        assert ev_counter.card is not None
        self.assertEqual(ev_counter.card.funding_size_mult, 1.0)
        self.assertAlmostEqual(ev_counter.card.risk_usdt, 500.0, places=2)
        self.assertNotIn("CROWDED_FUNDING_0.5X", ev_counter.warnings)

    def test_non_short_circuit_rejects_and_portfolio_caps(self) -> None:
        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        # Counter-trend + stale entry + macro HALT + CB locked + slot cap (valid stop side so G5-G7 run)
        existing = tuple(
            CorePositionSnapshot(
                symbol=s,
                sleeve="CTA",
                tier="CORE",
                direction="LONG",
                leverage=10.0,
                entry=100.0,
                trail_stop=95.0,
                qty=1.0,
                notional=100.0,
                risk_usdt=200.0,
                margin_allocated_usdt=10.0,
            )
            for s in ("BTCUSDT", "ETHUSDT", "BNBUSDT")
        )
        ev = grade_signal(
            ParsedSignal(
                is_trade_signal=True,
                symbol="SOLUSDT",
                direction="LONG",
                entry_low=120.0,  # >5% away from 100.0
                entry_high=120.0,
                stop_loss=114.0,  # valid stop side (< 120.0)
                confidence=0.9,
            ),
            market=_market("SOLUSDT", live_price=100.0, ema50_4h=90.0, ema150_4h=105.0),
            core_state=_core_state(
                equity_usdt=10000.0,
                open_positions=existing,
                week_counts={"2026-W49": 5},
                cb_locked=True,
            ),
            macro_eval=_macro("HALT"),
            source_label="Test",
            now_utc=now,
        )
        self.assertEqual(ev.grade, "REJECT")
        for expected_code in (
            "STALE_OR_DISLOCATED_ENTRY",
            "COUNTER_TREND_4H_EMA",
            "MACRO_BLACKOUT_HALT",
            "ENGINE_CIRCUIT_BREAKER_LOCKED",
            "PORTFOLIO_SLOT_OR_WEEKLY_CAP",
        ):
            self.assertIn(expected_code, ev.reject_reasons)
        self.assertIn("REJECT", format_reject_summary(ev))

        # Verify dynamic H1 10.00% heat cap blocks when 3 * 200 + 500 = 1100 (11.0% > 10.0%)
        ev_heat = grade_signal(
            ParsedSignal(is_trade_signal=True, symbol="SOLUSDT", direction="LONG", stop_loss=95.5, confidence=0.9),
            market=_market("SOLUSDT", live_price=100.0, ema50_4h=105.0, ema150_4h=95.0),
            core_state=_core_state(equity_usdt=10000.0, open_positions=existing, active_risk_pct=5.0),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
        )
        self.assertEqual(ev_heat.grade, "REJECT")
        self.assertIn("SAME_DIR_HEAT_CAP_EXCEEDED", ev_heat.reject_reasons)

    def test_market_context_provider_computes_indicators_and_caches(self) -> None:
        calls = {"klines": 0, "tickers": 0}
        now_ms = 1_796_200_000_000

        def fake_klines(symbol: str, interval: str, days: int = 35, market: str = "perp", end_time_ms: int | None = None) -> list[Candle]:
            calls["klines"] += 1
            count = 170 if interval == "4h" else 60
            step = 4 * 3600 * 1000 if interval == "4h" else 3600 * 1000
            out: list[Candle] = []
            for i in range(count):
                px = 60000.0 + i * 25.0
                open_ms = now_ms - (count - i) * step
                out.append(
                    Candle(
                        open_time_ms=open_ms,
                        close_time_ms=open_ms + step - 1,
                        open=px - 10.0,
                        high=px + 50.0,
                        low=px - 50.0,
                        close=px,
                        volume=1000.0,
                        taker_buy_volume=600.0,
                    )
                )
            return out

        def fake_funding(symbol: str, days: int = 35, end_time_ms: int | None = None) -> list[FundingPoint]:
            return [
                FundingPoint(funding_time_ms=now_ms - (20 - i) * 8 * 3600 * 1000, funding_rate=0.0001)
                for i in range(20)
            ]

        def fake_oi(symbol: str, period: str = "1h", limit: int = 48) -> list[OpenInterestPoint]:
            return [
                OpenInterestPoint(timestamp_ms=now_ms - (30 - i) * 3600 * 1000, open_interest=100.0 + i, open_interest_value=1000000.0 + i * 10000.0)
                for i in range(30)
            ]

        def fake_tickers(symbols: list[str] | None = None) -> dict[str, dict[str, float]]:
            calls["tickers"] += 1
            return {"BTCUSDT": {"last_price": 64300.0, "price_change_pct_24h": 2.5}}

        clock = {"t": 100.0}
        provider = MarketContextProvider(
            Path(__file__).resolve().parent.parent / "config" / "macro_calendar.json",
            klines_fetcher=fake_klines,
            funding_fetcher=fake_funding,
            oi_fetcher=fake_oi,
            tickers_fetcher=fake_tickers,
            time_fn=lambda: clock["t"],
        )
        snap1 = provider.get_symbol_context("BTCUSDT", now_utc=datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc))
        self.assertEqual(snap1.trend_4h, "BULL")
        self.assertEqual(snap1.trend_1h, "BULL")
        self.assertGreater(snap1.atr14_4h_pct, 0.0)
        self.assertEqual(snap1.live_price, 64300.0)
        self.assertIsNotNone(snap1.oi_change_24h_pct)
        self.assertEqual(calls["klines"], 2)

        # Cached within TTL
        snap2 = provider.get_symbol_context("BTCUSDT", now_utc=datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc))
        self.assertEqual(snap1, snap2)
        self.assertEqual(calls["klines"], 2)

    def test_combined_core_and_advisor_open_book_guard(self) -> None:
        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)

        # 1) Duplicate open symbol in Advisor Open Book blocks new signal even when Core is empty
        advisor_open_btc = [
            {
                "position_id": "pos-btcusdt-1",
                "symbol": "BTCUSDT",
                "direction": "LONG",
                "status": "OPEN",
                "risk_usdt": 100.0,
            }
        ]
        ev_dup = grade_signal(
            ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="LONG", stop_loss=57300.0, confidence=0.9),
            market=_market("BTCUSDT", live_price=60000.0, ema50_4h=61000.0, ema150_4h=59000.0),
            core_state=_core_state(equity_usdt=10000.0),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
            advisor_open_positions=advisor_open_btc,
        )
        self.assertEqual(ev_dup.grade, "REJECT")
        self.assertIn("DUPLICATE_OPEN_POSITION", ev_dup.reject_reasons)

        # 2) Combined Core CTA + open Core-6 Advisor positions fill max_concurrent=3 for non-priority SOLUSDT
        core_two = tuple(
            CorePositionSnapshot(
                symbol=s,
                sleeve="CTA",
                tier="CORE",
                direction="SHORT",
                leverage=10.0,
                entry=100.0,
                trail_stop=105.0,
                qty=1.0,
                notional=100.0,
                risk_usdt=100.0,
                margin_allocated_usdt=10.0,
            )
            for s in ("ETHUSDT", "BNBUSDT")
        )
        advisor_one = [
            {
                "position_id": "pos-xrpusdt-1",
                "symbol": "XRPUSDT",
                "direction": "SHORT",
                "status": "OPEN",
                "risk_usdt": 100.0,
            }
        ]
        ev_slot = grade_signal(
            ParsedSignal(is_trade_signal=True, symbol="SOLUSDT", direction="LONG", stop_loss=95.5, confidence=0.9),
            market=_market("SOLUSDT", live_price=100.0, ema50_4h=105.0, ema150_4h=95.0),
            core_state=_core_state(equity_usdt=10000.0, open_positions=core_two),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
            advisor_open_positions=advisor_one,
        )
        self.assertEqual(ev_slot.grade, "REJECT")
        self.assertIn("PORTFOLIO_SLOT_OR_WEEKLY_CAP", ev_slot.reject_reasons)

        # Priority major BTCUSDT still gets burst slot (+1 -> 4) when total open_core=3 and opposite-dir heat=0
        ev_burst = grade_signal(
            ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="LONG", stop_loss=57300.0, confidence=0.9),
            market=_market("BTCUSDT", live_price=60000.0, ema50_4h=61000.0, ema150_4h=59000.0),
            core_state=_core_state(equity_usdt=10000.0, open_positions=core_two),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
            advisor_open_positions=advisor_one,
        )
        self.assertEqual(ev_burst.grade, "PASS")

        # 3) Combined Core + Advisor same-dir risk_usdt > dynamic H1 heat cap triggers SAME_DIR_HEAT_CAP_EXCEEDED,
        # while closed Advisor rows (status != 'OPEN') and opposite-direction rows are ignored.
        core_long_one = (
            CorePositionSnapshot(
                symbol="ETHUSDT",
                sleeve="CTA",
                tier="CORE",
                direction="LONG",
                leverage=10.0,
                entry=3000.0,
                trail_stop=2850.0,
                qty=1.0,
                notional=3000.0,
                risk_usdt=250.0,
                margin_allocated_usdt=300.0,
            ),
        )
        advisor_heat = [
            {
                "position_id": "pos-bnb-long",
                "symbol": "BNBUSDT",
                "direction": "LONG",
                "status": "OPEN",
                "risk_usdt": 300.0,
            },
            {
                "position_id": "pos-xrp-closed",
                "symbol": "XRPUSDT",
                "direction": "LONG",
                "status": "CLOSED_MANUAL",
                "risk_usdt": 500.0,
            },
            {
                "position_id": "pos-link-short",
                "symbol": "LINKUSDT",
                "direction": "SHORT",
                "status": "OPEN",
                "risk_usdt": 200.0,
            },
        ]
        # NORMAL_5PCT (cap 10.00% = $1000): 250 + 300 + 500 = 1050 (10.50% > 10.00%) -> REJECT
        ev_heat = grade_signal(
            ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="LONG", stop_loss=57300.0, confidence=0.9),
            market=_market("BTCUSDT", live_price=60000.0, ema50_4h=61000.0, ema150_4h=59000.0),
            core_state=_core_state(equity_usdt=10000.0, open_positions=core_long_one, active_risk_pct=5.0),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
            advisor_open_positions=advisor_heat,
        )
        self.assertEqual(ev_heat.grade, "REJECT")
        self.assertIn("SAME_DIR_HEAT_CAP_EXCEEDED", ev_heat.reject_reasons)

        # If BNBUSDT LONG is only 250 risk (250 + 250 + 500 = 1000 = 10.00%), BTCUSDT LONG passes
        advisor_heat_ok = [
            {
                "position_id": "pos-bnb-long",
                "symbol": "BNBUSDT",
                "direction": "LONG",
                "status": "OPEN",
                "risk_usdt": 250.0,
            },
            {
                "position_id": "pos-xrp-closed",
                "symbol": "XRPUSDT",
                "direction": "LONG",
                "status": "CLOSED_MANUAL",
                "risk_usdt": 500.0,
            },
        ]
        ev_heat_ok = grade_signal(
            ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="LONG", stop_loss=57300.0, confidence=0.9),
            market=_market("BTCUSDT", live_price=60000.0, ema50_4h=61000.0, ema150_4h=59000.0),
            core_state=_core_state(equity_usdt=10000.0, open_positions=core_long_one, active_risk_pct=5.0),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
            advisor_open_positions=advisor_heat_ok,
        )
        self.assertEqual(ev_heat_ok.grade, "PASS")

    def test_explicit_short_levels_inverted_stop_side_and_brake_heat_cap(self) -> None:
        from advisor.ingestors.signal_extractor import extract_trade_signal

        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        bear_btc = _market("BTCUSDT", live_price=46600.0, ema50_4h=47000.0, ema150_4h=49000.0, atr14_4h_pct=1.4)

        # 1) /grade with explicit EP, SL, TP -> SL% = (48800-46600)/46600 = 4.72% -> PASS
        for cmd_text in (
            "BTCUSDT SHORT EP: 46600, SL: 48800, TP: 38500",
            "BTCUSDT SHORT entry=46600 sl=48800 tp=38500",
            "Shorting $BTC now. SL: $48.8K, TP: $38.5K",
        ):
            parsed = extract_trade_signal(cmd_text)
            ev = grade_signal(
                parsed,
                market=bear_btc,
                core_state=_core_state(equity_usdt=10000.0),
                macro_eval=_macro("ALLOW"),
                source_label="Drop-Box",
                now_utc=now,
            )
            self.assertEqual(ev.grade, "PASS", cmd_text)
            assert ev.card is not None
            self.assertAlmostEqual(ev.card.entry_ref, 46600.0, places=2)
            self.assertAlmostEqual(ev.card.initial_stop, 48800.0, places=2)
            self.assertAlmostEqual(ev.card.sl_distance_pct, 4.72, places=2)
            self.assertAlmostEqual(ev.card.signal_tp_ref or 0.0, 38500.0, places=2)

        # 2) Inverted stop: SHORT with sl=38500 <= entry=46600 -> rejects immediately with INVALID_STOP_SIDE
        ev_inv_short = grade_signal(
            ParsedSignal(
                is_trade_signal=True,
                symbol="BTCUSDT",
                direction="SHORT",
                entry_low=46600.0,
                entry_high=46600.0,
                stop_loss=38500.0,
                confidence=0.95,
            ),
            market=bear_btc,
            core_state=_core_state(equity_usdt=10000.0),
            macro_eval=_macro("ALLOW"),
            source_label="Drop-Box",
            now_utc=now,
        )
        self.assertEqual(ev_inv_short.grade, "REJECT")
        self.assertEqual(ev_inv_short.reject_reasons, ("INVALID_STOP_SIDE",))

        # Inverted LONG stop: stop_loss >= entry_ref -> INVALID_STOP_SIDE
        ev_inv_long = grade_signal(
            ParsedSignal(
                is_trade_signal=True,
                symbol="BTCUSDT",
                direction="LONG",
                entry_low=46600.0,
                entry_high=46600.0,
                stop_loss=48800.0,
                confidence=0.95,
            ),
            market=_market("BTCUSDT", live_price=46600.0, ema50_4h=47000.0, ema150_4h=45000.0),
            core_state=_core_state(equity_usdt=10000.0),
            macro_eval=_macro("ALLOW"),
            source_label="Drop-Box",
            now_utc=now,
        )
        self.assertEqual(ev_inv_long.grade, "REJECT")
        self.assertEqual(ev_inv_long.reject_reasons, ("INVALID_STOP_SIDE",))

        # 3) BRAKE_2_5PCT -> active_risk_pct=2.5 -> max_same_dir_heat=5.00%
        core_brake_existing = (
            CorePositionSnapshot(
                symbol="ETHUSDT",
                sleeve="CTA",
                tier="CORE",
                direction="SHORT",
                leverage=10.0,
                entry=3000.0,
                trail_stop=3150.0,
                qty=1.0,
                notional=3000.0,
                risk_usdt=300.0,  # 3.0% + 2.5% candidate = 5.5% > 5.00%
                margin_allocated_usdt=300.0,
            ),
        )
        ev_brake_rej = grade_signal(
            ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="SHORT", stop_loss=48800.0, confidence=0.9),
            market=bear_btc,
            core_state=_core_state(
                equity_usdt=10000.0,
                open_positions=core_brake_existing,
                active_risk_pct=2.5,
                h1_tier="BRAKE_2_5PCT",
            ),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
        )
        self.assertEqual(ev_brake_rej.grade, "REJECT")
        self.assertIn("SAME_DIR_HEAT_CAP_EXCEEDED", ev_brake_rej.reject_reasons)
        self.assertTrue(any("5.00%" in g.detail for g in ev_brake_rej.gate_results if g.gate_id == "G7_HEAT"))

        # 2.5% existing + 2.5% candidate = 5.00% <= 5.00% -> PASS
        core_brake_ok = (
            CorePositionSnapshot(
                symbol="ETHUSDT",
                sleeve="CTA",
                tier="CORE",
                direction="SHORT",
                leverage=10.0,
                entry=3000.0,
                trail_stop=3150.0,
                qty=1.0,
                notional=3000.0,
                risk_usdt=250.0,
                margin_allocated_usdt=300.0,
            ),
        )
        ev_brake_pass = grade_signal(
            ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="SHORT", stop_loss=48800.0, confidence=0.9),
            market=bear_btc,
            core_state=_core_state(
                equity_usdt=10000.0,
                open_positions=core_brake_ok,
                active_risk_pct=2.5,
                h1_tier="BRAKE_2_5PCT",
            ),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
        )
        self.assertEqual(ev_brake_pass.grade, "PASS")
        assert ev_brake_pass.card is not None
        self.assertAlmostEqual(ev_brake_pass.card.risk_pct_applied, 2.5, places=2)
        self.assertIn("5.00%", ev_brake_pass.card.gate_summary)

        # resolve_h1_risk_and_heat handles BRAKE_2_5PCT even with default active_risk_pct=5.0
        from advisor.grader import resolve_h1_risk_and_heat
        r_pct, h_cap = resolve_h1_risk_and_heat(_core_state(h1_tier="BRAKE_2_5PCT"))
        self.assertEqual((r_pct, h_cap), (2.5, 5.0))

    def test_out_of_scope_typo_stop_and_grade_btc_short_pass(self) -> None:
        from advisor.ingestors.signal_extractor import extract_signal_from_text_and_image

        now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        # 1) Non-Core-6 symbol with caption stop typo: Long woo @ 0.00850, Stops 0.0767
        woo_sig = ParsedSignal(
            is_trade_signal=True,
            raw_ticker="woo",
            symbol="WOOUSDT",
            direction="LONG",
            entry_low=0.00850,
            entry_high=0.00850,
            stop_loss=0.0767,
            confidence=0.9,
        )
        ev_woo = grade_signal(
            woo_sig,
            market=_market("WOOUSDT", live_price=0.00850),
            core_state=_core_state(),
            macro_eval=_macro("ALLOW"),
            source_label="TG:Group",
            now_utc=now,
        )
        self.assertEqual(ev_woo.grade, "REJECT")
        self.assertIn("UNIVERSE_OUT_OF_SCOPE", ev_woo.reject_reasons)
        self.assertIn("INVALID_STOP_SIDE", ev_woo.reject_reasons)

        # 2) /grade BTCUSDT SHORT EP: 46600, SL: 48800, TP: 38500 -> SL% = 4.72%, PASS
        parsed_short = extract_signal_from_text_and_image(
            "/grade BTCUSDT SHORT EP: 46600, SL: 48800, TP: 38500",
            image_bytes=None,
            mime_type=None,
        )
        self.assertEqual(parsed_short.symbol, "BTCUSDT")
        self.assertEqual(parsed_short.direction, "SHORT")
        self.assertEqual(parsed_short.entry_low, 46600.0)
        self.assertEqual(parsed_short.stop_loss, 48800.0)
        self.assertEqual(parsed_short.take_profit, 38500.0)

        bear_btc = _market(
            "BTCUSDT",
            live_price=46600.0,
            ema50_4h=45000.0,
            ema150_4h=47500.0,
            atr14_4h_pct=2.5,
            fr_z=0.1,
        )
        ev_short = grade_signal(
            parsed_short,
            market=bear_btc,
            core_state=_core_state(equity_usdt=10000.0),
            macro_eval=_macro("ALLOW"),
            source_label="DropBox:/grade",
            now_utc=now,
        )
        self.assertEqual(ev_short.grade, "PASS")
        assert ev_short.card is not None
        self.assertAlmostEqual(ev_short.card.sl_distance_pct, 4.72, places=2)

    def test_mandatory_sl_noise_floor_optional_tp_and_notional_cap(self) -> None:
        now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)

        # 1) Omitted or non-positive SL -> NEEDS_SL (MISSING_STOP_LOSS), never 3*ATR fallback
        for bad_sl in (None, 0.0, -10.0):
            ev_missing = grade_signal(
                ParsedSignal(
                    is_trade_signal=True,
                    symbol="SOLUSDT",
                    direction="LONG",
                    entry_low=100.0,
                    entry_high=100.0,
                    stop_loss=bad_sl,
                    take_profit=115.0,
                    confidence=0.92,
                ),
                market=_market("SOLUSDT", live_price=100.0, atr14_4h_pct=1.5),
                core_state=_core_state(equity_usdt=10000.0),
                macro_eval=_macro("ALLOW"),
                source_label="Drop-Box",
                now_utc=now,
            )
            self.assertEqual(ev_missing.grade, "NEEDS_SL")
            self.assertEqual(ev_missing.reject_reasons, ("MISSING_STOP_LOSS",))
            self.assertIsNone(ev_missing.card)

        # 2) Noise floor: 1.13% SL in 15.42% ATR volatility -> REJECT STOP_TOO_TIGHT_NOISE
        ev_atr_noise = grade_signal(
            ParsedSignal(
                is_trade_signal=True,
                symbol="SOLUSDT",
                direction="LONG",
                entry_low=100.0,
                entry_high=100.0,
                stop_loss=98.87,
                confidence=0.92,
            ),
            market=_market("SOLUSDT", live_price=100.0, atr14_4h_pct=15.42),
            core_state=_core_state(equity_usdt=10000.0),
            macro_eval=_macro("ALLOW"),
            source_label="Drop-Box",
            now_utc=now,
        )
        self.assertEqual(ev_atr_noise.grade, "REJECT")
        self.assertIn("STOP_TOO_TIGHT_NOISE", ev_atr_noise.reject_reasons)

        # 1.0% SL in 1.5% ATR (< 1.50% floor) -> REJECT STOP_TOO_TIGHT_NOISE
        ev_min_noise = grade_signal(
            ParsedSignal(
                is_trade_signal=True,
                symbol="SOLUSDT",
                direction="LONG",
                entry_low=100.0,
                entry_high=100.0,
                stop_loss=99.0,
                confidence=0.92,
            ),
            market=_market("SOLUSDT", live_price=100.0, atr14_4h_pct=1.5),
            core_state=_core_state(equity_usdt=10000.0),
            macro_eval=_macro("ALLOW"),
            source_label="Drop-Box",
            now_utc=now,
        )
        self.assertEqual(ev_min_noise.grade, "REJECT")
        self.assertIn("STOP_TOO_TIGHT_NOISE", ev_min_noise.reject_reasons)

        # 3) 2.0% SL in 1.5% ATR with take_profit=None -> PASS + NO_TP_TRAILING_ONLY warning + <=1.5x equity notional cap
        ev_cap = grade_signal(
            ParsedSignal(
                is_trade_signal=True,
                symbol="SOLUSDT",
                direction="LONG",
                entry_low=100.0,
                entry_high=100.0,
                stop_loss=98.0,
                take_profit=None,
                confidence=0.92,
            ),
            market=_market("SOLUSDT", live_price=100.0, atr14_4h_pct=1.5),
            core_state=_core_state(equity_usdt=10000.0, active_risk_pct=5.0),
            macro_eval=_macro("ALLOW"),
            source_label="Drop-Box",
            now_utc=now,
        )
        self.assertEqual(ev_cap.grade, "PASS")
        self.assertIn("NO_TP_TRAILING_ONLY", ev_cap.warnings)
        assert ev_cap.card is not None
        self.assertIsNone(ev_cap.card.signal_tp_ref)
        self.assertIn("NO_TP_TRAILING_ONLY", ev_cap.card.warnings)
        self.assertLessEqual(ev_cap.card.full_notional_usdt, 15000.0)
        self.assertLessEqual(ev_cap.card.leg1_notional_usdt, 7500.0)
        self.assertAlmostEqual(ev_cap.card.full_notional_usdt, 15000.0, places=2)
        self.assertAlmostEqual(ev_cap.card.leg1_notional_usdt, 7500.0, places=2)
        self.assertIn("• Take Profit: Trailing Only (No fixed TP)", format_manual_card(ev_cap.card))

        # 4) Missing SL when G2 (stale/dislocated entry) or G3 (counter-trend 4H EMA) already failed -> REJECT (not NEEDS_SL)
        ev_counter_missing_sl = grade_signal(
            ParsedSignal(
                is_trade_signal=True,
                symbol="SOLUSDT",
                direction="SHORT",
                entry_low=110.0,  # >5% from live 100.0 (G2 fail) + counter-trend vs BULL 4H EMA (G3 fail)
                entry_high=110.0,
                stop_loss=None,
                confidence=0.92,
            ),
            market=_market("SOLUSDT", live_price=100.0, ema50_4h=105.0, ema150_4h=95.0, atr14_4h_pct=1.5),
            core_state=_core_state(equity_usdt=10000.0),
            macro_eval=_macro("ALLOW"),
            source_label="Drop-Box",
            now_utc=now,
        )
        self.assertEqual(ev_counter_missing_sl.grade, "REJECT")
        self.assertIn("STALE_OR_DISLOCATED_ENTRY", ev_counter_missing_sl.reject_reasons)
        self.assertIn("COUNTER_TREND_4H_EMA", ev_counter_missing_sl.reject_reasons)
        self.assertIn("MISSING_STOP_LOSS", ev_counter_missing_sl.reject_reasons)

    def test_manual_card_zone_entry_and_clean_url_source_label(self) -> None:
        now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
        ev_zone = grade_signal(
            ParsedSignal(
                is_trade_signal=True,
                symbol="SOLUSDT",
                direction="LONG",
                entry_low=99.5,
                entry_high=100.5,
                stop_loss=95.0,
                take_profit=110.0,
                confidence=0.92,
            ),
            market=_market("SOLUSDT", live_price=100.0, atr14_4h_pct=1.5),
            core_state=_core_state(equity_usdt=10000.0, active_risk_pct=5.0),
            macro_eval=_macro("ALLOW"),
            source_label="Drop-Box X (https://x.com/AlphaTrader/status/18650012345?s=46&t=longTrackingTokenXYZ)",
            now_utc=now,
        )
        self.assertEqual(ev_zone.grade, "PASS")
        assert ev_zone.card is not None
        rendered_x = format_manual_card(ev_zone.card)
        self.assertIn("• Entry: $99.50 – $100.50 (Ref: $100.00)", rendered_x)
        self.assertNotIn("?s=46", rendered_x)
        self.assertNotIn("longTrackingTokenXYZ", rendered_x)
        self.assertIn("@AlphaTrader", rendered_x)

        ev_yt = grade_signal(
            ParsedSignal(
                is_trade_signal=True,
                symbol="SOLUSDT",
                direction="LONG",
                entry_low=100.0,
                entry_high=100.0,
                stop_loss=95.0,
                confidence=0.92,
            ),
            market=_market("SOLUSDT", live_price=100.0, atr14_4h_pct=1.5),
            core_state=_core_state(equity_usdt=10000.0, active_risk_pct=5.0),
            macro_eval=_macro("ALLOW"),
            source_label="Drop-Box YOUTUBE (https://www.youtube.com/watch?v=dQw4w9WgXcQ&si=trackingParam999)",
            now_utc=now,
        )
        self.assertEqual(ev_yt.grade, "PASS")
        assert ev_yt.card is not None
        rendered_yt = format_manual_card(ev_yt.card)
        self.assertNotIn("&si=trackingParam999", rendered_yt)
        self.assertIn("yt:dQw4w9WgXcQ", rendered_yt)


if __name__ == "__main__":
    unittest.main()
