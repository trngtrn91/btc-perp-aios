from __future__ import annotations

import asyncio
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, Protocol

from advisor.models import parse_iso_utc
from advisor.storage import AdvisorDB, OPEN_BOOK_WATCHER_KV_KEY, ReadOnlyCoreReader

BookSource = Literal["CORE", "ADVISOR"]
BookEventType = Literal["OPENED", "LEG_ADDED", "CLOSED"]
MAX_TRACKED_CLOSED_IDS = 500
MAX_TRACKED_STALE_BAR_KEYS = 200
ADVISOR_OPEN_GRACE_SEC = 30.0


class OpenBookSender(Protocol):
    def send_message(self, chat_id: str, text: str) -> str | None: ...


@dataclass(frozen=True)
class OpenBookEvent:
    """Single lifecycle transition detected across Core or Advisor Open Book."""

    source: BookSource
    event_type: BookEventType
    symbol: str
    direction: Literal["LONG", "SHORT"]
    state_key: str
    message_text: str


def _fmt_price(px: float) -> str:
    if px >= 10:
        return f"${px:,.2f}"
    return f"${px:,.4f}"


def _fmt_signed_usd(val: float) -> str:
    sign = "+" if val >= 0 else "-"
    return f"{sign}${abs(val):,.2f}"


def _fmt_signed_r(val: float) -> str:
    sign = "+" if val >= 0 else "-"
    return f"{sign}{abs(val):.2f}R"


def _source_tag(source: BookSource, sleeve: str | None = None) -> str:
    if source == "CORE":
        return f"[CORE/{(sleeve or 'CTA').upper()}]"
    return "[ADVISOR]"


def _parse_positive_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) and val > 0.0 else None


def _format_tp_suffix(source: BookSource, pos: Mapping[str, Any]) -> str:
    if source != "ADVISOR":
        return ""
    tp = _parse_positive_float(pos.get("take_profit"))
    return f" | TP: {_fmt_price(tp)}" if tp is not None else ""


def format_open_book_opened(source: BookSource, pos: Mapping[str, Any]) -> str:
    symbol = str(pos.get("symbol", "UNKNOWN")).upper()
    direction = str(pos.get("direction", "LONG")).upper()
    leverage = int(round(float(pos.get("leverage", 5.0) or 5.0)))
    legs_filled = int(pos.get("legs_filled", 1) or 1)
    entry = float(pos.get("entry_price" if source == "ADVISOR" else "entry", 0.0) or 0.0)
    stop = float(
        pos.get("trail_stop")
        if pos.get("trail_stop") is not None
        else pos.get("initial_stop", 0.0) or 0.0
    )
    notional = float(pos.get("notional_usdt" if source == "ADVISOR" else "notional", 0.0) or 0.0)
    margin = float(pos.get("margin_allocated_usdt", 0.0) or 0.0)
    risk = float(pos.get("risk_usdt", 0.0) or 0.0)
    tag = _source_tag(source, str(pos.get("sleeve", "CTA")))
    tp_suffix = _format_tp_suffix(source, pos)

    lines = [
        f"OPEN BOOK | OPENED {tag}",
        f"{symbol} {direction} | {leverage}x ISOLATED | LEG {legs_filled}/3",
        f"Entry: {_fmt_price(entry)} | Stop: {_fmt_price(stop)}{tp_suffix}",
        f"Notional: ${notional:,.2f} | Margin: ${margin:,.2f} | Risk: ${risk:,.2f}",
    ]
    if source == "ADVISOR" and pos.get("card_id"):
        lines.append(f"Card: {pos['card_id']}")
    return "\n".join(lines)


def format_open_book_leg_added(source: BookSource, pos: Mapping[str, Any]) -> str:
    symbol = str(pos.get("symbol", "UNKNOWN")).upper()
    direction = str(pos.get("direction", "LONG")).upper()
    leverage = int(round(float(pos.get("leverage", 5.0) or 5.0)))
    legs_filled = int(pos.get("legs_filled", 2) or 2)
    entry = float(pos.get("entry_price" if source == "ADVISOR" else "entry", 0.0) or 0.0)
    stop = float(
        pos.get("trail_stop")
        if pos.get("trail_stop") is not None
        else pos.get("initial_stop", 0.0) or 0.0
    )
    notional = float(pos.get("notional_usdt" if source == "ADVISOR" else "notional", 0.0) or 0.0)
    margin = float(pos.get("margin_allocated_usdt", 0.0) or 0.0)
    risk = float(pos.get("risk_usdt", 0.0) or 0.0)
    tag = _source_tag(source, str(pos.get("sleeve", "CTA")))
    tp_suffix = _format_tp_suffix(source, pos)

    return "\n".join(
        [
            f"OPEN BOOK | LEG {legs_filled}/3 ADDED {tag}",
            f"{symbol} {direction} | {leverage}x ISOLATED | LEG {legs_filled}/3",
            f"Avg Entry: {_fmt_price(entry)} | Stop: {_fmt_price(stop)}{tp_suffix}",
            f"Notional: ${notional:,.2f} | Margin: ${margin:,.2f} | Risk: ${risk:,.2f}",
        ]
    )


