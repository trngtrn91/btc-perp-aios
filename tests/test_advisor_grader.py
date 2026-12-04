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
) -> CoreStateSnapshot:
    return CoreStateSnapshot(
        source="sqlite_ro",
        strategy_version="v3.2-cta-core",
        mode="PAPER",
        equity_usdt=equity_usdt,
        open_positions=open_positions,
        week_counts=week_counts or {},
        cb_locked=cb_locked,
        cb_reason="DAILY_DD" if cb_locked else None,
        last_scan_utc="2026-12-02T12:00:00+00:00",
        macro_regime="ALLOW",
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
        ev = grade_signal(
            ParsedSignal(
                is_trade_signal=True,
                raw_ticker="SOL",
                symbol="SOLUSDT",
                direction="LONG",
                entry_low=100.0,
                entry_high=100.0,
                stop_loss=96.0,
                take_profit=112.0,
                leverage=10.0,
                confidence=0.90,
            ),
            market=_market("SOLUSDT", live_price=100.0, atr14_4h_pct=1.5),
            core_state=_core_state(equity_usdt=10000.0),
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
        self.assertAlmostEqual(card.risk_usdt, 100.0, places=2)
        # full_qty = 100 / (4.5 + 100 * 0.0013) = 100 / 4.63 = 21.598272...
        self.assertAlmostEqual(card.full_qty, 100.0 / 4.63, places=4)
        self.assertAlmostEqual(card.leg1_qty, card.full_qty * 0.50, places=4)
        self.assertEqual([l.allocation_pct for l in card.pyramid_legs], [50, 30, 20])
        self.assertAlmostEqual(card.pyramid_legs[1].price, 100.0 + 0.80 * 4.5, places=4)
        self.assertAlmostEqual(card.pyramid_legs[2].price, 100.0 + 1.60 * 4.5, places=4)

        rendered = format_manual_card(card)
        self.assertIn("PASS | MANUAL EXECUTION CARD [v3.2-cta-core]", rendered)
        self.assertIn("Leg 1 risk: 0.50R | Max 3-leg initial-stop risk: 1.56R", rendered)
        self.assertIn("ADVISORY ONLY", rendered)

    def test_g4_clamping_and_out_of_bounds_caller_leverage_and_5x_buffer_reject(self) -> None:
        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        # 1) Caller leverage 20x > smart_lev for 4.5% SL (14x) -> PASS & clamp down to 14x
        ev_clamp = grade_signal(
            ParsedSignal(
                is_trade_signal=True,
                symbol="SOLUSDT",
                direction="LONG",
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

        # 3) Wide ATR where 3*ATR14 = 15% >= 13.72% -> REJECT STOP_EXCEEDS_5X_LIQ_BUFFER
        ev_wide = grade_signal(
            ParsedSignal(
                is_trade_signal=True,
                symbol="SOLUSDT",
                direction="LONG",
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
            ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="LONG", confidence=0.9),
            market=_market("BTCUSDT", live_price=60000.0, ema50_4h=61000.0, ema150_4h=59000.0, fr_z=1.8),
            core_state=_core_state(equity_usdt=10000.0),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
        )
        self.assertEqual(ev_crowded.grade, "PASS")
        assert ev_crowded.card is not None
        self.assertEqual(ev_crowded.card.funding_size_mult, 0.5)
        self.assertAlmostEqual(ev_crowded.card.risk_usdt, 50.0, places=2)
        self.assertIn("CROWDED_FUNDING_0.5X", ev_crowded.warnings)

        # Counter-crowding LONG when fr_z <= -1.5 -> 1.0x risk, no crowding tag
        ev_counter = grade_signal(
            ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="LONG", confidence=0.9),
            market=_market("BTCUSDT", live_price=60000.0, ema50_4h=61000.0, ema150_4h=59000.0, fr_z=-1.8),
            core_state=_core_state(equity_usdt=10000.0),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
        )
        self.assertEqual(ev_counter.grade, "PASS")
        assert ev_counter.card is not None
        self.assertEqual(ev_counter.card.funding_size_mult, 1.0)
        self.assertAlmostEqual(ev_counter.card.risk_usdt, 100.0, places=2)
        self.assertNotIn("CROWDED_FUNDING_0.5X", ev_counter.warnings)

    def test_non_short_circuit_rejects_and_portfolio_caps(self) -> None:
        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        # Counter-trend + stale entry + invalid SL + macro HALT + CB locked + heat cap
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
                risk_usdt=100.0,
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
                stop_loss=125.0,  # invalid SL > entry for LONG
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
            "INVALID_SL_GEOMETRY",
            "COUNTER_TREND_4H_EMA",
            "MACRO_BLACKOUT_HALT",
            "ENGINE_CIRCUIT_BREAKER_LOCKED",
            "PORTFOLIO_SLOT_OR_WEEKLY_CAP",
        ):
            self.assertIn(expected_code, ev.reject_reasons)
        self.assertIn("REJECT", format_reject_summary(ev))

        # Verify 3.5% same-direction heat cap blocks a 4th priority major (burst slot ok, heat 4.0% > 3.5%)
        ev_heat = grade_signal(
            ParsedSignal(is_trade_signal=True, symbol="SOLUSDT", direction="LONG", confidence=0.9),
            market=_market("SOLUSDT", live_price=100.0, ema50_4h=105.0, ema150_4h=95.0),
            core_state=_core_state(equity_usdt=10000.0, open_positions=existing),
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
            ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="LONG", confidence=0.9),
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
            ParsedSignal(is_trade_signal=True, symbol="SOLUSDT", direction="LONG", confidence=0.9),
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
            ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="LONG", confidence=0.9),
            market=_market("BTCUSDT", live_price=60000.0, ema50_4h=61000.0, ema150_4h=59000.0),
            core_state=_core_state(equity_usdt=10000.0, open_positions=core_two),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
            advisor_open_positions=advisor_one,
        )
        self.assertEqual(ev_burst.grade, "PASS")

        # 3) Combined Core + Advisor same-dir risk_usdt > 3.5% triggers SAME_DIR_HEAT_CAP_EXCEEDED,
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
                risk_usdt=150.0,
                margin_allocated_usdt=300.0,
            ),
        )
        advisor_heat = [
            {
                "position_id": "pos-bnb-long",
                "symbol": "BNBUSDT",
                "direction": "LONG",
                "status": "OPEN",
                "risk_usdt": 150.0,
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
        # 150 + 150 + 100 = 400 (4.00% > 3.50%) -> REJECT SAME_DIR_HEAT_CAP_EXCEEDED
        ev_heat = grade_signal(
            ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="LONG", confidence=0.9),
            market=_market("BTCUSDT", live_price=60000.0, ema50_4h=61000.0, ema150_4h=59000.0),
            core_state=_core_state(equity_usdt=10000.0, open_positions=core_long_one),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
            advisor_open_positions=advisor_heat,
        )
        self.assertEqual(ev_heat.grade, "REJECT")
        self.assertIn("SAME_DIR_HEAT_CAP_EXCEEDED", ev_heat.reject_reasons)

        # If BNBUSDT LONG is only 100 risk (150 + 100 + 100 = 350 = 3.50%), BTCUSDT LONG passes
        advisor_heat_ok = [
            {
                "position_id": "pos-bnb-long",
                "symbol": "BNBUSDT",
                "direction": "LONG",
                "status": "OPEN",
                "risk_usdt": 100.0,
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
            ParsedSignal(is_trade_signal=True, symbol="BTCUSDT", direction="LONG", confidence=0.9),
            market=_market("BTCUSDT", live_price=60000.0, ema50_4h=61000.0, ema150_4h=59000.0),
            core_state=_core_state(equity_usdt=10000.0, open_positions=core_long_one),
            macro_eval=_macro("ALLOW"),
            source_label="Test",
            now_utc=now,
            advisor_open_positions=advisor_heat_ok,
        )
        self.assertEqual(ev_heat_ok.grade, "PASS")


if __name__ == "__main__":
    unittest.main()
