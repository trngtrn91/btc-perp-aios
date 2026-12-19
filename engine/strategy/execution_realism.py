"""Deterministic execution calculations for the opt-in PR #2C policy."""

from collections.abc import Iterable
from dataclasses import dataclass
from math import isfinite

from engine.models import Direction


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
    leverage: float,
) -> bool:
    """Gate a filled leg using projected account margin and realized equity."""
    if not all(_finite_positive(value) for value in (realized_equity, fill_price, quantity, leverage)):
        return False
    allocated = 0.0
    for margin in allocated_margins:
        if margin is None or not isfinite(margin) or margin < 0:
            return False
        allocated += margin
    return allocated + fill_price * quantity / leverage <= ACCOUNT_MARGIN_FRACTION * realized_equity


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
