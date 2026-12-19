"""Deterministic execution calculations for the opt-in PR #2C policy."""

from collections.abc import Callable, Collection, Iterable
from dataclasses import asdict, dataclass, replace
from math import isfinite
from typing import Any

from engine.features.causal_smc import compute_causal_atr_pct
from engine.models import Candle, Direction, FundingPoint, merge_funding_observation
from engine.providers.binance_rest import FUNDING_DEVIATION_MS, missing_funding_slots


EXECUTION_POLICY = "pr2c-v1"
MODEL_APPROX_MMR = "MODEL_APPROX_MMR"
# Static point-in-time approximation assembled from the approved plan's dated
# Binance announcements. This table is not historical venue bracket coverage.
MMR_SNAPSHOT = "pr2c-core6-static-v1"
ACCOUNT_MARGIN_FRACTION = 0.95


@dataclass(frozen=True)
class MaintenanceBracket:
    cap_usdt: float
    rate: float
    deduction_usdt: float
    source: str = MODEL_APPROX_MMR
    snapshot: str = MMR_SNAPSHOT


_MAINTENANCE_BRACKETS = {
    "BTCUSDT": (MaintenanceBracket(300_000, .004, 0), MaintenanceBracket(800_000, .005, 300)),
    "ETHUSDT": (MaintenanceBracket(300_000, .004, 0), MaintenanceBracket(800_000, .005, 300)),
    "SOLUSDT": (MaintenanceBracket(50_000, .005, 0), MaintenanceBracket(400_000, .0065, 75)),
    "BNBUSDT": (
        MaintenanceBracket(10_000, .005, 0), MaintenanceBracket(50_000, .006, 10),
        MaintenanceBracket(100_000, .01, 210), MaintenanceBracket(500_000, .02, 1210),
    ),
    "XRPUSDT": (
        MaintenanceBracket(10_000, .0065, 0), MaintenanceBracket(150_000, .01, 35),
        MaintenanceBracket(400_000, .0125, 410),
    ),
    "LINKUSDT": (
        MaintenanceBracket(10_000, .005, 0), MaintenanceBracket(50_000, .01, 50),
        MaintenanceBracket(160_000, .015, 300), MaintenanceBracket(800_000, .02, 1100),
    ),
}


def _finite_positive(value: float | None) -> bool:
    return value is not None and isfinite(value) and value > 0


def maintenance_bracket(symbol: str, mark_notional: float) -> MaintenanceBracket | None:
    if not _finite_positive(mark_notional):
        return None
    return next((b for b in _MAINTENANCE_BRACKETS.get(symbol, ()) if mark_notional <= b.cap_usdt), None)


@dataclass(frozen=True)
class LiquidationEstimate:
    price: float | None
    status: str
    bracket: MaintenanceBracket | None = None


def valid_liquidation_price(status: str, price: float | None) -> float | None:
    """Read an estimate without treating zero or unverified persisted values as triggers."""
    return price if status == "VALID" and _finite_positive(price) else None


def isolated_liquidation(
    symbol: str, direction: Direction, entry_price: float, quantity: float, collateral_usdt: float,
) -> LiquidationEstimate:
    """Solve equity at mark = maintenance, selecting the bracket at the solved mark."""
    if direction not in ("LONG", "SHORT") or not all(
        _finite_positive(value) for value in (entry_price, quantity, collateral_usdt)
    ):
        return LiquidationEstimate(None, "INSUFFICIENT_STATE")

    sign = 1 if direction == "LONG" else -1
    if symbol in _MAINTENANCE_BRACKETS and direction == "LONG" and collateral_usdt >= quantity * entry_price:
        return LiquidationEstimate(None, "NO_POSITIVE_THRESHOLD")
    for bracket in _MAINTENANCE_BRACKETS.get(symbol, ()):
        boundary_notional = (
            sign * quantity * entry_price - collateral_usdt - bracket.deduction_usdt
        ) / (sign - bracket.rate)
        if maintenance_bracket(symbol, boundary_notional) == bracket:
            price = boundary_notional / quantity
            if _finite_positive(price):
                return LiquidationEstimate(price, "VALID", bracket)
    return LiquidationEstimate(None, "UNSUPPORTED_ESTIMATE")


