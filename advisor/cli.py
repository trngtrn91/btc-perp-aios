from __future__ import annotations

import argparse
import asyncio
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from advisor.analytics import CounterfactualEvaluator
from advisor.brief_builder import PreNycBriefBuilder
from advisor.card_formatter import format_manual_card, format_reject_summary
from advisor.config import AdvisorConfig, SIGNAL_TTL_HOURS, load_config
from advisor.daemon_lock import AdvisorDaemonLockError, advisor_daemon_lock
from advisor.grader import grade_signal, normalize_symbol
from advisor.ingestors.signal_extractor import extract_trade_signal
from advisor.ingestors.telegram_bot import DropBoxBotService, TelegramBotClient
from advisor.ingestors.telethon_listener import TelethonSignalProcessor, run_telethon_listener
from advisor.llm_client import GeminiRESTClient
from advisor.market_context import MarketContextProvider
from advisor.open_book_watcher import OpenBookWatcher, open_book_watcher_loop
from advisor.position_monitor import AdvisorPositionMonitor, default_funding_fetcher
from advisor.scheduler import brief_scheduler_loop, run_brief_once
from advisor.storage import AdvisorDB, ReadOnlyCoreReader


def _build_llm_client(config: AdvisorConfig, db: AdvisorDB) -> GeminiRESTClient | None:
    if not config.gemini_api_key:
        return None
    return GeminiRESTClient(
        config.gemini_api_key,
        model=config.llm_model,
        db=db,
        daily_cap=config.llm_daily_cap,
    )


def _build_services(config: AdvisorConfig, db: AdvisorDB) -> tuple[
    ReadOnlyCoreReader, MarketContextProvider, GeminiRESTClient | None, PreNycBriefBuilder
]:
    core_reader = ReadOnlyCoreReader(config.state_db_path, core_data_dir=config.core_data_dir)
    market_provider = MarketContextProvider(config.calendar_path)
    llm_client = _build_llm_client(config, db)
    brief_builder = PreNycBriefBuilder(
        db=db,
        core_reader=core_reader,
        market_provider=market_provider,
        repo_root=config.repo_root,
    )
    return core_reader, market_provider, llm_client, brief_builder


def cmd_grade(args: argparse.Namespace, config: AdvisorConfig) -> int:
    now = datetime.now(tz=timezone.utc)
    db = AdvisorDB(config.advisor_db_path)
    try:
        core_reader, provider, llm, _ = _build_services(config, db)
        parsed = extract_trade_signal(args.text, llm_client=llm, prefer_deterministic=True)
        norm_sym = normalize_symbol(parsed.symbol or parsed.raw_ticker)
        market = None
        if norm_sym and parsed.is_trade_signal:
            market = provider.get_symbol_context(norm_sym, now_utc=now)
        core_state = core_reader.load_snapshot()
        advisor_open = db.list_open_paper_positions()
        macro_eval = provider.get_macro_evaluation(
            now_utc=now, sentinel_override=core_state.macro_sentinel_override
        )
        evaluation = grade_signal(
            parsed,
            market=market,
            core_state=core_state,
            macro_eval=macro_eval,
            source_label="CLI",
            now_utc=now,
            advisor_open_positions=advisor_open,
        )
        sig_id, _ = db.record_signal(
            source_type="CLI",
            source_chat_id="cli",
            source_chat_name="CLI",
            source_message_id=f"cli-{int(now.timestamp() * 1000)}",
            raw_text=args.text,
            parsed_signal=parsed,
            grade=evaluation.grade,
            reject_reasons=evaluation.reject_reasons,
            market_snapshot=evaluation.market_snapshot,
            created_at_utc=now,
            expires_at_utc=now + timedelta(hours=SIGNAL_TTL_HOURS),
        )
        if evaluation.grade == "PASS" and evaluation.card is not None:
            rendered = format_manual_card(evaluation.card)
            db.record_manual_card(evaluation.card, sig_id, rendered)
            print(rendered)
        else:
            print(format_reject_summary(evaluation))
        return 0
    finally:
        db.close()


def cmd_status(config: AdvisorConfig) -> int:
    now = datetime.now(tz=timezone.utc)
    core_reader = ReadOnlyCoreReader(config.state_db_path, core_data_dir=config.core_data_dir)
    snap = core_reader.load_snapshot()
    db = AdvisorDB(config.advisor_db_path)
    try:
        active_intel = db.list_active_intel(now)
        active_cards = db.list_active_cards(now)
        latest_brief = db.get_latest_brief()
        print(
            f"Advisor Status | Core={snap.strategy_version} ({snap.source}) | "
            f"Equity=${snap.equity_usdt:,.2f} | OpenPos={len(snap.open_positions)} | "
            f"CB_Locked={snap.cb_locked} | ActiveCards={len(active_cards)} | "
            f"ActiveIntel={len(active_intel)} | LatestBrief={(latest_brief or {}).get('status', 'NONE')}"
        )
        return 0
    finally:
        db.close()