def format_open_book_closed(
    source: BookSource,
    record: Mapping[str, Any],
    *,
    reason: str | None = None,
) -> str:
    symbol = str(record.get("symbol", "UNKNOWN")).upper()
    direction = str(record.get("direction", "LONG")).upper()
    leverage = int(round(float(record.get("leverage", 5.0) or 5.0)))
    legs_filled = int(record.get("legs_filled", 1) or 1)
    tag = _source_tag(source, str(record.get("sleeve", "CTA")))
    exit_reason = str(
        reason
        or record.get("exit_reason")
        or record.get("status")
        or "CLOSED"
    ).upper()

    entry = float(record.get("entry_price" if source == "ADVISOR" else "entry", 0.0) or 0.0)
    exit_px_raw = record.get("exit_price" if source == "ADVISOR" else "exit")
    if exit_px_raw is None:
        return "\n".join(
            [
                f"OPEN BOOK | CLOSED {tag} | {exit_reason}",
                f"{symbol} {direction} | {leverage}x ISOLATED | LEGS {legs_filled}/3",
                f"Last Entry: {_fmt_price(entry)} | Exit pending trade log sync",
            ]
        )

    exit_px = float(exit_px_raw)
    net_pnl = float(
        record.get("realized_pnl_usdt" if source == "ADVISOR" else "net_pnl", 0.0) or 0.0
    )
    net_r = float(
        record.get("realized_r_multiple" if source == "ADVISOR" else "net_r", 0.0) or 0.0
    )
    return "\n".join(
        [
            f"OPEN BOOK | CLOSED {tag} | {exit_reason}",
            f"{symbol} {direction} | {leverage}x ISOLATED | LEGS {legs_filled}/3",
            f"Entry: {_fmt_price(entry)} -> Exit: {_fmt_price(exit_px)}",
            f"Net PnL: {_fmt_signed_usd(net_pnl)} ({_fmt_signed_r(net_r)})",
        ]
    )


