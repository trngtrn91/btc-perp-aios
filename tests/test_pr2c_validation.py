import json
import tempfile
import unittest
from pathlib import Path

from analysis.pr2c_validation import (
    CORE_SIX, VALIDATION_SPLIT_CUTOVER_MS, WINDOWS, ValidationWindow, preflight_window,
    require_isolated_output,
)


HOUR = 3_600_000
BAR = 4 * HOUR
START = 1764259199999


class TestPR2CValidation(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.window = ValidationWindow("fixture", "recent", START, START + 5 * BAR, START - 160 * BAR)
        self.end = self.window.end_ms
        self.funding_start = ((START // (8 * HOUR)) - 103) * (8 * HOUR)
        for sym in CORE_SIX:
            path = self.path(sym)
            bars = [
                dict(open_time_ms=stamp-BAR+1, close_time_ms=stamp, open=100, high=101, low=99,
                     close=100, volume=1, taker_buy_volume=.5)
                for stamp in range(self.window.warmup_start_ms, self.end + 1, BAR)
            ]
            funding = [{"funding_time_ms": ts+15, "funding_rate": .0001}
                       for ts in range(self.funding_start, self.end+16, 8 * HOUR) if ts <= self.end+1]
            path.write_text(json.dumps({"perp_4h": bars, "spot_4h": bars, "funding": funding}), encoding="utf-8")

    def path(self, sym):
        return self.root / (sym.lower() + "_4h_cta_carry_365d.json")

    def test_approved_windows_are_disjoint_and_have_exact_warmup_and_counts(self):
        self.assertEqual(VALIDATION_SPLIT_CUTOVER_MS, 1764259199999)
        self.assertEqual([w.count for w in WINDOWS], [6369, 1110, 1080])
        for w in WINDOWS:
            self.assertEqual((w.start_ms - w.warmup_start_ms) // BAR, 160)
        for first, second in zip(WINDOWS, WINDOWS[1:]):
            self.assertLess(first.end_ms, second.start_ms)

    def test_allows_partial_leading_funding_history_and_hashes_exact_core_six(self):
        _, manifest = preflight_window(self.root, self.window)
        self.assertEqual(len(manifest["sha256"]), 64)
        self.assertEqual(set(manifest["files"]), set(CORE_SIX))
        self.assertTrue(manifest["files"]["ETHUSDT"]["leading_35d_partial"])
        self.assertGreaterEqual(manifest["files"]["ETHUSDT"]["funding_warmup_30d_usable"], 90)
        self.assertEqual(manifest["files"]["ETHUSDT"]["in_window_mark_count"], 0)
        _, repeated = preflight_window(self.root, self.window)
        self.assertEqual(manifest, repeated)

    def test_missing_scored_funding_and_inadequate_warmup_fail_closed(self):
        p = self.path("SOLUSDT")
        data = json.loads(p.read_text(encoding="utf-8"))
        points = data["funding"]
        data["funding"] = [r for i,r in enumerate(points) if i != len(points)-2]
        p.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "missing in-window"):
            preflight_window(self.root, self.window)
        data["funding"] = points[30:]
        p.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "90 usable"):
            preflight_window(self.root, self.window)

    def test_missing_input_or_warmup_bar_is_rejected(self):
        p = self.path("BTCUSDT")
        data = json.loads(p.read_text(encoding="utf-8"))
        data["spot_4h"].pop(4)
        p.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "warmup"):
            preflight_window(self.root, self.window)
        p.unlink()
        with self.assertRaises(FileNotFoundError):
            preflight_window(self.root, self.window)

    def test_output_must_be_empty_and_disjoint_from_input(self):
        with self.assertRaises(ValueError):
            require_isolated_output(self.root, self.root)
        with self.assertRaises(ValueError):
            require_isolated_output(self.root / "nested", self.root)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(require_isolated_output(Path(tmp), self.root), Path(tmp).resolve())
            (Path(tmp) / "existing").touch()
            with self.assertRaisesRegex(ValueError, "empty"):
                require_isolated_output(Path(tmp), self.root)
