from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from engine.models import Candle
from engine.storage.db import StateDB

from advisor.models import ManualExecutionCard, ParsedSignal, PyramidLeg
from advisor.open_book_watcher import (
    OpenBookWatcher,
    format_open_book_leg_added,
    format_open_book_opened,
)
from advisor.position_monitor import AdvisorPositionMonitor
from advisor.storage import AdvisorDB, OPEN_BOOK_WATCHER_KV_KEY, ReadOnlyCoreReader


class _FakeNotifier:
    def __init__(self, *, fail_on_substring: str | None = None) -> None:
        self.sent: list[tuple[str, str]] = []
        self.fail_on_substring = fail_on_substring
        self.fail_once = False

    def send_message(self, chat_id: str, text: str) -> str:
        if self.fail_on_substring and self.fail_on_substring in text:
            if not self.fail_once:
                self.fail_once = True
                raise RuntimeError("Simulated Telegram 429")
        self.sent.append((str(chat_id), text))
        return f"msg-{len(self.sent)}"


def _seed_advisor_card(
    db: AdvisorDB,
    *,
    card_id: str,
    symbol: str = "SOLUSDT",
    direction: str = "LONG",
    entry_ref: float = 200.0,
    initial_stop: float = 190.0,
    take_profit: float | None = None,
    leverage: float = 10.0,
    msg_id: str = "m-1",
    created_at_utc: datetime | None = None,
) -> datetime:
    now = created_at_utc or datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    sig = ParsedSignal(
        is_trade_signal=True,
        raw_ticker=symbol,
        symbol=symbol,
        direction=direction,
        entry_low=entry_ref,
        entry_high=entry_ref,
        stop_loss=initial_stop,
        take_profit=take_profit,
        leverage=leverage,
        confidence=0.9,
    )
    sig_id, _ = db.record_signal(
        source_type="DROPBOX",
        source_chat_id="123456",
        source_message_id=msg_id,
        raw_text=f"{symbol} {direction}",
        parsed_signal=sig,
        grade="PASS",
        reject_reasons=[],
        market_snapshot={"mark_price": entry_ref},
        created_at_utc=now,
        expires_at_utc=now + timedelta(hours=24),
    )
    full_notional = 2000.0
    legs = (
        PyramidLeg(1, 50, entry_ref, 1000.0 / entry_ref, 1000.0, 1000.0 / leverage),
        PyramidLeg(2, 30, entry_ref * 1.02, 600.0 / (entry_ref * 1.02), 600.0, 600.0 / leverage),
        PyramidLeg(3, 20, entry_ref * 1.04, 400.0 / (entry_ref * 1.04), 400.0, 400.0 / leverage),
    )
    card = ManualExecutionCard(
        card_id=card_id,
        symbol=symbol,
        tier="CORE",
        direction=direction,  # type: ignore[arg-type]
        entry_low=entry_ref,
        entry_high=entry_ref,
        entry_ref=entry_ref,
        initial_stop=initial_stop,
        sl_distance_pct=5.0,
        atr14_pct=1.67,
        suggested_leverage=leverage,
        est_liq_price=(
            entry_ref * (1.0 - 0.9 / max(1.0, leverage))
            if direction == "LONG"
            else entry_ref * (1.0 + 0.9 / max(1.0, leverage))
        ),
        equity_snapshot_usdt=10000.0,
        risk_pct_applied=1.0,
        macro_size_mult=1.0,
        funding_size_mult=1.0,
        risk_usdt=100.0,
        full_notional_usdt=full_notional,
        full_qty=full_notional / entry_ref,
        leg1_notional_usdt=1000.0,
        leg1_qty=1000.0 / entry_ref,
        leg1_margin_usdt=1000.0 / leverage,
        pyramid_legs=legs,
        warnings=(),
        gate_summary="PASS",
        source_label="Drop-Box",
        signal_tp_ref=None,
        created_at_utc=now,
        expires_at_utc=now + timedelta(hours=24),
    )
    db.record_manual_card(card, sig_id, "MANUAL CARD")
    return now


def _core_state_payload(
    *,
    open_positions: dict[str, dict[str, object]] | None = None,
    closed_trades: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "strategy_version": "v3.2-cta-core",
        "mode": "PAPER",
        "initial_equity_usdt": 10000.0,
        "equity_usdt": 10000.0,
        "week_counts": {},
        "open_positions": open_positions or {},
        "closed_count": len(closed_trades or []),
        "closed_trades": closed_trades or [],
        "last_bar_ms_by_symbol": {},
        "version_identity": {},
    }


def _core_pos(
    *,
    symbol: str = "BTCUSDT",
    sleeve: str = "CTA",
    direction: str = "LONG",
    opened_at_ms: int = 1733300000000,
    entry: float = 95000.0,
    trail_stop: float = 92150.0,
    legs_filled: int = 1,
    notional: float = 1500.0,
    margin: float = 150.0,
) -> dict[str, object]:
    return {
        "symbol": symbol,
        "sleeve": sleeve,
        "tier": "CORE",
        "direction": direction,
        "leverage": 10.0,
        "margin_allocated_usdt": margin,
        "est_liq_price": 86000.0,
        "opened_at_ms": opened_at_ms,
        "entry": entry,
        "qty": notional / entry,
        "notional": notional,
        "risk_usdt": 100.0,
        "trail_stop": trail_stop,
        "extreme": entry,
        "legs_filled": legs_filled,
        "pending_legs": [],
    }