def allows_isolated_fill(
    realized_equity: float,
    allocated_margins: Iterable[float | None],
    fill_price: float,
    quantity: float,
    leverage: float | None,
    *,
    entry_fee: float = 0.0,
) -> bool:
    """Gate a filled leg using projected account margin and post-fee realized equity."""
    if not isfinite(entry_fee) or entry_fee < 0 or not all(
        _finite_positive(value) for value in (realized_equity - entry_fee, fill_price, quantity, leverage)
    ):
        return False
    allocated = 0.0
    for margin in allocated_margins:
        if margin is None or not isfinite(margin) or margin < 0:
            return False
        allocated += margin
    return allocated + fill_price * quantity / leverage <= ACCOUNT_MARGIN_FRACTION * (realized_equity - entry_fee)


def gross_stop_exposure(
    direction: Direction, stop_price: float, legs: Iterable[tuple[float, float]],
) -> float | None:
    """Gross stop loss using actual fill prices and quantities, excluding friction."""
    if direction not in ("LONG", "SHORT") or not _finite_positive(stop_price):
        return None
    sign = 1 if direction == "LONG" else -1
    exposure = 0.0
    for entry_price, quantity in legs:
        if not _finite_positive(entry_price) or not _finite_positive(quantity):
            return None
        exposure += sign * (entry_price - stop_price) * quantity
    return max(0.0, exposure) if isfinite(exposure) else None



@dataclass(frozen=True)
class BarPrices:
    open: float
    high: float
    low: float

    def __post_init__(self) -> None:
        if not all(_finite_positive(p) for p in (self.open, self.high, self.low)) or not (
            self.low <= self.open <= self.high
        ):
            raise ValueError("Invalid bar prices")


@dataclass(frozen=True)
class OpenPosition:
    symbol: str
    direction: Direction
    entry_price: float
    quantity: float
    allocated_margin: float | None
    leverage: float | None
    stop_price: float
    est_liq_price: float | None
    est_liq_price_status: str


@dataclass(frozen=True)
class PendingAdd:
    leg: int
    trigger: float
    quantity: float


@dataclass(frozen=True)
class AddFill:
    leg: int
    quantity: float
    price: float
    fee: float


@dataclass(frozen=True)
class ExitFill:
    reason: str
    price: float
    trigger_source: str
    ambiguous: bool = False
    at_open: bool = False


@dataclass(frozen=True)
class BarFills:
    position: OpenPosition
    pending: tuple[PendingAdd, ...]
    adds: tuple[AddFill, ...]
    skipped_legs: tuple[tuple[int, str], ...]
    exit: ExitFill | None
    ambiguous_add_stop: bool
    scenario: str


def _protective_exit(
    position: OpenPosition, trade: BarPrices, mark: BarPrices | None, slip: float,
    *, opening_only: bool, stop_time_ms: int | None, liq_time_ms: int | None, check_open: bool = True,
) -> ExitFill | None:
    long = position.direction == "LONG"
    mark_bar = mark if mark is not None else trade
    mark_source = "MARK_OHLC" if mark is not None else "PROXY_PERP_OHLC"
    stop = position.stop_price
    liq = valid_liquidation_price(position.est_liq_price_status, position.est_liq_price)

    def crossed(price: float, threshold: float | None) -> bool:
        return threshold is not None and (price <= threshold if long else price >= threshold)

    stop_gap = check_open and crossed(trade.open, stop)
    liq_gap = check_open and crossed(mark_bar.open, liq)
    factor = 1 - slip if long else 1 + slip
    if liq_gap:
        return ExitFill("LIQUIDATION", trade.open * factor, mark_source, ambiguous=stop_gap, at_open=True)
    if stop_gap:
        return ExitFill("GAP_THROUGH_STOP", trade.open * factor, "TRADE_OHLC", at_open=True)
    if opening_only:
        return None

    stop_hit = crossed(trade.low if long else trade.high, stop)
    liq_hit = crossed(mark_bar.low if long else mark_bar.high, liq)
    ambiguous = False
    if stop_hit and liq_hit and liq is not None:
        if stop_time_ms is not None and liq_time_ms is not None:
            ambiguous = stop_time_ms == liq_time_ms
            liq_hit = liq_time_ms <= stop_time_ms
        elif mark is None and stop != liq:
            liq_hit = liq > stop if long else liq < stop
        else:
            ambiguous = True
    if liq_hit and liq is not None:
        return ExitFill("LIQUIDATION", liq * factor, mark_source, ambiguous)
    if stop_hit:
        return ExitFill("TRAIL_STOP", stop * factor, "TRADE_OHLC")
    return None


