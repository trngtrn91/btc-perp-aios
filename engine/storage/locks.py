from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Any

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class LockAcquisitionError(RuntimeError):
    """Raised when an execution mutex lock cannot be acquired within timeout."""


_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.Lock] = {}


def _get_thread_lock(resolved_path: Path) -> threading.Lock:
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(resolved_path)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[resolved_path] = lock
        return lock


class ExecutionLock:
    """
    Cross-platform advisory + mandatory file mutex paired with an in-process thread lock.
    Uses `msvcrt.locking` on Windows and `fcntl.flock` on POSIX so concurrent processes
    (e.g., 4H cron daemon vs Next.js API routes) cannot race on state or registry writes.
    """

    def __init__(
        self,
        lock_path: Path,
        timeout_sec: float = 0.0,
        poll_interval_sec: float = 0.05,
    ) -> None:
        self.lock_path = Path(lock_path).resolve()
        self.timeout_sec = max(0.0, float(timeout_sec))
        self.poll_interval_sec = max(0.01, float(poll_interval_sec))
        self._thread_lock = _get_thread_lock(self.lock_path)
        self._thread_acquired = False
        self._fh: IO[bytes] | None = None

    def _try_os_lock(self, fh: IO[bytes]) -> None:
        if os.name == "nt":
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b" ")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock_os(self, fh: IO[bytes]) -> None:
        if os.name == "nt":
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def __enter__(self) -> ExecutionLock:
        deadline = time.monotonic() + self.timeout_sec

        # 1. Acquire per-path in-process thread lock
        while True:
            if self._thread_lock.acquire(blocking=False):
                self._thread_acquired = True
                break
            if time.monotonic() >= deadline:
                raise LockAcquisitionError(
                    f"Could not acquire lock {self.lock_path} within {self.timeout_sec:.2f}s"
                )
            time.sleep(min(self.poll_interval_sec, max(0.005, deadline - time.monotonic())))

        # 2. Acquire OS-level file lock
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            fh = self.lock_path.open("a+b")
            while True:
                try:
                    self._try_os_lock(fh)
                    self._fh = fh
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        fh.close()
                        raise LockAcquisitionError(
                            f"Could not acquire lock {self.lock_path} within {self.timeout_sec:.2f}s"
                        ) from exc
                    time.sleep(min(self.poll_interval_sec, max(0.005, deadline - time.monotonic())))

            # Write diagnostic metadata after byte 0 so Windows byte-0 lock stays intact
            meta = f" pid={os.getpid()} acquired_at={datetime.now(tz=timezone.utc).isoformat()}\n".encode(
                "utf-8"
            )
            fh.seek(1)
            fh.truncate(1)
            fh.write(meta)
            fh.flush()
            return self
        except BaseException:
            if self._fh is not None:
                try:
                    self._unlock_os(self._fh)
                except OSError:
                    pass
                try:
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None
            if self._thread_acquired:
                self._thread_acquired = False
                self._thread_lock.release()
            raise

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            if self._fh is not None:
                try:
                    self._unlock_os(self._fh)
                except OSError:
                    pass
                try:
                    self._fh.close()
                finally:
                    self._fh = None
        finally:
            if self._thread_acquired:
                self._thread_acquired = False
                self._thread_lock.release()


def execution_lock(data_dir: Path, name: str, timeout_sec: float = 0.0) -> ExecutionLock:
    """Return an ExecutionLock under `data_dir/locks/<name>.lock`."""
    return ExecutionLock(data_dir / "locks" / f"{name}.lock", timeout_sec=timeout_sec)
