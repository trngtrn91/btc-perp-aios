from __future__ import annotations

import asyncio
import inspect
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Protocol

from engine.strategy.playbooks import PlaybookConfig, default_primary_playbook, load_enabled_playbooks

from advisor.models import parse_iso_utc
from advisor.position_monitor import AdvisorPositionMonitor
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
    """Single lifecycle transition detected across Core playbooks or Advisor Open Book."""

    source: BookSource
    event_type: BookEventType
    symbol: str
    direction: Literal["LONG", "SHORT"]
    state_key: str
    message_text: str
    account_key: str = "v3.5-cta-core-h1"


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


def format_open_book_opened(
    source: BookSource,
    pos: Mapping[str, Any],
    *,
    playbook_label: str | None = None,
    max_legs: int = 3,
) -> str:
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
    prefix = f"[{playbook_label}] " if (source == "CORE" and playbook_label) else ""

    lines = [
        f"{prefix}OPEN BOOK | OPENED {tag}",
        f"{symbol} {direction} | {leverage}x ISOLATED | LEG {legs_filled}/{max_legs}",
        f"Entry: {_fmt_price(entry)} | Stop: {_fmt_price(stop)}{tp_suffix}",
        f"Notional: ${notional:,.2f} | Margin: ${margin:,.2f} | Risk: ${risk:,.2f}",
    ]
    if source == "ADVISOR" and pos.get("card_id"):
        lines.append(f"Card: {pos['card_id']}")
    return "\n".join(lines)


def format_open_book_leg_added(
    source: BookSource,
    pos: Mapping[str, Any],
    *,
    playbook_label: str | None = None,
    max_legs: int = 3,
) -> str:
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
    prefix = f"[{playbook_label}] " if (source == "CORE" and playbook_label) else ""

    return "\n".join(
        [
            f"{prefix}OPEN BOOK | LEG {legs_filled}/{max_legs} ADDED {tag}",
            f"{symbol} {direction} | {leverage}x ISOLATED | LEG {legs_filled}/{max_legs}",
            f"Avg Entry: {_fmt_price(entry)} | Stop: {_fmt_price(stop)}{tp_suffix}",
            f"Notional: ${notional:,.2f} | Margin: ${margin:,.2f} | Risk: ${risk:,.2f}",
        ]
    )


