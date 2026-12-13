from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from engine.features.causal_smc import compute_causal_atr_pct
from engine.models import Candle
from engine.providers.binance_rest import (
    FAPI_BASE,
    _http_get_json,
    fetch_funding_history,
    fetch_klines,
    fetch_perp_24hr_tickers,
)

from advisor.models import parse_iso_utc
from advisor.storage import AdvisorDB

BAR_4H_MS = 4 * 60 * 60 * 1000


def _parse_positive_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) and val > 0.0 else None


def _default_mark_price_fetcher(symbols: list[str]) -> dict[str, float]:
    """Fetch live Binance Futures markPrice via /fapi/v1/premiumIndex (ticker fallback only if absent)."""
    wanted = [str(s).upper().strip() for s in symbols if str(s).strip()]
    if not wanted:
        return {}
    wanted_set = set(wanted)
    out: dict[str, float] = {}

    raw = _http_get_json(f"{FAPI_BASE}/fapi/v1/premiumIndex", timeout=10, retries=2)
    rows = raw if isinstance(raw, list) else ([raw] if isinstance(raw, Mapping) else [])
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        sym = str(row.get("symbol", "")).upper().strip()
        if sym not in wanted_set:
            continue
        px = _parse_positive_float(row.get("markPrice"))
        if px is not None:
            out[sym] = px

    missing = [sym for sym in wanted if sym not in out]
    if missing:
        tickers = fetch_perp_24hr_tickers(missing)
        for sym in missing:
            info = tickers.get(sym)
            if not isinstance(info, Mapping):
                continue
            px = _parse_positive_float(info.get("last_price"))
            if px is not None:
                out[sym] = px
    return out


def _default_4h_klines_fetcher(symbol: str, end_time_ms: int) -> list[Candle]:
    return fetch_klines(symbol, "4h", days=10, market="perp", end_time_ms=end_time_ms)


def default_funding_fetcher(symbol: str, start_ms: int, end_ms: int) -> list[Any]:
    span_days = max(2, int(max(0, end_ms - start_ms) / 86_400_000) + 2)
    return fetch_funding_history(symbol, days=span_days, end_time_ms=end_ms)


def evaluate_mark_exit(pos: Mapping[str, Any], mark: float) -> tuple[str, str] | None:
    """
    Evaluate 100% exit conditions against live mark price:
      1. Fixed TP full exit (highest priority when take_profit is not None)
      2. Liquidation check
      3. Effective stop (initial_stop vs trail_stop) -> CHANDELIER_TRAIL or STOP_LOSS
    """
    if not math.isfinite(mark) or mark <= 0.0:
        return None

    direction = str(pos.get("direction", "LONG")).upper()
    initial_stop = _parse_positive_float(pos.get("initial_stop")) or 0.0
    trail_stop = _parse_positive_float(pos.get("trail_stop")) or initial_stop
    take_profit = _parse_positive_float(pos.get("take_profit"))
    liq = _parse_positive_float(pos.get("est_liq_price")) or 0.0

    if direction == "SHORT":
        if take_profit is not None and mark <= take_profit:
            return ("CLOSED_TP", "TAKE_PROFIT")
        if liq > 0.0 and mark >= liq:
            return ("CLOSED_LIQ", "CLOSED_LIQ")
        candidates = [s for s in (initial_stop, trail_stop) if s > 0.0]
        effective_stop = min(candidates) if candidates else 0.0
        if effective_stop > 0.0 and mark >= effective_stop:
            if trail_stop > 0.0 and initial_stop > 0.0 and trail_stop < initial_stop:
                return ("CLOSED_TRAIL", "CHANDELIER_TRAIL")
            return ("CLOSED_SL", "STOP_LOSS")
    elif direction == "LONG":
        if take_profit is not None and mark >= take_profit:
            return ("CLOSED_TP", "TAKE_PROFIT")
        if liq > 0.0 and mark <= liq:
            return ("CLOSED_LIQ", "CLOSED_LIQ")
        candidates = [s for s in (initial_stop, trail_stop) if s > 0.0]
        effective_stop = max(candidates) if candidates else 0.0
        if effective_stop > 0.0 and mark <= effective_stop:
            if trail_stop > 0.0 and initial_stop > 0.0 and trail_stop > initial_stop:
                return ("CLOSED_TRAIL", "CHANDELIER_TRAIL")
            return ("CLOSED_SL", "STOP_LOSS")

    return None


