from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from engine.models import Candle


@dataclass
class ProfileSummary:
    poc: float
    vah: float
    val: float
    hvns: list[float]
    lvns: list[float]


@dataclass
class BarLevels:
    # Completed prior-period profiles (strictly causal)
    prior_day: ProfileSummary | None
    prior_week: ProfileSummary | None
    # Active (unvisited) naked POCs from completed prior days & weeks
    naked_pocs: list[float]
    # Weekly anchored VWAP (Monday 00:00 UTC)
    weekly_vwap: float


def compute_profile(candles: list[Candle], bins: int = 36) -> ProfileSummary | None:
    if not candles:
        return None
    lo = min(c.low for c in candles)
    hi = max(c.high for c in candles)
    if hi <= lo:
        return ProfileSummary(poc=lo, vah=hi, val=lo, hvns=[lo], lvns=[])

    step = (hi - lo) / bins
    vol_bins = [0.0] * bins
    for c in candles:
        b_lo = max(0, min(bins - 1, int((c.low - lo) / step)))
        b_hi = max(0, min(bins - 1, int((c.high - lo) / step)))
        span = (b_hi - b_lo) + 1
        share = c.volume / span
        for b in range(b_lo, b_hi + 1):
            vol_bins[b] += share

    poc_idx = max(range(bins), key=lambda k: vol_bins[k])
    total_vol = sum(vol_bins)
    target = total_vol * 0.70
    acc = vol_bins[poc_idx]
    l_i = r_i = poc_idx

    while acc < target and (l_i > 0 or r_i < bins - 1):
        lv = vol_bins[l_i - 1] if l_i > 0 else -1.0
        rv = vol_bins[r_i + 1] if r_i < bins - 1 else -1.0
        if rv >= lv and r_i < bins - 1:
            r_i += 1
            acc += vol_bins[r_i]
        elif l_i > 0:
            l_i -= 1
            acc += vol_bins[l_i]
        else:
            break

    avg_bin = total_vol / bins if bins > 0 else 0.0
    hvns: list[float] = []
    lvns: list[float] = []
    for k in range(1, bins - 1):
        px = lo + (k + 0.5) * step
        if vol_bins[k] >= vol_bins[k - 1] and vol_bins[k] >= vol_bins[k + 1] and vol_bins[k] >= avg_bin * 1.35:
            hvns.append(px)
        elif vol_bins[k] <= vol_bins[k - 1] and vol_bins[k] <= vol_bins[k + 1] and vol_bins[k] <= avg_bin * 0.55:
            lvns.append(px)

    poc = lo + (poc_idx + 0.5) * step
    val = lo + l_i * step
    vah = lo + (r_i + 1) * step
    if poc not in hvns:
        hvns.append(poc)
    return ProfileSummary(poc=poc, vah=vah, val=val, hvns=sorted(hvns), lvns=sorted(lvns))


def build_causal_vp_series(candles: list[Candle], bins: int = 36) -> list[BarLevels]:
    """
    Computes strictly causal prior-day & prior-week Volume Profiles (POC/VAH/VAL/HVN/LVN),
    active Naked POCs (deleted once traded through), and Weekly Anchored VWAP for every bar.
    """
    out: list[BarLevels] = []
    cur_day = None
    cur_week = None
    day_buf: list[Candle] = []
    week_buf: list[Candle] = []
    prior_day_prof: ProfileSummary | None = None
    prior_week_prof: ProfileSummary | None = None
    naked_pocs: list[float] = []
    wv_pv = 0.0
    wv_v = 0.0

    for c in candles:
        dt = datetime.fromtimestamp(c.open_time_ms / 1000, tz=timezone.utc)
        dy = (dt.year, dt.month, dt.day)
        wk = dt.isocalendar()[:2]
        tp = (c.high + c.low + c.close) / 3.0

        if dy != cur_day:
            if day_buf:
                prior_day_prof = compute_profile(day_buf, bins=bins)
                if prior_day_prof:
                    naked_pocs.append(prior_day_prof.poc)
            cur_day = dy
            day_buf = [c]
        else:
            day_buf.append(c)

        if wk != cur_week:
            if week_buf:
                prior_week_prof = compute_profile(week_buf, bins=bins)
                if prior_week_prof:
                    naked_pocs.append(prior_week_prof.poc)
            cur_week = wk
            week_buf = [c]
            wv_pv = tp * c.volume
            wv_v = c.volume
        else:
            week_buf.append(c)
            wv_pv += tp * c.volume
            wv_v += c.volume

        # Snapshot active naked POCs BEFORE deleting ones touched on bar c (causal at bar close)
        # Keep only most recent 12 unvisited nPOCs
        naked_pocs = [p for p in naked_pocs[-16:] if not (c.low <= p <= c.high)]
        w_vwap = (wv_pv / wv_v) if wv_v > 0 else c.close

        out.append(
            BarLevels(
                prior_day=prior_day_prof,
                prior_week=prior_week_prof,
                naked_pocs=list(naked_pocs),
                weekly_vwap=w_vwap,
            )
        )

    return out
