from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_LLM_MODEL = "gemini-3.5-flash-lite"
DEFAULT_BRIEF_TIME_ICT = "19:15"
DEFAULT_LLM_DAILY_CAP = 60
DEFAULT_CHAT_HOURLY_CAP = 10
DEFAULT_OPEN_BOOK_POLL_SEC = 15
MIN_OPEN_BOOK_POLL_SEC = 5
DEFAULT_PAPER_HEARTBEAT_MAX_AGE_MIN = 270
MIN_PAPER_HEARTBEAT_MAX_AGE_MIN = 60
DEFAULT_AUTO_PYRAMID = True
SIGNAL_TTL_HOURS = 24
X_INTEL_TTL_HOURS = 24
X_INTEL_MAX_TTL_HOURS = 48
YT_INTEL_TTL_HOURS = 48
YT_INTEL_MAX_TTL_HOURS = 72


def ict_tz() -> tzinfo:
    """Return Asia/Bangkok (UTC+7), falling back to fixed UTC+7 when tzdata is absent on Windows."""
    try:
        return ZoneInfo("Asia/Bangkok")
    except (ZoneInfoNotFoundError, KeyError):
        return timezone(timedelta(hours=7), name="ICT")


def load_dotenv(env_path: Path | None = None) -> dict[str, str]:
    """Parse key=value pairs from .env without mutating os.environ."""
    path = env_path or (ROOT / ".env")
    parsed: dict[str, str] = {}
    if not path.is_file():
        return parsed
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
            val = val[1:-1]
        if key:
            parsed[key] = val
    return parsed


def _resolve_path(raw: str, base_dir: Path) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else (base_dir / p).resolve()


def _resolve_ro_state_db(base: Path, raw_override: str) -> Path:
    if raw_override:
        return _resolve_path(raw_override, base)
    local = base / "data" / "state.sqlite"
    if local.is_file():
        return local.resolve()
    sibling_main = base.parent / "btc-perp-aios" / "data" / "state.sqlite"
    if sibling_main.is_file():
        return sibling_main.resolve()
    return local.resolve()


@dataclass(frozen=True)
class AdvisorConfig:
    """Immutable runtime configuration for the Advisor sidecar."""

    repo_root: Path
    advisor_db_path: Path
    state_db_path: Path
    core_data_dir: Path
    calendar_path: Path
    bot_token: str
    allowed_user_id: str
    gemini_api_key: str
    llm_model: str
    llm_daily_cap: int
    chat_hourly_cap: int
    telethon_api_id: int | None
    telethon_api_hash: str
    telethon_session_path: Path
    watch_chat_ids: tuple[str, ...]
    brief_time_ict: str
    open_book_poll_sec: int = DEFAULT_OPEN_BOOK_POLL_SEC
    paper_heartbeat_max_age_min: int = DEFAULT_PAPER_HEARTBEAT_MAX_AGE_MIN
    auto_pyramid: bool = DEFAULT_AUTO_PYRAMID


def load_config(
    env: Mapping[str, str] | None = None,
    *,
    repo_root: Path | None = None,
) -> AdvisorConfig:
    """Resolve AdvisorConfig from explicit env mapping or os.environ + .env file."""
    base = (repo_root or ROOT).resolve()
    merged: dict[str, str] = {}
    if env is None:
        merged.update(load_dotenv(base / ".env"))
        merged.update(os.environ)
    else:
        merged.update({k: str(v) for k, v in env.items()})

    advisor_db_raw = merged.get("ADVISOR_DB_PATH", "").strip() or "data/advisor.sqlite"
    state_db_raw = merged.get("STATE_DB_PATH", "").strip() or merged.get("ADVISOR_STATE_DB_PATH", "").strip()
    telethon_sess_raw = (
        merged.get("ADVISOR_TELETHON_SESSION", "").strip() or "data/advisor_telethon.session"
    )

    state_db_path = _resolve_ro_state_db(base, state_db_raw)
    core_data_dir = state_db_path.parent

    api_id_raw = merged.get("ADVISOR_TELETHON_API_ID", "").strip()
    telethon_api_id = int(api_id_raw) if api_id_raw.isdigit() else None

    watch_raw = merged.get("ADVISOR_WATCH_CHAT_IDS", "")
    watch_chat_ids = tuple(item.strip() for item in watch_raw.split(",") if item.strip())

    daily_cap_raw = merged.get("ADVISOR_LLM_DAILY_CAP", "").strip()
    llm_daily_cap = int(daily_cap_raw) if daily_cap_raw.isdigit() else DEFAULT_LLM_DAILY_CAP

    poll_raw = merged.get("ADVISOR_OPEN_BOOK_POLL_SEC", "").strip()
    open_book_poll_sec = (
        max(MIN_OPEN_BOOK_POLL_SEC, int(poll_raw)) if poll_raw.isdigit() else DEFAULT_OPEN_BOOK_POLL_SEC
    )

    hb_raw = merged.get("ADVISOR_PAPER_HEARTBEAT_MAX_AGE_MIN", "").strip()
    paper_heartbeat_max_age_min = (
        max(MIN_PAPER_HEARTBEAT_MAX_AGE_MIN, int(hb_raw))
        if hb_raw.isdigit()
        else DEFAULT_PAPER_HEARTBEAT_MAX_AGE_MIN
    )

    auto_pyr_raw = merged.get("ADVISOR_AUTO_PYRAMID", "").strip().lower()
    if auto_pyr_raw in {"0", "false", "no", "off"}:
        auto_pyramid = False
    elif auto_pyr_raw in {"1", "true", "yes", "on"}:
        auto_pyramid = True
    else:
        auto_pyramid = DEFAULT_AUTO_PYRAMID

    allowed_user_id = (
        merged.get("ADVISOR_ALLOWED_TELEGRAM_USER_ID", "").strip()
        or merged.get("ADVISOR_OWNER_CHAT_ID", "").strip()
    )
    return AdvisorConfig(
        repo_root=base,
        advisor_db_path=_resolve_path(advisor_db_raw, base),
        state_db_path=state_db_path,
        core_data_dir=core_data_dir,
        calendar_path=base / "config" / "macro_calendar.json",
        bot_token=merged.get("ADVISOR_BOT_TOKEN", "").strip(),
        allowed_user_id=allowed_user_id,
        gemini_api_key=merged.get("GEMINI_API_KEY", "").strip(),
        llm_model=merged.get("ADVISOR_LLM_MODEL", "").strip() or DEFAULT_LLM_MODEL,
        llm_daily_cap=max(1, llm_daily_cap),
        chat_hourly_cap=DEFAULT_CHAT_HOURLY_CAP,
        telethon_api_id=telethon_api_id,
        telethon_api_hash=merged.get("ADVISOR_TELETHON_API_HASH", "").strip(),
        telethon_session_path=_resolve_path(telethon_sess_raw, base),
        watch_chat_ids=watch_chat_ids,
        brief_time_ict=merged.get("ADVISOR_BRIEF_TIME_ICT", "").strip() or DEFAULT_BRIEF_TIME_ICT,
        open_book_poll_sec=open_book_poll_sec,
        paper_heartbeat_max_age_min=paper_heartbeat_max_age_min,
        auto_pyramid=auto_pyramid,
    )
