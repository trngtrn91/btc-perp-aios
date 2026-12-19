from __future__ import annotations

import ast
import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from engine.learning.governance import compute_code_hash
from engine.storage.db import StateDB

from advisor.storage import ReadOnlyCoreReader

REPO_ROOT = Path(__file__).resolve().parent.parent
# PR #2C records the verified aggregate stamp for the opt-in execution and replay code.
# The frozen v3.5 source subset and frozen v3.1 configuration are independently pinned.
# Previous aggregate stamp: 2146bd4f706ed1fe13e140f3e94acc77b3b39b7526e44e8e1e71b139f1ac0428
FROZEN_CODE_HASH = "02f6f36f051547e83690de73dcaf11c14c0e85306b5baf273c4a6a56f442c045"
V35_CORE_FILES = (
    "engine/strategy/h1_risk.py",
    "engine/strategy/profiles.py",
    "engine/strategy/sizing.py",
    "engine/strategy/macro_guard.py",
    "engine/backtest/basket_4h.py",
    "engine/features/causal_smc.py",
    "engine/features/strategies.py",
)
V35_CORE_FROZEN_HASH = "6fb049ec0ac94a8a847d1d19a0736649128520093970ca612c3dea5d1479328b"

FORBIDDEN_EXECUTION_MODULES = (
    "ccxt",
    "binance.um_futures",
    "binance.cm_futures",
    "binance.spot",
    "engine.storage.db",
    "engine.storage.atomic",
    "engine.execution.paper_loop",
)

FORBIDDEN_TELETHON_WRITE_METHODS = (
    "send_message",
    "send_file",
    "edit_message",
    "delete_messages",
    "forward_messages",
    "pin_message",
)


class TestAdvisorGuardrails(unittest.TestCase):
    def test_frozen_core_code_hash_unchanged(self) -> None:
        self.assertEqual(compute_code_hash(REPO_ROOT), FROZEN_CODE_HASH)
        h = hashlib.sha256()
        for rel in sorted(V35_CORE_FILES):
            h.update((rel + "\n").encode("utf-8"))
            h.update((REPO_ROOT / rel).read_bytes().replace(b"\r\n", b"\n"))
        self.assertEqual(h.hexdigest(), V35_CORE_FROZEN_HASH)

    def test_advisor_ast_has_no_execution_or_core_write_imports(self) -> None:
        advisor_dir = REPO_ROOT / "advisor"
        self.assertTrue(advisor_dir.is_dir())
        for py_file in advisor_dir.rglob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        for bad in FORBIDDEN_EXECUTION_MODULES:
                            self.assertFalse(
                                alias.name == bad or alias.name.startswith(f"{bad}."),
                                f"{py_file}: forbidden import {alias.name}",
                            )
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    for bad in FORBIDDEN_EXECUTION_MODULES:
                        self.assertFalse(
                            mod == bad or mod.startswith(f"{bad}."),
                            f"{py_file}: forbidden import-from {mod}",
                        )

    def test_telethon_modules_contain_zero_write_calls(self) -> None:
        advisor_dir = REPO_ROOT / "advisor"
        for py_file in advisor_dir.rglob("*.py"):
            src = py_file.read_text(encoding="utf-8")
            if "telethon" not in src:
                continue
            tree = ast.parse(src, filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    self.assertNotIn(
                        node.func.attr,
                        FORBIDDEN_TELETHON_WRITE_METHODS,
                        f"{py_file}: forbidden Telethon write method {node.func.attr}",
                    )
                elif isinstance(node, ast.Name):
                    self.assertNotEqual(
                        node.id,
                        "JoinChannelRequest",
                        f"{py_file}: forbidden JoinChannelRequest",
                    )

    def test_read_only_core_reader_never_mutates_state_sqlite_or_paper_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            state_db_path = data_dir / "state.sqlite"
            sdb = StateDB(state_db_path)
            sdb.save_paper_state({"strategy_version": "v3.2-cta-core", "mode": "PAPER", "equity_usdt": 10000.0})
            sdb.close()

            paper_json = data_dir / "paper_state.json"
            paper_json.write_text('{"equity_usdt": 10000.0}', encoding="utf-8")
            before_db = hashlib.sha256(state_db_path.read_bytes()).hexdigest()
            before_json = hashlib.sha256(paper_json.read_bytes()).hexdigest()

            reader = ReadOnlyCoreReader(state_db_path, core_data_dir=data_dir)
            snap = reader.load_snapshot()
            self.assertEqual(snap.equity_usdt, 10000.0)

            conn = reader._connect_ro()
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    conn.execute("UPDATE paper_account_state SET equity_usdt = 1.0")
            finally:
                conn.close()

            self.assertEqual(hashlib.sha256(state_db_path.read_bytes()).hexdigest(), before_db)
            self.assertEqual(hashlib.sha256(paper_json.read_bytes()).hexdigest(), before_json)


if __name__ == "__main__":
    unittest.main()
