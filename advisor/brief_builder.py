from __future__ import annotations

import json
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Any

from engine.strategy.profiles import V32_CTA_CORE_PROFILE

from advisor.config import ict_tz
from advisor.ingestors.telegram_bot import split_telegram_text
from advisor.market_context import MarketContextProvider
from advisor.models import BriefPayload, parse_iso_utc
from advisor.storage import AdvisorDB, ReadOnlyCoreReader


def split_telegram_message(text: str, max_len: int = 3900) -> list[str]:
    """Split a brief into Telegram-safe chunks (<4096 chars) along newline boundaries."""
    return split_telegram_text(text, max_len=max_len)


def _fmt_px(px: float) -> str:
    if px >= 1000:
        return f"${px:,.0f}"
    if px >= 10:
        return f"${px:,.2f}"
    return f"${px:,.4f}"


class PreNycBriefBuilder:
    """Aggregates 19:15 ICT / 12:15 UTC Pre-NYC Session Brief from RO core state + market + 24h intel."""

    def __init__(
        self,
        *,
        db: AdvisorDB,
        core_reader: ReadOnlyCoreReader,
        market_provider: MarketContextProvider,
    ) -> None:
        self.db = db
        self.core_reader = core_reader
        self.market_provider = market_provider

    def build(self, *, now_utc: datetime | None = None) -> BriefPayload:
        now = (now_utc or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
        now_ict = now.astimezone(ict_tz())
        brief_date_ict = now_ict.strftime("%Y-%m-%d")

        core = self.core_reader.load_snapshot()
        macro = self.market_provider.get_macro_evaluation(
            now_utc=now, sentinel_override=core.macro_sentinel_override
        )

        # 1. Header & Macro Gate
        next_ev = macro.get("next_event")
        if isinstance(next_ev, dict):
            next_ev_str = f"{next_ev.get('name')} ({next_ev.get('region')}) in {next_ev.get('hours_until')}h"
        else:
            next_ev_str = "None scheduled"

        lines: list[str] = [
            f"PRE-NYC SESSION BRIEF | {now_ict.strftime('%Y-%m-%d %H:%M ICT')} ({now.strftime('%H:%M UTC')})",
            "============================================",
            f"1) MACRO GATE: {macro.get('regime', 'ALLOW')} ({float(macro.get('size_multiplier', 1.0)):.1f}x) | Next Tier-1: {next_ev_str}",
            "",
        ]

        # 2. Core Engine (v3.2-cta-core) Paper Desk Snapshot (RO)
        open_core = sum(
            1
            for p in core.open_positions
            if p.sleeve == "CTA" and p.symbol in V32_CTA_CORE_PROFILE.core_symbols
        )
        long_heat = (
            sum(p.risk_usdt for p in core.open_positions if p.direction == "LONG") / core.equity_usdt * 100.0
            if core.equity_usdt > 0
            else 0.0
        )
        short_heat = (
            sum(p.risk_usdt for p in core.open_positions if p.direction == "SHORT") / core.equity_usdt * 100.0
            if core.equity_usdt > 0
            else 0.0
        )
        lines.extend(
            [
                f"2) CORE ENGINE ({core.strategy_version} | {core.mode} | {core.source}):",
                f"   Equity: ${core.equity_usdt:,.2f} | Core Slots: {open_core}/{V32_CTA_CORE_PROFILE.max_concurrent} (+{V32_CTA_CORE_PROFILE.priority_burst_slots} BTC/ETH burst)",
                f"   Same-Dir Heat: LONG {long_heat:.2f}% / SHORT {short_heat:.2f}% (cap {V32_CTA_CORE_PROFILE.max_same_dir_heat_pct:.2f}%) | CB Locked: {core.cb_locked}",
            ]
        )
        if core.open_positions:
            for p in core.open_positions:
                upnl_txt = f" | uPnL ${p.unrealized_pnl_usdt:+.2f}" if p.unrealized_pnl_usdt is not None else ""
                lines.append(
                    f"   - {p.symbol} {p.direction} {int(p.leverage)}x | Entry {_fmt_px(p.entry)} | Trail {_fmt_px(p.trail_stop)}{upnl_txt}"
                )
        else:
            lines.append("   - Open Positions: None")
        lines.append("")

        # 3. Core-6 Market Structure (4H + 1H + Funding/OI)
        lines.append("3) CORE-6 STRUCTURE (4H / 1H / Funding / 24h OI):")
        market_snapshots: dict[str, Any] = {}
        for sym in V32_CTA_CORE_PROFILE.core_symbols:
            try:
                snap = self.market_provider.get_symbol_context(sym, now_utc=now)
                market_snapshots[sym] = snap.to_dict()
                oi_txt = f"{snap.oi_change_24h_pct:+.1f}%" if snap.oi_change_24h_pct is not None else "n/a"
                lines.append(
                    f"   - {sym[:-4]}: {_fmt_px(snap.live_price)} ({snap.change_24h_pct:+.2f}%) | "
                    f"4H {snap.trend_4h} | 1H {snap.trend_1h} (RSI {snap.rsi14_1h:.0f}) | "
                    f"fr_z {snap.fr_z:+.2f} | OI {oi_txt}"
                )
            except Exception as exc:
                market_snapshots[sym] = {"error": str(exc)}
                lines.append(f"   - {sym}: unavailable ({exc})")

        pos = core.positioning or {}
        if pos:
            oi_usd = pos.get("total_open_interest_usd")
            basis = pos.get("perp_spot_basis_bps")
            cb_prem = pos.get("coinbase_premium_bps")
            oi_b = f"${float(oi_usd) / 1e9:.2f}B" if oi_usd is not None else "n/a"
            lines.append(
                f"   Multi-Exch: Global OI {oi_b} | Perp-Spot Basis {basis} bps | CB Prem {cb_prem} bps"
            )
        lines.append("")

        # 4. Graded Telegram Signals (Last 24h)
        since_24h = now - timedelta(hours=24)
        recent_sigs = self.db.list_recent_signals(since_24h, now)
        active_cards = self.db.list_active_cards(now)
        grade_counts = Counter(str(r.get("grade", "IGNORED")) for r in recent_sigs)
        reject_reason_counts: Counter[str] = Counter()
        for row in recent_sigs:
            if row.get("grade") == "REJECT":
                for reason in json.loads(row.get("reject_reasons_json") or "[]"):
                    reject_reason_counts[str(reason)] += 1

        lines.append(
            f"4) SIGNALS (24h): PASS={grade_counts['PASS']} | REJECT={grade_counts['REJECT']} | IGNORED={grade_counts['IGNORED']}"
        )
        if active_cards:
            for c in active_cards[:5]:
                lines.append(
                    f"   - PASS {c['symbol']} {c['direction']} {int(c['suggested_leverage'])}x | "
                    f"Ref {_fmt_px(float(c['entry_ref']))} | Stop {_fmt_px(float(c['initial_stop']))}"
                )
        if reject_reason_counts:
            top_rej = ", ".join(f"{k}({v})" for k, v in reject_reason_counts.most_common(4))
            lines.append(f"   Top Rejects: {top_rej}")
        elif not active_cards:
            lines.append("   - No graded setups in the last 24h.")
        lines.append("")

        # 5. Active X / YouTube Intel (Non-Expired)
        active_intel = self.db.list_active_intel(now)
        lines.append(f"5) ACTIVE DROP-BOX INTEL ({len(active_intel)} items):")
        if active_intel:
            for item in active_intel[:8]:
                exp_dt = parse_iso_utc(str(item["expires_at_utc"]))
                hrs_left = max(0.0, (exp_dt - now).total_seconds() / 3600.0)
                levels = ", ".join(json.loads(item.get("key_levels_json") or "[]")) or "none"
                lines.append(
                    f"   - {item['ticker']} | {item['bias']} | {item['timeframe']} | "
                    f"Lvls: {levels} | exp {hrs_left:.0f}h [{item['source_type']}] — {item['summary']}"
                )
        else:
            lines.append("   - No active X/YouTube intel.")

        rendered = "\n".join(lines)
        chunks = tuple(split_telegram_message(rendered, max_len=3900))
        engine_snapshot = {
            "source": core.source,
            "strategy_version": core.strategy_version,
            "equity_usdt": core.equity_usdt,
            "open_positions": [asdict(p) for p in core.open_positions],
            "cb_locked": core.cb_locked,
            "macro": macro,
        }
        return BriefPayload(
            brief_date_ict=brief_date_ict,
            generated_at_utc=now,
            rendered_text=rendered,
            chunks=chunks,
            market_snapshot=market_snapshots,
            engine_snapshot=engine_snapshot,
            included_signal_ids=tuple(int(r["id"]) for r in recent_sigs),
            included_intel_ids=tuple(int(r["id"]) for r in active_intel),
        )
