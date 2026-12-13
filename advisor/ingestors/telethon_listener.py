from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from advisor.card_formatter import format_manual_card
from advisor.config import AdvisorConfig, SIGNAL_TTL_HOURS
from advisor.grader import grade_signal, normalize_symbol
from advisor.ingestors.signal_extractor import (
    MAX_IMAGE_BYTES,
    detect_image_mime,
    extract_signal_from_text_and_image,
    extract_trade_signal,
    passes_signal_prefilter,
)
from advisor.ingestors.telegram_bot import build_approve_keyboard, send_with_optional_markup
from advisor.llm_client import LLMClient
from advisor.market_context import MarketContextProvider
from advisor.models import ParsedSignal
from advisor.storage import AdvisorDB, ReadOnlyCoreReader


def passes_telethon_media_prefilter(text: str, *, has_photo: bool) -> bool:
    """Allow signal-prefiltered captions or captionless chart photos from watched groups."""
    if not has_photo:
        return passes_signal_prefilter(text)
    clean = (text or "").strip()
    return (not clean) or passes_signal_prefilter(clean)


async def download_telethon_photo_bytes(
    message: Any,
    *,
    max_bytes: int = MAX_IMAGE_BYTES,
    timeout_sec: float = 15.0,
) -> tuple[bytes | None, str | None]:
    """Download a Telethon message photo in memory (read-only) with timeout, <=5MB & magic-byte guards."""
    if getattr(message, "photo", None) is None:
        return None, None
    try:
        raw = await asyncio.wait_for(message.download_media(file=bytes), timeout=timeout_sec)
        if not isinstance(raw, (bytes, bytearray)):
            return None, None
        raw_bytes = bytes(raw)
        if not raw_bytes or len(raw_bytes) > max_bytes:
            print(
                f"[advisor.listen] photo download degraded (size={len(raw_bytes)} exceeds {max_bytes})",
                flush=True,
            )
            return None, None
        mime = detect_image_mime(raw_bytes)
        if not mime:
            print("[advisor.listen] photo download degraded (unsupported image magic bytes)", flush=True)
            return None, None
        return raw_bytes, mime
    except TimeoutError:
        print(f"[advisor.listen] photo download degraded (timeout > {timeout_sec:.0f}s)", flush=True)
        return None, None
    except Exception as exc:
        print(f"[advisor.listen] photo download degraded ({exc})", flush=True)
        return None, None


class DMDispatcher(Protocol):
    def dispatch_dm(self, chat_id: str, text: str) -> str | None: ...


