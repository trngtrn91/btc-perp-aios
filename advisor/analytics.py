from __future__ import annotations

import json
import math
import urllib.error
from collections import defaultdict
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from typing import Any

from engine.models import Candle
from engine.providers.binance_rest import fetch_klines

from advisor.models import parse_iso_utc, to_iso_utc
from advisor.storage import AdvisorDB

HOUR_24_MS = 24 * 60 * 60 * 1000
HOUR_72_MS = 72 * 60 * 60 * 1000
COUNTERFACTUAL_DIVIDER = "━━━━━━━━━━━━━━━━━━━━"


def _parse_pos_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if math.isfinite(val) and val > 0.0 else None


def _resolve_entry_and_stop(row: dict[str, Any]) -> tuple[float | None, float | None]:
    parsed: dict[str, Any] = {}
    snap: dict[str, Any] = {}
    try:
        parsed = json.loads(str(row.get("parsed_json") or "{}"))
    except Exception:
        parsed = {}
    try:
        snap = json.loads(str(row.get("market_snapshot_json") or "{}"))
    except Exception:
        snap = {}

    e_lo = _parse_pos_float(parsed.get("entry_low"))
    e_hi = _parse_pos_float(parsed.get("entry_high"))
    if e_lo is not None and e_hi is not None:
        entry_ref: float | None = 0.5 * (e_lo + e_hi)
    elif e_lo is not None:
        entry_ref = e_lo
    elif e_hi is not None:
        entry_ref = e_hi
    else:
        entry_ref = _parse_pos_float(snap.get("live_price") or snap.get("mark_price"))

    raw_sl = _parse_pos_float(parsed.get("stop_loss"))
    direction = str(row.get("direction") or "").upper()
    if entry_ref is not None and raw_sl is not None:
        valid_side = (
            (direction == "LONG" and raw_sl < entry_ref)
            or (direction == "SHORT" and raw_sl > entry_ref)
        )
        initial_stop = raw_sl if valid_side else None
    else:
        initial_stop = None
    return entry_ref, initial_stop


def evaluate_signal_window(
    direction: str,
    *,
    entry_ref: float,
    initial_stop: float | None,
    bars: Sequence[Candle],
    created_ms: int,
    horizon_ms: int,
) -> tuple[float | None, float | None, str | None]:
    """Deterministically score a directional setup over [created_ms, created_ms + horizon_ms]."""
    dir_u = str(direction).upper()
    if dir_u not in ("LONG", "SHORT") or entry_ref <= 0.0:
        return None, None, None

    target_end_ms = created_ms + horizon_ms
    window_bars = sorted(
        [b for b in bars if int(b.close_time_ms) > created_ms and int(b.open_time_ms) < target_end_ms],
        key=lambda b: int(b.open_time_ms),
    )
    if not window_bars:
        return None, None, None

    has_valid_sl = (
        initial_stop is not None
        and math.isfinite(initial_stop)
        and initial_stop > 0.0
        and ((dir_u == "LONG" and initial_stop < entry_ref) or (dir_u == "SHORT" and initial_stop > entry_ref))
    )
    risk_dist = abs(entry_ref - float(initial_stop)) if has_valid_sl else (0.02 * entry_ref)
    if risk_dist <= 0.0:
        return None, None, None

    if has_valid_sl:
        sl_px = float(initial_stop)
        for bar in window_bars:
            if int(bar.close_time_ms) > target_end_ms:
                break
            if dir_u == "LONG" and float(bar.low) <= sl_px:
                return round(sl_px, 6), -1.0, "STOPPED"
            if dir_u == "SHORT" and float(bar.high) >= sl_px:
                return round(sl_px, 6), -1.0, "STOPPED"

    # Evaluate close at horizon (prefer latest closed bar <= target_end_ms; fallback first bar covering target_end_ms)
    closed_in_window = [b for b in window_bars if int(b.close_time_ms) <= target_end_ms]
    ref_bar = closed_in_window[-1] if closed_in_window else window_bars[0]
    exit_px = float(ref_bar.close)
    signed_move = (exit_px - entry_ref) if dir_u == "LONG" else (entry_ref - exit_px)
    r_mult = signed_move / risk_dist
    outcome = "WIN" if r_mult > 0.0 else "LOSS"
    return round(exit_px, 6), round(r_mult, 3), outcome


