from __future__ import annotations

from typing import Any

from engine.models import ConfluenceFlags, GateResult, TradeProposal, TriggerSnapshot
from engine.strategy.sizing import calculate_position_sizing


def evaluate_trade_proposal(
    snapshot: TriggerSnapshot,
    equity_usdt: float,
    config: dict[str, Any],
    circuit_breaker_locked: bool = False,
    circuit_breaker_reason: str | None = None,
    macro_regime: str = "ALLOW",
    enabled_confluences: dict[str, bool] | None = None,
    allow_counter_htf: bool = False,
) -> TradeProposal:
    """
    Stage 3: Hard Binary Gates (PASS/VETO) + Deterministic Confluence Count (0..4).
    No weighted 0-100 score can override a failed hard gate.
    """
    max_lev = float(config["max_leverage_cap"])
    risk_pct = float(config["risk_pct_equity"]) * (0.5 if macro_regime == "REDUCE" else 1.0)

    sizing = calculate_position_sizing(
        equity_usdt=equity_usdt,
        risk_pct_equity=risk_pct,
        direction=snapshot.direction,
        entry_price=snapshot.entry_price,
        stop_loss=snapshot.structural_sl,
        take_profit=snapshot.structural_tp,
        max_leverage=max_lev,
        roundtrip_fee_pct=float(config["roundtrip_fee_pct"]),
        slippage_pct=float(config["slippage_pct"]),
        liq_buffer_ratio=float(config["liq_buffer_ratio"]),
    )

    extreme_fr = float(config["extreme_funding_8h"])
    funding_favorable = (
        (snapshot.funding_rate_8h <= extreme_fr and snapshot.perp_spot_basis_bps <= 15.0)
        if snapshot.direction == "LONG"
        else (snapshot.funding_rate_8h >= -extreme_fr and snapshot.perp_spot_basis_bps >= -15.0)
    )

    oi_aligned = (
        snapshot.oi_price_regime in ("long_liquidation_flush", "new_longs_opening")
        if snapshot.direction == "LONG"
        else snapshot.oi_price_regime in ("short_covering_squeeze", "new_shorts_opening")
    )
    atr_healthy = snapshot.atr_pct >= float(config["min_atr_pct"])

    flags = ConfluenceFlags(
        spot_leads_perp_cvd=snapshot.spot_leads_perp_cvd,
        oi_regime_aligned=oi_aligned,
        funding_and_basis_favorable=funding_favorable,
        atr_volatility_healthy=atr_healthy,
    )

    # Optional ablation filter overrides (used in Phase 0 indicator ablation)
    active_filters = enabled_confluences or {}
    htf_aligned = (
        True
        if allow_counter_htf
        else (
            (snapshot.direction == "LONG" and snapshot.htf_bias != "bearish")
            or (snapshot.direction == "SHORT" and snapshot.htf_bias != "bullish")
        )
    )

    hard_gates: list[GateResult] = [
        GateResult(
            gate="circuit_breaker_clear",
            passed=not circuit_breaker_locked,
            detail="OK" if not circuit_breaker_locked else (circuit_breaker_reason or "LOCKED"),
        ),
        GateResult(
            gate="macro_regime_not_halt",
            passed=macro_regime != "HALT",
            detail=f"regime={macro_regime}",
        ),
        GateResult(
            gate="htf_bias_not_opposed",
            passed=htf_aligned,
            detail=f"dir={snapshot.direction}, htf={snapshot.htf_bias}",
        ),
        GateResult(
            gate="sl_distance_bounds",
            passed=float(config["min_sl_pct"]) <= snapshot.sl_distance_pct <= float(config["max_sl_pct"]),
            detail=f"{snapshot.sl_distance_pct:.2f}% in [{config['min_sl_pct']}%, {config['max_sl_pct']}%]",
        ),
        GateResult(
            gate="net_rr_minimum",
            passed=sizing.net_rr >= float(config["min_rr_net"]),
            detail=f"net_rr={sizing.net_rr:.2f} >= {config['min_rr_net']}",
        ),
        GateResult(
            gate="leverage_within_cap",
            passed=sizing.effective_leverage <= max_lev + 1e-6,
            detail=f"lev={sizing.effective_leverage:.2f}x <= {max_lev}x",
        ),
        GateResult(
            gate="liq_price_safe_margin",
            passed=sizing.liq_safe,
            detail=f"sl={snapshot.structural_sl:.1f}, est_liq={sizing.est_liq_price:.1f}",
        ),
        GateResult(
            gate="min_confluences_met",
            passed=flags.count >= int(config["min_confluences"]),
            detail=f"count={flags.count} >= {config['min_confluences']}",
        ),
    ]

    if active_filters.get("require_spot_leads_perp_cvd"):
        hard_gates.append(
            GateResult(
                gate="ablation_spot_leads_perp_cvd",
                passed=flags.spot_leads_perp_cvd,
                detail=f"spot={snapshot.spot_cvd_delta:.1f}, perp={snapshot.perp_cvd_delta:.1f}",
            )
        )
    if active_filters.get("require_oi_regime_aligned"):
        hard_gates.append(
            GateResult(
                gate="ablation_oi_regime_aligned",
                passed=flags.oi_regime_aligned,
                detail=f"regime={snapshot.oi_price_regime}",
            )
        )
    if active_filters.get("require_funding_favorable"):
        hard_gates.append(
            GateResult(
                gate="ablation_funding_favorable",
                passed=flags.funding_and_basis_favorable,
                detail=f"fr={snapshot.funding_rate_8h:.5f}, basis={snapshot.perp_spot_basis_bps:.1f}bps",
            )
        )
    if active_filters.get("require_atr_healthy"):
        hard_gates.append(
            GateResult(
                gate="ablation_atr_healthy",
                passed=flags.atr_volatility_healthy,
                detail=f"atr={snapshot.atr_pct:.2f}%",
            )
        )

    veto_reasons = [f"{g.gate}: {g.detail}" for g in hard_gates if not g.passed]
    decision = "APPROVED" if not veto_reasons else "REJECTED"

    return TradeProposal(
        proposal_id=f"prop_{snapshot.timestamp_ms}",
        snapshot_id=snapshot.snapshot_id,
        timestamp_ms=snapshot.timestamp_ms,
        symbol=snapshot.symbol,
        direction=snapshot.direction,
        decision=decision,
        hard_gates=hard_gates,
        confluences=flags,
        entry_price=snapshot.entry_price,
        stop_loss=snapshot.structural_sl,
        take_profit=snapshot.structural_tp,
        qty_btc=sizing.qty_btc,
        notional_usdt=sizing.notional_usdt,
        effective_leverage=sizing.effective_leverage,
        risk_usdt=sizing.risk_usdt,
        gross_rr=sizing.gross_rr,
        net_rr=sizing.net_rr,
        est_liq_price=sizing.est_liq_price,
        veto_reasons=veto_reasons,
    )