def format_stale_bar_skipped(item: Mapping[str, Any]) -> str:
    symbol = str(item.get("symbol", "UNKNOWN")).upper()
    reason = str(item.get("blocking_reason", "STALE_BAR_MISSED_CLOSE"))
    bar_close_ms = int(item.get("bar_close_ms", 0) or 0)
    bar_dt = (
        datetime.fromtimestamp(bar_close_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        if bar_close_ms > 0
        else "unknown"
    )
    return "\n".join(
        [
            "CORE SCAN | STALE BAR SKIPPED",
            f"{symbol} | {reason}",
            f"Bar Close: {bar_dt} (laptop sleep / late wake — entry skipped safely)",
        ]
    )


def _core_state_key(pos: Mapping[str, Any]) -> str:
    return f"{pos['pos_key']}:{int(pos.get('opened_at_ms', 0) or 0)}"


def _normalize_core_open(pos: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "pos_key": str(pos["pos_key"]),
        "opened_at_ms": int(pos.get("opened_at_ms", 0) or 0),
        "symbol": str(pos["symbol"]),
        "sleeve": str(pos.get("sleeve", "CTA")),
        "tier": str(pos.get("tier", "CORE")),
        "direction": str(pos["direction"]),
        "legs_filled": int(pos.get("legs_filled", 1) or 1),
        "entry": float(pos.get("entry", 0.0) or 0.0),
        "trail_stop": float(pos.get("trail_stop", 0.0) or 0.0),
        "leverage": float(pos.get("leverage", 5.0) or 5.0),
        "notional": float(pos.get("notional", 0.0) or 0.0),
        "margin_allocated_usdt": float(pos.get("margin_allocated_usdt", 0.0) or 0.0),
        "risk_usdt": float(pos.get("risk_usdt", 0.0) or 0.0),
    }


def _normalize_advisor_open(pos: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "position_id": str(pos["position_id"]),
        "card_id": str(pos.get("card_id", "")),
        "symbol": str(pos["symbol"]),
        "direction": str(pos["direction"]),
        "legs_filled": int(pos.get("legs_filled", 1) or 1),
        "entry_price": float(pos.get("entry_price", 0.0) or 0.0),
        "initial_stop": float(pos.get("initial_stop", 0.0) or 0.0),
        "trail_stop": float(pos.get("trail_stop", pos.get("initial_stop", 0.0)) or 0.0),
        "take_profit": _parse_positive_float(pos.get("take_profit")),
        "leverage": float(pos.get("leverage", 5.0) or 5.0),
        "notional_usdt": float(pos.get("notional_usdt", 0.0) or 0.0),
        "margin_allocated_usdt": float(pos.get("margin_allocated_usdt", 0.0) or 0.0),
        "risk_usdt": float(pos.get("risk_usdt", 0.0) or 0.0),
    }


def _cap_closed_ids(items: list[str], *, limit: int = MAX_TRACKED_CLOSED_IDS) -> list[str]:
    deduped = list(dict.fromkeys(items))
    return deduped[-limit:]


class OpenBookWatcher:
    """Polls Core (RO) and Advisor Open Books and emits Telegram alerts on lifecycle transitions."""

    def __init__(
        self,
        *,
        db: AdvisorDB,
        core_reader: ReadOnlyCoreReader,
        bot_client: OpenBookSender | None,
        allowed_user_id: str,
    ) -> None:
        self.db = db
        self.core_reader = core_reader
        self.bot_client = bot_client
        self.allowed_user_id = allowed_user_id.strip()

    @staticmethod
    def _empty_state() -> dict[str, Any]:
        return {
            "initialized": True,
            "core_open": {},
            "core_closed_ids": [],
            "advisor_open": {},
            "advisor_closed_ids": [],
            "stale_bar_alerted_keys": [],
        }

    def _baseline_state(
        self,
        core_state: Mapping[str, Any],
        advisor_open: list[dict[str, Any]],
        advisor_closed: list[dict[str, Any]],
        stale_skips: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        core_open_map = {
            _core_state_key(pos): _normalize_core_open(pos)
            for pos in core_state.get("open_positions", [])
        }
        core_closed_ids = _cap_closed_ids(
            [str(t["trade_id"]) for t in core_state.get("recent_trades", []) if t.get("trade_id")]
        )
        advisor_open_map = {
            str(pos["position_id"]): _normalize_advisor_open(pos) for pos in advisor_open
        }
        advisor_closed_ids = _cap_closed_ids(
            [str(pos["position_id"]) for pos in advisor_closed if pos.get("position_id")]
        )
        stale_keys = _cap_closed_ids(
            [f"{s['symbol']}:{int(s['bar_close_ms'])}" for s in (stale_skips or [])],
            limit=MAX_TRACKED_STALE_BAR_KEYS,
        )
        return {
            "initialized": True,
            "core_open": core_open_map,
            "core_closed_ids": core_closed_ids,
            "advisor_open": advisor_open_map,
            "advisor_closed_ids": advisor_closed_ids,
            "stale_bar_alerted_keys": stale_keys,
        }

    def _deliver_and_commit_stale_skip(
        self,
        *,
        skip_key: str,
        message_text: str,
        now_utc: datetime,
    ) -> None:
        if self.bot_client is not None and self.allowed_user_id:
            self.bot_client.send_message(self.allowed_user_id, message_text)

        def _mut(current: Any) -> dict[str, Any]:
            state = dict(current) if isinstance(current, dict) else self._empty_state()
            state["initialized"] = True
            existing = list(state.get("stale_bar_alerted_keys") or [])
            state["stale_bar_alerted_keys"] = _cap_closed_ids(
                [*existing, skip_key],
                limit=MAX_TRACKED_STALE_BAR_KEYS,
            )
            return state

        self.db.update_kv_atomic(OPEN_BOOK_WATCHER_KV_KEY, _mut, now_utc=now_utc)

    def _commit_event(
        self,
        event: OpenBookEvent,
        *,
        payload: dict[str, Any] | None,
        closed_id: str | None,
        now_utc: datetime,
    ) -> None:
        def _mut(current: Any) -> dict[str, Any]:
            state = dict(current) if isinstance(current, dict) else self._empty_state()
            state["initialized"] = True
            if event.source == "CORE":
                core_open = dict(state.get("core_open") or {})
                core_closed = list(state.get("core_closed_ids") or [])
                if event.event_type == "CLOSED":
                    core_open.pop(event.state_key, None)
                    if closed_id:
                        core_closed = _cap_closed_ids([*core_closed, closed_id])
                elif payload is not None:
                    core_open[event.state_key] = payload
                state["core_open"] = core_open
                state["core_closed_ids"] = core_closed
            else:
                adv_open = dict(state.get("advisor_open") or {})
                adv_closed = list(state.get("advisor_closed_ids") or [])
                if event.event_type == "CLOSED":
                    adv_open.pop(event.state_key, None)
                    if closed_id:
                        adv_closed = _cap_closed_ids([*adv_closed, closed_id])
                elif payload is not None:
                    adv_open[event.state_key] = payload
                state["advisor_open"] = adv_open
                state["advisor_closed_ids"] = adv_closed
            return state

        self.db.update_kv_atomic(OPEN_BOOK_WATCHER_KV_KEY, _mut, now_utc=now_utc)

    def _deliver_and_commit(
        self,
        event: OpenBookEvent,
        *,
        payload: dict[str, Any] | None,
        closed_id: str | None,
        now_utc: datetime,
    ) -> None:
        if self.bot_client is not None and self.allowed_user_id:
            self.bot_client.send_message(self.allowed_user_id, event.message_text)
        self._commit_event(event, payload=payload, closed_id=closed_id, now_utc=now_utc)

    def poll_once(self, *, now_utc: datetime | None = None) -> list[OpenBookEvent]:
        now = (now_utc or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
        core_snapshot = self.core_reader.load_open_book_state()
        stale_skips = (
            self.core_reader.load_stale_bar_skips()
            if hasattr(self.core_reader, "load_stale_bar_skips")
            else []
        )
        advisor_open_list = self.db.list_open_paper_positions()
        advisor_closed_list = self.db.list_closed_paper_positions(limit=100)

        prev = self.db.get_kv(OPEN_BOOK_WATCHER_KV_KEY)
        if not isinstance(prev, dict) or not prev.get("initialized"):
            if not core_snapshot.get("healthy", True):
                return []
            baseline = self._baseline_state(
                core_snapshot,
                advisor_open_list,
                advisor_closed_list,
                stale_skips=stale_skips,
            )
            self.db.set_kv(OPEN_BOOK_WATCHER_KV_KEY, baseline, now)
            return []

        emitted: list[OpenBookEvent] = []

        # 1. Core Open Book transitions (skip if state.sqlite read was unhealthy)
        if core_snapshot.get("healthy", True):
            prev_core_open: dict[str, dict[str, Any]] = dict(prev.get("core_open") or {})
            prev_core_closed = set(prev.get("core_closed_ids") or [])
            cur_core_open = {
                _core_state_key(pos): _normalize_core_open(pos)
                for pos in core_snapshot.get("open_positions", [])
            }
            recent_trades = list(core_snapshot.get("recent_trades") or [])

            # Closes first
            for skey, old_pos in prev_core_open.items():
                if skey in cur_core_open:
                    continue
                matched_trade = next(
                    (
                        t
                        for t in recent_trades
                        if str(t.get("symbol")) == str(old_pos.get("symbol"))
                        and str(t.get("sleeve", "CTA")) == str(old_pos.get("sleeve", "CTA"))
                        and int(t.get("opened_at_ms", 0) or 0) == int(old_pos.get("opened_at_ms", 0) or 0)
                        and str(t.get("trade_id", "")) not in prev_core_closed
                    ),
                    None,
                )
                if matched_trade is not None:
                    msg = format_open_book_closed("CORE", matched_trade)
                    closed_id = str(matched_trade["trade_id"])
                else:
                    msg = format_open_book_closed("CORE", old_pos, reason="EXIT_RECORD_PENDING")
                    closed_id = None
                ev = OpenBookEvent(
                    source="CORE",
                    event_type="CLOSED",
                    symbol=str(old_pos["symbol"]),
                    direction="SHORT" if str(old_pos["direction"]).upper() == "SHORT" else "LONG",
                    state_key=skey,
                    message_text=msg,
                )
                self._deliver_and_commit(ev, payload=None, closed_id=closed_id, now_utc=now)
                emitted.append(ev)

            # Opens & pyramid leg adds
            for skey, cur_pos in cur_core_open.items():
                old_pos = prev_core_open.get(skey)
                direction: Literal["LONG", "SHORT"] = (
                    "SHORT" if str(cur_pos["direction"]).upper() == "SHORT" else "LONG"
                )
                if old_pos is None:
                    ev = OpenBookEvent(
                        source="CORE",
                        event_type="OPENED",
                        symbol=str(cur_pos["symbol"]),
                        direction=direction,
                        state_key=skey,
                        message_text=format_open_book_opened("CORE", cur_pos),
                    )
                    self._deliver_and_commit(ev, payload=cur_pos, closed_id=None, now_utc=now)
                    emitted.append(ev)
                elif int(cur_pos.get("legs_filled", 1)) > int(old_pos.get("legs_filled", 1)):
                    ev = OpenBookEvent(
                        source="CORE",
                        event_type="LEG_ADDED",
                        symbol=str(cur_pos["symbol"]),
                        direction=direction,
                        state_key=skey,
                        message_text=format_open_book_leg_added("CORE", cur_pos),
                    )
                    self._deliver_and_commit(ev, payload=cur_pos, closed_id=None, now_utc=now)
                    emitted.append(ev)

        # 2. Advisor Open Book transitions
        prev_adv_open: dict[str, dict[str, Any]] = dict(prev.get("advisor_open") or {})
        prev_adv_closed = set(prev.get("advisor_closed_ids") or [])
        raw_adv_by_id = {str(pos["position_id"]): pos for pos in advisor_open_list}
        cur_adv_open = {
            str(pos["position_id"]): _normalize_advisor_open(pos)
            for pos in sorted(
                advisor_open_list, key=lambda p: str(p.get("opened_at_utc", ""))
            )
        }
        closed_by_id = {
            str(pos["position_id"]): pos for pos in advisor_closed_list if pos.get("position_id")
        }

        for pid, old_pos in prev_adv_open.items():
            if pid in cur_adv_open or pid in prev_adv_closed:
                continue
            closed_row = closed_by_id.get(pid)
            msg = (
                format_open_book_closed("ADVISOR", closed_row)
                if closed_row is not None
                else format_open_book_closed("ADVISOR", old_pos, reason="CLOSED_MANUAL")
            )
            ev = OpenBookEvent(
                source="ADVISOR",
                event_type="CLOSED",
                symbol=str(old_pos["symbol"]),
                direction="SHORT" if str(old_pos["direction"]).upper() == "SHORT" else "LONG",
                state_key=pid,
                message_text=msg,
            )
            self._deliver_and_commit(ev, payload=None, closed_id=pid, now_utc=now)
            emitted.append(ev)

        for pid, cur_pos in cur_adv_open.items():
            old_pos = prev_adv_open.get(pid)
            direction = "SHORT" if str(cur_pos["direction"]).upper() == "SHORT" else "LONG"
            if old_pos is None:
                opened_raw = (raw_adv_by_id.get(pid) or {}).get("opened_at_utc")
                if opened_raw:
                    try:
                        age_sec = (now - parse_iso_utc(str(opened_raw))).total_seconds()
                        if 0.0 <= age_sec < ADVISOR_OPEN_GRACE_SEC:
                            continue
                    except ValueError:
                        pass
                ev = OpenBookEvent(
                    source="ADVISOR",
                    event_type="OPENED",
                    symbol=str(cur_pos["symbol"]),
                    direction=direction,
                    state_key=pid,
                    message_text=format_open_book_opened("ADVISOR", cur_pos),
                )
                self._deliver_and_commit(ev, payload=cur_pos, closed_id=None, now_utc=now)
                emitted.append(ev)
            elif int(cur_pos.get("legs_filled", 1)) > int(old_pos.get("legs_filled", 1)):
                ev = OpenBookEvent(
                    source="ADVISOR",
                    event_type="LEG_ADDED",
                    symbol=str(cur_pos["symbol"]),
                    direction=direction,
                    state_key=pid,
                    message_text=format_open_book_leg_added("ADVISOR", cur_pos),
                )
                self._deliver_and_commit(ev, payload=cur_pos, closed_id=None, now_utc=now)
                emitted.append(ev)

        # 3. Alert once per newly observed STALE_BAR_MISSED_CLOSE skip
        alerted_stale_keys = set(prev.get("stale_bar_alerted_keys") or [])
        for skip in stale_skips:
            skey = f"{skip['symbol']}:{int(skip['bar_close_ms'])}"
            if skey in alerted_stale_keys:
                continue
            self._deliver_and_commit_stale_skip(
                skip_key=skey,
                message_text=format_stale_bar_skipped(skip),
                now_utc=now,
            )
            alerted_stale_keys.add(skey)

        return emitted


async def open_book_watcher_loop(
    watcher: OpenBookWatcher,
    *,
    poll_interval_sec: float = 15.0,
) -> None:
    """Asyncio polling loop emitting Open Book Telegram notifications."""
    interval = max(5.0, float(poll_interval_sec))
    while True:
        try:
            await asyncio.to_thread(watcher.poll_once)
        except Exception as exc:
            print(f"[advisor.open_book_watcher] poll error: {exc}", flush=True)
        await asyncio.sleep(interval)