class CounterfactualEvaluator:
    """Rate-limited background scorer for REJECT signals over 24h and 72h horizons."""

    def __init__(
        self,
        *,
        db: AdvisorDB,
        klines_fetcher: Callable[..., Sequence[Candle]] = fetch_klines,
        eval_interval_sec: float = 900.0,
        max_batch: int = 5,
        retry_cooldown_sec: float = 300.0,
    ) -> None:
        self.db = db
        self._fetch_klines = klines_fetcher
        self._eval_interval_sec = max(0.0, float(eval_interval_sec))
        self._max_batch = max(1, int(max_batch))
        self._retry_cooldown_sec = max(0.0, float(retry_cooldown_sec))
        self._last_run_utc: datetime | None = None
        self._error_ts_by_symbol: dict[str, float] = {}

    def evaluate_due(
        self,
        *,
        now_utc: datetime | None = None,
        force: bool = False,
    ) -> int:
        now = (now_utc or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
        if (
            not force
            and self._last_run_utc is not None
            and (now - self._last_run_utc).total_seconds() < self._eval_interval_sec
        ):
            return 0
        self._last_run_utc = now

        pending = self.db.list_pending_counterfactual_signals(
            now_utc=now, limit=max(25, self._max_batch * 5)
        )
        if not pending:
            return 0

        now_sec = now.timestamp()
        now_ms = int(now_sec * 1000)
        by_symbol: dict[str, list[dict[str, Any]]] = defaultdict(list)
        evaluated = 0

        for row in pending:
            sym = str(row.get("symbol") or "").upper().strip()
            entry_ref, initial_stop = _resolve_entry_and_stop(row)
            if not sym or entry_ref is None:
                self.db.upsert_signal_counterfactual(
                    {
                        "signal_id": int(row["signal_id"]),
                        "symbol": sym or "UNKNOWN",
                        "direction": str(row["direction"]),
                        "entry_ref": 0.0,
                        "initial_stop": None,
                        "reject_reasons_json": str(row.get("reject_reasons_json") or "[]"),
                        "signal_created_at_utc": str(row["created_at_utc"]),
                        "status": "SKIPPED",
                        "skip_reason": "NO_ENTRY_REF",
                        "evaluated_at_utc": to_iso_utc(now),
                    }
                )
                evaluated += 1
                continue
            row["_entry_ref"] = entry_ref
            row["_initial_stop"] = initial_stop
            by_symbol[sym].append(row)
            if sum(len(v) for v in by_symbol.values()) + evaluated >= self._max_batch:
                break

        for sym, rows in sorted(by_symbol.items()):
            last_err = self._error_ts_by_symbol.get(sym)
            if not force and last_err is not None and (now_sec - last_err) < self._retry_cooldown_sec:
                continue
            try:
                min_created_dt = min(parse_iso_utc(str(r["created_at_utc"])) for r in rows)
                days_needed = max(4, int((now - min_created_dt).total_seconds() / 86400.0) + 2)
                raw_bars = list(
                    self._fetch_klines(sym, "4h", days=days_needed, market="perp", end_time_ms=now_ms)
                )
            except Exception as exc:
                is_perm_invalid = (
                    isinstance(exc, urllib.error.HTTPError) and exc.code in (400, 404)
                ) or any(
                    tok in str(exc).lower()
                    for tok in ("invalid symbol", "http error 400", "http 400", "http 404")
                )
                if is_perm_invalid:
                    for row in rows:
                        self.db.upsert_signal_counterfactual(
                            {
                                "signal_id": int(row["signal_id"]),
                                "symbol": sym,
                                "direction": str(row["direction"]),
                                "entry_ref": float(row["_entry_ref"]),
                                "initial_stop": row["_initial_stop"],
                                "reject_reasons_json": str(row.get("reject_reasons_json") or "[]"),
                                "signal_created_at_utc": str(row["created_at_utc"]),
                                "status": "SKIPPED",
                                "skip_reason": "INVALID_SYMBOL",
                                "evaluated_at_utc": to_iso_utc(now),
                            }
                        )
                        evaluated += 1
                    continue
                self._error_ts_by_symbol[sym] = now_sec
                print(f"[advisor.analytics] counterfactual kline error for {sym}: {exc}", flush=True)
                continue

            self._error_ts_by_symbol.pop(sym, None)
            closed_bars = sorted(
                [b for b in raw_bars if int(b.close_time_ms) <= now_ms],
                key=lambda b: int(b.open_time_ms),
            )
            if not closed_bars:
                for row in rows:
                    self.db.upsert_signal_counterfactual(
                        {
                            "signal_id": int(row["signal_id"]),
                            "symbol": sym,
                            "direction": str(row["direction"]),
                            "entry_ref": float(row["_entry_ref"]),
                            "initial_stop": row["_initial_stop"],
                            "reject_reasons_json": str(row.get("reject_reasons_json") or "[]"),
                            "signal_created_at_utc": str(row["created_at_utc"]),
                            "status": "SKIPPED",
                            "skip_reason": "NO_KLINES",
                            "evaluated_at_utc": to_iso_utc(now),
                        }
                    )
                    evaluated += 1
                continue

            for row in rows:
                created_dt = parse_iso_utc(str(row["created_at_utc"]))
                created_ms = int(created_dt.timestamp() * 1000)
                age_ms = now_ms - created_ms
                entry_ref = float(row["_entry_ref"])
                initial_stop = row["_initial_stop"]
                direction = str(row["direction"])

                p24 = row.get("eval_24h_price")
                r24 = row.get("eval_24h_r")
                o24 = row.get("eval_24h_outcome")
                if o24 is None and age_ms >= HOUR_24_MS:
                    p24, r24, o24 = evaluate_signal_window(
                        direction,
                        entry_ref=entry_ref,
                        initial_stop=initial_stop,
                        bars=closed_bars,
                        created_ms=created_ms,
                        horizon_ms=HOUR_24_MS,
                    )

                p72 = None
                r72 = None
                o72 = None
                if age_ms >= HOUR_72_MS:
                    p72, r72, o72 = evaluate_signal_window(
                        direction,
                        entry_ref=entry_ref,
                        initial_stop=initial_stop,
                        bars=closed_bars,
                        created_ms=created_ms,
                        horizon_ms=HOUR_72_MS,
                    )
                    status = "COMPLETE" if (o72 is not None or o24 is not None) else "SKIPPED"
                else:
                    status = "PENDING_72H" if o24 is not None else "SKIPPED"

                self.db.upsert_signal_counterfactual(
                    {
                        "signal_id": int(row["signal_id"]),
                        "symbol": sym,
                        "direction": direction,
                        "entry_ref": entry_ref,
                        "initial_stop": initial_stop,
                        "reject_reasons_json": str(row.get("reject_reasons_json") or "[]"),
                        "signal_created_at_utc": str(row["created_at_utc"]),
                        "eval_24h_price": p24,
                        "eval_24h_r": r24,
                        "eval_24h_outcome": o24,
                        "eval_72h_price": p72,
                        "eval_72h_r": r72,
                        "eval_72h_outcome": o72,
                        "status": status,
                        "skip_reason": "INSUFFICIENT_BARS" if status == "SKIPPED" else None,
                        "evaluated_at_utc": to_iso_utc(now),
                    }
                )
                evaluated += 1

        return evaluated


def _source_key(source_type: Any, source_chat_name: Any) -> tuple[str, str]:
    stype = str(source_type or "UNKNOWN").upper()
    cname = str(source_chat_name or "").strip()
    if cname:
        return cname, stype
    return stype, stype


def build_attribution_summary(db: AdvisorDB) -> dict[str, Any]:
    """Compute Caller/Source Leaderboard and Gate Counterfactual Attribution from SQLite."""
    signals = db.list_all_signals_for_attribution()
    closed_positions = db.list_closed_paper_positions_for_attribution()
    counterfactuals = db.list_signal_counterfactuals()

    source_buckets: dict[tuple[str, str], dict[str, Any]] = {}
    for sig in signals:
        s_name, s_type = _source_key(sig.get("source_type"), sig.get("source_chat_name"))
        bucket = source_buckets.setdefault(
            (s_name, s_type),
            {
                "source_name": s_name,
                "source_type": s_type,
                "total_signals": 0,
                "pass_count": 0,
                "reject_count": 0,
                "needs_sl_count": 0,
                "closed_trades": 0,
                "win_count": 0,
                "_r_sum": 0.0,
                "net_pnl_usdt": 0.0,
            },
        )
        bucket["total_signals"] += 1
        grade = str(sig.get("grade") or "").upper()
        if grade == "PASS":
            bucket["pass_count"] += 1
        elif grade == "REJECT":
            bucket["reject_count"] += 1
        elif grade == "NEEDS_SL":
            bucket["needs_sl_count"] += 1

    for pos in closed_positions:
        s_name, s_type = _source_key(pos.get("source_type") or "DROPBOX", pos.get("source_chat_name"))
        bucket = source_buckets.setdefault(
            (s_name, s_type),
            {
                "source_name": s_name,
                "source_type": s_type,
                "total_signals": 0,
                "pass_count": 0,
                "reject_count": 0,
                "needs_sl_count": 0,
                "closed_trades": 0,
                "win_count": 0,
                "_r_sum": 0.0,
                "net_pnl_usdt": 0.0,
            },
        )
        pnl = float(pos.get("realized_pnl_usdt") or 0.0)
        r_mult = float(pos.get("realized_r_multiple") or 0.0)
        bucket["closed_trades"] += 1
        if pnl > 0.0:
            bucket["win_count"] += 1
        bucket["_r_sum"] += r_mult
        bucket["net_pnl_usdt"] += pnl

    sources: list[dict[str, Any]] = []
    for bucket in source_buckets.values():
        closed_n = bucket["closed_trades"]
        sources.append(
            {
                "source_name": bucket["source_name"],
                "source_type": bucket["source_type"],
                "total_signals": bucket["total_signals"],
                "pass_count": bucket["pass_count"],
                "reject_count": bucket["reject_count"],
                "needs_sl_count": bucket["needs_sl_count"],
                "closed_trades": closed_n,
                "win_count": bucket["win_count"],
                "win_rate_pct": round((bucket["win_count"] / closed_n) * 100.0, 1) if closed_n > 0 else None,
                "avg_r": round(bucket["_r_sum"] / closed_n, 2) if closed_n > 0 else None,
                "net_pnl_usdt": round(bucket["net_pnl_usdt"], 2),
            }
        )
    sources.sort(key=lambda x: (-x["closed_trades"], -x["pass_count"], -x["total_signals"], x["source_name"]))

    cf_by_sig: dict[int, dict[str, Any]] = {int(c["signal_id"]): c for c in counterfactuals}
    gate_buckets: dict[str, dict[str, Any]] = {}
    for sig in signals:
        if str(sig.get("grade") or "").upper() != "REJECT":
            continue
        try:
            reasons = json.loads(str(sig.get("reject_reasons_json") or "[]"))
        except Exception:
            reasons = []
        cf = cf_by_sig.get(int(sig["id"]))
        for raw_reason in dict.fromkeys(str(r) for r in reasons if str(r).strip()):
            gb = gate_buckets.setdefault(
                raw_reason,
                {
                    "reason_code": raw_reason,
                    "rejected_count": 0,
                    "evaluated_24h_count": 0,
                    "_win24": 0,
                    "_r24_sum": 0.0,
                    "evaluated_72h_count": 0,
                    "_win72": 0,
                    "_r72_sum": 0.0,
                },
            )
            gb["rejected_count"] += 1
            if cf is not None and cf.get("status") != "SKIPPED":
                if cf.get("eval_24h_r") is not None and cf.get("eval_24h_outcome") in ("WIN", "LOSS", "STOPPED"):
                    gb["evaluated_24h_count"] += 1
                    gb["_r24_sum"] += float(cf["eval_24h_r"])
                    if cf.get("eval_24h_outcome") == "WIN":
                        gb["_win24"] += 1
                if cf.get("eval_72h_r") is not None and cf.get("eval_72h_outcome") in ("WIN", "LOSS", "STOPPED"):
                    gb["evaluated_72h_count"] += 1
                    gb["_r72_sum"] += float(cf["eval_72h_r"])
                    if cf.get("eval_72h_outcome") == "WIN":
                        gb["_win72"] += 1

    gates: list[dict[str, Any]] = []
    for gb in gate_buckets.values():
        n24 = gb["evaluated_24h_count"]
        n72 = gb["evaluated_72h_count"]
        gates.append(
            {
                "reason_code": gb["reason_code"],
                "rejected_count": gb["rejected_count"],
                "evaluated_24h_count": n24,
                "hypothetical_win_rate_24h_pct": round((gb["_win24"] / n24) * 100.0, 1) if n24 > 0 else None,
                "avg_24h_r": round(gb["_r24_sum"] / n24, 2) if n24 > 0 else None,
                "evaluated_72h_count": n72,
                "hypothetical_win_rate_72h_pct": round((gb["_win72"] / n72) * 100.0, 1) if n72 > 0 else None,
                "avg_72h_r": round(gb["_r72_sum"] / n72, 2) if n72 > 0 else None,
            }
        )
    gates.sort(key=lambda g: (-g["rejected_count"], g["reason_code"]))

    evaluated_count = sum(1 for c in counterfactuals if c.get("status") in ("PENDING_72H", "COMPLETE"))
    pending_count = sum(1 for c in counterfactuals if c.get("status") == "PENDING_72H")
    return {
        "sources": sources,
        "gates": gates,
        "evaluated_count": evaluated_count,
        "pending_count": pending_count,
    }


def format_stats_card(db: AdvisorDB) -> str:
    """Format a mobile-first Telegram /stats card (zero Markdown pipe tables)."""
    closed = db.list_closed_paper_positions_for_attribution()
    n_closed = len(closed)
    wins = sum(1 for p in closed if float(p.get("realized_pnl_usdt") or 0.0) > 0.0)
    net_pnl = sum(float(p.get("realized_pnl_usdt") or 0.0) for p in closed)
    net_fund = sum(float(p.get("funding_paid_usdt") or 0.0) for p in closed)
    avg_r = (
        sum(float(p.get("realized_r_multiple") or 0.0) for p in closed) / n_closed
        if n_closed > 0
        else 0.0
    )
    win_pct = (wins / n_closed) * 100.0 if n_closed > 0 else 0.0
    pnl_sign = "+" if net_pnl >= 0 else "-"
    fund_sign = "+" if (-net_fund) >= 0 else "-"

    summary = build_attribution_summary(db)
    lines = [
        "📊 ADVISOR STATS · CALLER & GATE AUDIT",
        "",
        COUNTERFACTUAL_DIVIDER,
        "1. ADVISOR PAPER DESK",
        COUNTERFACTUAL_DIVIDER,
        f"• Closed Trades: {n_closed} ({win_pct:.1f}% Win · Avg {avg_r:+.2f}R)",
        f"• Realized Net PnL: {pnl_sign}${abs(net_pnl):,.2f}",
        f"• Closed Funding Net: {fund_sign}${abs(net_fund):,.2f}",
        "",
        COUNTERFACTUAL_DIVIDER,
        "2. TOP SOURCES",
        COUNTERFACTUAL_DIVIDER,
    ]
    top_sources = summary["sources"][:5]
    if not top_sources:
        lines.append("• No signals recorded yet.")
    else:
        for src in top_sources:
            wr = f"{src['win_rate_pct']:.0f}%W" if src["win_rate_pct"] is not None else "n/a"
            ar = f"{src['avg_r']:+.2f}R" if src["avg_r"] is not None else "n/a"
            sp = "+" if src["net_pnl_usdt"] >= 0 else "-"
            lines.append(
                f"• {src['source_name']}: {src['total_signals']} sig ({src['pass_count']}P/{src['reject_count']}R) · "
                f"{src['closed_trades']} closed ({wr} · {ar} · {sp}${abs(src['net_pnl_usdt']):,.2f})"
            )

    lines.extend(["", COUNTERFACTUAL_DIVIDER, "3. GATE COUNTERFACTUALS (24H/72H)", COUNTERFACTUAL_DIVIDER])
    top_gates = summary["gates"][:5]
    if not top_gates:
        lines.append("• No rejected signals evaluated yet.")
    else:
        for g in top_gates:
            r24 = f"{g['avg_24h_r']:+.2f}R" if g["avg_24h_r"] is not None else "n/a"
            w24 = f"{g['hypothetical_win_rate_24h_pct']:.0f}%W" if g["hypothetical_win_rate_24h_pct"] is not None else "n/a"
            r72 = f"{g['avg_72h_r']:+.2f}R" if g["avg_72h_r"] is not None else "n/a"
            lines.append(
                f"• {g['reason_code']}: {g['rejected_count']} blocked · "
                f"24h {r24} ({w24}, n={g['evaluated_24h_count']}) · 72h {r72}"
            )
    return "\n".join(lines)
