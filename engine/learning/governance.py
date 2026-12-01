from __future__ import annotations

import hashlib
import json
import platform
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from engine.storage.locks import execution_lock


class DirtyWorkingTreeError(RuntimeError):
    """Raised when production paper execution is attempted on a dirty or untracked tree."""


CODE_HASH_PREFIXES = (
    "engine/strategy/",
    "engine/features/",
    "engine/execution/",
)
CODE_HASH_EXPLICIT = (
    "engine/backtest/basket_4h.py",
    "engine/models.py",
    "engine/learning/governance.py",
)


def _discover_code_hash_files(repo_root: Path, relative_files: list[str] | None = None) -> list[str]:
    if relative_files is not None:
        return sorted(set(Path(p).as_posix() for p in relative_files))

    discovered: set[str] = set()
    for p in CODE_HASH_EXPLICIT:
        if (repo_root / p).is_file():
            discovered.add(p)
    for prefix in CODE_HASH_PREFIXES:
        base = repo_root / prefix
        if not base.exists():
            continue
        for py_file in base.rglob("*.py"):
            if "__pycache__" in py_file.parts:
                continue
            discovered.add(py_file.relative_to(repo_root).as_posix())
    return sorted(discovered)


def compute_code_hash(repo_root: Path, relative_files: list[str] | None = None) -> str:
    """
    Deterministic SHA-256 over strategy, feature, execution, and core backtest Python sources.
    Normalizes CRLF to LF so cross-platform checkouts produce identical digests.
    """
    h = hashlib.sha256()
    for rel_posix in _discover_code_hash_files(repo_root, relative_files=relative_files):
        fpath = repo_root / rel_posix
        if not fpath.is_file():
            raise FileNotFoundError(f"Missing code_hash target: {fpath}")
        content = fpath.read_bytes().replace(b"\r\n", b"\n")
        h.update(f"{rel_posix}\n".encode("utf-8"))
        h.update(content)
        h.update(b"\0")
    return h.hexdigest()


def get_working_tree_status(repo_root: Path) -> dict[str, Any]:
    """Inspect git working tree status without mutating state."""
    try:
        res = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode != 0:
            return {"is_git_repo": False, "is_dirty": True, "status": "untracked", "dirty_files": []}
        dirty_files = [line.strip() for line in res.stdout.splitlines() if line.strip()]
        if dirty_files:
            return {"is_git_repo": True, "is_dirty": True, "status": "dirty", "dirty_files": dirty_files}
        return {"is_git_repo": True, "is_dirty": False, "status": "clean", "dirty_files": []}
    except Exception:
        return {"is_git_repo": False, "is_dirty": True, "status": "untracked", "dirty_files": []}


def require_clean_working_tree(repo_root: Path, allow_dirty: bool = False) -> dict[str, Any]:
    """Refuse production paper execution on dirty or untracked working trees unless allow_dirty=True."""
    info = get_working_tree_status(repo_root)
    if info["is_dirty"] and not allow_dirty:
        sample = ", ".join(info["dirty_files"][:5]) if info["dirty_files"] else "not a git repository"
        raise DirtyWorkingTreeError(
            f"Refusing paper execution on {info['status']} working tree ({sample}). "
            "Commit your changes or pass --allow-dirty for development runs."
        )
    return info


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


