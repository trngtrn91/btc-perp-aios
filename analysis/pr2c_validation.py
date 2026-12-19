"""Offline PR #2C Registry v2 comparisons from pre-existing local snapshots."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from math import isfinite
from pathlib import Path
from typing import Any

from engine.execution.parity_replay import ReplayScenario, replay_execution_window
from engine.learning.governance import append_trial_registry_v2, compute_code_hash, compute_config_hash
from engine.models import Candle, FundingPoint
from engine.providers.binance_rest import DEFAULT_EXCHANGE_FILTERS
from engine.storage.atomic import atomic_write_json
from engine.strategy.execution_realism import EXECUTION_POLICY, FUNDING_DEVIATION_MS, MMR_SNAPSHOT
from engine.strategy.profiles import CORE_6_SYMBOLS


ROOT = Path(__file__).resolve().parent.parent
CORE_SIX = CORE_6_SYMBOLS
BAR_MS = 14_400_000
EIGHT_HOURS_MS = BAR_MS * 2
DAY_MS = 86_400_000
VALIDATION_SPLIT_CUTOVER_MS = 1764259199999
ACCOUNTS = ("v3.5-cta-core-h1", "cta-s2-500")
SCENARIOS = ("legacy", "add-before-stop", "stop-before-add",
             "funding-boundary-alternative", "clearance-0pct", "clearance-1.50pct")


@dataclass(frozen=True)
class ValidationWindow:
    name: str
    source: str
    start_ms: int
    end_ms: int
    warmup_start_ms: int

    @property
    def count(self) -> int:
        return 1 + (self.end_ms - self.start_ms) // BAR_MS


WINDOWS = (
    ValidationWindow("holdout", "holdout", 1672545599999, 1764244799999, 1670241599999),
    ValidationWindow("recent-is", "recent", VALIDATION_SPLIT_CUTOVER_MS, 1780228799999, 1761955199999),
    ValidationWindow("recent-oos", "recent", 1780243199999, 1795780799999, 1777939199999),
)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _file_for(root: Path, symbol: str, window: ValidationWindow) -> Path:
    if window.source == "holdout":
        return root / "holdout_2023_2025" / f"{symbol.lower()}_4h_holdout_2023_2025.json"
    return root / f"{symbol.lower()}_4h_cta_carry_365d.json"


def _candles(rows: list[dict[str, Any]], required: tuple[int, ...], symbol: str) -> list[Candle]:
    by_close = {}
    for row in rows:
        candle = Candle(**row)
        stamp = candle.close_time_ms
        if stamp in by_close:
            raise ValueError(f"{symbol}: duplicate candle close {stamp}")
        by_close[stamp] = candle
    if any(stamp not in by_close for stamp in required):
        raise ValueError(f"{symbol}: missing scored or warmup candle")
    result = [by_close[stamp] for stamp in required]
    for candle in result:
        if (candle.open_time_ms != candle.close_time_ms - BAR_MS + 1
            or not all(isfinite(x) and x > 0 for x in (candle.open, candle.high, candle.low, candle.close))
            or not candle.low <= min(candle.open, candle.close) <= max(candle.open, candle.close) <= candle.high
            or not all(isfinite(v) for v in (candle.volume, candle.taker_buy_volume))
            or not 0 <= candle.taker_buy_volume <= candle.volume
        ):
            raise ValueError(f"{symbol}: invalid candle at {candle.close_time_ms}")
    return result


def _funding_for(rows: list[dict[str, Any]], window: ValidationWindow, symbol: str):
    points = sorted((FundingPoint(**row) for row in rows), key=lambda point: point.funding_time_ms)
    stamps = [p.funding_time_ms for p in points]
    if len(set(stamps)) != len(stamps) or any(
        not isfinite(p.funding_rate) or (p.mark_price is not None and not (isfinite(p.mark_price) and p.mark_price > 0))
        for p in points
    ):
        raise ValueError(f"{symbol}: invalid or duplicate raw funding event")

    # The approved scored snapshots use the audited 8h grid during these windows.
    # Venue timestamps (including jitter) remain unchanged in the replay inputs.
    previous_boundary = window.start_ms + 1 - BAR_MS
    end_boundary = window.end_ms + 1
    first_expected = (previous_boundary // EIGHT_HOURS_MS + 1) * EIGHT_HOURS_MS
    expected = set(range(first_expected, end_boundary+1, EIGHT_HOURS_MS))
    scored = [p for p in points if previous_boundary + FUNDING_DEVIATION_MS < p.funding_time_ms
              <= end_boundary + FUNDING_DEVIATION_MS]
    normalized = [(p.funding_time_ms // EIGHT_HOURS_MS) * EIGHT_HOURS_MS for p in scored]
    if (set(normalized) != expected or len(normalized) != len(expected)
        or any(p.funding_time_ms - stamp > FUNDING_DEVIATION_MS for p, stamp in zip(scored, normalized))
    ):
        raise ValueError(f"{symbol}: missing in-window settlements or unexpected cadence")

    first_scored_boundary = window.start_ms + 1
    recent_history = [p for p in points if first_scored_boundary - 30*DAY_MS <= p.funding_time_ms < first_scored_boundary
                      and p.funding_time_ms % EIGHT_HOURS_MS <= FUNDING_DEVIATION_MS]
    usable = len({p.funding_time_ms // EIGHT_HOURS_MS for p in recent_history})
    if usable < 90:
        raise ValueError(f"{symbol}: funding warmup needs at least 90 usable 8h records (found {usable})")

    leading_start = first_scored_boundary - 35*DAY_MS
    # Keep the first scored settlement out of the leading-edge observation count.
    edge = [p for p in points if leading_start <= p.funding_time_ms < first_scored_boundary]
    filtered = [p for p in points if leading_start <= p.funding_time_ms <= end_boundary + FUNDING_DEVIATION_MS]
    return filtered, {
        "funding_count": len(points), "first_funding_ms": stamps[0], "last_funding_ms": stamps[-1],
        "funding_warmup_30d_usable": usable,
        "leading_35d_partial": bool(edge and edge[0].funding_time_ms > leading_start + FUNDING_DEVIATION_MS),
        "leading_35d_available_records": len(edge), "leading_35d_first_funding_ms": edge[0].funding_time_ms,
        "in_window_funding_count": len(scored),
        "in_window_mark_count": sum(p.mark_price is not None for p in scored),
    }


def preflight_window(input_root: Path, window: ValidationWindow) -> tuple[dict[str, Any], dict[str, Any]]:
    if window.start_ms - window.warmup_start_ms != 160 * BAR_MS or window.end_ms < window.start_ms:
        raise ValueError("Invalid 160-bar warmup or scoring bounds")
    if (window.end_ms - window.start_ms) % BAR_MS:
        raise ValueError("Scored window is not aligned to the 4H grid")
    required = tuple(range(window.warmup_start_ms, window.end_ms + 1, BAR_MS))
    datasets = {}
    manifest_files = {}
    aggregate = hashlib.sha256()
    for symbol in CORE_SIX:
        path = _file_for(input_root, symbol, window)
        raw = path.read_bytes()
        digest = _sha(raw)
        aggregate.update(f"{symbol}:{digest}\n".encode("utf-8"))
        data = json.loads(raw)
        perp = _candles(data["perp_4h"], required, symbol)
        spot = _candles(data["spot_4h"], required, symbol)
        points, coverage = _funding_for(data["funding"], window, symbol)
        datasets[symbol] = {"perp_4h": perp, "spot_map": {bar.open_time_ms: bar for bar in spot}, "funding": points}
        manifest_files[symbol] = {
            "file": path.relative_to(input_root).as_posix(), "bytes": len(raw), "sha256": digest,
            "raw_perp_count": len(data["perp_4h"]), "raw_spot_count": len(data["spot_4h"]),
            "raw_perp_start_ms": min(row["close_time_ms"] for row in data["perp_4h"]),
            "raw_perp_end_ms": max(row["close_time_ms"] for row in data["perp_4h"]),
            "warmup_candles": 160, "scored_candles": window.count, **coverage,
        }
    return datasets, {
        "sha256": aggregate.hexdigest(), "universe": list(CORE_SIX), "window": asdict(window),
        "source": "existing frozen local Binance perp/spot 4H cache and contract funding export",
        "schema": "perp_4h/spot_4h OHLCV + funding_time_ms/funding_rate/optional mark_price",
        "files": manifest_files,
    }


def require_isolated_output(output_root: Path, input_root: Path) -> Path:
    target = output_root.resolve()
    source = input_root.resolve()
    temporary = Path(tempfile.gettempdir()).resolve()
    if (temporary not in target.parents or target == source
        or target in source.parents or source in target.parents or target.is_relative_to(ROOT)
    ):
        raise ValueError("Output must be a dedicated temporary directory disjoint from inputs and repository")
    if not target.is_dir() or any(target.iterdir()):
        raise ValueError("Output must be an existing empty directory")
    return target


def _disable_network() -> None:
    def reject_network(event, args):
        if event in {"socket.connect", "socket.connect_ex", "socket.sendto", "socket.getaddrinfo",
                     "socket.gethostbyname", "socket.gethostbyaddr"}:
            raise PermissionError("PR #2C validation is offline")
    sys.addaudithook(reject_network)


def _provenance() -> dict[str, Any]:
    data = (ROOT / "config" / "macro_calendar.json").read_bytes()
    events = json.loads(data).get("events", [])
    dates = sorted(str(event["timestamp_utc"]) for event in events)
    return {
        "validation_split_cutover_ms": VALIDATION_SPLIT_CUTOVER_MS,
        "calendar": {"mode": "ALLOW", "pti_09": "deferred", "source": "config/macro_calendar.json",
                     "sha256": _sha(data), "event_range_utc": [dates[0], dates[-1]] if dates else [],
                     "historical_overlay_applied": False},
        "profile_configuration": {"source": "config/playbooks.yaml",
                                  "sha256": _sha((ROOT / "config" / "playbooks.yaml").read_bytes())},
        "filters": {"source": "repo static DEFAULT_EXCHANGE_FILTERS, no historical exchangeInfo",
                    "values": {sym: DEFAULT_EXCHANGE_FILTERS[sym] for sym in CORE_SIX}},
        "liquidation_model": {"snapshot": MMR_SNAPSHOT, "status": "MODEL_APPROX_MMR",
                              "scope": "static point-in-time approximation; not venue history",
                              "clearance_baseline": .0125, "unverified_clearance_symbols": ["SOLUSDT", "BNBUSDT"]},
        "price_evidence": ["PROXY_PERP_CLOSE", "PROXY_PERP_OHLC", "symmetric close proxy for historical S2 book"],
        "holdout_prior_use": "Previously used for frozen v3.1; no untouched holdout claim.",
        "scoring": "Flat initial state per partition; open positions retained at end; no optimization.",
    }


def _run_job(datasets, window, account, label, exchange_filters):
    legacy = label == "legacy"
    replay = replay_execution_window(
        datasets, window.start_ms, window.end_ms, account_key=account,
        exchange_filters=exchange_filters, execution_policy=None if legacy else EXECUTION_POLICY,
        scenario=ReplayScenario() if legacy else ReplayScenario(label),
    )
    peak = replay["initial_equity"]
    max_drawdown = 0.0
    for _, equity in replay["equity"]:
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, 100 * (peak - equity) / peak)
    return {
        "window": window.name, "account": account, "scenario": label,
        "initial_equity": replay["initial_equity"], "ending_equity": replay["ending_equity"],
        "ending_mtm_equity": replay["ending_mtm_equity"], "max_mtm_dd_pct": max_drawdown,
        "bars": replay["bars_replayed"], "trades": len(replay["trades"]),
        "liquidations": sum(t["exit_reason"] == "LIQUIDATION" for t in replay["trades"]),
        "funding_closed_trades": sum(t["funding"] for t in replay["trades"]),
        "fees_closed_trades": sum(t["fees"] for t in replay["trades"]),
        "clearance_fees": sum(t.get("liquidation_clearance_fee", 0) for t in replay["trades"]),
        "open_positions": len(replay["open_positions"]), "risk_state": replay["risk_state"],
        "economic_fills": len(replay["fills"]),
        **{key: replay[key] for key in ("first_gate_rejection_counts", "tier_bar_counts",
                                       "halt_timestamps_ms", "cb_lock_timestamps_ms")},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-root", required=True, type=Path)
    parser.add_argument("--output-root", required=True, type=Path)
    parser.add_argument("--jobs", type=int, default=1)
    args = parser.parse_args()
    if not 1 <= args.jobs <= 8:
        parser.error("--jobs must be between 1 and 8")
    _disable_network()
    root = args.input_root.resolve()
    target = require_isolated_output(args.output_root, root)
    if any(a.end_ms >= b.start_ms for a, b in zip(WINDOWS, WINDOWS[1:])):
        raise ValueError("Overlapping scored windows")
    loaded = [(window, *preflight_window(root, window)) for window in WINDOWS]
    provenance = _provenance()
    manifests = {w.name: manifest for w, _, manifest in loaded}
    atomic_write_json(target / "manifest.json", {"windows": manifests, **provenance})
    code_hash = compute_code_hash(ROOT)
    inputs = [(data, window, account, scenario, provenance["filters"]["values"])
              for window, data, _ in loaded for account in ACCOUNTS for scenario in SCENARIOS]
    summaries = []
    with ProcessPoolExecutor(max_workers=args.jobs, initializer=_disable_network) as pool:
        tasks = [pool.submit(_run_job, *job) for job in inputs]
        for task in as_completed(tasks):
            row = task.result()
            summaries.append(row)
            atomic_write_json(target / "progress.json", summaries)
            print(f"{len(summaries)}/{len(tasks)} {row['window']} {row['account']} {row['scenario']}", flush=True)

    summaries.sort(key=lambda row: (row["window"], row["account"], SCENARIOS.index(row["scenario"])))
    baselines = {(r["window"], r["account"], r["scenario"]): r for r in summaries}
    for row in summaries:
        name, account, scenario = row["window"], row["account"], row["scenario"]
        row["delta_vs_legacy_usdt"] = row["ending_mtm_equity"] - baselines[name, account, "legacy"]["ending_mtm_equity"]
        row["delta_vs_canonical_usdt"] = row["ending_mtm_equity"] - baselines[name, account, "add-before-stop"]["ending_mtm_equity"]
        dataset = manifests[name]
        trial_dataset = {"sha256": _sha(json.dumps(dataset, sort_keys=True).encode("utf-8")),
                         "input_sha256": dataset["sha256"], "window": dataset["window"]}
        append_trial_registry_v2(target, {
            "strategy_version": f"{account}:{'legacy' if scenario == 'legacy' else EXECUTION_POLICY}:{scenario}",
            "config_hash": compute_config_hash({"scenario": scenario, "account": account, **provenance}),
            "code_hash": code_hash, "status": "exploratory",
            "dataset": trial_dataset, "metrics": row,
        })
    atomic_write_json(target / "comparison.json", {"rows": summaries, "code_hash": code_hash})


if __name__ == "__main__":
    main()
