from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import sys
import time
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from engine.backtest.basket_4h import (
    CORE_SYMBOLS,
    PRIORITY_MAJORS,
    SATELLITE_SYMBOLS,
    SPOT_SYMBOL_MAP,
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
    DEFAULT_EXCHANGE_FILTERS,
    FOUR_HOUR_MS,
    MAX_CATCHUP_BARS,
    MAX_FETCH_DAYS,
    DatasetValidationResult,
    fetch_exchange_filters,
    fetch_funding_history,
    fetch_klines,
    fetch_perp_24hr_tickers,
    fetch_perp_book_tickers,
    validate_symbol_dataset,
)
from engine.reporting.sheets_reporter import SheetsReporter
from engine.storage.atomic import atomic_write_json
from engine.storage.db import CycleIdempotencyConflictError, PaperEvent, StateDB, _sanitize_error_str
from engine.storage.locks import LockAcquisitionError, execution_lock
from engine.strategy.execution_realism import (
    EXECUTION_POLICY,
    FUNDING_DEVIATION_MS,
    MMR_SNAPSHOT,
    candidate_enabled,
    candidate_funding_blocked,
    candidate_mtm_equity,
    candidate_open_position,
    candidate_risk_blocked,
    isolated_liquidation,
    manage_candidate_position,
)
from engine.strategy.h1_risk import (
    DEFAULT_H1_CONFIG,
    H1RiskState,
    H1_TIER_NORMAL,
    compute_h1_derived_limits,
    compute_mtm_equity,
    evaluate_h1_risk_state,
)
from engine.strategy.macro_guard import evaluate_macro_regime
from engine.strategy.playbooks import load_enabled_playbooks
from engine.strategy.profiles import ACTIVE_PAPER_PROFILE, StrategyProfile, get_strategy_profile
from engine.strategy.s2_playbook import evaluate_soak_guard, process_s2_bar_cycle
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
DEFAULT_MAX_ENTRY_BAR_AGE_SEC = 900.0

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


def _iso_week_key(ts_ms: int) -> str:
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    iso = dt.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def compute_closed_bar_digest(
    symbol_datasets: dict[str, dict[str, Any]],
    universe: Sequence[str],
    bar_close_ms: int,
    *,
    funding_lookback_ms: int = 30 * 86_400_000,
    execution_policy: str | None = None,
) -> str:
    """
    Deterministic SHA-256 digest of closed OHLCV bars (perp + spot) and funding <= `bar_close_ms`.
    Explicitly excludes transient live_tickers, book_tickers, now_utc, and external snapshots.
    """
    target_ms = int(bar_close_ms)
    cutoff_fr_ms = target_ms - int(funding_lookback_ms)
    cutoff_settlement_ms = target_ms + 1 + FUNDING_DEVIATION_MS if execution_policy == EXECUTION_POLICY else target_ms
    per_symbol_facts: list[Any] = []
    for sym in sorted(set(str(s) for s in universe)):
        ds = symbol_datasets.get(sym)
        if not ds:
            per_symbol_facts.append([sym, None, None, []])
            continue
        perp_rows = sorted(
            (c for c in (ds.get("perp") or []) if int(c.close_time_ms) <= target_ms),
            key=lambda x: int(x.close_time_ms),
        )[-25:]
        perp_norm = [
            [
                sym,
                int(c.close_time_ms),
                f"{float(c.open):.8f}",
                f"{float(c.high):.8f}",
                f"{float(c.low):.8f}",
                f"{float(c.close):.8f}",
                f"{float(c.volume):.8f}",
            ]
            for c in perp_rows
        ]
        spot_candidates = ds.get("spot") or list((ds.get("spot_map") or {}).values())
        spot_rows = sorted(
            (c for c in spot_candidates if int(c.close_time_ms) <= target_ms),
            key=lambda x: int(x.close_time_ms),
        )[-25:]
        spot_norm = [
            [
                sym,
                int(c.close_time_ms),
                f"{float(c.close):.8f}",
                f"{float(c.volume):.8f}",
                f"{float(getattr(c, 'taker_buy_volume', 0.0)):.8f}",
            ]
            for c in spot_rows
        ]
        fr_rows = sorted(
            (
                fp
                for fp in (ds.get("funding") or [])
                if cutoff_fr_ms < int(fp.funding_time_ms) <= cutoff_settlement_ms
            ),
            key=lambda x: int(x.funding_time_ms),
        )
        fr_norm = [
            [int(fp.funding_time_ms), f"{float(fp.funding_rate):.10f}"]
            for fp in fr_rows
        ]
        # Optional settlement marks enrich the funding audit, independent of the decision digest.
        per_symbol_facts.append([sym, perp_norm, spot_norm, fr_norm])

    facts = {"bar_close_ms": target_ms, "symbols": per_symbol_facts}
    if execution_policy == EXECUTION_POLICY:
        facts["execution_policy"] = execution_policy
    canonical = json.dumps(
        facts,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_paper_canonical_config(profile: StrategyProfile | None = None) -> dict[str, Any]:
    """Return canonical paper config for the active profile (exact v3.1 hash when v3.1)."""
    if profile is None or profile.name == "v3.1":
        return dict(PAPER_CANONICAL_CONFIG)
    cfg: dict[str, Any] = {
        "strategy_version": profile.strategy_version,
        "profile_name": profile.name,
        "mode": "PAPER",
        "timeframe": "4h",
        "priority_majors": list(profile.priority_majors),
        "core_symbols": list(profile.core_symbols),
        "satellite_symbols": list(profile.satellite_symbols),
        "spot_symbol_map": dict(profile.spot_symbol_map),
        "cta_risk_pct": profile.risk_pct,
        "max_core_slots": profile.max_concurrent,
        "priority_burst_slots": profile.priority_burst_slots,
        "max_sat_slots": profile.max_sat_slots,
        "max_per_week": profile.max_per_week,
        "enable_wick_sleeve": profile.enable_wick_sleeve,
        "max_wick_slots": profile.max_wick_slots,
        "wick_risk_pct": profile.wick_risk_pct,
        "max_same_dir_heat_pct": profile.max_same_dir_heat_pct,
        "fee_rt": profile.fee_rt,
        "slip_one_way": profile.slip_one_way,
        "leverage_bounds": [5.0, 20.0],
        "daily_dd_limit_pct": profile.daily_dd_limit_pct,
        "max_consecutive_losses": profile.max_consecutive_losses,
    }
    if profile.dynamic_risk_mode == "h1" and profile.h1_config is not None:
        cfg.update(
            {
                "dynamic_risk_mode": "h1",
                "h1_normal_risk_pct": profile.h1_config.normal_risk_pct,
                "h1_brake_risk_pct": profile.h1_config.brake_risk_pct,
                "h1_trigger_dd_pct": profile.h1_config.trigger_dd_pct,
                "h1_reset_dd_pct": profile.h1_config.reset_dd_pct,
                "h1_same_dir_heat_mult": profile.h1_config.same_dir_heat_mult,
                "h1_daily_cb_floor_pct": profile.h1_config.daily_cb_floor_pct,
            }
        )
    return cfg


def compute_quote_drift_telemetry(
    close_t: float,
    book_ticker: dict[str, float] | None,
    direction: str | None = None,
) -> dict[str, Any]:
    """
    Compute non-invasive live quote drift & implementation shortfall vs bar `close_t`.
    Positive `implementation_shortfall_bps` means adverse cost relative to `close_t`:
    - LONG: `(best_ask - close_t) / close_t * 10000`
    - SHORT: `(close_t - best_bid) / close_t * 10000`
    - Neutral (no directional bias): `(mid_price - close_t) / close_t * 10000`
    """
    if not book_ticker or close_t <= 0.0:
        return {
            "close_t": round(float(close_t), 6),
            "best_bid": None,
            "best_ask": None,
            "mid_price": None,
            "spread_bps": None,
            "implementation_shortfall_bps": None,
        }

    best_bid = float(book_ticker.get("bid_price", 0.0) or 0.0)
    best_ask = float(book_ticker.get("ask_price", 0.0) or 0.0)
    mid_price = float(book_ticker.get("mid_price", 0.0) or 0.0)
    if mid_price <= 0.0 and best_bid > 0.0 and best_ask > 0.0:
        mid_price = (best_bid + best_ask) / 2.0
    elif mid_price <= 0.0:
        mid_price = best_bid or best_ask

    spread_bps = ((best_ask - best_bid) / mid_price) * 10000.0 if mid_price > 0.0 else 0.0
    if direction == "LONG" and best_ask > 0.0:
        shortfall_bps = ((best_ask - close_t) / close_t) * 10000.0
    elif direction == "SHORT" and best_bid > 0.0:
        shortfall_bps = ((close_t - best_bid) / close_t) * 10000.0
    elif mid_price > 0.0:
        shortfall_bps = ((mid_price - close_t) / close_t) * 10000.0
    else:
        shortfall_bps = None

    return {
        "close_t": round(float(close_t), 6),
        "best_bid": round(best_bid, 6) if best_bid > 0.0 else None,
        "best_ask": round(best_ask, 6) if best_ask > 0.0 else None,
        "mid_price": round(mid_price, 6) if mid_price > 0.0 else None,
        "spread_bps": round(spread_bps, 3) if mid_price > 0.0 else None,
        "implementation_shortfall_bps": round(shortfall_bps, 3) if shortfall_bps is not None else None,
    }


def _default_paper_state(
    strategy_version: str = FROZEN_STRATEGY_VERSION,
    active_risk_pct: float = 1.0,
    initial_equity_usdt: float = 10000.0,
) -> dict[str, Any]:
    init_eq = float(initial_equity_usdt)
    return {
        "strategy_version": strategy_version,
        "mode": "PAPER",
        "initial_equity_usdt": init_eq,
        "equity_usdt": init_eq,
        "peak_mtm_equity": init_eq,
        "mtm_dd_pct": 0.0,
        "h1_tier": H1_TIER_NORMAL,
        "active_risk_pct": float(active_risk_pct),
        "open_positions": {},
        "week_counts": {},
        "closed_count": 0,
        "closed_trades": [],
        "last_bar_ms_by_symbol": {},
        "liquidations_count": 0,
        "state_authority": "sqlite",
    }


def _load_paper_state(
    db: StateDB | None = None,
    strategy_version: str = FROZEN_STRATEGY_VERSION,
    account_key: str = "default",
    default_risk_pct: float = 1.0,
    initial_equity_usdt: float = 10000.0,
) -> dict[str, Any]:
    """
    Load live paper state with SQLite (`state.sqlite`) as authoritative store.
    Performs a one-time bootstrap migration from legacy `paper_state.json` ONLY when
    `account_key == 'default'`; multi-playbook accounts boot cleanly at `initial_equity_usdt`.
    """
    init_eq = float(initial_equity_usdt)
    if db is not None:
        st = db.load_paper_state(account_key=account_key)
        if st is not None:
            st["strategy_version"] = strategy_version
            st.setdefault("initial_equity_usdt", init_eq)
            st.setdefault("peak_mtm_equity", float(st.get("equity_usdt", init_eq)))
            st.setdefault("mtm_dd_pct", 0.0)
            st.setdefault("h1_tier", H1_TIER_NORMAL)
            st.setdefault("active_risk_pct", float(default_risk_pct))
            st["state_authority"] = "sqlite"
            return st

        if account_key == "default" and PAPER_STATE_PATH.exists():
            st = json.loads(PAPER_STATE_PATH.read_text(encoding="utf-8"))
            st.setdefault("mode", "PAPER")
            st.setdefault("initial_equity_usdt", init_eq)
            st.setdefault("equity_usdt", init_eq)
            st.setdefault("peak_mtm_equity", float(st.get("equity_usdt", init_eq)))
            st.setdefault("mtm_dd_pct", 0.0)
            st.setdefault("h1_tier", H1_TIER_NORMAL)
            st.setdefault("active_risk_pct", float(default_risk_pct))
            st.setdefault("open_positions", {})
            st.setdefault("week_counts", {})
            st.setdefault("closed_count", len(st.get("closed_trades", [])))
            st.setdefault("closed_trades", [])
            st.setdefault("last_bar_ms_by_symbol", {})
            st["strategy_version"] = strategy_version
            st["state_authority"] = "sqlite"
            db.save_paper_state(st, account_key=account_key)
            return st

        st = _default_paper_state(
            strategy_version=strategy_version,
            active_risk_pct=default_risk_pct,
            initial_equity_usdt=init_eq,
        )
        db.save_paper_state(st, account_key=account_key)
        return st

    if account_key == "default" and PAPER_STATE_PATH.exists():
        st = json.loads(PAPER_STATE_PATH.read_text(encoding="utf-8"))
        st["strategy_version"] = strategy_version
        st.setdefault("peak_mtm_equity", float(st.get("equity_usdt", init_eq)))
        st.setdefault("mtm_dd_pct", 0.0)
        st.setdefault("h1_tier", H1_TIER_NORMAL)
        st.setdefault("active_risk_pct", float(default_risk_pct))
        return st
    return _default_paper_state(
        strategy_version=strategy_version,
        active_risk_pct=default_risk_pct,
        initial_equity_usdt=init_eq,
    )


def _save_paper_state(state: dict[str, Any]) -> None:
    """Persist derived `paper_state.json` snapshot atomically via temp-file + fsync + os.replace."""
    atomic_write_json(PAPER_STATE_PATH, state, indent=2)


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
    *,
    fee_rt: float = FEE_RT,
    slip_one_way: float = SLIP_ONE_WAY,
    strategy_version: str = FROZEN_STRATEGY_VERSION,
    account_key: str | None = None,
    pyramid_fills: list[dict[str, Any]] | None = None,
    bar_flags_out: dict[str, Any] | None = None,
) -> None:
    b = perp[idx]
    sym = pos["symbol"]
    is_long = pos["direction"] == "LONG"

    # Keep Chandelier 3.0x ATR trail intact — do NOT move trail_stop to breakeven on pyramid fills.
    filled_leg_on_bar = False
    for leg in pos.get("pending_legs", []):
        if not leg["filled"]:
            triggered = (is_long and b.high >= leg["px"]) or ((not is_long) and b.low <= leg["px"])
            if triggered:
                leg["filled"] = True
                filled_leg_on_bar = True
                new_qty = pos["qty"] + leg["qty"]
                pos["entry"] = (pos["entry"] * pos["qty"] + leg["px"] * leg["qty"]) / new_qty
                pos["qty"] = new_qty
                pos["notional"] += leg["qty"] * leg["px"]
                pos["margin_allocated_usdt"] = round(pos["notional"] / pos["leverage"], 2)
                pos["legs_filled"] += 1
                if pyramid_fills is not None:
                    pyramid_fills.append(
                        {
                            "pos_key": pos_key,
                            "symbol": sym,
                            "leg_num": int(pos["legs_filled"]),
                            "fill_px": float(leg["px"]),
                            "new_qty": float(new_qty),
                            "legs_filled": int(pos["legs_filled"]),
                            "opened_at_ms": int(pos["opened_at_ms"]),
                        }
                    )

    prev_ms = prev_seen_ms if prev_seen_ms > 0 else (perp[idx - 1].close_time_ms if idx >= 1 else 0)
    for fp in funding:
        if prev_ms < fp.funding_time_ms <= b.close_time_ms:
            pay = (pos["qty"] * b.close) * fp.funding_rate
            pos["funding_pnl"] += -pay if is_long else pay
            pos["funding_cursor_ms"] = max(pos.get("funding_cursor_ms", 0), fp.funding_time_ms)

    hit = False
    exit_px = b.close
    stop_px = float(pos["trail_stop"])
    if is_long:
        if b.low <= pos["trail_stop"]:
            hit = True
            exit_px = pos["trail_stop"] * (1.0 - slip_one_way)
        else:
            pos["extreme"] = max(pos["extreme"], b.high)
            cur_atr = b.close * (compute_causal_atr_pct(perp, idx, 14) / 100.0)
            pos["trail_stop"] = max(pos["trail_stop"], pos["extreme"] - max(b.close * 0.015, cur_atr * 3.0))
    else:
        if b.high >= pos["trail_stop"]:
            hit = True
            exit_px = pos["trail_stop"] * (1.0 + slip_one_way)
        else:
            pos["extreme"] = min(pos["extreme"], b.low)
            cur_atr = b.close * (compute_causal_atr_pct(perp, idx, 14) / 100.0)
            pos["trail_stop"] = min(pos["trail_stop"], pos["extreme"] + max(b.close * 0.015, cur_atr * 3.0))

    if bar_flags_out is not None:
        ambiguous = bool(filled_leg_on_bar and hit)
        gap = bool(hit and ((is_long and b.open < stop_px) or ((not is_long) and b.open > stop_px)))
        open_delta_bps = round(((b.open - stop_px) / stop_px) * 10000.0, 2) if (hit and stop_px > 0.0) else None
        if ambiguous:
            bar_flags_out["ambiguous_count"] = int(bar_flags_out.get("ambiguous_count", 0)) + 1
        sym_flags = bar_flags_out.setdefault("by_symbol", {}).setdefault(
            sym,
            {"ambiguous_same_bar_add_stop": False, "gap_through_stop": False, "open_vs_stop_delta_bps": None},
        )
        if ambiguous:
            sym_flags["ambiguous_same_bar_add_stop"] = True
        if gap:
            sym_flags["gap_through_stop"] = True
        if open_delta_bps is not None:
            sym_flags["open_vs_stop_delta_bps"] = open_delta_bps

    if hit:
        gross = (exit_px - pos["entry"]) * pos["qty"] if is_long else (pos["entry"] - exit_px) * pos["qty"]
        fees = pos["notional"] * fee_rt
        net = gross - fees + pos["funding_pnl"]
        net_r = net / pos["risk_usdt"] if pos["risk_usdt"] > 0 else 0.0
        eq_before = state["equity_usdt"]
        state["equity_usdt"] = round(eq_before + net, 2)
        state["closed_count"] += 1
        cb.record_trade_result(b.close_time_ms, eq_before, net)

        closed_rec = {
            "trade_id": f"paper_{state['closed_count']:04d}",
            "mode": "PAPER",
            "strategy_version": pos.get("strategy_version", strategy_version),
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
            "qty": round(pos["qty"], 6),
            "initial_stop": round(pos.get("initial_stop", pos["entry"]), 6),
            "risk_usdt": round(pos["risk_usdt"], 2),
            "net_pnl": round(net, 2),
            "net_r": round(net_r, 2),
            "fees": round(fees, 2),
            "funding": round(pos["funding_pnl"], 2),
            "equity_after": state["equity_usdt"],
            "exit_reason": "TRAIL_STOP",
        }
        reporter.enqueue_trade(closed_rec, account_key=account_key or cb.account_key)
        state.setdefault("closed_trades", []).append(closed_rec)
        closed_now.append(closed_rec)
        del state["open_positions"][pos_key]


