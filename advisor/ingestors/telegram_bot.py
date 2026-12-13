from __future__ import annotations

import http.client
import inspect
import json
import math
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Protocol

from engine.strategy.profiles import ACTIVE_PAPER_PROFILE

from advisor.analytics import format_stats_card
from advisor.card_formatter import format_manual_card, format_reject_summary
from advisor.config import AdvisorConfig, SIGNAL_TTL_HOURS
from advisor.grader import grade_signal, normalize_symbol
from advisor.ingestors.dropbox_parser import (
    build_intel_signal_text,
    default_http_get_image_bytes,
    default_http_get_text,
    default_youtube_transcript_fetcher,
    extract_urls,
    ingest_dropbox_url,
)
from advisor.ingestors.signal_extractor import (
    MAX_IMAGE_BYTES,
    detect_image_mime,
    extract_signal_from_text_and_image,
    extract_trade_signal,
    parse_pending_sl_reply,
    passes_signal_prefilter,
)
from advisor.llm_client import LLMClient, LLMQuotaExceededError
from advisor.market_context import MarketContextProvider
from advisor.models import IntelItem, ManualExecutionCard, ParsedSignal, SymbolMarketSnapshot
from advisor.open_book_watcher import DIVIDER, format_open_book_opened
from advisor.storage import ADVISOR_SIDE_FRICTION, AdvisorDB, PENDING_GRADE_TTL_MINUTES, ReadOnlyCoreReader


_SAFE_USER_MESSAGE_PREFIXES = (
    "INTEL SAVED",
    "PASS | MANUAL EXECUTION CARD",
    "✅ PASS · MANUAL EXECUTION CARD",
    "REJECT |",
    "NEEDS STOP-LOSS |",
    "PRE-NYC SESSION BRIEF",
    "📊 PRE-NYC BRIEF",
    "📊 ON-DEMAND REPORT",
    "STATUS |",
    "OPEN BOOK |",
    "🟢 OPENED ·",
    "🟢 LEG ADDED ·",
    "🔴 CLOSED ·",
    "⚠️ PAPER DAEMON STALE",
    "✅ PAPER DAEMON RECOVERED",
    "📘 OPEN POSITIONS",
    "📊 ADVISOR STATS",
)
_SILENCED_DIAGNOSTIC_HEADER_RE = re.compile(
    r"^(?:\[[^\]]+\]\s*)?(?:CORE SCAN\s*\|\s*STALE BAR SKIPPED|[A-Z0-9]{2,20}\s*\|\s*(?:STALE_BAR_MISSED_CLOSE|ADVERSE_QUOTE_DRIFT_SKIP)\b)",
    re.IGNORECASE,
)


def is_silenced_diagnostic_message(text: str) -> bool:
    clean = str(text or "").strip()
    if not clean:
        return False
    if clean.upper().startswith(_SAFE_USER_MESSAGE_PREFIXES):
        return False
    first_line = clean.splitlines()[0].strip()
    return bool(_SILENCED_DIAGNOSTIC_HEADER_RE.match(first_line))


def _fmt_needs_sl_price(px: float) -> str:
    if px >= 10:
        return f"{px:,.2f}"
    return f"{px:,.4f}"


def _format_needs_sl_prompt(
    symbol: str,
    direction: str,
    ref_entry: float,
    take_profit: float | None,
) -> str:
    tp_txt = (
        f"${_fmt_needs_sl_price(take_profit)}"
        if (take_profit is not None and math.isfinite(take_profit) and take_profit > 0.0)
        else "none"
    )
    return (
        f"NEEDS STOP-LOSS | {symbol} {direction} @ ${_fmt_needs_sl_price(ref_entry)} (TP: {tp_txt})\n"
        f"Reply with SL: <price> (optional TP: <price>) within {PENDING_GRADE_TTL_MINUTES}m "
        "to grade & auto-open, or ignore to keep as Intel only."
    )


def _compute_ref_entry(parsed: ParsedSignal, market: SymbolMarketSnapshot | None) -> float | None:
    if (
        parsed.entry_low is not None
        and parsed.entry_high is not None
        and parsed.entry_low > 0
        and parsed.entry_high > 0
    ):
        return (float(parsed.entry_low) + float(parsed.entry_high)) / 2.0
    if parsed.entry_low is not None and parsed.entry_low > 0:
        return float(parsed.entry_low)
    if parsed.entry_high is not None and parsed.entry_high > 0:
        return float(parsed.entry_high)
    if market is not None and market.live_price > 0:
        return float(market.live_price)
    return None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects on Telegram file downloads so Bot tokens/fetches stay pinned."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise ValueError(f"Redirects are not allowed for Telegram file downloads (HTTP {code})")


class BotNotifier(Protocol):
    def send_message(self, chat_id: str, text: str) -> str | None: ...


def build_approve_keyboard(card_id: str) -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": "✅ Approve", "callback_data": f"appr:{card_id}"}]]}


def build_position_keyboard(position_id: str, legs_filled: int) -> dict[str, Any]:
    row: list[dict[str, str]] = []
    if int(legs_filled) < 3:
        next_leg = int(legs_filled) + 1
        row.append({"text": f"➕ Leg {next_leg}", "callback_data": f"leg:{position_id}:{next_leg}"})
    row.append({"text": "🔴 Close @ Mark", "callback_data": f"cls:{position_id}"})
    return {"inline_keyboard": [row]}


def send_with_optional_markup(
    sender: Any,
    method_name: str,
    chat_id: str,
    text: str,
    reply_markup: dict[str, Any] | None = None,
) -> str | None:
    fn = getattr(sender, method_name)
    if reply_markup is not None:
        try:
            sig = inspect.signature(fn)
            if "reply_markup" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                return fn(chat_id, text, reply_markup=reply_markup)
        except (TypeError, ValueError):
            pass
    return fn(chat_id, text)


def split_telegram_text(text: str, max_len: int = 3900) -> list[str]:
    if max_len < 1:
        raise ValueError("max_len must be >= 1")
    if len(text) <= max_len:
        return [text]
    chunks: list[str] = []
    remaining = text.lstrip()
    while len(remaining) > max_len:
        split_idx = remaining.rfind("\n\n", 0, max_len)
        if split_idx <= 0:
            split_idx = remaining.rfind("\n", 0, max_len)
        if split_idx <= 0:
            split_idx = max_len
        chunk = remaining[:split_idx].rstrip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_idx:].lstrip("\n").lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks or [text[:max_len]]