class AdvisorPositionMonitor:
    """Monitors open Advisor paper positions against live Binance marks and 4H Chandelier trails."""

    def __init__(
        self,
        *,
        db: AdvisorDB,
        price_fetcher: Callable[[list[str]], Mapping[str, float]] = _default_mark_price_fetcher,
        klines_fetcher: Callable[[str, int], Sequence[Candle]] | None = _default_4h_klines_fetcher,
        funding_fetcher: Callable[[str, int, int], Sequence[Any]] | None = None,
        auto_pyramid: bool = True,
        atr_mult: float = 3.0,
        atr_period: int = 14,
        klines_retry_cooldown_sec: float = 60.0,
    ) -> None:
        self.db = db
        self._price_fetcher = price_fetcher
        self._klines_fetcher = klines_fetcher
        self._funding_fetcher = funding_fetcher
        self._auto_pyramid = bool(auto_pyramid)
        self._atr_mult = float(atr_mult)
        self._atr_period = int(atr_period)
        self._klines_retry_cooldown_sec = max(0.0, float(klines_retry_cooldown_sec))
        self._klines_error_ts: dict[str, float] = {}
        self._funding_error_ts: dict[str, float] = {}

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

        now_dt = (now_utc or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
        closed_positions: list[dict[str, Any]] = []

        for pos in open_positions:
            sym = str(pos.get("symbol", "")).upper().strip()
            mark = _parse_positive_float(marks.get(sym))
            if mark is None:
                continue

            triggered = evaluate_mark_exit(pos, mark)
            if triggered is None:
                continue
            trigger_status, exit_reason = triggered

            try:
                closed = self.db.close_paper_position(
                    str(pos["position_id"]),
                    exit_price=mark,
                    status=trigger_status,
                    exit_reason=exit_reason,
                    closed_at_utc=now_dt,
                )
                closed_positions.append(closed)
            except (ValueError, KeyError):
                # Position may have been closed manually concurrently
                continue

        return closed_positions

    def ratchet_trails_once(
        self,
        *,
        now_utc: datetime | None = None,
        force: bool = False,
    ) -> list[dict[str, Any]]:
        if self._klines_fetcher is None:
            return []

        open_positions = self.db.list_open_paper_positions()
        if not open_positions:
            return []

        now_dt = (now_utc or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
        now_sec = now_dt.timestamp()
        now_ms = int(now_sec * 1000)
        latest_expected_close_ms = (now_ms // BAR_4H_MS) * BAR_4H_MS - 1

        due_by_symbol: dict[str, list[tuple[dict[str, Any], int]]] = {}
        for pos in open_positions:
            sym = str(pos.get("symbol", "")).upper().strip()
            if not sym:
                continue
            try:
                opened_ms = int(parse_iso_utc(str(pos["opened_at_utc"])).timestamp() * 1000)
            except ValueError:
                continue
            raw_last_bar = pos.get("last_trail_bar_ms")
            last_bar_ms = int(raw_last_bar) if raw_last_bar is not None else None
            if not force:
                if latest_expected_close_ms <= opened_ms:
                    continue
                if last_bar_ms is not None and last_bar_ms >= latest_expected_close_ms:
                    continue
                last_err_ts = self._klines_error_ts.get(sym)
                if (
                    last_err_ts is not None
                    and (now_sec - last_err_ts) < self._klines_retry_cooldown_sec
                ):
                    continue
            due_by_symbol.setdefault(sym, []).append((pos, opened_ms))

        if not due_by_symbol:
            return []

        updated_positions: list[dict[str, Any]] = []
        for sym, pos_items in sorted(due_by_symbol.items()):
            try:
                raw_bars = list(self._klines_fetcher(sym, now_ms))
            except Exception as exc:
                self._klines_error_ts[sym] = now_sec
                print(
                    f"[advisor.position_monitor] 4H klines fetch error for {sym}: {exc}",
                    flush=True,
                )
                continue

            self._klines_error_ts.pop(sym, None)
            closed_bars = sorted(
                [c for c in raw_bars if int(c.close_time_ms) <= now_ms],
                key=lambda c: int(c.open_time_ms),
            )
            if not closed_bars:
                continue

            for pos, opened_ms in pos_items:
                raw_last_bar = pos.get("last_trail_bar_ms")
                last_bar_ms = int(raw_last_bar) if raw_last_bar is not None else None
                watermark_ms = max(opened_ms, last_bar_ms if last_bar_ms is not None else 0)

                direction = str(pos.get("direction", "LONG")).upper()
                initial_stop = float(pos["initial_stop"])
                extreme = float(
                    pos.get("extreme_price")
                    if pos.get("extreme_price") is not None
                    else pos["entry_price"]
                )
                trail = float(
                    pos.get("trail_stop")
                    if pos.get("trail_stop") is not None
                    else initial_stop
                )
                newest_bar_ms = last_bar_ms
                processed_any = False

                for idx, bar in enumerate(closed_bars):
                    bar_close_ms = int(bar.close_time_ms)
                    if bar_close_ms <= watermark_ms:
                        continue
                    processed_any = True
                    newest_bar_ms = bar_close_ms

                    if direction == "SHORT":
                        extreme = min(extreme, float(bar.low))
                    elif direction == "LONG":
                        extreme = max(extreme, float(bar.high))

                    if idx >= 1:
                        atr_pct = compute_causal_atr_pct(
                            closed_bars, idx, period=self._atr_period
                        )
                        atr14 = float(bar.close) * (atr_pct / 100.0)
                        if math.isfinite(atr14) and atr14 > 0.0:
                            if direction == "SHORT":
                                candidate = extreme + self._atr_mult * atr14
                                trail = min(trail, initial_stop, candidate)
                            elif direction == "LONG":
                                candidate = extreme - self._atr_mult * atr14
                                if candidate > 0.0:
                                    trail = max(trail, initial_stop, candidate)

                if not processed_any:
                    continue

                try:
                    updated = self.db.update_paper_position_trail(
                        str(pos["position_id"]),
                        extreme_price=extreme,
                        trail_stop=trail,
                        last_trail_bar_ms=newest_bar_ms,
                    )
                    if updated is not None:
                        updated_positions.append(updated)
                except (ValueError, KeyError):
                    continue

        return updated_positions

    def check_pyramid_triggers_once(self, *, now_utc: datetime | None = None) -> list[dict[str, Any]]:
        """Auto-fill Leg 2 / Leg 3 when `auto_pyramid` is enabled and live mark crosses leg trigger."""
        _ = now_utc
        if not self._auto_pyramid:
            return []
        open_positions = [
            pos for pos in self.db.list_open_paper_positions() if int(pos.get("legs_filled", 1)) < 3
        ]
        if not open_positions:
            return []
        symbols = sorted({str(p["symbol"]).upper().strip() for p in open_positions if p.get("symbol")})
        if not symbols:
            return []
        try:
            marks = dict(self._price_fetcher(symbols))
        except Exception as exc:
            print(f"[advisor.position_monitor] auto-pyramid price fetch error: {exc}", flush=True)
            return []

        added: list[dict[str, Any]] = []
        for pos in open_positions:
            sym = str(pos.get("symbol", "")).upper().strip()
            mark = _parse_positive_float(marks.get(sym))
            if mark is None:
                continue
            if evaluate_mark_exit(pos, mark) is not None:
                continue
            legs_filled = int(pos.get("legs_filled", 1))
            legs = list(pos.get("pyramid_legs") or [])
            next_leg_num = legs_filled + 1
            next_leg = next(
                (leg for leg in legs if int(leg.get("leg_num", 0)) == next_leg_num),
                legs[legs_filled] if legs_filled < len(legs) else None,
            )
            if not isinstance(next_leg, Mapping):
                continue
            trigger_px = _parse_positive_float(next_leg.get("price"))
            if trigger_px is None:
                continue
            direction = str(pos.get("direction", "LONG")).upper()
            triggered = (
                (direction == "LONG" and mark >= trigger_px)
                or (direction == "SHORT" and mark <= trigger_px)
            )
            if not triggered:
                continue
            try:
                updated = self.db.add_pyramid_leg(
                    str(pos["position_id"]),
                    fill_price=mark,
                    expected_leg=next_leg_num,
                )
                added.append(updated)
            except (ValueError, KeyError):
                continue
        return added

    def settle_funding_once(self, *, now_utc: datetime | None = None) -> list[dict[str, Any]]:
        """Settle 8h Binance perp funding cashflows idempotently on open Advisor positions."""
        if self._funding_fetcher is None:
            return []
        open_positions = self.db.list_open_paper_positions()
        if not open_positions:
            return []
        now_dt = (now_utc or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
        now_sec = now_dt.timestamp()
        now_ms = int(now_sec * 1000)

        by_symbol: dict[str, list[tuple[dict[str, Any], int, int | None]]] = {}
        for pos in open_positions:
            sym = str(pos.get("symbol", "")).upper().strip()
            if not sym:
                continue
            last_err_ts = self._funding_error_ts.get(sym)
            if last_err_ts is not None and (now_sec - last_err_ts) < self._klines_retry_cooldown_sec:
                continue
            try:
                opened_ms = int(parse_iso_utc(str(pos["opened_at_utc"])).timestamp() * 1000)
            except ValueError:
                continue
            raw_last_f = pos.get("last_funding_ms")
            last_f_ms = int(raw_last_f) if raw_last_f is not None else None
            wm_ms = max(opened_ms, last_f_ms or 0)
            if now_ms <= wm_ms:
                continue
            by_symbol.setdefault(sym, []).append((pos, wm_ms, last_f_ms))

        updated_list: list[dict[str, Any]] = []
        for sym, items in sorted(by_symbol.items()):
            min_wm = min(item[1] for item in items)
            try:
                points = list(self._funding_fetcher(sym, min_wm, now_ms))
            except Exception as exc:
                self._funding_error_ts[sym] = now_sec
                print(f"[advisor.position_monitor] funding fetch error for {sym}: {exc}", flush=True)
                continue
            self._funding_error_ts.pop(sym, None)
            if not points:
                continue

            for pos, wm_ms, last_f_ms in items:
                direction = str(pos.get("direction", "LONG")).upper()
                notional = float(pos.get("notional_usdt", 0.0) or 0.0)
                if notional <= 0.0:
                    continue
                delta = 0.0
                max_ft_ms = 0
                for pt in points:
                    if isinstance(pt, Mapping):
                        ft_raw = pt.get("funding_time_ms") or pt.get("fundingTime")
                        rate_raw = pt.get("funding_rate") if "funding_rate" in pt else pt.get("fundingRate")
                    else:
                        ft_raw = getattr(pt, "funding_time_ms", None)
                        rate_raw = getattr(pt, "funding_rate", None)
                    if ft_raw is None or rate_raw is None:
                        continue
                    try:
                        ft_ms = int(ft_raw)
                        rate = float(rate_raw)
                    except (TypeError, ValueError):
                        continue
                    if not math.isfinite(rate) or ft_ms <= wm_ms or ft_ms > now_ms:
                        continue
                    cashflow = notional * rate
                    delta += cashflow if direction == "LONG" else -cashflow
                    if ft_ms > max_ft_ms:
                        max_ft_ms = ft_ms
                if max_ft_ms <= 0:
                    continue
                try:
                    updated = self.db.apply_paper_position_funding(
                        str(pos["position_id"]),
                        funding_delta_usdt=delta,
                        last_funding_ms=max_ft_ms,
                        expected_last_funding_ms=last_f_ms,
                    )
                    if updated is not None:
                        updated_list.append(updated)
                except (ValueError, KeyError):
                    continue
        return updated_list


async def advisor_position_monitor_loop(
    monitor: AdvisorPositionMonitor,
    *,
    poll_interval_sec: float = 15.0,
) -> None:
    """Asyncio loop checking OPEN Advisor positions against live TP/SL/LIQ, funding, and 4H Chandelier trails."""
    interval = max(5.0, float(poll_interval_sec))
    while True:
        try:
            await asyncio.to_thread(monitor.settle_funding_once)
        except Exception as exc:
            print(f"[advisor.position_monitor] funding error: {exc}", flush=True)
        try:
            await asyncio.to_thread(monitor.check_once)
        except Exception as exc:
            print(f"[advisor.position_monitor] check error: {exc}", flush=True)
        try:
            await asyncio.to_thread(monitor.check_pyramid_triggers_once)
        except Exception as exc:
            print(f"[advisor.position_monitor] auto-pyramid error: {exc}", flush=True)
        try:
            await asyncio.to_thread(monitor.ratchet_trails_once)
        except Exception as exc:
            print(f"[advisor.position_monitor] trail ratchet error: {exc}", flush=True)
        await asyncio.sleep(interval)
