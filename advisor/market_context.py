from __future__ import annotations

import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from engine.features.causal_smc import (
    compute_causal_atr_pct,
    compute_ema_series,
    compute_rsi_series,
)
from engine.features.strategies import _funding_zscore
from engine.features.volume_profile import compute_profile
from engine.providers.binance_rest import (
    fetch_funding_history,
    fetch_klines,
    fetch_open_interest_history,
    fetch_perp_24hr_tickers,
)
from engine.strategy.macro_guard import evaluate_macro_regime
from engine.strategy.profiles import V32_CTA_CORE_PROFILE

from advisor.models import SymbolMarketSnapshot, parse_iso_utc, to_iso_utc


class MarketContextProvider:
    """TTL-cached read-only Binance 4H/1H market structure, funding z-score, OI, and macro regime."""

    def __init__(
        self,
        calendar_path: Path,
        *,
        klines_fetcher: Callable[..., list[Any]] = fetch_klines,
        funding_fetcher: Callable[..., list[Any]] = fetch_funding_history,
        oi_fetcher: Callable[..., list[Any]] = fetch_open_interest_history,
        tickers_fetcher: Callable[..., dict[str, dict[str, float]]] = fetch_perp_24hr_tickers,
        ticker_ttl_sec: float = 60.0,
        klines_ttl_sec: float = 300.0,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.calendar_path = Path(calendar_path)
        self._fetch_klines = klines_fetcher
        self._fetch_funding = funding_fetcher
        self._fetch_oi = oi_fetcher
        self._fetch_tickers = tickers_fetcher
        self._ticker_ttl_sec = ticker_ttl_sec
        self._klines_ttl_sec = klines_ttl_sec
        self._time_fn = time_fn

        self._tickers_cache: tuple[float, dict[str, dict[str, float]]] | None = None
        self._symbol_cache: dict[str, tuple[float, SymbolMarketSnapshot]] = {}

    def get_live_mark_price(self, symbol: str) -> float | None:
        """Fetch current live Binance perp ticker price for symbol (never falls back to 4H close)."""
        sym = symbol.upper().strip()
        if not sym:
            return None
        try:
            tickers = self._fetch_tickers([sym])
        except Exception:
            return None
        info = tickers.get(sym)
        if not isinstance(info, dict):
            return None
        raw = info.get("last_price")
        if raw is None or isinstance(raw, bool):
            return None
        try:
            px = float(raw)
        except (TypeError, ValueError):
            return None
        return px if math.isfinite(px) and px > 0.0 else None

    def get_tickers(self, symbols: list[str] | None = None) -> dict[str, dict[str, float]]:
        now_m = self._time_fn()
        if self._tickers_cache is not None:
            cached_at, data = self._tickers_cache
            if (now_m - cached_at) < self._ticker_ttl_sec:
                return data
        target = symbols or list(V32_CTA_CORE_PROFILE.core_symbols)
        data = self._fetch_tickers(target)
        self._tickers_cache = (now_m, data)
        return data

    def get_macro_evaluation(
        self,
        *,
        now_utc: datetime | None = None,
        sentinel_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return evaluate_macro_regime(
            self.calendar_path,
            now_utc=now_utc or datetime.now(tz=timezone.utc),
            sentinel_override=sentinel_override,
        )

    def calendar_coverage_days(
        self, now_utc: datetime | None = None
    ) -> tuple[float | None, str | None]:
        """Return (days_remaining, max_event_date_utc) for macro_calendar.json coverage."""
        if not self.calendar_path.is_file():
            return None, None
        try:
            data = json.loads(self.calendar_path.read_text(encoding="utf-8"))
        except Exception:
            return None, None
        events = data.get("events") if isinstance(data, dict) else None
        if not isinstance(events, list) or not events:
            return None, None
        parsed_dates: list[datetime] = []
        for ev in events:
            if not isinstance(ev, dict):
                continue
            raw_ts = ev.get("timestamp_utc")
            if not raw_ts:
                continue
            try:
                parsed_dates.append(parse_iso_utc(str(raw_ts)))
            except ValueError:
                continue
        if not parsed_dates:
            return None, None
        max_dt = max(parsed_dates)
        now = (now_utc or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
        days_left = (max_dt - now).total_seconds() / 86400.0
        return days_left, max_dt.strftime("%Y-%m-%d")

    def get_symbol_context(
        self,
        symbol: str,
        *,
        now_utc: datetime | None = None,
        force_refresh: bool = False,
    ) -> SymbolMarketSnapshot:
        sym = symbol.upper().strip()
        now_m = self._time_fn()
        if not force_refresh and sym in self._symbol_cache:
            cached_at, snap = self._symbol_cache[sym]
            if (now_m - cached_at) < self._klines_ttl_sec:
                return snap

        now = (now_utc or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
        end_ms = int(now.timestamp() * 1000)

        perp_4h = self._fetch_klines(sym, "4h", days=35, market="perp", end_time_ms=end_ms)
        if len(perp_4h) < 165:
            raise ValueError(f"Insufficient 4H klines for {sym}: got {len(perp_4h)}, need >= 165")

        perp_1h = self._fetch_klines(sym, "1h", days=10, market="perp", end_time_ms=end_ms)
        funding = self._fetch_funding(sym, days=35, end_time_ms=end_ms)
        oi_bars = self._fetch_oi(sym, period="1h", limit=48)

        tickers = {}
        try:
            tickers = self.get_tickers()
        except Exception:
            tickers = {}

        t_info = tickers.get(sym, {})
        last_4h = perp_4h[-1]
        closes_4h = [c.close for c in perp_4h]
        ema50_4h = float(compute_ema_series(closes_4h, 50)[-1])
        ema150_4h = float(compute_ema_series(closes_4h, 150)[-1])
        atr14_4h_pct = float(compute_causal_atr_pct(perp_4h, len(perp_4h) - 1, period=14))

        if len(perp_1h) >= 55:
            closes_1h = [c.close for c in perp_1h]
            ema20_1h = float(compute_ema_series(closes_1h, 20)[-1])
            ema50_1h = float(compute_ema_series(closes_1h, 50)[-1])
            rsi14_1h = float(compute_rsi_series(closes_1h, 14)[-1])
        else:
            ema20_1h = last_4h.close
            ema50_1h = last_4h.close
            rsi14_1h = 50.0

        fr_8h, fr_z = _funding_zscore(funding, last_4h.close_time_ms, window=90)

        oi_change_24h_pct: float | None = None
        if len(oi_bars) >= 25:
            oi_now = oi_bars[-1].open_interest_value
            oi_prev = oi_bars[-25].open_interest_value
            if oi_prev > 0:
                oi_change_24h_pct = round(((oi_now - oi_prev) / oi_prev) * 100.0, 2)

        live_price = float(t_info.get("last_price") or last_4h.close)
        change_24h_pct = float(t_info.get("price_change_pct_24h") or 0.0)

        recent_24 = perp_4h[-24:]
        donchian24_high = max(c.high for c in recent_24)
        donchian24_low = min(c.low for c in recent_24)
        vp_7d = compute_profile(perp_4h[-42:], bins=36)

        snap = SymbolMarketSnapshot(
            symbol=sym,
            live_price=live_price,
            change_24h_pct=round(change_24h_pct, 2),
            ema50_4h=ema50_4h,
            ema150_4h=ema150_4h,
            trend_4h="BULL" if ema50_4h > ema150_4h else "BEAR",
            atr14_4h_pct=round(atr14_4h_pct, 4),
            ema20_1h=ema20_1h,
            ema50_1h=ema50_1h,
            rsi14_1h=round(rsi14_1h, 2),
            trend_1h="BULL" if ema20_1h > ema50_1h else "BEAR",
            funding_rate_8h=float(fr_8h),
            fr_z=round(float(fr_z), 3),
            oi_change_24h_pct=oi_change_24h_pct,
            as_of_utc=to_iso_utc(now),
            donchian24_high=donchian24_high,
            donchian24_low=donchian24_low,
            vah_7d=vp_7d.vah if vp_7d is not None else None,
            val_7d=vp_7d.val if vp_7d is not None else None,
            poc_7d=vp_7d.poc if vp_7d is not None else None,
        )
        self._symbol_cache[sym] = (now_m, snap)
        return snap
