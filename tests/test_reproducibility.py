from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine.backtest.basket_4h import build_canonical_basket_config
from engine.execution import paper_loop
from engine.learning.governance import (
    DirtyWorkingTreeError,
    append_trial_registry_v2,
    compute_code_hash,
    compute_config_hash,
)
from engine.models import Candle, FundingPoint


def _make_4h_series(n: int = 180, base_price: float = 50000.0) -> list[Candle]:
    bars: list[Candle] = []
    px = base_price
    start_ms = 1_760_000_000_000
    for i in range(n):
        open_ms = start_ms + i * 14_400_000
        close_ms = open_ms + 14_399_999
        o = px
        h = px * 1.003
        l = px * 0.997
        c = px * 1.0005
        bars.append(
            Candle(
                open_time_ms=open_ms,
                close_time_ms=close_ms,
                open=o,
                high=h,
                low=l,
                close=c,
                volume=1000.0,
                taker_buy_volume=510.0,
            )
        )
        px = c
    return bars


class TestReproducibility(unittest.TestCase):
    def test_code_hash_deterministic_and_sensitive_to_strategy_changes(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        h1 = compute_code_hash(repo_root)
        h2 = compute_code_hash(repo_root)
        self.assertEqual(h1, h2)
        self.assertEqual(len(h1), 64)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            shutil.copytree(repo_root / "engine", tmp_root / "engine", ignore=shutil.ignore_patterns("__pycache__"))
            baseline = compute_code_hash(tmp_root)
            self.assertEqual(baseline, h1)

            target = tmp_root / "engine" / "strategy" / "sizing.py"
            target.write_text(target.read_text(encoding="utf-8") + "\n# mutated constant\n", encoding="utf-8")
            mutated = compute_code_hash(tmp_root)
            self.assertNotEqual(baseline, mutated)

    def test_canonical_basket_config_hash_prevents_priority_collision(self) -> None:
        base_cfg = build_canonical_basket_config()
        mod_cfg = build_canonical_basket_config()
        mod_cfg["priority_majors"] = ["BTCUSDT"]
        self.assertNotEqual(compute_config_hash(base_cfg), compute_config_hash(mod_cfg))

        mod_wick = build_canonical_basket_config(max_wick_slots=3)
        self.assertNotEqual(compute_config_hash(base_cfg), compute_config_hash(mod_wick))

    def test_paper_loop_refuses_dirty_and_untracked_tree_unless_allow_dirty(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        bars = _make_4h_series(180)
        funding = [FundingPoint(funding_time_ms=b.close_time_ms, funding_rate=0.0001) for b in bars[::2]]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            # 1. Untracked non-git directory must fail without allow_dirty
            shutil.copytree(repo_root / "engine", tmp_root / "engine", ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copytree(repo_root / "config", tmp_root / "config")
            with self.assertRaises(DirtyWorkingTreeError):
                paper_loop.run_paper_cycle(allow_dirty=False, repo_root=tmp_root)

            # 2. Initialize git repo and commit clean snapshot
            subprocess.run(["git", "init", "-b", "main"], cwd=tmp_root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Audit Test"], cwd=tmp_root, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "audit@example.invalid"], cwd=tmp_root, check=True, capture_output=True)
            (tmp_root / ".gitignore").write_text("data/\n__pycache__/\n*.pyc\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=tmp_root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "clean baseline"], cwd=tmp_root, check=True, capture_output=True)

            data_dir = tmp_root / "data"
            cache_dir = data_dir / "cache"
            state_path = data_dir / "paper_state.json"
            cal_path = tmp_root / "config" / "macro_calendar.json"

            with (
                patch.object(paper_loop, "DATA_DIR", data_dir),
                patch.object(paper_loop, "CACHE_DIR", cache_dir),
                patch.object(paper_loop, "PAPER_STATE_PATH", state_path),
                patch.object(paper_loop, "CALENDAR_PATH", cal_path),
                patch.object(paper_loop, "fetch_perp_24hr_tickers", return_value={}),
                patch.object(paper_loop, "fetch_perp_book_tickers", return_value={}),
                patch.object(paper_loop, "fetch_klines", return_value=bars),
                patch.object(paper_loop, "fetch_funding_history", return_value=funding),
            ):
                # Clean tree succeeds without allow_dirty
                res_clean = paper_loop.run_paper_cycle(allow_dirty=False, repo_root=tmp_root)
                self.assertEqual(res_clean["working_tree_status"], "clean")
                self.assertEqual(len(res_clean["code_hash"]), 64)
                self.assertNotEqual(res_clean["git_sha"], "untracked")

                # Dirty a tracked file -> must refuse
                sizing_path = tmp_root / "engine" / "strategy" / "sizing.py"
                sizing_path.write_text(sizing_path.read_text(encoding="utf-8") + "\n# dirty\n", encoding="utf-8")
                with self.assertRaises(DirtyWorkingTreeError):
                    paper_loop.run_paper_cycle(allow_dirty=False, repo_root=tmp_root)

                # Explicit dev override succeeds and logs dirty state + hashes to SQLite
                res_dirty = paper_loop.run_paper_cycle(allow_dirty=True, repo_root=tmp_root)
                self.assertEqual(res_dirty["working_tree_status"], "dirty")
                self.assertTrue(res_dirty["allow_dirty"])

                conn = sqlite3.connect(str(data_dir / "state.sqlite"))
                rows = conn.execute(
                    "SELECT git_sha, working_tree_status, allow_dirty, config_hash, code_hash FROM paper_cycles ORDER BY id ASC"
                ).fetchall()
                conn.close()
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[0][1], "clean")
                self.assertEqual(rows[0][2], 0)
                self.assertEqual(rows[1][1], "dirty")
                self.assertEqual(rows[1][2], 1)
                self.assertNotEqual(rows[0][4], rows[1][4])

    def test_registry_v2_preserves_v1_separates_reruns_and_enforces_version_bump(self) -> None:
        v1_line = json.dumps(
            {
                "trial_number": 1,
                "stamp": {
                    "strategy_version": "cta-4h-v2.0-3gate",
                    "dataset_version": "binance-4h-8coin-365d",
                    "config_hash": "eea20cb9c3b1",
                    "git_sha": "untracked",
                    "stamped_at_utc": "2026-11-28T08:52:38.552681+00:00",
                },
                "oos_net_pct": 25.75,
                "oos_pf": 1.75,
                "full_net_pct": 9.25,
                "full_pf": 1.15,
                "trades_full": 170,
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            reg_path = data_dir / "trial_registry.jsonl"
            reg_path.write_text(v1_line + "\n", encoding="utf-8")

            r1 = append_trial_registry_v2(
                data_dir,
                {
                    "status": "promoted",
                    "reason": "Initial v2 experiment",
                    "strategy_version": "cta-wick-4h-v3.1",
                    "config_hash": "aaa111222333",
                    "code_hash": "c" * 64,
                    "dataset": {"sha256": "d" * 64},
                },
            )
            self.assertEqual(r1["trial_number"], 2)
            self.assertEqual(r1["experiment_number"], 1)
            self.assertTrue(r1["is_independent_experiment"])

            # Exact rerun must not increment experiment_number
            r2 = append_trial_registry_v2(
                data_dir,
                {
                    "status": "exploratory",
                    "reason": "Reproducibility check",
                    "strategy_version": "cta-wick-4h-v3.1",
                    "config_hash": "aaa111222333",
                    "code_hash": "c" * 64,
                    "dataset": {"sha256": "d" * 64},
                },
            )
            self.assertEqual(r2["trial_number"], 3)
            self.assertEqual(r2["status"], "rerun")
            self.assertFalse(r2["is_independent_experiment"])
            self.assertIsNone(r2["experiment_number"])
            self.assertEqual(r2["parent_trial"], 2)

            # Changing config_hash without bumping strategy_version must fail
            with self.assertRaises(ValueError):
                append_trial_registry_v2(
                    data_dir,
                    {
                        "status": "exploratory",
                        "reason": "Unbumped config tweak",
                        "strategy_version": "cta-wick-4h-v3.1",
                        "config_hash": "bbb444555666",
                        "code_hash": "c" * 64,
                        "dataset": {"sha256": "d" * 64},
                    },
                )

            # Original v1 row remains byte-for-byte intact
            lines = reg_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines[0], v1_line)


if __name__ == "__main__":
    unittest.main()
