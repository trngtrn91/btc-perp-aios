from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from engine.execution.circuit_breaker import CircuitBreaker
from engine.storage.db import StateDB


class TestCircuitBreaker(unittest.TestCase):
    def test_persists_three_loss_lock_across_restart_and_resets_next_day(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.sqlite"
            day1_ms = 1_764_201_600_000  # 2025-11-27T00:00:00Z
            day2_ms = day1_ms + 86_400_000

            db1 = StateDB(db_path)
            cb1 = CircuitBreaker(db1, daily_dd_limit_pct=3.0, max_consecutive_losses=3)
            cb1.record_trade_result(day1_ms, 10000.0, -80.0)
            cb1.record_trade_result(day1_ms + 1000, 9920.0, -80.0)
            locked, reason = cb1.record_trade_result(day1_ms + 2000, 9840.0, -80.0)
            self.assertTrue(locked)
            self.assertIn("CONSECUTIVE_LOSSES", reason or "")
            db1.close()

            # Simulate process restart: new DB connection must still be locked on day 1
            db2 = StateDB(db_path)
            cb2 = CircuitBreaker(db2, daily_dd_limit_pct=3.0, max_consecutive_losses=3)
            locked_after, _ = cb2.is_locked(day1_ms + 5000, 9760.0)
            self.assertTrue(locked_after)

            # Next UTC day resets automatically
            locked_day2, _ = cb2.is_locked(day2_ms, 9760.0)
            self.assertFalse(locked_day2)
            db2.close()

    def test_circuit_breaker_rolls_back_with_transaction_and_restores_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            try:
                day_ms = 1_764_201_600_000
                cb = CircuitBreaker(
                    db,
                    daily_dd_limit_pct=7.5,
                    max_consecutive_losses=3,
                    account_key="v3.5-cta-core-h1",
                )
                snap = cb.snapshot_config()
                try:
                    with db.transaction():
                        cb.daily_dd_limit_pct = 3.75
                        cb.record_trade_result(day_ms, 10000.0, -450.0)
                        raise RuntimeError("abort transaction")
                except RuntimeError:
                    cb.restore_config(snap)

                self.assertEqual(cb.daily_dd_limit_pct, 7.5)
                locked, _ = cb.is_locked(day_ms + 1000, 10000.0)
                self.assertFalse(locked)
                dr = db.get_or_init_daily_state("2025-11-27", 10000.0, account_key="v3.5-cta-core-h1")
                self.assertEqual(dr["realized_pnl"], 0.0)
                self.assertEqual(dr["consecutive_losses"], 0)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
