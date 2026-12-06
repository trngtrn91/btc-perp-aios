from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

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

    def test_long_and_short_sl_liq_breaches_and_tp_reference_only(self) -> None:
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

                _seed_position(
                    db,
                    card_id="c-btc-short",
                    symbol="BTCUSDT",
                    direction="SHORT",
                    entry=50000.0,
                    initial_stop=52000.0,
                    est_liq=54500.0,
                    take_profit=45000.0,
                    msg_id="m-1",
                )
                _seed_position(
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

                # Let watcher record the 2 open positions first before monitor closes them
                opened_events = watcher.poll_once(now_utc=t0 + timedelta(seconds=40))
                self.assertEqual(len(opened_events), 2)

                # Safe/TP-hit price -> TP is reference only, nothing closes
                mon = AdvisorPositionMonitor(
                    db=db,
                    price_fetcher=lambda syms: {"BTCUSDT": 44000.0, "SOLUSDT": 240.0},
                )
                self.assertEqual(mon.check_once(now_utc=t0 + timedelta(minutes=1)), [])
                self.assertEqual(len(db.list_open_paper_positions()), 2)

                # Price fetch exception -> fail-safe no close
                mon_err = AdvisorPositionMonitor(
                    db=db,
                    price_fetcher=lambda syms: (_ for _ in ()).throw(RuntimeError("network down")),
                )
                self.assertEqual(mon_err.check_once(now_utc=t0 + timedelta(minutes=2)), [])
                self.assertEqual(len(db.list_open_paper_positions()), 2)

                # BTC SHORT hits SL (52100 < 54500 liq) -> CLOSED_SL; SOL LONG hits LIQ (180 <= 182) -> CLOSED_LIQ
                mon_hit = AdvisorPositionMonitor(
                    db=db,
                    price_fetcher=lambda syms: {"BTCUSDT": 52100.0, "SOLUSDT": 180.0},
                )
                closed = mon_hit.check_once(now_utc=t0 + timedelta(minutes=3))
                self.assertEqual(len(closed), 2)
                by_sym = {c["symbol"]: c for c in closed}
                self.assertEqual(by_sym["BTCUSDT"]["status"], "CLOSED_SL")
                self.assertAlmostEqual(by_sym["BTCUSDT"]["exit_price"], 52100.0)
                self.assertEqual(by_sym["SOLUSDT"]["status"], "CLOSED_LIQ")
                self.assertAlmostEqual(by_sym["SOLUSDT"]["exit_price"], 180.0)
                self.assertEqual(db.list_open_paper_positions(), [])

                # OpenBookWatcher picks up automated closes cleanly
                events = watcher.poll_once(now_utc=t0 + timedelta(minutes=4))
                self.assertGreaterEqual(len(events), 2)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