def _core_trade(
    *,
    trade_id: str,
    symbol: str = "BTCUSDT",
    sleeve: str = "CTA",
    direction: str = "LONG",
    opened_at_ms: int = 1733300000000,
    closed_at_ms: int = 1733320000000,
    entry: float = 95000.0,
    exit_px: float = 98400.0,
    legs_filled: int = 2,
    net_pnl: float = 214.50,
    net_r: float = 2.15,
    exit_reason: str = "TRAIL_STOP",
) -> dict[str, object]:
    return {
        "trade_id": trade_id,
        "sleeve": sleeve,
        "symbol": symbol,
        "direction": direction,
        "leverage": 10.0,
        "legs_filled": legs_filled,
        "opened_at_ms": opened_at_ms,
        "closed_at_ms": closed_at_ms,
        "entry": entry,
        "exit": exit_px,
        "net_pnl": net_pnl,
        "net_r": net_r,
        "fees": 2.0,
        "funding": 0.0,
        "equity_after": 10214.5,
        "exit_reason": exit_reason,
    }


class TestAdvisorOpenBookWatcher(unittest.TestCase):
    def test_first_boot_baseline_is_silent_and_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "state.sqlite"
            sdb = StateDB(state_path)
            sdb.save_paper_state(
                _core_state_payload(
                    open_positions={"BTCUSDT:CTA": _core_pos()},
                    closed_trades=[_core_trade(trade_id="t-old-1", opened_at_ms=1733000000000)],
                )
            )
            sdb.close()

            db = AdvisorDB(root / "advisor.sqlite")
            try:
                ts1 = _seed_advisor_card(db, card_id="card-sol-1", msg_id="m-base")
                p_old = db.approve_card_to_paper("card-sol-1", opened_at_utc=ts1)
                ts2 = _seed_advisor_card(db, card_id="card-sol-2", symbol="ETHUSDT", msg_id="m-base-2")
                p_closed = db.approve_card_to_paper("card-sol-2", opened_at_utc=ts2)
                db.close_paper_position(
                    p_closed["position_id"],
                    exit_price=210.0,
                    closed_at_utc=ts2 + timedelta(hours=1),
                )

                bot = _FakeNotifier()
                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(state_path),
                    bot_client=bot,
                    allowed_user_id="123456",
                )
                events = watcher.poll_once()
                self.assertEqual(events, [])
                self.assertEqual(bot.sent, [])
                state = db.get_kv(OPEN_BOOK_WATCHER_KV_KEY)
                self.assertTrue(state["initialized"])
                self.assertIn("BTCUSDT:CTA:1733300000000", state["core_open"])
                self.assertIn(p_old["position_id"], state["advisor_open"])
            finally:
                db.close()

    def test_core_open_leg_add_close_and_reopen_between_polls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "state.sqlite"
            sdb = StateDB(state_path)
            sdb.save_paper_state(_core_state_payload())
            sdb.close()

            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot = _FakeNotifier()
                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(state_path),
                    bot_client=bot,
                    allowed_user_id="123456",
                )
                # Baseline empty
                self.assertEqual(watcher.poll_once(), [])
                self.assertEqual(bot.sent, [])

                # 1) Core OPENED
                sdb = StateDB(state_path)
                sdb.save_paper_state(
                    _core_state_payload(
                        open_positions={"BTCUSDT:CTA": _core_pos(opened_at_ms=1000, legs_filled=1)}
                    )
                )
                sdb.close()
                ev1 = watcher.poll_once()
                self.assertEqual(len(ev1), 1)
                self.assertIn("🟢 OPENED · [Core H1 · $10k]", bot.sent[0][1])
                self.assertIn("BTCUSDT · LONG · 10x ISOLATED (Leg 1/3)", bot.sent[0][1])
                self.assertIn("━━━━━━━━━━━━━━━━━━━━", bot.sent[0][1])
                self.assertIn("• Pool Free Margin:", bot.sent[0][1])

                # 2) Idempotent re-poll -> 0 DMs
                self.assertEqual(watcher.poll_once(), [])
                self.assertEqual(len(bot.sent), 1)

                # 3) Core LEG 2/3 ADDED
                sdb = StateDB(state_path)
                sdb.save_paper_state(
                    _core_state_payload(
                        open_positions={
                            "BTCUSDT:CTA": _core_pos(
                                opened_at_ms=1000, entry=95500.0, legs_filled=2, notional=2400.0, margin=240.0
                            )
                        }
                    )
                )
                sdb.close()
                ev2 = watcher.poll_once()
                self.assertEqual(len(ev2), 1)
                self.assertIn("🟢 LEG ADDED · [Core H1 · $10k]", bot.sent[1][1])
                self.assertIn("(Leg 2/3)", bot.sent[1][1])

                # 4) Close + immediate reopen on same (symbol, sleeve) with new opened_at_ms
                sdb = StateDB(state_path)
                sdb.save_paper_state(
                    _core_state_payload(
                        open_positions={"BTCUSDT:CTA": _core_pos(opened_at_ms=2000, entry=99000.0, legs_filled=1)},
                        closed_trades=[
                            _core_trade(
                                trade_id="t-1000",
                                opened_at_ms=1000,
                                closed_at_ms=1500,
                                entry=95500.0,
                                exit_px=98400.0,
                                legs_filled=2,
                                net_pnl=214.50,
                                net_r=2.15,
                                exit_reason="TRAIL_STOP",
                            )
                        ],
                    )
                )
                sdb.close()
                ev3 = watcher.poll_once()
                self.assertEqual(len(ev3), 2)
                joined = "\n---\n".join(msg for _, msg in bot.sent[2:])
                self.assertIn("🔴 CLOSED · [Core H1 · $10k] (TRAIL_STOP)", joined)
                self.assertIn("+$214.50 (+2.15R)", joined)
                self.assertIn("• Pool Equity:", joined)
                self.assertIn("• Free Margin:", joined)
                self.assertIn("🟢 OPENED · [Core H1 · $10k]", joined)

                # 5) Close without matching paper_trades row -> fallback EXIT_RECORD_PENDING
                sdb = StateDB(state_path)
                sdb.save_paper_state(
                    _core_state_payload(
                        open_positions={},
                        closed_trades=[
                            _core_trade(
                                trade_id="t-1000",
                                opened_at_ms=1000,
                                closed_at_ms=1500,
                            )
                        ],
                    )
                )
                sdb.close()
                ev4 = watcher.poll_once()
                self.assertEqual(len(ev4), 1)
                self.assertIn("🔴 CLOSED · [Core H1 · $10k] (EXIT_RECORD_PENDING)", bot.sent[-1][1])
            finally:
                db.close()

    def test_advisor_open_legs_close_and_record_notified_suppression(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "state.sqlite"
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot = _FakeNotifier()
                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(state_path),
                    bot_client=bot,
                    allowed_user_id="123456",
                )
                # Before init, record_notified_advisor_open must be a no-op
                db.record_notified_advisor_open({"position_id": "pos-noop"})
                self.assertIsNone(db.get_kv(OPEN_BOOK_WATCHER_KV_KEY))

                # Initialize baseline
                watcher.poll_once()
                self.assertEqual(bot.sent, [])

                # Card 1: opened via normal path -> watcher emits OPENED, LEG 2/3, LEG 3/3, CLOSED_MANUAL
                now = _seed_advisor_card(db, card_id="card-sol-1", symbol="SOLUSDT", msg_id="m-1")
                p1 = db.approve_card_to_paper("card-sol-1", fill_price=200.0, opened_at_utc=now)
                watcher.poll_once(now_utc=now + timedelta(seconds=31))
                self.assertIn("🟢 OPENED · [ADVISOR]", bot.sent[-1][1])
                self.assertIn("• Card ID: card-sol-1", bot.sent[-1][1])

                db.add_pyramid_leg(p1["position_id"], fill_price=204.0)
                watcher.poll_once(now_utc=now + timedelta(seconds=40))
                self.assertIn("🟢 LEG ADDED · [ADVISOR]", bot.sent[-1][1])
                self.assertIn("(Leg 2/3)", bot.sent[-1][1])

                db.add_pyramid_leg(p1["position_id"], fill_price=208.0)
                watcher.poll_once(now_utc=now + timedelta(seconds=50))
                self.assertIn("🟢 LEG ADDED · [ADVISOR]", bot.sent[-1][1])
                self.assertIn("(Leg 3/3)", bot.sent[-1][1])

                db.close_paper_position(p1["position_id"], exit_price=220.0, closed_at_utc=now + timedelta(hours=1))
                watcher.poll_once(now_utc=now + timedelta(hours=1, seconds=5))
                self.assertIn("🔴 CLOSED · [ADVISOR] (CLOSED_MANUAL)", bot.sent[-1][1])
                self.assertIn("• Pool Equity:", bot.sent[-1][1])
                self.assertIn("• Free Margin:", bot.sent[-1][1])

                # Card 2: pre-recorded via record_notified_advisor_open -> watcher skips OPENED, still sends LEG 2/3
                _seed_advisor_card(db, card_id="card-eth-2", symbol="ETHUSDT", msg_id="m-2")
                p2 = db.approve_card_to_paper("card-eth-2", fill_price=200.0, opened_at_utc=now)
                db.record_notified_advisor_open(p2, now_utc=now)
                sent_before = len(bot.sent)
                self.assertEqual(watcher.poll_once(now_utc=now + timedelta(hours=1, seconds=10)), [])
                self.assertEqual(len(bot.sent), sent_before)

                db.add_pyramid_leg(p2["position_id"], fill_price=204.0)
                watcher.poll_once(now_utc=now + timedelta(hours=1, seconds=20))
                self.assertEqual(len(bot.sent), sent_before + 1)
                self.assertIn("🟢 LEG ADDED · [ADVISOR]", bot.sent[-1][1])
                self.assertIn("(Leg 2/3)", bot.sent[-1][1])
            finally:
                db.close()

    def test_per_event_commit_retries_failed_delivery_and_unhealthy_core_skips_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "state.sqlite"
            sdb = StateDB(state_path)
            sdb.save_paper_state(_core_state_payload())
            sdb.close()

            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot = _FakeNotifier(fail_on_substring="ETHUSDT")
                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(state_path),
                    bot_client=bot,
                    allowed_user_id="123456",
                )
                watcher.poll_once()

                # Open two Advisor positions; first succeeds, second fails once on send_message
                now = _seed_advisor_card(db, card_id="card-btc-1", symbol="BTCUSDT", msg_id="m-r1")
                _seed_advisor_card(db, card_id="card-eth-2", symbol="ETHUSDT", msg_id="m-r2")
                db.approve_card_to_paper("card-btc-1", fill_price=200.0, opened_at_utc=now)
                db.approve_card_to_paper("card-eth-2", fill_price=200.0, opened_at_utc=now + timedelta(seconds=1))

                with self.assertRaises(RuntimeError):
                    watcher.poll_once(now_utc=now + timedelta(seconds=35))
                self.assertEqual(len(bot.sent), 1)
                self.assertIn("BTCUSDT", bot.sent[0][1])

                # Next poll retries ETHUSDT only, does NOT duplicate BTCUSDT
                watcher.poll_once(now_utc=now + timedelta(seconds=45))
                self.assertEqual(len(bot.sent), 2)
                self.assertIn("ETHUSDT", bot.sent[1][1])

                # Verify Core open position + unhealthy state.sqlite read skips Core diffing
                sdb = StateDB(state_path)
                sdb.save_paper_state(_core_state_payload(open_positions={"BTCUSDT:CTA": _core_pos()}))
                sdb.close()
                watcher.poll_once()
                self.assertEqual(len(bot.sent), 3)

                before_hash = hashlib.sha256(state_path.read_bytes()).hexdigest()
                reader = ReadOnlyCoreReader(state_path)
                _ = reader.load_open_book_state()
                self.assertEqual(hashlib.sha256(state_path.read_bytes()).hexdigest(), before_hash)

                with patch.object(
                    reader,
                    "load_open_book_state",
                    return_value={"healthy": False, "open_positions": [], "recent_trades": []},
                ):
                    watcher.core_reader = reader
                    watcher.poll_once()
                # Must not emit false CLOSED alert for BTCUSDT:CTA
                self.assertEqual(len(bot.sent), 3)

                # Real corrupt state.sqlite file -> load_open_book_state returns healthy=False & skips Core diff
                corrupt_path = root / "corrupt_state.sqlite"
                corrupt_path.write_text("not a sqlite db", encoding="utf-8")
                corrupt_reader = ReadOnlyCoreReader(corrupt_path)
                corrupt_snap = corrupt_reader.load_open_book_state()
                self.assertFalse(corrupt_snap["healthy"])
                watcher.core_reader = corrupt_reader
                watcher.poll_once()
                self.assertEqual(len(bot.sent), 3)
            finally:
                db.close()

    def test_advisor_opened_grace_window_prevents_auto_book_race(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot = _FakeNotifier()
                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(root / "state.sqlite"),
                    bot_client=bot,
                    allowed_user_id="123456",
                )
                t0 = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)
                watcher.poll_once(now_utc=t0)

                _seed_advisor_card(db, card_id="card-grace-1", symbol="LINKUSDT", msg_id="m-grace")
                db.approve_card_to_paper("card-grace-1", fill_price=200.0, opened_at_utc=t0)

                # Within 30s grace window (t0 + 10s) -> deferred, 0 alerts
                self.assertEqual(watcher.poll_once(now_utc=t0 + timedelta(seconds=10)), [])
                self.assertEqual(bot.sent, [])

                # Past 30s grace window (t0 + 31s) without record_notified_advisor_open -> emits OPENED
                events = watcher.poll_once(now_utc=t0 + timedelta(seconds=31))
                self.assertEqual(len(events), 1)
                self.assertIn("🟢 OPENED · [ADVISOR]", bot.sent[0][1])
            finally:
                db.close()

    def test_watcher_detects_new_entry_under_v35_cta_core_h1_account_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "state.sqlite"
            sdb = StateDB(state_path)
            sdb.save_paper_state(_core_state_payload(), account_key="v3.5-cta-core-h1")
            sdb.close()

            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot = _FakeNotifier()
                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(state_path),
                    bot_client=bot,
                    allowed_user_id="123456",
                )
                self.assertEqual(watcher.poll_once(), [])

                sdb = StateDB(state_path)
                sdb.save_paper_state(
                    _core_state_payload(
                        open_positions={"BTCUSDT": _core_pos(symbol="BTCUSDT", direction="SHORT")}
                    ),
                    account_key="v3.5-cta-core-h1",
                )
                sdb.close()

                events = watcher.poll_once()
                self.assertEqual(len(events), 1)
                self.assertIn("🟢 OPENED · [Core H1 · $10k]", bot.sent[0][1])
                self.assertIn("BTCUSDT · SHORT", bot.sent[0][1])
            finally:
                db.close()

    def test_advisor_open_book_alerts_include_tp_when_present(self) -> None:
        adv_pos = {
            "symbol": "BTCUSDT",
            "direction": "SHORT",
            "leverage": 10.0,
            "legs_filled": 1,
            "entry_price": 52690.30,
            "trail_stop": 59241.18,
            "take_profit": 49380.0,
            "notional_usdt": 1000.0,
            "margin_allocated_usdt": 100.0,
            "risk_usdt": 100.0,
            "card_id": "card-tp-1",
        }
        opened_msg = format_open_book_opened("ADVISOR", adv_pos)
        self.assertIn("• Take Profit: $49,380.00", opened_msg)
        self.assertIn("• Card ID: card-tp-1", opened_msg)
        leg_msg = format_open_book_leg_added("ADVISOR", {**adv_pos, "legs_filled": 2})
        self.assertIn("• Take Profit: $49,380.00", leg_msg)

        adv_no_tp = {**adv_pos, "take_profit": None}
        self.assertNotIn("Take Profit:", format_open_book_opened("ADVISOR", adv_no_tp))
        self.assertNotIn("Take Profit:", format_open_book_leg_added("ADVISOR", adv_no_tp))

        core_msg = format_open_book_opened(
            "CORE",
            {
                "symbol": "BTCUSDT",
                "sleeve": "CTA",
                "direction": "SHORT",
                "leverage": 5.0,
                "legs_filled": 1,
                "entry": 52000.0,
                "trail_stop": 55000.0,
                "take_profit": 49000.0,
                "notional": 1000.0,
                "margin_allocated_usdt": 200.0,
                "risk_usdt": 100.0,
            },
        )
        self.assertNotIn("Take Profit:", core_msg)
        self.assertNotIn("Card ID:", core_msg)

    def test_poll_once_advisor_alerts_preserve_take_profit_from_signal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot = _FakeNotifier()
                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(root / "state.sqlite"),
                    bot_client=bot,
                    allowed_user_id="123456",
                )
                watcher.poll_once()

                t0 = _seed_advisor_card(
                    db,
                    card_id="card-tp-e2e",
                    symbol="BTCUSDT",
                    direction="SHORT",
                    entry_ref=52690.30,
                    initial_stop=59241.18,
                    take_profit=49380.0,
                    msg_id="m-tp-e2e",
                )
                pos = db.approve_card_to_paper(
                    "card-tp-e2e",
                    fill_price=52690.30,
                    opened_at_utc=t0,
                )
                ev_open = watcher.poll_once(now_utc=t0 + timedelta(seconds=31))
                self.assertEqual(len(ev_open), 1)
                self.assertIn("• Take Profit: $49,380.00", bot.sent[-1][1])

                db.add_pyramid_leg(pos["position_id"], fill_price=51500.0)
                ev_leg = watcher.poll_once(now_utc=t0 + timedelta(seconds=35))
                self.assertEqual(len(ev_leg), 1)
                self.assertIn("🟢 LEG ADDED · [ADVISOR]", bot.sent[-1][1])
                self.assertIn("(Leg 2/3)", bot.sent[-1][1])
                self.assertIn("• Take Profit: $49,380.00", bot.sent[-1][1])
            finally:
                db.close()

    def test_stale_bar_missed_close_emits_once_and_silently_baselines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_dir = root / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            scan_path = cache_dir / "paper_scan_latest.json"
            # Pre-existing stale skip before first boot -> silent baseline
            scan_path.write_text(
                json.dumps(
                    {
                        "scanned_at_utc": "2026-12-05T01:48:00+00:00",
                        "diagnostics": {
                            "ETHUSDT": {
                                "bar_close_ms": 1796428799999,
                                "blocking_reason": "STALE_BAR_MISSED_CLOSE (108m old)",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot = _FakeNotifier()
                reader = ReadOnlyCoreReader(root / "state.sqlite", core_data_dir=root)
                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=reader,
                    bot_client=bot,
                    allowed_user_id="123456",
                )
                self.assertEqual(watcher.poll_once(), [])
                self.assertEqual(bot.sent, [])

                # New STALE_BAR_MISSED_CLOSE & ADVERSE_QUOTE_DRIFT_SKIP arrive -> logged in SQLite KV ONLY, ZERO DMs
                scan_path.write_text(
                    json.dumps(
                        {
                            "scanned_at_utc": "2026-12-06T01:30:00+00:00",
                            "diagnostics": {
                                "ETHUSDT": {
                                    "bar_close_ms": 1796428799999,
                                    "blocking_reason": "STALE_BAR_MISSED_CLOSE (108m old)",
                                },
                                "BTCUSDT": {
                                    "bar_close_ms": 1796515199999,
                                    "blocking_reason": "STALE_BAR_MISSED_CLOSE (90m old)",
                                },
                                "SOLUSDT": {
                                    "bar_close_ms": 1796515199999,
                                    "blocking_reason": "ADVERSE_QUOTE_DRIFT_SKIP (+80 bps)",
                                },
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                events = watcher.poll_once()
                self.assertEqual(events, [])
                self.assertEqual(bot.sent, [])
                kv = db.get_kv(OPEN_BOOK_WATCHER_KV_KEY)
                alerted = set(kv.get("stale_bar_alerted_keys") or [])
                self.assertIn("v3.5-cta-core-h1:BTCUSDT:1796515199999", alerted)
                self.assertIn("v3.5-cta-core-h1:SOLUSDT:1796515199999", alerted)

                # Re-poll same scan -> still zero DMs
                self.assertEqual(watcher.poll_once(), [])
                self.assertEqual(bot.sent, [])
            finally:
                db.close()

    def test_short_tp_full_exit_and_chandelier_trail_two_loop_watcher(self) -> None:
        def _bars(rows: list[tuple[float, float, float, float]], start_utc: datetime) -> list[Candle]:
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

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot = _FakeNotifier()
                mark_by_sym: dict[str, float] = {"BTCUSDT": 49500.0}
                bars_by_sym: dict[str, list[Candle]] = {}

                monitor = AdvisorPositionMonitor(
                    db=db,
                    price_fetcher=lambda syms: {s: mark_by_sym[s] for s in syms if s in mark_by_sym},
                    klines_fetcher=lambda sym, end_ms: bars_by_sym.get(sym, []),
                    auto_pyramid=False,
                )
                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(root / "state.sqlite"),
                    bot_client=bot,
                    allowed_user_id="123456",
                    position_monitor=monitor,
                )
                t0 = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
                watcher.poll_once(now_utc=t0)

                # Scenario 1: SHORT with TP = 47000 closes 100% immediately on 15s poll when mark = 46566
                _seed_advisor_card(
                    db,
                    card_id="card-short-tp-47k",
                    symbol="BTCUSDT",
                    direction="SHORT",
                    entry_ref=50000.0,
                    initial_stop=52000.0,
                    take_profit=47000.0,
                    msg_id="m-sc1",
                )
                p1 = db.approve_card_to_paper("card-short-tp-47k", fill_price=50000.0, opened_at_utc=t0)
                db.record_notified_advisor_open(p1, now_utc=t0)

                mark_by_sym["BTCUSDT"] = 46566.0
                ev1 = watcher.poll_once(now_utc=t0 + timedelta(seconds=15))
                self.assertEqual(len(ev1), 1)
                self.assertEqual(db.list_open_paper_positions(), [])
                closed1 = db.list_closed_paper_positions(limit=5)[0]
                self.assertEqual(closed1["status"], "CLOSED_TP")
                self.assertEqual(closed1["exit_reason"], "TAKE_PROFIT")
                self.assertAlmostEqual(closed1["exit_price"], 46566.0)
                self.assertIn("🔴 CLOSED · [ADVISOR] (TAKE_PROFIT)", bot.sent[-1][1])
                self.assertIn("• Pool Equity:", bot.sent[-1][1])
                self.assertIn("• Free Margin:", bot.sent[-1][1])
                # Idempotent on re-poll
                self.assertEqual(watcher.poll_once(now_utc=t0 + timedelta(seconds=30)), [])

                # Scenario 2: SHORT without TP (take_profit=None) ratchets trail_stop down on new 4H lows
                # and closes 100% when mark rebounds across trail_stop (CHANDELIER_TRAIL)
                t1 = datetime(2026, 12, 5, 0, 0, tzinfo=timezone.utc)
                _seed_advisor_card(
                    db,
                    card_id="card-short-no-tp",
                    symbol="BTCUSDT",
                    direction="SHORT",
                    entry_ref=50000.0,
                    initial_stop=52000.0,
                    take_profit=None,
                    msg_id="m-sc2",
                    created_at_utc=t1,
                )
                p2 = db.approve_card_to_paper("card-short-no-tp", fill_price=50000.0, opened_at_utc=t1)
                db.record_notified_advisor_open(p2, now_utc=t1)
                self.assertAlmostEqual(p2["trail_stop"], 52000.0)
                self.assertAlmostEqual(p2["extreme_price"], 50000.0)

                # 14 warm-up 4H bars with TR=400, then bar after t1 drops to 47000 (ATR~400 -> trail ~ 48200)
                bars_by_sym["BTCUSDT"] = _bars(
                    [(50000.0, 50200.0, 49800.0, 50000.0)] * 14
                    + [
                        (50000.0, 50100.0, 47000.0, 47400.0),  # new low 47000
                        (47400.0, 48100.0, 47300.0, 47900.0),  # higher low -> trail must NOT widen
                    ],
                    start_utc=t1 - timedelta(hours=14 * 4),
                )
                mark_by_sym["BTCUSDT"] = 47900.0
                self.assertEqual(watcher.poll_once(now_utc=t1 + timedelta(hours=8, seconds=15)), [])
                open2 = db.list_open_paper_positions()[0]
                self.assertAlmostEqual(open2["extreme_price"], 47000.0)
                self.assertLess(open2["trail_stop"], 50000.0)  # ratcheted below initial_stop and entry
                ratcheted_stop2 = open2["trail_stop"]

                # Rebound crosses ratcheted trail_stop -> 100% close via CHANDELIER_TRAIL
                mark_by_sym["BTCUSDT"] = ratcheted_stop2 + 5.0
                ev2 = watcher.poll_once(now_utc=t1 + timedelta(hours=8, seconds=30))
                self.assertEqual(len(ev2), 1)
                self.assertEqual(db.list_open_paper_positions(), [])
                closed2 = db.list_closed_paper_positions(limit=5)[0]
                self.assertEqual(closed2["status"], "CLOSED_TRAIL")
                self.assertEqual(closed2["exit_reason"], "CHANDELIER_TRAIL")
                self.assertGreater(closed2["realized_pnl_usdt"], 0.0)
                self.assertIn("🔴 CLOSED · [ADVISOR] (CHANDELIER_TRAIL)", bot.sent[-1][1])

                # Scenario 3: SHORT with TP = 42000 (not yet reached) ratchets trail_stop below entry_price
                # on new 4H lows and locks in profit via CHANDELIER_TRAIL on reversal before 42000
                t2 = datetime(2026, 12, 6, 0, 0, tzinfo=timezone.utc)
                _seed_advisor_card(
                    db,
                    card_id="card-short-tp-42k",
                    symbol="BTCUSDT",
                    direction="SHORT",
                    entry_ref=50000.0,
                    initial_stop=52000.0,
                    take_profit=42000.0,
                    msg_id="m-sc3",
                    created_at_utc=t2,
                )
                p3 = db.approve_card_to_paper("card-short-tp-42k", fill_price=50000.0, opened_at_utc=t2)
                db.record_notified_advisor_open(p3, now_utc=t2)

                bars_by_sym["BTCUSDT"] = _bars(
                    [(50000.0, 50200.0, 49800.0, 50000.0)] * 14
                    + [(50000.0, 50050.0, 43500.0, 44000.0)],
                    start_utc=t2 - timedelta(hours=14 * 4),
                )
                mark_by_sym["BTCUSDT"] = 44000.0  # above TP 42000
                self.assertEqual(watcher.poll_once(now_utc=t2 + timedelta(hours=4, seconds=15)), [])
                open3 = db.list_open_paper_positions()[0]
                self.assertAlmostEqual(open3["extreme_price"], 43500.0)
                self.assertLess(open3["trail_stop"], 50000.0)
                ratcheted_stop3 = open3["trail_stop"]

                # Reversal hits ratcheted trail_stop before TP 42000 -> locks in profit
                mark_by_sym["BTCUSDT"] = ratcheted_stop3 + 10.0
                ev3 = watcher.poll_once(now_utc=t2 + timedelta(hours=4, seconds=30))
                self.assertEqual(len(ev3), 1)
                self.assertEqual(db.list_open_paper_positions(), [])
                closed3 = db.list_closed_paper_positions(limit=5)[0]
                self.assertEqual(closed3["status"], "CLOSED_TRAIL")
                self.assertEqual(closed3["exit_reason"], "CHANDELIER_TRAIL")
                self.assertGreater(closed3["realized_pnl_usdt"], 0.0)
                self.assertIn("🔴 CLOSED · [ADVISOR] (CHANDELIER_TRAIL)", bot.sent[-1][1])
            finally:
                db.close()

    def test_sweep_closed_within_grace_window_retries_failed_dm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot = _FakeNotifier(fail_on_substring="TAKE_PROFIT")
                monitor = AdvisorPositionMonitor(
                    db=db,
                    price_fetcher=lambda syms: {"BTCUSDT": 46566.0},
                    klines_fetcher=None,
                )
                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(root / "state.sqlite"),
                    bot_client=bot,
                    allowed_user_id="123456",
                    position_monitor=monitor,
                )
                t0 = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
                watcher.poll_once(now_utc=t0)

                _seed_advisor_card(
                    db,
                    card_id="card-grace-tp",
                    symbol="BTCUSDT",
                    direction="SHORT",
                    entry_ref=50000.0,
                    initial_stop=52000.0,
                    take_profit=47000.0,
                    msg_id="m-grace-tp",
                )
                db.approve_card_to_paper("card-grace-tp", fill_price=50000.0, opened_at_utc=t0)

                # First poll sweeps & closes at TP inside grace window, then Telegram 429 fails send
                with self.assertRaises(RuntimeError):
                    watcher.poll_once(now_utc=t0 + timedelta(seconds=10))
                self.assertEqual(db.list_open_paper_positions(), [])

                # Next poll retries and delivers CLOSED DM exactly once
                ev = watcher.poll_once(now_utc=t0 + timedelta(seconds=25))
                self.assertEqual(len(ev), 1)
                self.assertIn("🔴 CLOSED · [ADVISOR] (TAKE_PROFIT)", bot.sent[-1][1])
                self.assertEqual(watcher.poll_once(now_utc=t0 + timedelta(seconds=40)), [])
            finally:
                db.close()

    def test_closed_alerts_include_post_close_equity_and_free_margin_across_all_books(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_path = root / "state.sqlite"
            t0 = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

            sdb = StateDB(state_path)
            sdb.save_paper_state(
                {
                    "strategy_version": "v3.5-cta-core-h1",
                    "mode": "PAPER",
                    "initial_equity_usdt": 10000.0,
                    "equity_usdt": 10000.0,
                    "open_positions": {
                        "BTCUSDT:CTA": _core_pos(symbol="BTCUSDT", opened_at_ms=1000, margin=400.0),
                    },
                    "closed_trades": [],
                },
                account_key="v3.5-cta-core-h1",
            )
            sdb.save_paper_state(
                {
                    "strategy_version": "cta-s2-500",
                    "mode": "PAPER",
                    "initial_equity_usdt": 500.0,
                    "equity_usdt": 500.0,
                    "open_positions": {
                        "ETHUSDT": _core_pos(symbol="ETHUSDT", opened_at_ms=2000, margin=50.0, entry=3000.0, trail_stop=2900.0),
                    },
                    "closed_trades": [],
                },
                account_key="cta-s2-500",
            )
            sdb.close()

            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot = _FakeNotifier()
                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(state_path),
                    bot_client=bot,
                    allowed_user_id="123456",
                    repo_root=Path(__file__).resolve().parent.parent,
                )
                self.assertEqual(watcher.poll_once(now_utc=t0), [])

                # 1) Open two Advisor positions (SOLUSDT margin=100, XRPUSDT margin=150), close SOLUSDT (+$150-ish)
                _seed_advisor_card(
                    db,
                    card_id="c-adv-sol",
                    symbol="SOLUSDT",
                    direction="LONG",
                    entry_ref=200.0,
                    initial_stop=190.0,
                    msg_id="m-adv-1",
                    created_at_utc=t0,
                )
                p_sol = db.approve_card_to_paper("c-adv-sol", fill_price=200.0, opened_at_utc=t0)
                db.record_notified_advisor_open(p_sol, now_utc=t0)

                _seed_advisor_card(
                    db,
                    card_id="c-adv-xrp",
                    symbol="XRPUSDT",
                    direction="LONG",
                    entry_ref=2.0,
                    initial_stop=1.9,
                    msg_id="m-adv-2",
                    created_at_utc=t0,
                )
                p_xrp = db.approve_card_to_paper("c-adv-xrp", fill_price=2.0, opened_at_utc=t0)
                db.record_notified_advisor_open(p_xrp, now_utc=t0)

                closed_sol = db.close_paper_position(
                    p_sol["position_id"],
                    exit_price=230.0,
                    status="CLOSED_TP",
                    exit_reason="TAKE_PROFIT",
                    closed_at_utc=t0 + timedelta(hours=2),
                )
                adv_realized = float(closed_sol["realized_pnl_usdt"])
                expected_shared_eq = 10000.0 + adv_realized
                expected_shared_ret = (expected_shared_eq - 10000.0) / 10000.0 * 100.0
                # Open remaining in shared pool: Core H1 BTCUSDT (400) + Advisor XRPUSDT (100)
                expected_shared_free = expected_shared_eq - 400.0 - float(p_xrp["margin_allocated_usdt"])

                ev_adv = watcher.poll_once(now_utc=t0 + timedelta(hours=2, seconds=10))
                self.assertEqual(len(ev_adv), 1)
                adv_msg = bot.sent[-1][1]
                self.assertIn("🔴 CLOSED · [ADVISOR] (TAKE_PROFIT)", adv_msg)
                self.assertIn(f"• Pool Equity: ${expected_shared_eq:,.2f} ({expected_shared_ret:+.2f}%)", adv_msg)
                self.assertIn(f"• Free Margin: ${expected_shared_free:,.2f}", adv_msg)

                # 2) Close Core H1 BTCUSDT (+$300 net) & CTA S2 ETHUSDT (+$25 net)
                sdb = StateDB(state_path)
                sdb.save_paper_state(
                    {
                        "strategy_version": "v3.5-cta-core-h1",
                        "mode": "PAPER",
                        "initial_equity_usdt": 10000.0,
                        "equity_usdt": 10300.0,
                        "open_positions": {},
                        "closed_trades": [
                            _core_trade(
                                trade_id="t-h1-1",
                                symbol="BTCUSDT",
                                opened_at_ms=1000,
                                closed_at_ms=7201000,
                                net_pnl=300.0,
                                net_r=1.5,
                                exit_reason="TRAIL_STOP",
                            )
                        ],
                    },
                    account_key="v3.5-cta-core-h1",
                )
                sdb.save_paper_state(
                    {
                        "strategy_version": "cta-s2-500",
                        "mode": "PAPER",
                        "initial_equity_usdt": 500.0,
                        "equity_usdt": 525.0,
                        "open_positions": {},
                        "closed_trades": [
                            _core_trade(
                                trade_id="t-s2-1",
                                symbol="ETHUSDT",
                                opened_at_ms=2000,
                                closed_at_ms=3602000,
                                entry=3000.0,
                                exit_px=3100.0,
                                net_pnl=25.0,
                                net_r=3.33,
                                exit_reason="TRAIL_STOP",
                            )
                        ],
                    },
                    account_key="cta-s2-500",
                )
                sdb.close()

                ev_core = watcher.poll_once(now_utc=t0 + timedelta(hours=3))
                self.assertEqual(len(ev_core), 2)
                h1_msg = next(m for _, m in bot.sent[-2:] if "[Core H1 · $10k]" in m)
                s2_msg = next(m for _, m in bot.sent[-2:] if "[CTA S2 · $500]" in m)

                exp_h1_eq = 10300.0 + adv_realized
                exp_h1_ret = (exp_h1_eq - 10000.0) / 10000.0 * 100.0
                exp_h1_free = exp_h1_eq - float(p_xrp["margin_allocated_usdt"])
                self.assertIn("🔴 CLOSED · [Core H1 · $10k] (TRAIL_STOP)", h1_msg)
                self.assertIn(f"• Pool Equity: ${exp_h1_eq:,.2f} ({exp_h1_ret:+.2f}%)", h1_msg)
                self.assertIn(f"• Free Margin: ${exp_h1_free:,.2f}", h1_msg)

                # CTA S2 ($500) stays strictly isolated (no Advisor PnL / margin contamination)
                self.assertIn("🔴 CLOSED · [CTA S2 · $500] (TRAIL_STOP)", s2_msg)
                self.assertIn("• Pool Equity: $525.00 (+5.00%)", s2_msg)
                self.assertIn("• Free Margin: $525.00", s2_msg)
            finally:
                db.close()

    def test_paper_scan_heartbeat_watchdog_alerts_once_and_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_dir = root / "cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            scan_file = cache_dir / "paper_scan_latest.json"
            state_path = root / "state.sqlite"
            sdb = StateDB(state_path)
            sdb.save_paper_state(_core_state_payload())
            sdb.close()

            t0 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
            scan_file.write_text(
                json.dumps({"scanned_at_utc": (t0 - timedelta(hours=5)).isoformat().replace("+00:00", "Z")}),
                encoding="utf-8",
            )

            db = AdvisorDB(root / "advisor.sqlite")
            try:
                bot = _FakeNotifier()
                watcher = OpenBookWatcher(
                    db=db,
                    core_reader=ReadOnlyCoreReader(state_path, core_data_dir=root),
                    bot_client=bot,
                    allowed_user_id="123456",
                    heartbeat_max_age_min=270,
                )
                # First poll baselines silently
                watcher.poll_once(now_utc=t0)
                self.assertEqual(len(bot.sent), 0)

                # Second poll emits exactly one stale heartbeat alert
                watcher.poll_once(now_utc=t0 + timedelta(seconds=15))
                self.assertEqual(len(bot.sent), 1)
                self.assertIn("⚠️ PAPER DAEMON STALE", bot.sent[0][1])

                # Third poll while still stale does NOT duplicate
                watcher.poll_once(now_utc=t0 + timedelta(seconds=30))
                self.assertEqual(len(bot.sent), 1)

                # Fresh scan arrives -> single recovery alert
                scan_file.write_text(
                    json.dumps({"scanned_at_utc": (t0 + timedelta(minutes=1)).isoformat().replace("+00:00", "Z")}),
                    encoding="utf-8",
                )
                watcher.poll_once(now_utc=t0 + timedelta(minutes=2))
                self.assertEqual(len(bot.sent), 2)
                self.assertIn("✅ PAPER DAEMON RECOVERED", bot.sent[1][1])
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
