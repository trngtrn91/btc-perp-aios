from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def get_git_sha(repo_root: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return "untracked"


def compute_config_hash(config: dict[str, Any]) -> str:
    canonical = json.dumps(config, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def build_reproducibility_stamp(
    repo_root: Path,
    config: dict[str, Any],
    strategy_version: str = "cta-4h-v2.1-champion",
    dataset_version: str = "binance-4h-8coin-365d",
) -> dict[str, str]:
    return {
        "strategy_version": strategy_version,
        "dataset_version": dataset_version,
        "config_hash": compute_config_hash(config),
        "git_sha": get_git_sha(repo_root),
        "stamped_at_utc": datetime.now(tz=timezone.utc).isoformat(),
    }


def append_trial_registry(data_dir: Path, entry: dict[str, Any]) -> int:
    """Append-only trial log so every backtest variant tested is permanently counted."""
    data_dir.mkdir(parents=True, exist_ok=True)
    reg_path = data_dir / "trial_registry.jsonl"
    existing = 0
    if reg_path.exists():
        existing = sum(1 for line in reg_path.read_text(encoding="utf-8").splitlines() if line.strip())
    trial_num = existing + 1
    row = {"trial_number": trial_num, **entry}
    with reg_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
    return trial_num


def compute_cusum_drift(
    r_series: list[float],
    target_r: float = 0.12,
    slack: float = 0.15,
    alert_threshold: float = 4.5,
) -> dict[str, Any]:
    """
    Tier-1 Diagnostic + Tier-2 Asymmetric Risk Throttle via one-sided downward CUSUM on R-series.
    - Detects sustained underperformance below (target_r - slack).
    - Can autonomously throttle risk to 0.5x; NEVER increases risk above 1.0x without human sign-off.
    """
    s_down = 0.0
    max_s = 0.0
    for r in r_series:
        s_down = max(0.0, s_down + (target_r - slack - r))
        if s_down > max_s:
            max_s = s_down

    drift_alert = s_down >= alert_threshold
    return {
        "samples": len(r_series),
        "cusum_current": round(s_down, 2),
        "cusum_peak": round(max_s, 2),
        "alert_threshold": alert_threshold,
        "drift_alert": drift_alert,
        "tier2_risk_multiplier": 0.5 if drift_alert else 1.0,
        "status": "THROTTLED_0.5X" if drift_alert else "NORMAL_1.0X",
    }


def shrink_mean(values: list[float], global_mean: float, prior_n: float = 15.0) -> float:
    n = len(values)
    if n == 0:
        return round(global_mean, 3)
    local_mean = sum(values) / n
    return round((n * local_mean + prior_n * global_mean) / (n + prior_n), 3)
