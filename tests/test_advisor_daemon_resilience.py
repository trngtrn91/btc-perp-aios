from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from advisor.cli import cmd_alert, supervise_async_task
from advisor.config import AdvisorConfig
from advisor.daemon_lock import AdvisorDaemonLockError, advisor_daemon_lock


def _make_config(root: Path, *, bot_token: str = "tok", allowed_user_id: str = "12345") -> AdvisorConfig:
    return AdvisorConfig(
        repo_root=root,
        advisor_db_path=root / "advisor.sqlite",
        state_db_path=root / "state.sqlite",
        core_data_dir=root,
        calendar_path=root / "macro_calendar.json",
        bot_token=bot_token,
        allowed_user_id=allowed_user_id,
        gemini_api_key="",
        llm_model="gemini-3.5-flash-lite",
        llm_daily_cap=60,
        chat_hourly_cap=10,
        telethon_api_id=0,
        telethon_api_hash="",
        telethon_session_path=root / "telethon.session",
        watch_chat_ids=(),
        brief_time_ict="19:15",
        open_book_poll_sec=15,
    )


class TestAdvisorDaemonResilience(unittest.TestCase):
    def test_advisor_daemon_lock_blocks_concurrent_holder_and_releases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            with advisor_daemon_lock(lock_dir, "advisor_daemon", command="daemon") as lock_path:
                self.assertTrue(lock_path.exists())
                meta_path = lock_path.with_suffix(".meta.json")
                payload = json.loads(meta_path.read_text(encoding="utf-8"))
                self.assertEqual(payload["command"], "daemon")
                self.assertIsInstance(payload["pid"], int)

                with self.assertRaises(AdvisorDaemonLockError):
                    with advisor_daemon_lock(lock_dir, "advisor_daemon", command="daemon"):
                        pass

            # Released cleanly on context exit
            with advisor_daemon_lock(lock_dir, "advisor_daemon", command="daemon"):
                pass

    def test_advisor_daemon_lock_blocks_across_os_processes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            repo_root = Path(__file__).resolve().parent.parent
            child_script = "\n".join(
                [
                    "import sys",
                    "from pathlib import Path",
                    "from advisor.daemon_lock import advisor_daemon_lock",
                    f"d = Path({repr(str(lock_dir))})",
                    "with advisor_daemon_lock(d, 'advisor_daemon', command='child'):",
                    "    sys.stdout.write('LOCKED\\n')",
                    "    sys.stdout.flush()",
                    "    sys.stdin.readline()",
                ]
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", child_script],
                cwd=str(repo_root),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert proc.stdout is not None and proc.stdin is not None
                ready = proc.stdout.readline().strip()
                err_out = proc.stderr.read() if ready != "LOCKED" and proc.stderr else ""
                self.assertEqual(ready, "LOCKED", msg=f"Child stderr: {err_out}")
                with self.assertRaises(AdvisorDaemonLockError):
                    with advisor_daemon_lock(lock_dir, "advisor_daemon", command="parent"):
                        pass
                proc.stdin.write("release\n")
                proc.stdin.flush()
                rc = proc.wait(timeout=5)
                self.assertEqual(rc, 0)
                with advisor_daemon_lock(lock_dir, "advisor_daemon", command="parent"):
                    pass
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None:
                        pipe.close()

    def test_supervise_async_task_restarts_failed_worker_and_preserves_sibling(self) -> None:
        async def _scenario() -> tuple[int, int, list[float]]:
            attempts = 0
            sibling_ticks = 0
            delays: list[float] = []
            stop_sibling = asyncio.Event()

            async def _fake_sleep(sec: float) -> None:
                delays.append(sec)
                await asyncio.sleep(0)

            async def _flaky_worker() -> None:
                nonlocal attempts
                attempts += 1
                if attempts < 3:
                    raise RuntimeError(f"disconnect #{attempts}")
                stop_sibling.set()
                await asyncio.sleep(10)

            async def _sibling_worker() -> None:
                nonlocal sibling_ticks
                while not stop_sibling.is_set():
                    sibling_ticks += 1
                    await asyncio.sleep(0.005)

            sup_task = asyncio.create_task(
                supervise_async_task(
                    "flaky_telethon",
                    _flaky_worker,
                    initial_delay_sec=2.0,
                    max_delay_sec=10.0,
                    sleep_fn=_fake_sleep,
                )
            )
            sib_task = asyncio.create_task(_sibling_worker())
            await asyncio.wait_for(sib_task, timeout=2.0)
            sup_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await sup_task
            return attempts, sibling_ticks, delays

        attempts, sibling_ticks, delays = asyncio.run(_scenario())
        self.assertEqual(attempts, 3)
        self.assertGreaterEqual(sibling_ticks, 1)
        self.assertEqual(delays, [2.0, 4.0])

    def test_cmd_alert_dispatches_telegram_dm_and_handles_missing_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = SimpleNamespace(text="PAPER DAEMON ERROR | exit code 1")

            self.assertEqual(cmd_alert(args, _make_config(root, bot_token="")), 1)

            sent: list[tuple[str, str]] = []

            class _FakeBot:
                def __init__(self, token: str) -> None:
                    self.token = token

                def dispatch_dm(self, chat_id: str, text: str) -> str:
                    sent.append((chat_id, text))
                    return "ok"

            with patch("advisor.cli.TelegramBotClient", _FakeBot):
                rc = cmd_alert(args, _make_config(root, bot_token="tok", allowed_user_id="999"))
            self.assertEqual(rc, 0)
            self.assertEqual(sent, [("999", "PAPER DAEMON ERROR | exit code 1")])


if __name__ == "__main__":
    unittest.main()