def resolve_bar_fills(
    position: OpenPosition,
    trade: BarPrices,
    pending: Iterable[PendingAdd],
    realized_equity: float,
    *,
    other_margins: Iterable[float | None] = (),
    mark: BarPrices | None = None,
    stop_time_ms: int | None = None,
    liq_time_ms: int | None = None,
    filter_quantity: Callable[[float, float], float] | None = None,
    stop_before_add: bool = False,
    slip: float = .00015,
    fee_rt: float = .001,
) -> BarFills:
    """Resolve a closed bar. Return a new position and leave rejected legs eligible."""
    if position.direction not in ("LONG", "SHORT") or not _finite_positive(position.stop_price):
        raise ValueError("Invalid protective stop")
    if not (isfinite(slip) and 0 <= slip < 1 and isfinite(fee_rt) and fee_rt >= 0):
        raise ValueError("Invalid execution friction")

    pending_orders = tuple(sorted(pending, key=lambda order: order.leg))
    margins = tuple(other_margins)
    scenario = "stop_before_add" if stop_before_add else "add_before_stop"
    price_evidence = dict(mark=mark, slip=slip, stop_time_ms=stop_time_ms, liq_time_ms=liq_time_ms)
    opening_exit = _protective_exit(position, trade, opening_only=True, **price_evidence)
    if opening_exit is not None:
        return BarFills(position, (), (), (), opening_exit, False, scenario)

    long = position.direction == "LONG"
    entry_factor = 1 + slip if long else 1 - slip
    adds: list[AddFill] = []
    missed: list[PendingAdd] = []
    skipped: list[tuple[int, str]] = []
    stop_hit = trade.low <= position.stop_price if long else trade.high >= position.stop_price
    ambiguous = False
    for order in pending_orders:
        touched = trade.high >= order.trigger if long else trade.low <= order.trigger
        if not touched:
            missed.append(order)
            continue
        at_open = trade.open >= order.trigger if long else trade.open <= order.trigger
        if stop_hit and not at_open:
            ambiguous = True
            if stop_before_add:
                continue

        reference = trade.open if at_open else order.trigger
        price = reference * entry_factor
        qty = filter_quantity(price, order.quantity) if filter_quantity is not None else order.quantity
        fee = qty * price * fee_rt / 2
        if not _finite_positive(qty) or qty > order.quantity:
            skipped.append((order.leg, "EXCHANGE_FILTER"))
        elif not allows_isolated_fill(
            realized_equity, (*margins, position.allocated_margin), price, qty, position.leverage, entry_fee=fee,
        ):
            skipped.append((order.leg, "MARGIN_LIMIT"))
        else:
            total_qty = position.quantity + qty
            avg_entry = (position.quantity * position.entry_price + qty * price) / total_qty
            collateral = position.allocated_margin + price * qty / position.leverage
            estimate = isolated_liquidation(position.symbol, position.direction, avg_entry, total_qty, collateral)
            if estimate.status not in ("VALID", "NO_POSITIVE_THRESHOLD"):
                skipped.append((order.leg, "LIQUIDATION_ESTIMATE_UNAVAILABLE"))
            else:
                position = replace(position, entry_price=avg_entry, quantity=total_qty,
                                   allocated_margin=collateral, est_liq_price=estimate.price,
                                   est_liq_price_status=estimate.status)
                adds.append(AddFill(order.leg, qty, price, fee))
                realized_equity -= fee
                # An opening add can change the threshold at the open. An inferred
                # later fill cannot create a new opening breach retrospectively.
                if at_open:
                    opening_exit = _protective_exit(position, trade, opening_only=True, **price_evidence)
                    if opening_exit is not None:
                        return BarFills(position, (), tuple(adds), tuple(skipped), opening_exit, ambiguous, scenario)
                continue
        missed.append(order)

    exit_fill = _protective_exit(
        position, trade, opening_only=False, check_open=False, **price_evidence,
    )
    # A skipped add remains pending only while the position survives.
    return BarFills(position, tuple(missed) if exit_fill is None else (), tuple(adds), tuple(skipped),
                    exit_fill, ambiguous, scenario)


@dataclass(frozen=True)
class LiquidationCashFlow:
    gross_pnl: float
    exit_fee: float
    clearance_fee: float
    clearance_source: str
    raw_position_pnl: float
    position_pnl: float
    close_cash_delta: float
    shortfall: float