class TelegramBotClient:
    """Stdlib Telegram Bot API client (long-polling + rate-spaced sendMessage)."""

    def __init__(self, bot_token: str, *, min_send_interval_sec: float = 1.0) -> None:
        self.bot_token = bot_token.strip()
        self.min_send_interval_sec = min_send_interval_sec
        self._last_send_ts = 0.0
        self._send_lock = threading.Lock()

    def _redact(self, text: str) -> str:
        if self.bot_token and self.bot_token in text:
            return text.replace(self.bot_token, "<REDACTED>")
        return text

    def _api_call(self, method: str, payload: dict[str, Any], *, timeout: int = 35) -> Any:
        if not self.bot_token:
            raise RuntimeError("ADVISOR_BOT_TOKEN is not configured")
        url = f"https://api.telegram.org/bot{self.bot_token}/{method}"
        body = json.dumps(payload).encode("utf-8")
        for attempt in range(3):
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    parsed = json.loads(resp.read().decode("utf-8"))
                if not parsed.get("ok"):
                    raise RuntimeError(self._redact(f"Telegram Bot API error: {parsed}"))
                return parsed.get("result")
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and attempt < 2:
                    retry_after = 2.0
                    try:
                        err_body = json.loads(exc.read().decode("utf-8"))
                        retry_after = float(((err_body.get("parameters") or {}).get("retry_after")) or 2.0)
                    except Exception:
                        pass
                    time.sleep(min(retry_after, 15.0))
                    continue
                raise RuntimeError(
                    self._redact(f"Telegram Bot API {method} HTTP {exc.code}: {exc.reason}")
                ) from None
            except urllib.error.URLError as exc:
                raise RuntimeError(
                    self._redact(f"Telegram Bot API {method} network error: {exc.reason}")
                ) from None
        raise RuntimeError(f"Telegram Bot API {method} failed")

    def get_updates(self, *, offset: int | None = None, timeout_sec: int = 30) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {
            "timeout": timeout_sec,
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is not None:
            payload["offset"] = offset
        res = self._api_call("getUpdates", payload, timeout=timeout_sec + 10)
        return list(res or [])

    def download_file_bytes(
        self,
        file_id: str,
        *,
        max_bytes: int = MAX_IMAGE_BYTES,
        timeout: int = 10,
    ) -> tuple[bytes, str]:
        """Fetch an attached Telegram file safely via getFile with strict size & magic-byte guards."""
        clean_id = str(file_id or "").strip()
        if not clean_id:
            raise ValueError("Missing Telegram file_id")
        meta = self._api_call("getFile", {"file_id": clean_id}, timeout=timeout)
        if not isinstance(meta, dict):
            raise ValueError("Invalid getFile response payload")
        declared_size = meta.get("file_size")
        if isinstance(declared_size, int) and declared_size > max_bytes:
            raise ValueError(f"Telegram file exceeds {max_bytes} bytes")
        file_path = str(meta.get("file_path") or "").strip()
        if (
            not file_path
            or file_path.startswith("/")
            or ".." in file_path.split("/")
            or not re.fullmatch(r"[A-Za-z0-9._/\-]+", file_path)
        ):
            raise ValueError("Invalid Telegram file_path")
        url = f"https://api.telegram.org/file/bot{self.bot_token}/{file_path}"
        req = urllib.request.Request(url, method="GET")
        opener = urllib.request.build_opener(_NoRedirectHandler())
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read(max_bytes + 1)
        except ValueError:
            raise
        except (
            urllib.error.HTTPError,
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            OSError,
        ) as exc:
            raise RuntimeError(self._redact(f"Telegram file download failed: {exc}")) from None
        if len(raw) > max_bytes:
            raise ValueError(f"Telegram file exceeds {max_bytes} bytes")
        mime = detect_image_mime(raw)
        if not mime:
            raise ValueError("Telegram file is not a valid supported image")
        return raw, mime

    def send_message(
        self,
        chat_id: str,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> str | None:
        if is_silenced_diagnostic_message(text):
            first_line = str(text or "").splitlines()[0][:120] if text else ""
            print(f"[advisor.bot] silenced diagnostic DM: {first_line}", flush=True)
            return None
        last_msg_id: str | None = None
        chunks = split_telegram_text(text)
        with self._send_lock:
            for idx, chunk in enumerate(chunks):
                elapsed = time.monotonic() - self._last_send_ts
                if elapsed < self.min_send_interval_sec:
                    time.sleep(self.min_send_interval_sec - elapsed)
                payload: dict[str, Any] = {
                    "chat_id": str(chat_id),
                    "text": chunk,
                    "disable_web_page_preview": True,
                }
                if reply_markup is not None and idx == len(chunks) - 1:
                    payload["reply_markup"] = reply_markup
                res = self._api_call("sendMessage", payload, timeout=15)
                self._last_send_ts = time.monotonic()
                if isinstance(res, dict) and res.get("message_id") is not None:
                    last_msg_id = str(res["message_id"])
        return last_msg_id

    def dispatch_dm(
        self,
        chat_id: str,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> str | None:
        return self.send_message(chat_id, text, reply_markup=reply_markup)

    def answer_callback_query(
        self,
        callback_query_id: str,
        *,
        text: str | None = None,
        show_alert: bool = False,
    ) -> None:
        payload: dict[str, Any] = {
            "callback_query_id": str(callback_query_id),
            "show_alert": bool(show_alert),
        }
        if text:
            payload["text"] = str(text)[:200]
        try:
            self._api_call("answerCallbackQuery", payload, timeout=10)
        except Exception as exc:
            print(f"[advisor.bot] answerCallbackQuery error: {exc}", flush=True)

    def edit_message_reply_markup(
        self,
        chat_id: str,
        message_id: str | int,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "chat_id": str(chat_id),
            "message_id": int(message_id) if str(message_id).isdigit() else message_id,
            "reply_markup": reply_markup if reply_markup is not None else {"inline_keyboard": []},
        }
        try:
            self._api_call("editMessageReplyMarkup", payload, timeout=10)
        except Exception as exc:
            print(f"[advisor.bot] editMessageReplyMarkup error: {exc}", flush=True)


class DropBoxBotService:
    """Single-owner private @BotFather Drop-Box & /grade handler."""

    def __init__(
        self,
        *,
        config: AdvisorConfig,
        db: AdvisorDB,
        bot_client: BotNotifier,
        core_reader: ReadOnlyCoreReader,
        market_provider: MarketContextProvider,
        llm_client: LLMClient | None = None,
        http_get_text: Callable[[str], str] = default_http_get_text,
        http_get_bytes: Callable[[str], tuple[bytes, str]] = default_http_get_image_bytes,
        transcript_fetcher: Callable[[str], str] = default_youtube_transcript_fetcher,
        brief_runner: Callable[..., str] | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.bot_client = bot_client
        self.core_reader = core_reader
        self.market_provider = market_provider
        self.llm_client = llm_client
        self.http_get_text = http_get_text
        self.http_get_bytes = http_get_bytes
        self.transcript_fetcher = transcript_fetcher
        self.brief_runner = brief_runner

    def _is_authorized(self, msg: dict[str, Any]) -> bool:
        allowed = self.config.allowed_user_id.strip()
        if not allowed:
            return False
        from_id = str((msg.get("from") or {}).get("id", "")).strip()
        chat_id = str((msg.get("chat") or {}).get("id", "")).strip()
        return from_id == allowed and chat_id == allowed

    def _compute_advisor_free_margin(self, now: datetime) -> float:
        core_snap = self._load_primary_core_snapshot(now)
        core_used_margin = sum(float(p.margin_allocated_usdt) for p in core_snap.open_positions)
        adv_used_margin = sum(
            float(p.get("margin_allocated_usdt", 0.0) or 0.0)
            for p in self.db.list_open_paper_positions()
        )
        return max(
            0.0,
            float(core_snap.equity_usdt)
            + float(self.db.sum_advisor_realized_pnl())
            - core_used_margin
            - adv_used_margin,
        )

    def _resolve_fail_closed_mark(self, symbol: str) -> float | None:
        if not hasattr(self.market_provider, "get_live_mark_price"):
            return None
        raw = self.market_provider.get_live_mark_price(symbol)
        if raw is None or isinstance(raw, bool):
            return None
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return None
        return val if math.isfinite(val) and val > 0.0 else None

    def _notify_advisor_opened_position(
        self,
        *,
        position: dict[str, Any],
        chat_id: str,
        now: datetime,
    ) -> None:
        try:
            free_margin = self._compute_advisor_free_margin(now)
            kb = build_position_keyboard(
                str(position["position_id"]),
                int(position.get("legs_filled", 1) or 1),
            )
            send_with_optional_markup(
                self.bot_client,
                "send_message",
                chat_id,
                format_open_book_opened(
                    "ADVISOR",
                    position,
                    available_margin_usdt=free_margin,
                ),
                reply_markup=kb,
            )
            self.db.record_notified_advisor_open(position, now_utc=now)
        except Exception as exc:
            print(f"[advisor.bot] open-book notify error (watcher will retry): {exc}", flush=True)

    def _auto_book_and_notify(
        self,
        *,
        card: ManualExecutionCard,
        live_price: float | None,
        chat_id: str,
        now: datetime,
    ) -> None:
        resolved_live: float | None = live_price
        if hasattr(self.market_provider, "get_live_mark_price"):
            resolved_live = self.market_provider.get_live_mark_price(card.symbol)
        if resolved_live is None or isinstance(resolved_live, bool):
            self.bot_client.send_message(
                chat_id,
                f"AUTO-BOOK SKIPPED | {card.symbol} ({card.card_id}): Live mark price unavailable",
            )
            return
        try:
            fill_price = float(resolved_live)
        except (TypeError, ValueError):
            fill_price = 0.0
        if not math.isfinite(fill_price) or fill_price <= 0.0:
            self.bot_client.send_message(
                chat_id,
                f"AUTO-BOOK SKIPPED | {card.symbol} ({card.card_id}): Live mark price unavailable",
            )
            return
        try:
            position = self.db.approve_card_to_paper(
                card.card_id,
                fill_price=fill_price,
                opened_at_utc=now,
            )
        except ValueError as exc:
            self.bot_client.send_message(
                chat_id,
                f"AUTO-BOOK SKIPPED | {card.symbol} ({card.card_id}): {exc}",
            )
            return

        self._notify_advisor_opened_position(position=position, chat_id=chat_id, now=now)

    def _dispatch_graded_outcome(
        self,
        *,
        rendered_text: str,
        card: ManualExecutionCard | None,
        live_price: float | None,
        chat_id: str,
        now: datetime,
    ) -> None:
        dm_msg_id = self.bot_client.send_message(chat_id, rendered_text)
        if card is not None:
            self.db.mark_card_delivered(card.card_id, dm_msg_id, now)
            self._auto_book_and_notify(
                card=card,
                live_price=live_price,
                chat_id=chat_id,
                now=now,
            )

    def _load_primary_core_snapshot(self, now: datetime):
        fn = self.core_reader.load_snapshot
        if "account_key" in inspect.signature(fn).parameters:
            return fn(account_key=ACTIVE_PAPER_PROFILE, now_utc=now)
        return fn()

    def _invoke_brief_runner(
        self, filter_token: str | None = None, *, on_demand: bool = False
    ) -> str:
        assert self.brief_runner is not None
        sig = inspect.signature(self.brief_runner)
        params = list(sig.parameters.values())
        kwargs: dict[str, Any] = {}
        if "persist" in sig.parameters:
            kwargs["persist"] = False
        if "on_demand" in sig.parameters:
            kwargs["on_demand"] = on_demand
        positional = [
            p for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            and p.name not in ("persist", "on_demand")
        ]
        if positional:
            return self.brief_runner(filter_token, **kwargs)
        return self.brief_runner(**kwargs)

    def _grade_and_format(
        self,
        raw_text: str,
        msg_id: str,
        chat_id: str,
        now: datetime,
        *,
        prefer_deterministic: bool = False,
    ) -> tuple[str, ManualExecutionCard | None, float | None]:
        parsed = extract_trade_signal(
            raw_text,
            llm_client=self.llm_client,
            prefer_deterministic=prefer_deterministic,
        )
        return self._grade_parsed_and_format(parsed, raw_text, msg_id, chat_id, now)

    def _register_pending_needs_sl(
        self,
        *,
        parsed: ParsedSignal,
        symbol: str,
        direction: str,
        ref_entry: float,
        signal_id: int,
        raw_text: str,
        source_label: str,
        msg_id: str,
        chat_id: str,
        now: datetime,
        existing_intel_id: int | None = None,
    ) -> tuple[int, str]:
        if existing_intel_id is not None:
            intel_id = existing_intel_id
        else:
            levels: list[str] = [f"EP {_fmt_needs_sl_price(ref_entry)}"]
            if parsed.take_profit is not None and parsed.take_profit > 0:
                levels.append(f"TP {_fmt_needs_sl_price(float(parsed.take_profit))}")
            intel_id, _ = self.db.record_intel_item(
                source_type="NOTE",
                source_chat_id=chat_id,
                source_message_id=f"{msg_id}:needs_sl",
                source_url=f"tg://dropbox/{chat_id}/{msg_id}",
                ticker=symbol,
                bias="BULLISH" if direction == "LONG" else "BEARISH",
                key_levels=tuple(levels),
                timeframe="4H",
                summary=f"{symbol} {direction} @ ${_fmt_needs_sl_price(ref_entry)} (awaiting SL)"[:240],
                parser_backend="needs_sl_pending",
                raw_excerpt=(raw_text or f"{symbol} {direction}")[:1500],
                created_at_utc=now,
                expires_at_utc=now + timedelta(hours=SIGNAL_TTL_HOURS),
            )
        self.db.set_pending_grade(
            chat_id,
            {
                "intel_id": intel_id,
                "signal_id": signal_id,
                "symbol": symbol,
                "raw_ticker": parsed.raw_ticker or symbol,
                "direction": direction,
                "entry_low": parsed.entry_low,
                "entry_high": parsed.entry_high,
                "ref_entry": ref_entry,
                "take_profit": parsed.take_profit,
                "leverage": parsed.leverage,
                "confidence": parsed.confidence,
                "notes": parsed.notes,
                "dca_levels": list(parsed.dca_levels),
                "source_label": source_label,
                "raw_text": raw_text[:2000],
            },
            now_utc=now,
            ttl_minutes=PENDING_GRADE_TTL_MINUTES,
        )
        return intel_id, _format_needs_sl_prompt(symbol, direction, ref_entry, parsed.take_profit)

    def _grade_parsed_and_format(
        self,
        parsed: ParsedSignal,
        raw_text: str,
        msg_id: str,
        chat_id: str,
        now: datetime,
        *,
        source_label_override: str | None = None,
    ) -> tuple[str, ManualExecutionCard | None, float | None]:
        norm_sym = normalize_symbol(parsed.symbol or parsed.raw_ticker)
        market = None
        if norm_sym and parsed.is_trade_signal:
            try:
                market = self.market_provider.get_symbol_context(norm_sym, now_utc=now)
            except Exception:
                market = None

        core_state = self._load_primary_core_snapshot(now)
        advisor_open = self.db.list_open_paper_positions()
        macro_eval = self.market_provider.get_macro_evaluation(
            now_utc=now, sentinel_override=core_state.macro_sentinel_override
        )
        source_label = source_label_override or f"Drop-Box ({msg_id})"
        evaluation = grade_signal(
            parsed,
            market=market,
            core_state=core_state,
            macro_eval=macro_eval,
            source_label=source_label,
            now_utc=now,
            advisor_open_positions=advisor_open,
        )
        sig_id, _ = self.db.record_signal(
            source_type="DROPBOX",
            source_chat_id=chat_id,
            source_chat_name="Drop-Box",
            source_message_id=msg_id,
            raw_text=raw_text,
            parsed_signal=parsed,
            grade=evaluation.grade,
            reject_reasons=evaluation.reject_reasons,
            market_snapshot=evaluation.market_snapshot,
            created_at_utc=now,
            expires_at_utc=now + timedelta(hours=SIGNAL_TTL_HOURS),
        )
        live_px = market.live_price if market is not None else None
        if evaluation.grade == "PASS" and evaluation.card is not None:
            rendered = format_manual_card(evaluation.card)
            self.db.record_manual_card(evaluation.card, sig_id, rendered)
            return rendered, evaluation.card, live_px
        if (
            evaluation.grade == "NEEDS_SL"
            and evaluation.symbol
            and evaluation.direction in ("LONG", "SHORT")
        ):
            ref_entry = _compute_ref_entry(parsed, market)
            if ref_entry is not None and ref_entry > 0:
                iid, prompt = self._register_pending_needs_sl(
                    parsed=parsed,
                    symbol=evaluation.symbol,
                    direction=evaluation.direction,
                    ref_entry=ref_entry,
                    signal_id=sig_id,
                    raw_text=raw_text,
                    source_label=source_label,
                    msg_id=msg_id,
                    chat_id=chat_id,
                    now=now,
                )
                return f"INTEL SAVED #{iid} [NOTE/needs_sl]\n{prompt}", None, live_px
        return format_reject_summary(evaluation), None, live_px

    def _auto_grade_intel_item(
        self,
        item: IntelItem,
        *,
        sig_msg_id: str,
        chat_id: str,
        now: datetime,
        intel_id: int | None = None,
    ) -> tuple[str | None, ManualExecutionCard | None, float | None, str | None]:
        """Extract and grade an actionable trade setup from a distilled Drop-Box IntelItem."""
        candidate_text = build_intel_signal_text(item)
        try:
            parsed = extract_trade_signal(
                candidate_text,
                llm_client=self.llm_client,
                allow_deterministic_fallback=(self.llm_client is None),
                reraise_quota_error=True,
            )
        except LLMQuotaExceededError:
            return None, None, None, "Note: Auto-grade skipped (daily LLM cap reached)."

        if not parsed.is_trade_signal or parsed.confidence < 0.65:
            return None, None, None, None

        norm_sym = normalize_symbol(parsed.symbol or parsed.raw_ticker)
        market = None
        if norm_sym:
            try:
                market = self.market_provider.get_symbol_context(norm_sym, now_utc=now)
            except Exception:
                market = None

        core_state = self._load_primary_core_snapshot(now)
        advisor_open = self.db.list_open_paper_positions()
        macro_eval = self.market_provider.get_macro_evaluation(
            now_utc=now, sentinel_override=core_state.macro_sentinel_override
        )
        source_label = f"Drop-Box {item.source_type} ({item.source_url})"
        evaluation = grade_signal(
            parsed,
            market=market,
            core_state=core_state,
            macro_eval=macro_eval,
            source_label=source_label,
            now_utc=now,
            advisor_open_positions=advisor_open,
        )
        if evaluation.grade == "IGNORED":
            return None, None, None, None

        sig_id, _ = self.db.record_signal(
            source_type="DROPBOX",
            source_chat_id=chat_id,
            source_chat_name=f"Drop-Box {item.source_type}",
            source_message_id=sig_msg_id,
            raw_text=candidate_text[:2000],
            parsed_signal=parsed,
            grade=evaluation.grade,
            reject_reasons=evaluation.reject_reasons,
            market_snapshot=evaluation.market_snapshot,
            created_at_utc=now,
            expires_at_utc=now + timedelta(hours=SIGNAL_TTL_HOURS),
        )
        live_px = market.live_price if market is not None else None
        if evaluation.grade == "PASS" and evaluation.card is not None:
            rendered = format_manual_card(evaluation.card)
            self.db.record_manual_card(evaluation.card, sig_id, rendered)
            return rendered, evaluation.card, live_px, None
        if (
            evaluation.grade == "NEEDS_SL"
            and evaluation.symbol
            and evaluation.direction in ("LONG", "SHORT")
        ):
            ref_entry = _compute_ref_entry(parsed, market)
            if ref_entry is not None and ref_entry > 0:
                _, prompt = self._register_pending_needs_sl(
                    parsed=parsed,
                    symbol=evaluation.symbol,
                    direction=evaluation.direction,
                    ref_entry=ref_entry,
                    signal_id=sig_id,
                    raw_text=candidate_text[:2000],
                    source_label=source_label,
                    msg_id=sig_msg_id,
                    chat_id=chat_id,
                    now=now,
                    existing_intel_id=intel_id,
                )
                return prompt, None, live_px, None
        return format_reject_summary(evaluation), None, live_px, None

    def _answer_cb(
        self, cb_id: str, text: str | None = None, *, show_alert: bool = False
    ) -> None:
        fn = getattr(self.bot_client, "answer_callback_query", None)
        if callable(fn):
            fn(cb_id, text=text, show_alert=show_alert)

    def _clear_or_update_cb_markup(
        self,
        chat_id: str,
        message_id: Any,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        if message_id is None:
            return
        fn = getattr(self.bot_client, "edit_message_reply_markup", None)
        if callable(fn):
            fn(
                chat_id,
                message_id,
                reply_markup=reply_markup if reply_markup is not None else {"inline_keyboard": []},
            )

    def _handle_callback_query(self, cb: dict[str, Any], now: datetime) -> None:
        cb_id = str(cb.get("id") or "").strip()
        if not cb_id:
            return
        allowed = self.config.allowed_user_id.strip()
        from_id = str((cb.get("from") or {}).get("id", "")).strip()
        msg = cb.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id", "")).strip()
        message_id = msg.get("message_id")
        if not allowed or from_id != allowed or chat_id != allowed:
            self._answer_cb(cb_id, "Unauthorized", show_alert=True)
            return

        data = str(cb.get("data") or "").strip()
        parts = data.split(":")
        action = parts[0] if parts else ""

        if action == "appr" and len(parts) == 2:
            card_id = parts[1].strip()
            card_row = self.db.get_manual_card(card_id)
            if card_row is None:
                self._clear_or_update_cb_markup(chat_id, message_id)
                self._answer_cb(cb_id, "Card not found", show_alert=True)
                return
            sym = str(card_row["symbol"]).upper()
            mark = self._resolve_fail_closed_mark(sym)
            if mark is None:
                self._answer_cb(cb_id, f"Live mark price unavailable for {sym}", show_alert=True)
                return
            try:
                position = self.db.approve_card_to_paper(
                    card_id, fill_price=mark, opened_at_utc=now
                )
            except (ValueError, KeyError) as exc:
                self._clear_or_update_cb_markup(chat_id, message_id)
                self._answer_cb(cb_id, str(exc)[:180], show_alert=True)
                return
            self._clear_or_update_cb_markup(chat_id, message_id)
            self._notify_advisor_opened_position(position=position, chat_id=chat_id, now=now)
            self._answer_cb(cb_id, f"Opened {sym} @ ${_fmt_needs_sl_price(mark)}")
            return

        if action == "leg" and len(parts) == 3:
            pid = parts[1].strip()
            try:
                expected_leg = int(parts[2])
            except ValueError:
                self._answer_cb(cb_id, "Invalid leg target", show_alert=True)
                return
            pos = self.db.get_paper_position(pid)
            if pos is None or pos.get("status") != "OPEN":
                self._clear_or_update_cb_markup(chat_id, message_id)
                self._answer_cb(cb_id, "Position already closed", show_alert=True)
                return
            sym = str(pos["symbol"]).upper()
            mark = self._resolve_fail_closed_mark(sym)
            if mark is None:
                self._answer_cb(cb_id, f"Live mark price unavailable for {sym}", show_alert=True)
                return
            try:
                updated = self.db.add_pyramid_leg(
                    pid, fill_price=mark, expected_leg=expected_leg
                )
            except (ValueError, KeyError) as exc:
                latest = self.db.get_paper_position(pid)
                if latest and latest.get("status") == "OPEN":
                    self._clear_or_update_cb_markup(
                        chat_id, message_id, build_position_keyboard(pid, int(latest["legs_filled"]))
                    )
                else:
                    self._clear_or_update_cb_markup(chat_id, message_id)
                self._answer_cb(cb_id, str(exc)[:180], show_alert=True)
                return
            self._clear_or_update_cb_markup(
                chat_id, message_id, build_position_keyboard(pid, int(updated["legs_filled"]))
            )
            self._answer_cb(cb_id, f"Leg {updated['legs_filled']}/3 filled @ ${_fmt_needs_sl_price(mark)}")
            return

        if action == "cls" and len(parts) == 2:
            pid = parts[1].strip()
            pos = self.db.get_paper_position(pid)
            if pos is None or pos.get("status") != "OPEN":
                self._clear_or_update_cb_markup(chat_id, message_id)
                self._answer_cb(cb_id, "Position already closed", show_alert=True)
                return
            sym = str(pos["symbol"]).upper()
            mark = self._resolve_fail_closed_mark(sym)
            if mark is None:
                self._answer_cb(cb_id, f"Live mark price unavailable for {sym}", show_alert=True)
                return
            try:
                closed = self.db.close_paper_position(
                    pid,
                    exit_price=mark,
                    status="CLOSED_MANUAL",
                    exit_reason="MANUAL_TG",
                    closed_at_utc=now,
                )
            except (ValueError, KeyError) as exc:
                self._clear_or_update_cb_markup(chat_id, message_id)
                self._answer_cb(cb_id, str(exc)[:180], show_alert=True)
                return
            self._clear_or_update_cb_markup(chat_id, message_id)
            pnl = float(closed.get("realized_pnl_usdt") or 0.0)
            sign = "+" if pnl >= 0 else "-"
            self._answer_cb(cb_id, f"Closed {sym} @ ${_fmt_needs_sl_price(mark)} ({sign}${abs(pnl):,.2f})")
            return

        self._answer_cb(cb_id, "Unsupported action", show_alert=True)

    def _send_positions_cockpit(self, chat_id: str, now: datetime) -> None:
        core_snap = self._load_primary_core_snapshot(now)
        adv_open = self.db.list_open_paper_positions()
        free_margin = self._compute_advisor_free_margin(now)
        header = [
            "📘 OPEN POSITIONS · LIVE DESK",
            f"Shared Pool Free Margin: ${free_margin:,.2f}",
            "",
            DIVIDER,
            f"CORE ({core_snap.strategy_version})",
            DIVIDER,
        ]
        if not core_snap.open_positions:
            header.append("• Flat (0 open Core positions)")
        else:
            for cp in core_snap.open_positions:
                upnl_s = (
                    f"{'+' if cp.unrealized_pnl_usdt >= 0 else '-'}${abs(cp.unrealized_pnl_usdt):,.2f}"
                    if cp.unrealized_pnl_usdt is not None
                    else "n/a"
                )
                header.append(
                    f"• {cp.symbol} {cp.direction} · {int(round(cp.leverage))}x ({cp.legs_filled}/3) · "
                    f"Entry ${cp.entry:,.2f} · Trail ${cp.trail_stop:,.2f} · uPnL {upnl_s}"
                )
        if not adv_open:
            header.extend(["", DIVIDER, "ADVISOR SIDECAR", DIVIDER, "• Flat (0 open Advisor positions)"])
            self.bot_client.send_message(chat_id, "\n".join(header))
            return

        self.bot_client.send_message(chat_id, "\n".join(header))
        for pos in adv_open:
            sym = str(pos["symbol"]).upper()
            mark = self._resolve_fail_closed_mark(sym)
            entry = float(pos["entry_price"])
            qty = float(pos["qty"])
            fees = float(pos["fees_paid_usdt"])
            funding = float(pos.get("funding_paid_usdt", 0.0) or 0.0)
            stop = float(pos["trail_stop"])
            if mark is not None:
                gross = (mark - entry) * qty if pos["direction"] == "LONG" else (entry - mark) * qty
                upnl = gross - fees - (mark * qty * ADVISOR_SIDE_FRICTION) - funding
                upnl_s = f"{'+' if upnl >= 0 else '-'}${abs(upnl):,.2f}"
                mark_s = f"${_fmt_needs_sl_price(mark)}"
            else:
                upnl_s = "n/a"
                mark_s = "unavailable"
            card_lines = [
                f"🟢 [ADVISOR] {sym} · {pos['direction']} · {int(round(float(pos['leverage'])))}x (Leg {pos['legs_filled']}/3)",
                DIVIDER,
                f"• Entry: ${_fmt_needs_sl_price(entry)} · Mark: {mark_s}",
                f"• Stop / Trail: ${_fmt_needs_sl_price(stop)} · uPnL: {upnl_s}",
                f"• Size: ${float(pos['notional_usdt']):,.2f} · Margin: ${float(pos['margin_allocated_usdt']):,.2f}",
            ]
            kb = build_position_keyboard(str(pos["position_id"]), int(pos["legs_filled"]))
            send_with_optional_markup(
                self.bot_client,
                "send_message",
                chat_id,
                "\n".join(card_lines),
                reply_markup=kb,
            )

    def handle_update(self, update: dict[str, Any], *, now_utc: datetime | None = None) -> None:
        now = (now_utc or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
        update_id = update.get("update_id")
        if update_id is not None:
            self.db.set_kv("bot_last_update_id", int(update_id), now)

        cb = update.get("callback_query")
        if isinstance(cb, dict):
            self._handle_callback_query(cb, now)
            return

        msg = update.get("message") or {}
        if not msg or not self._is_authorized(msg):
            return

        chat_id = str((msg.get("chat") or {}).get("id", ""))
        msg_id = str(msg.get("message_id", f"upd-{update_id}"))
        text = str(msg.get("text") or msg.get("caption") or "").strip()
        raw_photos = msg.get("photo")
        photos = raw_photos if isinstance(raw_photos, list) and len(raw_photos) > 0 else None
        if not text and not photos:
            return

        if text.startswith("/start") or text.startswith("/help"):
            self.bot_client.send_message(
                chat_id,
                "Advisor Drop-Box (Read-Only Core + Multi-Playbook)\n"
                "- Send any X/Twitter or YouTube URL to distill into active intel\n"
                "- /grade <signal text> -> grade setup against Core H1 ($10k) Shared Pool\n"
                "- /positions (or /book) -> open Core & Advisor positions with inline controls\n"
                "- /addleg <SYMBOL> | /close <SYMBOL> -> manage open Advisor position @ live mark\n"
                "- /stats -> Advisor PnL, top Telegram sources & gate counterfactuals\n"
                "- /status -> RO primary core desk & macro calendar status\n"
                "- /brief or report [h1|500|s2] -> multi-playbook session brief",
            )
            return

        if text.startswith("/status"):
            snap = self._load_primary_core_snapshot(now)
            active_intel = self.db.list_active_intel(now)
            latest_brief = self.db.get_latest_brief()
            brief_status = (
                f"{latest_brief['brief_date_ict']} ({latest_brief['status']})"
                if latest_brief
                else "none"
            )
            cal_warn = ""
            if hasattr(self.market_provider, "calendar_coverage_days"):
                days_left, max_date = self.market_provider.calendar_coverage_days(now)
                if days_left is None:
                    cal_warn = "\n⚠️ Macro calendar missing/empty; refresh config/macro_calendar.json"
                elif days_left < 14.0:
                    day_lbl = "EXPIRED" if days_left < 0.0 else f"in {int(days_left)}d"
                    cal_warn = f"\n⚠️ Macro calendar coverage {day_lbl} ({max_date}); refresh config/macro_calendar.json"
            self.bot_client.send_message(
                chat_id,
                f"STATUS | {snap.strategy_version} ({snap.source})\n"
                f"Equity: ${snap.equity_usdt:,.2f} | Open: {len(snap.open_positions)} | CB Locked: {snap.cb_locked}\n"
                f"Active Intel: {len(active_intel)} | Latest Brief: {brief_status}{cal_warn}",
            )
            return

        lower_text = text.lower()
        if lower_text in ("/positions", "/book") or lower_text.startswith(("/positions ", "/book ")):
            self._send_positions_cockpit(chat_id, now)
            return

        if lower_text == "/stats" or lower_text.startswith("/stats "):
            self.bot_client.send_message(chat_id, format_stats_card(self.db))
            return

        if lower_text == "/close" or lower_text.startswith("/close "):
            raw_sym = text[len("/close") :].strip()
            sym = normalize_symbol(raw_sym)
            if not sym:
                self.bot_client.send_message(chat_id, "Usage: /close <SYMBOL>")
                return
            pos = self.db.get_open_paper_position_by_symbol(sym)
            if pos is None:
                self.bot_client.send_message(chat_id, f"No open Advisor paper position for {sym}.")
                return
            mark = self._resolve_fail_closed_mark(sym)
            if mark is None:
                self.bot_client.send_message(
                    chat_id, f"LIVE PRICE UNAVAILABLE | Cannot close {sym} safely."
                )
                return
            try:
                closed = self.db.close_paper_position(
                    str(pos["position_id"]),
                    exit_price=mark,
                    status="CLOSED_MANUAL",
                    exit_reason="MANUAL_TG",
                    closed_at_utc=now,
                )
            except (ValueError, KeyError) as exc:
                self.bot_client.send_message(chat_id, f"CLOSE SKIPPED | {sym}: {exc}")
                return
            pnl = float(closed.get("realized_pnl_usdt") or 0.0)
            r_mult = float(closed.get("realized_r_multiple") or 0.0)
            sign = "+" if pnl >= 0 else "-"
            self.bot_client.send_message(
                chat_id,
                f"✅ CLOSED | {sym} @ ${_fmt_needs_sl_price(mark)} (PnL {sign}${abs(pnl):,.2f} · {r_mult:+.2f}R)",
            )
            return

        if lower_text == "/addleg" or lower_text.startswith("/addleg "):
            raw_sym = text[len("/addleg") :].strip()
            sym = normalize_symbol(raw_sym)
            if not sym:
                self.bot_client.send_message(chat_id, "Usage: /addleg <SYMBOL>")
                return
            pos = self.db.get_open_paper_position_by_symbol(sym)
            if pos is None:
                self.bot_client.send_message(chat_id, f"No open Advisor paper position for {sym}.")
                return
            cur_legs = int(pos.get("legs_filled", 1) or 1)
            if cur_legs >= 3:
                self.bot_client.send_message(chat_id, f"{sym} already has all 3 legs filled.")
                return
            mark = self._resolve_fail_closed_mark(sym)
            if mark is None:
                self.bot_client.send_message(
                    chat_id, f"LIVE PRICE UNAVAILABLE | Cannot add leg on {sym} safely."
                )
                return
            try:
                updated = self.db.add_pyramid_leg(
                    str(pos["position_id"]), fill_price=mark, expected_leg=cur_legs + 1
                )
            except (ValueError, KeyError) as exc:
                self.bot_client.send_message(chat_id, f"ADD LEG SKIPPED | {sym}: {exc}")
                return
            kb = build_position_keyboard(str(updated["position_id"]), int(updated["legs_filled"]))
            send_with_optional_markup(
                self.bot_client,
                "send_message",
                chat_id,
                f"✅ LEG {updated['legs_filled']}/3 ADDED | {sym} @ ${_fmt_needs_sl_price(mark)} (Avg ${_fmt_needs_sl_price(float(updated['entry_price']))})",
                reply_markup=kb,
            )
            return

        if lower_text.startswith("/brief") and self.brief_runner is not None:
            arg = text[len("/brief") :].strip() or None
            self.bot_client.send_message(chat_id, self._invoke_brief_runner(arg))
            return

        if (
            lower_text == "report"
            or lower_text.startswith("report ")
            or lower_text == "/report"
            or lower_text.startswith("/report ")
        ) and self.brief_runner is not None:
            parts = text.split(None, 1)
            arg = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
            self.bot_client.send_message(chat_id, self._invoke_brief_runner(arg, on_demand=True))
            return

        if text.startswith("/grade"):
            body = text[len("/grade") :].strip()
            if not body:
                self.bot_client.send_message(chat_id, "Usage: /grade <signal text>")
                return
            reply, card, live_px = self._grade_and_format(
                body, msg_id, chat_id, now, prefer_deterministic=True
            )
            self._dispatch_graded_outcome(
                rendered_text=reply,
                card=card,
                live_price=live_px,
                chat_id=chat_id,
                now=now,
            )
            return

        if not photos:
            sl_reply = parse_pending_sl_reply(text)
            if sl_reply is not None:
                sl_val, tp_override = sl_reply
                pending, was_expired = self.db.consume_pending_grade(chat_id, now_utc=now)
                if pending is None:
                    if was_expired:
                        self.bot_client.send_message(
                            chat_id,
                            f"Pending setup expired (>{PENDING_GRADE_TTL_MINUTES}m TTL) and remains saved as Intel only. "
                            "Send a new setup or /grade <SYMBOL> <LONG|SHORT> EP: <price> SL: <price>.",
                        )
                    else:
                        self.bot_client.send_message(
                            chat_id,
                            "No active pending setup awaiting SL. Send a setup or /grade <SYMBOL> <LONG|SHORT> EP: <price> SL: <price>.",
                        )
                    return

                merged_tp = tp_override if tp_override is not None else pending.get("take_profit")
                merged_parsed = ParsedSignal(
                    is_trade_signal=True,
                    raw_ticker=pending.get("raw_ticker"),
                    symbol=pending.get("symbol"),
                    direction=pending.get("direction"),
                    entry_low=pending.get("entry_low"),
                    entry_high=pending.get("entry_high"),
                    stop_loss=sl_val,
                    take_profit=merged_tp,
                    leverage=pending.get("leverage"),
                    confidence=float(pending.get("confidence", 0.9)),
                    notes=str(pending.get("notes") or "pending_sl_reply"),
                    dca_levels=tuple(float(x) for x in (pending.get("dca_levels") or ())),
                )
                merged_raw = f"{pending.get('raw_text', '')}\n[Owner SL Reply: {text}]".strip()
                reply, card, live_px = self._grade_parsed_and_format(
                    merged_parsed,
                    merged_raw,
                    msg_id,
                    chat_id,
                    now,
                    source_label_override=str(pending.get("source_label") or f"Drop-Box ({msg_id})"),
                )
                if card is None and "MARKET_DATA_UNAVAILABLE" in reply:
                    self.db.restore_pending_grade(chat_id, pending, now_utc=now)
                self._dispatch_graded_outcome(
                    rendered_text=reply,
                    card=card,
                    live_price=live_px,
                    chat_id=chat_id,
                    now=now,
                )
                return

        urls = extract_urls(text)
        if urls:
            for idx, url in enumerate(urls):
                try:
                    item = ingest_dropbox_url(
                        url,
                        llm_client=self.llm_client,
                        http_get_text=self.http_get_text,
                        http_get_bytes=self.http_get_bytes,
                        transcript_fetcher=self.transcript_fetcher,
                        now_utc=now,
                    )
                    iid, _ = self.db.record_intel_item(
                        source_type=item.source_type,
                        source_chat_id=chat_id,
                        source_message_id=f"{msg_id}:{idx}",
                        source_url=item.source_url,
                        ticker=item.ticker,
                        bias=item.bias,
                        key_levels=item.key_levels,
                        timeframe=item.timeframe,
                        summary=item.summary,
                        parser_backend=item.parser_backend,
                        raw_excerpt=item.raw_excerpt,
                        created_at_utc=item.created_at_utc,
                        expires_at_utc=item.expires_at_utc,
                    )
                    if item.chart_status == "UNPRICED_CHART":
                        followup_text, card, live_px, quota_note = None, None, None, None
                    else:
                        followup_text, card, live_px, quota_note = self._auto_grade_intel_item(
                            item,
                            sig_msg_id=f"{msg_id}:url:{idx}",
                            chat_id=chat_id,
                            now=now,
                            intel_id=iid,
                        )
                    levels = ", ".join(item.key_levels) if item.key_levels else "none"
                    status_tag = f"/{item.chart_status}" if item.chart_status != "NONE" else ""
                    receipt_lines = [
                        f"INTEL SAVED #{iid} [{item.source_type}/{item.parser_backend}{status_tag}]",
                        f"{item.ticker} | {item.bias} | {item.timeframe} | Levels: {levels}",
                        item.summary,
                        f"Expires: {item.expires_at_utc.strftime('%Y-%m-%d %H:%M UTC')}",
                    ]
                    if item.chart_status == "UNPRICED_CHART":
                        receipt_lines.append(
                            "Chart has unlabeled lines (no price axis). "
                            "Reply with /grade <SYMBOL> <LONG|SHORT> EP: <price> SL: <price> TP: <price> to grade."
                        )
                    if quota_note:
                        receipt_lines.append(quota_note)
                    self.bot_client.send_message(chat_id, "\n".join(receipt_lines))
                    if followup_text:
                        self._dispatch_graded_outcome(
                            rendered_text=followup_text,
                            card=card,
                            live_price=live_px,
                            chat_id=chat_id,
                            now=now,
                        )
                except Exception as exc:
                    self.bot_client.send_message(chat_id, f"DROPBOX_ERROR ({url}): {exc}")
            return

        if photos:
            image_bytes: bytes | None = None
            mime_type: str | None = None
            largest = photos[-1] if isinstance(photos[-1], dict) else {}
            file_id = str(largest.get("file_id") or "").strip()
            if file_id and hasattr(self.bot_client, "download_file_bytes"):
                try:
                    image_bytes, mime_type = self.bot_client.download_file_bytes(file_id)  # type: ignore[attr-defined]
                except Exception as exc:
                    print(f"[advisor.bot] photo download degraded ({file_id}): {exc}", flush=True)
                    image_bytes, mime_type = None, None

            try:
                parsed_photo = extract_signal_from_text_and_image(
                    text,
                    image_bytes,
                    mime_type,
                    llm_client=self.llm_client,
                    reraise_quota_error=True,
                )
            except LLMQuotaExceededError as exc:
                self.bot_client.send_message(
                    chat_id,
                    f"Photo extraction skipped ({exc}). Reply with /grade <SYMBOL> <LONG|SHORT> EP: <price> SL: <price> TP: <price> to grade.",
                )
                return

            if parsed_photo.image_unpriced:
                iid, _ = self.db.record_intel_item(
                    source_type="NOTE",
                    source_chat_id=chat_id,
                    source_message_id=f"{msg_id}:photo",
                    source_url=f"tg://photo/{chat_id}/{msg_id}",
                    ticker=parsed_photo.symbol or "MARKET",
                    bias="NEUTRAL",
                    key_levels=(),
                    timeframe="N/A",
                    summary=(parsed_photo.notes or text[:200] or "Unlabeled chart screenshot")[:240],
                    parser_backend="telegram_photo_unpriced",
                    raw_excerpt=(text or "(photo without caption)")[:1500],
                    created_at_utc=now,
                    expires_at_utc=now + timedelta(hours=24),
                )
                self.bot_client.send_message(
                    chat_id,
                    "\n".join(
                        [
                            f"INTEL SAVED #{iid} [NOTE/telegram_photo_unpriced/INTEL_ONLY]",
                            f"{parsed_photo.symbol or 'MARKET'} | NEUTRAL | N/A | Levels: none",
                            "Chart has unlabeled lines (no price axis). "
                            "Reply with /grade <SYMBOL> <LONG|SHORT> EP: <price> SL: <price> TP: <price> to grade.",
                        ]
                    ),
                )
                return

            if parsed_photo.is_trade_signal:
                reply, card, live_px = self._grade_parsed_and_format(
                    parsed_photo,
                    text or "[Telegram Photo]",
                    msg_id,
                    chat_id,
                    now,
                )
                self._dispatch_graded_outcome(
                    rendered_text=reply,
                    card=card,
                    live_price=live_px,
                    chat_id=chat_id,
                    now=now,
                )
                return

            self.bot_client.send_message(
                chat_id,
                "No readable trade setup in photo/caption. Send explicit levels or `/grade <signal>`.",
            )
            return

        if passes_signal_prefilter(text):
            reply, card, live_px = self._grade_and_format(text, msg_id, chat_id, now)
            self._dispatch_graded_outcome(
                rendered_text=reply,
                card=card,
                live_price=live_px,
                chat_id=chat_id,
                now=now,
            )
            return

        self.bot_client.send_message(
            chat_id,
            "No X/YouTube URL or trade setup detected. Send a link or `/grade <signal>`.",
        )

    def poll_once(self) -> int:
        last_id = self.db.get_kv("bot_last_update_id")
        offset = (int(last_id) + 1) if last_id is not None else None
        updates = self.bot_client.get_updates(offset=offset)  # type: ignore[attr-defined]
        for upd in updates:
            self.handle_update(upd)
        return len(updates)

    def run_forever(self, *, stop_event: threading.Event | None = None) -> None:
        while not (stop_event is not None and stop_event.is_set()):
            try:
                self.poll_once()
            except Exception as exc:
                print(f"[advisor.bot] poll error: {exc}", flush=True)
                if stop_event is not None:
                    if stop_event.wait(3.0):
                        break
                else:
                    time.sleep(3.0)
