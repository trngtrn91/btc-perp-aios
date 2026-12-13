from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from engine.storage.db import StateDB

from advisor.models import ManualExecutionCard, ParsedSignal, PyramidLeg
from advisor.storage import ADVISOR_SIDE_FRICTION, AdvisorDB


def _seed_card(
    db: AdvisorDB,
    *,
    card_id: str = "card-btcusdt-test1",
    symbol: str = "BTCUSDT",
    direction: str = "LONG",
    entry_ref: float = 60000.0,
    initial_stop: float = 57600.0,
    leverage: float = 10.0,
    risk_usdt: float = 100.0,
    expires_delta: timedelta = timedelta(hours=24),
    msg_id: str = "m-1",
) -> datetime:
    now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
    sig = ParsedSignal(
        is_trade_signal=True,
        raw_ticker="BTC",
        symbol=symbol,
        direction=direction,
        entry_low=entry_ref,
        entry_high=entry_ref,
        stop_loss=initial_stop,
        take_profit=65000.0 if direction == "LONG" else 55000.0,
        leverage=leverage,
        confidence=0.9,
    )
    sig_id, _ = db.record_signal(
        source_type="CLI",
        source_chat_id="local",
        source_message_id=msg_id,
        raw_text="BTC setup",
        parsed_signal=sig,
        grade="PASS",
        reject_reasons=[],
        market_snapshot={"mark_price": entry_ref},
        created_at_utc=now,
        expires_at_utc=now + expires_delta,
    )
    # 50/30/20 split of 4,166.67 full notional -> ~2083.335, 1250.001, 833.334
    full_notional = 4000.0
    leg1_notional = full_notional * 0.50
    leg2_notional = full_notional * 0.30
    leg3_notional = full_notional * 0.20
    legs = (
        PyramidLeg(1, 50, entry_ref, leg1_notional / entry_ref, leg1_notional, leg1_notional / leverage),
        PyramidLeg(2, 30, entry_ref * 1.02, leg2_notional / (entry_ref * 1.02), leg2_notional, leg2_notional / leverage),
        PyramidLeg(3, 20, entry_ref * 1.04, leg3_notional / (entry_ref * 1.04), leg3_notional, leg3_notional / leverage),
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
        sl_distance_pct=4.0,
        atr14_pct=1.33,
        suggested_leverage=leverage,
        est_liq_price=54600.0 if direction == "LONG" else 65400.0,
        equity_snapshot_usdt=10000.0,
        risk_pct_applied=1.0,
        macro_size_mult=1.0,
        funding_size_mult=1.0,
        risk_usdt=risk_usdt,
        full_notional_usdt=full_notional,
        full_qty=full_notional / entry_ref,
        leg1_notional_usdt=leg1_notional,
        leg1_qty=leg1_notional / entry_ref,
        leg1_margin_usdt=leg1_notional / leverage,
        pyramid_legs=legs,
        warnings=(),
        gate_summary="G1-G7 PASS",
        source_label="CLI",
        signal_tp_ref=65000.0 if direction == "LONG" else 55000.0,
        created_at_utc=now,
        expires_at_utc=now + expires_delta,
    )
    db.record_manual_card(card, signal_id=sig_id, rendered_text="MANUAL EXECUTION CARD")
    return now


