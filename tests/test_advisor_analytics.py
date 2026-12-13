from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from engine.models import Candle

from advisor.analytics import (
    CounterfactualEvaluator,
    build_attribution_summary,
    evaluate_signal_window,
    format_stats_card,
)
from advisor.models import ManualExecutionCard, ParsedSignal, PyramidLeg
from advisor.storage import AdvisorDB


def _make_bars(
    rows: list[tuple[float, float, float, float]],
    *,
    start_utc: datetime,
) -> list[Candle]:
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


class TestAdvisorAnalytics(unittest.TestCase):
    def test_evaluate_signal_window_stopped_and_win_loss_with_fallback_2pct(self) -> None:
        t0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        t0_ms = int(t0.timestamp() * 1000)
        bars = _make_bars(
            [
                (100.0, 103.0, 99.0, 102.0),   # +4h
                (102.0, 105.0, 101.0, 104.0),  # +8h
                (104.0, 106.0, 97.5, 103.0),   # +12h: dips to 97.5 -> breaches 98.0 SL
                (103.0, 107.0, 102.0, 106.0),  # +16h
                (106.0, 108.0, 105.0, 107.0),  # +20h
                (107.0, 109.0, 106.0, 108.0),  # +24h
            ],
            start_utc=t0,
        )
        px_stop, r_stop, out_stop = evaluate_signal_window(
            "LONG",
            entry_ref=100.0,
            initial_stop=98.0,
            bars=bars,
            created_ms=t0_ms,
            horizon_ms=24 * 3600 * 1000,
        )
        self.assertEqual(out_stop, "STOPPED")
        self.assertAlmostEqual(float(px_stop or 0.0), 98.0)
        self.assertAlmostEqual(float(r_stop or 0.0), -1.0)

        # Without valid SL -> 2% fallback denominator (2.0), close at 24h is 108.0 -> +4.0R WIN
        px_win, r_win, out_win = evaluate_signal_window(
            "LONG",
            entry_ref=100.0,
            initial_stop=None,
            bars=bars,
            created_ms=t0_ms,
            horizon_ms=24 * 3600 * 1000,
        )
        self.assertEqual(out_win, "WIN")
        self.assertAlmostEqual(float(px_win or 0.0), 108.0)
        self.assertAlmostEqual(float(r_win or 0.0), 4.0)

        # SHORT win check with SL not hit (SL = 104.0 hit at +8h -> STOPPED)
        px_sh, r_sh, out_sh = evaluate_signal_window(
            "SHORT",
            entry_ref=100.0,
            initial_stop=104.0,
            bars=bars,
            created_ms=t0_ms,
            horizon_ms=24 * 3600 * 1000,
        )
        self.assertEqual(out_sh, "STOPPED")
        self.assertAlmostEqual(float(r_sh or 0.0), -1.0)
        self.assertAlmostEqual(float(px_sh or 0.0), 104.0)

    def test_counterfactual_evaluator_progression_throttle_and_attribution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            try:
                t_sig = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
                # 1) Rejected signal in Alpha Group (at t_sig)
                rej_sig = ParsedSignal(
                    is_trade_signal=True,
                    raw_ticker="BTC",
                    symbol="BTCUSDT",
                    direction="LONG",
                    entry_low=90000.0,
                    entry_high=90000.0,
                    stop_loss=88200.0,
                    confidence=0.9,
                )
                db.record_signal(
                    source_type="TELETHON",
                    source_chat_id="-1001",
                    source_chat_name="Alpha Calls",
                    source_message_id="m-rej-1",
                    raw_text="BTC LONG 90k SL 88.2k",
                    parsed_signal=rej_sig,
                    grade="REJECT",
                    reject_reasons=["COUNTER_TREND_4H_EMA"],
                    market_snapshot={"live_price": 90000.0},
                    created_at_utc=t_sig,
                    expires_at_utc=t_sig + timedelta(hours=24),
                )

                # 2) Passing signal + closed winning trade in Alpha Calls
                pass_sig = ParsedSignal(
                    is_trade_signal=True,
                    raw_ticker="ETH",
                    symbol="ETHUSDT",
                    direction="LONG",
                    entry_low=3000.0,
                    entry_high=3000.0,
                    stop_loss=2900.0,
                    confidence=0.92,
                )
                pass_id, _ = db.record_signal(
                    source_type="TELETHON",
                    source_chat_id="-1001",
                    source_chat_name="Alpha Calls",
                    source_message_id="m-pass-1",
                    raw_text="ETH LONG 3000 SL 2900",
                    parsed_signal=pass_sig,
                    grade="PASS",
                    reject_reasons=[],
                    market_snapshot={"live_price": 3000.0},
                    created_at_utc=t_sig,
                    expires_at_utc=t_sig + timedelta(hours=48),
                )
                card = ManualExecutionCard(
                    card_id="card-alpha-eth",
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
                    source_label="Alpha Calls",
                    signal_tp_ref=None,
                    created_at_utc=t_sig,
                    expires_at_utc=t_sig + timedelta(hours=48),
                )
                db.record_manual_card(card, pass_id, "card text")
                pos = db.approve_card_to_paper("card-alpha-eth", fill_price=3000.0, opened_at_utc=t_sig)
                db.close_paper_position(
                    str(pos["position_id"]),
                    exit_price=3300.0,
                    status="CLOSED_MANUAL",
                    closed_at_utc=t_sig + timedelta(hours=10),
                )

                # 18 4H bars = 72h: price rallies cleanly from 90,000 -> 93,600 (+2.0R)
                btc_bars = _make_bars(
                    [(90000.0 + i * 200.0, 90200.0 + i * 200.0, 89900.0 + i * 200.0, 90200.0 + i * 200.0) for i in range(18)],
                    start_utc=t_sig,
                )
                fetch_calls: list[str] = []

                def _fake_klines(sym: str, interval: str, days: int = 5, market: str = "perp", end_time_ms: int | None = None):
                    _ = (interval, days, market, end_time_ms)
                    fetch_calls.append(sym)
                    return btc_bars if sym == "BTCUSDT" else []

                ev = CounterfactualEvaluator(db=db, klines_fetcher=_fake_klines, eval_interval_sec=900.0)
                # At +26h -> evaluates 24h window -> PENDING_72H
                n1 = ev.evaluate_due(now_utc=t_sig + timedelta(hours=26))
                self.assertEqual(n1, 1)
                self.assertEqual(len(fetch_calls), 1)
                cf1 = db.list_signal_counterfactuals()
                self.assertEqual(cf1[0]["status"], "PENDING_72H")
                self.assertEqual(cf1[0]["eval_24h_outcome"], "WIN")
                self.assertGreater(float(cf1[0]["eval_24h_r"]), 0.0)

                # Throttled within 15 minutes unless forced
                self.assertEqual(ev.evaluate_due(now_utc=t_sig + timedelta(hours=26, minutes=5)), 0)

                # At +74h -> upgrades to COMPLETE with 72h score
                n2 = ev.evaluate_due(now_utc=t_sig + timedelta(hours=74))
                self.assertEqual(n2, 1)
                cf2 = db.list_signal_counterfactuals()
                self.assertEqual(cf2[0]["status"], "COMPLETE")
                self.assertEqual(cf2[0]["eval_72h_outcome"], "WIN")
                self.assertAlmostEqual(float(cf2[0]["eval_72h_r"]), 2.0, places=2)

                summary = build_attribution_summary(db)
                self.assertEqual(summary["evaluated_count"], 1)
                self.assertEqual(summary["pending_count"], 0)
                self.assertEqual(summary["sources"][0]["source_name"], "Alpha Calls")
                self.assertEqual(summary["sources"][0]["closed_trades"], 1)
                self.assertAlmostEqual(summary["sources"][0]["win_rate_pct"], 100.0)
                self.assertEqual(summary["gates"][0]["reason_code"], "COUNTER_TREND_4H_EMA")
                self.assertAlmostEqual(summary["gates"][0]["hypothetical_win_rate_24h_pct"], 100.0)

                stats_txt = format_stats_card(db)
                self.assertIn("📊 ADVISOR STATS", stats_txt)
                self.assertIn("Alpha Calls", stats_txt)
                self.assertIn("COUNTER_TREND_4H_EMA", stats_txt)
                self.assertNotIn("|", stats_txt)
            finally:
                db.close()

    def test_invalid_symbol_400_marks_skipped_without_starving_valid_signals(self) -> None:
        import urllib.error

        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            try:
                t_sig = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
                bad_sig = ParsedSignal(
                    is_trade_signal=True,
                    raw_ticker="FAKE",
                    symbol="FAKEUSDT",
                    direction="LONG",
                    entry_low=10.0,
                    entry_high=10.0,
                    stop_loss=9.5,
                    confidence=0.9,
                )
                good_sig = ParsedSignal(
                    is_trade_signal=True,
                    raw_ticker="BTC",
                    symbol="BTCUSDT",
                    direction="LONG",
                    entry_low=90000.0,
                    entry_high=90000.0,
                    stop_loss=88200.0,
                    confidence=0.9,
                )
                db.record_signal(
                    source_type="TELETHON",
                    source_chat_id="-1",
                    source_chat_name="G",
                    source_message_id="m-bad",
                    raw_text="FAKE",
                    parsed_signal=bad_sig,
                    grade="REJECT",
                    reject_reasons=["UNIVERSE_OUT_OF_SCOPE"],
                    market_snapshot={"live_price": 10.0},
                    created_at_utc=t_sig,
                    expires_at_utc=t_sig + timedelta(hours=24),
                )
                db.record_signal(
                    source_type="TELETHON",
                    source_chat_id="-1",
                    source_chat_name="G",
                    source_message_id="m-good",
                    raw_text="BTC",
                    parsed_signal=good_sig,
                    grade="REJECT",
                    reject_reasons=["COUNTER_TREND_4H_EMA"],
                    market_snapshot={"live_price": 90000.0},
                    created_at_utc=t_sig + timedelta(minutes=1),
                    expires_at_utc=t_sig + timedelta(hours=24),
                )
                btc_bars = _make_bars(
                    [(90000.0, 91000.0, 89500.0, 91000.0) for _ in range(7)],
                    start_utc=t_sig + timedelta(minutes=1),
                )

                def _klines(sym: str, interval: str, days: int = 5, market: str = "perp", end_time_ms: int | None = None):
                    _ = (interval, days, market, end_time_ms)
                    if sym == "FAKEUSDT":
                        raise urllib.error.HTTPError("https://fapi.binance.com", 400, "Bad Request", None, None)  # type: ignore[arg-type]
                    return btc_bars

                ev = CounterfactualEvaluator(db=db, klines_fetcher=_klines, max_batch=1)
                ev.evaluate_due(now_utc=t_sig + timedelta(hours=30), force=True)
                ev.evaluate_due(now_utc=t_sig + timedelta(hours=30, minutes=1), force=True)
                cfs = {c["symbol"]: c for c in db.list_signal_counterfactuals()}
                self.assertEqual(cfs["FAKEUSDT"]["status"], "SKIPPED")
                self.assertEqual(cfs["FAKEUSDT"]["skip_reason"], "INVALID_SYMBOL")
                self.assertEqual(cfs["BTCUSDT"]["status"], "PENDING_72H")
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
