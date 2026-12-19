from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import json
import math
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from engine.models import Candle, FundingPoint, OpenInterestPoint, merge_funding_observation
from engine.storage.atomic import atomic_write_json

FAPI_BASE = "https://fapi.binance.com"
SPOT_BASE = "https://api.binance.com"
USER_AGENT = "btc-perp-aios/0.1"
FOUR_HOUR_MS = 14_400_000
FUNDING_INTERVAL_MS = 2 * FOUR_HOUR_MS
FUNDING_DEVIATION_MS = 15_000
MAX_CATCHUP_BARS = 180
MAX_FETCH_DAYS = 72

_ERR_SECRET_RE = re.compile(
    r"(?i)(token|secret|apikey|api_key|password|authorization|bearer)[=:\s]+\S+"
)


def _scrub_error(exc: Exception, max_len: int = 240) -> str:
    raw = f"{type(exc).__name__}: {exc}".strip().replace("\r", " ").replace("\n", " ")
    cleaned = _ERR_SECRET_RE.sub(lambda m: f"{m.group(1)}=[REDACTED]", raw)
    return cleaned[:max_len]


@dataclass(frozen=True)
class DatasetValidationResult:
    symbol: str
    ok: bool
    status: str  # "OK" | "DEGRADED_DATA" | "GAP_EXCEEDS_WARMUP"
    reason: str | None
    perp_4h: tuple[Candle, ...]
    spot_map: dict[int, Candle]
    funding: tuple[FundingPoint, ...]
    cold_start: bool
    latest_close_ms: int | None
    effective_prev_ms: int | None
    first_unseen_idx: int
    unseen_close_times: tuple[int, ...]
    unseen_count: int
    spot_4h: tuple[Candle, ...] = ()


def _fail_validation(symbol: str, status: str, reason: str) -> DatasetValidationResult:
    return DatasetValidationResult(
        symbol=symbol,
        ok=False,
        status=status,
        reason=reason,
        perp_4h=(),
        spot_map={},
        funding=(),
        cold_start=False,
        latest_close_ms=None,
        effective_prev_ms=None,
        first_unseen_idx=0,
        unseen_close_times=(),
        unseen_count=0,
        spot_4h=(),
    )


def _candles_match(a: Candle, b: Candle) -> bool:
    if a.open_time_ms != b.open_time_ms or a.close_time_ms != b.close_time_ms:
        return False
    return (
        math.isclose(a.open, b.open, rel_tol=0.0, abs_tol=1e-12)
        and math.isclose(a.high, b.high, rel_tol=0.0, abs_tol=1e-12)
        and math.isclose(a.low, b.low, rel_tol=0.0, abs_tol=1e-12)
        and math.isclose(a.close, b.close, rel_tol=0.0, abs_tol=1e-12)
        and math.isclose(a.volume, b.volume, rel_tol=0.0, abs_tol=1e-12)
        and math.isclose(a.taker_buy_volume, b.taker_buy_volume, rel_tol=0.0, abs_tol=1e-12)
    )


def _dedupe_and_sort_candles(
    candles: list[Candle] | tuple[Candle, ...],
    *,
    now_ms: int,
    label: str,
) -> tuple[tuple[Candle, ...], str | None]:
    by_open: dict[int, Candle] = {}
    for c in candles:
        if int(c.close_time_ms) > int(now_ms):
            continue
        dur = int(c.close_time_ms) - int(c.open_time_ms)
        if dur <= 0 or dur > FOUR_HOUR_MS:
            return (), f"INVALID_{label}_DURATION"
        if not (
            math.isfinite(c.open)
            and math.isfinite(c.high)
            and math.isfinite(c.low)
            and math.isfinite(c.close)
            and math.isfinite(c.volume)
            and math.isfinite(c.taker_buy_volume)
            and c.open > 0.0
            and c.low > 0.0
            and c.close > 0.0
            and c.high >= c.low
            and c.volume >= 0.0
        ):
            return (), f"INVALID_{label}_VALUES"
        key = int(c.open_time_ms)
        prev = by_open.get(key)
        if prev is not None and not _candles_match(prev, c):
            return (), f"CONFLICTING_DUPLICATE_{label}"
        by_open[key] = c
    ordered = tuple(by_open[k] for k in sorted(by_open))
    return ordered, None


