from __future__ import annotations

import math

from engine.features.causal_smc import (
    compute_causal_atr_pct,
    compute_ema_series,
    detect_causal_liquidity_sweep,
)
from engine.models import Candle, FundingPoint


def _funding_zscore(funding_points: list[FundingPoint], current_close_ms: int, window: int = 90) -> tuple[float, float]:
    """Strictly causal latest funding rate and rolling z-score using only funding_time_ms <= current_close_ms."""
    past = [f.funding_rate for f in funding_points if f.funding_time_ms <= current_close_ms]
    if not past:
        return 0.0, 0.0
    latest = past[-1]
    sample = past[-window:]
    if len(sample) < 10:
        return latest, 0.0
    mean = sum(sample) / len(sample)
    var = sum((x - mean) ** 2 for x in sample) / len(sample)
    std = math.sqrt(var)
    z = (latest - mean) / std if std > 1e-9 else 0.0
    return latest, z


def detect_trend_breakout_1h(
    candles: list[Candle],
    idx: int,
    htf_bias: str,
    lookback: int = 20,
    min_sl_pct: float = 0.75,
    target_net_rr: float = 2.25,
    friction_pct: float = 0.13,
) -> dict[str, float | str] | None:
    """
    Strategy B: Strictly causal 1H Donchian Trend Breakout with volume expansion.
    - LONG: 4H bullish, bar[idx].close > max(high[idx-lookback..idx-1]), vol >= 1.15 * avg20_vol.
    - SHORT: 4H bearish, bar[idx].close < min(low[idx-lookback..idx-1]), vol >= 1.15 * avg20_vol.
    - Structural SL at max(1.6 * ATR, min_sl_pct).
    """
    if idx < lookback + 2:
        return None

    window = candles[idx - lookback : idx]
    bar = candles[idx]
    avg_vol = sum(c.volume for c in window) / len(window)
    if avg_vol <= 0 or bar.volume < avg_vol * 1.15:
        return None

    prior_high = max(c.high for c in window)
    prior_low = min(c.low for c in window)
    atr_pct = compute_causal_atr_pct(candles, idx, period=14)
    sl_pct = max(min_sl_pct, atr_pct * 1.6)
    friction_price = bar.close * (friction_pct / 100.0)

    if htf_bias == "bullish" and bar.close > prior_high and bar.close > bar.open:
        risk_dist = bar.close * (sl_pct / 100.0)
        sl = bar.close - risk_dist
        tp_dist = target_net_rr * (risk_dist + friction_price) + friction_price
        return {
            "direction": "LONG",
            "setup_type": "trend_breakout_1h_long",
            "swept_level": prior_high,
            "entry_price": bar.close,
            "structural_sl": sl,
            "structural_tp": bar.close + tp_dist,
            "sl_distance_pct": sl_pct,
        }

    if htf_bias == "bearish" and bar.close < prior_low and bar.close < bar.open:
        risk_dist = bar.close * (sl_pct / 100.0)
        sl = bar.close + risk_dist
        tp_dist = target_net_rr * (risk_dist + friction_price) + friction_price
        return {
            "direction": "SHORT",
            "setup_type": "trend_breakout_1h_short",
            "swept_level": prior_low,
            "entry_price": bar.close,
            "structural_sl": sl,
            "structural_tp": bar.close - tp_dist,
            "sl_distance_pct": sl_pct,
        }

    return None