def liquidation_cash_flow(
    symbol: str,
    direction: Direction,
    entry_price: float,
    quantity: float,
    exit_price: float,
    allocated_margin: float,
    booked_entry_fees: float,
    *,
    fee_rt: float = .001,
    clearance_rate: float | None = None,
) -> LiquidationCashFlow:
    """Limit the liquidation loss to isolated margin, including booked entry fees."""
    if direction not in ("LONG", "SHORT") or not all(
        _finite_positive(value) for value in (entry_price, quantity, exit_price, allocated_margin)
    ):
        raise ValueError("Invalid liquidation position")
    if clearance_rate is not None:
        clearance_source = "SENSITIVITY"
    elif symbol in {"BTCUSDT", "ETHUSDT", "XRPUSDT", "LINKUSDT"}:
        clearance_source = "PUBLIC_RULES_SNAPSHOT"
    else:
        clearance_source = "UNVERIFIED_MODEL_ASSUMPTION"
    rate = .0125 if clearance_rate is None else clearance_rate
    if not all(isfinite(value) and value >= 0 for value in (booked_entry_fees, fee_rt, rate)):
        raise ValueError("Invalid liquidation friction")
    gross = (exit_price - entry_price) * quantity * (1 if direction == "LONG" else -1)
    notional = exit_price * quantity
    exit_fee = notional * fee_rt / 2
    clearance = notional * rate
    raw = gross - booked_entry_fees - exit_fee - clearance
    if not isfinite(raw):
        raise ValueError("Invalid liquidation cash flow")
    capped = max(raw, -allocated_margin)
    return LiquidationCashFlow(gross, exit_fee, clearance, clearance_source, raw, capped,
                               capped + booked_entry_fees, capped - raw)



@dataclass(frozen=True)
class FundingLeg:
    entry_ms: int
    quantity: float
    exit_ms: int | None = None
    alternate_entry_ms: int | None = None
    alternate_exit_ms: int | None = None

    def active(self, at_ms: int, *, alternate_entry: bool = False, alternate_exit: bool = False) -> bool:
        entry = self.alternate_entry_ms if alternate_entry and self.alternate_entry_ms is not None else self.entry_ms
        exit_at = self.alternate_exit_ms if alternate_exit and self.alternate_exit_ms is not None else self.exit_ms
        return entry < at_ms and (exit_at is None or at_ms <= exit_at)


@dataclass(frozen=True)
class FundingSettlement:
    funding_time_ms: int
    effective_bound_ms: int
    rate: float | None
    quantity: float
    mark_price: float | None
    mark_source: str
    cash_flow: float | None
    flags: tuple[str, ...]
    alternate_quantities: tuple[float, ...]
    alternate_cash_flows: tuple[float | None, ...]


def _funding_timing_uncertain(leg: FundingLeg, timestamp: int) -> bool:
    for base, alternate in ((leg.entry_ms, leg.alternate_entry_ms), (leg.exit_ms, leg.alternate_exit_ms)):
        if base is not None and abs(timestamp - base) <= FUNDING_DEVIATION_MS:
            return True
        if base is not None and alternate is not None and (
            min(base, alternate) - FUNDING_DEVIATION_MS <= timestamp
            <= max(base, alternate) + FUNDING_DEVIATION_MS
        ):
            return True
    return False


