from __future__ import annotations

import math
import re
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from engine.strategy.profiles import V32_CTA_CORE_PROFILE
from engine.strategy.sizing import compute_smart_isolated_leverage

from advisor.config import SIGNAL_TTL_HOURS
from advisor.models import (
    CoreStateSnapshot,
    GateCheckResult,
    GradeEvaluation,
    ManualExecutionCard,
    ParsedSignal,
    PyramidLeg,
    SymbolMarketSnapshot,
)

MAX_ENTRY_DEVIATION_PCT = 5.0
MIN_STOP_PCT = 1.5
MIN_STOP_ATR_MULT = 0.35
MAX_FULL_NOTIONAL_EQUITY_MULT = 1.5
MIN_LEVERAGE = 5.0
MAX_LEVERAGE = 20.0
LIQ_SAFETY_RATIO = 0.70
MAINTENANCE_MARGIN_RATE = 0.004
MAX_5X_SAFE_SL_PCT = LIQ_SAFETY_RATIO * ((1.0 / MIN_LEVERAGE) - MAINTENANCE_MARGIN_RATE) * 100.0  # 13.72%

_SYMBOL_RE = re.compile(r"[^A-Z0-9]")


def normalize_symbol(raw: str | None) -> str | None:
    """Normalize ticker strings like `$BTC`, `eth/usdt`, `SOL-PERP`, `LINKUSDT.P` -> `<BASE>USDT`."""
    if not raw:
        return None
    cleaned = raw.strip().upper().lstrip("$#")
    for suffix in (".P", "-PERP", "_PERP", "PERP"):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)]
    cleaned = _SYMBOL_RE.sub("", cleaned)
    if not cleaned:
        return None
    if cleaned.endswith("USDT"):
        return cleaned
    if cleaned.endswith("USD") and len(cleaned) > 3:
        return f"{cleaned[:-3]}USDT"
    return f"{cleaned}USDT"


def _iso_week_key(dt: datetime) -> str:
    iso = dt.astimezone(timezone.utc).isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def resolve_h1_risk_and_heat(core_state: CoreStateSnapshot) -> tuple[float, float]:
    """Return dynamic H1 (active_risk_pct, same_dir_heat_cap_pct = 2.0 * active_risk_pct)."""
    tier = str(getattr(core_state, "h1_tier", "NORMAL_5PCT") or "NORMAL_5PCT").upper()
    raw_risk = getattr(core_state, "active_risk_pct", None)
    parsed_risk = float(raw_risk) if (raw_risk is not None and not isinstance(raw_risk, bool)) else None
    if tier == "BRAKE_2_5PCT" and (
        parsed_risk is None or not math.isfinite(parsed_risk) or parsed_risk <= 0.0 or parsed_risk == 5.0
    ):
        active_risk_pct = 2.5
    elif parsed_risk is not None and math.isfinite(parsed_risk) and parsed_risk > 0.0:
        active_risk_pct = parsed_risk
    else:
        active_risk_pct = 5.0
    same_dir_heat_cap_pct = 2.0 * active_risk_pct
    return active_risk_pct, same_dir_heat_cap_pct


