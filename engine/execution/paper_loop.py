from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from engine.backtest.basket_4h import (
    CORE_SYMBOLS,
    PRIORITY_MAJORS,
    SATELLITE_SYMBOLS,
    SPOT_SYMBOL_MAP,
    UNIVERSE,
    _causal_vp_va,
)
from engine.execution.circuit_breaker import CircuitBreaker
from engine.features.causal_smc import (
    compute_causal_atr_pct,
    compute_ema_series,
    compute_stoch_rsi_kd,
)
from engine.features.strategies import _funding_zscore
from engine.learning.governance import (
    DirtyWorkingTreeError,
    compute_code_hash,
    compute_config_hash,
    get_git_sha,
    require_clean_working_tree,
)
from engine.providers.binance_rest import (
    fetch_funding_history,
    fetch_klines,
    fetch_perp_24hr_tickers,
)
from engine.reporting.sheets_reporter import SheetsReporter
from engine.storage.db import StateDB
from engine.strategy.macro_guard import evaluate_macro_regime
from engine.strategy.sizing import compute_smart_isolated_leverage

ROOT = Path(__file__).resolve().parent.parent.parent
DATA_DIR = ROOT / "data"
CACHE_DIR = DATA_DIR / "cache"
PAPER_STATE_PATH = DATA_DIR / "paper_state.json"
CALENDAR_PATH = ROOT / "config" / "macro_calendar.json"

FROZEN_STRATEGY_VERSION = "cta-wick-4h-v3.1"
FEE_RT = 0.0010
SLIP_ONE_WAY = 0.00015
MAX_WICK_SLOTS = 2
WICK_RISK_PCT = 0.50

PAPER_CANONICAL_CONFIG: dict[str, Any] = {
    "strategy_version": FROZEN_STRATEGY_VERSION,
    "mode": "PAPER",
    "timeframe": "4h",
    "priority_majors": list(PRIORITY_MAJORS),
    "core_symbols": list(CORE_SYMBOLS),
    "satellite_symbols": list(SATELLITE_SYMBOLS),
    "spot_symbol_map": dict(SPOT_SYMBOL_MAP),
    "cta_risk_pct": 1.0,
    "max_core_slots": 3,
    "priority_burst_slots": 1,
    "max_sat_slots": 1,
    "max_per_week": 5,
    "max_wick_slots": MAX_WICK_SLOTS,
    "wick_risk_pct": WICK_RISK_PCT,
    "fee_rt": FEE_RT,
    "slip_one_way": SLIP_ONE_WAY,
    "leverage_bounds": [5.0, 20.0],
    "daily_dd_limit_pct": 3.0,
    "max_consecutive_losses": 3,
}


def _load_paper_state() -> dict[str, Any]:
    if PAPER_STATE_PATH.exists():
        st = json.loads(PAPER_STATE_PATH.read_text(encoding="utf-8"))
        st["strategy_version"] = FROZEN_STRATEGY_VERSION
        return st
    return {
        "strategy_version": FROZEN_STRATEGY_VERSION,
        "mode": "PAPER",
        "initial_equity_usdt": 10000.0,
        "equity_usdt": 10000.0,
        "open_positions": {},
        "week_counts": {},
        "closed_count": 0,
        "closed_trades": [],
        "last_bar_ms_by_symbol": {},
    }