def settle_bar_funding(
    points: Iterable[FundingPoint],
    legs: Iterable[FundingLeg],
    direction: Direction,
    previous_close_ms: int,
    close_ms: int,
    *,
    historical_perp_close: float | None = None,
    applied_funding_times: Collection[int] = (),
    use_bar_bounds: bool = True,
    previous_funding_cutoff_ms: int | None = None,
    missing_slots: Iterable[int] = (),
) -> tuple[FundingSettlement, ...]:
    """Value a position's funding facts without mutating it or posting to a ledger.

    Adjacent bars own disjoint raw timestamp intervals. For inferred bar-level
    fills only, normalize closing-boundary jitter for quantity attribution. Keep
    the raw event time for replay, valuation provenance and the idempotency key.
    Only a caller that commits a cash flow can mark its raw time as applied.
    """
    if direction not in ("LONG", "SHORT") or close_ms <= previous_close_ms:
        raise ValueError("Invalid funding interval or direction")
    position_legs = tuple(legs)
    if any(not _finite_positive(leg.quantity) for leg in position_legs):
        raise ValueError("Invalid settled quantity")
    boundary_ms = close_ms + 1
    previous_cutoff = (previous_close_ms + 1 + FUNDING_DEVIATION_MS if previous_funding_cutoff_ms is None
                       else previous_funding_cutoff_ms)
    cutoff = boundary_ms + FUNDING_DEVIATION_MS

    sign = -1 if direction == "LONG" else 1
    by_time: dict[int, FundingPoint] = {}
    for point in points:
        timestamp = point.funding_time_ms
        if previous_cutoff < timestamp <= cutoff:
            by_time[timestamp] = merge_funding_observation(by_time.get(timestamp), point)

    settlements = []
    for timestamp in sorted(by_time.keys() | set(missing_slots)):
        if timestamp in applied_funding_times:
            continue
        point = by_time.get(timestamp)
        jittered = timestamp >= boundary_ms
        effective = boundary_ms if jittered and use_bar_bounds else timestamp
        qty = sum(leg.quantity for leg in position_legs if leg.active(effective))
        alternate_quantities = {
            sum(leg.quantity for leg in position_legs
                if leg.active(effective, alternate_entry=entry, alternate_exit=exit_at))
            for entry, exit_at in ((True, False), (False, True), (True, True))
        }
        if effective != timestamp:
            alternate_quantities.add(sum(leg.quantity for leg in position_legs if leg.active(timestamp)))
        alternate_quantities.discard(qty)
        alternatives = tuple(sorted(alternate_quantities))

        if point is None:
            if not qty and not alternatives:
                continue
            mark, source = None, "UNAVAILABLE"
        elif point.mark_price is not None:
            mark, source = point.mark_price, "VENUE_MARK"
        elif historical_perp_close is not None and _finite_positive(historical_perp_close):
            mark, source = historical_perp_close, "PROXY_PERP_CLOSE"
        else:
            mark, source = None, "UNAVAILABLE"

        def cash_flow(quantity: float) -> float | None:
            if quantity == 0:
                return 0.0
            if mark is None or point is None:
                return None
            result = sign * quantity * mark * point.funding_rate
            if not isfinite(result):
                raise ValueError("Non-finite funding cash flow")
            return result

        flags = []
        if jittered or any(_funding_timing_uncertain(leg, timestamp) for leg in position_legs):
            flags.append("AMBIGUOUS_FUNDING_TIMING")
        if point is None:
            flags.append("MISSING_FUNDING_SETTLEMENT")
        elif mark is None and (qty or any(alternatives)):
            flags.append("MISSING_FUNDING_MARK")
        settlements.append(FundingSettlement(
            timestamp, effective, point.funding_rate if point else None, qty, mark, source, cash_flow(qty),
            tuple(flags), alternatives, tuple(cash_flow(alt) for alt in alternatives),
        ))
    return tuple(settlements)


def candidate_enabled(identity: dict[str, Any]) -> bool:
    policy = identity.get("execution_policy")
    if policy not in (None, EXECUTION_POLICY):
        raise ValueError("Unknown execution policy")
    return policy == EXECUTION_POLICY


def _position_fees(pos: dict[str, Any], fee_rt: float) -> dict[str, float]:
    return pos.get("fee_basis") or {
        "booked_entry_fees": 0.0,
        "legacy_entry_fees_due": (pos.get("notional") or pos["entry"] * pos["qty"]) * fee_rt / 2,
    }


def _position_exposure(pos: dict[str, Any]) -> dict[str, Any]:
    filled = [(pos["entry"], pos["qty"])]
    future = [(leg["px"], leg["qty"]) for leg in pos.get("pending_legs", ()) if not leg["filled"]]
    supported = pos.get("est_liq_price_status") in ("VALID", "NO_POSITIVE_THRESHOLD")
    return {
        "nominal_risk_usdt": pos.get("risk_usdt"),
        "gross_stop_exposure_usdt": gross_stop_exposure(pos["direction"], pos["trail_stop"], filled)
        if supported else None,
        "contingent_stop_exposure_usdt": gross_stop_exposure(
            pos["direction"], pos["trail_stop"], filled + future,
        ) if supported else None,
        "est_liq_price": valid_liquidation_price(pos.get("est_liq_price_status"), pos.get("est_liq_price")),
        "est_liq_price_status": pos.get("est_liq_price_status", "INSUFFICIENT_STATE"),
        "allocated_margin_usdt": pos.get("margin_allocated_usdt"),
        "model": MODEL_APPROX_MMR,
        "snapshot": MMR_SNAPSHOT,
    }