def cmd_bot(config: AdvisorConfig) -> int:
    if not config.bot_token or not config.allowed_user_id:
        raise SystemExit("ADVISOR_BOT_TOKEN and ADVISOR_ALLOWED_TELEGRAM_USER_ID must be set in .env")
    db = AdvisorDB(config.advisor_db_path)
    try:
        core_reader, market_provider, llm_client, brief_builder = _build_services(config, db)
        svc = DropBoxBotService(
            config=config,
            db=db,
            bot_client=TelegramBotClient(config.bot_token),
            core_reader=core_reader,
            market_provider=market_provider,
            llm_client=llm_client,
            brief_runner=lambda flt=None, on_demand=False: brief_builder.build(
                playbook_filter=flt, persist=False, on_demand=on_demand
            ).rendered_text,
        )
        print("[advisor.bot] Listening for private Drop-Box messages...", flush=True)
        svc.run_forever()
        return 0
    finally:
        db.close()


def cmd_listen(config: AdvisorConfig) -> int:
    db = AdvisorDB(config.advisor_db_path)
    try:
        core_reader, market_provider, llm_client, _ = _build_services(config, db)
        notifier = TelegramBotClient(config.bot_token) if config.bot_token else None
        processor = TelethonSignalProcessor(
            config=config,
            db=db,
            bot_notifier=notifier,
            core_reader=core_reader,
            market_provider=market_provider,
            llm_client=llm_client,
        )
        print("[advisor.listen] Starting strictly read-only Telethon listener...", flush=True)
        asyncio.run(run_telethon_listener(config, processor))
        return 0
    finally:
        db.close()


def cmd_brief(args: argparse.Namespace, config: AdvisorConfig) -> int:
    db = AdvisorDB(config.advisor_db_path)
    try:
        _, _, _, brief_builder = _build_services(config, db)
        playbook_filter = getattr(args, "playbook", None)
        if playbook_filter:
            payload = brief_builder.build(playbook_filter=str(playbook_filter))
            print(payload.rendered_text)
            return 0
        send = bool(args.send and not args.dry_run)
        bot_client = TelegramBotClient(config.bot_token) if send and config.bot_token else None
        res = run_brief_once(
            brief_builder,
            db,
            bot_client,
            allowed_user_id=config.allowed_user_id,
            send=send,
            force=bool(args.force),
        )
        if res.get("rendered_text"):
            print(res["rendered_text"])
        else:
            print(f"Brief status: {res.get('status')} ({res.get('brief_date_ict')})")
        return 0
    finally:
        db.close()