def _save_paper_state(state: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    PAPER_STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _manage_position_on_bar(
    pos_key: str,
    pos: dict[str, Any],
    perp: list[Any],
    idx: int,
    funding: list[Any],
    prev_seen_ms: int,
    state: dict[str, Any],
    cb: CircuitBreaker,
    reporter: SheetsReporter,
    closed_now: list[dict[str, Any]],
) -> None:
    b = perp[idx]
    sym = pos["symbol"]
    is_long = pos["direction"] == "LONG"

    for leg in pos.get("pending_legs", []):
        if not leg["filled"]:
            triggered = (is_long and b.high >= leg["px"]) or ((not is_long) and b.low <= leg["px"])
            if triggered:
                leg["filled"] = True
                new_qty = pos["qty"] + leg["qty"]
                pos["entry"] = (pos["entry"] * pos["qty"] + leg["px"] * leg["qty"]) / new_qty
                pos["qty"] = new_qty
                pos["notional"] += leg["qty"] * leg["px"]
                pos["margin_allocated_usdt"] = round(pos["notional"] / pos["leverage"], 2)
                pos["legs_filled"] += 1

    for fp in funding:
        if prev_seen_ms < fp.funding_time_ms <= b.close_time_ms:
            pay = (pos["qty"] * b.close) * fp.funding_rate
            pos["funding_pnl"] += -pay if is_long else pay

    hit = False
    exit_px = b.close
    if is_long:
        if b.low <= pos["trail_stop"]:
            hit = True
            exit_px = pos["trail_stop"] * (1.0 - SLIP_ONE_WAY)
        else:
            pos["extreme"] = max(pos["extreme"], b.high)
            cur_atr = b.close * (compute_causal_atr_pct(perp, idx, 14) / 100.0)
            pos["trail_stop"] = max(pos["trail_stop"], pos["extreme"] - max(b.close * 0.015, cur_atr * 3.0))
    else:
        if b.high >= pos["trail_stop"]:
            hit = True
            exit_px = pos["trail_stop"] * (1.0 + SLIP_ONE_WAY)
        else:
            pos["extreme"] = min(pos["extreme"], b.low)
            cur_atr = b.close * (compute_causal_atr_pct(perp, idx, 14) / 100.0)
            pos["trail_stop"] = min(pos["trail_stop"], pos["extreme"] + max(b.close * 0.015, cur_atr * 3.0))

    if hit:
        gross = (exit_px - pos["entry"]) * pos["qty"] if is_long else (pos["entry"] - exit_px) * pos["qty"]
        fees = pos["notional"] * FEE_RT
        net = gross - fees + pos["funding_pnl"]
        net_r = net / pos["risk_usdt"] if pos["risk_usdt"] > 0 else 0.0
        eq_before = state["equity_usdt"]
        state["equity_usdt"] = round(eq_before + net, 2)
        state["closed_count"] += 1
        cb.record_trade_result(b.close_time_ms, eq_before, net)

        closed_rec = {
            "trade_id": f"paper_{state['closed_count']:04d}",
            "mode": "PAPER",
            "strategy_version": pos.get("strategy_version", FROZEN_STRATEGY_VERSION),
            "git_sha": pos.get("git_sha", state.get("version_identity", {}).get("git_sha", "untracked")),
            "code_hash": pos.get("code_hash", state.get("version_identity", {}).get("code_hash", "")),
            "config_hash": pos.get("config_hash", state.get("version_identity", {}).get("config_hash", "")),
            "sleeve": pos.get("sleeve", "CTA"),
            "symbol": sym,
            "direction": pos["direction"],
            "leverage": pos.get("leverage", 5.0),
            "legs_filled": pos["legs_filled"],
            "opened_at_ms": pos["opened_at_ms"],
            "closed_at_ms": b.close_time_ms,
            "entry": round(pos["entry"], 6),
            "exit": round(exit_px, 6),
            "net_pnl": round(net, 2),
            "net_r": round(net_r, 2),
            "fees": round(fees, 2),
            "funding": round(pos["funding_pnl"], 2),
            "equity_after": state["equity_usdt"],
            "exit_reason": "TRAIL_STOP",
        }
        reporter.enqueue_trade(closed_rec)
        state.setdefault("closed_trades", []).append(closed_rec)
        closed_now.append(closed_rec)
        del state["open_positions"][pos_key]


def run_paper_cycle(
    days_warmup: int = 35,
    *,
    allow_dirty: bool = False,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """
    Stateful hands-off 4H PAPER cycle for Dual-Engine `cta-wick-4h-v3.1`:
    - Sleeve A (CTA): 4H Donchian24 breakout + EMA50/150 + Vol>=1.05x + Spot CVD + Outside 7d VAH/VAL
      + StochRSI NOT_PINNED_95 guard + 3-leg Pyramid (50/30/20) + 3.0x ATR trail (1.0% Core / 0.5% Sat).
    - Sleeve B (WICK): Independent 2-slot Trend Liquidation Wick (>=50% wick, range>=0.9x ATR, strong 35% close)
      + StochRSI flush (<=25 / >=75) + Spot CVD + 3.0x ATR trail (0.5% Core / 0.25% Sat).
    - Evaluates Tier-1 Macro Blackout + SQLite Circuit Breaker + Google Sheets outbox sync.
    - Enforces clean git working tree unless allow_dirty=True (dev override).
    """
    active_root = repo_root or ROOT
    tree_info = require_clean_working_tree(active_root, allow_dirty=allow_dirty)
    git_sha = get_git_sha(active_root)
    code_hash = compute_code_hash(active_root)
    config_hash = compute_config_hash(PAPER_CANONICAL_CONFIG)

    now_ms = int(time.time() * 1000)
    now_utc = datetime.now(tz=timezone.utc)
    wk_key = f"{now_utc.isocalendar()[0]}-W{now_utc.isocalendar()[1]:02d}"

    state = _load_paper_state()
    state["version_identity"] = {
        "strategy_version": FROZEN_STRATEGY_VERSION,
        "git_sha": git_sha,
        "code_hash": code_hash,
        "config_hash": config_hash,
        "working_tree_status": str(tree_info["status"]),
        "allow_dirty": allow_dirty,
    }
    macro = evaluate_macro_regime(CALENDAR_PATH, now_utc=now_utc)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    (CACHE_DIR / "macro_regime.json").write_text(json.dumps(macro, indent=2), encoding="utf-8")

    db = StateDB(DATA_DIR / "state.sqlite")
    cb = CircuitBreaker(db, daily_dd_limit_pct=3.0, max_consecutive_losses=3)
    reporter = SheetsReporter(db)

    new_entries: list[dict[str, Any]] = []
    closed_now: list[dict[str, Any]] = []
    diagnostics: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    try:
        live_tickers = fetch_perp_24hr_tickers(UNIVERSE)
    except Exception as exc:
        live_tickers = {}
        errors.append(f"live_tickers: {exc}")

    try:
        cb_locked, cb_reason = cb.is_locked(now_ms, state["equity_usdt"])

        for sym in UNIVERSE:
            try:
                spot_sym = SPOT_SYMBOL_MAP.get(sym, sym)
                perp = fetch_klines(sym, "4h", days=days_warmup, market="perp", end_time_ms=now_ms)
                spot = fetch_klines(spot_sym, "4h", days=days_warmup, market="spot", end_time_ms=now_ms)
                funding = fetch_funding_history(sym, days=15, end_time_ms=now_ms)
            except Exception as exc:
                errors.append(f"{sym}: {exc}")
                continue

            if len(perp) < 165:
                continue

            idx = len(perp) - 1
            b = perp[idx]
            prev_seen_ms = int(state["last_bar_ms_by_symbol"].get(sym, 0))
            state["last_bar_ms_by_symbol"][sym] = b.close_time_ms

            closes = [c.close for c in perp]
            ema50_d = compute_ema_series(closes, 50)[idx]
            ema150_d = compute_ema_series(closes, 150)[idx]
            stoch_k_series, _ = compute_stoch_rsi_kd(closes)
            stoch_k_now = stoch_k_series[idx]
            stoch_k_prev = stoch_k_series[idx - 1]
            recent_os = min(stoch_k_series[idx - 2 : idx + 1]) <= 25.0
            recent_ob = max(stoch_k_series[idx - 2 : idx + 1]) >= 75.0

            win_d = perp[idx - 24 : idx]
            hi_d = max(c.high for c in win_d)
            lo_d = min(c.low for c in win_d)
            avg_vol_d = sum(c.volume for c in win_d) / len(win_d)
            vol_ratio_d = (b.volume / avg_vol_d) if avg_vol_d > 0 else 0.0
            vah_d, val_d = _causal_vp_va(perp, idx, lookback=42, bins=28)
            spot_map = {c.open_time_ms: c for c in spot}
            sbs_d = [spot_map[perp[k].open_time_ms] for k in range(idx - 2, idx + 1) if perp[k].open_time_ms in spot_map]
            sv_d = sum(x.volume for x in sbs_d)
            si_d = (sum(x.cvd_delta for x in sbs_d) / sv_d) if sv_d > 0 else 0.0
            sbs_2 = [spot_map[perp[k].open_time_ms] for k in range(idx - 1, idx + 1) if perp[k].open_time_ms in spot_map]
            sv_2 = sum(x.volume for x in sbs_2)
            si_2 = (sum(x.cvd_delta for x in sbs_2) / sv_2) if sv_2 > 0 else 0.0

            dist_hi_pct = ((hi_d - b.close) / b.close) * 100.0 if b.close > 0 else 0.0
            dist_lo_pct = ((b.close - lo_d) / b.close) * 100.0 if b.close > 0 else 0.0
            macro_bias_d = "BULL" if ema50_d > ema150_d else "BEAR"
            va_pos_d = "ABOVE_VAH" if b.close > vah_d else ("BELOW_VAL" if b.close < val_d else "INSIDE_VA")
            pinned_long = stoch_k_now >= 95.0 and stoch_k_prev >= 95.0
            pinned_short = stoch_k_now <= 5.0 and stoch_k_prev <= 5.0
            stoch_pinned = (macro_bias_d == "BULL" and pinned_long) or (macro_bias_d == "BEAR" and pinned_short)

            # 1. Manage existing open PAPER positions (both CTA `sym` and WICK `sym:WICK`)
            if b.close_time_ms > prev_seen_ms:
                for pkey in (sym, f"{sym}:WICK"):
                    if pkey in state["open_positions"]:
                        _manage_position_on_bar(
                            pkey,
                            state["open_positions"][pkey],
                            perp,
                            idx,
                            funding,
                            prev_seen_ms,
                            state,
                            cb,
                            reporter,
                            closed_now,
                        )

            atr = b.close * (compute_causal_atr_pct(perp, idx, 14) / 100.0)
            is_priority = sym in PRIORITY_MAJORS
            is_sat = sym in SATELLITE_SYMBOLS

            # 2A. Scan Sleeve A: Breakout CTA + StochRSI NOT_PINNED_95 guard
            if sym not in state["open_positions"] and (not cb_locked) and macro["regime"] != "HALT" and atr > 0:
                open_core = sum(
                    1
                    for p in state["open_positions"].values()
                    if p.get("sleeve", "CTA") == "CTA" and p["symbol"] in CORE_SYMBOLS
                )
                open_sat = sum(
                    1
                    for p in state["open_positions"].values()
                    if p.get("sleeve", "CTA") == "CTA" and p["symbol"] in SATELLITE_SYMBOLS
                )
                wk_used = int(state["week_counts"].get(wk_key, 0))

                slot_ok = (
                    (open_sat < 1)
                    if is_sat
                    else (
                        (open_core < 4 if is_priority else open_core < 3)
                        and (is_priority or wk_used < 5)
                    )
                )
                d = (
                    "LONG"
                    if (b.close > hi_d and b.close > b.open)
                    else ("SHORT" if (b.close < lo_d and b.close < b.open) else None)
                )
                if slot_ok and d:
                    is_long = d == "LONG"
                    macro_ok = (is_long and ema50_d > ema150_d) or ((not is_long) and ema50_d < ema150_d)
                    vol_ok = vol_ratio_d >= 1.05
                    spot_ok = (si_d > 0.0) if is_long else (si_d < 0.0)
                    vp_ok = (b.close > vah_d) if is_long else (b.close < val_d)
                    not_pinned = not ((is_long and pinned_long) or ((not is_long) and pinned_short))

                    if macro_ok and vol_ok and spot_ok and vp_ok and not_pinned:
                        _, fr_z = _funding_zscore(funding, b.close_time_ms)
                        with_crowd = (is_long and fr_z >= 1.5) or ((not is_long) and fr_z <= -1.5)
                        rmult = (0.5 if is_sat else 1.0) * (0.5 if with_crowd else 1.0) * float(macro["size_multiplier"])
                        if rmult > 0:
                            entry = b.close * (1.0 + SLIP_ONE_WAY if is_long else 1.0 - SLIP_ONE_WAY)
                            sl_dist = max(b.close * 0.015, atr * 3.0)
                            sl_pct = (sl_dist / entry) * 100.0
                            leverage, est_liq_pct = compute_smart_isolated_leverage(sl_pct, min_leverage=5.0, max_leverage=20.0)
                            est_liq_price = entry * (1.0 - est_liq_pct / 100.0) if is_long else entry * (1.0 + est_liq_pct / 100.0)

                            risk_usdt = state["equity_usdt"] * 0.01 * rmult
                            full_qty = min(
                                risk_usdt / (sl_dist + entry * (FEE_RT + 2.0 * SLIP_ONE_WAY)),
                                (state["equity_usdt"] * leverage) / entry,
                            )
                            q1 = full_qty * 0.50
                            notional_1 = q1 * entry
                            margin_1 = round(notional_1 / leverage, 2)
                            p2 = entry + 0.80 * sl_dist if is_long else entry - 0.80 * sl_dist
                            p3 = entry + 1.60 * sl_dist if is_long else entry - 1.60 * sl_dist

                            pos_obj = {
                                "sleeve": "CTA",
                                "strategy_version": FROZEN_STRATEGY_VERSION,
                                "git_sha": git_sha,
                                "code_hash": code_hash,
                                "config_hash": config_hash,
                                "symbol": sym,
                                "tier": "SATELLITE" if is_sat else "CORE",
                                "direction": d,
                                "leverage": leverage,
                                "margin_allocated_usdt": margin_1,
                                "est_liq_price": round(est_liq_price, 6),
                                "opened_at_ms": b.close_time_ms,
                                "entry": entry,
                                "qty": q1,
                                "notional": notional_1,
                                "risk_usdt": risk_usdt,
                                "trail_stop": entry - sl_dist if is_long else entry + sl_dist,
                                "extreme": entry,
                                "funding_pnl": 0.0,
                                "legs_filled": 1,
                                "pending_legs": [
                                    {"px": p2, "qty": full_qty * 0.30, "filled": False},
                                    {"px": p3, "qty": full_qty * 0.20, "filled": False},
                                ],
                            }
                            state["open_positions"][sym] = pos_obj
                            state["week_counts"][wk_key] = wk_used + 1
                            new_entries.append(
                                {
                                    "sleeve": "CTA",
                                    "symbol": sym,
                                    "tier": pos_obj["tier"],
                                    "direction": d,
                                    "leverage": leverage,
                                    "margin_allocated_usdt": margin_1,
                                    "entry": round(entry, 6),
                                    "trail_stop": round(pos_obj["trail_stop"], 6),
                                    "est_liq_price": round(est_liq_price, 6),
                                    "risk_usdt": round(risk_usdt, 2),
                                }
                            )

            # 2B. Scan Independent Sleeve B: Trend Liquidation Wick + StochRSI Flush (W1B)
            w_key = f"{sym}:WICK"
            open_wick = sum(1 for p in state["open_positions"].values() if p.get("sleeve") == "WICK")
            rng = b.high - b.low
            lw_ratio = ((min(b.open, b.close) - b.low) / rng) if rng > 0 else 0.0
            uw_ratio = ((b.high - max(b.open, b.close)) / rng) if rng > 0 else 0.0
            close_pos = ((b.close - b.low) / rng) if rng > 0 else 0.5

            if (
                w_key not in state["open_positions"]
                and open_wick < MAX_WICK_SLOTS
                and (not cb_locked)
                and macro["regime"] != "HALT"
                and atr > 0
                and rng >= 0.9 * atr
            ):
                w_dir = None
                raw_sl = b.close
                if ema50_d > ema150_d and lw_ratio >= 0.50 and close_pos >= 0.65 and recent_os and si_2 > 0.0:
                    w_dir = "LONG"
                    raw_sl = min(b.low - 0.25 * atr, b.close - 1.5 * atr)
                elif ema50_d < ema150_d and uw_ratio >= 0.50 and close_pos <= 0.35 and recent_ob and si_2 < 0.0:
                    w_dir = "SHORT"
                    raw_sl = max(b.high + 0.25 * atr, b.close + 1.5 * atr)

                if w_dir is not None:
                    is_long = w_dir == "LONG"
                    _, fr_z = _funding_zscore(funding, b.close_time_ms)
                    with_crowd = (is_long and fr_z >= 1.5) or ((not is_long) and fr_z <= -1.5)
                    rmult = (0.5 if is_sat else 1.0) * (0.5 if with_crowd else 1.0) * float(macro["size_multiplier"])
                    if rmult > 0:
                        entry = b.close * (1.0 + SLIP_ONE_WAY if is_long else 1.0 - SLIP_ONE_WAY)
                        sl_dist = max(abs(entry - raw_sl), b.close * 0.015, atr * 1.0)
                        sl_pct = (sl_dist / entry) * 100.0
                        leverage, est_liq_pct = compute_smart_isolated_leverage(sl_pct, min_leverage=5.0, max_leverage=20.0)
                        est_liq_price = entry * (1.0 - est_liq_pct / 100.0) if is_long else entry * (1.0 + est_liq_pct / 100.0)

                        risk_usdt = state["equity_usdt"] * (WICK_RISK_PCT / 100.0) * rmult
                        qty = min(
                            risk_usdt / (sl_dist + entry * (FEE_RT + 2.0 * SLIP_ONE_WAY)),
                            (state["equity_usdt"] * leverage) / entry,
                        )
                        notional = qty * entry
                        margin = round(notional / leverage, 2)

                        w_obj = {
                            "sleeve": "WICK",
                            "strategy_version": FROZEN_STRATEGY_VERSION,
                            "git_sha": git_sha,
                            "code_hash": code_hash,
                            "config_hash": config_hash,
                            "symbol": sym,
                            "tier": "SATELLITE" if is_sat else "CORE",
                            "direction": w_dir,
                            "leverage": leverage,
                            "margin_allocated_usdt": margin,
                            "est_liq_price": round(est_liq_price, 6),
                            "opened_at_ms": b.close_time_ms,
                            "entry": entry,
                            "qty": qty,
                            "notional": notional,
                            "risk_usdt": risk_usdt,
                            "trail_stop": entry - sl_dist if is_long else entry + sl_dist,
                            "extreme": entry,
                            "funding_pnl": 0.0,
                            "legs_filled": 1,
                            "pending_legs": [],
                        }
                        state["open_positions"][w_key] = w_obj
                        new_entries.append(
                            {
                                "sleeve": "WICK",
                                "symbol": sym,
                                "tier": w_obj["tier"],
                                "direction": w_dir,
                                "leverage": leverage,
                                "margin_allocated_usdt": margin,
                                "entry": round(entry, 6),
                                "trail_stop": round(w_obj["trail_stop"], 6),
                                "est_liq_price": round(est_liq_price, 6),
                                "risk_usdt": round(risk_usdt, 2),
                            }
                        )

            # 3. Build rich live per-coin diagnostic telemetry (CTA + WICK + StochRSI)
            active_pos = state["open_positions"].get(sym) or state["open_positions"].get(w_key)
            if active_pos:
                block_msg = f"OPEN {active_pos.get('sleeve', 'CTA')} {active_pos['direction']}"
            elif macro["regime"] == "HALT":
                block_msg = "MACRO HALT"
            elif cb_locked:
                block_msg = "KILL-SWITCH LOCKED"
            elif stoch_pinned:
                block_msg = f"StochRSI pinned ({stoch_k_now:.0f})"
            elif macro_bias_d == "BULL" and b.close <= hi_d:
                block_msg = f"Need +{dist_hi_pct:.2f}% to 4d High"
            elif macro_bias_d == "BEAR" and b.close >= lo_d:
                block_msg = f"Need -{dist_lo_pct:.2f}% to 4d Low"
            elif vol_ratio_d < 1.05:
                block_msg = f"Low vol ({vol_ratio_d:.2f}x < 1.05x)"
            elif (macro_bias_d == "BULL" and va_pos_d != "ABOVE_VAH") or (macro_bias_d == "BEAR" and va_pos_d != "BELOW_VAL"):
                block_msg = f"VP gate ({va_pos_d})"
            elif (macro_bias_d == "BULL" and si_d <= 0) or (macro_bias_d == "BEAR" and si_d >= 0):
                block_msg = f"Spot CVD opposed ({si_d:+.2f})"
            else:
                block_msg = "READY / TRIGGERED"

            if w_key in state["open_positions"]:
                wick_status = f"OPEN WICK {state['open_positions'][w_key]['direction']}"
            elif macro_bias_d == "BULL":
                wick_status = "FLUSH ARMED (<=25)" if recent_os else f"Await Stoch<=25 ({stoch_k_now:.0f})"
            else:
                wick_status = "SPIKE ARMED (>=75)" if recent_ob else f"Await Stoch>=75 ({stoch_k_now:.0f})"

            ticker = live_tickers.get(sym, {})
            live_px = float(ticker.get("last_price", b.close))
            change_24h = float(ticker.get("price_change_pct_24h", 0.0))
            live_dist_hi_pct = ((hi_d - live_px) / live_px) * 100.0 if live_px > 0 else 0.0
            live_dist_lo_pct = ((live_px - lo_d) / live_px) * 100.0 if live_px > 0 else 0.0
            live_va_pos = "ABOVE_VAH" if live_px > vah_d else ("BELOW_VAL" if live_px < val_d else "INSIDE_VA")
            live_breaking = (macro_bias_d == "BULL" and live_px > hi_d) or (macro_bias_d == "BEAR" and live_px < lo_d)

            unrealized_pnl = None
            if active_pos:
                upnl = (
                    (live_px - active_pos["entry"]) * active_pos["qty"]
                    if active_pos["direction"] == "LONG"
                    else (active_pos["entry"] - live_px) * active_pos["qty"]
                )
                unrealized_pnl = round(upnl, 2)
                live_status = f"OPEN {active_pos.get('sleeve', 'CTA')} {active_pos['direction']} ({'+' if upnl >= 0 else ''}${upnl:.2f})"
            elif macro["regime"] == "HALT":
                live_status = "MACRO HALT"
            elif cb_locked:
                live_status = "KILL-SWITCH LOCKED"
            elif macro_bias_d == "BULL":
                if live_px > hi_d:
                    live_status = f"BREAKING 4d HI (+{-live_dist_hi_pct:.2f}%) · AWAIT 4H"
                else:
                    live_status = f"LIVE +{live_dist_hi_pct:.2f}% to 4d High"
            else:
                if live_px < lo_d:
                    live_status = f"BREAKING 4d LO (-{-live_dist_lo_pct:.2f}%) · AWAIT 4H"
                else:
                    live_status = f"LIVE -{live_dist_lo_pct:.2f}% to 4d Low"

            diagnostics[sym] = {
                "live_price": round(live_px, 6),
                "change_24h_pct": round(change_24h, 2),
                "close": round(b.close, 6),
                "macro_bias": macro_bias_d,
                "stoch_rsi_k": round(stoch_k_now, 1),
                "stoch_pinned": stoch_pinned,
                "wick_status": wick_status,
                "dist_to_high_pct": round(dist_hi_pct, 2),
                "dist_to_low_pct": round(dist_lo_pct, 2),
                "live_dist_to_high_pct": round(live_dist_hi_pct, 2),
                "live_dist_to_low_pct": round(live_dist_lo_pct, 2),
                "vol_ratio": round(vol_ratio_d, 2),
                "va_position": va_pos_d,
                "live_va_position": live_va_pos,
                "live_breaking": live_breaking,
                "live_status": live_status,
                "unrealized_pnl_usdt": unrealized_pnl,
                "spot_cvd": round(si_d, 3),
                "blocking_reason": block_msg,
                "bar_close_ms": b.close_time_ms,
                "price_updated_utc": now_utc.isoformat(),
            }

        _save_paper_state(state)
        outbox = reporter.get_outbox_stats()
        flush = reporter.flush_pending(dry_run=not outbox["configured"])
        db.record_paper_cycle(
            {
                "scanned_at_utc": now_utc.isoformat(),
                "strategy_version": FROZEN_STRATEGY_VERSION,
                "git_sha": git_sha,
                "working_tree_status": str(tree_info["status"]),
                "allow_dirty": allow_dirty,
                "config_hash": config_hash,
                "code_hash": code_hash,
                "equity_usdt": state["equity_usdt"],
                "macro_regime": macro["regime"],
                "cb_locked": cb_locked,
                "open_positions_count": len(state["open_positions"]),
                "new_entries_count": len(new_entries),
                "closed_count": len(closed_now),
                "errors": errors,
            }
        )
    finally:
        db.close()

    summary = {
        "strategy_version": FROZEN_STRATEGY_VERSION,
        "git_sha": git_sha,
        "code_hash": code_hash,
        "config_hash": config_hash,
        "working_tree_status": str(tree_info["status"]),
        "allow_dirty": allow_dirty,
        "mode": "PAPER",
        "scanned_at_utc": now_utc.isoformat(),
        "equity_usdt": state["equity_usdt"],
        "macro_regime": macro["regime"],
        "circuit_breaker_locked": cb_locked,
        "circuit_breaker_reason": cb_reason,
        "open_positions_count": len(state["open_positions"]),
        "open_positions": list(state["open_positions"].keys()),
        "new_entries": new_entries,
        "closed_now": closed_now,
        "diagnostics": diagnostics,
        "sheets_outbox": outbox,
        "sheets_flush": flush,
        "errors": errors,
    }
    (CACHE_DIR / "paper_scan_latest.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Run one 4H PAPER cycle for cta-wick-4h-v3.1")
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Development override: allow execution on a dirty or untracked git working tree.",
    )
    parser.add_argument("--days-warmup", type=int, default=35)
    args = parser.parse_args()

    try:
        summary = run_paper_cycle(days_warmup=args.days_warmup, allow_dirty=args.allow_dirty)
    except DirtyWorkingTreeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc

    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
