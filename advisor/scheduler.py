from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Protocol

from advisor.brief_builder import PreNycBriefBuilder
from advisor.config import ict_tz
from advisor.storage import AdvisorDB


class BriefSender(Protocol):
    def send_message(self, chat_id: str, text: str) -> str | None: ...


def is_brief_due(
    now_utc: datetime,
    brief_time_ict: str = "19:15",
    *,
    catchup_minutes: int = 30,
) -> tuple[bool, str]:
    """Return (is_due, brief_date_ict) for Asia/Bangkok target time + catch-up window."""
    now_ict = now_utc.astimezone(ict_tz())
    date_ict = now_ict.strftime("%Y-%m-%d")
    hh_str, mm_str = brief_time_ict.strip().split(":", 1)
    target = now_ict.replace(hour=int(hh_str), minute=int(mm_str), second=0, microsecond=0)
    delta_min = (now_ict - target).total_seconds() / 60.0
    return (0.0 <= delta_min <= float(catchup_minutes)), date_ict


def run_brief_once(
    builder: PreNycBriefBuilder,
    db: AdvisorDB,
    bot_client: BriefSender | None,
    *,
    allowed_user_id: str,
    send: bool,
    now_utc: datetime | None = None,
    force: bool = False,
    persist: bool = True,
) -> dict[str, Any]:
    now = (now_utc or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
    brief_date_ict = now.astimezone(ict_tz()).strftime("%Y-%m-%d")

    if send and persist and not force and db.has_sent_brief(brief_date_ict):
        return {"status": "ALREADY_SENT", "brief_date_ict": brief_date_ict}

    payload = builder.build(now_utc=now, persist=persist)
    if not send:
        if not persist:
            return {
                "status": "EPHEMERAL",
                "brief_date_ict": payload.brief_date_ict,
                "rendered_text": payload.rendered_text,
                "chunks": payload.chunks,
            }
        db.record_brief(
            brief_date_ict=payload.brief_date_ict,
            scheduled_for_utc=now,
            sent_at_utc=None,
            status="DRY_RUN",
            market_snapshot=payload.market_snapshot,
            engine_snapshot=payload.engine_snapshot,
            included_signal_ids=payload.included_signal_ids,
            included_intel_ids=payload.included_intel_ids,
            rendered_text=payload.rendered_text,
        )
        return {
            "status": "DRY_RUN",
            "brief_date_ict": payload.brief_date_ict,
            "rendered_text": payload.rendered_text,
            "chunks": payload.chunks,
        }

    if bot_client is None or not allowed_user_id:
        raise RuntimeError("ADVISOR_BOT_TOKEN and ADVISOR_ALLOWED_TELEGRAM_USER_ID are required for --send")

    try:
        msg_id = bot_client.send_message(allowed_user_id, payload.rendered_text)
        if persist:
            db.record_brief(
                brief_date_ict=payload.brief_date_ict,
                scheduled_for_utc=now,
                sent_at_utc=now,
                status="SENT",
                market_snapshot=payload.market_snapshot,
                engine_snapshot=payload.engine_snapshot,
                included_signal_ids=payload.included_signal_ids,
                included_intel_ids=payload.included_intel_ids,
                rendered_text=payload.rendered_text,
                telegram_message_id=msg_id,
            )
        return {
            "status": "SENT",
            "brief_date_ict": payload.brief_date_ict,
            "telegram_message_id": msg_id,
            "rendered_text": payload.rendered_text,
        }
    except Exception as exc:
        if persist:
            db.record_brief(
                brief_date_ict=payload.brief_date_ict,
                scheduled_for_utc=now,
                sent_at_utc=None,
                status="FAILED",
                market_snapshot=payload.market_snapshot,
                engine_snapshot=payload.engine_snapshot,
                included_signal_ids=payload.included_signal_ids,
                included_intel_ids=payload.included_intel_ids,
                rendered_text=payload.rendered_text,
                error_text=str(exc),
            )
        raise


async def brief_scheduler_loop(
    builder: PreNycBriefBuilder,
    db: AdvisorDB,
    bot_client: BriefSender,
    *,
    allowed_user_id: str,
    brief_time_ict: str = "19:15",
    poll_interval_sec: float = 30.0,
) -> None:
    """Asyncio scheduler loop sending the Pre-NYC Brief once per ICT calendar day."""
    while True:
        now = datetime.now(tz=timezone.utc)
        due, date_ict = is_brief_due(now, brief_time_ict=brief_time_ict)
        if due and not db.has_sent_brief(date_ict):
            try:
                await asyncio.to_thread(
                    run_brief_once,
                    builder,
                    db,
                    bot_client,
                    allowed_user_id=allowed_user_id,
                    send=True,
                    now_utc=now,
                )
                print(f"[advisor.scheduler] Sent Pre-NYC Brief for {date_ict}", flush=True)
            except Exception as exc:
                print(f"[advisor.scheduler] Failed Pre-NYC Brief for {date_ict}: {exc}", flush=True)
        await asyncio.sleep(poll_interval_sec)
