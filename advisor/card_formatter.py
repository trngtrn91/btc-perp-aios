from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

from advisor.models import GradeEvaluation, ManualExecutionCard

DIVIDER = "━━━━━━━━━━━━━━━━━━━━"
_URL_RE = re.compile(r"https?://[^\s)>]+")


def _fmt_price(px: float) -> str:
    if px >= 10:
        return f"${px:,.2f}"
    return f"${px:,.4f}"


def _fmt_qty(qty: float) -> str:
    if qty >= 100:
        return f"{qty:,.2f}"
    if qty >= 1:
        return f"{qty:,.3f}"
    return f"{qty:,.5f}"


def _clean_url_token(url: str) -> str:
    try:
        parsed = urlsplit(url)
    except Exception:
        return url
    host = (parsed.hostname or "").lower()
    path = parsed.path.strip("/")
    if host in ("x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"):
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 3 and parts[1] == "status":
            return f"@{parts[0]} #{parts[2]}"
        if parts:
            return f"@{parts[0]}"
        return "x.com"
    if host in ("youtube.com", "www.youtube.com", "m.youtube.com"):
        qs = parse_qs(parsed.query)
        vid = (qs.get("v") or [None])[0]
        if vid:
            return f"yt:{vid}"
        return f"youtube.com/{path[:24]}" if path else "youtube.com"
    if host == "youtu.be" and path:
        return f"yt:{path.split('/')[0]}"
    clean_path = f"/{path[:28]}" if path else ""
    return f"{host}{clean_path}" if host else url


def _clean_source_label(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return "Drop-Box"
    cleaned = _URL_RE.sub(lambda m: _clean_url_token(m.group(0)), text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _extract_flow_and_heat(card: ManualExecutionCard) -> tuple[str, str, str]:
    fr_z_val = card.fr_z
    if fr_z_val is None:
        m_fr = re.search(r"fr_z\s+([+-]?\d+(?:\.\d+)?)", card.gate_summary)
        fr_z_val = float(m_fr.group(1)) if m_fr else 0.0
    macro_reg = card.macro_regime
    if not macro_reg:
        m_mac = re.search(r"Macro\s+([A-Z]+)", card.gate_summary)
        macro_reg = m_mac.group(1) if m_mac else "ALLOW"

    heat_used = card.heat_used_pct
    heat_cap = card.heat_cap_pct
    if heat_used is None or heat_cap is None:
        m_heat = re.search(r"Heat\s+(\d+(?:\.\d+)?)%\s*/\s*(\d+(?:\.\d+)?)%", card.gate_summary)
        if m_heat:
            heat_used = float(m_heat.group(1))
            heat_cap = float(m_heat.group(2))
        else:
            heat_used = card.risk_pct_applied
            heat_cap = 10.0

    fr_z_str = f"{fr_z_val:+.2f}"
    heat_str = f"{heat_used:.2f}% / {heat_cap:.2f}% cap"
    return fr_z_str, macro_reg, heat_str


def format_manual_card(card: ManualExecutionCard) -> str:
    """Render a PASS ManualExecutionCard into a scannable mobile-first Telegram card."""
    base_asset = card.symbol[:-4] if card.symbol.endswith("USDT") else card.symbol
    lev = int(round(card.suggested_leverage))
    full_margin = card.full_notional_usdt / card.suggested_leverage if card.suggested_leverage > 0 else 0.0
    liq_move_pct = (
        abs(card.entry_ref - card.est_liq_price) / card.entry_ref * 100.0
        if card.entry_ref > 0
        else 0.0
    )
    if abs(card.entry_high - card.entry_low) <= max(1e-8, card.entry_ref * 1e-6):
        entry_txt = _fmt_price(card.entry_ref)
    else:
        entry_txt = f"{_fmt_price(card.entry_low)} – {_fmt_price(card.entry_high)} (Ref: {_fmt_price(card.entry_ref)})"

    floor_pct = max(1.50, card.atr14_pct * 0.35)
    if card.signal_tp_ref is not None and card.signal_tp_ref > 0.0:
        tp_pct = (
            abs(card.signal_tp_ref - card.entry_ref) / card.entry_ref * 100.0
            if card.entry_ref > 0
            else 0.0
        )
        sl_dist = abs(card.entry_ref - card.initial_stop)
        rr = (abs(card.signal_tp_ref - card.entry_ref) / sl_dist) if sl_dist > 0 else 0.0
        tp_txt = f"{_fmt_price(card.signal_tp_ref)} (+{tp_pct:.2f}% · {rr:.2f}R)"
    else:
        tp_txt = "Trailing Only (No fixed TP)"

    warn_txt = ", ".join(card.warnings) if card.warnings else "None"
    leg1, leg2, leg3 = card.pyramid_legs
    fr_z_str, macro_reg, heat_str = _extract_flow_and_heat(card)
    clean_source = _clean_source_label(card.source_label)

    lines = [
        "✅ PASS · MANUAL EXECUTION CARD",
        f"Engine: {card.account_key} · {card.bucket}",
        "",
        DIVIDER,
        "1. SETUP & LEVELS",
        DIVIDER,
        f"• Pair: {card.symbol} · {card.direction} · {lev}x ISOLATED",
        f"• Entry: {entry_txt}",
        f"• Stop Loss: {_fmt_price(card.initial_stop)} (-{card.sl_distance_pct:.2f}% · floor {floor_pct:.2f}%)",
        f"• Take Profit: {tp_txt}",
        f"• Est. Liq: {_fmt_price(card.est_liq_price)} (-{liq_move_pct:.2f}%)",
        "",
        DIVIDER,
        "2. POSITION SIZING (50 / 30 / 20)",
        DIVIDER,
        f"• Equity / Risk: ${card.equity_snapshot_usdt:,.2f} · ${card.risk_usdt:,.2f} ({card.risk_pct_applied:.2f}%)",
        f"• Full Target: {_fmt_qty(card.full_qty)} {base_asset} · ${card.full_notional_usdt:,.2f} notional (${full_margin:,.2f} margin)",
        f"  ▸ Leg 1 (50%): {_fmt_price(leg1.price)} (+0.00R) · {_fmt_qty(leg1.qty)} {base_asset} (${leg1.margin_usdt:,.2f} margin)",
        f"  ▸ Leg 2 (30%): {_fmt_price(leg2.price)} (+0.80R) · {_fmt_qty(leg2.qty)} {base_asset} (${leg2.margin_usdt:,.2f} margin)",
        f"  ▸ Leg 3 (20%): {_fmt_price(leg3.price)} (+1.60R) · {_fmt_qty(leg3.qty)} {base_asset} (${leg3.margin_usdt:,.2f} margin)",
        "• Risk Profile: Leg 1 = 0.50R · Full 3-Leg = 1.56R",
        "",
        DIVIDER,
        "3. GATES & SOURCE",
        DIVIDER,
        f"• Gates: Core-6 ✓ · 4H EMA ✓ · Lev {lev}x ✓ · Macro {macro_reg}",
        f"• Flow / Heat: fr_z {fr_z_str} ({card.funding_size_mult:.1f}x) · Heat {heat_str}",
        f"• Warnings: {warn_txt}",
        f"• Source: {clean_source} · Expires {card.expires_at_utc.strftime('%Y-%m-%d %H:%M')} UTC",
        "",
        "⚠️ ADVISORY ONLY — Verify mark price & isolated margin before submitting.",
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
    header = f"REJECT | {sym} {direction} | Reasons: {reasons}" if evaluation.grade == "REJECT" else f"{evaluation.grade} | {sym} {direction} | Reasons: {reasons}"
    return "\n".join([header, *details]) if details else header