def candidate_risk_blocked(state: dict[str, Any]) -> bool:
    return bool(state.get("unsettled_funding")) or any(
        pos.get("est_liq_price_status") not in ("VALID", "NO_POSITIVE_THRESHOLD")
        or (pos["est_liq_price_status"] == "VALID" and valid_liquidation_price(
            pos["est_liq_price_status"], pos.get("est_liq_price"),
        ) is None)
        for pos in state["open_positions"].values()
    )


def candidate_open_position(state: dict[str, Any], pos: dict[str, Any], fee_rt: float) -> bool:
    equity = state["equity_usdt"]
    margins = (p.get("margin_allocated_usdt") for p in state["open_positions"].values())
    fee = pos["notional"] * fee_rt / 2
    if candidate_risk_blocked(state) or not allows_isolated_fill(
        equity, margins, pos["entry"], pos["qty"], pos["leverage"], entry_fee=fee,
    ):
        return False
    margin = pos["notional"] / pos["leverage"]
    estimate = isolated_liquidation(pos["symbol"], pos["direction"], pos["entry"], pos["qty"], margin)
    if estimate.status not in ("VALID", "NO_POSITIVE_THRESHOLD"):
        return False
    pos.update(margin_allocated_usdt=margin, est_liq_price=estimate.price,
               est_liq_price_status=estimate.status, execution_policy=EXECUTION_POLICY,
               fee_basis={"booked_entry_fees": fee, "legacy_entry_fees_due": 0.0})
    pos["exposure"] = _position_exposure(pos)
    state["equity_usdt"] = equity - fee
    return True


def candidate_mtm_equity(state: dict[str, Any], marks: dict[str, float], fee_rt: float) -> float:
    equity = state["equity_usdt"]
    for pos in state["open_positions"].values():
        mark = marks[pos["symbol"]]
        sign = 1 if pos["direction"] == "LONG" else -1
        equity += sign * (mark - pos["entry"]) * pos["qty"] + pos["funding_pnl"]
        equity -= pos["qty"] * mark * fee_rt / 2 + _position_fees(pos, fee_rt)["legacy_entry_fees_due"]
    if not isfinite(equity):
        raise ValueError("Non-finite PAPER mark-to-market")
    return equity


def candidate_funding_blocked(
    state: dict[str, Any], frames: dict[str, dict[str, Any]],
) -> bool:
    """Check current position inputs account-wide before any symbol can increase risk."""
    for pos in state["open_positions"].values():
        frame = frames.get(pos["symbol"])
        if frame is None or frame["bar"].close_time_ms <= frame["prev_seen_ms"]:
            continue
        bar = frame["bar"]
        previous = frame["prev_seen_ms"] or frame["perp"][frame["idx"] - 1].close_time_ms
        handoff = pos.get("legacy_funding_through_ms")
        cutoff = handoff if handoff is not None else previous + 1 + FUNDING_DEVIATION_MS
        cutoff = max(cutoff, pos.get("funding_cursor_ms", 0))
        boundary = bar.close_time_ms + 1
        funding = frame["funding"]
        if missing_funding_slots(funding, previous + 1, boundary) or (
            handoff is not None and missing_funding_slots(funding, handoff, handoff + 1)
        ) or any(point.mark_price is None and cutoff < point.funding_time_ms <= boundary + FUNDING_DEVIATION_MS
                 for point in funding):
            return True
    return False