async def supervise_async_task(
    name: str,
    coro_factory: Callable[[], Awaitable[Any]],
    *,
    initial_delay_sec: float = 2.0,
    max_delay_sec: float = 60.0,
    healthy_reset_sec: float = 60.0,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Supervise a long-running subsystem with exponential backoff so one crash never kills siblings."""
    delay = max(0.1, float(initial_delay_sec))
    cap = max(delay, float(max_delay_sec))
    while True:
        started = time.monotonic()
        try:
            await coro_factory()
            elapsed = time.monotonic() - started
            if elapsed >= healthy_reset_sec:
                delay = max(0.1, float(initial_delay_sec))
            print(
                f"[advisor.supervisor] {name} exited cleanly; restarting in {delay:.1f}s...",
                flush=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            elapsed = time.monotonic() - started
            if elapsed >= healthy_reset_sec:
                delay = max(0.1, float(initial_delay_sec))
            print(
                f"[advisor.supervisor] {name} crashed ({exc}); restarting in {delay:.1f}s...",
                flush=True,
            )
        await sleep_fn(delay)
        delay = min(cap, delay * 2.0)


def _short_git_sha(config: AdvisorConfig) -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(config.repo_root),
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=3,
        )
        return out.strip() or "unknown"
    except Exception:
        return "unknown"


def _log_daemon_banner(config: AdvisorConfig, db: AdvisorDB) -> None:
    stored = db.get_kv("telethon_watch_chats_v1")
    source = "SQLite KV" if isinstance(stored, list) else ".env fallback"
    chats = db.get_watch_chats(fallback=config.watch_chat_ids)
    sha = _short_git_sha(config)
    print(
        f"[advisor.daemon] Startup | git={sha} | "
        f"advisor_db={config.advisor_db_path.resolve()} | "
        f"state_db={config.state_db_path.resolve()} | "
        f"watchlist({source})={', '.join(chats) if chats else 'NONE'}",
        flush=True,
    )


async def _run_daemon_async(config: AdvisorConfig) -> None:
    if not config.bot_token or not config.allowed_user_id:
        raise RuntimeError("ADVISOR_BOT_TOKEN and ADVISOR_ALLOWED_TELEGRAM_USER_ID must be set")
    db = AdvisorDB(config.advisor_db_path)
    bot_stop_event = threading.Event()
    try:
        _log_daemon_banner(config, db)
        core_reader, market_provider, llm_client, brief_builder = _build_services(config, db)
        bot_client = TelegramBotClient(config.bot_token)
        svc = DropBoxBotService(
            config=config,
            db=db,
            bot_client=bot_client,
            core_reader=core_reader,
            market_provider=market_provider,
            llm_client=llm_client,
            brief_runner=lambda flt=None, on_demand=False: brief_builder.build(
                playbook_filter=flt, persist=False, on_demand=on_demand
            ).rendered_text,
        )
        monitor = AdvisorPositionMonitor(
            db=db,
            funding_fetcher=default_funding_fetcher,
            auto_pyramid=config.auto_pyramid,
        )
        watcher = OpenBookWatcher(
            db=db,
            core_reader=core_reader,
            bot_client=bot_client,
            allowed_user_id=config.allowed_user_id,
            repo_root=config.repo_root,
            position_monitor=monitor,
            heartbeat_max_age_min=config.paper_heartbeat_max_age_min,
            counterfactual_evaluator=CounterfactualEvaluator(db=db),
        )
        tasks = [
            supervise_async_task(
                "dropbox_bot",
                lambda: asyncio.to_thread(svc.run_forever, stop_event=bot_stop_event),
            ),
            supervise_async_task(
                "brief_scheduler",
                lambda: brief_scheduler_loop(
                    brief_builder,
                    db,
                    bot_client,
                    allowed_user_id=config.allowed_user_id,
                    brief_time_ict=config.brief_time_ict,
                ),
            ),
            supervise_async_task(
                "open_book_watcher",
                lambda: open_book_watcher_loop(
                    watcher,
                    poll_interval_sec=float(config.open_book_poll_sec),
                ),
            ),
        ]
        if config.telethon_api_id and config.telethon_api_hash:
            processor = TelethonSignalProcessor(
                config=config,
                db=db,
                bot_notifier=bot_client,
                core_reader=core_reader,
                market_provider=market_provider,
                llm_client=llm_client,
            )
            tasks.append(
                supervise_async_task(
                    "telethon_listener",
                    lambda: run_telethon_listener(config, processor),
                )
            )
        await asyncio.gather(*tasks)
    finally:
        bot_stop_event.set()
        db.close()


def cmd_alert(args: argparse.Namespace, config: AdvisorConfig) -> int:
    text = str(getattr(args, "text", "") or "").strip()
    if not text:
        print("[advisor.alert] Missing alert text", flush=True)
        return 1
    if not config.bot_token or not config.allowed_user_id:
        print(
            "[advisor.alert] ADVISOR_BOT_TOKEN and ADVISOR_ALLOWED_TELEGRAM_USER_ID must be set",
            flush=True,
        )
        return 1
    try:
        TelegramBotClient(config.bot_token).dispatch_dm(config.allowed_user_id, text)
        return 0
    except Exception as exc:
        print(f"[advisor.alert] Failed to send Telegram alert: {exc}", flush=True)
        return 1


def cmd_daemon(config: AdvisorConfig) -> int:
    lock_dir = config.advisor_db_path.parent / "locks"
    try:
        with advisor_daemon_lock(lock_dir, "advisor_daemon", command="daemon"):
            print(
                "[advisor.daemon] Starting Advisor Sidecar daemon (Bot + Open Book Watcher + 19:15 ICT Brief)...",
                flush=True,
            )
            asyncio.run(_run_daemon_async(config))
            return 0
    except AdvisorDaemonLockError as exc:
        print(f"[advisor.daemon] ERROR: {exc}", flush=True)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="advisor.cli", description="Read-only Track 3 Advisor CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_grade = sub.add_parser("grade", help="Grade a raw trade signal against v3.2-cta-core")
    p_grade.add_argument("--text", required=True, help="Raw signal text")

    sub.add_parser("status", help="Show read-only core desk and advisor store status")
    sub.add_parser("bot", help="Run private @BotFather Drop-Box long-polling bot")
    sub.add_parser("listen", help="Run strictly read-only Telethon group listener")

    p_brief = sub.add_parser("brief", help="Build or send the 19:15 ICT Pre-NYC Session Brief")
    p_brief.add_argument("--dry-run", action="store_true", help="Print brief and record DRY_RUN")
    p_brief.add_argument("--send", action="store_true", help="Send brief via @BotFather DM")
    p_brief.add_argument("--force", action="store_true", help="Force send even if SENT today")
    p_brief.add_argument("--playbook", type=str, default=None, help="Optional playbook filter (h1, 500, s2)")

    p_alert = sub.add_parser("alert", help="Send an operational alert via @BotFather DM")
    p_alert.add_argument("--text", required=True, help="Alert message text")

    sub.add_parser(
        "daemon",
        help="Run Drop-Box Bot + Open Book Watcher + 19:15 ICT Brief scheduler + Telethon listener",
    )
    return parser


def _ensure_utf8_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 on Windows so emojis and box-drawing chars print cleanly."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    config = load_config()
    if args.command == "grade":
        return cmd_grade(args, config)
    if args.command == "status":
        return cmd_status(config)
    if args.command == "bot":
        return cmd_bot(config)
    if args.command == "listen":
        return cmd_listen(config)
    if args.command == "brief":
        return cmd_brief(args, config)
    if args.command == "alert":
        return cmd_alert(args, config)
    if args.command == "daemon":
        return cmd_daemon(config)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
