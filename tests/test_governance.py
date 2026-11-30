from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from engine.learning.governance import (
    append_trial_registry,
    compute_config_hash,
    compute_cusum_drift,
    shrink_mean,
)


class TestGovernance(unittest.TestCase):
    def test_config_hash_is_deterministic_regardless_of_key_order(self) -> None:
        h1 = compute_config_hash({"a": 1, "b": 2})
        h2 = compute_config_hash({"b": 2, "a": 1})
        self.assertEqual(h1, h2)
        self.assertEqual(len(h1), 12)

    def test_trial_registry_is_append_only_and_increments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            t1 = append_trial_registry(p, {"net_pct": 5.0})
            t2 = append_trial_registry(p, {"net_pct": 12.0})
            self.assertEqual(t1, 1)
            self.assertEqual(t2, 2)

    def test_cusum_throttles_on_sustained_losses_and_never_exceeds_1x(self) -> None:
        healthy = compute_cusum_drift([0.5, 1.2, -0.5, 2.0, 0.3])
        self.assertFalse(healthy["drift_alert"])
        self.assertEqual(healthy["tier2_risk_multiplier"], 1.0)

        losing = compute_cusum_drift([-1.0] * 8)
        self.assertTrue(losing["drift_alert"])
        self.assertEqual(losing["tier2_risk_multiplier"], 0.5)

    def test_bayesian_shrinkage_pulls_small_bucket_toward_global_mean(self) -> None:
        # 2 lucky +3.0R trades shrunk toward 0.0R global mean with prior_n=15 -> ~0.35R, not 3.0R
        shrunk = shrink_mean([3.0, 3.0], global_mean=0.0, prior_n=15.0)
        self.assertLess(shrunk, 0.5)
        self.assertGreater(shrunk, 0.2)


if __name__ == "__main__":
    unittest.main()