class TelethonSignalProcessor:
    """Processes read-only Telegram group messages into graded setups & PASS Manual Execution Cards."""

    def __init__(
        self,
        *,
        config: AdvisorConfig,
        db: AdvisorDB,
        bot_notifier: DMDispatcher | None,
        core_reader: ReadOnlyCoreReader,
        market_provider: MarketContextProvider,
        llm_client: LLMClient | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.bot_notifier = bot_notifier
        self.core_reader = core_reader
        self.market_provider = market_provider
        self.llm_client = llm_client

    def process_message(
        self,
        *,
        chat_id: str,
        chat_name: str,
        message_id: str,
        text: str,
        image_bytes: bytes | None = None,
        mime_type: str | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        now = (now_utc or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
        cid = str(chat_id)
        mid = str(message_id)
        has_photo = image_bytes is not None

        if self.db.has_signal(cid, mid):
            return {"status": "DUPLICATE", "grade": None}

        if not passes_telethon_media_prefilter(text, has_photo=has_photo):
            ignored_sig = ParsedSignal(is_trade_signal=False, confidence=0.0, notes="prefilter_drop")
            self.db.record_signal(
                source_type="TELETHON",
                source_chat_id=cid,
                source_chat_name=chat_name,
                source_message_id=mid,
                raw_text=(text or "")[:2000],
                parsed_signal=ignored_sig,
                grade="IGNORED",
                reject_reasons=[],
                market_snapshot={},
                created_at_utc=now,
                expires_at_utc=now + timedelta(hours=SIGNAL_TTL_HOURS),
            )
            return {"status": "PROCESSED", "grade": "IGNORED"}

        if not self.db.check_and_record_chat_rate(
            cid, now_ts=now.timestamp(), max_per_hour=self.config.chat_hourly_cap
        ):
            return {"status": "RATE_LIMITED", "grade": None}

        parsed = (
            extract_signal_from_text_and_image(
                text,
                image_bytes,
                mime_type,
                llm_client=self.llm_client,
            )
            if has_photo
            else extract_trade_signal(text, llm_client=self.llm_client)
        )
        if parsed.image_unpriced:
            self.db.record_signal(
                source_type="TELETHON",
                source_chat_id=cid,
                source_chat_name=chat_name,
                source_message_id=mid,
                raw_text=(text or "[Telegram Photo]")[:2000],
                parsed_signal=parsed,
                grade="IGNORED",
                reject_reasons=(),
                market_snapshot={},
                created_at_utc=now,
                expires_at_utc=now + timedelta(hours=SIGNAL_TTL_HOURS),
            )
            return {
                "status": "IGNORED_UNPRICED",
                "grade": "IGNORED",
                "reason": "INTEL_ONLY: unlabeled chart screenshot",
            }
        norm_sym = normalize_symbol(parsed.symbol or parsed.raw_ticker)
        market = None
        if norm_sym and parsed.is_trade_signal:
            try:
                market = self.market_provider.get_symbol_context(norm_sym, now_utc=now)
            except Exception:
                market = None

        core_state = self.core_reader.load_snapshot()
        advisor_open = self.db.list_open_paper_positions()
        macro_eval = self.market_provider.get_macro_evaluation(
            now_utc=now, sentinel_override=core_state.macro_sentinel_override
        )
        evaluation = grade_signal(
            parsed,
            market=market,
            core_state=core_state,
            macro_eval=macro_eval,
            source_label=f'Group "{chat_name or cid}" (msg #{mid})',
            now_utc=now,
            advisor_open_positions=advisor_open,
        )

        sig_id, _ = self.db.record_signal(
            source_type="TELETHON",
            source_chat_id=cid,
            source_chat_name=chat_name,
            source_message_id=mid,
            raw_text=(text or "[Telegram Photo]")[:2000],
            parsed_signal=parsed,
            grade=evaluation.grade,
            reject_reasons=evaluation.reject_reasons,
            market_snapshot=evaluation.market_snapshot,
            created_at_utc=now,
            expires_at_utc=now + timedelta(hours=SIGNAL_TTL_HOURS),
        )

        if evaluation.grade == "PASS" and evaluation.card is not None:
            rendered = format_manual_card(evaluation.card)
            card_id = self.db.record_manual_card(evaluation.card, sig_id, rendered)
            if self.bot_notifier is not None and self.config.allowed_user_id:
                dm_msg_id = send_with_optional_markup(
                    self.bot_notifier,
                    "dispatch_dm",
                    self.config.allowed_user_id,
                    rendered,
                    reply_markup=build_approve_keyboard(card_id),
                )
                self.db.mark_card_delivered(card_id, dm_msg_id, now)
            return {"status": "PROCESSED", "grade": "PASS", "card_id": card_id}

        # REJECT and IGNORED are logged silently in data/advisor.sqlite (no DM noise)
        return {
            "status": "PROCESSED",
            "grade": evaluation.grade,
            "reject_reasons": list(evaluation.reject_reasons),
        }


def extract_chat_usernames(chat: Any) -> list[str]:
    """Collect primary and collectible usernames from a Telethon chat/entity object."""
    if chat is None:
        return []
    seen_lower: set[str] = set()
    usernames: list[str] = []

    def _push(raw: Any) -> None:
        cleaned = str(raw or "").strip().lstrip("@")
        if not cleaned:
            return
        lower = cleaned.lower()
        if lower not in seen_lower:
            seen_lower.add(lower)
            usernames.append(cleaned)

    _push(getattr(chat, "username", None))
    extra = getattr(chat, "usernames", None)
    if isinstance(extra, (list, tuple)):
        for item in extra:
            if isinstance(item, str):
                _push(item)
            elif getattr(item, "active", True):
                _push(getattr(item, "username", None))
    return usernames


def is_watched_chat(
    chat_id: str | int,
    username: str | Sequence[str] | None,
    watch_chats: Sequence[str],
) -> bool:
    """Return True if chat_id or any username matches any configured watch target."""
    if not watch_chats:
        return False
    cid_str = str(chat_id).strip()
    if isinstance(username, str) or username is None:
        raw_names: Sequence[str | None] = (username,)
    else:
        raw_names = username
    uname_norms = {
        str(u or "").strip().lstrip("@").lower()
        for u in raw_names
        if str(u or "").strip().lstrip("@")
    }
    for target in watch_chats:
        cleaned = str(target).strip()
        if not cleaned:
            continue
        if re.fullmatch(r"-?\d+", cleaned):
            if cid_str == cleaned:
                return True
        else:
            target_norm = cleaned.lstrip("@").lower()
            if target_norm and target_norm in uname_norms:
                return True
    return False


def find_unmatched_watch_chats(
    dialogs: Sequence[Any],
    watch_chats: Sequence[str],
) -> list[str]:
    """Return configured watch targets not present in the fetched joined dialogs."""
    missing: list[str] = []
    for target in watch_chats:
        cleaned = str(target).strip()
        if not cleaned:
            continue
        matched = False
        for dialog in dialogs:
            entity = getattr(dialog, "entity", None) or dialog
            did = getattr(dialog, "id", None)
            if did is None:
                did = getattr(entity, "id", "")
            if is_watched_chat(did, extract_chat_usernames(entity), (cleaned,)):
                matched = True
                break
        if not matched:
            missing.append(cleaned)
    return missing


async def run_telethon_listener(config: AdvisorConfig, processor: TelethonSignalProcessor) -> None:
    """
    Strictly read-only Telethon group listener (`events.NewMessage` ONLY).
    Never invokes Telethon write RPCs on the user account.
    """
    if not config.telethon_api_id or not config.telethon_api_hash:
        raise RuntimeError("ADVISOR_TELETHON_API_ID and ADVISOR_TELETHON_API_HASH must be set")

    from telethon import TelegramClient, events  # type: ignore[import-not-found]

    config.telethon_session_path.parent.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(
        str(config.telethon_session_path),
        config.telethon_api_id,
        config.telethon_api_hash,
    )

    watch_cache: dict[str, Any] = {"ts": -5.0, "chats": list(config.watch_chat_ids)}

    async def _current_watch_chats() -> list[str]:
        now_mono = time.monotonic()
        if (now_mono - float(watch_cache["ts"])) >= 5.0:
            watch_cache["chats"] = await asyncio.to_thread(
                processor.db.get_watch_chats, fallback=config.watch_chat_ids
            )
            watch_cache["ts"] = now_mono
        return list(watch_cache["chats"])

    @client.on(events.NewMessage())
    async def _on_new_message(event: Any) -> None:
        text = str(getattr(event, "raw_text", "") or "").strip()
        msg_obj = getattr(event, "message", event)
        has_photo = bool(getattr(event, "photo", None) or getattr(msg_obj, "photo", None))
        if not text and not has_photo:
            return
        watch_chats = await _current_watch_chats()
        if not watch_chats:
            return
        try:
            chat = await event.get_chat()
        except Exception:
            chat = None
        chat_usernames = extract_chat_usernames(chat)
        cid = str(getattr(event, "chat_id", ""))
        if not is_watched_chat(cid, chat_usernames, watch_chats):
            return
        chat_title = str(
            getattr(chat, "title", None) or (chat_usernames[0] if chat_usernames else "") or ""
        )
        mid = str(getattr(event, "id", ""))
        if await asyncio.to_thread(processor.db.has_signal, cid, mid):
            return
        image_bytes: bytes | None = None
        mime_type: str | None = None
        if has_photo and passes_telethon_media_prefilter(text, has_photo=True):
            image_bytes, mime_type = await download_telethon_photo_bytes(msg_obj)
        try:
            res = await asyncio.to_thread(
                processor.process_message,
                chat_id=cid,
                chat_name=chat_title,
                message_id=mid,
                text=text,
                image_bytes=image_bytes,
                mime_type=mime_type,
            )
            if isinstance(res, dict) and res.get("status") == "RATE_LIMITED":
                print(
                    f"[advisor.listen] RATE_LIMITED chat={chat_title or cid} msg={mid}",
                    flush=True,
                )
        except Exception as exc:
            print(f"[advisor.listen] process_message error ({cid}/{mid}): {exc}", flush=True)

    await client.start()
    try:
        initial_watch = await _current_watch_chats()
        print(
            f"[advisor.listen] Connected (read-only). Watching: "
            f"{', '.join(initial_watch) if initial_watch else 'NONE'}",
            flush=True,
        )
        dialogs: Sequence[Any] | None = None
        try:
            dialogs = await client.get_dialogs()
        except Exception as exc:
            print(f"[advisor.listen] Dialog cache warmup skipped: {exc}", flush=True)
        if dialogs is not None and initial_watch:
            missing = find_unmatched_watch_chats(dialogs, initial_watch)
            if missing:
                print(
                    f"[advisor.listen] WARNING: Not found in joined Telegram chats "
                    f"({', '.join(missing)}) — join them in Telegram so updates arrive",
                    flush=True,
                )
        await client.run_until_disconnected()
    finally:
        await client.disconnect()
