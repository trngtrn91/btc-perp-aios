from __future__ import annotations

import inspect
import json
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from engine.strategy.playbooks import PlaybookConfig, default_primary_playbook, match_playbook_filter
from engine.strategy.profiles import V32_CTA_CORE_PROFILE

from advisor.analytics import build_attribution_summary
from advisor.config import ict_tz
from advisor.grader import resolve_h1_risk_and_heat
from advisor.ingestors.telegram_bot import split_telegram_text
from advisor.market_context import MarketContextProvider
from advisor.models import BriefPayload, CoreStateSnapshot
from advisor.storage import ADVISOR_SIDE_FRICTION, AdvisorDB, ReadOnlyCoreReader, load_enabled_playbooks

DIVIDER = "━━━━━━━━━━━━━━━━━━━━"


def split_telegram_message(text: str, max_len: int = 3900) -> list[str]:
    """Split a brief into Telegram-safe chunks (<4096 chars) along \\n\\n / newline boundaries."""
    return split_telegram_text(text, max_len=max_len)


def _fmt_px(px: float) -> str:
    if px >= 1000:
        return f"${px:,.0f}"
    if px >= 10:
        return f"${px:,.2f}"
    return f"${px:,.4f}"


def _fmt_signed_usd(val: float) -> str:
    sign = "+" if val >= 0 else "-"
    return f"{sign}${abs(val):,.2f}"


def _fmt_qty(qty: float) -> str:
    if qty >= 100:
        return f"{qty:,.2f}"
    if qty >= 1:
        return f"{qty:,.3f}"
    return f"{qty:,.4f}"


