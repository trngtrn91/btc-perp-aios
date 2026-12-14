from __future__ import annotations

import argparse
import json
import os
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from engine.storage.db import StateDB


def _load_dotenv(env_path: Path) -> None:
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


class SheetsReporter:
    """
    Async, non-blocking Google Sheets exporter backed by SQLite sheets_outbox.
    Supports TWO zero-hassle auth modes:
      1. Google Apps Script Webhook (recommended, 2-min setup, stdlib-only, no GCP needed):
         - GOOGLE_SHEETS_WEBHOOK_URL
         - GOOGLE_SHEETS_WEBHOOK_SECRET (optional shared secret)
      2. Google Cloud Service Account (gspread):
         - GOOGLE_SHEETS_SPREADSHEET_ID
         - GOOGLE_SERVICE_ACCOUNT_JSON
    """

    def __init__(self, db: StateDB, env_path: Path | None = None) -> None:
        self.db = db
        default_env = Path(__file__).resolve().parent.parent.parent / ".env"
        _load_dotenv(env_path or default_env)
        self.webhook_url = os.getenv("GOOGLE_SHEETS_WEBHOOK_URL", "").strip()
        self.webhook_secret = os.getenv("GOOGLE_SHEETS_WEBHOOK_SECRET", "").strip()
        self.spreadsheet_id = os.getenv("GOOGLE_SHEETS_SPREADSHEET_ID", "").strip()
        self.sa_json_path = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()

    @property
    def mode(self) -> str:
        if self.webhook_url:
            return "webhook"
        if self.spreadsheet_id and self.sa_json_path and Path(self.sa_json_path).exists():
            return "service_account"
        return "unconfigured"

    def enqueue_trade(self, trade: dict[str, Any], *, account_key: str | None = None) -> None:
        now = datetime.now(tz=timezone.utc).isoformat()
        trade_id = str(trade["trade_id"])
        idem_key = f"trade:{account_key}:{trade_id}" if account_key else f"trade:{trade_id}"
        self.db.enqueue_sheet_row(
            tab_name="Trade_Log",
            idempotency_key=idem_key,
            payload=trade,
            created_at_utc=now,
        )

    def enqueue_daily_summary(self, date_utc: str, summary: dict[str, Any]) -> None:
        now = datetime.now(tz=timezone.utc).isoformat()
        self.db.enqueue_sheet_row(
            tab_name="Daily_Summary",
            idempotency_key=f"daily:{date_utc}",
            payload=summary,
            created_at_utc=now,
        )

    def get_outbox_stats(self) -> dict[str, Any]:
        rows = self.db.conn.execute(
            "SELECT status, COUNT(*) as cnt FROM sheets_outbox GROUP BY status"
        ).fetchall()
        counts = {r["status"]: r["cnt"] for r in rows}
        return {
            "configured": self.mode != "unconfigured",
            "auth_mode": self.mode,
            "pending": counts.get("PENDING", 0),
            "synced": counts.get("SYNCED", 0),
            "failed": counts.get("FAILED", 0),
        }

    def _post_webhook(self, tab_name: str, idempotency_key: str, payload: dict[str, Any]) -> None:
        body = json.dumps(
            {
                "secret": self.webhook_secret,
                "tab_name": tab_name,
                "idempotency_key": idempotency_key,
                "row": payload,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            self.webhook_url,
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": "btc-perp-aios/0.1"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            if resp.status >= 400:
                raise RuntimeError(f"Webhook HTTP {resp.status}: {raw[:200]}")
            parsed = json.loads(raw) if raw.strip().startswith("{") else {"ok": True}
            if parsed.get("ok") is False:
                raise RuntimeError(f"Webhook error: {parsed.get('error', raw[:200])}")

    def flush_pending(self, dry_run: bool = False) -> dict[str, int]:
        pending = self.db.conn.execute(
            "SELECT id, tab_name, idempotency_key, payload_json, attempts FROM sheets_outbox WHERE status = 'PENDING' ORDER BY id ASC LIMIT 50"
        ).fetchall()
        if not pending:
            return {"processed": 0, "synced": 0, "queued": 0}

        if dry_run or self.mode == "unconfigured":
            return {"processed": 0, "synced": 0, "queued": len(pending)}

        synced = 0
        updates: list[tuple[str | None, str | None, int]] = []
        if self.mode == "webhook":
            for row in pending:
                try:
                    self._post_webhook(
                        row["tab_name"],
                        row["idempotency_key"],
                        json.loads(row["payload_json"]),
                    )
                    updates.append(("SYNCED", None, int(row["id"])))
                    synced += 1
                except Exception as exc:
                    updates.append((None, str(exc)[:300], int(row["id"])))
                    break
            with self.db.transaction():
                for new_status, err_txt, row_id in updates:
                    if new_status is not None:
                        self.db.conn.execute(
                            "UPDATE sheets_outbox SET status = ?, attempts = attempts + 1, last_error = NULL WHERE id = ?",
                            (new_status, row_id),
                        )
                    else:
                        self.db.conn.execute(
                            "UPDATE sheets_outbox SET attempts = attempts + 1, last_error = ? WHERE id = ?",
                            (err_txt, row_id),
                        )
            return {"processed": len(pending), "synced": synced, "queued": len(pending) - synced}

        # Service Account fallback via gspread
        try:
            import gspread  # type: ignore[import-not-found]

            gc = gspread.service_account(filename=self.sa_json_path)
            sh = gc.open_by_key(self.spreadsheet_id)
            for row in pending:
                ws = sh.worksheet(row["tab_name"])
                payload = json.loads(row["payload_json"])
                ws.append_row([str(v) for v in payload.values()], value_input_option="USER_ENTERED")
                updates.append(("SYNCED", None, int(row["id"])))
                synced += 1
        except Exception as exc:
            err_txt = str(exc)[:300]
            for row in pending[synced:]:
                updates.append((None, err_txt, int(row["id"])))

        if updates:
            with self.db.transaction():
                for new_status, err_txt, row_id in updates:
                    if new_status is not None:
                        self.db.conn.execute(
                            "UPDATE sheets_outbox SET status = ?, attempts = attempts + 1, last_error = NULL WHERE id = ?",
                            (new_status, row_id),
                        )
                    else:
                        self.db.conn.execute(
                            "UPDATE sheets_outbox SET attempts = attempts + 1, last_error = ? WHERE id = ?",
                            (err_txt, row_id),
                        )

        return {"processed": len(pending), "synced": synced, "queued": len(pending) - synced}


def main() -> None:
    parser = argparse.ArgumentParser(description="Flush or test Google Sheets reporting")
    parser.add_argument("--test", action="store_true", help="Send a test row to Daily_Summary")
    args = parser.parse_args()

    root = Path(__file__).resolve().parent.parent.parent
    db = StateDB(root / "data" / "state.sqlite")
    try:
        rep = SheetsReporter(db)
        if args.test:
            now = datetime.now(tz=timezone.utc)
            rep.enqueue_daily_summary(
                f"TEST-{now.strftime('%Y%m%d-%H%M%S')}",
                {
                    "date_utc": now.strftime("%Y-%m-%d %H:%M UTC"),
                    "mode": "PAPER_TEST",
                    "equity_usdt": 10000.0,
                    "note": "BTCPERP.OS connectivity test row",
                },
            )
        res = rep.flush_pending(dry_run=False)
        print(json.dumps({"mode": rep.mode, "flush": res, "stats": rep.get_outbox_stats()}, indent=2))
    finally:
        db.close()


if __name__ == "__main__":
    main()
