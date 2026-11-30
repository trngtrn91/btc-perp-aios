from __future__ import annotations

from engine.models import Candle, FundingPoint, OpenInterestPoint


def compute_causal_orderflow(
    perp_candles: list[Candle],
    spot_by_open_ms: dict[int, Candle],
    idx: int,
    direction: str,
    funding_points: list[FundingPoint],
    oi_points: list[OpenInterestPoint],
) -> dict[str, float | bool | str]:
    """
    Strictly causal futures-native orderflow features at bar idx:
    - Perp CVD vs Spot CVD delta (exact bar-level taker_buy_base_volume)
    - Spot-leads-Perp CVD confirmation
    - OI x Price 4-quadrant regime (when historical OI covers timestamp)
    - Latest known 8h funding rate & Perp-Spot Basis (bps)
    """
    bar = perp_candles[idx]
    spot_bar = spot_by_open_ms.get(bar.open_time_ms)

    # Rolling 3-bar volume-normalized CVD imbalance in [-1, +1] (strictly causal)
    # Normalizing by own volume avoids raw Perp (5x-10x larger) drowning out Spot flow.
    start = max(0, idx - 2)
    perp_cvd_delta = sum(perp_candles[k].cvd_delta for k in range(start, idx + 1))
    perp_vol = sum(perp_candles[k].volume for k in range(start, idx + 1))
    spot_bars = [
        spot_by_open_ms[perp_candles[k].open_time_ms]
        for k in range(start, idx + 1)
        if perp_candles[k].open_time_ms in spot_by_open_ms
    ]
    spot_cvd_delta = sum(sb.cvd_delta for sb in spot_bars)
    spot_vol = sum(sb.volume for sb in spot_bars)

    perp_imb = perp_cvd_delta / perp_vol if perp_vol > 0 else 0.0
    spot_imb = spot_cvd_delta / spot_vol if spot_vol > 0 else 0.0

    if direction == "LONG":
        spot_leads_perp = spot_imb > 0.02 and spot_imb >= perp_imb
    else:
        spot_leads_perp = spot_imb < -0.02 and spot_imb <= perp_imb

    # Perp-Spot Basis (bps) at bar close
    perp_spot_basis_bps = (
        ((bar.close - spot_bar.close) / spot_bar.close) * 10000.0
        if spot_bar and spot_bar.close > 0
        else 0.0
    )

    # Latest known funding rate on or before bar.close_time_ms
    funding_rate = 0.0
    for fp in reversed(funding_points):
        if fp.funding_time_ms <= bar.close_time_ms:
            funding_rate = fp.funding_rate
            break

    # OI x Price 4-quadrant regime over last 4 bars (1h on 15m)
    oi_change_pct = 0.0
    oi_price_regime = "unavailable"
    eligible_oi = [o for o in oi_points if o.timestamp_ms <= bar.close_time_ms]
    if len(eligible_oi) >= 5:
        oi_now = eligible_oi[-1].open_interest
        oi_prev = eligible_oi[-5].open_interest
        if oi_prev > 0:
            oi_change_pct = ((oi_now - oi_prev) / oi_prev) * 100.0
            price_prev = perp_candles[max(0, idx - 4)].close
            price_up = bar.close >= price_prev
            oi_up = oi_change_pct >= 0
            if price_up and oi_up:
                oi_price_regime = "new_longs_opening"
            elif price_up and not oi_up:
                oi_price_regime = "short_covering_squeeze"
            elif not price_up and oi_up:
                oi_price_regime = "new_shorts_opening"
            else:
                oi_price_regime = "long_liquidation_flush"

    return {
        "perp_cvd_delta": perp_cvd_delta,
        "spot_cvd_delta": spot_cvd_delta,
        "spot_leads_perp_cvd": spot_leads_perp,
        "perp_spot_basis_bps": perp_spot_basis_bps,
        "funding_rate_8h": funding_rate,
        "oi_change_pct": oi_change_pct,
        "oi_price_regime": oi_price_regime,
    }
