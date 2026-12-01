from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from engine.models import Candle, FundingPoint, OpenInterestPoint

FAPI_BASE = "https://fapi.binance.com"
SPOT_BASE = "https://api.binance.com"
USER_AGENT = "btc-perp-aios/0.1"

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
                )
            )
        last_t = int(rows[-1]["fundingTime"])
        if last_t + 1 <= cursor or len(rows) < 1000:
            break
        cursor = last_t + 1
        time.sleep(0.05)

    dedup = {p.funding_time_ms: p for p in points}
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
