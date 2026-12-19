from __future__ import annotations

from dataclasses import asdict, dataclass, field
from math import isclose, isfinite
from typing import Any, Literal


Direction = Literal["LONG", "SHORT"]
Decision = Literal["APPROVED", "REJECTED"]
ExitReason = Literal["TP_HIT", "SL_HIT", "TIME_STOP", "END_OF_DATA", "KILL_SWITCH"]


@dataclass
class Candle:
    open_time_ms: int
    close_time_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    taker_buy_volume: float
    # Exact bar-level CVD delta = taker_buy - taker_sell = 2*taker_buy - total
    @property
    def cvd_delta(self) -> float:
        return (2.0 * self.taker_buy_volume) - self.volume


@dataclass
class FundingPoint:
    funding_time_ms: int
    funding_rate: float
    mark_price: float | None = None


def merge_funding_observation(previous: FundingPoint | None, current: FundingPoint) -> FundingPoint:
    """Validate one venue observation and retain the known mark on duplicate records."""
    mark = current.mark_price
    if not isfinite(current.funding_rate):
        raise ValueError("Invalid funding rate")
    if mark is not None and (not isfinite(mark) or mark <= 0):
        raise ValueError("Invalid funding mark")
    if previous is None:
        return current
    if (
        previous.funding_time_ms != current.funding_time_ms
        or not isclose(previous.funding_rate, current.funding_rate, rel_tol=0, abs_tol=1e-12)
        or (previous.mark_price is not None and mark is not None and previous.mark_price != mark)
    ):
        raise ValueError("Conflicting funding observations")
    return previous if mark is None and previous.mark_price is not None else current


@dataclass
class OpenInterestPoint:
    timestamp_ms: int
    open_interest: float
    open_interest_value: float


@dataclass
class GateResult:
    gate: str
    passed: bool
    detail: str


@dataclass
class ConfluenceFlags:
    spot_leads_perp_cvd: bool
    oi_regime_aligned: bool
    funding_and_basis_favorable: bool
    atr_volatility_healthy: bool

    @property
    def count(self) -> int:
        return sum(
            [
                self.spot_leads_perp_cvd,
                self.oi_regime_aligned,
                self.funding_and_basis_favorable,
                self.atr_volatility_healthy,
            ]
        )

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["count"] = self.count
        return d


@dataclass
class TriggerSnapshot:
    snapshot_id: str
    timestamp_ms: int
    symbol: str
    timeframe: str
    direction: Direction
    setup_type: str
    entry_price: float
    structural_sl: float
    structural_tp: float
    sl_distance_pct: float
    htf_bias: str
    swept_level: float
    perp_cvd_delta: float
    spot_cvd_delta: float
    spot_leads_perp_cvd: bool
    oi_change_pct: float
    oi_price_regime: str
    funding_rate_8h: float
    perp_spot_basis_bps: float
    atr_pct: float
    volatility_regime: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TradeProposal:
    proposal_id: str
    snapshot_id: str
    timestamp_ms: int
    symbol: str
    direction: Direction
    decision: Decision
    hard_gates: list[GateResult]
    confluences: ConfluenceFlags
    entry_price: float
    stop_loss: float
    take_profit: float
    qty_btc: float
    notional_usdt: float
    effective_leverage: float
    risk_usdt: float
    gross_rr: float
    net_rr: float
    est_liq_price: float
    veto_reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "snapshot_id": self.snapshot_id,
            "timestamp_ms": self.timestamp_ms,
            "symbol": self.symbol,
            "direction": self.direction,
            "decision": self.decision,
            "hard_gates": [asdict(g) for g in self.hard_gates],
            "confluences": self.confluences.to_dict(),
            "entry_price": round(self.entry_price, 2),
            "stop_loss": round(self.stop_loss, 2),
            "take_profit": round(self.take_profit, 2),
            "qty_btc": round(self.qty_btc, 6),
            "notional_usdt": round(self.notional_usdt, 2),
            "effective_leverage": round(self.effective_leverage, 2),
            "risk_usdt": round(self.risk_usdt, 2),
            "gross_rr": round(self.gross_rr, 2),
            "net_rr": round(self.net_rr, 2),
            "est_liq_price": round(self.est_liq_price, 2),
            "veto_reasons": self.veto_reasons,
        }


@dataclass
class ClosedTrade:
    trade_id: str
    mode: str
    direction: Direction
    setup_type: str
    opened_at_ms: int
    closed_at_ms: int
    entry_price: float
    exit_price: float
    stop_loss: float
    take_profit: float
    qty_btc: float
    notional_usdt: float
    leverage: float
    risk_usdt: float
    gross_pnl_usdt: float
    fees_usdt: float
    funding_pnl_usdt: float
    net_pnl_usdt: float
    net_r: float
    mae_r: float
    mfe_r: float
    exit_reason: ExitReason
    confluence_count: int
    confluences: dict[str, Any]
    equity_after_usdt: float

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "entry_price": round(self.entry_price, 2),
            "exit_price": round(self.exit_price, 2),
            "stop_loss": round(self.stop_loss, 2),
            "take_profit": round(self.take_profit, 2),
            "qty_btc": round(self.qty_btc, 6),
            "notional_usdt": round(self.notional_usdt, 2),
            "leverage": round(self.leverage, 2),
            "risk_usdt": round(self.risk_usdt, 2),
            "gross_pnl_usdt": round(self.gross_pnl_usdt, 2),
            "fees_usdt": round(self.fees_usdt, 2),
            "funding_pnl_usdt": round(self.funding_pnl_usdt, 2),
            "net_pnl_usdt": round(self.net_pnl_usdt, 2),
            "net_r": round(self.net_r, 3),
            "mae_r": round(self.mae_r, 3),
            "mfe_r": round(self.mfe_r, 3),
            "equity_after_usdt": round(self.equity_after_usdt, 2),
        }
