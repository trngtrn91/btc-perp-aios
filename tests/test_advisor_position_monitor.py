from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from engine.models import Candle

from advisor.models import ManualExecutionCard, ParsedSignal, PyramidLeg
from advisor.open_book_watcher import OpenBookWatcher
from advisor.position_monitor import AdvisorPositionMonitor
from advisor.storage import AdvisorDB, ReadOnlyCoreReader


class _FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def send_message(self, chat_id: str, text: str) -> str:
        self.sent.append((str(chat_id), text))
        return f"m-{len(self.sent)}"


def _seed_position(
    db: AdvisorDB,
    *,
    card_id: str,
    symbol: str,
    direction: str,
    entry: float,
    initial_stop: float,
    est_liq: float,
    take_profit: float | None = None,
    msg_id: str = "pm-1",
) -> dict[str, object]:
    now = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
    sig = ParsedSignal(
        is_trade_signal=True,
        raw_ticker=symbol,
        symbol=symbol,
        direction=direction,
        entry_low=entry,
        entry_high=entry,
        stop_loss=initial_stop,
        take_profit=take_profit,
        leverage=10.0,
        confidence=0.9,
    )
    sig_id, _ = db.record_signal(
        source_type="DROPBOX",
        source_chat_id="1",
        source_message_id=msg_id,
        raw_text=f"{symbol} {direction}",
        parsed_signal=sig,
        grade="PASS",
        reject_reasons=[],
        market_snapshot={"mark_price": entry},
        created_at_utc=now,
        expires_at_utc=now + timedelta(hours=24),
    )
    legs = (
        PyramidLeg(1, 50, entry, 500.0 / entry, 500.0, 50.0),
        PyramidLeg(2, 30, entry, 300.0 / entry, 300.0, 30.0),
        PyramidLeg(3, 20, entry, 200.0 / entry, 200.0, 20.0),
    )
    card = ManualExecutionCard(
        card_id=card_id,
        symbol=symbol,
        tier="CORE",
        direction=direction,  # type: ignore[arg-type]
        entry_low=entry,
        entry_high=entry,
        entry_ref=entry,
        initial_stop=initial_stop,
        sl_distance_pct=5.0,
        atr14_pct=1.5,
        suggested_leverage=10.0,
        est_liq_price=est_liq,
        equity_snapshot_usdt=10000.0,
        risk_pct_applied=1.0,
        macro_size_mult=1.0,
        funding_size_mult=1.0,
        risk_usdt=100.0,
        full_notional_usdt=1000.0,
        full_qty=1000.0 / entry,
        leg1_notional_usdt=500.0,
        leg1_qty=500.0 / entry,
        leg1_margin_usdt=50.0,
        pyramid_legs=legs,
        warnings=(),
        gate_summary="PASS",
        source_label="Drop-Box",
        signal_tp_ref=take_profit,
        created_at_utc=now,
        expires_at_utc=now + timedelta(hours=24),
    )
    db.record_manual_card(card, sig_id, "CARD")
    return db.approve_card_to_paper(card_id, fill_price=entry, opened_at_utc=now)


def _make_4h_candles(
    bars: list[tuple[float, float, float, float]],
    *,
    start_utc: datetime,
) -> list[Candle]:
    bar_ms = 4 * 60 * 60 * 1000
    start_ms = int(start_utc.timestamp() * 1000)
    out: list[Candle] = []
    for idx, (o, h, l, c) in enumerate(bars):
        open_ms = start_ms + idx * bar_ms
        out.append(
            Candle(
                open_time_ms=open_ms,
                close_time_ms=open_ms + bar_ms - 1,
                open=o,
                high=h,
                low=l,
                close=c,
                volume=100.0,
                taker_buy_volume=50.0,
            )
        )
    return out