def missing_funding_slots(
    funding: Iterable[FundingPoint], after_ms: int, through_ms: int,
) -> tuple[int, ...]:
    """Find absent UTC 8h settlements for the Core-6 policy's aligned 4h bars."""
    if through_ms % FOUR_HOUR_MS:
        return ()
    first = (after_ms // FUNDING_INTERVAL_MS + 1) * FUNDING_INTERVAL_MS
    observed = {point.funding_time_ms // FUNDING_INTERVAL_MS * FUNDING_INTERVAL_MS
                for point in funding if point.funding_time_ms % FUNDING_INTERVAL_MS <= FUNDING_DEVIATION_MS}
    return tuple(stamp for stamp in range(first, through_ms + 1, FUNDING_INTERVAL_MS) if stamp not in observed)


def validate_symbol_dataset(
    symbol: str,
    perp_4h: list[Candle] | tuple[Candle, ...],
    spot_4h: list[Candle] | tuple[Candle, ...],
    funding: list[FundingPoint] | tuple[FundingPoint, ...],
    *,
    prev_seen_ms: int | None,
    now_ms: int,
    max_catchup_bars: int = MAX_CATCHUP_BARS,
    min_warmup_bars: int = 160,
    allow_degraded_funding: bool = False,
) -> DatasetValidationResult:
    """Validate 4H perp, spot, and funding series for continuity, warmup bridge, and completeness."""
    sym = str(symbol).upper()
    perp_clean, perp_err = _dedupe_and_sort_candles(perp_4h, now_ms=now_ms, label="PERP")
    if perp_err is not None:
        return _fail_validation(sym, "DEGRADED_DATA", perp_err)
    if not perp_clean:
        return _fail_validation(sym, "DEGRADED_DATA", "EMPTY_PERP_4H")

    prev_ms = int(prev_seen_ms) if prev_seen_ms is not None and int(prev_seen_ms) > 0 else None
    latest_close_ms = int(perp_clean[-1].close_time_ms)

    if prev_ms is not None:
        if latest_close_ms < prev_ms - 1:
            return _fail_validation(sym, "DEGRADED_DATA", "REGRESSED_PERP_FEED")
        if latest_close_ms > prev_ms + 1:
            missed_bars = math.floor((latest_close_ms - prev_ms) / FOUR_HOUR_MS)
            if missed_bars > int(max_catchup_bars):
                return _fail_validation(
                    sym,
                    "GAP_EXCEEDS_WARMUP",
                    f"GAP_EXCEEDS_MAX_CATCHUP_BARS({missed_bars}>{max_catchup_bars})",
                )

    for idx in range(1, len(perp_clean)):
        if int(perp_clean[idx].open_time_ms) - int(perp_clean[idx - 1].open_time_ms) != FOUR_HOUR_MS:
            return _fail_validation(sym, "DEGRADED_DATA", "PERP_INTERIOR_BAR_HOLE")

    cold_start = prev_ms is None
    if prev_ms is None:
        if len(perp_clean) < int(min_warmup_bars) + 1:
            return _fail_validation(sym, "DEGRADED_DATA", "INSUFFICIENT_PERP_WARMUP")
        first_unseen_idx = len(perp_clean) - 1
        effective_prev_ms = int(perp_clean[-2].close_time_ms)
        unseen_indices = (first_unseen_idx,)
    elif abs(latest_close_ms - prev_ms) <= 1:
        if len(perp_clean) < int(min_warmup_bars) + 1:
            return _fail_validation(sym, "DEGRADED_DATA", "INSUFFICIENT_PERP_WARMUP")
        first_unseen_idx = len(perp_clean)
        effective_prev_ms = prev_ms
        unseen_indices = ()
    else:
        if len(perp_clean) < int(min_warmup_bars) + 1:
            return _fail_validation(sym, "DEGRADED_DATA", "INSUFFICIENT_PERP_WARMUP")
        first_unseen_idx = next(
            (i for i, c in enumerate(perp_clean) if int(c.close_time_ms) > prev_ms + 1),
            len(perp_clean),
        )
        if first_unseen_idx < int(min_warmup_bars):
            return _fail_validation(sym, "GAP_EXCEEDS_WARMUP", "INSUFFICIENT_WARMUP_BEFORE_UNSEEN")
        if abs(int(perp_clean[first_unseen_idx - 1].close_time_ms) - prev_ms) > 1:
            return _fail_validation(sym, "DEGRADED_DATA", "WATERMARK_BRIDGE_MISMATCH")
        effective_prev_ms = prev_ms
        unseen_indices = tuple(range(first_unseen_idx, len(perp_clean)))
        if len(unseen_indices) > int(max_catchup_bars):
            return _fail_validation(
                sym,
                "GAP_EXCEEDS_WARMUP",
                f"GAP_EXCEEDS_MAX_CATCHUP_BARS({len(unseen_indices)}>{max_catchup_bars})",
            )

    spot_clean, spot_err = _dedupe_and_sort_candles(spot_4h, now_ms=now_ms, label="SPOT")
    if spot_err is not None:
        return _fail_validation(sym, "DEGRADED_DATA", spot_err)
    if len(spot_clean) < int(min_warmup_bars) + 1:
        return _fail_validation(sym, "DEGRADED_DATA", "INSUFFICIENT_SPOT_WARMUP")
    spot_map = {int(c.open_time_ms): c for c in spot_clean}
    for idx in unseen_indices:
        if int(perp_clean[idx].open_time_ms) not in spot_map:
            return _fail_validation(sym, "DEGRADED_DATA", "MISSING_SPOT_UNSEEN_BAR")

    funding_by_ts: dict[int, FundingPoint] = {}
    funding_error = None
    for fp in funding:
        t_ms = int(fp.funding_time_ms)
        if t_ms > int(now_ms):
            continue
        if not math.isfinite(fp.funding_rate):
            funding_error = "INVALID_FUNDING_RATE"
            break
        if fp.mark_price is not None and (not math.isfinite(fp.mark_price) or fp.mark_price <= 0):
            funding_error = "INVALID_FUNDING_MARK"
            break
        try:
            funding_by_ts[t_ms] = merge_funding_observation(funding_by_ts.get(t_ms), fp)
        except ValueError:
            funding_error = "CONFLICTING_DUPLICATE_FUNDING"
            break
    funding_clean = () if funding_error else tuple(funding_by_ts[k] for k in sorted(funding_by_ts))
    span_hours = max(0.0, (latest_close_ms - int(perp_clean[0].open_time_ms)) / 3_600_000.0)
    min_funding = max(1, int(span_hours / 8.0 * 0.65))
    if not funding_clean:
        funding_error = funding_error or "EMPTY_FUNDING"
    elif latest_close_ms - funding_clean[-1].funding_time_ms > 16 * 3_600_000:
        funding_error = "STALE_FUNDING"
    elif len(funding_clean) < min_funding:
        funding_error = "TRUNCATED_FUNDING"
    elif allow_degraded_funding and missing_funding_slots(
        funding_clean, max(perp_clean[0].open_time_ms - 1, latest_close_ms - 30 * 86_400_000),
        latest_close_ms + 1 if now_ms >= latest_close_ms + 1 + FUNDING_DEVIATION_MS
        else latest_close_ms + 1 - FOUR_HOUR_MS,
    ):
        funding_error = "MISSING_FUNDING_SETTLEMENT"
    if funding_error and not allow_degraded_funding:
        return _fail_validation(sym, "DEGRADED_DATA", funding_error)

    unseen_close_times = tuple(int(perp_clean[idx].close_time_ms) for idx in unseen_indices)
    return DatasetValidationResult(
        symbol=sym,
        ok=True,  # Valid candle data still supports protective actions.
        status="DEGRADED_DATA" if funding_error else "OK",
        reason=funding_error,
        perp_4h=perp_clean,
        spot_map=spot_map,
        funding=funding_clean,
        cold_start=cold_start,
        latest_close_ms=latest_close_ms,
        effective_prev_ms=effective_prev_ms,
        first_unseen_idx=first_unseen_idx,
        unseen_close_times=unseen_close_times,
        unseen_count=len(unseen_close_times),
        spot_4h=spot_clean,
    )

DEFAULT_EXCHANGE_FILTERS: dict[str, dict[str, Any]] = {
    "BTCUSDT": {"stepSize": "0.001", "minQty": "0.001", "minNotional": 50.0},
    "ETHUSDT": {"stepSize": "0.001", "minQty": "0.001", "minNotional": 20.0},
    "LINKUSDT": {"stepSize": "0.01", "minQty": "0.01", "minNotional": 20.0},
    "SOLUSDT": {"stepSize": "0.01", "minQty": "0.01", "minNotional": 5.0},
    "BNBUSDT": {"stepSize": "0.01", "minQty": "0.01", "minNotional": 5.0},
    "XRPUSDT": {"stepSize": "0.1", "minQty": "0.1", "minNotional": 5.0},
}

INTERVAL_MS = {
    "15m": 15 * 60 * 1000,
    "1h": 60 * 60 * 1000,
    "4h": 4 * 60 * 60 * 1000,
}


def _http_get_json(url: str, params: dict[str, Any] | None = None, timeout: int = 20, retries: int = 3) -> Any:
    if params:
        query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        url = f"{url}?{query}"
    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            last_err = exc
            if attempt < retries - 1:
                time.sleep(1.0 * (attempt + 1))
    raise last_err if last_err else RuntimeError(f"Failed to fetch {url}")


def fetch_klines(
    symbol: str = "BTCUSDT",
    interval: str = "15m",
    days: int = 60,
    market: str = "perp",
    end_time_ms: int | None = None,
) -> list[Candle]:
    """Fetch historical klines from Binance Perp or Spot (includes exact taker_buy_base_volume for CVD)."""
    base = FAPI_BASE if market == "perp" else SPOT_BASE
    endpoint = "/fapi/v1/klines" if market == "perp" else "/api/v3/klines"
    step_ms = INTERVAL_MS[interval]
    now_ms = end_time_ms or int(time.time() * 1000)
    start_ms = now_ms - days * 24 * 60 * 60 * 1000

    candles: list[Candle] = []
    cursor = start_ms
    limit = 1000

    while cursor < now_ms:
        rows = _http_get_json(
            f"{base}{endpoint}",
            {"symbol": symbol, "interval": interval, "startTime": cursor, "endTime": now_ms, "limit": limit},
        )
        if not rows:
            break
        for r in rows:
            # Exclude still-open candle so every returned bar is strictly closed
            close_time = int(r[6])
            if close_time > now_ms:
                continue
            candles.append(
                Candle(
                    open_time_ms=int(r[0]),
                    close_time_ms=close_time,
                    open=float(r[1]),
                    high=float(r[2]),
                    low=float(r[3]),
                    close=float(r[4]),
                    volume=float(r[5]),
                    taker_buy_volume=float(r[9]),
                )
            )
        last_open = int(rows[-1][0])
        next_cursor = last_open + step_ms
        if next_cursor <= cursor or len(rows) < limit:
            break
        cursor = next_cursor
        time.sleep(0.05)

    # Deduplicate and sort ascending
    dedup = {c.open_time_ms: c for c in candles}
    return [dedup[k] for k in sorted(dedup)]


def fetch_funding_history(
    symbol: str = "BTCUSDT",
    days: int = 60,
    end_time_ms: int | None = None,
) -> list[FundingPoint]:
    now_ms = end_time_ms or int(time.time() * 1000)
    start_ms = now_ms - days * 24 * 60 * 60 * 1000
    points: list[FundingPoint] = []
    cursor = start_ms

    while cursor < now_ms:
        rows = _http_get_json(
            f"{FAPI_BASE}/fapi/v1/fundingRate",
            {"symbol": symbol, "startTime": cursor, "endTime": now_ms, "limit": 1000},
        )
        if not rows:
            break
        for r in rows:
            points.append(
                FundingPoint(
                    funding_time_ms=int(r["fundingTime"]),
                    funding_rate=float(r["fundingRate"]),
                    mark_price=float(r["markPrice"]) if r.get("markPrice") not in (None, "") else None,
                )
            )
        last_t = int(rows[-1]["fundingTime"])
        if last_t + 1 <= cursor or len(rows) < 1000:
            break
        cursor = last_t + 1
        time.sleep(0.05)

    dedup: dict[int, FundingPoint] = {}
    for point in points:
        stamp = point.funding_time_ms
        dedup[stamp] = merge_funding_observation(dedup.get(stamp), point)
    return [dedup[k] for k in sorted(dedup)]


def fetch_open_interest_history(
    symbol: str = "BTCUSDT",
    period: str = "15m",
    limit: int = 500,
) -> list[OpenInterestPoint]:
    """Binance public OI hist covers recent ~30 days (max 500 points per call)."""
    try:
        rows = _http_get_json(
            f"{FAPI_BASE}/futures/data/openInterestHist",
            {"symbol": symbol, "period": period, "limit": limit},
        )
    except Exception:
        return []
    out: list[OpenInterestPoint] = []
    for r in rows:
        out.append(
            OpenInterestPoint(
                timestamp_ms=int(r["timestamp"]),
                open_interest=float(r["sumOpenInterest"]),
                open_interest_value=float(r["sumOpenInterestValue"]),
            )
        )
    out.sort(key=lambda x: x.timestamp_ms)
    return out


def fetch_perp_24hr_tickers(symbols: list[str] | None = None) -> dict[str, dict[str, float]]:
    """Fetch live Binance Futures 24h ticker snapshot (lastPrice + 24h change%) in a single call."""
    rows = _http_get_json(f"{FAPI_BASE}/fapi/v1/ticker/24hr", timeout=10, retries=2)
    wanted = set(symbols) if symbols else None
    out: dict[str, dict[str, float]] = {}
    for r in rows:
        sym = str(r.get("symbol", ""))
        if wanted is not None and sym not in wanted:
            continue
        out[sym] = {
            "last_price": float(r["lastPrice"]),
            "price_change_pct_24h": float(r["priceChangePercent"]),
            "high_24h": float(r["highPrice"]),
            "low_24h": float(r["lowPrice"]),
        }
    return out


def fetch_perp_book_tickers(symbols: list[str] | None = None) -> dict[str, dict[str, float]]:
    """Fetch live Binance Futures best bid/ask snapshot (`/fapi/v1/ticker/bookTicker`)."""
    raw = _http_get_json(f"{FAPI_BASE}/fapi/v1/ticker/bookTicker", timeout=10, retries=2)
    rows = raw if isinstance(raw, list) else [raw]
    wanted = set(symbols) if symbols else None
    out: dict[str, dict[str, float]] = {}
    for r in rows:
        sym = str(r.get("symbol", ""))
        if not sym or (wanted is not None and sym not in wanted):
            continue
        bid_price = float(r.get("bidPrice", 0.0) or 0.0)
        ask_price = float(r.get("askPrice", 0.0) or 0.0)
        mid_price = (
            (bid_price + ask_price) / 2.0
            if (bid_price > 0.0 and ask_price > 0.0)
            else (bid_price or ask_price)
        )
        spread_bps = ((ask_price - bid_price) / mid_price) * 10000.0 if mid_price > 0.0 else 0.0
        out[sym] = {
            "bid_price": bid_price,
            "bid_qty": float(r.get("bidQty", 0.0) or 0.0),
            "ask_price": ask_price,
            "ask_qty": float(r.get("askQty", 0.0) or 0.0),
            "mid_price": mid_price,
            "spread_bps": spread_bps,
            "book_time_ms": float(r.get("time", 0) or 0),
        }
    return out


def fetch_exchange_filters(
    symbols: list[str] | tuple[str, ...] | None = None,
    *,
    cache_path: Path | None = None,
    ttl_sec: float = 86_400.0,
    meta_out: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """
    Fetch Binance USDⓈ-M Futures `/fapi/v1/exchangeInfo` LOT_SIZE & MIN_NOTIONAL filters
    with local 24h cache, stale-cache fallback, and Binance 2026 conservative floors.
    """
    wanted = {str(s).upper() for s in symbols} if symbols else set(DEFAULT_EXCHANGE_FILTERS.keys())
    now_s = time.time()
    stale_filters: dict[str, dict[str, Any]] | None = None
    stale_fetched_at: float | None = None
    if cache_path is not None and cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            fetched_at = float(cached.get("fetched_at_epoch_sec", 0.0) or 0.0)
            filters_map = cached.get("filters") or {}
            if all(sym in filters_map for sym in wanted):
                candidate = {sym: dict(filters_map[sym]) for sym in wanted}
                if (now_s - fetched_at) < ttl_sec:
                    if meta_out is not None:
                        meta_out.update(
                            {
                                "source": "cache",
                                "fetched_at_epoch_sec": fetched_at,
                                "error": None,
                            }
                        )
                    return candidate
                stale_filters = candidate
                stale_fetched_at = fetched_at
        except Exception:
            pass

    parsed: dict[str, dict[str, Any]] = {
        sym: dict(DEFAULT_EXCHANGE_FILTERS.get(sym, {"stepSize": "0.001", "minQty": "0.001", "minNotional": 5.0}))
        for sym in wanted
    }
    try:
        info = _http_get_json(f"{FAPI_BASE}/fapi/v1/exchangeInfo", timeout=15, retries=2)
        matched: set[str] = set()
        for sym_row in info.get("symbols") or []:
            sym = str(sym_row.get("symbol", "")).upper()
            if sym not in wanted:
                continue
            matched.add(sym)
            cur = dict(parsed[sym])
            for flt in sym_row.get("filters") or []:
                ftype = str(flt.get("filterType", ""))
                if ftype == "LOT_SIZE":
                    cur["stepSize"] = str(flt.get("stepSize") or cur["stepSize"])
                    cur["minQty"] = str(flt.get("minQty") or cur["minQty"])
                elif ftype == "MIN_NOTIONAL":
                    ex_notional = float(flt.get("notional") or 0.0)
                    cur["minNotional"] = max(float(cur["minNotional"]), ex_notional)
            parsed[sym] = cur
        missing_syms = sorted(wanted - matched)
        if missing_syms:
            raise ValueError(f"exchangeInfo missing symbols: {missing_syms}")
        if cache_path is not None:
            atomic_write_json(cache_path, {"fetched_at_epoch_sec": now_s, "filters": parsed}, indent=2)
        if meta_out is not None:
            meta_out.update(
                {
                    "source": "live",
                    "fetched_at_epoch_sec": now_s,
                    "error": None,
                }
            )
        return parsed
    except Exception as exc:
        err_msg = _scrub_error(exc)
        if stale_filters is not None:
            if meta_out is not None:
                meta_out.update(
                    {
                        "source": "stale_cache",
                        "fetched_at_epoch_sec": stale_fetched_at,
                        "error": err_msg,
                    }
                )
            return stale_filters
        if meta_out is not None:
            meta_out.update(
                {
                    "source": "default_fallback",
                    "fetched_at_epoch_sec": None,
                    "error": err_msg,
                }
            )
        return parsed


def load_or_download_dataset(
    data_dir: Path,
    symbol: str = "BTCUSDT",
    days: int = 60,
    interval: str = "15m",
    refresh: bool = False,
) -> dict[str, Any]:
    """Caches Binance Perp (interval + 4h), Spot (interval), Funding, and OI JSON locally."""
    hist_dir = data_dir / "historical"
    hist_dir.mkdir(parents=True, exist_ok=True)
    cache_file = hist_dir / f"{symbol.lower()}_{interval}_{days}d.json"

    if cache_file.exists() and not refresh:
        raw = json.loads(cache_file.read_text(encoding="utf-8"))
        return _deserialize_dataset(raw)

    now_ms = int(time.time() * 1000)
    perp_bars = fetch_klines(symbol, interval, days=days, market="perp", end_time_ms=now_ms)
    spot_bars = fetch_klines(symbol, interval, days=days, market="spot", end_time_ms=now_ms)
    perp_4h = fetch_klines(symbol, "4h", days=days + 20, market="perp", end_time_ms=now_ms)
    funding = fetch_funding_history(symbol, days=days + 10, end_time_ms=now_ms)
    oi_bars = fetch_open_interest_history(symbol, period=interval, limit=500)

    payload = {
        "symbol": symbol,
        "interval": interval,
        "days": days,
        "downloaded_at_ms": now_ms,
        "perp_bars": [c.__dict__ for c in perp_bars],
        "spot_bars": [c.__dict__ for c in spot_bars],
        "perp_4h": [c.__dict__ for c in perp_4h],
        "funding": [f.__dict__ for f in funding],
        "oi_bars": [o.__dict__ for o in oi_bars],
    }
    cache_file.write_text(json.dumps(payload), encoding="utf-8")
    return _deserialize_dataset(payload)


def _deserialize_dataset(raw: dict[str, Any]) -> dict[str, Any]:
    perp_raw = raw.get("perp_bars", raw.get("perp_15m", []))
    spot_raw = raw.get("spot_bars", raw.get("spot_15m", []))
    oi_raw = raw.get("oi_bars", raw.get("oi_15m", []))
    return {
        "symbol": raw["symbol"],
        "interval": raw.get("interval", "15m"),
        "days": raw["days"],
        "downloaded_at_ms": raw["downloaded_at_ms"],
        "perp_bars": [Candle(**c) for c in perp_raw],
        "spot_bars": [Candle(**c) for c in spot_raw],
        "perp_4h": [Candle(**c) for c in raw["perp_4h"]],
        "funding": [FundingPoint(**f) for f in raw["funding"]],
        "oi_bars": [OpenInterestPoint(**o) for o in oi_raw],
    }