def _apply_h1_update(
    state: dict[str, Any],
    profile: StrategyProfile,
    frames: dict[str, dict[str, Any]],
    cb: CircuitBreaker,
    live_tickers: dict[str, dict[str, float]] | None = None,
    *,
    candidate: bool = False,
) -> H1RiskState:
    cfg = profile.h1_config or DEFAULT_H1_CONFIG
    open_positions = state.get("open_positions", {})
    mark_prices = {sym: float(fr["bar"].close) for sym, fr in frames.items()}
    tickers = live_tickers or {}
    missing_open_mark = False
    for pos in open_positions.values():
        sym = str(pos["symbol"])
        if sym in mark_prices:
            continue
        fallback_px = float((tickers.get(sym) or {}).get("last_price") or 0.0)
        if fallback_px > 0.0:
            mark_prices[sym] = fallback_px
        else:
            missing_open_mark = True
            break

    if missing_open_mark:
        closed_eq = float(state["equity_usdt"])
        prev_peak = float(state.get("peak_mtm_equity", closed_eq))
        prev_dd = float(state.get("mtm_dd_pct", 0.0))
        prev_tier_raw = str(state.get("h1_tier", H1_TIER_NORMAL))
        prev_tier = "BRAKE_2_5PCT" if prev_tier_raw == "BRAKE_2_5PCT" else H1_TIER_NORMAL
        prev_risk = float(
            state.get(
                "active_risk_pct",
                cfg.brake_risk_pct if prev_tier == "BRAKE_2_5PCT" else cfg.normal_risk_pct,
            )
        )
        max_heat, cb_signed, cb_abs = compute_h1_derived_limits(prev_risk, cfg)
        state["peak_mtm_equity"] = prev_peak
        state["mtm_dd_pct"] = prev_dd
        state["h1_tier"] = prev_tier
        state["active_risk_pct"] = prev_risk
        cb.daily_dd_limit_pct = cb_abs
        return H1RiskState(
            peak_mtm_equity=prev_peak,
            mtm_equity=closed_eq,
            mtm_dd_pct=prev_dd,
            h1_tier=prev_tier,
            active_risk_pct=prev_risk,
            max_same_dir_heat_pct=max_heat,
            daily_dd_limit_signed_pct=cb_signed,
            daily_dd_limit_pct=cb_abs,
        )

    h1 = evaluate_h1_risk_state(
        closed_equity=candidate_mtm_equity(state, mark_prices, profile.fee_rt)
        if candidate else float(state["equity_usdt"]),
        open_positions={} if candidate else open_positions,
        mark_prices=mark_prices,
        fee_rt=profile.fee_rt,
        prev_peak_mtm_equity=state.get("peak_mtm_equity"),
        prev_tier=str(state.get("h1_tier", H1_TIER_NORMAL)),
        config=cfg,
    )
    state["peak_mtm_equity"] = h1.peak_mtm_equity
    state["mtm_dd_pct"] = h1.mtm_dd_pct if candidate else round(h1.mtm_dd_pct, 4)
    state["h1_tier"] = h1.h1_tier
    state["active_risk_pct"] = h1.active_risk_pct
    cb.daily_dd_limit_pct = h1.daily_dd_limit_pct
    return h1