def format_open_book_closed(
    source: BookSource,
    record: Mapping[str, Any],
    *,
    reason: str | None = None,
    playbook_label: str | None = None,
    max_legs: int = 3,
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
    prefix = f"[{playbook_label}] " if (source == "CORE" and playbook_label) else ""

    entry = float(record.get("entry_price" if source == "ADVISOR" else "entry", 0.0) or 0.0)
    exit_px_raw = record.get("exit_price" if source == "ADVISOR" else "exit")
    if exit_px_raw is None:
        return "\n".join(
            [
                f"{prefix}OPEN BOOK | CLOSED {tag} | {exit_reason}",
                f"{symbol} {direction} | {leverage}x ISOLATED | LEGS {legs_filled}/{max_legs}",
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
            f"{prefix}OPEN BOOK | CLOSED {tag} | {exit_reason}",
            f"{symbol} {direction} | {leverage}x ISOLATED | LEGS {legs_filled}/{max_legs}",
            f"Entry: {_fmt_price(entry)} -> Exit: {_fmt_price(exit_px)}",
            f"Net PnL: {_fmt_signed_usd(net_pnl)} ({_fmt_signed_r(net_r)})",
        ]
    )


def _core_state_key(pos: Mapping[str, Any]) -> str:
    return f"{pos['pos_key']}:{int(pos.get('opened_at_ms', 0) or 0)}"


def _playbook_pos_key(account_key: str, pos: Mapping[str, Any]) -> str:
    return f"{account_key}:{str(pos['symbol']).upper()}:{str(pos['direction']).upper()}"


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
        "extreme_price": float(pos.get("extreme_price", pos.get("entry_price", 0.0)) or 0.0),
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
    """Polls configured Core Playbooks (RO) and Advisor Open Book, emitting labeled Telegram transitions."""

    def __init__(
        self,
        *,
        db: AdvisorDB,
        core_reader: ReadOnlyCoreReader,
        bot_client: OpenBookSender | None,
        allowed_user_id: str,
        repo_root: Path | None = None,
        playbooks: tuple[PlaybookConfig, ...] | None = None,
        position_monitor: AdvisorPositionMonitor | None = None,
    ) -> None:
        self.db = db
        self.core_reader = core_reader
        self.bot_client = bot_client
        self.allowed_user_id = allowed_user_id.strip()
        self.repo_root = repo_root
        self._explicit_playbooks = playbooks
        self.position_monitor = position_monitor
        self._supports_account_key = "account_key" in inspect.signature(core_reader.load_open_book_state).parameters

    def _active_playbooks(self) -> tuple[PlaybookConfig, ...]:
        if self._explicit_playbooks is not None:
            return self._explicit_playbooks
        if not self._supports_account_key:
            return (default_primary_playbook(),)
        return load_enabled_playbooks(self.repo_root)

    @staticmethod
    def _empty_state() -> dict[str, Any]:
        return {
            "initialized": True,
            "seeded_account_keys": [],
            "core_open": {},
            "core_closed_ids": [],
            "playbooks": {},
            "advisor_open": {},
            "advisor_closed_ids": [],
            "stale_bar_alerted_keys": [],
        }

    def _load_book_for_playbook(self, account_key: str) -> dict[str, Any]:
        if self._supports_account_key:
            return self.core_reader.load_open_book_state(account_key=account_key)
        return self.core_reader.load_open_book_state()

    def _load_skips_for_playbook(self, account_key: str) -> list[dict[str, Any]]:
        if not hasattr(self.core_reader, "load_stale_bar_skips"):
            return []
        fn = self.core_reader.load_stale_bar_skips
        if "account_key" in inspect.signature(fn).parameters:
            return fn(account_key=account_key)
        return fn()

    def _commit_stale_skip_silent(
        self,
        *,
        skip_key: str,
        now_utc: datetime,
    ) -> None:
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
        print(f"[advisor.open_book_watcher] diagnostic skip logged silently: {skip_key}", flush=True)

    def _commit_event(
        self,
        event: OpenBookEvent,
        *,
        payload: dict[str, Any] | None,
        closed_id: str | None,
        is_primary: bool,
        legacy_core_key: str | None,
        now_utc: datetime,
    ) -> None:
        def _mut(current: Any) -> dict[str, Any]:
            state = dict(current) if isinstance(current, dict) else self._empty_state()
            state["initialized"] = True
            if event.source == "CORE":
                playbooks_map = dict(state.get("playbooks") or {})
                pb_state = dict(playbooks_map.get(event.account_key) or {"open": {}, "closed_ids": []})
                pb_open = dict(pb_state.get("open") or {})
                pb_closed = list(pb_state.get("closed_ids") or [])
                if event.event_type == "CLOSED":
                    pb_open.pop(event.state_key, None)
                    if closed_id:
                        pb_closed = _cap_closed_ids([*pb_closed, closed_id])
                elif payload is not None:
                    pb_open[event.state_key] = payload
                pb_state["open"] = pb_open
                pb_state["closed_ids"] = pb_closed
                playbooks_map[event.account_key] = pb_state
                state["playbooks"] = playbooks_map

                if is_primary:
                    core_open = dict(state.get("core_open") or {})
                    core_closed = list(state.get("core_closed_ids") or [])
                    ck = legacy_core_key or event.state_key
                    if event.event_type == "CLOSED":
                        core_open.pop(ck, None)
                        if closed_id:
                            core_closed = _cap_closed_ids([*core_closed, closed_id])
                    elif payload is not None:
                        core_open[ck] = payload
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
        is_primary: bool = True,
        legacy_core_key: str | None = None,
        now_utc: datetime,
    ) -> None:
        if self.bot_client is not None and self.allowed_user_id:
            self.bot_client.send_message(self.allowed_user_id, event.message_text)
        self._commit_event(
            event,
            payload=payload,
            closed_id=closed_id,
            is_primary=is_primary,
            legacy_core_key=legacy_core_key,
            now_utc=now_utc,
        )

    def poll_once(self, *, now_utc: datetime | None = None) -> list[OpenBookEvent]:
        now = (now_utc or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
        playbooks = self._active_playbooks()
        advisor_open_list = self.db.list_open_paper_positions()
        advisor_closed_list = self.db.list_closed_paper_positions(limit=100)

        prev = self.db.get_kv(OPEN_BOOK_WATCHER_KV_KEY)
        is_first_init = not isinstance(prev, dict) or not prev.get("initialized")
        if is_first_init:
            primary_pb = next((p for p in playbooks if p.is_primary), playbooks[0])
            primary_snap = self._load_book_for_playbook(primary_pb.account_key)
            if not primary_snap.get("healthy", True):
                return []

            playbooks_kv: dict[str, dict[str, Any]] = {}
            seeded_keys: list[str] = []
            primary_core_open: dict[str, dict[str, Any]] = {}
            primary_closed_ids: list[str] = []
            stale_keys: list[str] = []

            for pb in playbooks:
                snap = primary_snap if pb.account_key == primary_pb.account_key else self._load_book_for_playbook(pb.account_key)
                if not snap.get("healthy", True):
                    continue
                open_map = {
                    _playbook_pos_key(pb.account_key, pos): _normalize_core_open(pos)
                    for pos in snap.get("open_positions", [])
                }
                closed_ids = _cap_closed_ids(
                    [str(t["trade_id"]) for t in snap.get("recent_trades", []) if t.get("trade_id")]
                )
                playbooks_kv[pb.account_key] = {"open": open_map, "closed_ids": closed_ids}
                seeded_keys.append(pb.account_key)
                if pb.account_key == primary_pb.account_key:
                    primary_core_open = {
                        _core_state_key(pos): _normalize_core_open(pos)
                        for pos in snap.get("open_positions", [])
                    }
                    primary_closed_ids = closed_ids
                for sk in self._load_skips_for_playbook(pb.account_key):
                    stale_keys.append(f"{pb.account_key}:{sk['symbol']}:{int(sk['bar_close_ms'])}")

            baseline = {
                "initialized": True,
                "seeded_account_keys": seeded_keys,
                "core_open": primary_core_open,
                "core_closed_ids": primary_closed_ids,
                "playbooks": playbooks_kv,
                "advisor_open": {
                    str(pos["position_id"]): _normalize_advisor_open(pos) for pos in advisor_open_list
                },
                "advisor_closed_ids": _cap_closed_ids(
                    [str(pos["position_id"]) for pos in advisor_closed_list if pos.get("position_id")]
                ),
                "stale_bar_alerted_keys": _cap_closed_ids(stale_keys, limit=MAX_TRACKED_STALE_BAR_KEYS),
            }
            self.db.set_kv(OPEN_BOOK_WATCHER_KV_KEY, baseline, now)
            return []

        swept_closed_ids: set[str] = set()
        if self.position_monitor is not None:
            try:
                swept = self.position_monitor.check_once(now_utc=now)
                swept_closed_ids = {
                    str(p["position_id"]) for p in swept if p.get("position_id")
                }
            except Exception as exc:
                print(
                    f"[advisor.open_book_watcher] position monitor check error: {exc}",
                    flush=True,
                )
            try:
                self.position_monitor.ratchet_trails_once(now_utc=now)
            except Exception as exc:
                print(
                    f"[advisor.open_book_watcher] trail ratchet error: {exc}",
                    flush=True,
                )
            advisor_open_list = self.db.list_open_paper_positions()
            advisor_closed_list = self.db.list_closed_paper_positions(limit=100)

        emitted: list[OpenBookEvent] = []
        assert isinstance(prev, dict)
        seeded_set = set(prev.get("seeded_account_keys") or [])
        playbooks_kv = dict(prev.get("playbooks") or {})
        alerted_stale_keys = set(prev.get("stale_bar_alerted_keys") or [])

        # Backward compat: if KV existed prior to seeded_account_keys field, persist primary migration atomically
        primary_pb = next((p for p in playbooks if p.is_primary), playbooks[0])
        if not seeded_set and "core_open" in prev:
            migrated_open = {
                _playbook_pos_key(primary_pb.account_key, v): v
                for v in dict(prev.get("core_open") or {}).values()
            }
            migrated_closed = list(prev.get("core_closed_ids") or [])
            if primary_pb.account_key not in playbooks_kv:
                playbooks_kv[primary_pb.account_key] = {
                    "open": migrated_open,
                    "closed_ids": migrated_closed,
                }
            seeded_set.add(primary_pb.account_key)

            def _migrate_legacy_kv(
                current: Any,
                *,
                ak: str = primary_pb.account_key,
                m_open: dict[str, Any] = migrated_open,
                m_closed: list[str] = migrated_closed,
            ) -> dict[str, Any]:
                st = dict(current) if isinstance(current, dict) else self._empty_state()
                pbm = dict(st.get("playbooks") or {})
                if ak not in pbm:
                    pbm[ak] = {"open": m_open, "closed_ids": m_closed}
                st["playbooks"] = pbm
                sk = list(dict.fromkeys([*(st.get("seeded_account_keys") or []), ak]))
                st["seeded_account_keys"] = sk
                return st

            self.db.update_kv_atomic(OPEN_BOOK_WATCHER_KV_KEY, _migrate_legacy_kv, now_utc=now)

        # 1. Per-Playbook Core Open Book transitions (silent seed for any newly added account_key)
        for pb in playbooks:
            snap = self._load_book_for_playbook(pb.account_key)
            if not snap.get("healthy", True):
                continue
            max_legs = max(1, len(pb.pyramid_weights))
            is_primary = pb.account_key == primary_pb.account_key

            cur_open = {
                _playbook_pos_key(pb.account_key, pos): _normalize_core_open(pos)
                for pos in snap.get("open_positions", [])
            }
            recent_trades = list(snap.get("recent_trades") or [])

            if pb.account_key not in seeded_set:
                closed_ids = _cap_closed_ids(
                    [str(t["trade_id"]) for t in recent_trades if t.get("trade_id")]
                )
                seed_stale_keys = [
                    f"{pb.account_key}:{sk['symbol']}:{int(sk['bar_close_ms'])}"
                    for sk in self._load_skips_for_playbook(pb.account_key)
                ]

                def _seed_pb_mut(
                    current: Any,
                    *,
                    ak: str = pb.account_key,
                    omap: dict[str, Any] = cur_open,
                    cids: list[str] = closed_ids,
                    stale_seed: list[str] = seed_stale_keys,
                    prim: bool = is_primary,
                    snap_ref: Mapping[str, Any] = snap,
                ) -> dict[str, Any]:
                    st = dict(current) if isinstance(current, dict) else self._empty_state()
                    pbm = dict(st.get("playbooks") or {})
                    pbm[ak] = {"open": omap, "closed_ids": cids}
                    st["playbooks"] = pbm
                    sk = list(dict.fromkeys([*(st.get("seeded_account_keys") or []), ak]))
                    st["seeded_account_keys"] = sk
                    st["stale_bar_alerted_keys"] = _cap_closed_ids(
                        [*(st.get("stale_bar_alerted_keys") or []), *stale_seed],
                        limit=MAX_TRACKED_STALE_BAR_KEYS,
                    )
                    if prim:
                        st["core_open"] = {_core_state_key(p): _normalize_core_open(p) for p in snap_ref.get("open_positions", [])}
                        st["core_closed_ids"] = cids
                    return st

                self.db.update_kv_atomic(OPEN_BOOK_WATCHER_KV_KEY, _seed_pb_mut, now_utc=now)
                seeded_set.add(pb.account_key)
                alerted_stale_keys.update(seed_stale_keys)
                continue

            pb_prev = dict(playbooks_kv.get(pb.account_key) or {"open": {}, "closed_ids": []})
            prev_open: dict[str, dict[str, Any]] = dict(pb_prev.get("open") or {})
            prev_closed = set(pb_prev.get("closed_ids") or [])

            # Check closes or immediate close+reopen (different opened_at_ms on same <account_key>:<sym>:<dir>)
            for skey, old_pos in prev_open.items():
                cur_same_slot = cur_open.get(skey)
                reopened = (
                    cur_same_slot is not None
                    and int(cur_same_slot.get("opened_at_ms", 0) or 0) != int(old_pos.get("opened_at_ms", 0) or 0)
                )
                if cur_same_slot is not None and not reopened:
                    continue
                matched_trade = next(
                    (
                        t
                        for t in recent_trades
                        if str(t.get("symbol")) == str(old_pos.get("symbol"))
                        and str(t.get("sleeve", "CTA")) == str(old_pos.get("sleeve", "CTA"))
                        and int(t.get("opened_at_ms", 0) or 0) == int(old_pos.get("opened_at_ms", 0) or 0)
                        and str(t.get("trade_id", "")) not in prev_closed
                    ),
                    None,
                )
                if matched_trade is not None:
                    msg = format_open_book_closed("CORE", matched_trade, playbook_label=pb.label, max_legs=max_legs)
                    closed_id = str(matched_trade["trade_id"])
                else:
                    msg = format_open_book_closed(
                        "CORE", old_pos, reason="EXIT_RECORD_PENDING", playbook_label=pb.label, max_legs=max_legs
                    )
                    closed_id = None
                ev = OpenBookEvent(
                    source="CORE",
                    event_type="CLOSED",
                    symbol=str(old_pos["symbol"]),
                    direction="SHORT" if str(old_pos["direction"]).upper() == "SHORT" else "LONG",
                    state_key=skey,
                    message_text=msg,
                    account_key=pb.account_key,
                )
                self._deliver_and_commit(
                    ev,
                    payload=None,
                    closed_id=closed_id,
                    is_primary=is_primary,
                    legacy_core_key=_core_state_key(old_pos),
                    now_utc=now,
                )
                emitted.append(ev)

            # Opens & leg adds
            for skey, cur_pos in cur_open.items():
                old_pos = prev_open.get(skey)
                reopened = (
                    old_pos is not None
                    and int(cur_pos.get("opened_at_ms", 0) or 0) != int(old_pos.get("opened_at_ms", 0) or 0)
                )
                direction: Literal["LONG", "SHORT"] = (
                    "SHORT" if str(cur_pos["direction"]).upper() == "SHORT" else "LONG"
                )
                if old_pos is None or reopened:
                    ev = OpenBookEvent(
                        source="CORE",
                        event_type="OPENED",
                        symbol=str(cur_pos["symbol"]),
                        direction=direction,
                        state_key=skey,
                        message_text=format_open_book_opened(
                            "CORE", cur_pos, playbook_label=pb.label, max_legs=max_legs
                        ),
                        account_key=pb.account_key,
                    )
                    self._deliver_and_commit(
                        ev,
                        payload=cur_pos,
                        closed_id=None,
                        is_primary=is_primary,
                        legacy_core_key=_core_state_key(cur_pos),
                        now_utc=now,
                    )
                    emitted.append(ev)
                elif int(cur_pos.get("legs_filled", 1)) > int(old_pos.get("legs_filled", 1)):
                    ev = OpenBookEvent(
                        source="CORE",
                        event_type="LEG_ADDED",
                        symbol=str(cur_pos["symbol"]),
                        direction=direction,
                        state_key=skey,
                        message_text=format_open_book_leg_added(
                            "CORE", cur_pos, playbook_label=pb.label, max_legs=max_legs
                        ),
                        account_key=pb.account_key,
                    )
                    self._deliver_and_commit(
                        ev,
                        payload=cur_pos,
                        closed_id=None,
                        is_primary=is_primary,
                        legacy_core_key=_core_state_key(cur_pos),
                        now_utc=now,
                    )
                    emitted.append(ev)

            # Stale bar & adverse quote drift skips: log silently in SQLite KV only (never DM)
            for skip in self._load_skips_for_playbook(pb.account_key):
                s_id = f"{pb.account_key}:{skip['symbol']}:{int(skip['bar_close_ms'])}"
                legacy_s_id = f"{skip['symbol']}:{int(skip['bar_close_ms'])}"
                if s_id in alerted_stale_keys or (is_primary and legacy_s_id in alerted_stale_keys):
                    continue
                self._commit_stale_skip_silent(
                    skip_key=s_id,
                    now_utc=now,
                )
                alerted_stale_keys.add(s_id)

        # 2. Advisor Open Book transitions (strictly independent `[ADVISOR]` book)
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

        emitted_closed_pids: set[str] = set()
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
                account_key="advisor",
            )
            self._deliver_and_commit(ev, payload=None, closed_id=pid, is_primary=False, now_utc=now)
            emitted.append(ev)
            emitted_closed_pids.add(pid)

        auto_exit_reasons = {"TAKE_PROFIT", "CHANDELIER_TRAIL", "STOP_LOSS", "CLOSED_LIQ"}
        for closed_row in reversed(advisor_closed_list):
            pid = str(closed_row.get("position_id") or "")
            if not pid or pid in prev_adv_closed or pid in emitted_closed_pids:
                continue
            reason_val = str(closed_row.get("exit_reason") or "").upper()
            if pid not in swept_closed_ids and reason_val not in auto_exit_reasons:
                continue
            msg = format_open_book_closed("ADVISOR", closed_row)
            ev = OpenBookEvent(
                source="ADVISOR",
                event_type="CLOSED",
                symbol=str(closed_row["symbol"]),
                direction="SHORT" if str(closed_row["direction"]).upper() == "SHORT" else "LONG",
                state_key=pid,
                message_text=msg,
                account_key="advisor",
            )
            self._deliver_and_commit(ev, payload=None, closed_id=pid, is_primary=False, now_utc=now)
            emitted.append(ev)
            emitted_closed_pids.add(pid)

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
                    account_key="advisor",
                )
                self._deliver_and_commit(ev, payload=cur_pos, closed_id=None, is_primary=False, now_utc=now)
                emitted.append(ev)
            elif int(cur_pos.get("legs_filled", 1)) > int(old_pos.get("legs_filled", 1)):
                ev = OpenBookEvent(
                    source="ADVISOR",
                    event_type="LEG_ADDED",
                    symbol=str(cur_pos["symbol"]),
                    direction=direction,
                    state_key=pid,
                    message_text=format_open_book_leg_added("ADVISOR", cur_pos),
                    account_key="advisor",
                )
                self._deliver_and_commit(ev, payload=cur_pos, closed_id=None, is_primary=False, now_utc=now)
                emitted.append(ev)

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
