from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from engine.reporting.sheets_reporter import SheetsReporter
from engine.storage.db import StateDB
from engine.strategy.macro_guard import evaluate_macro_regime

CALENDAR_PATH = Path(__file__).resolve().parent.parent / "config" / "macro_calendar.json"


class TestMacroAndSheets(unittest.TestCase):
    def test_fomc_blackout_halts_entries_and_caution_halves_size(self) -> None:
        # 2026-12-16T19:00:00Z is FOMC in macro_calendar.json
        inside_blackout = datetime(2026, 12, 16, 18, 20, tzinfo=timezone.utc)  # T-40m
        res_halt = evaluate_macro_regime(CALENDAR_PATH, now_utc=inside_blackout)
        self.assertEqual(res_halt["regime"], "HALT")
        self.assertEqual(res_halt["size_multiplier"], 0.0)

        inside_caution = datetime(2026, 12, 16, 16, 30, tzinfo=timezone.utc)  # T-150m
        res_red = evaluate_macro_regime(CALENDAR_PATH, now_utc=inside_caution)
        self.assertEqual(res_red["regime"], "REDUCE")
        self.assertEqual(res_red["size_multiplier"], 0.5)

        clear_day = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
        res_ok = evaluate_macro_regime(CALENDAR_PATH, now_utc=clear_day)
        self.assertEqual(res_ok["regime"], "ALLOW")
        self.assertEqual(res_ok["size_multiplier"], 1.0)

    def test_sheets_outbox_queues_idempotently_when_unconfigured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            rep = SheetsReporter(db, env_path=Path(tmp) / ".env")
            rep.webhook_url = ""
            rep.spreadsheet_id = ""
            rep.enqueue_trade({"trade_id": "t_001", "net_pnl": 120.0})
            rep.enqueue_trade({"trade_id": "t_001", "net_pnl": 120.0})  # duplicate ignored
            stats = rep.get_outbox_stats()
            self.assertEqual(stats["pending"], 1)
            self.assertEqual(stats["auth_mode"], "unconfigured")
            flush = rep.flush_pending(dry_run=True)
            self.assertEqual(flush["queued"], 1)
            db.close()

    def test_sheets_webhook_mode_flushes_and_marks_synced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = StateDB(Path(tmp) / "state.sqlite")
            rep = SheetsReporter(db, env_path=Path(tmp) / ".env")
            rep.webhook_url = "https://example.invalid/exec"
            rep.webhook_secret = "s3cr3t"
            sent: list[tuple[str, str, dict]] = []
            rep._post_webhook = lambda tab, key, row: sent.append((tab, key, row))  # type: ignore[method-assign]
            rep.enqueue_trade({"trade_id": "paper_0001", "net_pnl": 250.0})
            res = rep.flush_pending(dry_run=False)
            self.assertEqual(res["synced"], 1)
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], "Trade_Log")
            self.assertEqual(rep.get_outbox_stats()["synced"], 1)
            db.close()


if __name__ == "__main__":
    unittest.main()
