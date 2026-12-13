from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal
import uuid

GradeStatus = Literal["PASS", "REJECT", "IGNORED", "NEEDS_SL"]
Direction = Literal["LONG", "SHORT"]
IntelSourceType = Literal["X", "YOUTUBE", "NOTE"]
IntelBias = Literal["BULLISH", "BEARISH", "NEUTRAL", "MIXED"]


@dataclass(frozen=True)
class AdvisorEvent:
    """Validated-by-storage immutable envelope for an Advisor domain event."""

    event_type: str
    aggregate_type: str
    aggregate_id: str
    occurred_at_utc: datetime
    source: str
    actor: str
    payload: dict[str, Any]
    schema_version: int = 1
    event_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    correlation_id: str | None = None
    causation_id: str | None = None
    idempotency_key: str | None = None


def utc_now() -> datetime:
    return datetime.now(tz=timezone.utc)


def to_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def parse_iso_utc(raw: str) -> datetime:
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc)


@dataclass(frozen=True)
class ParsedSignal:
    """Structured output from LLM or deterministic signal extractor."""

    is_trade_signal: bool
    raw_ticker: str | None = None
    symbol: str | None = None
    direction: Direction | None = None
    entry_low: float | None = None
    entry_high: float | None = None
    stop_loss: float | None = None
    take_profit: float | None = None
    leverage: float | None = None
    confidence: float = 0.0
    notes: str = ""
    dca_levels: tuple[float, ...] = ()
    image_unpriced: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class GateCheckResult:
    """Single deterministic rule evaluation outcome."""

    gate_id: str
    passed: bool
    reason_code: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PyramidLeg:
    """Single leg of the CTA 50/30/20 winner pyramid."""

    leg_num: int
    allocation_pct: int
    price: float
    qty: float
    notional_usdt: float
    margin_usdt: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ManualExecutionCard:
    """Deterministic manual execution blueprint emitted for PASS setups."""

    card_id: str
    symbol: str
    tier: str
    direction: Direction
    entry_low: float
    entry_high: float
    entry_ref: float
    initial_stop: float
    sl_distance_pct: float
    atr14_pct: float
    suggested_leverage: float
    est_liq_price: float
    equity_snapshot_usdt: float
    risk_pct_applied: float
    macro_size_mult: float
    funding_size_mult: float
    risk_usdt: float
    full_notional_usdt: float
    full_qty: float
    leg1_notional_usdt: float
    leg1_qty: float
    leg1_margin_usdt: float
    pyramid_legs: tuple[PyramidLeg, ...]
    warnings: tuple[str, ...]
    gate_summary: str
    source_label: str
    signal_tp_ref: float | None
    created_at_utc: datetime
    expires_at_utc: datetime
    account_key: str = "v3.5-cta-core-h1"
    bucket: str = "Shared Pool"
    fr_z: float | None = None
    macro_regime: str = "ALLOW"
    heat_used_pct: float | None = None
    heat_cap_pct: float | None = None


@dataclass(frozen=True)
class GradeEvaluation:
    """Complete deterministic ruleset grading verdict."""

    grade: GradeStatus
    symbol: str | None
    direction: Direction | None
    gate_results: tuple[GateCheckResult, ...]
    reject_reasons: tuple[str, ...]
    warnings: tuple[str, ...]
    card: ManualExecutionCard | None
    market_snapshot: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class IntelItem:
    """Normalized Drop-Box intelligence record extracted from X or YouTube."""

    source_type: IntelSourceType
    source_url: str
    ticker: str
    bias: IntelBias
    key_levels: tuple[str, ...]
    timeframe: str
    summary: str
    parser_backend: str
    raw_excerpt: str
    created_at_utc: datetime
    expires_at_utc: datetime
    chart_image_urls: tuple[str, ...] = ()
    chart_status: Literal["NONE", "PRICED_CHART", "UNPRICED_CHART"] = "NONE"
    extracted_direction: Direction | None = None
    extracted_entry: float | None = None
    extracted_stop_loss: float | None = None
    extracted_take_profit: float | None = None


@dataclass(frozen=True)
class CorePositionSnapshot:
    """Read-only snapshot of an open v3.2-cta-core paper position."""

    symbol: str
    sleeve: str
    tier: str
    direction: str
    leverage: float
    entry: float
    trail_stop: float
    qty: float
    notional: float
    risk_usdt: float
    margin_allocated_usdt: float
    unrealized_pnl_usdt: float | None = None
    legs_filled: int = 1
    funding_pnl: float = 0.0
    mark_price: float | None = None


@dataclass(frozen=True)
class CoreStateSnapshot:
    """Read-only snapshot of frozen v3.2-cta-core paper state."""

    source: str
    strategy_version: str
    mode: str
    equity_usdt: float
    open_positions: tuple[CorePositionSnapshot, ...]
    week_counts: dict[str, int]
    cb_locked: bool
    cb_reason: str | None
    last_scan_utc: str | None
    macro_regime: str
    positioning: dict[str, Any] = field(default_factory=dict)
    macro_sentinel_override: dict[str, Any] | None = None
    active_risk_pct: float = 5.0
    h1_tier: str = "NORMAL_5PCT"


@dataclass(frozen=True)
class SymbolMarketSnapshot:
    """Live Binance 4H/1H structure + funding/OI snapshot for a Core-6 symbol."""

    symbol: str
    live_price: float
    change_24h_pct: float
    ema50_4h: float
    ema150_4h: float
    trend_4h: Literal["BULL", "BEAR"]
    atr14_4h_pct: float
    ema20_1h: float
    ema50_1h: float
    rsi14_1h: float
    trend_1h: Literal["BULL", "BEAR"]
    funding_rate_8h: float
    fr_z: float
    oi_change_24h_pct: float | None
    as_of_utc: str
    donchian24_high: float | None = None
    donchian24_low: float | None = None
    vah_7d: float | None = None
    val_7d: float | None = None
    poc_7d: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BriefPayload:
    """Aggregated 19:15 ICT Pre-NYC Session Brief artifact."""

    brief_date_ict: str
    generated_at_utc: datetime
    rendered_text: str
    chunks: tuple[str, ...]
    market_snapshot: dict[str, Any]
    engine_snapshot: dict[str, Any]
    included_signal_ids: tuple[int, ...]
    included_intel_ids: tuple[int, ...]