class TestAdvisorPaperPositions(unittest.TestCase):
    def test_approve_opens_leg1_and_blocks_duplicate_or_expired(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            try:
                now = _seed_card(db, card_id="card-valid-1", msg_id="m-valid")
                pos = db.approve_card_to_paper(
                    "card-valid-1", fill_price=60200.0, opened_at_utc=now
                )
                self.assertEqual(pos["card_id"], "card-valid-1")
                self.assertEqual(pos["status"], "OPEN")
                self.assertEqual(pos["legs_filled"], 1)
                self.assertAlmostEqual(pos["entry_price"], 60200.0)
                self.assertAlmostEqual(pos["notional_usdt"], 2000.0)
                self.assertAlmostEqual(pos["qty"], 2000.0 / 60200.0)
                self.assertAlmostEqual(pos["margin_allocated_usdt"], 200.0)
                self.assertAlmostEqual(pos["fees_paid_usdt"], 2000.0 * ADVISOR_SIDE_FRICTION)

                open_list = db.list_open_paper_positions()
                self.assertEqual(len(open_list), 1)
                self.assertEqual(open_list[0]["position_id"], pos["position_id"])

                with self.assertRaises(ValueError):
                    db.approve_card_to_paper("card-valid-1", fill_price=60200.0, opened_at_utc=now)

                _seed_card(
                    db,
                    card_id="card-expired-1",
                    expires_delta=timedelta(hours=-1),
                    msg_id="m-expired",
                )
                with self.assertRaises(ValueError):
                    db.approve_card_to_paper("card-expired-1", opened_at_utc=now)

                _seed_card(
                    db,
                    card_id="card-breached-long",
                    direction="LONG",
                    entry_ref=60000.0,
                    initial_stop=57600.0,
                    msg_id="m-breach-long",
                )
                with self.assertRaises(ValueError):
                    db.approve_card_to_paper(
                        "card-breached-long", fill_price=57500.0, opened_at_utc=now
                    )

                _seed_card(
                    db,
                    card_id="card-breached-short",
                    direction="SHORT",
                    entry_ref=60000.0,
                    initial_stop=62400.0,
                    msg_id="m-breach-short",
                )
                with self.assertRaises(ValueError):
                    db.approve_card_to_paper(
                        "card-breached-short", fill_price=62500.0, opened_at_utc=now
                    )
            finally:
                db.close()

    def test_add_pyramid_legs_and_close_long_and_short(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            try:
                now = _seed_card(
                    db,
                    card_id="card-long-1",
                    direction="LONG",
                    entry_ref=50000.0,
                    initial_stop=48000.0,
                    msg_id="m-long",
                )
                pos = db.approve_card_to_paper(
                    "card-long-1", fill_price=50000.0, opened_at_utc=now
                )
                pid = pos["position_id"]

                # Leg 2: 30% -> 1200 USDT @ 52000
                pos2 = db.add_pyramid_leg(pid, fill_price=52000.0)
                self.assertEqual(pos2["legs_filled"], 2)
                exp_qty2 = (2000.0 / 50000.0) + (1200.0 / 52000.0)
                exp_entry2 = (2000.0 + 1200.0) / exp_qty2
                self.assertAlmostEqual(pos2["qty"], exp_qty2)
                self.assertAlmostEqual(pos2["entry_price"], exp_entry2)
                self.assertAlmostEqual(pos2["notional_usdt"], 3200.0)
                self.assertAlmostEqual(pos2["margin_allocated_usdt"], 320.0)

                # Leg 3: 20% -> 800 USDT @ 54000
                pos3 = db.add_pyramid_leg(pid, fill_price=54000.0)
                self.assertEqual(pos3["legs_filled"], 3)
                self.assertAlmostEqual(pos3["notional_usdt"], 4000.0)
                self.assertAlmostEqual(pos3["margin_allocated_usdt"], 400.0)

                # 4th leg must fail
                with self.assertRaises(ValueError):
                    db.add_pyramid_leg(pid, fill_price=55000.0)

                # Mismatched expected_leg raises ValueError
                with self.assertRaises(ValueError):
                    db.add_pyramid_leg(pid, fill_price=55000.0, expected_leg=2)

                # Close LONG @ 56000
                closed_long = db.close_paper_position(
                    pid, exit_price=56000.0, closed_at_utc=now + timedelta(hours=3)
                )
                self.assertEqual(closed_long["status"], "CLOSED_MANUAL")
                gross_long = (56000.0 - pos3["entry_price"]) * pos3["qty"]
                exit_fee_long = 56000.0 * pos3["qty"] * ADVISOR_SIDE_FRICTION
                net_long = gross_long - (pos3["fees_paid_usdt"] + exit_fee_long)
                self.assertAlmostEqual(closed_long["realized_pnl_usdt"], net_long)
                self.assertAlmostEqual(closed_long["realized_r_multiple"], net_long / 100.0)

                # Cannot close twice
                with self.assertRaises(ValueError):
                    db.close_paper_position(pid, exit_price=56000.0)

                # Close SHORT @ lower price -> positive profit
                _seed_card(
                    db,
                    card_id="card-short-1",
                    direction="SHORT",
                    entry_ref=60000.0,
                    initial_stop=62400.0,
                    msg_id="m-short",
                )
                spos = db.approve_card_to_paper(
                    "card-short-1", fill_price=60000.0, opened_at_utc=now
                )
                closed_short = db.close_paper_position(
                    spos["position_id"], exit_price=58500.0, closed_at_utc=now + timedelta(hours=4)
                )
                self.assertGreater(closed_short["realized_pnl_usdt"], 0.0)
                self.assertEqual(len(db.list_open_paper_positions()), 0)
                self.assertEqual(len(db.list_closed_paper_positions()), 2)
            finally:
                db.close()

    def test_advisor_paper_mutations_never_touch_core_state_sqlite_or_paper_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            core_db_path = root / "state.sqlite"
            sdb = StateDB(core_db_path)
            sdb.save_paper_state(
                {"strategy_version": "v3.2-cta-core", "mode": "PAPER", "equity_usdt": 10000.0}
            )
            sdb.close()
            paper_json = root / "paper_state.json"
            paper_json.write_text('{"equity_usdt": 10000.0}', encoding="utf-8")

            before_db = hashlib.sha256(core_db_path.read_bytes()).hexdigest()
            before_json = hashlib.sha256(paper_json.read_bytes()).hexdigest()

            adv_db = AdvisorDB(root / "advisor.sqlite")
            try:
                now = _seed_card(adv_db, card_id="card-iso-1", msg_id="m-iso")
                pos = adv_db.approve_card_to_paper("card-iso-1", opened_at_utc=now)
                adv_db.add_pyramid_leg(pos["position_id"])
                adv_db.close_paper_position(pos["position_id"], exit_price=61000.0)
            finally:
                adv_db.close()

            self.assertEqual(hashlib.sha256(core_db_path.read_bytes()).hexdigest(), before_db)
            self.assertEqual(hashlib.sha256(paper_json.read_bytes()).hexdigest(), before_json)

    def test_approve_card_blocks_duplicate_open_symbol_and_allows_after_close(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = AdvisorDB(Path(tmp) / "advisor.sqlite")
            try:
                now = _seed_card(db, card_id="card-btc-1", symbol="BTCUSDT", msg_id="m-dup-1")
                _seed_card(db, card_id="card-btc-2", symbol="BTCUSDT", msg_id="m-dup-2")

                pos1 = db.approve_card_to_paper("card-btc-1", fill_price=60000.0, opened_at_utc=now)
                with self.assertRaises(ValueError):
                    db.approve_card_to_paper("card-btc-2", fill_price=60100.0, opened_at_utc=now)

                db.close_paper_position(pos1["position_id"], exit_price=61000.0, closed_at_utc=now)
                pos2 = db.approve_card_to_paper("card-btc-2", fill_price=61100.0, opened_at_utc=now)
                self.assertEqual(pos2["card_id"], "card-btc-2")
                self.assertEqual(pos2["status"], "OPEN")

                # Partial unique index also enforces open-symbol uniqueness at SQLite level
                with self.assertRaises(sqlite3.IntegrityError):
                    db.conn.execute(
                        """
                        INSERT INTO advisor_paper_positions (
                            position_id, card_id, signal_id, symbol, direction, status,
                            entry_price, initial_stop, trail_stop, est_liq_price, leverage,
                            legs_filled, pyramid_legs_json, qty, notional_usdt,
                            margin_allocated_usdt, risk_usdt, fees_paid_usdt, opened_at_utc
                        ) VALUES ('pos-raw-dup', 'card-raw-dup', NULL, 'BTCUSDT', 'LONG', 'OPEN',
                                  61100, 58000, 58000, 55000, 10, 1, '[]', 0.01, 611, 61.1, 100, 0.3, '2026-12-02T12:00:00+00:00')
                        """
                    )
            finally:
                db.close()