def _next_4h_close_utc(now_utc: datetime) -> datetime:
    base = now_utc.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    next_hour = ((base.hour // 4) + 1) * 4
    if next_hour >= 24:
        return (base + timedelta(days=1)).replace(hour=0)
    return base.replace(hour=next_hour)


def _select_watch_symbols(market_snapshots: dict[str, dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    valid = [
        (sym, snap)
        for sym, snap in market_snapshots.items()
        if isinstance(snap, dict) and "error" not in snap and float(snap.get("live_price") or 0.0) > 0.0
    ]
    if not valid:
        return []
    priority = [item for item in valid if item[0] in ("BTCUSDT", "ETHUSDT")]
    rest = sorted(
        (item for item in valid if item[0] not in ("BTCUSDT", "ETHUSDT")),
        key=lambda kv: abs(float(kv[1].get("change_24h_pct") or 0.0)),
        reverse=True,
    )
    return (priority + rest)[:3]


def _derive_directional_bias(
    market_snapshots: dict[str, dict[str, Any]],
    positioning: dict[str, Any],
) -> tuple[str, int, int, int]:
    valid = [s for s in market_snapshots.values() if isinstance(s, dict) and "error" not in s]
    if not valid:
        return "NEUTRAL (live market context unavailable)", 0, 0, 0
    bull_4h = sum(1 for s in valid if s.get("trend_4h") == "BULL")
    bear_4h = sum(1 for s in valid if s.get("trend_4h") == "BEAR")
    total = len(valid)
    basis = positioning.get("perp_spot_basis_bps")
    cb_prem = positioning.get("coinbase_premium_bps")
    flow_notes: list[str] = []
    if isinstance(basis, (int, float)):
        flow_notes.append(f"Basis {float(basis):+.1f} bps")
    if isinstance(cb_prem, (int, float)):
        flow_notes.append(f"CB {float(cb_prem):+.1f} bps")
    flow_str = f" · {', '.join(flow_notes)}" if flow_notes else ""
    if bear_4h > bull_4h:
        return f"BEARISH ({bear_4h}/{total} Core-6 4H BEAR){flow_str}", bull_4h, bear_4h, total
    if bull_4h > bear_4h:
        return f"BULLISH ({bull_4h}/{total} Core-6 4H BULL){flow_str}", bull_4h, bear_4h, total
    return f"MIXED / ROTATIONAL ({bull_4h}/{total} BULL vs {bear_4h}/{total} BEAR){flow_str}", bull_4h, bear_4h, total


class PreNycBriefBuilder:
    """Aggregates 19:15 ICT / 12:15 UTC Pre-NYC Session Brief across configured Playbooks."""

    def __init__(
        self,
        *,
        db: AdvisorDB,
        core_reader: ReadOnlyCoreReader,
        market_provider: MarketContextProvider,
        repo_root: Path | None = None,
    ) -> None:
        self.db = db
        self.core_reader = core_reader
        self.market_provider = market_provider
        self.repo_root = repo_root

    def _load_snapshot_for(self, pb: PlaybookConfig, *, now_utc: datetime) -> CoreStateSnapshot:
        fn = self.core_reader.load_snapshot
        params = inspect.signature(fn).parameters
        if "account_key" in params:
            if "default_equity" in params:
                return fn(account_key=pb.account_key, now_utc=now_utc, default_equity=pb.initial_equity)
            return fn(account_key=pb.account_key, now_utc=now_utc)
        return fn()

    def _load_metrics_for(self, pb: PlaybookConfig) -> dict[str, Any]:
        if hasattr(self.core_reader, "load_playbook_telemetry"):
            return self.core_reader.load_playbook_telemetry(pb.account_key, initial_equity=pb.initial_equity)
        return {}

    def build(
        self,
        *,
        now_utc: datetime | None = None,
        playbook_filter: str | None = None,
        persist: bool = False,
        on_demand: bool = False,
    ) -> BriefPayload:
        _ = persist  # build() is always side-effect-free; scheduler.run_brief_once controls persistence
        now = (now_utc or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
        now_ict = now.astimezone(ict_tz())
        brief_date_ict = now_ict.strftime("%Y-%m-%d")

        supports_multi = "account_key" in inspect.signature(self.core_reader.load_snapshot).parameters
        all_playbooks = load_enabled_playbooks(self.repo_root) if supports_multi else (default_primary_playbook(),)
        primary_pb = next((p for p in all_playbooks if p.is_primary), all_playbooks[0])
        primary_snap = self._load_snapshot_for(primary_pb, now_utc=now)

        selected_playbooks = match_playbook_filter(all_playbooks, playbook_filter)
        filter_suffix = (
            f" · Filter: {playbook_filter.strip().upper()}"
            if playbook_filter and playbook_filter.strip()
            else ""
        )

        macro = self.market_provider.get_macro_evaluation(
            now_utc=now, sentinel_override=primary_snap.macro_sentinel_override
        )
        next_ev = macro.get("next_event")
        if isinstance(next_ev, dict):
            next_ev_str = f"{next_ev.get('name')} ({next_ev.get('region')}) in {next_ev.get('hours_until')}h"
        else:
            next_ev_str = "None scheduled"

        calendar_warning_line: str | None = None
        if hasattr(self.market_provider, "calendar_coverage_days"):
            days_left, max_cal_date = self.market_provider.calendar_coverage_days(now)
            if days_left is None:
                calendar_warning_line = (
                    "  ↳ ⚠️ Macro calendar coverage missing/empty — refresh config/macro_calendar.json"
                )
            elif days_left < 0.0:
                calendar_warning_line = (
                    f"  ↳ ⚠️ Macro calendar coverage expired ({max_cal_date}) — refresh config/macro_calendar.json"
                )
            elif days_left < 14.0:
                calendar_warning_line = (
                    f"  ↳ ⚠️ Macro calendar coverage expires in {int(days_left)}d ({max_cal_date}) — refresh config/macro_calendar.json"
                )

        # Collect Core-6 live snapshots
        market_snapshots: dict[str, dict[str, Any]] = {}
        valid_snaps: list[tuple[str, dict[str, Any]]] = []
        failed_syms: list[str] = []
        for sym in V32_CTA_CORE_PROFILE.core_symbols:
            try:
                snap = self.market_provider.get_symbol_context(sym, now_utc=now)
                snap_dict = snap.to_dict()
                market_snapshots[sym] = snap_dict
                valid_snaps.append((sym, snap_dict))
            except Exception as exc:
                market_snapshots[sym] = {"error": str(exc)}
                failed_syms.append(sym)

        if valid_snaps:
            b4 = sum(1 for _, s in valid_snaps if s.get("trend_4h") == "BULL")
            r4 = sum(1 for _, s in valid_snaps if s.get("trend_4h") == "BEAR")
            b1 = sum(1 for _, s in valid_snaps if s.get("trend_1h") == "BULL")
            r1 = sum(1 for _, s in valid_snaps if s.get("trend_1h") == "BEAR")
            rsis = [float(s.get("rsi14_1h", 50.0)) for _, s in valid_snaps]
            trend_summary = (
                f"4H {b4} BULL/{r4} BEAR · 1H {b1} BULL/{r1} BEAR (RSI {min(rsis):.0f}–{max(rsis):.0f})"
            )
            short_cov = [
                f"{sym[:-4]} ({float(s.get('change_24h_pct') or 0.0):+.1f}%)"
                for sym, s in valid_snaps
                if float(s.get("change_24h_pct") or 0.0) > 0.0
                and s.get("oi_change_24h_pct") is not None
                and float(s["oi_change_24h_pct"]) < 0.0
            ]
            longs_reb = [
                f"{sym[:-4]} ({float(s.get('change_24h_pct') or 0.0):+.1f}%)"
                for sym, s in valid_snaps
                if float(s.get("change_24h_pct") or 0.0) > 0.0
                and s.get("oi_change_24h_pct") is not None
                and float(s["oi_change_24h_pct"]) > 0.0
            ]
        else:
            trend_summary = "Unavailable (live Core-6 market data offline)"
            short_cov = []
            longs_reb = []

        pos = primary_snap.positioning or {}
        oi_usd = pos.get("total_open_interest_usd")
        basis_raw = pos.get("perp_spot_basis_bps")
        cb_prem_raw = pos.get("coinbase_premium_bps")
        oi_b = f"${float(oi_usd) / 1e9:.2f}B" if isinstance(oi_usd, (int, float)) else "n/a"
        basis_str = f"{float(basis_raw):+.1f} bps" if isinstance(basis_raw, (int, float)) else "n/a"
        cb_prem_str = f"{float(cb_prem_raw):+.1f} bps" if isinstance(cb_prem_raw, (int, float)) else "n/a"
        if isinstance(basis_raw, (int, float)):
            flow_summary = "Perp discount (spot-led)" if float(basis_raw) < 0 else "Perp premium (leveraged bid)"
        else:
            flow_summary = "Positioning snapshot limited"

        since_24h = now - timedelta(hours=24)
        recent_sigs = self.db.list_recent_signals(since_24h, now)
        grade_counts = Counter(str(r.get("grade", "IGNORED")) for r in recent_sigs)
        reject_reason_counts: Counter[str] = Counter()
        for row in recent_sigs:
            if row.get("grade") == "REJECT":
                for reason in json.loads(row.get("reject_reasons_json") or "[]"):
                    reject_reason_counts[str(reason)] += 1
        top_rej = (
            ", ".join(f"{k} ({v})" for k, v in reject_reason_counts.most_common(3))
            if reject_reason_counts
            else "no rejections"
        )

        # Header + Section 1: Market Analysis
        header_title = (
            f"📊 ON-DEMAND REPORT · {now_ict.strftime('%Y-%m-%d %H:%M')} ICT"
            if on_demand
            else f"📊 PRE-NYC BRIEF · {now_ict.strftime('%Y-%m-%d %H:%M')} ICT"
        )
        sec1_lines: list[str] = [
            header_title,
            f"Engine: {primary_pb.account_key} ({primary_snap.mode} · {primary_snap.h1_tier}){filter_suffix}",
            "",
            DIVIDER,
            "1. MARKET ANALYSIS",
            DIVIDER,
            f"• Macro Gate: {macro.get('regime', 'ALLOW')} ({float(macro.get('size_multiplier', 1.0)):.1f}x)",
            f"  ↳ Next Tier-1: {next_ev_str}",
        ]
        if calendar_warning_line:
            sec1_lines.append(calendar_warning_line)
        sec1_lines.append(f"• Trend (Core-6): {trend_summary}")
        if failed_syms:
            sec1_lines.append(f"  ↳ Unavailable: {', '.join(failed_syms)}")
        sec1_lines.extend(
            [
                f"• Spot vs. Perp ({oi_b} OI): {flow_summary}",
                f"  ↳ Basis: {basis_str}",
                f"  ↳ CB Prem: {cb_prem_str}",
                f"  ↳ Short-Covering: {', '.join(short_cov) if short_cov else 'None'}",
                f"  ↳ Longs Rebuilding: {', '.join(longs_reb) if longs_reb else 'None'}",
                f"• 24h Signal Filter: {grade_counts['PASS']} PASS / {grade_counts['REJECT']} REJECT ({top_rej})",
            ]
        )
        try:
            attr = build_attribution_summary(self.db)
            attr_parts: list[str] = []
            top_closed_src = next((s for s in attr["sources"] if s["closed_trades"] > 0), None)
            if top_closed_src is not None:
                pnl_v = float(top_closed_src["net_pnl_usdt"])
                pnl_s = f"{'+' if pnl_v >= 0 else '-'}${abs(pnl_v):,.0f}"
                attr_parts.append(
                    f"Top source {top_closed_src['source_name']} ({pnl_s}, {top_closed_src['win_rate_pct']:.0f}%W)"
                )
            top_eval_gate = next((g for g in attr["gates"] if g["evaluated_24h_count"] > 0), None)
            if top_eval_gate is not None:
                attr_parts.append(
                    f"Gate {top_eval_gate['reason_code']} 24h {top_eval_gate['avg_24h_r']:+.2f}R"
                )
            if attr_parts:
                sec1_lines.append(f"  ↳ Attribution: {' · '.join(attr_parts)}")
        except Exception as exc:
            print(f"[advisor.brief_builder] attribution summary error: {exc}", flush=True)

        # Section 2: The Play (Directional Bias + Stacked Coin Cards)
        bias_summary, bull_4h, bear_4h, total_valid = _derive_directional_bias(market_snapshots, pos)
        if total_valid == 0:
            longs_status = "LOCKED — market data unavailable"
        elif bear_4h > bull_4h:
            longs_status = "LOCKED — require 4H close > EMA50/150"
        elif bull_4h > bear_4h:
            longs_status = f"ACTIVE — {bull_4h}/{total_valid} Core-6 4H EMA50 > EMA150"
        else:
            longs_status = "SELECTIVE — 4H close > EMA50/150 required"

        sec2_lines: list[str] = [
            DIVIDER,
            "2. THE PLAY",
            DIVIDER,
            f"• Bias: {bias_summary} · 4H close discipline only",
            f"• Longs: {longs_status}",
        ]
        watch_setups = _select_watch_symbols(market_snapshots)
        if not watch_setups:
            sec2_lines.append("• Focus Setups: Unavailable (no live 4H snapshots)")
        else:
            for sym, s in watch_setups:
                px = float(s["live_price"])
                chg_pct = float(s.get("change_24h_pct") or 0.0)
                ema50 = float(s["ema50_4h"])
                ema150 = float(s["ema150_4h"])
                atr_pct = float(s.get("atr14_4h_pct") or 1.5)
                d24_hi = (
                    float(s["donchian24_high"])
                    if s.get("donchian24_high") is not None
                    else max(px, ema50, ema150) * (1.0 + (2.0 * atr_pct / 100.0))
                )
                d24_lo = (
                    float(s["donchian24_low"])
                    if s.get("donchian24_low") is not None
                    else min(px, ema50, ema150) * (1.0 - (2.0 * atr_pct / 100.0))
                )
                vah = float(s["vah_7d"]) if s.get("vah_7d") is not None else (ema50 + d24_hi) / 2.0
                val = float(s["val_7d"]) if s.get("val_7d") is not None else (ema50 + d24_lo) / 2.0

                fade_lo = min(ema50, vah)
                fade_hi = max(ema50, vah, d24_hi)
                brk_lvl = min(d24_lo, val)
                reclaim_lvl = max(ema50, ema150)
                setup_driver = f"4H {s['trend_4h']} · 1H {s['trend_1h']} (RSI {float(s.get('rsi14_1h', 50.0)):.0f})"

                sec2_lines.append("")
                sec2_lines.append(f"▸ {sym} · {_fmt_px(px)} ({chg_pct:+.2f}%) — {setup_driver}")
                sec2_lines.append(f"  • Short Fade: {_fmt_px(fade_lo)} – {_fmt_px(fade_hi)} (EMA50 / VAH / D24H)")
                sec2_lines.append(f"  • Short Break: 4H Close < {_fmt_px(brk_lvl)} (D24L / VAL)")
                sec2_lines.append(f"  • Long Reclaim: 4H Close > {_fmt_px(reclaim_lvl)} (EMA50/150)")

        # Section 3: The Plan (Discipline, 4H Close Window & Per-Playbook Capacity / Heat Budgets)
        next_close_utc = _next_4h_close_utc(now)
        next_close_ict = next_close_utc.astimezone(ict_tz())
        sec3_lines: list[str] = [
            DIVIDER,
            "3. THE PLAN",
            DIVIDER,
            "• Active Trails: Hands-off — let Chandelier stops manage exits",
            (
                f"• Next Entry Window: {next_close_ict.strftime('%H:%M')} ICT "
                f"({next_close_utc.strftime('%H:%M')} UTC) 4H close (≤15m lag, ≤65 bps drift)"
            ),
            "• Risk & Capacity:",
        ]

        advisor_open_list = (
            self.db.list_open_paper_positions() if hasattr(self.db, "list_open_paper_positions") else []
        )
        advisor_realized = (
            float(self.db.sum_advisor_realized_pnl()) if hasattr(self.db, "sum_advisor_realized_pnl") else 0.0
        )

        pb_snapshots: list[tuple[PlaybookConfig, CoreStateSnapshot, dict[str, Any]]] = []
        if not selected_playbooks:
            sec3_lines.append(
                f"  • No enabled playbook matched '{playbook_filter}'. Available: {', '.join(p.account_key for p in all_playbooks)}"
            )
        else:
            for pb in selected_playbooks:
                snap = primary_snap if pb.account_key == primary_pb.account_key else self._load_snapshot_for(pb, now_utc=now)
                metrics = self._load_metrics_for(pb)
                pb_snapshots.append((pb, snap, metrics))

                base_eq = float(metrics.get("equity_usdt", snap.equity_usdt) or pb.initial_equity)
                closed_eq = base_eq + (advisor_realized if pb.shared_advisor_pool else 0.0)
                closed_ret_pct = (
                    ((closed_eq - pb.initial_equity) / pb.initial_equity) * 100.0
                    if pb.initial_equity > 0
                    else 0.0
                )
                dd_pct = float(metrics.get("mtm_dd_pct", 0.0))
                pool_adv_open = advisor_open_list if pb.shared_advisor_pool else []
                open_cnt = len(snap.open_positions) + len(pool_adv_open)
                long_risk = sum(p.risk_usdt for p in snap.open_positions if p.direction == "LONG") + sum(
                    float(p.get("risk_usdt", 0.0) or 0.0)
                    for p in pool_adv_open
                    if str(p.get("direction", "")).upper() == "LONG"
                )
                short_risk = sum(p.risk_usdt for p in snap.open_positions if p.direction == "SHORT") + sum(
                    float(p.get("risk_usdt", 0.0) or 0.0)
                    for p in pool_adv_open
                    if str(p.get("direction", "")).upper() == "SHORT"
                )
                long_heat = (long_risk / closed_eq * 100.0) if closed_eq > 0 else 0.0
                short_heat = (short_risk / closed_eq * 100.0) if closed_eq > 0 else 0.0
                max_used = max(long_heat, short_heat)

                if pb.strategy_module == "cta_h1_profile":
                    active_risk_pct, heat_cap_pct = resolve_h1_risk_and_heat(snap)
                    tier_tag = f"{snap.h1_tier} · {active_risk_pct:.1f}% risk"
                    slot_note = "+1 BTC/ETH burst"
                else:
                    heat_cap_pct = float(pb.max_same_dir_heat_pct)
                    tier_tag = f"{pb.risk_pct:.1f}% risk · {pb.max_leverage}x max"
                    slot_note = "pure automated"

                sec3_lines.append(f"▸ {pb.label} ({tier_tag})")
                sec3_lines.append(f"  • Closed Equity: ${closed_eq:,.2f} ({closed_ret_pct:+.2f}%) · DD {dd_pct:.2f}%")
                sec3_lines.append(
                    f"  • Heat: {max_used:.2f}% / {heat_cap_pct:.2f}% cap (L {long_heat:.2f}% · S {short_heat:.2f}%)"
                )
                sec3_lines.append(f"  • Slots: {open_cnt}/3 open ({slot_note})")

        # Section 4: Current Entry (Grouped by Playbook Label)
        sec4_lines: list[str] = [DIVIDER, "4. CURRENT ENTRY", DIVIDER]
        if not pb_snapshots:
            sec4_lines.append("• Flat")
        else:
            show_advisor_group = False
            for pb, snap, metrics in pb_snapshots:
                max_legs = max(1, len(pb.pyramid_weights))
                base_eq = float(metrics.get("equity_usdt", snap.equity_usdt) or pb.initial_equity)
                closed_eq = base_eq + (advisor_realized if pb.shared_advisor_pool else 0.0)
                core_margin = sum(float(p.margin_allocated_usdt) for p in snap.open_positions)
                adv_margin = (
                    sum(float(p.get("margin_allocated_usdt", 0.0) or 0.0) for p in advisor_open_list)
                    if pb.shared_advisor_pool
                    else 0.0
                )
                if pb.shared_advisor_pool and advisor_open_list:
                    show_advisor_group = True

                sec4_lines.append(f"▸ [{pb.label}]")
                if not snap.open_positions:
                    avail = max(0.0, closed_eq - core_margin - adv_margin)
                    open_slots = len(advisor_open_list) if pb.shared_advisor_pool else 0
                    sec4_lines.append(f"  • Flat — {open_slots}/3 slots open (${avail:,.2f} available)")
                    continue

                for p in snap.open_positions:
                    mkt_px = (market_snapshots.get(p.symbol) or {}).get("live_price")
                    mark_px = float(mkt_px) if mkt_px is not None else float(p.mark_price or p.entry)
                    funding_pnl = float(getattr(p, "funding_pnl", 0.0) or 0.0)
                    if mkt_px is not None:
                        gross_u = (mark_px - p.entry) * p.qty if p.direction == "LONG" else (p.entry - mark_px) * p.qty
                        upnl = gross_u - (p.notional * pb.fee_rt) + funding_pnl
                    elif p.unrealized_pnl_usdt is not None:
                        upnl = float(p.unrealized_pnl_usdt)
                    else:
                        gross_u = (mark_px - p.entry) * p.qty if p.direction == "LONG" else (p.entry - mark_px) * p.qty
                        upnl = gross_u - (p.notional * pb.fee_rt) + funding_pnl

                    roe_pct = (
                        (upnl / p.margin_allocated_usdt) * 100.0
                        if p.margin_allocated_usdt > 0
                        else 0.0
                    )
                    if p.direction == "LONG":
                        locked_gross = (p.trail_stop - p.entry) * p.qty
                        buf_pct = ((mark_px - p.trail_stop) / mark_px) * 100.0 if mark_px > 0 else 0.0
                    else:
                        locked_gross = (p.entry - p.trail_stop) * p.qty
                        buf_pct = ((p.trail_stop - mark_px) / mark_px) * 100.0 if mark_px > 0 else 0.0
                    locked_net = locked_gross - (p.notional * pb.fee_rt) + funding_pnl
                    legs_filled = int(getattr(p, "legs_filled", 1) or 1)
                    base_asset = p.symbol[:-4] if p.symbol.endswith("USDT") else p.symbol

                    sec4_lines.append(f"  {p.symbol} {p.direction} · {int(p.leverage)}x ({legs_filled}/{max_legs} Legs)")
                    sec4_lines.append(f"  • Avg Entry: {_fmt_px(p.entry)}")
                    sec4_lines.append(
                        f"  • Mark / uPnL: {_fmt_px(mark_px)} · {_fmt_signed_usd(upnl)} ({roe_pct:+.1f}% ROE · Fund {_fmt_signed_usd(funding_pnl)})"
                    )
                    sec4_lines.append(
                        f"  • Size / Margin: {_fmt_qty(p.qty)} {base_asset} (${p.notional:,.2f}) · ${p.margin_allocated_usdt:,.2f} margin"
                    )
                    sec4_lines.append(
                        f"  • Trail Stop: {_fmt_px(p.trail_stop)} ({buf_pct:.2f}% buf · Locked {_fmt_signed_usd(locked_gross)} / {_fmt_signed_usd(locked_net)} net)"
                    )

            if show_advisor_group:
                sec4_lines.append("▸ [ADVISOR]")
                for ap in advisor_open_list:
                    sym = str(ap["symbol"]).upper()
                    direction = str(ap["direction"]).upper()
                    entry = float(ap["entry_price"])
                    qty = float(ap["qty"])
                    notional = float(ap["notional_usdt"])
                    margin = float(ap["margin_allocated_usdt"])
                    trail = float(ap.get("trail_stop") or ap["initial_stop"])
                    lev = int(round(float(ap.get("leverage", 5.0) or 5.0)))
                    legs_filled = int(ap.get("legs_filled", 1) or 1)
                    fees_paid = float(ap.get("fees_paid_usdt", 0.0) or 0.0)
                    funding_paid = float(ap.get("funding_paid_usdt", 0.0) or 0.0)
                    mkt_px = (market_snapshots.get(sym) or {}).get("live_price")
                    mark_px = float(mkt_px) if mkt_px is not None else entry
                    gross_u = (mark_px - entry) * qty if direction == "LONG" else (entry - mark_px) * qty
                    est_exit_fee = mark_px * qty * ADVISOR_SIDE_FRICTION
                    upnl = gross_u - fees_paid - est_exit_fee - funding_paid
                    roe_pct = (upnl / margin * 100.0) if margin > 0 else 0.0
                    if direction == "LONG":
                        locked_gross = (trail - entry) * qty
                        buf_pct = ((mark_px - trail) / mark_px) * 100.0 if mark_px > 0 else 0.0
                    else:
                        locked_gross = (entry - trail) * qty
                        buf_pct = ((trail - mark_px) / mark_px) * 100.0 if mark_px > 0 else 0.0
                    locked_net = locked_gross - fees_paid - (trail * qty * ADVISOR_SIDE_FRICTION) - funding_paid
                    base_asset = sym[:-4] if sym.endswith("USDT") else sym
                    fund_suffix = f" · Fund {_fmt_signed_usd(-funding_paid)}" if abs(funding_paid) >= 0.01 else ""

                    sec4_lines.append(f"  {sym} {direction} · {lev}x ({legs_filled}/3 Legs)")
                    sec4_lines.append(f"  • Avg Entry: {_fmt_px(entry)}")
                    sec4_lines.append(
                        f"  • Mark / uPnL: {_fmt_px(mark_px)} · {_fmt_signed_usd(upnl)} ({roe_pct:+.1f}% ROE{fund_suffix})"
                    )
                    sec4_lines.append(
                        f"  • Size / Margin: {_fmt_qty(qty)} {base_asset} (${notional:,.2f}) · ${margin:,.2f} margin"
                    )
                    sec4_lines.append(
                        f"  • Trail Stop: {_fmt_px(trail)} ({buf_pct:.2f}% buf · Locked {_fmt_signed_usd(locked_gross)} / {_fmt_signed_usd(locked_net)} net)"
                    )

        rendered = "\n\n".join(
            [
                "\n".join(sec1_lines),
                "\n".join(sec2_lines),
                "\n".join(sec3_lines),
                "\n".join(sec4_lines),
            ]
        )
        chunks = tuple(split_telegram_message(rendered, max_len=3900))
        engine_snapshot = {
            "source": primary_snap.source,
            "strategy_version": primary_snap.strategy_version,
            "equity_usdt": primary_snap.equity_usdt,
            "open_positions": [asdict(p) for p in primary_snap.open_positions],
            "cb_locked": primary_snap.cb_locked,
            "playbooks": [
                {
                    "account_key": pb.account_key,
                    "label": pb.label,
                    "equity_usdt": float(m.get("equity_usdt", s.equity_usdt) or pb.initial_equity),
                    "open_positions_count": len(s.open_positions),
                }
                for pb, s, m in pb_snapshots
            ],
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
            included_intel_ids=(),
        )
