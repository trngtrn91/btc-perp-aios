from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

if os.name == "nt":
    import msvcrt
else:
    import fcntl


class AdvisorDaemonLockError(RuntimeError):
    """Raised when another Advisor daemon instance already holds the OS lock."""


_PROC_LOCKS_GUARD = threading.Lock()
_PROC_HELD_LOCKS: set[Path] = set()


def _lock_file(fd: int) -> None:
    if os.name == "nt":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(fd: int) -> None:
    if os.name == "nt":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


def _meta_path_for(lock_path: Path) -> Path:
    return lock_path.with_suffix(".meta.json")


def _read_holder_summary(lock_path: Path) -> str:
    meta_path = _meta_path_for(lock_path)
    try:
        raw = meta_path.read_text(encoding="utf-8", errors="replace").strip()
        if raw:
            return raw
    except OSError:
        pass
    return "active process"


@contextmanager
def advisor_daemon_lock(
    lock_dir: Path,
    name: str = "advisor_daemon",
    *,
    command: str = "daemon",
) -> Iterator[Path]:
    """Acquire a non-blocking exclusive OS + in-process file lock for single-instance daemons."""
    lock_dir = Path(lock_dir)
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = (lock_dir / f"{name}.lock").resolve()
    meta_path = _meta_path_for(lock_path)

    with _PROC_LOCKS_GUARD:
        if lock_path in _PROC_HELD_LOCKS:
            holder = _read_holder_summary(lock_path)
            raise AdvisorDaemonLockError(
                f"Advisor {name} is already running (lock: {lock_path}, holder: {holder})"
            )
        _PROC_HELD_LOCKS.add(lock_path)

    fh = None
    os_locked = False
    try:
        fh = open(lock_path, "a+b")
        try:
            _lock_file(fh.fileno())
            os_locked = True
        except OSError as exc:
            holder = _read_holder_summary(lock_path)
            raise AdvisorDaemonLockError(
                f"Advisor {name} is already running (lock: {lock_path}, holder: {holder})"
            ) from exc

        payload = {
            "pid": os.getpid(),
            "command": command,
            "started_at_utc": datetime.now(tz=timezone.utc).isoformat(),
        }
        meta_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        yield lock_path
    finally:
        if fh is not None:
            if os_locked:
                try:
                    _unlock_file(fh.fileno())
                except OSError:
                    pass
            try:
                fh.close()
            except OSError:
                pass
        with _PROC_LOCKS_GUARD:
            _PROC_HELD_LOCKS.discard(lock_path)
