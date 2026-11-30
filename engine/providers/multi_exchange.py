from __future__ import annotations

import json
import time
import urllib.request
from datetime import datetime, timezone
from typing import Any

USER_AGENT = "btc-perp-aios/0.1"


def _get_json(url: str, timeout: int = 6) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_multi_exchange_positioning() -> dict[str, Any]:
    """
    $0/mo Mini-CoinGlass aggregator using official public endpoints:
    - Binance Futures (markPrice, funding, OI)
    - Bybit Linear Perp (ticker: OI, funding, markPrice)
    - OKX Swap (OI, funding)
    - Coinbase Spot (BTC-USD spot price for Coinbase Premium Index)
    Gracefully degrades if any secondary exchange is temporarily unreachable.
    """
    now_ms = int(time.time() * 1000)
    exchanges: dict[str, Any] = {}
    errors: list[str] = []

    # 1. Binance Futures + Spot
    binance_mark = None
    binance_spot = None
    try:
        prem = _get_json("https://fapi.binance.com/fapi/v1/premiumIndex?symbol=BTCUSDT")
        oi = _get_json("https://fapi.binance.com/fapi/v1/openInterest?symbol=BTCUSDT")
        spot = _get_json("https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT")
        binance_mark = float(prem["markPrice"])
        binance_spot = float(spot["price"])
        exchanges["binance"] = {
            "status": "ok",
            "mark_price": round(binance_mark, 2),
            "spot_price": round(binance_spot, 2),
            "funding_rate_8h": float(prem["lastFundingRate"]),
            "open_interest_btc": round(float(oi["openInterest"]), 2),
            "open_interest_usd": round(float(oi["openInterest"]) * binance_mark, 2),
        }
    except Exception as exc:
        errors.append(f"binance: {exc}")
        exchanges["binance"] = {"status": "error"}

    # 2. Bybit v5 Linear
    try:
        bybit = _get_json(
            "https://api.bybit.com/v5/market/tickers?category=linear&symbol=BTCUSDT"
        )
        item = bybit["result"]["list"][0]
        b_mark = float(item["markPrice"])
        b_oi_btc = float(item["openInterest"])
        exchanges["bybit"] = {
            "status": "ok",
            "mark_price": round(b_mark, 2),
            "funding_rate_8h": float(item["fundingRate"]),
            "open_interest_btc": round(b_oi_btc, 2),
            "open_interest_usd": round(b_oi_btc * b_mark, 2),
        }
    except Exception as exc:
        errors.append(f"bybit: {exc}")
        exchanges["bybit"] = {"status": "error"}

    # 3. OKX v5 Swap
    try:
        okx_oi = _get_json(
            "https://www.okx.com/api/v5/public/open-interest?instType=SWAP&instId=BTC-USDT-SWAP"
        )["data"][0]
        okx_fr = _get_json(
            "https://www.okx.com/api/v5/public/funding-rate?instId=BTC-USDT-SWAP"
        )["data"][0]
        okx_oi_btc = float(okx_oi["oiCcy"])
        ref_price = binance_mark or 0.0
        exchanges["okx"] = {
            "status": "ok",
            "funding_rate_8h": float(okx_fr["fundingRate"]),
            "open_interest_btc": round(okx_oi_btc, 2),
            "open_interest_usd": round(okx_oi_btc * ref_price, 2) if ref_price else 0.0,
        }
    except Exception as exc:
        errors.append(f"okx: {exc}")
        exchanges["okx"] = {"status": "error"}

    # 4. Coinbase Spot (Coinbase Premium Index)
    coinbase_spot = None
    try:
        cb = _get_json("https://api.coinbase.com/v2/prices/BTC-USD/spot")
        coinbase_spot = float(cb["data"]["amount"])
        exchanges["coinbase_spot"] = {
            "status": "ok",
            "spot_price": round(coinbase_spot, 2),
        }
    except Exception as exc:
        errors.append(f"coinbase: {exc}")
        exchanges["coinbase_spot"] = {"status": "error"}

    # Aggregate OI & OI-weighted Funding
    total_oi_btc = 0.0
    total_oi_usd = 0.0
    weighted_funding_num = 0.0
    for name in ("binance", "bybit", "okx"):
        ex = exchanges.get(name, {})
        if ex.get("status") == "ok":
            oi_btc = ex.get("open_interest_btc", 0.0)
            total_oi_btc += oi_btc
            total_oi_usd += ex.get("open_interest_usd", 0.0)
            weighted_funding_num += oi_btc * ex.get("funding_rate_8h", 0.0)

    oi_weighted_funding = (
        weighted_funding_num / total_oi_btc if total_oi_btc > 0 else 0.0
    )

    perp_spot_basis_bps = (
        ((binance_mark - binance_spot) / binance_spot) * 10000.0
        if binance_mark and binance_spot
        else 0.0
    )
    coinbase_premium_bps = (
        ((coinbase_spot - binance_spot) / binance_spot) * 10000.0
        if coinbase_spot and binance_spot
        else 0.0
    )

    return {
        "provider": "multi_exchange_native_free",
        "timestamp_ms": now_ms,
        "updated_at_utc": datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).isoformat(),
        "total_open_interest_btc": round(total_oi_btc, 2),
        "total_open_interest_usd": round(total_oi_usd, 2),
        "oi_weighted_funding_8h": round(oi_weighted_funding, 6),
        "perp_spot_basis_bps": round(perp_spot_basis_bps, 2),
        "coinbase_premium_bps": round(coinbase_premium_bps, 2),
        "exchanges": exchanges,
        "errors": errors,
    }
