from __future__ import annotations

from engine.models import Candle


def compute_ema_series(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    alpha = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(alpha * v + (1.0 - alpha) * out[-1])
    return out


def compute_rsi_series(closes: list[float], period: int = 14) -> list[float]:
    """Strictly causal Wilder RSI series; index i depends only on closes[0..i]."""
    n = len(closes)
    out = [50.0] * n
    if n < period + 2:
        return out
    g = l = 0.0
    for i in range(1, period + 1):
        diff = closes[i] - closes[i - 1]
        g += max(diff, 0.0)
        l += max(-diff, 0.0)
    avg_g, avg_l = g / period, l / period
    for i in range(period, n):
        if i > period:
            diff = closes[i] - closes[i - 1]
            avg_g = (avg_g * (period - 1) + max(diff, 0.0)) / period
            avg_l = (avg_l * (period - 1) + max(-diff, 0.0)) / period
        out[i] = 100.0 if avg_l == 0.0 else 100.0 - (100.0 / (1.0 + avg_g / avg_l))
    return out


def compute_stoch_rsi_kd(
    closes: list[float],
    rsi_period: int = 14,
    stoch_period: int = 14,
    k_smooth: int = 3,
    d_smooth: int = 3,
) -> tuple[list[float], list[float]]:
    """Strictly causal Stochastic RSI (%K, %D); index i depends only on closes[0..i]."""
    rsi = compute_rsi_series(closes, rsi_period)
    n = len(rsi)
    raw = [50.0] * n
    for i in range(stoch_period - 1, n):
        win = rsi[i - stoch_period + 1 : i + 1]
        lo, hi = min(win), max(win)
        raw[i] = 50.0 if hi == lo else ((rsi[i] - lo) / (hi - lo)) * 100.0
    k = [50.0] * n
    for i in range(k_smooth - 1, n):
        k[i] = sum(raw[i - k_smooth + 1 : i + 1]) / k_smooth
    d = [50.0] * n
    for i in range(d_smooth - 1, n):
        d[i] = sum(k[i - d_smooth + 1 : i + 1]) / d_smooth
    return k, d


def compute_causal_atr_pct(candles: list[Candle], idx: int, period: int = 14) -> float:
    """Strictly causal ATR% at bar idx using only candles[0..idx]."""
    if idx < 1:
        return 0.0
    start = max(1, idx - period + 1)
    trs: list[float] = []
    for i in range(start, idx + 1):
        c = candles[i]
        prev_close = candles[i - 1].close
        tr = max(c.high - c.low, abs(c.high - prev_close), abs(c.low - prev_close))
        trs.append(tr)
    atr = sum(trs) / len(trs)
    close = candles[idx].close
    return (atr / close) * 100.0 if close > 0 else 0.0


def compute_htf_bias(htf_candles: list[Candle], current_close_ms: int) -> str:
    """Strictly causal 4H trend bias using only 4H bars closed on or before current_close_ms."""
    closed = [c for c in htf_candles if c.close_time_ms <= current_close_ms]
    if len(closed) < 25:
        return "neutral"
    closes = [c.close for c in closed]
    ema_fast = compute_ema_series(closes, 10)[-1]
    ema_slow = compute_ema_series(closes, 25)[-1]
    if ema_fast > ema_slow * 1.001:
        return "bullish"
    if ema_fast < ema_slow * 0.999:
        return "bearish"
    return "neutral"


def detect_causal_liquidity_sweep(
    candles: list[Candle],
    idx: int,
    lookback: int = 20,
    min_sl_pct: float = 0.5,
    target_net_rr: float = 2.15,
    friction_pct: float = 0.13,
) -> dict[str, float | str] | None:
    """
    Strictly causal bar-close liquidity sweep + reclaim detector on candles[0..idx].
    - LONG: bar[idx] wicks below min(low[idx-lookback..idx-1]) and closes back ABOVE that level.
    - SHORT: bar[idx] wicks above max(high[idx-lookback..idx-1]) and closes back BELOW that level.
    - TP is placed to achieve target_net_rr AFTER round-trip fees + slippage.
    """
    if idx < lookback + 2:
        return None

    window = candles[idx - lookback : idx]
    bar = candles[idx]
    prior_low = min(c.low for c in window)
    prior_high = max(c.high for c in window)
    atr_pct = compute_causal_atr_pct(candles, idx, period=14)
    buffer = bar.close * max(0.001, (atr_pct / 100.0) * 0.25)
    friction_price = bar.close * (friction_pct / 100.0)

    # Bullish sweep & reclaim
    if bar.low < prior_low and bar.close > prior_low and bar.close > bar.open:
        raw_sl = bar.low - buffer
        min_sl = bar.close * (1.0 - (min_sl_pct / 100.0))
        sl = min(raw_sl, min_sl)
        risk_dist = bar.close - sl
        tp_dist = target_net_rr * (risk_dist + friction_price) + friction_price
        tp = bar.close + tp_dist
        return {
            "direction": "LONG",
            "setup_type": "liquidity_sweep_reclaim_long",
            "swept_level": prior_low,
            "entry_price": bar.close,
            "structural_sl": sl,
            "structural_tp": tp,
            "sl_distance_pct": (risk_dist / bar.close) * 100.0,
        }

    # Bearish sweep & reclaim
    if bar.high > prior_high and bar.close < prior_high and bar.close < bar.open:
        raw_sl = bar.high + buffer
        min_sl = bar.close * (1.0 + (min_sl_pct / 100.0))
        sl = max(raw_sl, min_sl)
        risk_dist = sl - bar.close
        tp_dist = target_net_rr * (risk_dist + friction_price) + friction_price
        tp = bar.close - tp_dist
        return {
            "direction": "SHORT",
            "setup_type": "liquidity_sweep_reclaim_short",
            "swept_level": prior_high,
            "entry_price": bar.close,
            "structural_sl": sl,
            "structural_tp": tp,
            "sl_distance_pct": (risk_dist / bar.close) * 100.0,
        }

    return None