def manage_candidate_position(
    state: dict[str, Any],
    pos_key: str,
    perp: list[Candle],
    index: int,
    funding: list[FundingPoint],
    prev_seen_ms: int,
    *,
    account_key: str,
    fee_rt: float,
    slip: float,
    pyramid_fills: list[dict[str, Any]],
    bar_flags: dict[str, Any],
    filter_quantity: Callable[[float, float], float] | None = None,
    historical_funding: bool = False,
    funding_blocked: bool = False,
) -> dict[str, Any] | None:
    """Manage an existing opt-in PAPER position without performing I/O."""
    pos = state["open_positions"][pos_key]
    bar = perp[index]
    before_qty = pos["qty"]
    fees = _position_fees(pos, fee_rt)
    # Pending rows retain their original slot numbers even as earlier legs fill.
    pending_by_leg = {
        offset: leg for offset, leg in enumerate(pos.get("pending_legs", ()), 2) if not leg["filled"]
    }
    pending = [] if funding_blocked or candidate_risk_blocked(state) else [
        PendingAdd(number, leg["px"], leg["qty"]) for number, leg in pending_by_leg.items()
    ]
    position = OpenPosition(
        pos["symbol"], pos["direction"], pos["entry"], before_qty, pos.get("margin_allocated_usdt"),
        pos.get("leverage"), pos["trail_stop"], pos.get("est_liq_price"),
        pos.get("est_liq_price_status", "INSUFFICIENT_STATE"),
    )
    result = resolve_bar_fills(
        position, BarPrices(bar.open, bar.high, bar.low), pending, state["equity_usdt"],
        other_margins=(p.get("margin_allocated_usdt") for k, p in state["open_positions"].items()
                       if k != pos_key),
        filter_quantity=filter_quantity, slip=slip, fee_rt=fee_rt,
    )
    exit_fill = result.exit
    boundary = bar.close_time_ms + 1
    exit_gap = exit_fill is not None and exit_fill.at_open
    exit_ms = (bar.open_time_ms if exit_gap else boundary) if exit_fill else None
    alternate_exit_ms = bar.open_time_ms if exit_fill and not exit_gap else None
    funding_legs = [FundingLeg(pos["opened_at_ms"] + 1, before_qty, exit_ms,
                              alternate_exit_ms=alternate_exit_ms)]
    for add in result.adds:
        pending_leg = pending_by_leg[add.leg]
        at_open = bar.open >= pending_leg["px"] if pos["direction"] == "LONG" else bar.open <= pending_leg["px"]
        funding_legs.append(FundingLeg(
            bar.open_time_ms if at_open else boundary, add.quantity, exit_ms,
            None if at_open else bar.open_time_ms, alternate_exit_ms,
        ))

    before_ms = prev_seen_ms or perp[index - 1].close_time_ms
    cursor = pos.get("funding_cursor_ms", 0)
    handoff = pos.pop("legacy_funding_through_ms", None)
    evidence = ()
    if handoff is not None:
        # Legacy settled through the previous close. Its post-boundary tail belongs
        # to the inherited quantity even if the new bar exits at the open.
        evidence = tuple(settle_bar_funding(
            (point for point in funding if point.funding_time_ms > cursor),
            [FundingLeg(pos["opened_at_ms"], before_qty)], pos["direction"],
            handoff - 1, handoff, previous_funding_cutoff_ms=handoff,
            historical_perp_close=perp[index - 1].close if historical_funding else None,
            use_bar_bounds=False, missing_slots=missing_funding_slots(funding, handoff, handoff + 1),
        ))
    evidence += tuple(settle_bar_funding(
        (point for point in funding if point.funding_time_ms > cursor), funding_legs,
        pos["direction"], before_ms, bar.close_time_ms,
        historical_perp_close=bar.close if historical_funding else None,
        missing_slots=missing_funding_slots(funding, before_ms + 1, boundary),
    ))
    funding_rows = []
    unsettled = state.get("unsettled_funding", {})
    for item in evidence:
        identity = f"{account_key}:{pos_key}:{pos['opened_at_ms']}:{item.funding_time_ms}"
        if identity in unsettled:
            continue
        row = asdict(item) | {"event_identity": identity}
        funding_rows.append(row)
        if item.cash_flow is None:
            state.setdefault("unsettled_funding", {})[row["event_identity"]] = row | {
                "symbol": pos["symbol"], "direction": pos["direction"], "pos_key": pos_key,
            }
        else:
            pos["funding_pnl"] += item.cash_flow
            pos["funding_cursor_ms"] = max(pos.get("funding_cursor_ms", 0), item.funding_time_ms)

    running_qty = before_qty
    for add in result.adds:
        pending_by_leg[add.leg]["filled"] = True
        pos["legs_filled"] += 1
        running_qty += add.quantity
        fees["booked_entry_fees"] += add.fee
        state["equity_usdt"] -= add.fee
        pos["notional"] += add.quantity * add.price
        pyramid_fills.append({
            "pos_key": pos_key, "symbol": pos["symbol"], "leg_num": add.leg,
            "fill_px": add.price, "new_qty": running_qty, "legs_filled": pos["legs_filled"],
            "opened_at_ms": pos["opened_at_ms"],
        })
    updated = result.position
    active_liq = valid_liquidation_price(updated.est_liq_price_status, updated.est_liq_price)
    liq_status = updated.est_liq_price_status
    if active_liq is None and liq_status == "VALID":
        liq_status = "INSUFFICIENT_STATE"
    pos.update(entry=updated.entry_price, qty=updated.quantity, fee_basis=fees,
               execution_policy=EXECUTION_POLICY, est_liq_price=active_liq,
               est_liq_price_status=liq_status,
               margin_allocated_usdt=updated.allocated_margin)
    pos["exposure"] = _position_exposure(pos)
    bar_flags["ambiguous_count"] += int(result.ambiguous_add_stop)
    sym_flags = bar_flags["by_symbol"].setdefault(pos["symbol"], {})
    sym_flags.update(ambiguous_same_bar_add_stop=result.ambiguous_add_stop,
                     gap_through_stop=bool(exit_fill and exit_fill.reason == "GAP_THROUGH_STOP"),
                     open_vs_stop_delta_bps=(bar.open / pos["trail_stop"] - 1) * 10000 if exit_fill else None,
                     execution_evidence={
                         "execution_policy": EXECUTION_POLICY, "scenario": result.scenario,
                         "adds": [asdict(fill) for fill in result.adds], "skipped_legs": result.skipped_legs,
                         "exit": asdict(exit_fill) if exit_fill else None, "funding": funding_rows,
                         "exposure": pos["exposure"],
                     })
    if exit_fill is None:
        atr = bar.close * compute_causal_atr_pct(perp, index, 14) / 100
        distance = max(bar.close * .015, atr * 3)
        if pos["direction"] == "LONG":
            pos["extreme"] = max(pos["extreme"], bar.high)
            pos["trail_stop"] = max(pos["trail_stop"], pos["extreme"] - distance)
        else:
            pos["extreme"] = min(pos["extreme"], bar.low)
            pos["trail_stop"] = min(pos["trail_stop"], pos["extreme"] + distance)
        pos["exposure"] = _position_exposure(pos)
        return None

    exit_price = exit_fill.price
    entry_fees = fees["booked_entry_fees"] + fees["legacy_entry_fees_due"]
    exit_fee = exit_price * pos["qty"] * fee_rt / 2
    clearance = shortfall = 0.0
    sign = 1 if pos["direction"] == "LONG" else -1
    gross = sign * (exit_price - pos["entry"]) * pos["qty"]
    net = gross - entry_fees - exit_fee + pos["funding_pnl"]
    if exit_fill.reason == "LIQUIDATION":
        liquidation = liquidation_cash_flow(
            pos["symbol"], pos["direction"], pos["entry"], pos["qty"], exit_price,
            pos["margin_allocated_usdt"], entry_fees, fee_rt=fee_rt,
        )
        clearance = liquidation.clearance_fee
        if not isfinite(net - clearance):
            raise ValueError("Non-finite liquidation settlement")
        net -= clearance
        shortfall = max(0.0, -pos["margin_allocated_usdt"] - net)
        net = max(net, -pos["margin_allocated_usdt"])
        sym_flags["execution_evidence"]["liquidation"] = asdict(liquidation) | {
            "settlement_shortfall_usdt": shortfall,
        }
        state["liquidations_count"] = state.get("liquidations_count", 0) + 1
    equity_after = state["equity_usdt"] + net + fees["booked_entry_fees"]
    if not isfinite(net) or not isfinite(equity_after):
        raise ValueError("Non-finite PAPER settlement")
    state["equity_usdt"] = equity_after
    state["closed_count"] += 1
    del state["open_positions"][pos_key]
    return {key: pos[key] for key in (
        "symbol", "direction", "opened_at_ms", "entry", "qty",
        "initial_stop", "risk_usdt", "legs_filled", "fee_basis", "exposure",
    )} | {key: pos.get(key, "") for key in ("strategy_version", "git_sha", "config_hash", "code_hash", "sleeve")} | {
        "trade_id": f"paper_{state['closed_count']:04d}", "mode": "PAPER", "leverage": pos.get("leverage"),
        "closed_at_ms": bar.close_time_ms, "exit": exit_price, "exit_reason": exit_fill.reason,
        "execution_policy": EXECUTION_POLICY, "net_pnl": net,
        "net_r": net / pos["risk_usdt"] if pos["risk_usdt"] > 0 else 0.0,
        "fees": entry_fees + exit_fee, "entry_fees": entry_fees, "exit_fee": exit_fee,
        "liquidation_clearance_fee": clearance, "liquidation_shortfall_usdt": shortfall,
        "funding": pos["funding_pnl"], "equity_after": equity_after,
        "funding_cursor_ms": pos.get("funding_cursor_ms"),
    }