def compute_dataset_manifest(data_dir: Path, universe: list[str], days: int = 365) -> dict[str, Any]:
    """Compute exact dataset timestamps and SHA-256 checksums for historical 4H caches."""
    hist_dir = data_dir / "historical"
    combined = hashlib.sha256()
    per_symbol: dict[str, dict[str, Any]] = {}
    btc_perp: list[dict[str, Any]] = []

    for sym in universe:
        cache_path = hist_dir / f"{sym.lower()}_4h_cta_carry_{days}d.json"
        if not cache_path.is_file():
            continue
        raw_bytes = cache_path.read_bytes()
        sym_sha = hashlib.sha256(raw_bytes).hexdigest()
        combined.update(f"{sym}:{sym_sha}\n".encode("utf-8"))
        parsed = json.loads(raw_bytes.decode("utf-8"))
        perp = parsed.get("perp_4h", [])
        spot = parsed.get("spot_4h", [])
        funding = parsed.get("funding", [])
        if sym == "BTCUSDT":
            btc_perp = perp
        dl_ms = parsed.get("downloaded_at_ms")
        per_symbol[sym] = {
            "sha256": sym_sha,
            "bars": len(perp),
            "spot_bars": len(spot),
            "funding_points": len(funding),
            "downloaded_at_utc": (
                datetime.fromtimestamp(dl_ms / 1000.0, tz=timezone.utc).isoformat() if dl_ms else None
            ),
            "start_utc": (
                datetime.fromtimestamp(perp[0]["open_time_ms"] / 1000.0, tz=timezone.utc).isoformat()
                if perp
                else None
            ),
            "end_utc": (
                datetime.fromtimestamp(perp[-1]["close_time_ms"] / 1000.0, tz=timezone.utc).isoformat()
                if perp
                else None
            ),
        }

    is_start_utc = split_utc = end_utc = None
    if len(btc_perp) > 160:
        split_idx = len(btc_perp) - 180 * 6
        is_start_utc = datetime.fromtimestamp(btc_perp[160]["close_time_ms"] / 1000.0, tz=timezone.utc).isoformat()
        if 0 <= split_idx < len(btc_perp):
            split_utc = datetime.fromtimestamp(btc_perp[split_idx]["close_time_ms"] / 1000.0, tz=timezone.utc).isoformat()
        end_utc = datetime.fromtimestamp(btc_perp[-1]["close_time_ms"] / 1000.0, tz=timezone.utc).isoformat()

    return {
        "dataset_version": f"binance-4h-{len(universe)}coin-{days}d",
        "is_rolling": False,
        "sha256": combined.hexdigest(),
        "is_start_utc": is_start_utc,
        "split_utc": split_utc,
        "end_utc": end_utc,
        "symbols": per_symbol,
    }


def compute_holdout_dataset_manifest(
    data_dir: Path,
    universe: list[str],
    holdout_subdir: str = "holdout_2023_2025",
    *,
    start_ms: int = 1_672_531_200_000,
    end_ms: int = 1_764_547_199_999,
) -> dict[str, Any]:
    """Compute exact dataset SHA-256 and metadata for the frozen 2023-2025 holdout caches."""
    holdout_dir = data_dir / "historical" / holdout_subdir
    combined = hashlib.sha256()
    per_symbol: dict[str, dict[str, Any]] = {}

    for sym in universe:
        cache_path = holdout_dir / f"{sym.lower()}_4h_holdout_2023_2025.json"
        if not cache_path.is_file():
            continue
        raw_bytes = cache_path.read_bytes()
        sym_sha = hashlib.sha256(raw_bytes).hexdigest()
        combined.update(f"{sym}:{sym_sha}\n".encode("utf-8"))
        parsed = json.loads(raw_bytes.decode("utf-8"))
        perp = parsed.get("perp_4h", [])
        spot = parsed.get("spot_4h", [])
        funding = parsed.get("funding", [])
        per_symbol[sym] = {
            "sha256": sym_sha,
            "bars": len(perp),
            "spot_bars": len(spot),
            "funding_points": len(funding),
            "start_utc": (
                datetime.fromtimestamp(perp[0]["open_time_ms"] / 1000.0, tz=timezone.utc).isoformat()
                if perp
                else None
            ),
            "end_utc": (
                datetime.fromtimestamp(perp[-1]["close_time_ms"] / 1000.0, tz=timezone.utc).isoformat()
                if perp
                else None
            ),
        }

    return {
        "dataset_version": f"binance-4h-{len(universe)}coin-2023-2025-holdout",
        "is_rolling": False,
        "sha256": combined.hexdigest(),
        "start_utc": datetime.fromtimestamp(start_ms / 1000.0, tz=timezone.utc).isoformat(),
        "end_utc": datetime.fromtimestamp(end_ms / 1000.0, tz=timezone.utc).isoformat(),
        "holdout_days": round((end_ms - start_ms) / 86_400_000.0, 2),
        "symbols": per_symbol,
    }


def build_reproducibility_stamp(
    repo_root: Path,
    config: dict[str, Any],
    strategy_version: str = "cta-4h-v2.1-champion",
    dataset_version: str = "binance-4h-8coin-365d",
) -> dict[str, str]:
    tree = get_working_tree_status(repo_root)
    return {
        "strategy_version": strategy_version,
        "dataset_version": dataset_version,
        "config_hash": compute_config_hash(config),
        "code_hash": compute_code_hash(repo_root),
        "git_sha": get_git_sha(repo_root),
        "working_tree_status": str(tree["status"]),
        "python_version": platform.python_version(),
        "stamped_at_utc": datetime.now(tz=timezone.utc).isoformat(),
    }


