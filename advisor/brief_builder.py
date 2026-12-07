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

from advisor.config import ict_tz
from advisor.grader import resolve_h1_risk_and_heat
from advisor.ingestors.telegram_bot import split_telegram_text
from advisor.market_context import MarketContextProvider
from advisor.models import BriefPayload, CoreStateSnapshot
from advisor.storage import AdvisorDB, ReadOnlyCoreReader, load_enabled_playbooks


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
) -> str:
    valid = [s for s in market_snapshots.values() if isinstance(s, dict) and "error" not in s]
    if not valid:
        return "NEUTRAL (live market context unavailable)"
    bull_4h = sum(1 for s in valid if s.get("trend_4h") == "BULL")
    bear_4h = sum(1 for s in valid if s.get("trend_4h") == "BEAR")
    total = len(valid)
    basis = positioning.get("perp_spot_basis_bps")
    cb_prem = positioning.get("coinbase_premium_bps")
    flow_notes: list[str] = []
    if isinstance(basis, (int, float)):
        flow_notes.append(f"perp-spot basis {float(basis):+.1f} bps")
    if isinstance(cb_prem, (int, float)):
        flow_notes.append(f"CB prem {float(cb_prem):+.1f} bps")
    flow_str = f" | Flow: {', '.join(flow_notes)}" if flow_notes else ""
    if bear_4h > bull_4h:
        return f"BEARISH ({bear_4h}/{total} Core-6 4H BEAR){flow_str}"
    if bull_4h > bear_4h:
        return f"BULLISH ({bull_4h}/{total} Core-6 4H BULL){flow_str}"
    return f"MIXED / ROTATIONAL ({bull_4h}/{total} BULL vs {bear_4h}/{total} BEAR){flow_str}"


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
        filter_tag = f" [FILTER: {playbook_filter.strip().upper()}]" if playbook_filter and playbook_filter.strip() else ""

        macro = self.market_provider.get_macro_evaluation(
            now_utc=now, sentinel_override=primary_snap.macro_sentinel_override
        )
        next_ev = macro.get("next_event")
        if isinstance(next_ev, dict):
            next_ev_str = f"{next_ev.get('name')} ({next_ev.get('region')}) in {next_ev.get('hours_until')}h"
        else:
            next_ev_str = "None scheduled"

        # Collect Core-6 live snapshots
        market_snapshots: dict[str, dict[str, Any]] = {}
        core6_lines: list[str] = []
        for sym in V32_CTA_CORE_PROFILE.core_symbols:
            try:
                snap = self.market_provider.get_symbol_context(sym, now_utc=now)
                market_snapshots[sym] = snap.to_dict()
                oi_txt = f"{snap.oi_change_24h_pct:+.1f}%" if snap.oi_change_24h_pct is not None else "n/a"
                core6_lines.append(
                    f"   - {sym[:-4]}: {_fmt_px(snap.live_price)} ({snap.change_24h_pct:+.2f}%) | "
                    f"4H {snap.trend_4h} | 1H {snap.trend_1h} (RSI {snap.rsi14_1h:.0f}) | "
                    f"fr_z {snap.fr_z:+.2f} | OI {oi_txt}"
                )
            except Exception as exc:
                market_snapshots[sym] = {"error": str(exc)}
                core6_lines.append(f"   - {sym}: unavailable ({exc})")

        pos = primary_snap.positioning or {}
        pos_line: str | None = None
        if pos:
            oi_usd = pos.get("total_open_interest_usd")
            basis = pos.get("perp_spot_basis_bps")
            cb_prem = pos.get("coinbase_premium_bps")
            oi_b = f"${float(oi_usd) / 1e9:.2f}B" if oi_usd is not None else "n/a"
            pos_line = f"   Multi-Exch: Global OI {oi_b} | Perp-Spot Basis {basis} bps | CB Prem {cb_prem} bps"

        since_24h = now - timedelta(hours=24)
        recent_sigs = self.db.list_recent_signals(since_24h, now)
        grade_counts = Counter(str(r.get("grade", "IGNORED")) for r in recent_sigs)
        reject_reason_counts: Counter[str] = Counter()
        for row in recent_sigs:
            if row.get("grade") == "REJECT":
                for reason in json.loads(row.get("reject_reasons_json") or "[]"):
                    reject_reason_counts[str(reason)] += 1

        # Section 1: Market Analysis
        sec1_lines: list[str] = [
            f"PRE-NYC SESSION BRIEF{filter_tag} | {now_ict.strftime('%Y-%m-%d %H:%M ICT')} ({now.strftime('%H:%M UTC')})",
            "============================================",
            "1. Market Analysis",
            f"   Macro Gate: {macro.get('regime', 'ALLOW')} ({float(macro.get('size_multiplier', 1.0)):.1f}x) | Next Tier-1: {next_ev_str}",
            *core6_lines,
        ]
        if pos_line:
            sec1_lines.append(pos_line)
        sig_line = f"   Signals (24h): PASS={grade_counts['PASS']} | REJECT={grade_counts['REJECT']} | IGNORED={grade_counts['IGNORED']}"
        if reject_reason_counts:
            top_rej = ", ".join(f"{k}({v})" for k, v in reject_reason_counts.most_common(4))
            sig_line += f" | Top Rejects: {top_rej}"
        sec1_lines.append(sig_line)

        # Section 2: The Play (Directional Bias + Live 4H Structural Entry Watch)
        bias_summary = _derive_directional_bias(market_snapshots, pos)
        sec2_lines: list[str] = [
            "2. The Play",
            f"   Primary Bias: {bias_summary}",
            "   Short & Long Entry Watch (Live 4H Structure: EMA50 / EMA150 / Donchian24 / 7d VA):",
        ]
        watch_setups = _select_watch_symbols(market_snapshots)
        if not watch_setups:
            sec2_lines.append("   - Structural watch unavailable (no live 4H snapshots).")
        else:
            for sym, s in watch_setups:
                px = float(s["live_price"])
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

                sec2_lines.append(f"   - {sym[:-4]} ({_fmt_px(px)} | 4H {s['trend_4h']}):")
                sec2_lines.append(
                    f"     SHORT Entry Watch: Fade {_fmt_px(fade_lo)}-{_fmt_px(fade_hi)} (EMA50/VAH/D24H) | Breakdown < {_fmt_px(brk_lvl)} (D24L/VAL close)"
                )
                sec2_lines.append(
                    f"     LONG Entry Watch:  Reclaim 4H close > {_fmt_px(reclaim_lvl)} (EMA50/150) & {_fmt_px(d24_hi)} (D24H)"
                )

        # Section 3: The Plan (Discipline, 4H Close Window & Per-Playbook Capacity / Heat Budgets)
        next_close_utc = _next_4h_close_utc(now)
        next_close_ict = next_close_utc.astimezone(ict_tz())
        mins_to_close = max(0, int((next_close_utc - now).total_seconds() // 60))
        sec3_lines: list[str] = [
            "3. The Plan",
            "   Discipline: Hands-off Chandelier 3*ATR14 trail — never widen initial stops or override automated exits.",
            (
                f"   Next 4H Bar Close: {next_close_utc.strftime('%H:%M UTC')} / {next_close_ict.strftime('%H:%M ICT')} "
                f"(in {mins_to_close}m) | Guardrails: <= 15m bar lag, <= 65 bps adverse quote drift"
            ),
        ]

        pb_snapshots: list[tuple[PlaybookConfig, CoreStateSnapshot, dict[str, Any]]] = []
        if not selected_playbooks:
            sec3_lines.append(
                f"   - No enabled playbook matched '{playbook_filter}'. Available: {', '.join(p.account_key for p in all_playbooks)}"
            )
        else:
            for pb in selected_playbooks:
                snap = primary_snap if pb.account_key == primary_pb.account_key else self._load_snapshot_for(pb, now_utc=now)
                metrics = self._load_metrics_for(pb)
                pb_snapshots.append((pb, snap, metrics))

                eq = float(metrics.get("equity_usdt", snap.equity_usdt) or pb.initial_equity)
                mtm_eq = (
                    float(metrics["mtm_equity_usdt"])
                    if metrics.get("mtm_equity_usdt") is not None
                    else eq
                )
                net_pct = float(
                    metrics.get(
                        "net_return_pct",
                        ((mtm_eq - pb.initial_equity) / pb.initial_equity) * 100.0
                        if pb.initial_equity > 0
                        else 0.0,
                    )
                )
                dd_pct = float(metrics.get("mtm_dd_pct", 0.0))
                soak = str(metrics.get("soak_status", "PASS"))
                open_cnt = len(snap.open_positions)
                long_heat = (
                    sum(p.risk_usdt for p in snap.open_positions if p.direction == "LONG") / eq * 100.0
                    if eq > 0
                    else 0.0
                )
                short_heat = (
                    sum(p.risk_usdt for p in snap.open_positions if p.direction == "SHORT") / eq * 100.0
                    if eq > 0
                    else 0.0
                )
                if pb.strategy_module == "cta_h1_profile":
                    active_risk_pct, heat_cap_pct = resolve_h1_risk_and_heat(snap)
                    slot_cap = f"3 (+1 BTC/ETH burst | {active_risk_pct:.1f}% risk · {snap.h1_tier})"
                else:
                    heat_cap_pct = float(pb.max_same_dir_heat_pct)
                    slot_cap = f"3 ({pb.risk_pct:.1f}% risk · {pb.max_leverage}x max)"
                pool_tag = "Shared Advisor Pool" if pb.shared_advisor_pool else "Pure Automated"
                sec3_lines.append(
                    f"   [{pb.label}] ({pb.account_key} | {pool_tag} | {snap.source})"
                )
                sec3_lines.append(
                    f"     Equity: ${mtm_eq:,.2f} ({net_pct:+.2f}%) | MTM DD: {dd_pct:.2f}% | Soak: {soak} | CB Locked: {snap.cb_locked}"
                )
                sec3_lines.append(
                    f"     Slots: {open_cnt}/{slot_cap} | Heat: LONG {long_heat:.2f}% / SHORT {short_heat:.2f}% (cap {heat_cap_pct:.2f}%)"
                )

        # Section 4: Current Entry (Grouped by Playbook Label)
        sec4_lines: list[str] = ["4. Current Entry"]
        if not pb_snapshots:
            sec4_lines.append("   Flat")
        else:
            for pb, snap, _ in pb_snapshots:
                max_legs = max(1, len(pb.pyramid_weights))
                if not snap.open_positions:
                    sec4_lines.append(f"   [{pb.label}]: Flat")
                    continue
                sec4_lines.append(f"   [{pb.label}] ({len(snap.open_positions)} open):")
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

                    if p.direction == "LONG":
                        locked_gross = (p.trail_stop - p.entry) * p.qty
                    else:
                        locked_gross = (p.entry - p.trail_stop) * p.qty
                    locked_net = locked_gross - (p.notional * pb.fee_rt) + funding_pnl
                    legs_filled = int(getattr(p, "legs_filled", 1) or 1)

                    sec4_lines.append(
                        f"   - [{pb.label}] {p.symbol} {p.direction} {int(p.leverage)}x | Legs {legs_filled}/{max_legs} | "
                        f"Qty {_fmt_qty(p.qty)} | Notional ${p.notional:,.2f} | Margin ${p.margin_allocated_usdt:,.2f}"
                    )
                    sec4_lines.append(
                        f"     Avg Entry {_fmt_px(p.entry)} | Mark {_fmt_px(mark_px)} | uPnL {_fmt_signed_usd(upnl)} "
                        f"(Funding {_fmt_signed_usd(funding_pnl)})"
                    )
                    sec4_lines.append(
                        f"     Trail Stop {_fmt_px(p.trail_stop)} | Locked Floor: Gross {_fmt_signed_usd(locked_gross)} / Net {_fmt_signed_usd(locked_net)}"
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