def process_paper_bar_cycle(
    *,
    state: dict[str, Any],
    cb: CircuitBreaker,
    reporter: SheetsReporter,
    profile: StrategyProfile,
    symbol_datasets: dict[str, dict[str, Any]],
    macro: dict[str, Any],
    version_identity: dict[str, Any],
    now_utc: datetime,
    live_tickers: dict[str, dict[str, float]] | None = None,
    book_tickers: dict[str, dict[str, float]] | None = None,
    max_entry_bar_age_sec: float | None = None,
    allow_entries: bool = True,
    entries_blocked_reason: str = "CATCHUP_ENTRIES_SUPPRESSED",
    target_close_ms: int | None = None,
    historical_funding: bool = False,
    funding_degraded: bool = False,
) -> dict[str, Any]:
    """
    Pure two-phase bar cycle shared by live `run_paper_cycle` and `parity_replay.py`:
      Phase 0: Precompute strictly causal bar features per symbol.
      Phase 1: Settle ALL open position exits across ALL symbols BEFORE any new entry scans,
               refreshing `cb_locked` after each symbol's bar management.
      Phase 2A/2B: Scan Sleeve A (CTA) and Sleeve B (WICK, if enabled) using bar `close_time_ms`
               for `wk_key` and refreshing `cb_locked` per symbol.
      Phase 3: Update `last_bar_ms_by_symbol`, diagnostics, and non-invasive quote drift telemetry.
    """
    live_tickers = live_tickers or {}
    book_tickers = book_tickers or {}
    new_entries: list[dict[str, Any]] = []
    closed_now: list[dict[str, Any]] = []
    pyramid_fills: list[dict[str, Any]] = []
    diagnostics: dict[str, dict[str, Any]] = {}
    telemetry_rows: list[dict[str, Any]] = []
    entry_dirs_by_sym: dict[str, str] = {}

    git_sha = str(version_identity.get("git_sha", "untracked"))
    code_hash = str(version_identity.get("code_hash", ""))
    config_hash = str(version_identity.get("config_hash", ""))
    strategy_version = profile.strategy_version
    candidate = candidate_enabled(version_identity)
    if candidate and (profile.dynamic_risk_mode != "h1" or profile.enable_wick_sleeve):
        raise ValueError("The candidate policy requires a CTA H1 profile")
    if candidate and not math.isfinite(state["equity_usdt"]):
        raise ValueError("Non-finite PAPER equity")
    fee_rt = profile.fee_rt
    slip_one_way = profile.slip_one_way

    # Phase 0: Precompute strictly causal features for each symbol with sufficient history
    frames: dict[str, dict[str, Any]] = {}
    for sym in profile.universe:
        ds = symbol_datasets.get(sym)
        if not ds:
            continue
        perp = ds.get("perp", [])
        spot = ds.get("spot", [])
        funding = ds.get("funding", [])
        if target_close_ms is not None:
            t_cap = int(target_close_ms)
            perp = [c for c in perp if int(c.close_time_ms) <= t_cap]
            funding_cap = t_cap + 1 + FUNDING_DEVIATION_MS if candidate else t_cap
            funding = [f for f in funding if int(f.funding_time_ms) <= funding_cap]
        if candidate:
            observed_ms = int(now_utc.timestamp() * 1000)
            funding = [f for f in funding if f.funding_time_ms <= observed_ms]
        if len(perp) < 161:
            continue

        idx = len(perp) - 1
        b = perp[idx]
        prev_seen_ms = _effective_prev_seen_ms(state, sym)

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
        spot_map = ds.get("spot_map") or {c.open_time_ms: c for c in spot}
        sbs_d = [spot_map[perp[k].open_time_ms] for k in range(idx - 2, idx + 1) if perp[k].open_time_ms in spot_map]
        sv_d = sum(x.volume for x in sbs_d)
        si_d = (sum(x.cvd_delta for x in sbs_d) / sv_d) if sv_d > 0 else 0.0
        sbs_2 = [spot_map[perp[k].open_time_ms] for k in range(idx - 1, idx + 1) if perp[k].open_time_ms in spot_map]
        sv_2 = sum(x.volume for x in sbs_2)
        si_2 = (sum(x.cvd_delta for x in sbs_2) / sv_2) if sv_2 > 0 else 0.0
        atr = b.close * (compute_causal_atr_pct(perp, idx, 14) / 100.0)

        frames[sym] = {
            "perp": perp,
            "funding": funding,
            "idx": idx,
            "bar": b,
            "prev_seen_ms": prev_seen_ms,
            "ema50_d": ema50_d,
            "ema150_d": ema150_d,
            "stoch_k_now": stoch_k_now,
            "stoch_k_prev": stoch_k_prev,
            "recent_os": recent_os,
            "recent_ob": recent_ob,
            "hi_d": hi_d,
            "lo_d": lo_d,
            "vol_ratio_d": vol_ratio_d,
            "vah_d": vah_d,
            "val_d": val_d,
            "si_d": si_d,
            "si_2": si_2,
            "atr": atr,
            "pinned_long": stoch_k_now >= 95.0 and stoch_k_prev >= 95.0,
            "pinned_short": stoch_k_now <= 5.0 and stoch_k_prev <= 5.0,
        }

    cycle_eval_ms = (
        max(f["bar"].close_time_ms for f in frames.values())
        if frames
        else int(now_utc.timestamp() * 1000)
    )
    is_h1 = profile.dynamic_risk_mode == "h1"
    if is_h1:
        h1_cfg = profile.h1_config or DEFAULT_H1_CONFIG
        state.setdefault("peak_mtm_equity", float(state["equity_usdt"]))
        state.setdefault("mtm_dd_pct", 0.0)
        state.setdefault("h1_tier", H1_TIER_NORMAL)
        state.setdefault("active_risk_pct", float(profile.risk_pct))
        _, _, pre_cb_limit = compute_h1_derived_limits(float(state["active_risk_pct"]), h1_cfg)
        cb.daily_dd_limit_pct = pre_cb_limit

    # Anchor daily CB starting equity before any exits settle in Phase 1
    cb_locked, cb_reason = cb.is_locked(cycle_eval_ms, state["equity_usdt"])

    # Phase 1: Settle ALL open positions / exits across ALL symbols BEFORE scanning any entries
    universe_rank = {sym: i for i, sym in enumerate(profile.universe)}
    ordered_pos_keys = sorted(
        state["open_positions"].keys(),
        key=lambda pk: (
            int(state["open_positions"][pk].get("opened_at_ms", 0)),
            universe_rank.get(str(state["open_positions"][pk].get("symbol", "")), len(universe_rank)),
            0 if state["open_positions"][pk].get("sleeve", "CTA") == "CTA" else 1,
            pk,
        ),
    )

    funding_blocked = candidate and (
        funding_degraded or (not historical_funding and candidate_funding_blocked(state, frames))
    )
    bar_flags: dict[str, Any] = {"ambiguous_count": 0, "by_symbol": {}}
    for pkey in ordered_pos_keys:
        if pkey not in state["open_positions"]:
            continue
        pos = state["open_positions"][pkey]
        sym = pos["symbol"]
        fr = frames.get(sym)
        if fr is None:
            continue
        b = fr["bar"]
        if b.close_time_ms > max(fr["prev_seen_ms"], int(pos.get("opened_at_ms", 0) or 0)):
            if candidate:
                equity_before = state["equity_usdt"]
                closed = manage_candidate_position(
                    state, pkey, fr["perp"], fr["idx"], fr["funding"], fr["prev_seen_ms"],
                    account_key=cb.account_key, fee_rt=fee_rt, slip=slip_one_way,
                    pyramid_fills=pyramid_fills, bar_flags=bar_flags,
                    historical_funding=historical_funding, funding_blocked=funding_blocked,
                )
                if closed is not None:
                    cb.record_trade_result(b.close_time_ms, equity_before, closed["net_pnl"])
                    reporter.enqueue_trade(closed, account_key=cb.account_key)
                    state.setdefault("closed_trades", []).append(closed)
                    closed_now.append(closed)
            else:
                _manage_position_on_bar(
                    pkey,
                    pos,
                    fr["perp"],
                    fr["idx"],
                    fr["funding"],
                    fr["prev_seen_ms"],
                    state,
                    cb,
                    reporter,
                    closed_now,
                    fee_rt=fee_rt,
                    slip_one_way=slip_one_way,
                    strategy_version=strategy_version,
                    account_key=cb.account_key,
                    pyramid_fills=pyramid_fills,
                    bar_flags_out=bar_flags,
                )
            cb_locked, cb_reason = cb.is_locked(b.close_time_ms, state["equity_usdt"])

    # Phase 1.5: Evaluate causal H1 MTM state after all exits settle and BEFORE scanning entries
    if is_h1:
        h1_pre = _apply_h1_update(state, profile, frames, cb, live_tickers=live_tickers, candidate=candidate)
        entry_risk_pct = h1_pre.active_risk_pct
        entry_max_heat_pct: float | None = h1_pre.max_same_dir_heat_pct
    else:
        entry_risk_pct = profile.risk_pct
        entry_max_heat_pct = profile.max_same_dir_heat_pct

    # Phase 2A: Scan Sleeve A (CTA) across universe AFTER all exits are settled
    if candidate and (funding_blocked or candidate_risk_blocked(state)):
        allow_entries = False
        entries_blocked_reason = "DEGRADED_FUNDING" if funding_blocked else "INSUFFICIENT_EXECUTION_STATE"
    entry_rejections = {
        sym: entries_blocked_reason for sym, fr in frames.items()
        if not allow_entries and fr["bar"].close_time_ms > fr["prev_seen_ms"]
        and sym not in state["open_positions"]
    }
    for sym in (profile.universe if allow_entries else ()):
        fr = frames.get(sym)
        if fr is None:
            continue
        b = fr["bar"]
        bar_age_sec = (now_utc.timestamp() * 1000.0 - float(b.close_time_ms)) / 1000.0
        bar_stale = max_entry_bar_age_sec is not None and bar_age_sec > float(max_entry_bar_age_sec)
        cb_locked, cb_reason = cb.is_locked(b.close_time_ms, state["equity_usdt"])
        if b.close_time_ms <= fr["prev_seen_ms"] or sym in state["open_positions"]:
            continue
        first_gate = next((gate for gate, blocked in (
            ("CB_LOCKED", cb_locked), ("MACRO_HALT", macro["regime"] == "HALT"),
            ("INVALID_ATR", fr["atr"] <= 0), ("STALE_BAR", bar_stale),
        ) if blocked), None)
        if first_gate is not None:
            entry_rejections[sym] = first_gate
            continue

        is_priority = sym in profile.priority_majors
        is_sat = sym in profile.satellite_symbols
        bar_wk_key = _iso_week_key(b.close_time_ms)
        open_core = sum(
            1
            for p in state["open_positions"].values()
            if p.get("sleeve", "CTA") == "CTA" and p["symbol"] in profile.core_symbols
        )
        open_sat = sum(
            1
            for p in state["open_positions"].values()
            if p.get("sleeve", "CTA") == "CTA" and p["symbol"] in profile.satellite_symbols
        )
        wk_used = int(state["week_counts"].get(bar_wk_key, 0))

        core_cap = profile.max_concurrent + profile.priority_burst_slots if is_priority else profile.max_concurrent
        slot_ok = (
            (open_sat < profile.max_sat_slots)
            if is_sat
            else ((open_core < core_cap) and (is_priority or wk_used < profile.max_per_week))
        )
        d = (
            "LONG"
            if (b.close > fr["hi_d"] and b.close > b.open)
            else ("SHORT" if (b.close < fr["lo_d"] and b.close < b.open) else None)
        )
        if not (slot_ok and d):
            entry_rejections[sym] = "SLOT_OR_WEEKLY_LIMIT" if not slot_ok else "NO_BREAKOUT"
            continue

        is_long = d == "LONG"
        macro_ok = (is_long and fr["ema50_d"] > fr["ema150_d"]) or ((not is_long) and fr["ema50_d"] < fr["ema150_d"])
        vol_ok = fr["vol_ratio_d"] >= 1.05
        spot_ok = (fr["si_d"] > 0.0) if is_long else (fr["si_d"] < 0.0)
        vp_ok = (b.close > fr["vah_d"]) if is_long else (b.close < fr["val_d"])
        not_pinned = not ((is_long and fr["pinned_long"]) or ((not is_long) and fr["pinned_short"]))
        first_gate = next((gate for gate, passed in (
            ("EMA_TREND", macro_ok), ("LOW_VOLUME", vol_ok), ("SPOT_CVD", spot_ok),
            ("VOLUME_PROFILE", vp_ok), ("STOCH_PINNED", not_pinned),
        ) if not passed), None)
        if first_gate is not None:
            entry_rejections[sym] = first_gate
            continue

        _, fr_z = _funding_zscore(fr["funding"], b.close_time_ms)
        with_crowd = (is_long and fr_z >= 1.5) or ((not is_long) and fr_z <= -1.5)
        rmult = (0.5 if is_sat else 1.0) * (0.5 if with_crowd else 1.0) * float(macro["size_multiplier"])
        if rmult <= 0:
            entry_rejections[sym] = "ZERO_SIZE_MULTIPLIER"
            continue

        entry = b.close * (1.0 + slip_one_way if is_long else 1.0 - slip_one_way)
        sl_dist = max(b.close * 0.015, fr["atr"] * 3.0)
        risk_usdt = state["equity_usdt"] * (entry_risk_pct / 100.0) * rmult

        if entry_max_heat_pct is not None and state["equity_usdt"] > 0:
            cur_dir_heat = (
                sum(p["risk_usdt"] for p in state["open_positions"].values() if p["direction"] == d)
                / state["equity_usdt"]
            ) * 100.0
            cand_heat = (risk_usdt / state["equity_usdt"]) * 100.0
            if (cur_dir_heat + cand_heat) > entry_max_heat_pct + 1e-9:
                entry_rejections[sym] = "DIRECTIONAL_HEAT_LIMIT"
                continue

        sl_pct = (sl_dist / entry) * 100.0
        leverage, est_liq_pct = compute_smart_isolated_leverage(sl_pct, min_leverage=5.0, max_leverage=20.0)
        est_liq_price = entry * (1.0 - est_liq_pct / 100.0) if is_long else entry * (1.0 + est_liq_pct / 100.0)

        full_qty = min(
            risk_usdt / (sl_dist + entry * (fee_rt + 2.0 * slip_one_way)),
            (state["equity_usdt"] * leverage) / entry,
        )
        q1 = full_qty * 0.50
        notional_1 = q1 * entry
        margin_1 = round(notional_1 / leverage, 2)
        p2 = entry + 0.80 * sl_dist if is_long else entry - 0.80 * sl_dist
        p3 = entry + 1.60 * sl_dist if is_long else entry - 1.60 * sl_dist
        init_stop = entry - sl_dist if is_long else entry + sl_dist

        pos_obj = {
            "sleeve": "CTA",
            "strategy_version": strategy_version,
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
            "initial_stop": init_stop,
            "entry": entry,
            "qty": q1,
            "notional": notional_1,
            "risk_usdt": risk_usdt,
            "trail_stop": init_stop,
            "extreme": entry,
            "funding_pnl": 0.0,
            "legs_filled": 1,
            "pending_legs": [
                {"px": p2, "qty": full_qty * 0.30, "filled": False},
                {"px": p3, "qty": full_qty * 0.20, "filled": False},
            ],
        }
        if candidate and not candidate_open_position(state, pos_obj, fee_rt):
            entry_rejections[sym] = "ISOLATED_RISK_LIMIT"
            continue
        state["open_positions"][sym] = pos_obj
        state["week_counts"][bar_wk_key] = wk_used + 1
        entry_dirs_by_sym[sym] = d
        qt_entry = compute_quote_drift_telemetry(b.close, book_tickers.get(sym), direction=d)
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
                **qt_entry,
            }
        )

    # Phase 2B: Scan Independent Sleeve B (WICK) if enabled in active profile
    if allow_entries and profile.enable_wick_sleeve:
        for sym in profile.universe:
            fr = frames.get(sym)
            if fr is None:
                continue
            b = fr["bar"]
            bar_age_sec = (now_utc.timestamp() * 1000.0 - float(b.close_time_ms)) / 1000.0
            bar_stale = max_entry_bar_age_sec is not None and bar_age_sec > float(max_entry_bar_age_sec)
            cb_locked, cb_reason = cb.is_locked(b.close_time_ms, state["equity_usdt"])
            w_key = f"{sym}:WICK"
            open_wick = sum(1 for p in state["open_positions"].values() if p.get("sleeve") == "WICK")
            rng = b.high - b.low
            atr = fr["atr"]
            if (
                b.close_time_ms <= fr["prev_seen_ms"]
                or w_key in state["open_positions"]
                or open_wick >= profile.max_wick_slots
                or cb_locked
                or macro["regime"] == "HALT"
                or atr <= 0
                or rng < 0.9 * atr
                or bar_stale
            ):
                continue

            lw_ratio = ((min(b.open, b.close) - b.low) / rng) if rng > 0 else 0.0
            uw_ratio = ((b.high - max(b.open, b.close)) / rng) if rng > 0 else 0.0
            close_pos = ((b.close - b.low) / rng) if rng > 0 else 0.5
            w_dir = None
            raw_sl = b.close
            if (
                fr["ema50_d"] > fr["ema150_d"]
                and lw_ratio >= 0.50
                and close_pos >= 0.65
                and fr["recent_os"]
                and fr["si_2"] > 0.0
            ):
                w_dir = "LONG"
                raw_sl = min(b.low - 0.25 * atr, b.close - 1.5 * atr)
            elif (
                fr["ema50_d"] < fr["ema150_d"]
                and uw_ratio >= 0.50
                and close_pos <= 0.35
                and fr["recent_ob"]
                and fr["si_2"] < 0.0
            ):
                w_dir = "SHORT"
                raw_sl = max(b.high + 0.25 * atr, b.close + 1.5 * atr)

            if w_dir is None:
                continue

            is_long = w_dir == "LONG"
            is_sat = sym in profile.satellite_symbols
            _, fr_z = _funding_zscore(fr["funding"], b.close_time_ms)
            with_crowd = (is_long and fr_z >= 1.5) or ((not is_long) and fr_z <= -1.5)
            rmult = (0.5 if is_sat else 1.0) * (0.5 if with_crowd else 1.0) * float(macro["size_multiplier"])
            if rmult <= 0:
                continue

            entry = b.close * (1.0 + slip_one_way if is_long else 1.0 - slip_one_way)
            sl_dist = max(abs(entry - raw_sl), b.close * 0.015, atr * 1.0)
            risk_usdt = state["equity_usdt"] * (profile.wick_risk_pct / 100.0) * rmult

            if entry_max_heat_pct is not None and state["equity_usdt"] > 0:
                cur_dir_heat = (
                    sum(p["risk_usdt"] for p in state["open_positions"].values() if p["direction"] == w_dir)
                    / state["equity_usdt"]
                ) * 100.0
                cand_heat = (risk_usdt / state["equity_usdt"]) * 100.0
                if (cur_dir_heat + cand_heat) > entry_max_heat_pct + 1e-9:
                    continue

            sl_pct = (sl_dist / entry) * 100.0
            leverage, est_liq_pct = compute_smart_isolated_leverage(sl_pct, min_leverage=5.0, max_leverage=20.0)
            est_liq_price = entry * (1.0 - est_liq_pct / 100.0) if is_long else entry * (1.0 + est_liq_pct / 100.0)

            qty = min(
                risk_usdt / (sl_dist + entry * (fee_rt + 2.0 * slip_one_way)),
                (state["equity_usdt"] * leverage) / entry,
            )
            notional = qty * entry
            margin = round(notional / leverage, 2)
            init_stop = entry - sl_dist if is_long else entry + sl_dist

            w_obj = {
                "sleeve": "WICK",
                "strategy_version": strategy_version,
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
                "initial_stop": init_stop,
                "entry": entry,
                "qty": qty,
                "notional": notional,
                "risk_usdt": risk_usdt,
                "trail_stop": init_stop,
                "extreme": entry,
                "funding_pnl": 0.0,
                "legs_filled": 1,
                "pending_legs": [],
            }
            state["open_positions"][w_key] = w_obj
            entry_dirs_by_sym.setdefault(sym, w_dir)
            qt_entry = compute_quote_drift_telemetry(b.close, book_tickers.get(sym), direction=w_dir)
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
                    **qt_entry,
                }
            )

    # Phase 3: Update bar watermarks, post-entry H1 MTM state, live diagnostics, and quote drift telemetry
    if is_h1:
        h1_post = _apply_h1_update(state, profile, frames, cb, live_tickers=live_tickers, candidate=candidate)
        out_peak_mtm = h1_post.peak_mtm_equity
        out_mtm_dd = h1_post.mtm_dd_pct if candidate else round(h1_post.mtm_dd_pct, 4)
        out_h1_tier = h1_post.h1_tier
        out_active_risk = h1_post.active_risk_pct
        out_max_heat: float | None = h1_post.max_same_dir_heat_pct
        out_daily_cb = h1_post.daily_dd_limit_pct
        out_mtm_equity = h1_post.mtm_equity if candidate else round(h1_post.mtm_equity, 2)
    else:
        out_peak_mtm = float(state.get("peak_mtm_equity", state["equity_usdt"]))
        out_mtm_dd = float(state.get("mtm_dd_pct", 0.0))
        out_h1_tier = str(state.get("h1_tier", H1_TIER_NORMAL))
        out_active_risk = float(profile.risk_pct)
        out_max_heat = profile.max_same_dir_heat_pct
        out_daily_cb = profile.daily_dd_limit_pct
        non_h1_marks = {sym: float(fr["bar"].close) for sym, fr in frames.items()}
        non_h1_tickers = live_tickers or {}
        non_h1_missing = False
        for pos in state.get("open_positions", {}).values():
            s = str(pos["symbol"])
            if s in non_h1_marks:
                continue
            fallback_px = float((non_h1_tickers.get(s) or {}).get("last_price") or 0.0)
            if fallback_px > 0.0:
                non_h1_marks[s] = fallback_px
            else:
                non_h1_missing = True
                break
        out_mtm_equity = (
            float(state["equity_usdt"])
            if non_h1_missing
            else round(
                compute_mtm_equity(
                    float(state["equity_usdt"]),
                    state.get("open_positions", {}),
                    non_h1_marks,
                    profile.fee_rt,
                ),
                2,
            )
        )

    cb_locked, cb_reason = cb.is_locked(cycle_eval_ms, state["equity_usdt"])
    for sym in profile.universe:
        fr = frames.get(sym)
        if fr is None:
            continue
        b = fr["bar"]
        prev_wm = int(state.setdefault("last_bar_ms_by_symbol", {}).get(sym, 0) or 0)
        state["last_bar_ms_by_symbol"][sym] = max(prev_wm, int(b.close_time_ms))

        hi_d = fr["hi_d"]
        lo_d = fr["lo_d"]
        vah_d = fr["vah_d"]
        val_d = fr["val_d"]
        si_d = fr["si_d"]
        vol_ratio_d = fr["vol_ratio_d"]
        stoch_k_now = fr["stoch_k_now"]
        stoch_pinned = (fr["ema50_d"] > fr["ema150_d"] and fr["pinned_long"]) or (
            fr["ema50_d"] <= fr["ema150_d"] and fr["pinned_short"]
        )
        macro_bias_d = "BULL" if fr["ema50_d"] > fr["ema150_d"] else "BEAR"
        va_pos_d = "ABOVE_VAH" if b.close > vah_d else ("BELOW_VAL" if b.close < val_d else "INSIDE_VA")
        dist_hi_pct = ((hi_d - b.close) / b.close) * 100.0 if b.close > 0 else 0.0
        dist_lo_pct = ((b.close - lo_d) / b.close) * 100.0 if b.close > 0 else 0.0

        w_key = f"{sym}:WICK"
        active_pos = state["open_positions"].get(sym) or state["open_positions"].get(w_key)
        bar_age_sec = (now_utc.timestamp() * 1000.0 - float(b.close_time_ms)) / 1000.0
        bar_stale = max_entry_bar_age_sec is not None and bar_age_sec > float(max_entry_bar_age_sec)
        if active_pos:
            block_msg = f"OPEN {active_pos.get('sleeve', 'CTA')} {active_pos['direction']}"
        elif macro["regime"] == "HALT":
            block_msg = "MACRO HALT"
        elif cb_locked:
            block_msg = "KILL-SWITCH LOCKED"
        elif bar_stale:
            block_msg = f"STALE_BAR_MISSED_CLOSE ({int(bar_age_sec // 60)}m old)"
        elif not allow_entries:
            block_msg = entries_blocked_reason
        elif stoch_pinned:
            block_msg = f"StochRSI pinned ({stoch_k_now:.0f})"
        elif macro_bias_d == "BULL" and b.close <= hi_d:
            block_msg = f"Need +{dist_hi_pct:.2f}% to 4d High"
        elif macro_bias_d == "BEAR" and b.close >= lo_d:
            block_msg = f"Need -{dist_lo_pct:.2f}% to 4d Low"
        elif vol_ratio_d < 1.05:
            block_msg = f"Low vol ({vol_ratio_d:.2f}x < 1.05x)"
        elif (macro_bias_d == "BULL" and va_pos_d != "ABOVE_VAH") or (
            macro_bias_d == "BEAR" and va_pos_d != "BELOW_VAL"
        ):
            block_msg = f"VP gate ({va_pos_d})"
        elif (macro_bias_d == "BULL" and si_d <= 0) or (macro_bias_d == "BEAR" and si_d >= 0):
            block_msg = f"Spot CVD opposed ({si_d:+.2f})"
        else:
            block_msg = "READY / TRIGGERED"

        if not profile.enable_wick_sleeve:
            wick_status = "DISABLED (CTA-ONLY)"
        elif w_key in state["open_positions"]:
            wick_status = f"OPEN WICK {state['open_positions'][w_key]['direction']}"
        elif macro_bias_d == "BULL":
            wick_status = "FLUSH ARMED (<=25)" if fr["recent_os"] else f"Await Stoch<=25 ({stoch_k_now:.0f})"
        else:
            wick_status = "SPIKE ARMED (>=75)" if fr["recent_ob"] else f"Await Stoch>=75 ({stoch_k_now:.0f})"

        ticker = live_tickers.get(sym, {})
        live_px = float(ticker.get("last_price", b.close))
        change_24h = float(ticker.get("price_change_pct_24h", 0.0))
        live_dist_hi_pct = ((hi_d - live_px) / live_px) * 100.0 if live_px > 0 else 0.0
        live_dist_lo_pct = ((live_px - lo_d) / live_px) * 100.0 if live_px > 0 else 0.0
        live_va_pos = "ABOVE_VAH" if live_px > vah_d else ("BELOW_VAL" if live_px < val_d else "INSIDE_VA")
        live_breaking = (macro_bias_d == "BULL" and live_px > hi_d) or (
            macro_bias_d == "BEAR" and live_px < lo_d
        )

        unrealized_pnl = None
        if active_pos:
            upnl = (
                (live_px - active_pos["entry"]) * active_pos["qty"]
                if active_pos["direction"] == "LONG"
                else (active_pos["entry"] - live_px) * active_pos["qty"]
            )
            unrealized_pnl = round(upnl, 2)
            live_status = (
                f"OPEN {active_pos.get('sleeve', 'CTA')} {active_pos['direction']} "
                f"({'+' if upnl >= 0 else ''}${upnl:.2f})"
            )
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

        t_dir = entry_dirs_by_sym.get(sym) or ("LONG" if macro_bias_d == "BULL" else "SHORT")
        event_type = "ENTRY" if sym in entry_dirs_by_sym else "SCAN"
        qt = compute_quote_drift_telemetry(b.close, book_tickers.get(sym), direction=t_dir)
        qt_record = {
            "scanned_at_utc": now_utc.isoformat(),
            "symbol": sym,
            "bar_close_ms": b.close_time_ms,
            "event_type": event_type,
            "direction": t_dir,
            "strategy_version": strategy_version,
            **qt,
        }
        telemetry_rows.append(qt_record)

        sym_flags = bar_flags["by_symbol"].get(sym, {})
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
            "quote_telemetry": qt,
            "ambiguous_same_bar_add_stop": bool(sym_flags.get("ambiguous_same_bar_add_stop", False)),
            "gap_through_stop": bool(sym_flags.get("gap_through_stop", False)),
            "open_vs_stop_delta_bps": sym_flags.get("open_vs_stop_delta_bps"),
        }

    if candidate:
        for sym, diag in diagnostics.items():
            flags = bar_flags["by_symbol"].get(sym, {})
            evidence = flags.get("execution_evidence", {})
            pos = state["open_positions"].get(sym)
            if pos is not None:
                evidence = evidence | {"exposure": pos.get("exposure")}
            if evidence:
                diag["execution_evidence"] = evidence

    return {
        "new_entries": new_entries,
        "closed_now": closed_now,
        "pyramid_fills": pyramid_fills,
        "diagnostics": diagnostics,
        "telemetry_rows": telemetry_rows,
        "cb_locked": cb_locked,
        "cb_reason": cb_reason,
        "peak_mtm_equity": out_peak_mtm,
        "mtm_equity_usdt": out_mtm_equity,
        "mtm_dd_pct": out_mtm_dd,
        "h1_tier": out_h1_tier,
        "active_risk_pct": out_active_risk,
        "max_same_dir_heat_pct": out_max_heat,
        "daily_dd_limit_pct": out_daily_cb,
        "cycle_eval_ms": cycle_eval_ms,
        "ambiguous_count": int(bar_flags["ambiguous_count"]),
        "funding_blocked": funding_blocked,
        "entry_rejections": entry_rejections,
    }