class TestAdvisorPositionMonitor(unittest.TestCase):
    def test_no_open_positions_skips_price_fetch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            try:
                calls = 0

                def _fetcher(symbols: list[str]) -> dict[str, float]:
                    nonlocal calls
                    calls += 1
                    return {}

                mon = AdvisorPositionMonitor(db=db, price_fetcher=_fetcher)
                self.assertEqual(mon.check_once(), [])
                self.assertEqual(calls, 0)
            finally:
                db.close()

    def test_long_and_short_tp_priority_sl_liq_and_4h_chandelier_ratchet(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot = _FakeNotifier()
                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(root / "state.sqlite"),
                    bot_client=bot,
                    allowed_user_id="12345",
                )
                t0 = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
                watcher.poll_once(now_utc=t0)

                short_pos = _seed_position(
                    db,
                    card_id="c-btc-short",
                    symbol="BTCUSDT",
                    direction="SHORT",
                    entry=50000.0,
                    initial_stop=52000.0,
                    est_liq=54500.0,
                    take_profit=47000.0,
                    msg_id="m-1",
                )
                long_pos = _seed_position(
                    db,
                    card_id="c-sol-long",
                    symbol="SOLUSDT",
                    direction="LONG",
                    entry=200.0,
                    initial_stop=190.0,
                    est_liq=182.0,
                    take_profit=230.0,
                    msg_id="m-2",
                )
                self.assertAlmostEqual(short_pos["trail_stop"], 52000.0)
                self.assertAlmostEqual(short_pos["extreme_price"], 50000.0)
                self.assertAlmostEqual(long_pos["trail_stop"], 190.0)
                self.assertAlmostEqual(long_pos["extreme_price"], 200.0)

                # Let watcher record the 2 open positions first before monitor closes them
                opened_events = watcher.poll_once(now_utc=t0 + timedelta(seconds=40))
                self.assertEqual(len(opened_events), 2)

                # Safe prices (neither TP nor SL nor LIQ) -> nothing closes
                mon_safe = AdvisorPositionMonitor(
                    db=db,
                    price_fetcher=lambda syms: {"BTCUSDT": 49000.0, "SOLUSDT": 210.0},
                    klines_fetcher=None,
                )
                self.assertEqual(mon_safe.check_once(now_utc=t0 + timedelta(minutes=1)), [])
                self.assertEqual(len(db.list_open_paper_positions()), 2)

                # Price fetch exception -> fail-safe no close
                mon_err = AdvisorPositionMonitor(
                    db=db,
                    price_fetcher=lambda syms: (_ for _ in ()).throw(RuntimeError("network down")),
                    klines_fetcher=None,
                )
                self.assertEqual(mon_err.check_once(now_utc=t0 + timedelta(minutes=2)), [])
                self.assertEqual(len(db.list_open_paper_positions()), 2)

                # Fixed TP hit: BTC SHORT hits TP (46566 <= 47000) -> CLOSED_TP / TAKE_PROFIT;
                # SOL LONG hits LIQ (180 <= 182) -> CLOSED_LIQ
                mon_hit = AdvisorPositionMonitor(
                    db=db,
                    price_fetcher=lambda syms: {"BTCUSDT": 46566.0, "SOLUSDT": 180.0},
                    klines_fetcher=None,
                )
                closed = mon_hit.check_once(now_utc=t0 + timedelta(minutes=3))
                self.assertEqual(len(closed), 2)
                by_sym = {c["symbol"]: c for c in closed}
                self.assertEqual(by_sym["BTCUSDT"]["status"], "CLOSED_TP")
                self.assertEqual(by_sym["BTCUSDT"]["exit_reason"], "TAKE_PROFIT")
                self.assertAlmostEqual(by_sym["BTCUSDT"]["exit_price"], 46566.0)
                self.assertEqual(by_sym["SOLUSDT"]["status"], "CLOSED_LIQ")
                self.assertAlmostEqual(by_sym["SOLUSDT"]["exit_price"], 180.0)
                self.assertEqual(db.list_open_paper_positions(), [])

                # OpenBookWatcher picks up automated closes cleanly
                events = watcher.poll_once(now_utc=t0 + timedelta(minutes=4))
                self.assertGreaterEqual(len(events), 2)
                joined = "\n".join(msg for _, msg in bot.sent)
                self.assertIn("🔴 CLOSED · [ADVISOR] (TAKE_PROFIT)", joined)
                self.assertIn("🔴 CLOSED · [ADVISOR] (CLOSED_LIQ)", joined)
                self.assertIn("• Pool Equity:", joined)
                self.assertIn("• Free Margin:", joined)
            finally:
                db.close()

    def test_4h_chandelier_ratchet_for_long_and_short_never_widens_and_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            try:
                t0 = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
                long_pos = _seed_position(
                    db,
                    card_id="c-eth-long",
                    symbol="ETHUSDT",
                    direction="LONG",
                    entry=3000.0,
                    initial_stop=2850.0,
                    est_liq=2700.0,
                    take_profit=None,
                    msg_id="m-eth",
                )
                short_pos = _seed_position(
                    db,
                    card_id="c-btc-short-2",
                    symbol="BTCUSDT",
                    direction="SHORT",
                    entry=50000.0,
                    initial_stop=52000.0,
                    est_liq=54500.0,
                    take_profit=42000.0,
                    msg_id="m-btc-2",
                )

                # 14 warm-up bars before t0 (range 40 for ETH, 500 for BTC), then 2 completed bars after t0
                eth_bars = _make_4h_candles(
                    [(3000.0, 3020.0, 2980.0, 3000.0)] * 14
                    + [
                        (3000.0, 3250.0, 2990.0, 3220.0),  # new high 3250 -> ratchets well above entry
                        (3220.0, 3225.0, 3160.0, 3180.0),  # pullback -> must NOT widen
                    ],
                    start_utc=t0 - timedelta(hours=14 * 4),
                )
                btc_bars = _make_4h_candles(
                    [(50000.0, 50250.0, 49750.0, 50000.0)] * 14
                    + [
                        (50000.0, 50100.0, 47000.0, 47500.0),  # new low 47000 -> ratchets below entry
                        (47500.0, 48200.0, 47400.0, 48000.0),  # bounce -> must NOT widen
                    ],
                    start_utc=t0 - timedelta(hours=14 * 4),
                )

                def _klines(sym: str, end_ms: int) -> list[Candle]:
                    if sym == "ETHUSDT":
                        return eth_bars
                    raise RuntimeError("transient Binance 4H outage")

                mon = AdvisorPositionMonitor(
                    db=db,
                    price_fetcher=lambda syms: {},
                    klines_fetcher=_klines,
                )
                # ETH succeeds while BTC klines error fails closed cleanly
                updated = mon.ratchet_trails_once(now_utc=t0 + timedelta(hours=8, minutes=1))
                self.assertEqual(len(updated), 1)
                self.assertEqual(updated[0]["symbol"], "ETHUSDT")
                self.assertAlmostEqual(updated[0]["extreme_price"], 3250.0)
                self.assertGreater(updated[0]["trail_stop"], 2850.0)
                eth_trail_after = updated[0]["trail_stop"]

                # Re-running with ETH klines disabled and BTC working ratchets BTCUSDT cleanly
                mon2 = AdvisorPositionMonitor(
                    db=db,
                    price_fetcher=lambda syms: {},
                    klines_fetcher=lambda sym, end_ms: btc_bars if sym == "BTCUSDT" else eth_bars,
                )
                updated_btc = mon2.ratchet_trails_once(now_utc=t0 + timedelta(hours=8, minutes=2))
                self.assertEqual(len(updated_btc), 1)
                self.assertEqual(updated_btc[0]["symbol"], "BTCUSDT")
                self.assertAlmostEqual(updated_btc[0]["extreme_price"], 47000.0)
                self.assertLess(updated_btc[0]["trail_stop"], 50000.0)

                # ETH trail remains strictly monotone (never widened)
                eth_latest = next(p for p in db.list_open_paper_positions() if p["position_id"] == long_pos["position_id"])
                self.assertAlmostEqual(eth_latest["trail_stop"], eth_trail_after)

                # Rebound hits both tightened Chandelier trails -> CHANDELIER_TRAIL
                btc_trail = updated_btc[0]["trail_stop"]
                mon_close = AdvisorPositionMonitor(
                    db=db,
                    price_fetcher=lambda syms: {"ETHUSDT": eth_trail_after - 1.0, "BTCUSDT": btc_trail + 1.0},
                    klines_fetcher=None,
                )
                closed = mon_close.check_once(now_utc=t0 + timedelta(hours=8, minutes=5))
                self.assertEqual(len(closed), 2)
                for row in closed:
                    self.assertEqual(row["status"], "CLOSED_TRAIL")
                    self.assertEqual(row["exit_reason"], "CHANDELIER_TRAIL")
                    self.assertGreater(row["realized_pnl_usdt"], 0.0)
                self.assertIsNotNone(short_pos["position_id"])
            finally:
                db.close()

    def test_8h_funding_settlement_long_cost_short_rebate_and_idempotency(self) -> None:
        from engine.models import FundingPoint

        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            try:
                t0 = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
                t0_ms = int(t0.timestamp() * 1000)
                long_pos = _seed_position(
                    db,
                    card_id="c-fund-long",
                    symbol="ETHUSDT",
                    direction="LONG",
                    entry=3000.0,
                    initial_stop=2850.0,
                    est_liq=2700.0,
                    msg_id="m-fl",
                )
                short_pos = _seed_position(
                    db,
                    card_id="c-fund-short",
                    symbol="BTCUSDT",
                    direction="SHORT",
                    entry=50000.0,
                    initial_stop=52000.0,
                    est_liq=54500.0,
                    msg_id="m-fs",
                )
                funding_events = {
                    "ETHUSDT": [
                        FundingPoint(funding_time_ms=t0_ms - 1000, funding_rate=0.001),  # pre-open ignored
                        FundingPoint(funding_time_ms=t0_ms + 8 * 3600 * 1000, funding_rate=0.0005),  # +$1.00 cost
                    ],
                    "BTCUSDT": [
                        FundingPoint(funding_time_ms=t0_ms + 8 * 3600 * 1000, funding_rate=0.0005),  # -$1.00 rebate
                    ],
                }
                mon = AdvisorPositionMonitor(
                    db=db,
                    price_fetcher=lambda syms: {},
                    klines_fetcher=None,
                    funding_fetcher=lambda sym, s_ms, e_ms: funding_events.get(sym, []),
                )
                settled = mon.settle_funding_once(now_utc=t0 + timedelta(hours=9))
                self.assertEqual(len(settled), 2)
                by_sym = {p["symbol"]: p for p in db.list_open_paper_positions()}
                # notional=500, rate=0.0005 -> 0.25
                self.assertAlmostEqual(by_sym["ETHUSDT"]["funding_paid_usdt"], 0.25)
                self.assertAlmostEqual(by_sym["BTCUSDT"]["funding_paid_usdt"], -0.25)

                # Re-running at same timestamp is strictly idempotent
                self.assertEqual(mon.settle_funding_once(now_utc=t0 + timedelta(hours=9)), [])

                # Close ETHUSDT at entry (0 gross PnL) -> net_pnl = -fees - 0.25
                closed = db.close_paper_position(
                    str(long_pos["position_id"]),
                    exit_price=3000.0,
                    closed_at_utc=t0 + timedelta(hours=10),
                )
                self.assertAlmostEqual(closed["funding_paid_usdt"], 0.25)
                self.assertAlmostEqual(
                    closed["realized_pnl_usdt"],
                    -(closed["fees_paid_usdt"] + 0.25),
                )
                self.assertIsNotNone(short_pos["position_id"])
            finally:
                db.close()

    def test_auto_pyramid_triggers_long_and_short_legs_and_respects_opt_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            try:
                t0 = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
                long_pos = _seed_position(
                    db,
                    card_id="c-pyr-long",
                    symbol="ETHUSDT",
                    direction="LONG",
                    entry=3000.0,
                    initial_stop=2850.0,
                    est_liq=2700.0,
                    msg_id="m-pl",
                )
                # Leg 2 trigger in _seed_position is entry*1.02 = 3060, Leg 3 is entry*1.04 = 3120
                short_pos = _seed_position(
                    db,
                    card_id="c-pyr-short",
                    symbol="BTCUSDT",
                    direction="SHORT",
                    entry=50000.0,
                    initial_stop=52000.0,
                    est_liq=54500.0,
                    msg_id="m-ps",
                )
                # Opt-out disables auto-pyramid
                mon_off = AdvisorPositionMonitor(
                    db=db,
                    price_fetcher=lambda syms: {"ETHUSDT": 3070.0, "BTCUSDT": 48900.0},
                    klines_fetcher=None,
                    funding_fetcher=None,
                    auto_pyramid=False,
                )
                self.assertEqual(mon_off.check_pyramid_triggers_once(now_utc=t0), [])

                # Default auto_pyramid=True fills Leg 2 when mark crosses trigger
                mon_on = AdvisorPositionMonitor(
                    db=db,
                    price_fetcher=lambda syms: {"ETHUSDT": 3070.0, "BTCUSDT": 48900.0},
                    klines_fetcher=None,
                    funding_fetcher=None,
                )
                added = mon_on.check_pyramid_triggers_once(now_utc=t0 + timedelta(minutes=5))
                self.assertEqual(len(added), 2)
                by_id = {p["position_id"]: p for p in db.list_open_paper_positions()}
                self.assertEqual(by_id[str(long_pos["position_id"])]["legs_filled"], 2)
                self.assertEqual(by_id[str(short_pos["position_id"])]["legs_filled"], 2)

                # If mark breaches SL/TP on same tick, check_pyramid_triggers_once skips adding leg
                _seed_position(
                    db,
                    card_id="c-pyr-tp",
                    symbol="SOLUSDT",
                    direction="LONG",
                    entry=200.0,
                    initial_stop=190.0,
                    est_liq=180.0,
                    take_profit=203.0,
                    msg_id="m-ptp",
                )
                mon_tp = AdvisorPositionMonitor(
                    db=db,
                    price_fetcher=lambda syms: {"SOLUSDT": 205.0, "ETHUSDT": 2950.0, "BTCUSDT": 50500.0},
                    klines_fetcher=None,
                )
                self.assertEqual(mon_tp.check_pyramid_triggers_once(now_utc=t0 + timedelta(minutes=6)), [])
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
