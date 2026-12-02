from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from advisor.card_formatter import format_manual_card, format_reject_summary
from advisor.config import AdvisorConfig, SIGNAL_TTL_HOURS, load_config
from advisor.grader import grade_signal, normalize_symbol
from advisor.ingestors.signal_extractor import extract_trade_signal
from advisor.ingestors.telegram_bot import DropBoxBotService, TelegramBotClient
from advisor.ingestors.telethon_listener import TelethonSignalProcessor, run_telethon_listener
from advisor.llm_client import GeminiRESTClient
from advisor.market_context import MarketContextProvider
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


def cmd_grade(args: argparse.Namespace, config: AdvisorConfig) -> int:
    now = datetime.now(tz=timezone.utc)
    db = AdvisorDB(config.advisor_db_path)
    try:
        llm = _build_llm_client(config, db)
        parsed = extract_trade_signal(args.text, llm_client=llm)
        norm_sym = normalize_symbol(parsed.symbol or parsed.raw_ticker)
        market = None
        provider = MarketContextProvider(config.calendar_path)
        if norm_sym and parsed.is_trade_signal:
            market = provider.get_symbol_context(norm_sym, now_utc=now)
        core_reader = ReadOnlyCoreReader(config.state_db_path, core_data_dir=config.core_data_dir)
        core_state = core_reader.load_snapshot()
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
        svc = DropBoxBotService(
            config=config,
            db=db,
            bot_client=TelegramBotClient(config.bot_token),
            core_reader=ReadOnlyCoreReader(config.state_db_path, core_data_dir=config.core_data_dir),
            market_provider=MarketContextProvider(config.calendar_path),
            llm_client=_build_llm_client(config, db),
        )
        print("[advisor.bot] Listening for private Drop-Box messages...", flush=True)
        svc.run_forever()
        return 0
    finally:
        db.close()


def cmd_listen(config: AdvisorConfig) -> int:
    db = AdvisorDB(config.advisor_db_path)
    try:
        notifier = TelegramBotClient(config.bot_token) if config.bot_token else None
        processor = TelethonSignalProcessor(
            config=config,
            db=db,
            bot_notifier=notifier,
            core_reader=ReadOnlyCoreReader(config.state_db_path, core_data_dir=config.core_data_dir),
            market_provider=MarketContextProvider(config.calendar_path),
            llm_client=_build_llm_client(config, db),
        )
        print("[advisor.listen] Starting strictly read-only Telethon listener...", flush=True)
        asyncio.run(run_telethon_listener(config, processor))
        return 0
    finally:
        db.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="advisor.cli", description="Read-only Track 3 Advisor CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_grade = sub.add_parser("grade", help="Grade a raw trade signal against v3.2-cta-core")
    p_grade.add_argument("--text", required=True, help="Raw signal text")

    sub.add_parser("status", help="Show read-only core desk and advisor store status")
    sub.add_parser("bot", help="Run private @BotFather Drop-Box long-polling bot")
    sub.add_parser("listen", help="Run strictly read-only Telethon group listener")
    return parser


def main(argv: list[str] | None = None) -> int:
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
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