def _latest_closed_bar_ms(
    symbol_datasets: dict[str, dict[str, Any]],
    universe: Sequence[str],
) -> int | None:
    """Return max close_time_ms across symbols with >=161 warmup bars, else None."""
    best: int | None = None
    for sym in universe:
        ds = symbol_datasets.get(sym)
        if not ds:
            continue
        perp = ds.get("perp") or []
        if len(perp) < 161:
            continue
        c_ms = int(perp[-1].close_time_ms)
        if best is None or c_ms > best:
            best = c_ms
    return best


def _synchronized_settled_bar_ms(
    symbol_datasets: dict[str, dict[str, Any]],
    universe: Sequence[str],
) -> int | None:
    """
    Return the shared `close_time_ms` ONLY when every symbol in `universe` has
    >=161 warmup bars closing on the exact same bar timestamp. Otherwise return None
    so partial fetches or candle-close staggers never lock full-bar settlement early.
    """
    syms = list(dict.fromkeys(str(s) for s in universe))
    if not syms:
        return None
    close_times: list[int] = []
    for sym in syms:
        ds = symbol_datasets.get(sym)
        if not ds:
            return None
        perp = ds.get("perp") or []
        if len(perp) < 161:
            return None
        close_times.append(int(perp[-1].close_time_ms))
    first = close_times[0]
    if any(ct != first for ct in close_times):
        return None
    return first


def _record_noop_cycle(
    db: StateDB,
    *,
    account_key: str,
    now_iso: str,
    bar_close_ms: int,
    closed_bar_digest: str,
    strategy_version: str,
    git_sha: str,
    working_tree_status: str,
    allow_dirty: bool,
    config_hash: str,
    code_hash: str,
    state: dict[str, Any],
    macro_regime: str,
    cb_locked: bool,
    errors: list[str],
) -> None:
    db.record_paper_cycle(
        {
            "account_key": account_key,
            "scanned_at_utc": now_iso,
            "bar_close_ms": bar_close_ms,
            "status": "NOOP",
            "closed_bar_digest": closed_bar_digest,
            "strategy_version": strategy_version,
            "git_sha": git_sha,
            "working_tree_status": working_tree_status,
            "allow_dirty": allow_dirty,
            "config_hash": config_hash,
            "code_hash": code_hash,
            "equity_usdt": state["equity_usdt"],
            "macro_regime": macro_regime,
            "cb_locked": cb_locked,
            "open_positions_count": len(state["open_positions"]),
            "new_entries_count": 0,
            "closed_count": 0,
            "errors": errors,
        },
        account_key=account_key,
    )


def _emit_cycle_tier1_events(
    db: StateDB,
    *,
    account_key: str,
    strategy_version: str,
    bar_close_ms: int | None,
    closed_bar_digest: str | None,
    state: dict[str, Any],
    cycle_res: dict[str, Any],
    prev_h1_tier: str,
    prev_cb_locked: bool,
    macro_regime: str,
    now_utc: datetime,
    prev_soak_status: str = "PASS",
    event_bar_ms: int | None = None,
    catchup_replayed: bool = False,
    catchup_from_ms: int | None = None,
    catchup_to_ms: int | None = None,
    catchup_processed_syms: Sequence[str] = (),
    catchup_degraded: bool = False,
) -> None:
    """Emit minimal Tier-1 paper_events inside the active cycle transaction."""
    events: list[PaperEvent] = []
    anchor_ms = bar_close_ms if bar_close_ms is not None else event_bar_ms
    occ_bar = (
        datetime.fromtimestamp(int(anchor_ms) / 1000.0, tz=timezone.utc)
        if anchor_ms is not None
        else datetime(now_utc.year, now_utc.month, now_utc.day, tzinfo=timezone.utc)
    )

    for entry_rec in cycle_res.get("new_entries", []):
        sym = str(entry_rec["symbol"])
        sleeve = str(entry_rec.get("sleeve", "CTA"))
        pos_key = f"{sym}:WICK" if sleeve == "WICK" else sym
        pos = state.get("open_positions", {}).get(pos_key)
        if pos is None:
            continue
        opened_ms = int(pos["opened_at_ms"])
        events.append(
            PaperEvent(
                event_type="paper.position.opened.v1",
                aggregate_type="paper_position",
                aggregate_id=f"{account_key}:{pos_key}:{opened_ms}",
                occurred_at_utc=datetime.fromtimestamp(opened_ms / 1000.0, tz=timezone.utc),
                source="engine.paper_loop",
                actor="system",
                idempotency_key=f"open:{account_key}:{pos_key}:{opened_ms}",
                payload={
                    "account_key": account_key,
                    "pos_key": pos_key,
                    "symbol": sym,
                    "sleeve": sleeve,
                    "direction": str(pos["direction"]),
                    "entry": float(pos["entry"]),
                    "qty": float(pos["qty"]),
                    "trail_stop": float(pos["trail_stop"]),
                    "risk_usdt": float(pos["risk_usdt"]),
                    "opened_at_ms": opened_ms,
                },
            )
        )

    for fill_rec in cycle_res.get("pyramid_fills", []):
        pos_key = str(fill_rec["pos_key"])
        opened_ms = int(fill_rec["opened_at_ms"])
        leg_num = int(fill_rec["leg_num"])
        events.append(
            PaperEvent(
                event_type="paper.position.pyramid_filled.v1",
                aggregate_type="paper_position",
                aggregate_id=f"{account_key}:{pos_key}:{opened_ms}",
                occurred_at_utc=occ_bar,
                source="engine.paper_loop",
                actor="system",
                idempotency_key=f"leg:{account_key}:{pos_key}:{opened_ms}:{leg_num}",
                payload={
                    "account_key": account_key,
                    "pos_key": pos_key,
                    "symbol": str(fill_rec["symbol"]),
                    "leg_num": leg_num,
                    "fill_px": float(fill_rec["fill_px"]),
                    "new_qty": float(fill_rec["new_qty"]),
                    "legs_filled": int(fill_rec["legs_filled"]),
                },
            )
        )

    for tr in cycle_res.get("closed_now", []):
        trade_id = str(tr["trade_id"])
        closed_ms = int(tr["closed_at_ms"])
        sleeve = str(tr.get("sleeve", "CTA"))
        sym = str(tr["symbol"])
        pos_key = f"{sym}:WICK" if sleeve == "WICK" else sym
        opened_ms = int(tr["opened_at_ms"])
        events.append(
            PaperEvent(
                event_type="paper.position.closed.v1",
                aggregate_type="paper_position",
                aggregate_id=f"{account_key}:{pos_key}:{opened_ms}",
                occurred_at_utc=datetime.fromtimestamp(closed_ms / 1000.0, tz=timezone.utc),
                source="engine.paper_loop",
                actor="system",
                idempotency_key=f"close:{account_key}:{trade_id}",
                payload={
                    "account_key": account_key,
                    "trade_id": trade_id,
                    "symbol": sym,
                    "direction": str(tr["direction"]),
                    "exit_reason": str(tr.get("exit_reason", "TRAIL_STOP")),
                    "net_pnl": float(tr["net_pnl"]),
                    "net_r": float(tr["net_r"]),
                    "equity_after": float(tr["equity_after"]),
                    "closed_at_ms": closed_ms,
                },
            )
        )

    bar_or_day = str(anchor_ms if anchor_ms is not None else occ_bar.strftime("%Y-%m-%d"))
    cur_cb_locked = bool(cycle_res.get("cb_locked"))
    cur_risk = float(cycle_res.get("active_risk_pct", state.get("active_risk_pct", 1.0)))
    if cur_cb_locked and not prev_cb_locked:
        cb_reason = str(cycle_res.get("cb_reason") or "CIRCUIT_BREAKER_LOCKED")
        events.append(
            PaperEvent(
                event_type="paper.risk.guard_triggered.v1",
                aggregate_type="risk_state",
                aggregate_id=f"{account_key}:{occ_bar.strftime('%Y-%m-%d')}",
                occurred_at_utc=occ_bar,
                source="engine.paper_loop",
                actor="system",
                idempotency_key=f"guard:{account_key}:CB_TRIPPED:{bar_or_day}",
                payload={
                    "account_key": account_key,
                    "guard_type": "CB_TRIPPED",
                    "reason": cb_reason[:200],
                    "active_risk_pct": cur_risk,
                },
            )
        )

    cur_h1_tier = str(cycle_res.get("h1_tier", prev_h1_tier))
    if cur_h1_tier != prev_h1_tier:
        events.append(
            PaperEvent(
                event_type="paper.risk.guard_triggered.v1",
                aggregate_type="risk_state",
                aggregate_id=f"{account_key}:h1",
                occurred_at_utc=occ_bar,
                source="engine.paper_loop",
                actor="system",
                idempotency_key=f"guard:{account_key}:H1_TIER_CHANGED:{bar_or_day}:{cur_h1_tier}",
                payload={
                    "account_key": account_key,
                    "guard_type": "H1_TIER_CHANGED",
                    "reason": f"{prev_h1_tier}->{cur_h1_tier}",
                    "active_risk_pct": cur_risk,
                },
            )
        )

    cur_soak_status = str(cycle_res.get("soak_status", ""))
    if cur_soak_status == "KILL_TRIGGERED" and str(prev_soak_status) != "KILL_TRIGGERED":
        events.append(
            PaperEvent(
                event_type="paper.risk.guard_triggered.v1",
                aggregate_type="risk_state",
                aggregate_id=f"{account_key}:soak",
                occurred_at_utc=occ_bar,
                source="engine.paper_loop",
                actor="system",
                idempotency_key=f"guard:{account_key}:SOAK_KILL_TRIGGERED:{bar_or_day}",
                payload={
                    "account_key": account_key,
                    "guard_type": "SOAK_KILL_TRIGGERED",
                    "reason": str(cycle_res.get("soak_reason") or "SOAK_KILL")[:200],
                    "active_risk_pct": cur_risk,
                },
            )
        )

    if bar_close_ms is not None and closed_bar_digest is not None:
        events.append(
            PaperEvent(
                event_type="paper.cycle.completed.v1",
                aggregate_type="paper_cycle",
                aggregate_id=f"{account_key}:{int(bar_close_ms)}",
                occurred_at_utc=occ_bar,
                source="engine.paper_loop",
                actor="system",
                idempotency_key=f"cycle:{account_key}:{int(bar_close_ms)}",
                payload={
                    "account_key": account_key,
                    "strategy_version": strategy_version,
                    "bar_close_ms": int(bar_close_ms),
                    "closed_bar_digest": closed_bar_digest,
                    "equity_usdt": float(state["equity_usdt"]),
                    "open_positions_count": len(state.get("open_positions", {})),
                    "new_entries_count": len(cycle_res.get("new_entries", [])),
                    "closed_count": len(cycle_res.get("closed_now", [])),
                    "macro_regime": macro_regime,
                    "cb_locked": cur_cb_locked,
                },
            )
        )

    if catchup_replayed and catchup_from_ms is not None and catchup_to_ms is not None:
        suffix = ""
        if catchup_degraded:
            sym_hash = hashlib.sha1(
                ",".join(sorted(str(s) for s in catchup_processed_syms)).encode("utf-8")
            ).hexdigest()[:10]
            suffix = f":{sym_hash}"
        events.append(
            PaperEvent(
                event_type="paper.bar.catchup_replayed.v1",
                aggregate_type="paper_account",
                aggregate_id=account_key,
                occurred_at_utc=datetime.fromtimestamp(int(catchup_to_ms) / 1000.0, tz=timezone.utc),
                source="engine.paper_loop",
                actor="system",
                idempotency_key=f"catchup:{account_key}:{int(catchup_to_ms)}{suffix}",
                payload={
                    "account_key": account_key,
                    "from_ms": int(catchup_from_ms),
                    "to_ms": int(catchup_to_ms),
                    "bars_replayed": 1,
                    "closes_count": len(cycle_res.get("closed_now", [])),
                    "ambiguous_count": int(cycle_res.get("ambiguous_count", 0)),
                },
            )
        )

    if events:
        db.append_paper_events(events)


def _record_tier2_failure(
    db: StateDB,
    *,
    account_key: str,
    scanned_at_utc: str,
    bar_close_ms: int | None,
    strategy_version: str,
    git_sha: str,
    working_tree_status: str,
    allow_dirty: bool,
    config_hash: str,
    code_hash: str,
    state: dict[str, Any],
    macro_regime: str,
    errors: list[str],
    exc: Exception,
    cb_locked: bool = False,
    cb_reason: str | None = None,
    error_stage: str = "tier1_cycle",
    rollback_confirmed: bool = True,
) -> None:
    """Persist Tier-2 failure audit after Tier-1 rollback, with redacted structured stderr fallback."""
    fatal_msg = f"{account_key}: {exc}"
    try:
        db.record_cycle_failure_audit(
            account_key=account_key,
            scanned_at_utc=scanned_at_utc,
            bar_close_ms=bar_close_ms,
            strategy_version=strategy_version,
            git_sha=git_sha,
            working_tree_status=working_tree_status,
            allow_dirty=allow_dirty,
            config_hash=config_hash,
            code_hash=code_hash,
            equity_usdt=float(state.get("equity_usdt", 0.0)),
            macro_regime=macro_regime,
            cb_locked=cb_locked,
            cb_reason=cb_reason,
            open_positions_count=len(state.get("open_positions", {})),
            errors=errors,
            error_stage=error_stage,
            error_class=type(exc).__name__,
            error_message=fatal_msg,
            rollback_confirmed=rollback_confirmed,
        )
    except Exception as tier2_exc:
        print(
            json.dumps(
                {
                    "event": "tier2_audit_write_failed",
                    "account_key": account_key,
                    "bar_close_ms": bar_close_ms,
                    "tier1_error": _sanitize_error_str(f"{type(exc).__name__}: {exc}"),
                    "tier2_error": _sanitize_error_str(f"{type(tier2_exc).__name__}: {tier2_exc}"),
                }
            ),
            file=sys.stderr,
        )


