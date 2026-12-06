"""Reversible SAMPLE_PREVIEW seeder for worktree UI & CLI playtesting.

Safety Guard: refuses to target `../btc-perp-aios/data/` or any directory outside the active
`btc-perp-playbooks/data/` worktree (unless `allow_temp_dir=True` is passed by unit tests,
which still rejects anything containing `btc-perp-aios`).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from engine.storage.db import StateDB  # noqa: E402

SAMPLE_TAG = "SAMPLE_PREVIEW"
BAR_MS = 4 * 3600 * 1000
BARS_COUNT = 84  # 14 days * 6 bars/day


def validate_worktree_target(target_path: Path, *, allow_temp_dir: bool = False) -> Path:
    resolved = target_path.resolve()
    resolved_lower = str(resolved).lower().replace("\\", "/")
    if "btc-perp-aios" in resolved_lower:
        raise ValueError(
            f"REFUSED: Target path touches protected primary repo btc-perp-aios: {resolved}"
        )
    if allow_temp_dir:
        return resolved

    expected_data_dir = (REPO_ROOT / "data").resolve()
    if resolved != expected_data_dir and expected_data_dir not in resolved.parents:
        raise ValueError(
            f"REFUSED: Sample seeder only targets worktree data dir {expected_data_dir}, got {resolved}"
        )
    return resolved


def _iso_utc(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).isoformat()


def _build_84_bar_curve(
    *,
    start_equity: float,
    end_mtm_equity: float,
    end_realized_equity: float,
    max_dd_pct: float,
    end_dd_pct: float,
    end_bar_ms: int,
    open_positions_count: int,
    closed_count: int,
) -> list[dict[str, Any]]:
    """Generate a deterministic 84-bar (14d) MTM equity trajectory ending at exact targets."""
    points: list[dict[str, Any]] = []
    # Shape: gradual climb to peak around bar 54, temporary pullback hitting max_dd_pct at bar 66,
    # partial recovery ending strictly at end_mtm_equity & end_dd_pct.
    peak_target = end_mtm_equity / (1.0 - end_dd_pct / 100.0)
    points_start = end_bar_ms - (BARS_COUNT - 1) * BAR_MS

    for i in range(BARS_COUNT):
        ts_ms = points_start + i * BAR_MS
        if i <= 54:
            frac = i / 54.0
            wiggle = ((i % 5) - 2) * (start_equity * 0.0012) if 0 < i < 54 else 0.0
            mtm = start_equity + (peak_target - start_equity) * (frac ** 0.85) + wiggle
            if i == 54:
                mtm = peak_target
        elif i <= 66:
            frac = (i - 54) / 12.0
            dip_eq = peak_target * (1.0 - max_dd_pct / 100.0)
            mtm = peak_target - (peak_target - dip_eq) * frac
        else:
            frac = (i - 66) / float(BARS_COUNT - 1 - 66)
            dip_eq = peak_target * (1.0 - max_dd_pct / 100.0)
            mtm = dip_eq + (end_mtm_equity - dip_eq) * frac

        mtm = round(mtm, 2)
        if i == 0:
            mtm = round(start_equity, 2)
        elif i == BARS_COUNT - 1:
            mtm = round(end_mtm_equity, 2)

        peak_so_far = max([p["mtm_equity_usdt"] for p in points] + [start_equity, mtm])
        if i == BARS_COUNT - 1:
            peak_so_far = round(peak_target, 2)
            dd = round(end_dd_pct, 2)
            realized = round(end_realized_equity, 2)
            open_cnt = open_positions_count
            cls_cnt = closed_count
        else:
            dd = round(max(0.0, ((peak_so_far - mtm) / peak_so_far) * 100.0), 2)
            prog = i / float(BARS_COUNT - 1)
            realized = round(start_equity + (end_realized_equity - start_equity) * prog, 2)
            open_cnt = 1 if (i % 7 < 4) else 0
            cls_cnt = int(round(closed_count * prog))

        points.append(
            {
                "bar_close_ms": ts_ms,
                "scanned_at_utc": _iso_utc(ts_ms),
                "equity_usdt": realized,
                "mtm_equity_usdt": mtm,
                "peak_mtm_equity": round(peak_so_far, 2),
                "mtm_dd_pct": dd,
                "open_positions_count": open_cnt,
                "closed_count": cls_cnt,
            }
        )
    return points


def seed_sample_data(data_dir: Path | None = None, *, allow_temp_dir: bool = False) -> dict[str, Any]:
    target_dir = validate_worktree_target(
        data_dir or (REPO_ROOT / "data"),
        allow_temp_dir=allow_temp_dir,
    )
    target_dir.mkdir(parents=True, exist_ok=True)
    db_path = target_dir / "state.sqlite"
    sdb = StateDB(db_path)

    # Clear previous sample rows first for idempotency
    sdb.close()
    clear_sample_data(target_dir, allow_temp_dir=allow_temp_dir)
    sdb = StateDB(db_path)

    now = datetime.now(tz=timezone.utc).replace(minute=0, second=0, microsecond=0)
    # Snap to latest 4H bar close
    aligned_hour = (now.hour // 4) * 4
    end_dt = now.replace(hour=aligned_hour)
    end_bar_ms = int(end_dt.timestamp() * 1000)
    scanned_at_utc = end_dt.isoformat()

    try:
        # 1) Primary playbook: v3.5-cta-core-h1 ($10,000.00 -> $10,485.20, +4.85%, 3.10% DD, 8 trades, 1 open XRPUSDT SHORT 7x)
        h1_realized = 10348.16
        h1_upnl = 137.04
        h1_mtm = 10485.20
        h1_peak = round(h1_mtm / (1.0 - 0.031), 2)
        h1_closed_pnls = [62.40, -28.10, 94.50, 51.20, -34.80, 78.66, 49.10, 75.20]
        h1_symbols = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT", "BTCUSDT", "ETHUSDT"]
        h1_closed_trades: list[dict[str, Any]] = []
        running_eq = 10000.0
        for idx, pnl in enumerate(h1_closed_pnls):
            sym = h1_symbols[idx]
            opened_ms = end_bar_ms - (80 - idx * 9) * BAR_MS
            closed_ms = opened_ms + 5 * BAR_MS
            running_eq = round(running_eq + pnl, 2)
            entry_px = {"BTCUSDT": 94200.0, "ETHUSDT": 3340.0, "SOLUSDT": 212.5, "BNBUSDT": 648.0, "XRPUSDT": 0.812, "LINKUSDT": 23.4}[sym]
            direction = "LONG" if pnl > -30 else "SHORT"
            exit_px = round(entry_px * (1.032 if pnl > 0 else 0.985), 4)
            h1_closed_trades.append(
                {
                    "trade_id": f"{SAMPLE_TAG}_H1_{idx + 1}",
                    "mode": "PAPER",
                    "strategy_version": "v3.5-cta-core-h1",
                    "sleeve": "CTA",
                    "symbol": sym,
                    "direction": direction,
                    "leverage": 10.0,
                    "legs_filled": 2 if pnl > 50 else 1,
                    "opened_at_ms": opened_ms,
                    "closed_at_ms": closed_ms,
                    "entry": entry_px,
                    "exit": exit_px,
                    "net_pnl": pnl,
                    "net_r": round(pnl / 120.0, 2),
                    "fees": 6.42,
                    "funding": 1.15,
                    "equity_after": running_eq,
                    "exit_reason": "TRAIL_STOP",
                }
            )

        h1_open_pos = {
            "XRPUSDT": {
                "symbol": "XRPUSDT",
                "sleeve": "CTA",
                "tier": "CORE",
                "direction": "SHORT",
                "leverage": 7.0,
                "margin_allocated_usdt": 485.0,
                "est_liq_price": 0.8895,
                "opened_at_ms": end_bar_ms - 6 * BAR_MS,
                "entry": 0.7859,
                "extreme": 0.7285,
                "qty": 4140.0,
                "notional": 3253.63,
                "risk_usdt": 517.41,
                "trail_stop": 0.7611,
                "funding_pnl": 1.48,
                "legs_filled": 1,
                "pending_legs": [
                    {"px": 0.7740, "qty": 2480.0, "filled": False},
                    {"px": 0.7650, "qty": 1650.0, "filled": False},
                ],
                "live_price": 0.75316,
                "unrealized_pnl_usdt": h1_upnl,
                "sample_preview": True,
                "tag": SAMPLE_TAG,
            }
        }
        h1_state = {
            "strategy_version": "v3.5-cta-core-h1",
            "mode": "PAPER",
            "initial_equity_usdt": 10000.0,
            "equity_usdt": h1_realized,
            "peak_mtm_equity": h1_peak,
            "mtm_dd_pct": 3.10,
            "h1_tier": "NORMAL_5PCT",
            "active_risk_pct": 5.0,
            "open_positions": h1_open_pos,
            "closed_count": len(h1_closed_trades),
            "closed_trades": h1_closed_trades,
            "last_bar_ms_by_symbol": {s: end_bar_ms for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT")},
            "version_identity": {"sample_preview": True, "tag": SAMPLE_TAG},
        }
        sdb.save_paper_state(h1_state, account_key="v3.5-cta-core-h1")

        h1_curve = _build_84_bar_curve(
            start_equity=10000.0,
            end_mtm_equity=h1_mtm,
            end_realized_equity=h1_realized,
            max_dd_pct=5.40,
            end_dd_pct=3.10,
            end_bar_ms=end_bar_ms,
            open_positions_count=1,
            closed_count=len(h1_closed_trades),
        )
        for pt in h1_curve:
            sdb.record_equity_snapshot(
                account_key="v3.5-cta-core-h1",
                scanned_at_utc=pt["scanned_at_utc"],
                bar_close_ms=pt["bar_close_ms"],
                equity_usdt=pt["equity_usdt"],
                mtm_equity_usdt=pt["mtm_equity_usdt"],
                peak_mtm_equity=pt["peak_mtm_equity"],
                mtm_dd_pct=pt["mtm_dd_pct"],
                open_positions_count=pt["open_positions_count"],
                closed_count=pt["closed_count"],
                is_sample=True,
            )

        h1_diag = {
            "BTCUSDT": {"close": 96840.0, "live_price": 96910.0, "change_24h_pct": 1.42, "macro_bias": "BULL", "stoch_rsi_k": 64.0, "wick_status": "WAIT", "dist_to_high_pct": 1.15, "dist_to_low_pct": 4.8, "vol_ratio": 1.18, "va_position": "INSIDE_VA", "spot_cvd": 182.4, "blocking_reason": "WAIT_BREAKOUT", "bar_close_ms": end_bar_ms},
            "ETHUSDT": {"close": 3480.0, "live_price": 3492.0, "change_24h_pct": 2.15, "macro_bias": "BULL", "stoch_rsi_k": 71.0, "wick_status": "WAIT", "dist_to_high_pct": 0.45, "dist_to_low_pct": 5.2, "vol_ratio": 1.24, "va_position": "ABOVE_VAH", "spot_cvd": 94.1, "blocking_reason": "WAIT_DONCHIAN", "bar_close_ms": end_bar_ms},
            "XRPUSDT": {"close": 0.7540, "live_price": 0.75316, "change_24h_pct": -3.12, "macro_bias": "BEAR", "stoch_rsi_k": 32.0, "wick_status": "WAIT", "dist_to_high_pct": 6.2, "dist_to_low_pct": 0.0, "vol_ratio": 1.41, "va_position": "BELOW_VAL", "spot_cvd": -48.3, "unrealized_pnl_usdt": h1_upnl, "blocking_reason": "OPEN_POSITION", "bar_close_ms": end_bar_ms},
        }
        sdb.record_bar_audit(
            account_key="v3.5-cta-core-h1",
            scanned_at_utc=scanned_at_utc,
            bar_close_ms=end_bar_ms,
            strategy_version="v3.5-cta-core-h1",
            macro_regime="ALLOW",
            cb_locked=False,
            cb_reason=None,
            soak_status="PASS",
            liquidations_count=0,
            diagnostics=h1_diag,
            filter_skips={},
            errors=[],
            is_sample=True,
        )
        sdb.record_paper_cycle(
            {
                "scanned_at_utc": scanned_at_utc,
                "strategy_version": f"{SAMPLE_TAG}:v3.5-cta-core-h1",
                "git_sha": "sample_preview",
                "working_tree_status": "clean",
                "allow_dirty": False,
                "config_hash": SAMPLE_TAG,
                "code_hash": SAMPLE_TAG,
                "equity_usdt": h1_realized,
                "macro_regime": "ALLOW",
                "cb_locked": False,
                "open_positions_count": 1,
                "new_entries_count": 0,
                "closed_count": len(h1_closed_trades),
                "errors": [],
            },
            account_key="v3.5-cta-core-h1",
        )

        # 2) Secondary playbook: cta-s2-500 ($500.00 -> $542.60, +8.52%, 4.20% DD, 0 liq, 1 BTCUSDT 0.001 stepSize skip, 6 closed, 2 open)
        s2_realized = 528.40
        s2_eth_upnl = 9.85
        s2_sol_upnl = 4.35
        s2_mtm = 542.60
        s2_peak = round(s2_mtm / (1.0 - 0.042), 2)
        s2_closed_pnls = [8.10, -4.25, 11.40, 6.80, -3.95, 10.30]
        s2_symbols = ["ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT", "LINKUSDT", "ETHUSDT"]
        s2_closed_trades: list[dict[str, Any]] = []
        s2_running = 500.0
        for idx, pnl in enumerate(s2_closed_pnls):
            sym = s2_symbols[idx]
            opened_ms = end_bar_ms - (78 - idx * 11) * BAR_MS
            closed_ms = opened_ms + 6 * BAR_MS
            s2_running = round(s2_running + pnl, 2)
            entry_px = {"ETHUSDT": 3290.0, "BNBUSDT": 642.0, "SOLUSDT": 208.0, "XRPUSDT": 0.795, "LINKUSDT": 22.8}[sym]
            exit_px = round(entry_px * (1.036 if pnl > 0 else 0.986), 4)
            s2_closed_trades.append(
                {
                    "trade_id": f"{SAMPLE_TAG}_S2_{idx + 1}",
                    "mode": "PAPER",
                    "strategy_version": "cta-s2-500",
                    "sleeve": "CTA",
                    "symbol": sym,
                    "direction": "LONG",
                    "leverage": 8.0,
                    "legs_filled": 2 if pnl > 9.0 else 1,
                    "opened_at_ms": opened_ms,
                    "closed_at_ms": closed_ms,
                    "entry": entry_px,
                    "exit": exit_px,
                    "net_pnl": pnl,
                    "net_r": round(pnl / 7.5, 2),
                    "fees": 0.28,
                    "funding": 0.06,
                    "equity_after": s2_running,
                    "exit_reason": "TRAIL_STOP",
                }
            )

        s2_open_pos = {
            "ETHUSDT": {
                "symbol": "ETHUSDT",
                "sleeve": "CTA",
                "tier": "CORE",
                "direction": "LONG",
                "leverage": 8.0,
                "margin_allocated_usdt": 38.40,
                "est_liq_price": 3015.0,
                "opened_at_ms": end_bar_ms - 8 * BAR_MS,
                "entry": 3392.5,
                "extreme": 3510.0,
                "qty": 0.09,
                "notional": 305.33,
                "risk_usdt": 7.50,
                "trail_stop": 3354.0,
                "funding_pnl": 0.21,
                "legs_filled": 2,
                "pending_legs": [],
                "live_price": 3499.6,
                "unrealized_pnl_usdt": s2_eth_upnl,
                "sample_preview": True,
                "tag": SAMPLE_TAG,
            },
            "SOLUSDT": {
                "symbol": "SOLUSDT",
                "sleeve": "CTA",
                "tier": "CORE",
                "direction": "LONG",
                "leverage": 7.0,
                "margin_allocated_usdt": 24.50,
                "est_liq_price": 188.4,
                "opened_at_ms": end_bar_ms - 3 * BAR_MS,
                "entry": 216.20,
                "extreme": 223.80,
                "qty": 0.79,
                "notional": 170.80,
                "risk_usdt": 4.50,
                "trail_stop": 211.10,
                "funding_pnl": 0.09,
                "legs_filled": 1,
                "pending_legs": [{"px": 221.90, "qty": 0.52, "filled": False}],
                "live_price": 221.59,
                "unrealized_pnl_usdt": s2_sol_upnl,
                "sample_preview": True,
                "tag": SAMPLE_TAG,
            },
        }
        s2_state = {
            "strategy_version": "cta-s2-500",
            "mode": "PAPER",
            "initial_equity_usdt": 500.0,
            "equity_usdt": s2_realized,
            "peak_mtm_equity": s2_peak,
            "mtm_dd_pct": 4.20,
            "h1_tier": "FIXED_1_5PCT",
            "active_risk_pct": 1.5,
            "open_positions": s2_open_pos,
            "closed_count": len(s2_closed_trades),
            "closed_trades": s2_closed_trades,
            "last_bar_ms_by_symbol": {s: end_bar_ms for s in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT")},
            "version_identity": {"sample_preview": True, "tag": SAMPLE_TAG},
        }
        sdb.save_paper_state(s2_state, account_key="cta-s2-500")

        s2_curve = _build_84_bar_curve(
            start_equity=500.0,
            end_mtm_equity=s2_mtm,
            end_realized_equity=s2_realized,
            max_dd_pct=6.80,
            end_dd_pct=4.20,
            end_bar_ms=end_bar_ms,
            open_positions_count=2,
            closed_count=len(s2_closed_trades),
        )
        for pt in s2_curve:
            sdb.record_equity_snapshot(
                account_key="cta-s2-500",
                scanned_at_utc=pt["scanned_at_utc"],
                bar_close_ms=pt["bar_close_ms"],
                equity_usdt=pt["equity_usdt"],
                mtm_equity_usdt=pt["mtm_equity_usdt"],
                peak_mtm_equity=pt["peak_mtm_equity"],
                mtm_dd_pct=pt["mtm_dd_pct"],
                open_positions_count=pt["open_positions_count"],
                closed_count=pt["closed_count"],
                is_sample=True,
            )

        s2_diag = {
            "BTCUSDT": {"close": 96840.0, "live_price": 96910.0, "change_24h_pct": 1.42, "macro_bias": "BULL", "blocking_reason": "FILTER_MIN_NOTIONAL_STEP_SIZE_0.001", "bar_close_ms": end_bar_ms},
            "ETHUSDT": {"close": 3480.0, "live_price": 3499.6, "change_24h_pct": 2.30, "macro_bias": "BULL", "unrealized_pnl_usdt": s2_eth_upnl, "blocking_reason": "OPEN_POSITION", "bar_close_ms": end_bar_ms},
            "SOLUSDT": {"close": 220.4, "live_price": 221.59, "change_24h_pct": 2.48, "macro_bias": "BULL", "unrealized_pnl_usdt": s2_sol_upnl, "blocking_reason": "OPEN_POSITION", "bar_close_ms": end_bar_ms},
        }
        sdb.record_bar_audit(
            account_key="cta-s2-500",
            scanned_at_utc=scanned_at_utc,
            bar_close_ms=end_bar_ms,
            strategy_version="cta-s2-500",
            macro_regime="ALLOW",
            cb_locked=False,
            cb_reason=None,
            soak_status="PASS",
            liquidations_count=0,
            diagnostics=s2_diag,
            filter_skips={"BTCUSDT": 1},
            errors=[],
            is_sample=True,
        )
        sdb.record_paper_cycle(
            {
                "scanned_at_utc": scanned_at_utc,
                "strategy_version": f"{SAMPLE_TAG}:cta-s2-500",
                "git_sha": "sample_preview",
                "working_tree_status": "clean",
                "allow_dirty": False,
                "config_hash": SAMPLE_TAG,
                "code_hash": SAMPLE_TAG,
                "equity_usdt": s2_realized,
                "macro_regime": "ALLOW",
                "cb_locked": False,
                "open_positions_count": 2,
                "new_entries_count": 0,
                "closed_count": len(s2_closed_trades),
                "errors": [],
            },
            account_key="cta-s2-500",
        )

        # Write derived JSON snapshots tagged with sample_preview=True
        for fname, payload in (
            ("paper_state_v3.5-cta-core-h1.json", h1_state),
            ("paper_state.json", h1_state),
            ("paper_state_cta-s2-500.json", s2_state),
        ):
            (target_dir / fname).write_text(json.dumps(payload, indent=2), encoding="utf-8")

        return {
            "data_dir": str(target_dir),
            "bars_per_playbook": BARS_COUNT,
            "v3.5-cta-core-h1": {"start": 10000.0, "mtm": h1_mtm, "dd_pct": 3.10, "closed": len(h1_closed_trades), "open": 1},
            "cta-s2-500": {"start": 500.0, "mtm": s2_mtm, "dd_pct": 4.20, "closed": len(s2_closed_trades), "open": 2, "filter_skips": {"BTCUSDT": 1}},
        }
    finally:
        sdb.close()


def clear_sample_data(data_dir: Path | None = None, *, allow_temp_dir: bool = False) -> dict[str, Any]:
    target_dir = validate_worktree_target(
        data_dir or (REPO_ROOT / "data"),
        allow_temp_dir=allow_temp_dir,
    )
    db_path = target_dir / "state.sqlite"
    remaining = 0

    if db_path.is_file():
        conn = sqlite3.connect(str(db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            tables = {
                row["name"]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            with conn:
                if "paper_equity_snapshots" in tables:
                    conn.execute("DELETE FROM paper_equity_snapshots WHERE is_sample = 1")
                if "paper_bar_audits" in tables:
                    conn.execute("DELETE FROM paper_bar_audits WHERE is_sample = 1")
                if "paper_trades" in tables:
                    conn.execute("DELETE FROM paper_trades WHERE trade_id LIKE ?", (f"{SAMPLE_TAG}_%",))
                if "paper_positions" in tables:
                    conn.execute(
                        "DELETE FROM paper_positions WHERE payload_json LIKE ?",
                        (f'%"{SAMPLE_TAG}"%',),
                    )
                if "paper_account_state" in tables:
                    conn.execute(
                        "DELETE FROM paper_account_state WHERE version_identity_json LIKE ?",
                        (f'%"{SAMPLE_TAG}"%',),
                    )
                if "paper_cycles" in tables:
                    conn.execute(
                        "DELETE FROM paper_cycles WHERE strategy_version LIKE ?",
                        (f"{SAMPLE_TAG}:%",),
                    )

            for tbl, col in (
                ("paper_equity_snapshots", "is_sample = 1"),
                ("paper_bar_audits", "is_sample = 1"),
                ("paper_trades", f"trade_id LIKE '{SAMPLE_TAG}_%'"),
                ("paper_positions", f"payload_json LIKE '%\"{SAMPLE_TAG}\"%'"),
                ("paper_account_state", f"version_identity_json LIKE '%\"{SAMPLE_TAG}\"%'"),
                ("paper_cycles", f"strategy_version LIKE '{SAMPLE_TAG}:%'"),
            ):
                if tbl in tables:
                    cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl} WHERE {col}").fetchone()[0]
                    remaining += int(cnt)
        finally:
            conn.close()

    for fname in (
        "paper_state_v3.5-cta-core-h1.json",
        "paper_state.json",
        "paper_state_cta-s2-500.json",
    ):
        fpath = target_dir / fname
        if fpath.is_file():
            try:
                parsed = json.loads(fpath.read_text(encoding="utf-8"))
                if isinstance(parsed, dict) and parsed.get("version_identity", {}).get("tag") == SAMPLE_TAG:
                    fpath.unlink()
            except Exception:
                pass

    return {"data_dir": str(target_dir), "remaining_sample_rows": remaining}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Worktree-only sample playbooks preview seeder.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--seed", action="store_true", help="Seed 14d (84-bar) SAMPLE_PREVIEW data locally.")
    group.add_argument("--clear", action="store_true", help="Remove all SAMPLE_PREVIEW rows cleanly.")
    parser.add_argument("--data-dir", type=Path, default=None, help="Optional override (still enforces safety guard).")
    args = parser.parse_args(argv)

    if args.seed:
        result = seed_sample_data(args.data_dir)
    else:
        result = clear_sample_data(args.data_dir)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
