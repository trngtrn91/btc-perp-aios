from __future__ import annotations

import os
from dataclasses import dataclass

from engine.strategy.h1_risk import DEFAULT_H1_CONFIG, H1RiskConfig

CORE_6_SYMBOLS: tuple[str, ...] = (
    "BTCUSDT",
    "ETHUSDT",
    "SOLUSDT",
    "BNBUSDT",
    "XRPUSDT",
    "LINKUSDT",
)
PRIORITY_MAJORS_2: tuple[str, ...] = ("BTCUSDT", "ETHUSDT")
SATELLITE_2_SYMBOLS: tuple[str, ...] = ("ZECUSDT", "1000PEPEUSDT")


@dataclass(frozen=True)
class StrategyProfile:
    """Immutable configuration profile separating frozen v3.1 from staged candidates."""

    name: str
    strategy_version: str
    universe: tuple[str, ...]
    core_symbols: tuple[str, ...]
    priority_majors: tuple[str, ...]
    satellite_symbols: tuple[str, ...]
    spot_symbol_map: dict[str, str]
    enable_wick_sleeve: bool
    max_wick_slots: int
    wick_risk_pct: float
    max_concurrent: int
    priority_burst_slots: int
    max_sat_slots: int
    max_per_week: int
    risk_pct: float
    max_same_dir_heat_pct: float | None
    use_circuit_breaker: bool
    daily_dd_limit_pct: float
    max_consecutive_losses: int
    use_smart_leverage: bool
    fee_rt: float
    slip_one_way: float
    dynamic_risk_mode: str | None = None
    h1_config: H1RiskConfig | None = None


FROZEN_V31_PROFILE = StrategyProfile(
    name="v3.1",
    strategy_version="cta-wick-4h-v3.1",
    universe=(*CORE_6_SYMBOLS, *SATELLITE_2_SYMBOLS),
    core_symbols=CORE_6_SYMBOLS,
    priority_majors=PRIORITY_MAJORS_2,
    satellite_symbols=SATELLITE_2_SYMBOLS,
    spot_symbol_map={"1000PEPEUSDT": "PEPEUSDT"},
    enable_wick_sleeve=True,
    max_wick_slots=2,
    wick_risk_pct=0.50,
    max_concurrent=3,
    priority_burst_slots=1,
    max_sat_slots=1,
    max_per_week=5,
    risk_pct=1.0,
    max_same_dir_heat_pct=None,
    use_circuit_breaker=False,
    daily_dd_limit_pct=3.0,
    max_consecutive_losses=3,
    use_smart_leverage=False,
    fee_rt=0.0010,
    slip_one_way=0.00015,
)

V32_CTA_CORE_PROFILE = StrategyProfile(
    name="v3.2-cta-core",
    strategy_version="v3.2-cta-core",
    universe=CORE_6_SYMBOLS,
    core_symbols=CORE_6_SYMBOLS,
    priority_majors=PRIORITY_MAJORS_2,
    satellite_symbols=(),
    spot_symbol_map={},
    enable_wick_sleeve=False,
    max_wick_slots=0,
    wick_risk_pct=0.0,
    max_concurrent=3,
    priority_burst_slots=1,
    max_sat_slots=0,
    max_per_week=5,
    risk_pct=1.0,
    max_same_dir_heat_pct=3.5,
    use_circuit_breaker=True,
    daily_dd_limit_pct=3.0,
    max_consecutive_losses=3,
    use_smart_leverage=True,
    fee_rt=0.0010,
    slip_one_way=0.00015,
)

V35_CTA_CORE_H1_PROFILE = StrategyProfile(
    name="v3.5-cta-core-h1",
    strategy_version="v3.5-cta-core-h1",
    universe=CORE_6_SYMBOLS,
    core_symbols=CORE_6_SYMBOLS,
    priority_majors=PRIORITY_MAJORS_2,
    satellite_symbols=(),
    spot_symbol_map={},
    enable_wick_sleeve=False,
    max_wick_slots=0,
    wick_risk_pct=0.0,
    max_concurrent=3,
    priority_burst_slots=1,
    max_sat_slots=0,
    max_per_week=5,
    risk_pct=5.0,
    max_same_dir_heat_pct=10.0,
    use_circuit_breaker=True,
    daily_dd_limit_pct=7.5,
    max_consecutive_losses=3,
    use_smart_leverage=True,
    fee_rt=0.0010,
    slip_one_way=0.00015,
    dynamic_risk_mode="h1",
    h1_config=DEFAULT_H1_CONFIG,
)

PROFILES: dict[str, StrategyProfile] = {
    "v3.1": FROZEN_V31_PROFILE,
    "cta-wick-4h-v3.1": FROZEN_V31_PROFILE,
    "v3.2-cta-core": V32_CTA_CORE_PROFILE,
    "v3.5-cta-core-h1": V35_CTA_CORE_H1_PROFILE,
}

ACTIVE_PAPER_PROFILE = "v3.5-cta-core-h1"


def get_strategy_profile(name: str | None = None, *, default_profile: str = "v3.1") -> StrategyProfile:
    """Resolve explicit profile name or BTCPERP_PROFILE env var."""
    key = (name or os.getenv("BTCPERP_PROFILE") or default_profile).strip()
    if key not in PROFILES:
        raise ValueError(f"Unknown strategy profile '{key}'. Valid profiles: {sorted(PROFILES)}")
    return PROFILES[key]