def grade_signal(
    parsed: ParsedSignal,
    *,
    market: SymbolMarketSnapshot | None,
    core_state: CoreStateSnapshot,
    macro_eval: dict[str, Any],
    source_label: str,
    now_utc: datetime | None = None,
    advisor_open_positions: Sequence[Mapping[str, Any]] = (),
) -> GradeEvaluation:
    """
    Deterministically grade a parsed signal against frozen `v3.2-cta-core` rules
    and emit a ManualExecutionCard when all hard gates pass.
    """
    now = (now_utc or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
    norm_sym = normalize_symbol(parsed.symbol or parsed.raw_ticker)
    direction = parsed.direction

    # G0: Extraction & confidence gate
    if not parsed.is_trade_signal or parsed.confidence < 0.65 or norm_sym is None or direction not in ("LONG", "SHORT"):
        g0 = GateCheckResult(
            gate_id="G0",
            passed=False,
            reason_code="IGNORED_NON_SIGNAL",
            detail=f"is_trade_signal={parsed.is_trade_signal}, confidence={parsed.confidence:.2f}",
        )
        return GradeEvaluation(
            grade="IGNORED",
            symbol=norm_sym,
            direction=direction,
            gate_results=(g0,),
            reject_reasons=(),
            warnings=(),
            card=None,
            market_snapshot=market.to_dict() if market else {},
        )

    gates: list[GateCheckResult] = [GateCheckResult(gate_id="G0", passed=True, detail="Valid signal payload")]
    rejects: list[str] = []
    warnings: list[str] = []

    # G1: Core-6 Universe
    in_core6 = norm_sym in V32_CTA_CORE_PROFILE.core_symbols
    if not in_core6:
        gates.append(
            GateCheckResult(
                gate_id="G1",
                passed=False,
                reason_code="UNIVERSE_OUT_OF_SCOPE",
                detail=f"{norm_sym} not in Core-6 {V32_CTA_CORE_PROFILE.core_symbols}",
            )
        )
        reject_reasons: list[str] = ["UNIVERSE_OUT_OF_SCOPE"]
        # Catch explicit caption/screenshot stop-side typos even on out-of-scope symbols
        if (
            direction in ("LONG", "SHORT")
            and parsed.stop_loss is not None
            and parsed.stop_loss > 0
            and (parsed.entry_low or parsed.entry_high)
        ):
            e_lo = parsed.entry_low if parsed.entry_low and parsed.entry_low > 0 else parsed.entry_high
            e_hi = parsed.entry_high if parsed.entry_high and parsed.entry_high > 0 else parsed.entry_low
            if e_lo is not None and e_hi is not None and e_lo > 0 and e_hi > 0:
                ref_entry = 0.5 * (e_lo + e_hi)
                sl_px = float(parsed.stop_loss)
                bad_short = direction == "SHORT" and sl_px <= ref_entry
                bad_long = direction == "LONG" and sl_px >= ref_entry
                if bad_short or bad_long:
                    expected_side = ">" if direction == "SHORT" else "<"
                    gates.append(
                        GateCheckResult(
                            gate_id="G4_STOP_SIDE",
                            passed=False,
                            reason_code="INVALID_STOP_SIDE",
                            detail=f"{direction} stop {sl_px} must be {expected_side} entry {ref_entry}",
                        )
                    )
                    reject_reasons.append("INVALID_STOP_SIDE")
        return GradeEvaluation(
            grade="REJECT",
            symbol=norm_sym,
            direction=direction,
            gate_results=tuple(gates),
            reject_reasons=tuple(reject_reasons),
            warnings=(),
            card=None,
            market_snapshot=market.to_dict() if market else {},
        )
    gates.append(GateCheckResult(gate_id="G1", passed=True, detail=f"{norm_sym} in Core-6"))

    if market is None or market.live_price <= 0:
        gates.append(
            GateCheckResult(
                gate_id="G2",
                passed=False,
                reason_code="MARKET_DATA_UNAVAILABLE",
                detail="Missing live market snapshot",
            )
        )
        return GradeEvaluation(
            grade="REJECT",
            symbol=norm_sym,
            direction=direction,
            gate_results=tuple(gates),
            reject_reasons=("MARKET_DATA_UNAVAILABLE",),
            warnings=(),
            card=None,
            market_snapshot={},
        )

    is_long = direction == "LONG"
    live_px = market.live_price

    # Entry reference & zone
    if parsed.entry_low is not None and parsed.entry_high is not None and parsed.entry_low > 0 and parsed.entry_high > 0:
        e_lo = min(float(parsed.entry_low), float(parsed.entry_high))
        e_hi = max(float(parsed.entry_low), float(parsed.entry_high))
        entry_ref = (e_lo + e_hi) / 2.0
    elif parsed.entry_low is not None and parsed.entry_low > 0:
        entry_ref = float(parsed.entry_low)
        e_lo = entry_ref * 0.999
        e_hi = entry_ref * 1.001
    elif parsed.entry_high is not None and parsed.entry_high > 0:
        entry_ref = float(parsed.entry_high)
        e_lo = entry_ref * 0.999
        e_hi = entry_ref * 1.001
    else:
        entry_ref = live_px
        e_lo = live_px * 0.999
        e_hi = live_px * 1.001

    # G2: Entry Freshness (<= 5% from live price)
    dev_pct = abs(entry_ref - live_px) / live_px * 100.0
    if dev_pct > MAX_ENTRY_DEVIATION_PCT:
        rejects.append("STALE_OR_DISLOCATED_ENTRY")
        gates.append(
            GateCheckResult(
                gate_id="G2_ENTRY",
                passed=False,
                reason_code="STALE_OR_DISLOCATED_ENTRY",
                detail=f"Entry {entry_ref:.4f} deviates {dev_pct:.2f}% from live {live_px:.4f} (> {MAX_ENTRY_DEVIATION_PCT}%)",
            )
        )
    else:
        gates.append(GateCheckResult(gate_id="G2", passed=True, detail=f"Entry deviation {dev_pct:.2f}%"))

    # G3: 4H Macro Trend Alignment (EMA50 vs EMA150)
    ema_aligned = (market.ema50_4h > market.ema150_4h) if is_long else (market.ema50_4h < market.ema150_4h)
    if ema_aligned:
        gates.append(
            GateCheckResult(
                gate_id="G3",
                passed=True,
                detail=f"4H EMA50 {market.ema50_4h:.4f} vs EMA150 {market.ema150_4h:.4f} aligned",
            )
        )
    else:
        rejects.append("COUNTER_TREND_4H_EMA")
        gates.append(
            GateCheckResult(
                gate_id="G3",
                passed=False,
                reason_code="COUNTER_TREND_4H_EMA",
                detail=f"4H EMA50 {market.ema50_4h:.4f} vs EMA150 {market.ema150_4h:.4f} opposes {direction}",
            )
        )

    # Optional Take-Profit warning (never a rejection)
    raw_tp = parsed.take_profit
    valid_tp: float | None = None
    if raw_tp is not None and not isinstance(raw_tp, bool):
        try:
            tp_num = float(raw_tp)
            if math.isfinite(tp_num) and tp_num > 0.0:
                valid_tp = tp_num
        except (TypeError, ValueError):
            valid_tp = None
    if valid_tp is None:
        warnings.append("NO_TP_TRAILING_ONLY")

    # Mandatory Stop-Loss check before Gate G4 (never invent a fallback 3 * ATR14 SL)
    raw_sl = parsed.stop_loss
    valid_sl: float | None = None
    if raw_sl is not None and not isinstance(raw_sl, bool):
        try:
            sl_num = float(raw_sl)
            if math.isfinite(sl_num) and sl_num > 0.0:
                valid_sl = sl_num
        except (TypeError, ValueError):
            valid_sl = None
    if valid_sl is None:
        gates.append(
            GateCheckResult(
                gate_id="G4_MISSING_SL",
                passed=False,
                reason_code="MISSING_STOP_LOSS",
                detail="External signal omitted stop_loss; explicit SL required before G4 sizing",
            )
        )
        if rejects:
            return GradeEvaluation(
                grade="REJECT",
                symbol=norm_sym,
                direction=direction,
                gate_results=tuple(gates),
                reject_reasons=tuple(dict.fromkeys([*rejects, "MISSING_STOP_LOSS"])),
                warnings=tuple(warnings),
                card=None,
                market_snapshot=market.to_dict(),
            )
        return GradeEvaluation(
            grade="NEEDS_SL",
            symbol=norm_sym,
            direction=direction,
            gate_results=tuple(gates),
            reject_reasons=("MISSING_STOP_LOSS",),
            warnings=tuple(warnings),
            card=None,
            market_snapshot=market.to_dict(),
        )

    # Directional Stop-Side Validation immediately before Gate G4
    bad_stop_side = (
        (direction == "SHORT" and valid_sl <= entry_ref)
        or (direction == "LONG" and valid_sl >= entry_ref)
    )
    if bad_stop_side:
        gates.append(
            GateCheckResult(
                gate_id="G4_STOP_SIDE",
                passed=False,
                reason_code="INVALID_STOP_SIDE",
                detail=f"SL {valid_sl} invalid for {direction} @ ref {entry_ref:.4f}",
            )
        )
        return GradeEvaluation(
            grade="REJECT",
            symbol=norm_sym,
            direction=direction,
            gate_results=tuple(gates),
            reject_reasons=tuple(dict.fromkeys([*rejects, "INVALID_STOP_SIDE"])),
            warnings=tuple(warnings),
            card=None,
            market_snapshot=market.to_dict(),
        )

    # G4: Mandatory SL noise floor max(1.50%, 0.35*ATR14), 5x liq buffer, Smart Isolated Leverage [5x, 20x]
    initial_stop = valid_sl
    sl_dist = abs(initial_stop - entry_ref)
    sl_pct = (sl_dist / entry_ref) * 100.0
    atr14_pct = max(float(market.atr14_4h_pct), 0.0)
    min_sl_pct = max(MIN_STOP_PCT, MIN_STOP_ATR_MULT * atr14_pct)

    if sl_pct < (min_sl_pct - 1e-9):
        rejects.append("STOP_TOO_TIGHT_NOISE")
        gates.append(
            GateCheckResult(
                gate_id="G4",
                passed=False,
                reason_code="STOP_TOO_TIGHT_NOISE",
                detail=(
                    f"SL% {sl_pct:.2f}% < noise floor {min_sl_pct:.2f}% "
                    f"(max(1.50%, 0.35*ATR14={MIN_STOP_ATR_MULT * atr14_pct:.2f}%))"
                ),
            )
        )
        smart_lev, est_liq_pct = compute_smart_isolated_leverage(
            sl_pct,
            min_leverage=MIN_LEVERAGE,
            max_leverage=MAX_LEVERAGE,
            liq_safety_ratio=LIQ_SAFETY_RATIO,
            maintenance_margin_rate=MAINTENANCE_MARGIN_RATE,
        )
    elif sl_pct >= MAX_5X_SAFE_SL_PCT:
        rejects.append("STOP_EXCEEDS_5X_LIQ_BUFFER")
        gates.append(
            GateCheckResult(
                gate_id="G4",
                passed=False,
                reason_code="STOP_EXCEEDS_5X_LIQ_BUFFER",
                detail=f"SL% {sl_pct:.2f}% >= 5x safe liq buffer {MAX_5X_SAFE_SL_PCT:.2f}%",
            )
        )
        smart_lev, est_liq_pct = MIN_LEVERAGE, 19.6
    else:
        smart_lev, est_liq_pct = compute_smart_isolated_leverage(
            sl_pct,
            min_leverage=MIN_LEVERAGE,
            max_leverage=MAX_LEVERAGE,
            liq_safety_ratio=LIQ_SAFETY_RATIO,
            maintenance_margin_rate=MAINTENANCE_MARGIN_RATE,
        )
        gates.append(
            GateCheckResult(
                gate_id="G4",
                passed=True,
                detail=f"SL {sl_pct:.2f}% -> smart_lev {int(smart_lev)}x (liq {est_liq_pct:.2f}%)",
            )
        )

    caller_lev = parsed.leverage
    if caller_lev is None:
        suggested_lev = smart_lev
    elif caller_lev < MIN_LEVERAGE or caller_lev > MAX_LEVERAGE:
        suggested_lev = smart_lev
        warnings.append(f"CALLER_LEVERAGE_IGNORED ({caller_lev:g}x -> {int(smart_lev)}x)")
    elif caller_lev > smart_lev:
        suggested_lev = smart_lev
        warnings.append(f"LEVERAGE_CLAMPED ({caller_lev:g}x->{int(smart_lev)}x)")
    else:
        suggested_lev = float(max(MIN_LEVERAGE, min(MAX_LEVERAGE, int(caller_lev))))
        est_liq_pct = round(max(1.0, ((1.0 / suggested_lev) - MAINTENANCE_MARGIN_RATE) * 100.0), 2)

    est_liq_price = (
        entry_ref * (1.0 - est_liq_pct / 100.0)
        if is_long
        else entry_ref * (1.0 + est_liq_pct / 100.0)
    )

    # G5: Funding Crowding Parity (v3.2-cta-core 1-for-1: never rejects, 0.5x throttle when crowded)
    with_crowd = (is_long and market.fr_z >= 1.5) or ((not is_long) and market.fr_z <= -1.5)
    funding_size_mult = 0.5 if with_crowd else 1.0
    if with_crowd:
        warnings.append("CROWDED_FUNDING_0.5X")
    gates.append(
        GateCheckResult(
            gate_id="G5",
            passed=True,
            detail=f"fr_z {market.fr_z:+.2f} -> {funding_size_mult:.1f}x",
        )
    )

    # G6: Tier-1 Macro Blackout
    macro_regime = str(macro_eval.get("regime", "ALLOW")).upper()
    macro_size_mult = float(macro_eval.get("size_multiplier", 1.0))
    if macro_regime == "HALT" or macro_size_mult <= 0.0:
        rejects.append("MACRO_BLACKOUT_HALT")
        gates.append(
            GateCheckResult(
                gate_id="G6",
                passed=False,
                reason_code="MACRO_BLACKOUT_HALT",
                detail=str(macro_eval.get("rationale", "Macro HALT")),
            )
        )
    else:
        if macro_regime == "REDUCE":
            warnings.append("MACRO_CAUTION_0.5X")
        gates.append(
            GateCheckResult(
                gate_id="G6",
                passed=True,
                detail=f"Macro {macro_regime} ({macro_size_mult:.1f}x)",
            )
        )

    # G7: Read-Only Core Portfolio Risk Guard (CB, duplicate, slot/week cap, dynamic 2.0 * active_risk_pct heat)
    equity = max(float(core_state.equity_usdt), 0.0)
    if core_state.cb_locked:
        rejects.append("ENGINE_CIRCUIT_BREAKER_LOCKED")
        gates.append(
            GateCheckResult(
                gate_id="G7_CB",
                passed=False,
                reason_code="ENGINE_CIRCUIT_BREAKER_LOCKED",
                detail=str(core_state.cb_reason or "Core CB locked"),
            )
        )

    active_advisor = [
        p
        for p in advisor_open_positions
        if str(p.get("status", "OPEN")).upper() == "OPEN"
    ]
    advisor_syms = {str(p.get("symbol", "")).upper() for p in active_advisor if p.get("symbol")}
    open_syms = {p.symbol.upper() for p in core_state.open_positions} | advisor_syms
    if norm_sym in open_syms:
        rejects.append("DUPLICATE_OPEN_POSITION")
        gates.append(
            GateCheckResult(
                gate_id="G7_DUP",
                passed=False,
                reason_code="DUPLICATE_OPEN_POSITION",
                detail=f"{norm_sym} already open in Open Book",
            )
        )

    is_priority = norm_sym in V32_CTA_CORE_PROFILE.priority_majors
    open_core = sum(
        1
        for p in core_state.open_positions
        if p.sleeve == "CTA" and p.symbol in V32_CTA_CORE_PROFILE.core_symbols
    ) + sum(
        1
        for p in active_advisor
        if str(p.get("symbol", "")).upper() in V32_CTA_CORE_PROFILE.core_symbols
    )
    core_cap = (
        V32_CTA_CORE_PROFILE.max_concurrent + V32_CTA_CORE_PROFILE.priority_burst_slots
        if is_priority
        else V32_CTA_CORE_PROFILE.max_concurrent
    )
    wk_key = _iso_week_key(now)
    wk_used = int(core_state.week_counts.get(wk_key, 0))
    slot_ok = (open_core < core_cap) and (is_priority or wk_used < V32_CTA_CORE_PROFILE.max_per_week)
    if not slot_ok:
        rejects.append("PORTFOLIO_SLOT_OR_WEEKLY_CAP")
        gates.append(
            GateCheckResult(
                gate_id="G7_SLOT",
                passed=False,
                reason_code="PORTFOLIO_SLOT_OR_WEEKLY_CAP",
                detail=f"open_core={open_core}/{core_cap}, week({wk_key})={wk_used}/{V32_CTA_CORE_PROFILE.max_per_week}",
            )
        )

    active_risk_pct, max_heat = resolve_h1_risk_and_heat(core_state)
    rmult = funding_size_mult * max(macro_size_mult, 0.0)
    risk_pct_applied = active_risk_pct * rmult
    risk_usdt = equity * (risk_pct_applied / 100.0)

    core_dir_risk = sum(p.risk_usdt for p in core_state.open_positions if p.direction == direction)
    advisor_dir_risk = sum(
        float(p.get("risk_usdt", 0.0) or 0.0)
        for p in active_advisor
        if str(p.get("direction", "")).upper() == direction
    )
    cur_dir_heat = ((core_dir_risk + advisor_dir_risk) / equity) * 100.0 if equity > 0 else 0.0
    cand_heat = (risk_usdt / equity) * 100.0 if equity > 0 else 0.0
    if (cur_dir_heat + cand_heat) > max_heat + 1e-9:
        rejects.append("SAME_DIR_HEAT_CAP_EXCEEDED")
        gates.append(
            GateCheckResult(
                gate_id="G7_HEAT",
                passed=False,
                reason_code="SAME_DIR_HEAT_CAP_EXCEEDED",
                detail=f"{direction} heat {cur_dir_heat + cand_heat:.2f}% > {max_heat:.2f}%",
            )
        )
    elif not core_state.cb_locked and norm_sym not in open_syms and slot_ok:
        gates.append(
            GateCheckResult(
                gate_id="G7",
                passed=True,
                detail=f"Heat {cur_dir_heat + cand_heat:.2f}%/{max_heat:.2f}%",
            )
        )

    if rejects:
        return GradeEvaluation(
            grade="REJECT",
            symbol=norm_sym,
            direction=direction,
            gate_results=tuple(gates),
            reject_reasons=tuple(dict.fromkeys(rejects)),
            warnings=tuple(warnings),
            card=None,
            market_snapshot=market.to_dict(),
        )

    # Exact v3.2-cta-core sizing & 50/30/20 CTA pyramid with <= 1.5x equity full-notional cap
    friction = V32_CTA_CORE_PROFILE.fee_rt + (2.0 * V32_CTA_CORE_PROFILE.slip_one_way)
    denom = sl_dist + (entry_ref * friction)
    max_full_notional = MAX_FULL_NOTIONAL_EQUITY_MULT * equity
    full_qty = min(
        risk_usdt / denom if denom > 0 else 0.0,
        (equity * suggested_lev) / entry_ref if entry_ref > 0 else 0.0,
        max_full_notional / entry_ref if entry_ref > 0 else 0.0,
    )
    full_notional = full_qty * entry_ref

    leg_specs = ((1, 50, entry_ref), (2, 30, entry_ref + 0.80 * sl_dist if is_long else entry_ref - 0.80 * sl_dist), (3, 20, entry_ref + 1.60 * sl_dist if is_long else entry_ref - 1.60 * sl_dist))
    legs = tuple(
        PyramidLeg(
            leg_num=num,
            allocation_pct=pct,
            price=round(px, 6),
            qty=round(full_qty * (pct / 100.0), 6),
            notional_usdt=round(full_notional * (pct / 100.0), 2),
            margin_usdt=round((full_notional * (pct / 100.0)) / suggested_lev, 2),
        )
        for num, pct, px in leg_specs
    )

    gate_summary = (
        f"Core-6 OK | 4H EMA OK | Lev {int(suggested_lev)}x OK | "
        f"fr_z {market.fr_z:+.2f} ({funding_size_mult:.1f}x) | "
        f"Macro {macro_regime} ({macro_size_mult:.1f}x) | "
        f"Heat {cur_dir_heat + cand_heat:.2f}%/{max_heat:.2f}%"
    )
    card = ManualExecutionCard(
        card_id=f"card-{norm_sym.lower()}-{uuid.uuid4().hex[:10]}",
        symbol=norm_sym,
        tier="CORE",
        direction=direction,
        entry_low=round(e_lo, 6),
        entry_high=round(e_hi, 6),
        entry_ref=round(entry_ref, 6),
        initial_stop=round(initial_stop, 6),
        sl_distance_pct=round(sl_pct, 2),
        atr14_pct=round(market.atr14_4h_pct, 2),
        suggested_leverage=suggested_lev,
        est_liq_price=round(est_liq_price, 6),
        equity_snapshot_usdt=round(equity, 2),
        risk_pct_applied=round(risk_pct_applied, 2),
        macro_size_mult=macro_size_mult,
        funding_size_mult=funding_size_mult,
        risk_usdt=round(risk_usdt, 2),
        full_notional_usdt=round(full_notional, 2),
        full_qty=round(full_qty, 6),
        leg1_notional_usdt=legs[0].notional_usdt,
        leg1_qty=legs[0].qty,
        leg1_margin_usdt=legs[0].margin_usdt,
        pyramid_legs=legs,
        warnings=tuple(warnings),
        gate_summary=gate_summary,
        source_label=source_label,
        signal_tp_ref=round(valid_tp, 6) if valid_tp is not None else None,
        created_at_utc=now,
        expires_at_utc=now + timedelta(hours=SIGNAL_TTL_HOURS),
        account_key=core_state.strategy_version or "v3.5-cta-core-h1",
        bucket="Shared Pool",
        fr_z=round(float(market.fr_z), 2),
        macro_regime=macro_regime,
        heat_used_pct=round(cur_dir_heat + cand_heat, 2),
        heat_cap_pct=round(max_heat, 2),
    )

    return GradeEvaluation(
        grade="PASS",
        symbol=norm_sym,
        direction=direction,
        gate_results=tuple(gates),
        reject_reasons=(),
        warnings=tuple(warnings),
        card=card,
        market_snapshot=market.to_dict(),
    )