def _effective_prev_seen_ms(state: dict[str, Any], sym: str) -> int:
    stored = int((state.get("last_bar_ms_by_symbol") or {}).get(sym, 0) or 0)
    if stored > 0:
        return stored
    open_ms = [
        int(p.get("opened_at_ms", 0) or 0)
        for p in (state.get("open_positions") or {}).values()
        if str(p.get("symbol", "")) == sym and int(p.get("opened_at_ms", 0) or 0) > 0
    ]
    return min(open_ms) if open_ms else 0


def _compute_required_lookback_days(
    states_and_universes: list[tuple[dict[str, Any], Sequence[str]]],
    *,
    base_days_warmup: int,
    now_ms: int,
) -> int:
    """
    Auto-expand kline/funding lookback up to MAX_FETCH_DAYS (72) for missed bars.
    Accounts whose raw `now_ms` gap already exceeds MAX_CATCHUP_BARS (180) are excluded
    from expanding shared fetch depth and fail closed post-fetch with exit code 5.
    """
    max_missed = 0
    for state, universe in states_and_universes:
        acct_missed = 0
        acct_exceeds = False
        for sym in universe:
            prev_ms = _effective_prev_seen_ms(state, str(sym))
            if prev_ms <= 0 or now_ms <= prev_ms:
                continue
            est_missed = math.floor((now_ms - prev_ms) / FOUR_HOUR_MS)
            if est_missed > MAX_CATCHUP_BARS:
                acct_exceeds = True
                break
            acct_missed = max(acct_missed, est_missed)
        if not acct_exceeds:
            max_missed = max(max_missed, acct_missed)
    required_bars = 161 + max_missed + 6
    return min(MAX_FETCH_DAYS, max(int(base_days_warmup), math.ceil(required_bars / 6) + 2))


def _snapshot_paper_state(state: dict[str, Any]) -> dict[str, Any]:
    """Snapshot mutable active fields without O(total_trades) deepcopying closed_trades on every bar."""
    snap: dict[str, Any] = {}
    for k, v in state.items():
        if k == "closed_trades" and isinstance(v, list):
            snap[k] = len(v)
        else:
            snap[k] = copy.deepcopy(v)
    return snap


def _restore_paper_state(state: dict[str, Any], snap: dict[str, Any]) -> None:
    prev_closed = list((state.get("closed_trades") or [])[: int(snap.get("closed_trades", 0))])
    state.clear()
    for k, v in snap.items():
        if k == "closed_trades":
            state[k] = prev_closed
        else:
            state[k] = v


def _slice_datasets_at_close_ms(
    datasets: dict[str, dict[str, Any]],
    universe: Sequence[str],
    close_ms: int,
    *,
    candidate: bool = False,
) -> dict[str, dict[str, Any]]:
    cap = int(close_ms)
    funding_cap = cap + 1 + FUNDING_DEVIATION_MS if candidate else cap
    sliced: dict[str, dict[str, Any]] = {}
    for sym in universe:
        ds = datasets.get(sym)
        if not ds:
            continue
        perp = [c for c in (ds.get("perp") or []) if int(c.close_time_ms) <= cap]
        spot = [c for c in (ds.get("spot") or []) if int(c.close_time_ms) <= cap]
        funding = [f for f in (ds.get("funding") or []) if int(f.funding_time_ms) <= funding_cap]
        sliced[sym] = {
            "perp": perp,
            "spot": spot,
            "spot_map": ds.get("spot_map") or {},
            "funding": funding,
        }
    return sliced


def _write_account_derived_snapshots(
    *,
    account_key: str,
    state: dict[str, Any],
    summary: dict[str, Any],
    write_legacy_state_json: bool,
    write_multi_playbook_files: bool,
    is_primary_account: bool,
) -> None:
    if write_multi_playbook_files:
        atomic_write_json(DATA_DIR / f"paper_state_{account_key}.json", state)
        if is_primary_account or account_key == "v3.5-cta-core-h1" or account_key == ACTIVE_PAPER_PROFILE:
            _save_paper_state(state)
            atomic_write_json(CACHE_DIR / "paper_scan_latest.json", summary)
        atomic_write_json(CACHE_DIR / f"paper_scan_{account_key}.json", summary)
    else:
        if write_legacy_state_json:
            _save_paper_state(state)
        scan_latest_path = CACHE_DIR / "paper_scan_latest.json"
        if write_legacy_state_json or not scan_latest_path.exists():
            atomic_write_json(scan_latest_path, summary)
        atomic_write_json(CACHE_DIR / f"paper_scan_{account_key}.json", summary)


def _fetch_shared_market_snapshot(
    *,
    symbols: list[str],
    spot_symbol_map: dict[str, str],
    days_warmup: int,
    now_ms: int,
    include_exchange_filters: bool = True,
) -> dict[str, Any]:
    errors: list[str] = []
    symbol_errors: dict[str, str] = {}
    try:
        live_tickers = fetch_perp_24hr_tickers(symbols)
    except Exception as exc:
        live_tickers = {}
        errors.append(_sanitize_error_str(f"live_tickers: {exc}"))

    try:
        book_tickers = fetch_perp_book_tickers(symbols)
    except Exception as exc:
        book_tickers = {}
        errors.append(_sanitize_error_str(f"book_tickers: {exc}"))

    filter_meta: dict[str, Any] = {}
    if include_exchange_filters:
        try:
            exchange_filters = fetch_exchange_filters(
                symbols,
                cache_path=CACHE_DIR / "exchange_info_filters.json",
                meta_out=filter_meta,
            )
        except Exception as exc:
            exchange_filters = {}
            errors.append(_sanitize_error_str(f"exchange_filters: {exc}"))
    else:
        exchange_filters = {}
        filter_meta["source"] = "not_requested"

    filter_source = str(filter_meta.get("source", "unknown"))
    filter_provenance = {
        "source": filter_source,
        "fetched_at_epoch_sec": filter_meta.get("fetched_at_epoch_sec"),
        "error": filter_meta.get("error"),
    }
    if filter_source in {"stale_cache", "default_fallback"}:
        errors.append(
            _sanitize_error_str(
                f"exchange_filters[{filter_source}]: {filter_meta.get('error') or 'fallback'}"
            )
        )

    fetch_days = min(MAX_FETCH_DAYS, int(days_warmup))
    funding_days = min(MAX_FETCH_DAYS, max(35, fetch_days + 5))
    symbol_datasets: dict[str, dict[str, Any]] = {}
    for sym in symbols:
        try:
            spot_sym = spot_symbol_map.get(sym, sym)
            perp = fetch_klines(sym, "4h", days=fetch_days, market="perp", end_time_ms=now_ms)
            spot = fetch_klines(spot_sym, "4h", days=fetch_days, market="spot", end_time_ms=now_ms)
            symbol_datasets[sym] = {
                "perp": perp,
                "spot": spot,
                "spot_map": {c.open_time_ms: c for c in spot},
                "funding": [],
            }
            symbol_datasets[sym]["funding"] = fetch_funding_history(sym, days=funding_days, end_time_ms=now_ms)
        except Exception as exc:
            err_str = _sanitize_error_str(f"{sym}: {exc}")
            symbol_errors[sym] = err_str
            errors.append(err_str)

    return {
        "live_tickers": live_tickers,
        "book_tickers": book_tickers,
        "exchange_filters": exchange_filters,
        "filter_provenance": filter_provenance,
        "symbol_datasets": symbol_datasets,
        "symbol_errors": symbol_errors,
        "errors": errors,
    }


def _prepare_candidate_cutover(state: dict[str, Any]) -> None:
    """Rebuild estimates from persisted facts and preserve unsettled legacy fees."""
    for pos in state["open_positions"].values():
        if pos.get("execution_policy") == EXECUTION_POLICY:
            continue
        numerical_keys = ("entry", "qty", "notional", "leverage", "margin_allocated_usdt", "trail_stop")
        values = [pos.get(key) for key in numerical_keys]
        trustworthy = all(isinstance(value, (int, float)) and math.isfinite(value) and value > 0
                          for value in values)
        pos["execution_policy"] = EXECUTION_POLICY
        pos.setdefault("leverage", None)
        previous_close = (state.get("last_bar_ms_by_symbol") or {}).get(pos["symbol"])
        if previous_close:
            pos["legacy_funding_through_ms"] = previous_close
        if trustworthy and math.isclose(pos["entry"] * pos["qty"], pos["notional"],
                                        abs_tol=.02, rel_tol=1e-6):
            estimate = isolated_liquidation(pos["symbol"], pos["direction"], pos["entry"], pos["qty"],
                                            pos["margin_allocated_usdt"])
            pos["est_liq_price"] = estimate.price
            pos["est_liq_price_status"] = estimate.status
        else:
            pos["est_liq_price"] = None
            pos["est_liq_price_status"] = "INSUFFICIENT_STATE"
        pos["exposure"] = {
            "est_liq_price": pos["est_liq_price"], "est_liq_price_status": pos["est_liq_price_status"],
            "gross_stop_exposure_usdt": None, "contingent_stop_exposure_usdt": None,
        }


def _candidate_funding_recovery(
    state: dict[str, Any], datasets: dict[str, dict[str, Any]], market_close_ms: int,
) -> dict[str, list[dict[str, Any]]]:
    """Apply newly evidenced funding once without mutating historical trades."""
    unsettled = state.get("unsettled_funding", {})
    resolved: dict[str, list[dict[str, Any]]] = {}
    for key, row in list(unsettled.items()):
        series = datasets.get(row["symbol"], {}).get("funding", ())
        expected_ms = row["funding_time_ms"]
        missing_slot = row["rate"] is None
        latest_ms = expected_ms + (FUNDING_DEVIATION_MS if missing_slot else 0)
        point = next((p for p in series if expected_ms <= p.funding_time_ms <= latest_ms), None)
        if point is None or point.mark_price is None or point.funding_time_ms > market_close_ms + 1 + FUNDING_DEVIATION_MS:
            continue
        if not missing_slot and not math.isclose(point.funding_rate, row["rate"], abs_tol=1e-12, rel_tol=0):
            raise CycleIdempotencyConflictError("Conflicting rate for unsettled funding")
        sign = -1 if row["direction"] == "LONG" else 1
        cash = sign * row["quantity"] * point.mark_price * point.funding_rate
        pos = state["open_positions"].get(row.get("pos_key", row["symbol"]))
        position_identity, opened, _ = key.rsplit(":", 2)
        opened_ms = int(opened)
        if pos is not None and pos["opened_at_ms"] == opened_ms:
            pending_pnl = pos["funding_pnl"] + cash
            if not math.isfinite(pending_pnl):
                raise ValueError("Non-finite recovered funding")
            pos["funding_pnl"] = pending_pnl
            pos["funding_cursor_ms"] = max(pos.get("funding_cursor_ms", 0), point.funding_time_ms)
            cash_delta = 0.0  # Accrued in the open position; credited or debited on close.
        else:
            closed = next((t for t in reversed(state["closed_trades"])
                           if t["symbol"] == row["symbol"] and t["opened_at_ms"] == opened_ms), None)
            if closed is None:
                continue
            cash_delta = cash
            if closed["exit_reason"] == "LIQUIDATION":
                # A late funding debit cannot reopen an already capped liquidation loss.
                adjustments = state["version_identity"].setdefault("liquidation_funding_adjustments", {})
                base = (closed["net_pnl"] - closed["liquidation_shortfall_usdt"]
                        + adjustments.get(closed["trade_id"], 0.0))
                floor = -closed["exposure"]["allocated_margin_usdt"]
                cash_delta = max(floor, base + cash) - max(floor, base)
                adjustments[closed["trade_id"]] = adjustments.get(closed["trade_id"], 0.0) + cash
            recovered_equity = state["equity_usdt"] + cash_delta
            if not math.isfinite(cash) or not math.isfinite(recovered_equity):
                raise ValueError("Non-finite recovered funding")
            state["equity_usdt"] = recovered_equity
        resolved.setdefault(row["symbol"], []).append(row | {
            "cash_flow": cash, "cash_delta_usdt": cash_delta,
            "funding_time_ms": point.funding_time_ms, "rate": point.funding_rate,
            "event_identity": f"{position_identity}:{opened}:{point.funding_time_ms}",
            "mark_price": point.mark_price, "mark_source": "VENUE_MARK",
        })
        del unsettled[key]
    return resolved


