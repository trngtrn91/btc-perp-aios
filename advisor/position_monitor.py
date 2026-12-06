from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any

from engine.providers.binance_rest import fetch_perp_24hr_tickers

from advisor.storage import AdvisorDB


def _default_mark_price_fetcher(symbols: list[str]) -> dict[str, float]:
    raw = fetch_perp_24hr_tickers(symbols)
    out: dict[str, float] = {}
    for sym in symbols:
        info = raw.get(sym)
        if not isinstance(info, Mapping):
            continue
        raw_px = info.get("last_price")
        if raw_px is None or isinstance(raw_px, bool):
            continue
        try:
            px = float(raw_px)
        except (TypeError, ValueError):
            continue
        if math.isfinite(px) and px > 0.0:
            out[sym] = px
    return out


class AdvisorPositionMonitor:
    """Monitors open Advisor paper positions against live Binance marks and settles SL/LIQ hits."""

    def __init__(
        self,
        *,
        db: AdvisorDB,
        price_fetcher: Callable[[list[str]], Mapping[str, float]] = _default_mark_price_fetcher,
    ) -> None:
        self.db = db
        self._price_fetcher = price_fetcher

    def check_once(self, *, now_utc: datetime | None = None) -> list[dict[str, Any]]:
        open_positions = self.db.list_open_paper_positions()
        if not open_positions:
            return []

        symbols = sorted({str(p["symbol"]).upper().strip() for p in open_positions if p.get("symbol")})
        if not symbols:
            return []

        try:
            marks = dict(self._price_fetcher(symbols))
        except Exception as exc:
            print(f"[advisor.position_monitor] price fetch error: {exc}", flush=True)
            return []

        now_dt = now_utc or datetime.now(tz=timezone.utc)
        closed_positions: list[dict[str, Any]] = []

        for pos in open_positions:
            sym = str(pos.get("symbol", "")).upper().strip()
            raw_mark = marks.get(sym)
            if raw_mark is None or isinstance(raw_mark, bool):
                continue
            try:
                mark = float(raw_mark)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(mark) or mark <= 0.0:
                continue

            direction = str(pos.get("direction", "LONG")).upper()
            active_stop = float(pos.get("trail_stop") or pos.get("initial_stop") or 0.0)
            liq = float(pos.get("est_liq_price") or 0.0)

            trigger_status: str | None = None
            if direction == "LONG":
                if liq > 0.0 and mark <= liq:
                    trigger_status = "CLOSED_LIQ"
                elif active_stop > 0.0 and mark <= active_stop:
                    trigger_status = "CLOSED_SL"
            elif direction == "SHORT":
                if liq > 0.0 and mark >= liq:
                    trigger_status = "CLOSED_LIQ"
                elif active_stop > 0.0 and mark >= active_stop:
                    trigger_status = "CLOSED_SL"

            if trigger_status is None:
                continue

            try:
                closed = self.db.close_paper_position(
                    str(pos["position_id"]),
                    exit_price=mark,
                    status=trigger_status,
                    closed_at_utc=now_dt,
                )
                closed_positions.append(closed)
            except (ValueError, KeyError):
                # Position may have been closed manually concurrently
                continue

        return closed_positions


async def advisor_position_monitor_loop(
    monitor: AdvisorPositionMonitor,
    *,
    poll_interval_sec: float = 30.0,
) -> None:
    """Asyncio loop checking OPEN Advisor positions against live SL/LIQ levels."""
    interval = max(10.0, float(poll_interval_sec))
    while True:
        try:
            await asyncio.to_thread(monitor.check_once)
        except Exception as exc:
            print(f"[advisor.position_monitor] check error: {exc}", flush=True)
        await asyncio.sleep(interval)
