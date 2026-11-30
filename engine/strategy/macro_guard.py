from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _parse_utc(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc)


def evaluate_macro_regime(
    calendar_path: Path,
    now_utc: datetime | None = None,
    sentinel_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Deterministic Layer-1 Tier-1 Macro Event Blackout (FOMC, CPI, NFP, PCE, BoJ)
    merged with optional Layer-2 async btc-macro-sentinel override.
    - T-60m .. T+30m around any TIER_1 event -> HALT (size_multiplier = 0.0)
    - T-240m .. T-60m -> REDUCE (size_multiplier = 0.5)
    - Otherwise -> ALLOW (size_multiplier = 1.0)
    """
    now = (now_utc or datetime.now(tz=timezone.utc)).astimezone(timezone.utc)
    cal = json.loads(calendar_path.read_text(encoding="utf-8"))
    b_before = int(cal.get("blackout_before_min", 60))
    b_after = int(cal.get("blackout_after_min", 30))
    c_before = int(cal.get("caution_before_min", 240))

    regime = "ALLOW"
    size_mult = 1.0
    rationale = "No Tier-1 macro event (FOMC/CPI/NFP/PCE/BoJ) within blackout or caution window."
    next_event: dict[str, Any] | None = None
    active_event: dict[str, Any] | None = None

    for ev in sorted(cal.get("events", []), key=lambda e: e["timestamp_utc"]):
        ev_dt = _parse_utc(ev["timestamp_utc"])
        delta_min = (ev_dt - now).total_seconds() / 60.0

        if -b_after <= delta_min <= b_before:
            regime = "HALT"
            size_mult = 0.0
            active_event = {**ev, "minutes_until": round(delta_min, 1)}
            rationale = f"BLACKOUT: {ev['name']} ({ev['region']}) at {ev['timestamp_utc']} (T{delta_min:+.0f}m)."
            break
        if b_before < delta_min <= c_before and regime != "HALT":
            regime = "REDUCE"
            size_mult = 0.5
            active_event = {**ev, "minutes_until": round(delta_min, 1)}
            rationale = f"CAUTION (0.5x): {ev['name']} ({ev['region']}) in {delta_min:.0f}m."

        if delta_min > 0 and next_event is None:
            next_event = {
                "name": ev["name"],
                "region": ev["region"],
                "timestamp_utc": ev["timestamp_utc"],
                "hours_until": round(delta_min / 60.0, 1),
            }

    # Merge optional Layer-2 async sentinel override (only tightens risk, never relaxes a calendar HALT)
    if sentinel_override:
        s_reg = str(sentinel_override.get("regime", "ALLOW")).upper()
        if s_reg == "HALT":
            regime = "HALT"
            size_mult = 0.0
            rationale = f"SENTINEL HALT: {sentinel_override.get('rationale', 'Unscheduled macro shock')}"
        elif s_reg == "REDUCE" and regime == "ALLOW":
            regime = "REDUCE"
            size_mult = 0.5
            rationale = f"SENTINEL REDUCE: {sentinel_override.get('rationale', 'Elevated macro risk')}"

    return {
        "schema_version": "1.0",
        "updated_at_utc": now.isoformat(),
        "regime": regime,
        "size_multiplier": size_mult,
        "active_event": active_event,
        "next_event": next_event,
        "rationale": rationale,
        "upcoming_events": [
            {
                "name": e["name"],
                "region": e["region"],
                "timestamp_utc": e["timestamp_utc"],
                "hours_until": round((_parse_utc(e["timestamp_utc"]) - now).total_seconds() / 3600.0, 1),
            }
            for e in cal.get("events", [])
            if (_parse_utc(e["timestamp_utc"]) - now).total_seconds() > -b_after * 60
        ][:5],
    }