def _run_account_catchup_cycle(
    *,
    db: StateDB,
    reporter: SheetsReporter,
    account_key: str,
    strategy_version: str,
    universe: tuple[str, ...],
    is_s2: bool,
    profile: StrategyProfile | None,
    playbook: Any | None,
    state: dict[str, Any],
    cb: CircuitBreaker,
    market_bundle: dict[str, Any],
    macro: dict[str, Any],
    version_identity: dict[str, Any],
    now_utc: datetime,
    now_ms: int,
    allow_dirty: bool,
    tree_info: dict[str, Any],
    git_sha: str,
    code_hash: str,
    config_hash: str,
    max_entry_bar_age_sec: float | None,
    pb_errors: list[str],
    write_legacy_state_json: bool,
    write_multi_playbook_files: bool,
    is_primary_account: bool,
    write_equity_snapshot: bool,
    raise_on_tier1_error: bool,
    flush_outbox: bool,
) -> dict[str, Any]:
    """Shared per-account validation, per-bar BEGIN IMMEDIATE catch-up replay, and fail-closed accounting."""
    candidate_requested = candidate_enabled(version_identity)
    stored_identity = state.get("version_identity", {})
    stored_candidate = candidate_enabled(stored_identity)
    if stored_candidate and not candidate_requested:
        raise ValueError("Persisted candidate policy requires explicit opt-in")
    cutover = version_identity.get("live_paper_cutover_ms")
    if candidate_requested:
        if type(cutover) is not int or cutover <= 0:
            raise ValueError("Candidate PAPER requires an explicit live cutover bar")
        if stored_candidate and stored_identity.get("live_paper_cutover_ms") != cutover:
            raise ValueError("Cannot change the persisted PAPER cutover")
        settled = db.conn.execute(
            "SELECT MAX(bar_close_ms) FROM paper_cycles WHERE account_key = ? AND status = 'COMPLETED'",
            (account_key,),
        ).fetchone()[0]
        if not stored_candidate and settled is not None and cutover <= settled:
            raise ValueError("Candidate PAPER cutover must follow settled legacy bars")
    else:
        state["version_identity"] = version_identity

    def policy_at(ts: int) -> str | None:
        return EXECUTION_POLICY if candidate_requested and ts >= cutover else None

    filter_provenance = market_bundle["filter_provenance"]
    filter_source = str(filter_provenance.get("source", "unknown"))
    symbol_datasets_raw = market_bundle["symbol_datasets"]
    symbol_fetch_errors = market_bundle.get("symbol_errors") or {}

    symbol_degraded = False
    funding_degraded = False
    gap_exceeded_reasons: list[str] = []
    max_raw_perp_close_ms = 0
    validated: dict[str, DatasetValidationResult] = {}
    unseen_ts_set: set[int] = set()

    for sym in universe:
        raw = symbol_datasets_raw.get(sym)
        if not raw:
            symbol_degraded = True
            if sym in symbol_fetch_errors and symbol_fetch_errors[sym] not in pb_errors:
                pb_errors.append(symbol_fetch_errors[sym])
            elif not any(e.startswith(f"{sym}:") for e in pb_errors):
                pb_errors.append(_sanitize_error_str(f"{sym}: missing dataset"))
            continue
        raw_perp = raw.get("perp") or []
        if raw_perp:
            max_raw_perp_close_ms = max(max_raw_perp_close_ms, int(raw_perp[-1].close_time_ms))
        prev_seen_ms = _effective_prev_seen_ms(state, sym)
        res = validate_symbol_dataset(
            sym,
            raw_perp,
            raw.get("spot") or [],
            raw.get("funding") or [],
            prev_seen_ms=prev_seen_ms or None,
            now_ms=now_ms,
            allow_degraded_funding=bool(raw_perp and policy_at(raw_perp[-1].close_time_ms)),
        )
        if res.status == "GAP_EXCEEDS_WARMUP":
            gap_exceeded_reasons.append(f"{sym}: {res.reason}")
        elif not res.ok:
            symbol_degraded = True
            err_s = _sanitize_error_str(f"{sym}: {res.reason}")
            if err_s not in pb_errors:
                pb_errors.append(err_s)
        else:
            if res.reason is not None:
                funding_degraded = True
                error = symbol_fetch_errors.get(sym) or _sanitize_error_str(f"{sym}: {res.reason}")
                if error not in pb_errors:
                    pb_errors.append(error)
            validated[sym] = res
            unseen_ts_set.update(res.unseen_close_times)

    if gap_exceeded_reasons:
        gap_bar_ms = max_raw_perp_close_ms
        if gap_bar_ms <= 0:
            gap_bar_ms = max(
                (int(v) for v in (state.get("last_bar_ms_by_symbol") or {}).values() if int(v or 0) > 0),
                default=0,
            )
        if gap_bar_ms <= 0:
            gap_bar_ms = int(now_ms)
        max_db_ts = db.load_max_audit_or_snapshot_ts(account_key)
        slot_dt = max(now_utc, max_db_ts + timedelta(microseconds=1)) if max_db_ts is not None else now_utc
        gap_date_utc = datetime.fromtimestamp(int(gap_bar_ms) / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
        gap_cb_locked, gap_cb_reason = db.peek_daily_cb_status(account_key, gap_date_utc)
        gap_errors = [*pb_errors, *(_sanitize_error_str(r) for r in gap_exceeded_reasons)]
        db.record_cycle_failure_audit(
            account_key=account_key,
            scanned_at_utc=slot_dt.isoformat(),
            bar_close_ms=int(gap_bar_ms),
            strategy_version=strategy_version,
            git_sha=git_sha,
            working_tree_status=str(tree_info["status"]),
            allow_dirty=allow_dirty,
            config_hash=config_hash,
            code_hash=code_hash,
            equity_usdt=float(state["equity_usdt"]),
            macro_regime=macro["regime"],
            cb_locked=gap_cb_locked,
            cb_reason=gap_cb_reason,
            open_positions_count=len(state.get("open_positions", {})),
            errors=gap_errors,
            error_stage="catchup_gap",
            error_class="GapExceedsWarmup",
            error_message="; ".join(gap_exceeded_reasons),
            soak_status="GAP_EXCEEDS_WARMUP",
            rollback_confirmed=False,
        )
        return {
            "account_key": account_key,
            "strategy_version": strategy_version,
            "profile": profile.name if profile is not None else None,
            "state_authority": "sqlite",
            "mode": "PAPER",
            "scanned_at_utc": slot_dt.isoformat(),
            "equity_usdt": state["equity_usdt"],
            "open_positions_count": len(state.get("open_positions", {})),
            "open_positions": list((state.get("open_positions") or {}).keys()),
            "new_entries": [],
            "closed_now": [],
            "bars_replayed": 0,
            "degraded_data": False,
            "gap_exceeded": True,
            "failed": False,
            "exit_code": 5,
            "errors": gap_errors,
            "exchange_filters_provenance": filter_provenance,
        }

    validated_datasets = {
        sym: {
            "perp": list(v.perp_4h),
            "spot": list(v.spot_4h),
            "spot_map": v.spot_map,
            "funding": list(v.funding),
        }
        for sym, v in validated.items()
    }
    close_times_by_sym = {
        sym: frozenset(int(c.close_time_ms) for c in v.perp_4h)
        for sym, v in validated.items()
    }
    timeline = sorted(unseen_ts_set)
    max_latest_close_ms = max(
        (int(v.latest_close_ms) for v in validated.values() if v.latest_close_ms is not None),
        default=0,
    )
    if (
        timeline
        and max_latest_close_ms > 0
        and any(
            v.latest_close_ms is not None and int(v.latest_close_ms) < max_latest_close_ms
            for v in validated.values()
        )
        and max_latest_close_ms not in timeline
    ):
        timeline.append(max_latest_close_ms)
        timeline.sort()
    prev_h1_tier = str(state.get("h1_tier", H1_TIER_NORMAL))
    prev_soak_status = db.load_latest_operational_soak_status(account_key) or "PASS"

    def _build_noop_summary(slot_iso: str, prev_cb_locked: bool, prev_cb_reason: str | None) -> dict[str, Any]:
        outbox = reporter.get_outbox_stats()
        flush = reporter.flush_pending(dry_run=not outbox["configured"]) if flush_outbox else {"status": "deferred"}
        if profile is not None:
            noop_risk = float(state.get("active_risk_pct", profile.risk_pct))
            if profile.dynamic_risk_mode == "h1":
                noop_heat, _, noop_daily_cb = compute_h1_derived_limits(
                    noop_risk, profile.h1_config or DEFAULT_H1_CONFIG
                )
            else:
                noop_heat = profile.max_same_dir_heat_pct
                noop_daily_cb = profile.daily_dd_limit_pct
            summary_obj = {
                "account_key": account_key,
                "strategy_version": strategy_version,
                "profile": profile.name,
                "state_authority": "sqlite",
                "git_sha": git_sha,
                "code_hash": code_hash,
                "config_hash": config_hash,
                "working_tree_status": str(tree_info["status"]),
                "allow_dirty": allow_dirty,
                "mode": "PAPER",
                "idempotent_noop": True,
                "scanned_at_utc": slot_iso,
                "equity_usdt": state["equity_usdt"],
                "peak_mtm_equity": float(state.get("peak_mtm_equity", state["equity_usdt"])),
                "mtm_dd_pct": float(state.get("mtm_dd_pct", 0.0)),
                "h1_tier": prev_h1_tier,
                "active_risk_pct": noop_risk,
                "max_same_dir_heat_pct": noop_heat,
                "daily_dd_limit_pct": noop_daily_cb,
                "macro_regime": macro["regime"],
                "circuit_breaker_locked": prev_cb_locked,
                "circuit_breaker_reason": prev_cb_reason,
                "open_positions_count": len(state["open_positions"]),
                "open_positions": list(state["open_positions"].keys()),
                "new_entries": [],
                "closed_now": [],
                "diagnostics": {},
                "quote_drift_telemetry": {"samples": 0, "mean_shortfall_bps": None, "records": []},
                "sheets_outbox": outbox,
                "sheets_flush": flush,
                "errors": pb_errors,
                "bars_replayed": 0,
                "degraded_data": False,
                "gap_exceeded": False,
                "failed": False,
                "exit_code": 0,
                "exchange_filters_provenance": filter_provenance,
            }
            return summary_obj
        return {
            "account_key": account_key,
            "strategy_version": strategy_version,
            "state_authority": "sqlite",
            "idempotent_noop": True,
            "scanned_at_utc": slot_iso,
            "equity_usdt": state["equity_usdt"],
            "mtm_equity_usdt": float(state["equity_usdt"]),
            "mtm_dd_pct": float(state.get("mtm_dd_pct", 0.0)),
            "soak_status": prev_soak_status,
            "open_positions_count": len(state["open_positions"]),
            "open_positions": list(state["open_positions"].keys()),
            "new_entries": [],
            "closed_now": [],
            "filter_skips": {},
            "errors": pb_errors,
            "bars_replayed": 0,
            "degraded_data": False,
            "gap_exceeded": False,
            "failed": False,
            "exit_code": 0,
            "exchange_filters_provenance": filter_provenance,
        }

    # Handle T == [] (already caught up OR all present symbols caught up while a sibling symbol is missing)
    if not timeline:
        if not (symbol_degraded or funding_degraded or state.get("unsettled_funding")) and len(validated) == len(universe):
            synced_ms = _synchronized_settled_bar_ms(validated_datasets, universe)
            if synced_ms is not None:
                bar_digest = compute_closed_bar_digest(
                    validated_datasets, universe, synced_ms, execution_policy=policy_at(synced_ms),
                )
                max_db_ts = db.load_max_audit_or_snapshot_ts(account_key)
                slot_dt = max(now_utc, max_db_ts + timedelta(microseconds=1)) if max_db_ts is not None else now_utc
                slot_iso = slot_dt.isoformat()
                state_backup = copy.deepcopy(state)
                cb_snap = cb.snapshot_config()
                last_cb_locked = False
                last_cb_reason: str | None = None
                already_settled = False
                try:
                    with db.transaction():
                        prev_cb_locked, prev_cb_reason = cb.is_locked(int(synced_ms), state["equity_usdt"])
                        last_cb_locked, last_cb_reason = prev_cb_locked, prev_cb_reason
                        already_settled = db.verify_or_skip_settled_bar(
                            account_key=account_key,
                            bar_close_ms=synced_ms,
                            closed_bar_digest=bar_digest,
                        )
                        if already_settled:
                            _record_noop_cycle(
                                db,
                                account_key=account_key,
                                now_iso=slot_iso,
                                bar_close_ms=synced_ms,
                                closed_bar_digest=bar_digest,
                                strategy_version=strategy_version,
                                git_sha=git_sha,
                                working_tree_status=str(tree_info["status"]),
                                allow_dirty=allow_dirty,
                                config_hash=config_hash,
                                code_hash=code_hash,
                                state=state,
                                macro_regime=macro["regime"],
                                cb_locked=prev_cb_locked,
                                errors=pb_errors,
                            )
                except Exception as exc:
                    cb.restore_config(cb_snap)
                    state.clear()
                    state.update(state_backup)
                    err_list = [*pb_errors, _sanitize_error_str(f"{account_key}: {exc}")]
                    _record_tier2_failure(
                        db,
                        account_key=account_key,
                        scanned_at_utc=slot_iso,
                        bar_close_ms=synced_ms,
                        strategy_version=strategy_version,
                        git_sha=git_sha,
                        working_tree_status=str(tree_info["status"]),
                        allow_dirty=allow_dirty,
                        config_hash=config_hash,
                        code_hash=code_hash,
                        state=state,
                        macro_regime=macro["regime"],
                        errors=err_list,
                        exc=exc,
                        cb_locked=last_cb_locked,
                        cb_reason=last_cb_reason,
                    )
                    if raise_on_tier1_error:
                        raise
                    return {
                        "account_key": account_key,
                        "failed": True,
                        "exit_code": 1,
                        "errors": err_list,
                    }
                if already_settled:
                    return _build_noop_summary(slot_iso, last_cb_locked, last_cb_reason)
                timeline = [int(synced_ms)]
        if not timeline:
            fallback_ms = _latest_closed_bar_ms(validated_datasets, universe)
            if fallback_ms is None:
                fallback_ms = max(
                    (int(v) for v in (state.get("last_bar_ms_by_symbol") or {}).values() if int(v or 0) > 0),
                    default=0,
                )
            timeline = [int(fallback_ms or now_ms)]

    n_bars = len(timeline)
    max_db_ts = db.load_max_audit_or_snapshot_ts(account_key)
    candidate_start = now_utc - timedelta(microseconds=max(0, n_bars - 1))
    base_ts = (
        max_db_ts + timedelta(microseconds=1)
        if max_db_ts is not None and candidate_start <= max_db_ts
        else candidate_start
    )

    committed_bars = 0
    last_committed_state: dict[str, Any] | None = None
    committed_closed_trades: list[dict[str, Any]] = list(state.get("closed_trades") or [])
    last_committed_summary: dict[str, Any] | None = None
    all_new_entries: list[dict[str, Any]] = []
    all_closed_now: list[dict[str, Any]] = []
    any_degraded = False
    single_bar_noop: dict[str, Any] | None = None
    last_noop_info: tuple[str, bool, str | None] | None = None
    tier1_failed = False
    snapshot_failure_summary: dict[str, Any] | None = None
    last_bar_errors: list[str] = list(pb_errors)

    try:
        for k, ts_k in enumerate(timeline):
            bar_dt = base_ts + timedelta(microseconds=k)
            bar_iso = bar_dt.isoformat()
            state_backup = _snapshot_paper_state(state)
            cb_snap = cb.snapshot_config()
            last_cb_locked = False
            last_cb_reason: str | None = None

            covered_syms: list[str] = []
            missing_syms: list[str] = []
            for sym in universe:
                v_res = validated.get(sym)
                if (
                    v_res is not None
                    and v_res.latest_close_ms is not None
                    and int(v_res.latest_close_ms) >= ts_k
                    and ts_k in close_times_by_sym[sym]
                ):
                    covered_syms.append(sym)
                else:
                    missing_syms.append(sym)

            degraded_at_bar = bool(symbol_degraded or missing_syms)
            any_degraded = any_degraded or degraded_at_bar
            bar_errors = list(pb_errors)
            if missing_syms:
                stagger_err = _sanitize_error_str(f"stagger_or_missing[{ts_k}]: {','.join(missing_syms)}")
                if stagger_err not in bar_errors:
                    bar_errors.append(stagger_err)
            last_bar_errors = list(bar_errors)

            bar_policy = policy_at(ts_k)
            candidate_bar = bar_policy is not None
            if candidate_bar and funding_degraded:
                degraded_at_bar = any_degraded = True
            if candidate_bar and now_ms < ts_k + 1 + FUNDING_DEVIATION_MS:
                # Wait until the complete settlement attribution interval can be observed.
                any_degraded = True
                last_bar_errors.append("FUNDING_DEVIATION_WINDOW_OPEN")
                if last_committed_summary is None:
                    return {"account_key": account_key, "degraded_data": True, "exit_code": 4,
                            "errors": last_bar_errors}
                last_committed_summary.update(degraded_data=True, exit_code=4, errors=last_bar_errors)
                break
            bar_datasets = _slice_datasets_at_close_ms(validated_datasets, covered_syms, ts_k,
                                                       candidate=candidate_bar)
            bar_digest = (
                compute_closed_bar_digest(bar_datasets, universe, ts_k, execution_policy=bar_policy)
                if (not degraded_at_bar)
                else None
            )

            is_catchup_bar = (k < (n_bars - 1)) or (max_latest_close_ms > 0 and int(ts_k) < max_latest_close_ms)
            allow_entries = (not is_catchup_bar) and (not degraded_at_bar)
            blocked_reason = (
                "DEGRADED_DATA_MISSING_FEED" if degraded_at_bar else "CATCHUP_ENTRIES_SUPPRESSED"
            )
            bar_live_tickers = {} if is_catchup_bar else market_bundle["live_tickers"]
            bar_book_tickers = {} if is_catchup_bar else market_bundle["book_tickers"]
            already_settled = False
            recorded_noop_in_tx = False
            cycle_res: dict[str, Any] | None = None

            try:
                with db.transaction():
                    prev_cb_locked, prev_cb_reason = cb.is_locked(int(ts_k), state["equity_usdt"])
                    last_cb_locked, last_cb_reason = prev_cb_locked, prev_cb_reason
                    already_settled = bool(
                        not degraded_at_bar
                        and bar_digest is not None
                        and db.verify_or_skip_settled_bar(
                            account_key=account_key,
                            bar_close_ms=ts_k,
                            closed_bar_digest=bar_digest,
                        )
                    )
                    if already_settled:
                        if n_bars == 1 or (k == n_bars - 1 and committed_bars == 0):
                            assert bar_digest is not None
                            _record_noop_cycle(
                                db,
                                account_key=account_key,
                                now_iso=bar_iso,
                                bar_close_ms=ts_k,
                                closed_bar_digest=bar_digest,
                                strategy_version=strategy_version,
                                git_sha=git_sha,
                                working_tree_status=str(tree_info["status"]),
                                allow_dirty=allow_dirty,
                                config_hash=config_hash,
                                code_hash=code_hash,
                                state=state,
                                macro_regime=macro["regime"],
                                cb_locked=prev_cb_locked,
                                errors=bar_errors,
                            )
                            recorded_noop_in_tx = True
                    else:
                        bar_identity = version_identity
                        recovered_funding = {}
                        if candidate_requested:
                            if not candidate_bar:
                                raise ValueError("Legacy backlog must settle before the PAPER cutover")
                            if not candidate_enabled(state.get("version_identity", {})):
                                _prepare_candidate_cutover(state)
                            bar_identity = dict(state.get("version_identity", {})) | version_identity | {
                                "execution_policy": EXECUTION_POLICY, "mmr_snapshot": MMR_SNAPSHOT,
                            }
                            state["version_identity"] = bar_identity
                            recovered_funding = _candidate_funding_recovery(state, bar_datasets, ts_k)
                        if is_s2:
                            assert playbook is not None
                            cycle_res = process_s2_bar_cycle(
                                state=state,
                                cb=cb,
                                reporter=reporter,
                                playbook=playbook,
                                symbol_datasets=bar_datasets,
                                exchange_filters=market_bundle["exchange_filters"],
                                macro=macro,
                                version_identity=bar_identity,
                                now_utc=now_utc,
                                live_tickers=bar_live_tickers,
                                book_tickers=bar_book_tickers,
                                max_entry_bar_age_sec=max_entry_bar_age_sec,
                                allow_entries=allow_entries,
                                entries_blocked_reason=blocked_reason,
                                target_close_ms=None,
                                funding_degraded=funding_degraded,
                            )
                        else:
                            assert profile is not None
                            cycle_res = process_paper_bar_cycle(
                                state=state,
                                cb=cb,
                                reporter=reporter,
                                profile=profile,
                                symbol_datasets=bar_datasets,
                                macro=macro,
                                version_identity=bar_identity,
                                now_utc=now_utc,
                                live_tickers=bar_live_tickers,
                                book_tickers=bar_book_tickers,
                                max_entry_bar_age_sec=max_entry_bar_age_sec,
                                allow_entries=allow_entries,
                                entries_blocked_reason=blocked_reason,
                                target_close_ms=None,
                                funding_degraded=funding_degraded,
                            )

                        diags = cycle_res["diagnostics"]
                        if candidate_bar:
                            for sym, rows in recovered_funding.items():
                                diags.setdefault(sym, {}).setdefault("execution_evidence", {})["funding_recovered"] = rows
                            if state.get("unsettled_funding") or cycle_res["funding_blocked"]:
                                degraded_at_bar = any_degraded = True
                                if state.get("unsettled_funding"):
                                    bar_errors.append("UNSETTLED_FUNDING")
                                elif not funding_degraded:
                                    bar_errors.append("FUNDING_INPUT_UNAVAILABLE")
                                last_bar_errors = list(bar_errors)
                        for sym_diag in diags.values():
                            if isinstance(sym_diag, dict):
                                sym_diag["exchange_filters_source"] = filter_source

                        if is_s2:
                            soak_st = "DEGRADED_DATA" if degraded_at_bar else str(cycle_res["soak_status"])
                            soak_reason = cycle_res.get("soak_reason")
                            cycle_res["soak_status"] = soak_st
                            liq_count = int(cycle_res["liquidations_count"])
                            mtm_eq = float(cycle_res["mtm_equity_usdt"])
                            fl_skips = cycle_res["filter_skips"]
                        else:
                            mtm_eq = float(cycle_res["mtm_equity_usdt"])
                            liq_count = int(state.get("liquidations_count", 0)) if candidate_bar else 0
                            fl_skips = {}
                            if playbook is not None:
                                soak_st_op, soak_reason = evaluate_soak_guard(
                                    float(cycle_res["mtm_dd_pct"]),
                                    0,
                                    kill_mtm_dd_pct=playbook.soak_kill_mtm_dd_pct,
                                    kill_liq_max=playbook.soak_kill_liq_max,
                                )
                                soak_st = "DEGRADED_DATA" if degraded_at_bar else soak_st_op
                            else:
                                soak_st = "DEGRADED_DATA" if degraded_at_bar else "PASS"
                                soak_reason = "DEGRADED_DATA" if degraded_at_bar else None
                            cycle_res["soak_status"] = soak_st
                            cycle_res["soak_reason"] = soak_reason

                        cycle_bar_close = None if degraded_at_bar else int(ts_k)
                        cycle_digest = None if degraded_at_bar else bar_digest

                        db.save_paper_state(
                            state,
                            account_key=account_key,
                            new_closed_trades=cycle_res["closed_now"],
                        )
                        cycle_id = db.record_paper_cycle(
                            {
                                "account_key": account_key,
                                "scanned_at_utc": bar_iso,
                                "bar_close_ms": cycle_bar_close,
                                "status": "COMPLETED",
                                "closed_bar_digest": cycle_digest,
                                "strategy_version": strategy_version,
                                "git_sha": git_sha,
                                "working_tree_status": str(tree_info["status"]),
                                "allow_dirty": allow_dirty,
                                "config_hash": config_hash,
                                "code_hash": code_hash,
                                "equity_usdt": state["equity_usdt"],
                                "macro_regime": macro["regime"],
                                "cb_locked": cycle_res["cb_locked"],
                                "open_positions_count": len(state["open_positions"]),
                                "new_entries_count": len(cycle_res["new_entries"]),
                                "closed_count": len(cycle_res["closed_now"]),
                                "errors": bar_errors,
                            },
                            account_key=account_key,
                        )
                        if not is_catchup_bar:
                            db.record_quote_telemetry(
                                cycle_res["telemetry_rows"],
                                cycle_id=cycle_id,
                                account_key=account_key,
                            )
                        if write_equity_snapshot:
                            db.record_equity_snapshot(
                                account_key=account_key,
                                scanned_at_utc=bar_iso,
                                bar_close_ms=int(ts_k),
                                equity_usdt=float(state["equity_usdt"]),
                                mtm_equity_usdt=mtm_eq if candidate_bar else round(mtm_eq, 2),
                                peak_mtm_equity=float(cycle_res["peak_mtm_equity"]),
                                mtm_dd_pct=float(cycle_res["mtm_dd_pct"]),
                                open_positions_count=len(state["open_positions"]),
                                closed_count=int(state.get("closed_count", 0)),
                            )
                        db.record_bar_audit(
                            account_key=account_key,
                            scanned_at_utc=bar_iso,
                            bar_close_ms=int(ts_k),
                            strategy_version=strategy_version,
                            macro_regime=macro["regime"],
                            cb_locked=bool(cycle_res["cb_locked"]),
                            cb_reason=cycle_res["cb_reason"],
                            soak_status=soak_st,
                            liquidations_count=liq_count,
                            diagnostics=diags,
                            filter_skips=fl_skips,
                            errors=bar_errors,
                        )
                        _emit_cycle_tier1_events(
                            db,
                            account_key=account_key,
                            strategy_version=strategy_version,
                            bar_close_ms=cycle_bar_close,
                            closed_bar_digest=cycle_digest,
                            state=state,
                            cycle_res=cycle_res,
                            prev_h1_tier=prev_h1_tier,
                            prev_cb_locked=prev_cb_locked,
                            macro_regime=macro["regime"],
                            now_utc=bar_dt,
                            prev_soak_status=prev_soak_status,
                            event_bar_ms=int(ts_k),
                            catchup_replayed=is_catchup_bar,
                            catchup_from_ms=int(ts_k) - FOUR_HOUR_MS,
                            catchup_to_ms=int(ts_k),
                            catchup_processed_syms=covered_syms,
                            catchup_degraded=degraded_at_bar,
                        )
            except Exception as exc:
                tier1_failed = True
                cb.restore_config(cb_snap)
                _restore_paper_state(state, state_backup)
                err_list = [*bar_errors, _sanitize_error_str(f"{account_key}: {exc}")]
                _record_tier2_failure(
                    db,
                    account_key=account_key,
                    scanned_at_utc=bar_iso,
                    bar_close_ms=int(ts_k),
                    strategy_version=strategy_version,
                    git_sha=git_sha,
                    working_tree_status=str(tree_info["status"]),
                    allow_dirty=allow_dirty,
                    config_hash=config_hash,
                    code_hash=code_hash,
                    state=state,
                    macro_regime=macro["regime"],
                    errors=err_list,
                    exc=exc,
                    cb_locked=last_cb_locked,
                    cb_reason=last_cb_reason,
                )
                if raise_on_tier1_error:
                    raise
                return {
                    "account_key": account_key,
                    "failed": True,
                    "exit_code": 1,
                    "errors": err_list,
                }

            if already_settled:
                last_noop_info = (bar_iso, last_cb_locked, last_cb_reason)
                if recorded_noop_in_tx:
                    single_bar_noop = _build_noop_summary(bar_iso, last_cb_locked, last_cb_reason)
                    break
                continue

            assert cycle_res is not None
            committed_bars += 1
            committed_closed_trades.extend(cycle_res["closed_now"])
            last_committed_state = _snapshot_paper_state(state)
            all_new_entries.extend(cycle_res["new_entries"])
            all_closed_now.extend(cycle_res["closed_now"])
            if soak_st not in ("ERROR", "DEGRADED_DATA", "GAP_EXCEEDS_WARMUP"):
                prev_soak_status = soak_st
            if "h1_tier" in cycle_res:
                prev_h1_tier = str(cycle_res["h1_tier"])

            outbox = reporter.get_outbox_stats()
            if is_s2:
                last_committed_summary = {
                    "account_key": account_key,
                    "strategy_version": strategy_version,
                    "state_authority": "sqlite",
                    "scanned_at_utc": bar_iso,
                    "equity_usdt": state["equity_usdt"],
                    "mtm_equity_usdt": cycle_res["mtm_equity_usdt"],
                    "mtm_dd_pct": cycle_res["mtm_dd_pct"],
                    "soak_status": soak_st,
                    "open_positions_count": len(state["open_positions"]),
                    "open_positions": list(state["open_positions"].keys()),
                    "new_entries": list(all_new_entries),
                    "closed_now": list(all_closed_now),
                    "filter_skips": cycle_res["filter_skips"],
                    "errors": bar_errors,
                    "bars_replayed": committed_bars,
                    "degraded_data": any_degraded,
                    "gap_exceeded": False,
                    "failed": False,
                    "exit_code": 4 if any_degraded else 0,
                    "exchange_filters_provenance": filter_provenance,
                }
            else:
                assert profile is not None
                shortfalls = [
                    r["implementation_shortfall_bps"]
                    for r in cycle_res["telemetry_rows"]
                    if r.get("implementation_shortfall_bps") is not None
                ]
                quote_drift_summary = {
                    "samples": len(shortfalls),
                    "mean_shortfall_bps": round(sum(shortfalls) / len(shortfalls), 3) if shortfalls else None,
                    "records": cycle_res["telemetry_rows"],
                }
                last_committed_summary = {
                    "account_key": account_key,
                    "strategy_version": strategy_version,
                    "profile": profile.name,
                    "state_authority": "sqlite",
                    "git_sha": git_sha,
                    "code_hash": code_hash,
                    "config_hash": config_hash,
                    "working_tree_status": str(tree_info["status"]),
                    "allow_dirty": allow_dirty,
                    "mode": "PAPER",
                    "scanned_at_utc": bar_iso,
                    "equity_usdt": state["equity_usdt"],
                    "peak_mtm_equity": cycle_res["peak_mtm_equity"],
                    "mtm_dd_pct": cycle_res["mtm_dd_pct"],
                    "h1_tier": cycle_res["h1_tier"],
                    "active_risk_pct": cycle_res["active_risk_pct"],
                    "max_same_dir_heat_pct": cycle_res["max_same_dir_heat_pct"],
                    "daily_dd_limit_pct": cycle_res["daily_dd_limit_pct"],
                    "macro_regime": macro["regime"],
                    "circuit_breaker_locked": cycle_res["cb_locked"],
                    "circuit_breaker_reason": cycle_res["cb_reason"],
                    "open_positions_count": len(state["open_positions"]),
                    "open_positions": list(state["open_positions"].keys()),
                    "new_entries": list(all_new_entries),
                    "closed_now": list(all_closed_now),
                    "diagnostics": cycle_res["diagnostics"],
                    "quote_drift_telemetry": quote_drift_summary,
                    "sheets_outbox": outbox,
                    "errors": bar_errors,
                    "bars_replayed": committed_bars,
                    "degraded_data": any_degraded,
                    "gap_exceeded": False,
                    "failed": False,
                    "exit_code": 4 if any_degraded else 0,
                    "exchange_filters_provenance": filter_provenance,
                }
    finally:
        prior_failure_in_flight = sys.exc_info()[0] is not None
        if committed_bars >= 1 and last_committed_state is not None and last_committed_summary is not None:
            snapshot_payload = dict(last_committed_state)
            snapshot_payload["closed_trades"] = committed_closed_trades
            try:
                _write_account_derived_snapshots(
                    account_key=account_key,
                    state=snapshot_payload,
                    summary=last_committed_summary,
                    write_legacy_state_json=write_legacy_state_json,
                    write_multi_playbook_files=write_multi_playbook_files,
                    is_primary_account=is_primary_account,
                )
            except Exception as snap_exc:
                snap_bar_ms = int(timeline[-1])
                if tier1_failed or prior_failure_in_flight:
                    print(
                        json.dumps(
                            {
                                "event": "derived_snapshot_write_failed",
                                "account_key": account_key,
                                "bar_close_ms": snap_bar_ms,
                                "error": _sanitize_error_str(f"{type(snap_exc).__name__}: {snap_exc}"),
                            }
                        ),
                        file=sys.stderr,
                    )
                else:
                    snap_errs = [*last_bar_errors, _sanitize_error_str(f"{account_key}: {snap_exc}")]
                    try:
                        snap_max_ts = db.load_max_audit_or_snapshot_ts(account_key)
                        snap_slot_iso = (
                            max(now_utc, snap_max_ts + timedelta(microseconds=1))
                            if snap_max_ts is not None
                            else now_utc
                        ).isoformat()
                        _record_tier2_failure(
                            db,
                            account_key=account_key,
                            scanned_at_utc=snap_slot_iso,
                            bar_close_ms=snap_bar_ms,
                            strategy_version=strategy_version,
                            git_sha=git_sha,
                            working_tree_status=str(tree_info["status"]),
                            allow_dirty=allow_dirty,
                            config_hash=config_hash,
                            code_hash=code_hash,
                            state=snapshot_payload,
                            macro_regime=macro["regime"],
                            errors=snap_errs,
                            exc=snap_exc,
                            cb_locked=bool(last_committed_summary.get("circuit_breaker_locked", False)),
                            cb_reason=last_committed_summary.get("circuit_breaker_reason"),
                            error_stage="post_commit_snapshot",
                            rollback_confirmed=False,
                        )
                    except Exception as audit_exc:
                        print(json.dumps({
                            "event": "snapshot_failure_audit_unavailable",
                            "account_key": account_key,
                            "snapshot_error": _sanitize_error_str(f"{type(snap_exc).__name__}: {snap_exc}"),
                            "audit_error": _sanitize_error_str(f"{type(audit_exc).__name__}: {audit_exc}"),
                        }), file=sys.stderr)
                    if raise_on_tier1_error:
                        raise
                    snapshot_failure_summary = {
                        "account_key": account_key,
                        "failed": True,
                        "exit_code": 1,
                        "errors": snap_errs,
                    }

    if snapshot_failure_summary is not None:
        return snapshot_failure_summary

    if single_bar_noop is not None:
        return single_bar_noop

    if last_committed_summary is None and last_noop_info is not None:
        return _build_noop_summary(*last_noop_info)

    assert last_committed_summary is not None
    if flush_outbox:
        outbox_now = reporter.get_outbox_stats()
        last_committed_summary["sheets_flush"] = reporter.flush_pending(dry_run=not outbox_now["configured"])
    return last_committed_summary


def run_paper_cycle(
    days_warmup: int = 35,
    *,
    allow_dirty: bool = False,
    repo_root: Path | None = None,
    profile_name: str | None = None,
    lock_timeout_sec: float = 5.0,
    max_entry_bar_age_sec: float | None = DEFAULT_MAX_ENTRY_BAR_AGE_SEC,
) -> dict[str, Any]:
    """
    Stateful hands-off 4H PAPER cycle:
    - Enforces clean git working tree unless allow_dirty=True (dev override).
    - Acquires file/OS mutex lock (`paper_execution.lock`) so cron and web API cannot race.
    - Persists authoritative paper positions/trades in SQLite (`state.sqlite`) and writes
      atomic derived snapshots (`paper_state.json`, `paper_scan_latest.json`, `macro_regime.json`).
    - Replays missed closed 4H bars chronologically one Tier-1 transaction per bar.
    """
    active_root = repo_root or ROOT
    profile = get_strategy_profile(profile_name, default_profile=ACTIVE_PAPER_PROFILE)
    tree_info = require_clean_working_tree(active_root, allow_dirty=allow_dirty)
    git_sha = get_git_sha(active_root)
    code_hash = compute_code_hash(active_root)
    canonical_cfg = build_paper_canonical_config(profile)
    config_hash = compute_config_hash(canonical_cfg)

    with execution_lock(DATA_DIR, "paper_execution", timeout_sec=lock_timeout_sec):
        now_utc = datetime.now(tz=timezone.utc)
        now_ms = int(now_utc.timestamp() * 1000)
        account_key = profile.name
        version_identity = {
            "strategy_version": profile.strategy_version,
            "profile": profile.name,
            "git_sha": git_sha,
            "code_hash": code_hash,
            "config_hash": config_hash,
            "working_tree_status": str(tree_info["status"]),
            "allow_dirty": allow_dirty,
        }

        macro = evaluate_macro_regime(CALENDAR_PATH, now_utc=now_utc)
        atomic_write_json(CACHE_DIR / "macro_regime.json", macro)

        db = StateDB(DATA_DIR / "state.sqlite")
        try:
            state = _load_paper_state(
                db=db,
                strategy_version=profile.strategy_version,
                account_key=account_key,
                default_risk_pct=profile.risk_pct,
            )
            init_cb_limit = (
                compute_h1_derived_limits(
                    float(state.get("active_risk_pct", profile.risk_pct)),
                    profile.h1_config or DEFAULT_H1_CONFIG,
                )[2]
                if profile.dynamic_risk_mode == "h1"
                else profile.daily_dd_limit_pct
            )
            cb = CircuitBreaker(
                db,
                daily_dd_limit_pct=init_cb_limit,
                max_consecutive_losses=profile.max_consecutive_losses,
                account_key=account_key,
            )
            reporter = SheetsReporter(db)
            required_days = _compute_required_lookback_days(
                [(state, profile.universe)],
                base_days_warmup=days_warmup,
                now_ms=now_ms,
            )
            market_bundle = _fetch_shared_market_snapshot(
                symbols=list(profile.universe),
                spot_symbol_map=profile.spot_symbol_map,
                days_warmup=required_days,
                now_ms=now_ms,
                include_exchange_filters=False,
            )
            return _run_account_catchup_cycle(
                db=db,
                reporter=reporter,
                account_key=account_key,
                strategy_version=profile.strategy_version,
                universe=profile.universe,
                is_s2=False,
                profile=profile,
                playbook=None,
                state=state,
                cb=cb,
                market_bundle=market_bundle,
                macro=macro,
                version_identity=version_identity,
                now_utc=now_utc,
                now_ms=now_ms,
                allow_dirty=allow_dirty,
                tree_info=tree_info,
                git_sha=git_sha,
                code_hash=code_hash,
                config_hash=config_hash,
                max_entry_bar_age_sec=max_entry_bar_age_sec,
                pb_errors=list(market_bundle["errors"]),
                write_legacy_state_json=bool(profile.name == ACTIVE_PAPER_PROFILE or account_key == "default"),
                write_multi_playbook_files=False,
                is_primary_account=bool(profile.name == ACTIVE_PAPER_PROFILE or account_key == "default"),
                write_equity_snapshot=False,
                raise_on_tier1_error=True,
                flush_outbox=True,
            )
        finally:
            db.close()


def run_all_playbooks_cycle(
    days_warmup: int = 35,
    *,
    allow_dirty: bool = False,
    repo_root: Path | None = None,
    lock_timeout_sec: float = 5.0,
    max_entry_bar_age_sec: float | None = DEFAULT_MAX_ENTRY_BAR_AGE_SEC,
) -> dict[str, Any]:
    """
    Single-pass multi-playbook 4H PAPER cycle driven by `config/playbooks.yaml`:
    - Acquires `paper_execution` lock once.
    - Fetches Binance klines, funding, tickers, bookTickers, and cached exchange filters ONCE across union symbols.
    - Evaluates each enabled playbook inside isolated `try/except` + per-bar atomic SQLite transactions.
    """
    active_root = repo_root or ROOT
    playbooks = load_enabled_playbooks(active_root)
    tree_info = require_clean_working_tree(active_root, allow_dirty=allow_dirty)
    git_sha = get_git_sha(active_root)
    code_hash = compute_code_hash(active_root)

    with execution_lock(DATA_DIR, "paper_execution", timeout_sec=lock_timeout_sec):
        now_utc = datetime.now(tz=timezone.utc)
        now_ms = int(now_utc.timestamp() * 1000)
        now_iso = now_utc.isoformat()

        macro = evaluate_macro_regime(CALENDAR_PATH, now_utc=now_utc)
        atomic_write_json(CACHE_DIR / "macro_regime.json", macro)

        union_symbols: list[str] = []
        seen_syms: set[str] = set()
        spot_map_union: dict[str, str] = {}
        for pb in playbooks:
            if pb.strategy_module == "cta_h1_profile":
                prof = get_strategy_profile(pb.profile_name, default_profile=ACTIVE_PAPER_PROFILE)
                spot_map_union.update(prof.spot_symbol_map)
            for sym in pb.universe:
                if sym not in seen_syms:
                    seen_syms.add(sym)
                    union_symbols.append(sym)

        db = StateDB(DATA_DIR / "state.sqlite")
        playbook_summaries: dict[str, Any] = {}
        primary_summary: dict[str, Any] | None = None
        failed_playbooks: list[str] = []
        try:
            preloaded_states: dict[str, dict[str, Any]] = {}
            lookback_inputs: list[tuple[dict[str, Any], Sequence[str]]] = []
            for pb in playbooks:
                if pb.strategy_module == "cta_h1_profile":
                    prof = get_strategy_profile(pb.profile_name, default_profile=ACTIVE_PAPER_PROFILE)
                    st = _load_paper_state(
                        db=db,
                        strategy_version=prof.strategy_version,
                        account_key=pb.account_key,
                        default_risk_pct=prof.risk_pct,
                        initial_equity_usdt=pb.initial_equity,
                    )
                else:
                    st = _load_paper_state(
                        db=db,
                        strategy_version=pb.account_key,
                        account_key=pb.account_key,
                        default_risk_pct=pb.risk_pct,
                        initial_equity_usdt=pb.initial_equity,
                    )
                preloaded_states[pb.account_key] = st
                lookback_inputs.append((st, pb.universe))

            required_days = _compute_required_lookback_days(
                lookback_inputs,
                base_days_warmup=days_warmup,
                now_ms=now_ms,
            )
            market_bundle = _fetch_shared_market_snapshot(
                symbols=union_symbols,
                spot_symbol_map=spot_map_union,
                days_warmup=required_days,
                now_ms=now_ms,
                include_exchange_filters=True,
            )
            reporter = SheetsReporter(db)

            for pb in playbooks:
                pb_errors = list(market_bundle["errors"])
                pb_strategy_version = pb.account_key
                pb_cfg_hash = ""
                try:
                    state = preloaded_states[pb.account_key]
                    if pb.strategy_module == "cta_h1_profile":
                        profile = get_strategy_profile(pb.profile_name, default_profile=ACTIVE_PAPER_PROFILE)
                        pb_strategy_version = profile.strategy_version
                        cfg_hash = compute_config_hash(build_paper_canonical_config(profile))
                        pb_cfg_hash = cfg_hash
                        version_identity = {
                            "strategy_version": profile.strategy_version,
                            "profile": profile.name,
                            "account_key": pb.account_key,
                            "git_sha": git_sha,
                            "code_hash": code_hash,
                            "config_hash": cfg_hash,
                            "working_tree_status": str(tree_info["status"]),
                            "allow_dirty": allow_dirty,
                        }
                        init_cb_limit = (
                            compute_h1_derived_limits(
                                float(state.get("active_risk_pct", profile.risk_pct)),
                                profile.h1_config or DEFAULT_H1_CONFIG,
                            )[2]
                            if profile.dynamic_risk_mode == "h1"
                            else profile.daily_dd_limit_pct
                        )
                        cb = CircuitBreaker(
                            db,
                            daily_dd_limit_pct=init_cb_limit,
                            max_consecutive_losses=profile.max_consecutive_losses,
                            account_key=pb.account_key,
                        )
                        pb_sum = _run_account_catchup_cycle(
                            db=db,
                            reporter=reporter,
                            account_key=pb.account_key,
                            strategy_version=profile.strategy_version,
                            universe=pb.universe,
                            is_s2=False,
                            profile=profile,
                            playbook=pb,
                            state=state,
                            cb=cb,
                            market_bundle=market_bundle,
                            macro=macro,
                            version_identity=version_identity,
                            now_utc=now_utc,
                            now_ms=now_ms,
                            allow_dirty=allow_dirty,
                            tree_info=tree_info,
                            git_sha=git_sha,
                            code_hash=code_hash,
                            config_hash=cfg_hash,
                            max_entry_bar_age_sec=max_entry_bar_age_sec,
                            pb_errors=pb_errors,
                            write_legacy_state_json=bool(pb.is_primary or pb.account_key == "v3.5-cta-core-h1"),
                            write_multi_playbook_files=True,
                            is_primary_account=bool(pb.is_primary or pb.account_key == ACTIVE_PAPER_PROFILE),
                            write_equity_snapshot=True,
                            raise_on_tier1_error=False,
                            flush_outbox=False,
                        )
                    elif pb.strategy_module == "cta_s2":
                        cfg_hash = compute_config_hash(pb.__dict__)
                        pb_cfg_hash = cfg_hash
                        version_identity = {
                            "strategy_version": pb.account_key,
                            "account_key": pb.account_key,
                            "git_sha": git_sha,
                            "code_hash": code_hash,
                            "config_hash": cfg_hash,
                            "working_tree_status": str(tree_info["status"]),
                            "allow_dirty": allow_dirty,
                        }
                        cb = CircuitBreaker(
                            db,
                            daily_dd_limit_pct=abs(pb.daily_dd_limit_pct),
                            max_consecutive_losses=pb.max_consecutive_losses,
                            account_key=pb.account_key,
                        )
                        pb_sum = _run_account_catchup_cycle(
                            db=db,
                            reporter=reporter,
                            account_key=pb.account_key,
                            strategy_version=pb.account_key,
                            universe=pb.universe,
                            is_s2=True,
                            profile=None,
                            playbook=pb,
                            state=state,
                            cb=cb,
                            market_bundle=market_bundle,
                            macro=macro,
                            version_identity=version_identity,
                            now_utc=now_utc,
                            now_ms=now_ms,
                            allow_dirty=allow_dirty,
                            tree_info=tree_info,
                            git_sha=git_sha,
                            code_hash=code_hash,
                            config_hash=cfg_hash,
                            max_entry_bar_age_sec=max_entry_bar_age_sec,
                            pb_errors=pb_errors,
                            write_legacy_state_json=False,
                            write_multi_playbook_files=True,
                            is_primary_account=bool(pb.is_primary or pb.account_key == ACTIVE_PAPER_PROFILE),
                            write_equity_snapshot=True,
                            raise_on_tier1_error=False,
                            flush_outbox=False,
                        )
                    else:
                        continue

                    if pb_sum.get("failed"):
                        failed_playbooks.append(pb.account_key)
                    playbook_summaries[pb.account_key] = pb_sum
                    if pb.is_primary or pb.account_key == ACTIVE_PAPER_PROFILE:
                        primary_summary = pb_sum
                except Exception as exc:
                    pb_err = [*pb_errors, _sanitize_error_str(f"{pb.account_key}: {exc}")]
                    failed_playbooks.append(pb.account_key)
                    playbook_summaries[pb.account_key] = {
                        "account_key": pb.account_key,
                        "failed": True,
                        "exit_code": 1,
                        "errors": pb_err,
                    }
                    err_max_ts = db.load_max_audit_or_snapshot_ts(pb.account_key)
                    err_slot_iso = (
                        max(now_utc, err_max_ts + timedelta(microseconds=1))
                        if err_max_ts is not None
                        else now_utc
                    ).isoformat()
                    raw_bar_close = max(
                        (
                            int((market_bundle["symbol_datasets"].get(s) or {}).get("perp", [])[-1].close_time_ms)
                            for s in pb.universe
                            if (market_bundle["symbol_datasets"].get(s) or {}).get("perp")
                        ),
                        default=0,
                    )
                    if raw_bar_close <= 0:
                        raw_bar_close = max(
                            (
                                int(v)
                                for v in ((preloaded_states.get(pb.account_key) or {}).get("last_bar_ms_by_symbol") or {}).values()
                                if int(v or 0) > 0
                            ),
                            default=0,
                        )
                    _record_tier2_failure(
                        db,
                        account_key=pb.account_key,
                        scanned_at_utc=err_slot_iso,
                        bar_close_ms=raw_bar_close if raw_bar_close > 0 else None,
                        strategy_version=pb_strategy_version,
                        git_sha=git_sha,
                        working_tree_status=str(tree_info["status"]),
                        allow_dirty=allow_dirty,
                        config_hash=pb_cfg_hash,
                        code_hash=code_hash,
                        state=preloaded_states.get(pb.account_key) or {"equity_usdt": pb.initial_equity, "open_positions": {}},
                        macro_regime=macro["regime"],
                        errors=pb_err,
                        exc=exc,
                    )

            outbox_stats = reporter.get_outbox_stats()
            reporter.flush_pending(dry_run=not outbox_stats["configured"])
        finally:
            db.close()

    exit_code = _resolve_cli_exit_code({"has_failures": bool(failed_playbooks), "playbooks": playbook_summaries})
    return {
        "mode": "MULTI_PLAYBOOK_PAPER",
        "scanned_at_utc": now_iso,
        "macro_regime": macro["regime"],
        "playbooks": playbook_summaries,
        "primary": primary_summary,
        "has_failures": bool(failed_playbooks),
        "failed_playbooks": failed_playbooks,
        "exchange_filters_provenance": market_bundle["filter_provenance"],
        "exit_code": exit_code,
    }


def _resolve_cli_exit_code(summary: dict[str, Any]) -> int:
    """Enforce deterministic CLI exit precedence: 1 > 5 > 4 > 0."""
    if summary.get("has_failures"):
        return 1
    codes: list[int] = []
    if summary.get("exit_code") is not None:
        codes.append(int(summary["exit_code"]))
    if summary.get("gap_exceeded"):
        codes.append(5)
    if summary.get("degraded_data"):
        codes.append(4)
    for pb_sum in (summary.get("playbooks") or {}).values():
        if not isinstance(pb_sum, dict):
            continue
        if pb_sum.get("failed"):
            codes.append(1)
        if pb_sum.get("exit_code") is not None:
            codes.append(int(pb_sum["exit_code"]))
        if pb_sum.get("gap_exceeded"):
            codes.append(5)
        if pb_sum.get("degraded_data"):
            codes.append(4)
    for rank in (1, 5, 4):
        if rank in codes:
            return rank
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Run one 4H PAPER cycle")
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Development override: allow execution on a dirty or untracked git working tree.",
    )
    parser.add_argument("--days-warmup", type=int, default=35)
    parser.add_argument(
        "--profile",
        type=str,
        default=None,
        help=f"Strategy profile (default: BTCPERP_PROFILE or {ACTIVE_PAPER_PROFILE})",
    )
    parser.add_argument(
        "--all-playbooks",
        action="store_true",
        help="Evaluate all enabled playbooks in config/playbooks.yaml in a single fetch pass.",
    )
    parser.add_argument("--lock-timeout", type=float, default=5.0, help="Mutex lock wait timeout in seconds")
    args = parser.parse_args()

    try:
        if args.all_playbooks:
            summary = run_all_playbooks_cycle(
                days_warmup=args.days_warmup,
                allow_dirty=args.allow_dirty,
                lock_timeout_sec=args.lock_timeout,
            )
        else:
            summary = run_paper_cycle(
                days_warmup=args.days_warmup,
                allow_dirty=args.allow_dirty,
                profile_name=args.profile,
                lock_timeout_sec=args.lock_timeout,
            )
    except DirtyWorkingTreeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    except LockAcquisitionError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(3) from exc
    except Exception as exc:
        print(f"ERROR: {_sanitize_error_str(f'{type(exc).__name__}: {exc}')}", file=sys.stderr)
        raise SystemExit(1) from exc

    print(json.dumps(summary, indent=2))
    exit_code = _resolve_cli_exit_code(summary)
    if exit_code != 0:
        print(
            f"ERROR: Paper cycle exited with code {exit_code} (failed={summary.get('failed_playbooks', [])})",
            file=sys.stderr,
        )
        raise SystemExit(exit_code)


if __name__ == "__main__":
    main()
