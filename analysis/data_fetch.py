from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from engine.backtest.basket_4h import SPOT_SYMBOL_MAP, UNIVERSE, _causal_vp_va
from engine.features.causal_smc import (
    compute_causal_atr_pct,
    compute_ema_series,
    compute_stoch_rsi_kd,
)
from engine.models import Candle, FundingPoint
from engine.providers.binance_rest import (
    FAPI_BASE,
    _http_get_json,
    fetch_funding_history,
    fetch_klines,
)

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
HIST_DIR = DATA_DIR / "historical"
HOLDOUT_DIR = HIST_DIR / "holdout_2023_2025"

DROPPED_SATELLITE_SYMBOLS = ("AVAXUSDT", "DOGEUSDT", "HYPEUSDT")

HOLDOUT_START_MS = 1_672_531_200_000  # 2023-01-01T00:00:00+00:00
HOLDOUT_END_MS = 1_764_547_199_999    # 2025-11-30T23:59:59.999+00:00
HOLDOUT_NON_OVERLAP_END_MS = 1_763_553_599_999  # 2025-11-19T11:59:59.999+00:00 (prior to 365d IS start)
HOLDOUT_DATASET_VERSION = "binance-4h-8coin-2023-2025-holdout"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, path)


def load_dropped_365d_symbols(
    symbols: tuple[str, ...] = DROPPED_SATELLITE_SYMBOLS,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    datasets: dict[str, dict[str, Any]] = {}
    meta: dict[str, dict[str, Any]] = {}
    for sym in symbols:
        cache = HIST_DIR / f"{sym.lower()}_4h_cta_carry_365d.json"
        raw = json.loads(cache.read_text(encoding="utf-8"))
        perp = [Candle(**c) for c in raw["perp_4h"]]
        spot = [Candle(**c) for c in raw["spot_4h"]]
        funding = [FundingPoint(**f) for f in raw["funding"]]
        spot_map = {c.open_time_ms: c for c in spot}
        datasets[sym] = {
            "perp_4h": perp,
            "spot_map": spot_map,
            "funding": funding,
        }
        missing_spot = sum(1 for c in perp if c.open_time_ms not in spot_map)
        meta[sym] = {
            "perp_bars": len(perp),
            "spot_bars": len(spot),
            "missing_spot_bars": missing_spot,
            "funding_points": len(funding),
            "downloaded_at_utc": (
                datetime.fromtimestamp(raw["downloaded_at_ms"] / 1000.0, tz=timezone.utc).isoformat()
                if raw.get("downloaded_at_ms")
                else None
            ),
            "perp_start_utc": datetime.fromtimestamp(perp[0].open_time_ms / 1000.0, tz=timezone.utc).isoformat() if perp else None,
            "perp_end_utc": datetime.fromtimestamp(perp[-1].close_time_ms / 1000.0, tz=timezone.utc).isoformat() if perp else None,
            "spot_start_utc": datetime.fromtimestamp(spot[0].open_time_ms / 1000.0, tz=timezone.utc).isoformat() if spot else None,
            "spot_end_utc": datetime.fromtimestamp(spot[-1].close_time_ms / 1000.0, tz=timezone.utc).isoformat() if spot else None,
        }
    return datasets, meta


def collect_candidate_signal_points(
    datasets: dict[str, dict[str, Any]],
    start_ms: int,
    end_ms: int,
) -> list[tuple[str, int]]:
    """
    Scan all symbols over [start_ms, end_ms] ignoring slot/weekly caps and return every unique
    (symbol, close_time_ms) where either CTA (6 gates) or WICK (5 gates) triggers.
    """
    points: set[tuple[str, int]] = set()
    for sym, ds in datasets.items():
        perp: list[Candle] = ds["perp_4h"]
        spot_map: dict[int, Candle] = ds["spot_map"]
        closes = [c.close for c in perp]
        ema50 = compute_ema_series(closes, 50)
        ema150 = compute_ema_series(closes, 150)
        stoch_k, _ = compute_stoch_rsi_kd(closes)

        for idx in range(160, len(perp)):
            b = perp[idx]
            ts = b.close_time_ms
            if ts < start_ms or ts >= end_ms:
                continue

            # Check CTA 6 gates
            win = perp[idx - 24 : idx]
            hi = max(c.high for c in win)
            lo = min(c.low for c in win)
            d = "LONG" if (b.close > hi and b.close > b.open) else ("SHORT" if (b.close < lo and b.close < b.open) else None)
            if d is not None:
                is_long = d == "LONG"
                macro = (is_long and ema50[idx] > ema150[idx]) or ((not is_long) and ema50[idx] < ema150[idx])
                vol_ok = b.volume >= (sum(c.volume for c in win) / len(win)) * 1.05
                sbs = [spot_map[perp[k].open_time_ms] for k in range(idx - 2, idx + 1) if perp[k].open_time_ms in spot_map]
                sv = sum(x.volume for x in sbs)
                si = sum(x.cvd_delta for x in sbs) / sv if sv > 0 else 0.0
                spot_ok = (si > 0.0) if is_long else (si < 0.0)
                if macro and vol_ok and spot_ok:
                    vah, val = _causal_vp_va(perp, idx, lookback=42, bins=28)
                    outside_va = (b.close > vah) if is_long else (b.close < val)
                    not_pinned = not (
                        (is_long and stoch_k[idx] >= 95.0 and stoch_k[idx - 1] >= 95.0)
                        or ((not is_long) and stoch_k[idx] <= 5.0 and stoch_k[idx - 1] <= 5.0)
                    )
                    if outside_va and not_pinned:
                        points.add((sym, ts))
                        continue

            # Check WICK 5 gates
            rng = b.high - b.low
            atr = b.close * (compute_causal_atr_pct(perp, idx, 14) / 100.0)
            if rng <= 0 or atr <= 0 or rng < 0.9 * atr:
                continue
            lw_ratio = (min(b.open, b.close) - b.low) / rng
            uw_ratio = (b.high - max(b.open, b.close)) / rng
            close_pos = (b.close - b.low) / rng
            sbs2 = [spot_map[perp[k].open_time_ms] for k in range(idx - 1, idx + 1) if perp[k].open_time_ms in spot_map]
            sv2 = sum(x.volume for x in sbs2)
            si2 = sum(x.cvd_delta for x in sbs2) / sv2 if sv2 > 0 else 0.0
            recent_os = min(stoch_k[idx - 2 : idx + 1]) <= 25.0
            recent_ob = max(stoch_k[idx - 2 : idx + 1]) >= 75.0
            wick_long = ema50[idx] > ema150[idx] and lw_ratio >= 0.50 and close_pos >= 0.65 and recent_os and si2 > 0.0
            wick_short = ema50[idx] < ema150[idx] and uw_ratio >= 0.50 and close_pos <= 0.35 and recent_ob and si2 < 0.0
            if wick_long or wick_short:
                points.add((sym, ts))

    return sorted(points, key=lambda x: (x[1], x[0]))


def fetch_and_cache_1m_latency_prices(
    signal_points: list[tuple[str, int]],
    cache_path: Path = HIST_DIR / "latency_1m_365d.json",
) -> dict[tuple[str, int], dict[str, float]]:
    """
    Fetch and cache Binance Futures 1m klines immediately following each 4H close_time_ms
    to obtain true +1m, +5m, and +15m fills (plus 5m high/low excursion).
    """
    raw_entries: dict[str, dict[str, float]] = {}
    if cache_path.exists():
        loaded = json.loads(cache_path.read_text(encoding="utf-8"))
        raw_entries = dict(loaded.get("entries", {}))

    missing = [(sym, ts) for sym, ts in signal_points if f"{sym}:{ts}" not in raw_entries]
    if missing:
        for i, (sym, close_ms) in enumerate(missing, start=1):
            rows = _http_get_json(
                f"{FAPI_BASE}/fapi/v1/klines",
                {"symbol": sym, "interval": "1m", "startTime": close_ms + 1, "limit": 16},
            )
            if not rows:
                raise RuntimeError(f"Empty 1m kline response for {sym} after {close_ms}")
            rec = {
                "open_next": float(rows[0][1]),
                "px_1m": float(rows[0][4]),
                "px_5m": float(rows[4][4]) if len(rows) >= 5 else float(rows[-1][4]),
                "px_15m": float(rows[14][4]) if len(rows) >= 15 else float(rows[-1][4]),
                "high_5m": max(float(r[2]) for r in rows[:5]),
                "low_5m": min(float(r[3]) for r in rows[:5]),
            }
            raw_entries[f"{sym}:{close_ms}"] = rec
            if i % 50 == 0:
                _atomic_write_json(
                    cache_path,
                    {
                        "updated_at_utc": datetime.now(tz=timezone.utc).isoformat(),
                        "count": len(raw_entries),
                        "entries": raw_entries,
                    },
                )
            time.sleep(0.04)

        _atomic_write_json(
            cache_path,
            {
                "updated_at_utc": datetime.now(tz=timezone.utc).isoformat(),
                "count": len(raw_entries),
                "entries": raw_entries,
            },
        )

    out: dict[tuple[str, int], dict[str, float]] = {}
    for k, v in raw_entries.items():
        sym, ts_s = k.split(":", 1)
        out[(sym, int(ts_s))] = {sk: float(sv) for sk, sv in v.items()}
    return out


def fetch_and_cache_holdout_2023_2025(
    symbols: tuple[str, ...] | list[str] = UNIVERSE,
    days_total: int = 1112,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """
    Fetch/cache 4H Perp + Spot + Funding history prior to 2025-11-30 for the 8-coin universe.
    Warmup starts ~2022-11-15 so >= 260 4H bars exist before 2023-01-01T00:00:00Z.
    1000PEPEUSDT naturally begins at Binance listing (2023-05-05T16:00Z).
    """
    HOLDOUT_DIR.mkdir(parents=True, exist_ok=True)
    datasets: dict[str, dict[str, Any]] = {}
    combined_sha = hashlib.sha256()
    per_symbol_meta: dict[str, dict[str, Any]] = {}

    for sym in symbols:
        cache_file = HOLDOUT_DIR / f"{sym.lower()}_4h_holdout_2023_2025.json"
        if not cache_file.exists():
            spot_sym = SPOT_SYMBOL_MAP.get(sym, sym)
            perp = fetch_klines(sym, "4h", days=days_total, market="perp", end_time_ms=HOLDOUT_END_MS)
            spot = fetch_klines(spot_sym, "4h", days=days_total, market="spot", end_time_ms=HOLDOUT_END_MS)
            fr = fetch_funding_history(sym, days=days_total, end_time_ms=HOLDOUT_END_MS)
            payload = {
                "symbol": sym,
                "spot_symbol": spot_sym,
                "holdout_start_ms": HOLDOUT_START_MS,
                "holdout_end_ms": HOLDOUT_END_MS,
                "downloaded_at_ms": int(time.time() * 1000),
                "perp_4h": [c.__dict__ for c in perp],
                "spot_4h": [c.__dict__ for c in spot],
                "funding": [f.__dict__ for f in fr],
            }
            _atomic_write_json(cache_file, payload)

        raw_bytes = cache_file.read_bytes()
        sym_sha = hashlib.sha256(raw_bytes).hexdigest()
        combined_sha.update(f"{sym}:{sym_sha}\n".encode("utf-8"))
        raw = json.loads(raw_bytes.decode("utf-8"))
        perp_list = [Candle(**c) for c in raw["perp_4h"]]
        spot_list = [Candle(**c) for c in raw["spot_4h"]]
        fr_list = [FundingPoint(**f) for f in raw["funding"]]
        spot_map = {c.open_time_ms: c for c in spot_list}

        gaps = 0
        for i in range(1, len(perp_list)):
            if perp_list[i].open_time_ms - perp_list[i - 1].open_time_ms != 14_400_000:
                gaps += 1
        missing_spot = sum(1 for c in perp_list if c.open_time_ms not in spot_map)

        datasets[sym] = {
            "perp_4h": perp_list,
            "spot_map": spot_map,
            "funding": fr_list,
        }
        per_symbol_meta[sym] = {
            "sha256": sym_sha,
            "bars": len(perp_list),
            "spot_bars": len(spot_list),
            "funding_points": len(fr_list),
            "gaps": gaps,
            "missing_spot_bars": missing_spot,
            "start_utc": datetime.fromtimestamp(perp_list[0].open_time_ms / 1000.0, tz=timezone.utc).isoformat() if perp_list else None,
            "end_utc": datetime.fromtimestamp(perp_list[-1].close_time_ms / 1000.0, tz=timezone.utc).isoformat() if perp_list else None,
        }

    manifest = {
        "dataset_version": HOLDOUT_DATASET_VERSION,
        "is_rolling": False,
        "sha256": combined_sha.hexdigest(),
        "start_utc": datetime.fromtimestamp(HOLDOUT_START_MS / 1000.0, tz=timezone.utc).isoformat(),
        "end_utc": datetime.fromtimestamp(HOLDOUT_END_MS / 1000.0, tz=timezone.utc).isoformat(),
        "non_overlap_end_utc": datetime.fromtimestamp(HOLDOUT_NON_OVERLAP_END_MS / 1000.0, tz=timezone.utc).isoformat(),
        "holdout_days": round((HOLDOUT_END_MS - HOLDOUT_START_MS) / 86_400_000.0, 2),
        "universe": list(symbols),
        "symbols": per_symbol_meta,
    }
    return datasets, manifest