def detect_funding_exhaustion_1h(
    candles: list[Candle],
    idx: int,
    funding_points: list[FundingPoint],
    lookback: int = 12,
    min_sl_pct: float = 0.80,
    target_net_rr: float = 2.15,
    friction_pct: float = 0.13,
) -> dict[str, float | str] | None:
    """
    Strategy C: Strictly causal 1H Funding-Extreme + Price Stretch Exhaustion Reversal.
    Fades ONLY crowded/stretched moves (funding z-score >= 1.0 or <= -1.0 AND price stretched >= 1.5*ATR from EMA20)
    confirmed by a rejection bar close.
    """
    if idx < 25:
        return None

    bar = candles[idx]
    closes = [c.close for c in candles[max(0, idx - 40) : idx + 1]]
    ema20 = compute_ema_series(closes, 20)[-1]
    atr_pct = compute_causal_atr_pct(candles, idx, period=14)
    atr_price = bar.close * (atr_pct / 100.0)
    if atr_price <= 0:
        return None

    stretch_atr = (bar.close - ema20) / atr_price
    window = candles[idx - lookback : idx]
    prior_high = max(c.high for c in window)
    prior_low = min(c.low for c in window)
    _, fr_z = _funding_zscore(funding_points, bar.close_time_ms)
    friction_price = bar.close * (friction_pct / 100.0)
    buffer = atr_price * 0.35

    # Short exhaustion: stretched above EMA20 + crowded positive funding + upper sweep rejection close
    if stretch_atr >= 1.4 and fr_z >= 0.9 and bar.high > prior_high and bar.close < bar.open:
        raw_sl = bar.high + buffer
        min_sl = bar.close * (1.0 + min_sl_pct / 100.0)
        sl = max(raw_sl, min_sl)
        risk_dist = sl - bar.close
        tp_dist = target_net_rr * (risk_dist + friction_price) + friction_price
        return {
            "direction": "SHORT",
            "setup_type": "funding_exhaustion_1h_short",
            "swept_level": prior_high,
            "entry_price": bar.close,
            "structural_sl": sl,
            "structural_tp": bar.close - tp_dist,
            "sl_distance_pct": (risk_dist / bar.close) * 100.0,
        }

    # Long exhaustion: stretched below EMA20 + negative/flushed funding + lower sweep rejection close
    if stretch_atr <= -1.4 and fr_z <= -0.9 and bar.low < prior_low and bar.close > bar.open:
        raw_sl = bar.low - buffer
        min_sl = bar.close * (1.0 - min_sl_pct / 100.0)
        sl = min(raw_sl, min_sl)
        risk_dist = bar.close - sl
        tp_dist = target_net_rr * (risk_dist + friction_price) + friction_price
        return {
            "direction": "LONG",
            "setup_type": "funding_exhaustion_1h_long",
            "swept_level": prior_low,
            "entry_price": bar.close,
            "structural_sl": sl,
            "structural_tp": bar.close + tp_dist,
            "sl_distance_pct": (risk_dist / bar.close) * 100.0,
        }

    return None


STRATEGY_META = {
    "trend_breakout_1h": {
        "label": "Strategy B · 1H Trend Breakout",
        "timeframe": "1h",
        "allow_counter_htf": False,
        "use_trailing_be": True,
        "max_hold_bars": 72,
    },
    "funding_exhaustion_1h": {
        "label": "Strategy C · 1H Funding Exhaustion",
        "timeframe": "1h",
        "allow_counter_htf": True,
        "use_trailing_be": True,
        "max_hold_bars": 48,
    },
    "sweep_reclaim_15m": {
        "label": "Strategy A · 15m Sweep Reclaim",
        "timeframe": "15m",
        "allow_counter_htf": False,
        "use_trailing_be": False,
        "max_hold_bars": 96,
    },
}


def detect_strategy_setup(
    strategy_id: str,
    candles: list[Candle],
    idx: int,
    htf_bias: str,
    funding_points: list[FundingPoint],
    config: dict,
) -> dict[str, float | str] | None:
    friction_pct = float(config["roundtrip_fee_pct"]) + float(config["slippage_pct"])
    target_net_rr = float(config["min_rr_net"]) + 0.15
    min_sl_pct = float(config["min_sl_pct"])

    if strategy_id == "trend_breakout_1h":
        return detect_trend_breakout_1h(
            candles,
            idx,
            htf_bias=htf_bias,
            min_sl_pct=max(min_sl_pct, 0.75),
            target_net_rr=target_net_rr,
            friction_pct=friction_pct,
        )
    if strategy_id == "funding_exhaustion_1h":
        return detect_funding_exhaustion_1h(
            candles,
            idx,
            funding_points=funding_points,
            min_sl_pct=max(min_sl_pct, 0.80),
            target_net_rr=target_net_rr,
            friction_pct=friction_pct,
        )
    return detect_causal_liquidity_sweep(
        candles,
        idx,
        lookback=20,
        min_sl_pct=min_sl_pct,
        target_net_rr=target_net_rr,
        friction_pct=friction_pct,
    )
