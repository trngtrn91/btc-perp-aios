from __future__ import annotations

from advisor.models import GradeEvaluation, ManualExecutionCard


def _fmt_price(px: float) -> str:
    if px >= 1000:
        return f"${px:,.2f}"
    if px >= 10:
        return f"${px:,.2f}"
    return f"${px:,.4f}"


def _fmt_qty(qty: float) -> str:
    if qty >= 100:
        return f"{qty:,.2f}"
    if qty >= 1:
        return f"{qty:,.3f}"
    return f"{qty:,.5f}"


def format_manual_card(card: ManualExecutionCard) -> str:
    """Render a PASS ManualExecutionCard into a scannable Telegram DM block."""
    base_asset = card.symbol[:-4] if card.symbol.endswith("USDT") else card.symbol
    full_margin = card.full_notional_usdt / card.suggested_leverage if card.suggested_leverage > 0 else 0.0
    liq_move_pct = (
        abs(card.entry_ref - card.est_liq_price) / card.entry_ref * 100.0
        if card.entry_ref > 0
        else 0.0
    )
    tp_txt = _fmt_price(card.signal_tp_ref) if card.signal_tp_ref else "N/A (Trail 3*ATR)"
    warn_txt = ", ".join(card.warnings) if card.warnings else "None"
    leg1, leg2, leg3 = card.pyramid_legs

    lines = [
        "PASS | MANUAL EXECUTION CARD [v3.2-cta-core]",
        "--------------------------------------------",
        f"Symbol:        {card.symbol} ({card.tier})",
        f"Direction:     {card.direction}",
        f"Entry Zone:    {_fmt_price(card.entry_low)} - {_fmt_price(card.entry_high)} (Ref: {_fmt_price(card.entry_ref)})",
        f"Initial Stop:  {_fmt_price(card.initial_stop)} (-{card.sl_distance_pct:.2f}% | floor max(1.50%, 0.35*ATR14={card.atr14_pct * 0.35:.2f}%))",
        f"Leverage:      {int(card.suggested_leverage)}x ISOLATED (Est. Liq: {_fmt_price(card.est_liq_price)} | -{liq_move_pct:.2f}%)",
        "",
        f"Position Size (Paper Equity: ${card.equity_snapshot_usdt:,.2f} | Risk: ${card.risk_usdt:,.2f} / {card.risk_pct_applied:.2f}%):",
        f"- Full Size:   ${card.full_notional_usdt:,.2f} notional | {_fmt_qty(card.full_qty)} {base_asset} | Margin: ${full_margin:,.2f}",
        f"- Leg 1 (50%): ${leg1.notional_usdt:,.2f} notional | {_fmt_qty(leg1.qty)} {base_asset} @ Entry Zone (${leg1.margin_usdt:,.2f} margin)",
        f"- Leg 2 (30%): ${leg2.notional_usdt:,.2f} notional | {_fmt_qty(leg2.qty)} {base_asset} @ {_fmt_price(leg2.price)} (+0.80R)",
        f"- Leg 3 (20%): ${leg3.notional_usdt:,.2f} notional | {_fmt_qty(leg3.qty)} {base_asset} @ {_fmt_price(leg3.price)} (+1.60R)",
        "",
        f"Gates: {card.gate_summary}",
        f"Warnings:      {warn_txt}",
        f"Source: {card.source_label} | Signal TP ref: {tp_txt} | Expires: {card.expires_at_utc.strftime('%Y-%m-%d %H:%M UTC')}",
        "Leg 1 risk: 0.50R | Max 3-leg initial-stop risk: 1.56R",
        "ADVISORY ONLY — No order placed. Verify mark price & isolated margin mode before submitting.",
    ]
    return "\n".join(lines)


def format_reject_summary(evaluation: GradeEvaluation) -> str:
    """Render a compact summary for REJECT or IGNORED evaluations."""
    sym = evaluation.symbol or "UNKNOWN"
    direction = evaluation.direction or "?"
    reasons = ", ".join(evaluation.reject_reasons) if evaluation.reject_reasons else "NONE"
    details = [
        f"- {g.gate_id}: {g.detail}"
        for g in evaluation.gate_results
        if not g.passed and g.detail
    ]
    header = f"{evaluation.grade} | {sym} {direction} | Reasons: {reasons}"
    return "\n".join([header, *details]) if details else header