def append_trial_registry(data_dir: Path, entry: dict[str, Any]) -> int:
    """Append-only trial log so every backtest variant tested is permanently counted."""
    data_dir.mkdir(parents=True, exist_ok=True)
    with execution_lock(data_dir, "trial_registry", timeout_sec=10.0):
        reg_path = data_dir / "trial_registry.jsonl"
        existing = 0
        if reg_path.exists():
            existing = sum(1 for line in reg_path.read_text(encoding="utf-8").splitlines() if line.strip())
        trial_num = existing + 1
        row = {"trial_number": trial_num, **entry}
        with reg_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        return trial_num


VALID_TRIAL_STATUSES = {"promoted", "rejected", "rerun", "exploratory"}


def append_trial_registry_v2(
    data_dir: Path,
    entry: dict[str, Any],
    *,
    enforce_version_bump: bool = True,
) -> dict[str, Any]:
    """
    Append-only Registry v2 writer:
    - Preserves all prior v1/v2 lines untouched.
    - Separates deterministic reruns (matching config_hash + code_hash + dataset.sha256)
      from independent experiments via `is_independent_experiment` and `experiment_number`.
    - Enforces strategy_version bump when config_hash or code_hash changes.
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    with execution_lock(data_dir, "trial_registry", timeout_sec=10.0):
        reg_path = data_dir / "trial_registry.jsonl"

        existing_rows: list[dict[str, Any]] = []
        if reg_path.exists():
            for line in reg_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    existing_rows.append(json.loads(line))

        trial_num = len(existing_rows) + 1
        record_type = str(entry.get("record_type", "experiment"))
        status = str(entry.get("status", "exploratory"))
        if status not in VALID_TRIAL_STATUSES:
            raise ValueError(f"Invalid trial status '{status}'; expected one of {sorted(VALID_TRIAL_STATUSES)}")

        strategy_version = str(entry.get("strategy_version", ""))
        config_hash = entry.get("config_hash")
        code_hash = entry.get("code_hash")
        dataset_sha = (entry.get("dataset") or {}).get("sha256")
        parent_trial = entry.get("parent_trial")

        max_exp = max(
            (int(r["experiment_number"]) for r in existing_rows if r.get("experiment_number") is not None),
            default=0,
        )

        is_independent = bool(entry.get("is_independent_experiment", status != "rerun"))
        exp_num: int | None = entry.get("experiment_number")

        if record_type == "experiment":
            # Check whether this exact (config_hash, code_hash, dataset_sha) already ran
            v2_experiments = [
                r
                for r in existing_rows
                if r.get("schema_version") == "2.0" and r.get("record_type", "experiment") == "experiment"
            ]
            for prior in v2_experiments:
                prior_ds = (prior.get("dataset") or {}).get("sha256")
                if (
                    config_hash
                    and code_hash
                    and dataset_sha
                    and prior.get("config_hash") == config_hash
                    and prior.get("code_hash") == code_hash
                    and prior_ds == dataset_sha
                    and prior.get("status") != "rerun"
                ):
                    status = "rerun"
                    is_independent = False
                    exp_num = None
                    if parent_trial is None:
                        parent_trial = prior["trial_number"]
                    break

            if enforce_version_bump and status != "rerun" and strategy_version:
                for prior in v2_experiments:
                    if prior.get("strategy_version") == strategy_version and prior.get("status") != "rerun":
                        if prior.get("config_hash") != config_hash or prior.get("code_hash") != code_hash:
                            raise ValueError(
                                f"Strategy version '{strategy_version}' already registered in trial "
                                f"#{prior['trial_number']} with a different config_hash/code_hash; bump strategy_version."
                            )

        if is_independent:
            if exp_num is None:
                exp_num = max_exp + 1
        else:
            exp_num = None

        row = {
            "schema_version": "2.0",
            "trial_number": trial_num,
            "experiment_number": exp_num,
            "is_independent_experiment": is_independent,
            "record_type": record_type,
            "parent_trial": parent_trial,
            "status": status,
            **{
                k: v
                for k, v in entry.items()
                if k
                not in {
                    "schema_version",
                    "trial_number",
                    "experiment_number",
                    "is_independent_experiment",
                    "record_type",
                    "parent_trial",
                    "status",
                }
            },
        }
        with reg_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        return row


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
