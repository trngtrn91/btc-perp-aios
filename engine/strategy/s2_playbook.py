from __future__ import annotations

import math
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Any

from engine.backtest.basket_4h import PRIORITY_MAJORS, _causal_vp_va
from engine.execution.circuit_breaker import CircuitBreaker
from engine.features.causal_smc import (
    compute_causal_atr_pct,
    compute_ema_series,
    compute_stoch_rsi_kd,
)
from engine.features.strategies import _funding_zscore
from engine.providers.binance_rest import DEFAULT_EXCHANGE_FILTERS
from engine.reporting.sheets_reporter import SheetsReporter
from engine.strategy.execution_realism import (
    FUNDING_DEVIATION_MS,
    candidate_enabled,
    candidate_funding_blocked,
    candidate_mtm_equity,
    candidate_open_position,
    candidate_risk_blocked,
    manage_candidate_position,
)
from engine.strategy.h1_risk import compute_mtm_equity
from engine.strategy.playbooks import PlaybookConfig

DEFAULT_MAX_ENTRY_BAR_AGE_SEC = 900.0
DEFAULT_MAX_ADVERSE_DRIFT_BPS = 65.0
SOAK_WARN_MTM_DD_PCT = 18.0


def _iso_week_key(ts_ms: int) -> str:
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    iso = dt.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def compute_s2_leverage(
    sl_dist: float,
    entry: float,
    *,
    max_leverage: int = 8,
    liq_buffer_mult: float = 1.8,
    maintenance_margin_rate: float = 0.004,
) -> tuple[float, float]:
    """
    Isolated leverage formula from approved S2 spec:
      lev = clamp(floor(1 / (liq_buffer_mult * sl_frac)), 1, max_leverage)
    """
    if entry <= 0.0 or sl_dist <= 0.0:
        return 1.0, 99.0
    sl_frac = max(0.005, sl_dist / entry)
    raw_lev = int(math.floor(1.0 / (float(liq_buffer_mult) * sl_frac)))
    lev = float(max(1, min(int(max_leverage), raw_lev)))
    est_liq_pct = max(1.0, ((1.0 / lev) - maintenance_margin_rate) * 100.0)
    return lev, round(est_liq_pct, 2)


def floor_qty_to_exchange_filters(
    raw_qty: float,
    price: float,
    sym_filter: dict[str, Any] | None,
) -> tuple[float, str | None]:
    """
    Strictly floor `raw_qty` down to exchange `stepSize` using exact Decimal arithmetic.
    Rejects if floored `qty < minQty` or `floored_qty * price < minNotional`.
    Never rounds risk upward.
    """
    if not math.isfinite(raw_qty) or raw_qty <= 0.0 or not math.isfinite(price) or price <= 0.0:
        return 0.0, "NON_POSITIVE_QTY_OR_PRICE"
    flt = sym_filter or {"stepSize": "0.001", "minQty": "0.001", "minNotional": 5.0}
    step = Decimal(str(flt.get("stepSize") or "0.001"))
    min_qty = Decimal(str(flt.get("minQty") or "0.001"))
    min_notional = float(flt.get("minNotional") or 5.0)
    if step <= Decimal("0"):
        return 0.0, "INVALID_STEP_SIZE"

    d_raw = Decimal(str(raw_qty))
    floored = (d_raw / step).to_integral_value(rounding=ROUND_DOWN) * step
    if floored <= Decimal("0") or floored < min_qty:
        return 0.0, "BELOW_MIN_QTY"
    if float(floored) * price < min_notional:
        return 0.0, "BELOW_MIN_NOTIONAL"
    return float(floored), None


def evaluate_soak_guard(
    mtm_dd_pct: float,
    liquidations_count: int,
    *,
    kill_mtm_dd_pct: float | None = 25.0,
    kill_liq_max: int | None = 0,
) -> tuple[str, str | None]:
    """Evaluate paper soak health (`PASS` | `WARN` | `KILL_TRIGGERED`)."""
    if kill_liq_max is not None and int(liquidations_count) > int(kill_liq_max):
        return "KILL_TRIGGERED", f"LIQUIDATIONS_{liquidations_count}>{kill_liq_max}"
    if kill_mtm_dd_pct is not None and float(mtm_dd_pct) >= float(kill_mtm_dd_pct):
        return "KILL_TRIGGERED", f"MTM_DD_{mtm_dd_pct:.2f}%>={kill_mtm_dd_pct:.2f}%"
    if float(mtm_dd_pct) >= SOAK_WARN_MTM_DD_PCT:
        return "WARN", f"MTM_DD_{mtm_dd_pct:.2f}%>={SOAK_WARN_MTM_DD_PCT:.1f}%"
    return "PASS", None


def _adverse_quote_drift_bps(
    close_t: float,
    book_ticker: dict[str, float] | None,
    direction: str,
) -> float | None:
    if not book_ticker or close_t <= 0.0:
        return None
    if direction == "LONG":
        ask = float(book_ticker.get("ask_price") or 0.0)
        return ((ask - close_t) / close_t) * 10000.0 if ask > 0.0 else None
    bid = float(book_ticker.get("bid_price") or 0.0)
    return ((close_t - bid) / close_t) * 10000.0 if bid > 0.0 else None


def _manage_s2_position(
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
    fee_rt: float,
    slip_one_way: float,
    sym_filter: dict[str, Any] | None,
    enforce_filters: bool,
    filter_skips: dict[str, int],
    strategy_version: str,
    pyramid_fills: list[dict[str, Any]] | None = None,
    bar_flags_out: dict[str, Any] | None = None,
) -> None:
    b = perp[idx]
    sym = str(pos["symbol"])
    is_long = pos["direction"] == "LONG"

    # 1. Pyramid Leg-2 check at +1.0R (floored cleanly to exchange stepSize / minNotional)
    filled_leg_on_bar = False
    for leg in pos.get("pending_legs", []):
        if not leg["filled"]:
            triggered = (is_long and b.high >= leg["px"]) or ((not is_long) and b.low <= leg["px"])
            if triggered:
                leg["filled"] = True
                raw_leg_qty = float(leg["qty"])
                if enforce_filters:
                    leg_qty, skip_reason = floor_qty_to_exchange_filters(raw_leg_qty, float(leg["px"]), sym_filter)
                    if skip_reason is not None or leg_qty <= 0.0:
                        filter_skips[sym] = filter_skips.get(sym, 0) + 1
                        continue
                else:
                    leg_qty = raw_leg_qty
                filled_leg_on_bar = True
                new_qty = pos["qty"] + leg_qty
                pos["entry"] = (pos["entry"] * pos["qty"] + leg["px"] * leg_qty) / new_qty
                pos["qty"] = new_qty
                pos["notional"] += leg_qty * leg["px"]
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

    # 2. Exact 8H funding accrual
    prev_ms = prev_seen_ms if prev_seen_ms > 0 else (perp[idx - 1].close_time_ms if idx >= 1 else 0)
    for fp in funding:
        if prev_ms < fp.funding_time_ms <= b.close_time_ms:
            pay = (pos["qty"] * b.close) * fp.funding_rate
            pos["funding_pnl"] += -pay if is_long else pay
            pos["funding_cursor_ms"] = max(pos.get("funding_cursor_ms", 0), fp.funding_time_ms)

    # 3. Isolated liquidation check (before trailing stop) then 3.0x ATR Chandelier trail
    hit_reason: str | None = None
    exit_px = b.close
    stop_px = float(pos["trail_stop"])
    est_liq = float(pos.get("est_liq_price", 0.0) or 0.0)
    if est_liq > 0.0 and ((is_long and b.low <= est_liq) or ((not is_long) and b.high >= est_liq)):
        hit_reason = "LIQUIDATION"
        exit_px = est_liq
        state["liquidations_count"] = int(state.get("liquidations_count", 0) or 0) + 1
    elif is_long:
        if b.low <= pos["trail_stop"]:
            hit_reason = "TRAIL_STOP"
            exit_px = pos["trail_stop"] * (1.0 - slip_one_way)
        else:
            pos["extreme"] = max(pos["extreme"], b.high)
            cur_atr = b.close * (compute_causal_atr_pct(perp, idx, 14) / 100.0)
            pos["trail_stop"] = max(pos["trail_stop"], pos["extreme"] - max(b.close * 0.015, cur_atr * 3.0))
    else:
        if b.high >= pos["trail_stop"]:
            hit_reason = "TRAIL_STOP"
            exit_px = pos["trail_stop"] * (1.0 + slip_one_way)
        else:
            pos["extreme"] = min(pos["extreme"], b.low)
            cur_atr = b.close * (compute_causal_atr_pct(perp, idx, 14) / 100.0)
            pos["trail_stop"] = min(pos["trail_stop"], pos["extreme"] + max(b.close * 0.015, cur_atr * 3.0))

    if bar_flags_out is not None:
        ambiguous = bool(filled_leg_on_bar and hit_reason is not None)
        is_trail = hit_reason == "TRAIL_STOP"
        gap = bool(is_trail and ((is_long and b.open < stop_px) or ((not is_long) and b.open > stop_px)))
        open_delta_bps = round(((b.open - stop_px) / stop_px) * 10000.0, 2) if (is_trail and stop_px > 0.0) else None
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

    if hit_reason is not None:
        gross = (exit_px - pos["entry"]) * pos["qty"] if is_long else (pos["entry"] - exit_px) * pos["qty"]
        fees = pos["notional"] * fee_rt
        net = gross - fees + pos["funding_pnl"]
        net_r = net / pos["risk_usdt"] if pos["risk_usdt"] > 0 else 0.0
        eq_before = float(state["equity_usdt"])
        state["equity_usdt"] = round(eq_before + net, 2)
        state["closed_count"] = int(state.get("closed_count", 0)) + 1
        cb.record_trade_result(b.close_time_ms, eq_before, net)

        closed_rec = {
            "trade_id": f"{strategy_version}_{state['closed_count']:04d}",
            "mode": "PAPER",
            "strategy_version": pos.get("strategy_version", strategy_version),
            "git_sha": pos.get("git_sha", state.get("version_identity", {}).get("git_sha", "untracked")),
            "code_hash": pos.get("code_hash", state.get("version_identity", {}).get("code_hash", "")),
            "config_hash": pos.get("config_hash", state.get("version_identity", {}).get("config_hash", "")),
            "sleeve": "CTA",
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
            "exit_reason": hit_reason,
        }
        reporter.enqueue_trade(closed_rec, account_key=cb.account_key or strategy_version)
        state.setdefault("closed_trades", []).append(closed_rec)
        closed_now.append(closed_rec)
        del state["open_positions"][pos_key]


def process_s2_bar_cycle(
    *,
    state: dict[str, Any],
    cb: CircuitBreaker,
    reporter: SheetsReporter,
    playbook: PlaybookConfig,
    symbol_datasets: dict[str, dict[str, Any]],
    exchange_filters: dict[str, dict[str, Any]] | None,
    macro: dict[str, Any],
    version_identity: dict[str, Any],
    now_utc: datetime,
    live_tickers: dict[str, dict[str, float]] | None = None,
    book_tickers: dict[str, dict[str, float]] | None = None,
    max_entry_bar_age_sec: float | None = DEFAULT_MAX_ENTRY_BAR_AGE_SEC,
    max_adverse_drift_bps: float | None = DEFAULT_MAX_ADVERSE_DRIFT_BPS,
    allow_entries: bool = True,
    entries_blocked_reason: str = "CATCHUP_ENTRIES_SUPPRESSED",
    target_close_ms: int | None = None,
    historical_funding: bool = False,
    funding_degraded: bool = False,
) -> dict[str, Any]:
    """Two-phase 4H bar cycle for `cta-s2-500` ($500 small-equity S2 playbook)."""
    live_tickers = live_tickers or {}
    book_tickers = book_tickers or {}
    filters_map = exchange_filters or DEFAULT_EXCHANGE_FILTERS
    new_entries: list[dict[str, Any]] = []
    closed_now: list[dict[str, Any]] = []
    pyramid_fills: list[dict[str, Any]] = []
    diagnostics: dict[str, dict[str, Any]] = {}
    telemetry_rows: list[dict[str, Any]] = []
    entry_dirs_by_sym: dict[str, str] = {}
    filter_skips: dict[str, int] = dict(state.get("filter_skips_total") or {})
    cycle_filter_skips: dict[str, int] = {}

    git_sha = str(version_identity.get("git_sha", "untracked"))
    code_hash = str(version_identity.get("code_hash", ""))
    config_hash = str(version_identity.get("config_hash", ""))
    strategy_version = playbook.account_key
    candidate = candidate_enabled(version_identity)
    if candidate and not math.isfinite(state["equity_usdt"]):
        raise ValueError("Non-finite PAPER equity")
    fee_rt = playbook.fee_rt
    slip_one_way = playbook.slip_one_way
    liq_mult = playbook.liq_buffer_mult or 1.8
    w1 = playbook.pyramid_weights[0]
    w2 = playbook.pyramid_weights[1] if len(playbook.pyramid_weights) > 1 else 0.0
    leg2_r = playbook.leg2_trigger_r or 1.0

    # Phase 0: Precompute strictly causal features
    frames: dict[str, dict[str, Any]] = {}
    for sym in playbook.universe:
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
        stored_wm = int((state.get("last_bar_ms_by_symbol") or {}).get(sym, 0) or 0)
        if stored_wm > 0:
            prev_seen_ms = stored_wm
        else:
            open_ms = [
                int(p.get("opened_at_ms", 0) or 0)
                for p in (state.get("open_positions") or {}).values()
                if str(p.get("symbol", "")) == sym and int(p.get("opened_at_ms", 0) or 0) > 0
            ]
            prev_seen_ms = min(open_ms) if open_ms else 0

        closes = [c.close for c in perp]
        ema50_d = compute_ema_series(closes, 50)[idx]
        ema150_d = compute_ema_series(closes, 150)[idx]
        stoch_k_series, _ = compute_stoch_rsi_kd(closes)
        stoch_k_now = stoch_k_series[idx]
        stoch_k_prev = stoch_k_series[idx - 1]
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
            "hi_d": hi_d,
            "lo_d": lo_d,
            "vol_ratio_d": vol_ratio_d,
            "vah_d": vah_d,
            "val_d": val_d,
            "si_d": si_d,
            "atr": atr,
            "pinned_long": stoch_k_now >= 95.0 and stoch_k_prev >= 95.0,
            "pinned_short": stoch_k_now <= 5.0 and stoch_k_prev <= 5.0,
        }

    cycle_eval_ms = (
        max(f["bar"].close_time_ms for f in frames.values())
        if frames
        else int(now_utc.timestamp() * 1000)
    )

    # Phase 1: Settle open positions on new closed bars before scanning entries
    funding_blocked = candidate and (
        funding_degraded or (not historical_funding and candidate_funding_blocked(state, frames))
    )
    bar_flags: dict[str, Any] = {"ambiguous_count": 0, "by_symbol": {}}
    for sym in playbook.universe:
        fr = frames.get(sym)
        if fr is None or fr["bar"].close_time_ms <= fr["prev_seen_ms"]:
            continue
        pos = state.get("open_positions", {}).get(sym)
        if pos is not None and int(fr["bar"].close_time_ms) > max(fr["prev_seen_ms"], int(pos.get("opened_at_ms", 0) or 0)):
            if candidate:
                equity_before = state["equity_usdt"]

                def filter_add(price: float, quantity: float) -> float:
                    filled, reason = floor_qty_to_exchange_filters(quantity, price, filters_map.get(sym))
                    if reason is not None:
                        cycle_filter_skips[sym] = cycle_filter_skips.get(sym, 0) + 1
                    return filled

                closed = manage_candidate_position(
                    state, sym, fr["perp"], fr["idx"], fr["funding"], fr["prev_seen_ms"],
                    account_key=cb.account_key, fee_rt=fee_rt, slip=slip_one_way,
                    pyramid_fills=pyramid_fills, bar_flags=bar_flags,
                    filter_quantity=filter_add if playbook.enforce_exchange_filters else None,
                    historical_funding=historical_funding, funding_blocked=funding_blocked,
                )
                if closed is not None:
                    cb.record_trade_result(fr["bar"].close_time_ms, equity_before, closed["net_pnl"])
                    reporter.enqueue_trade(closed, account_key=cb.account_key)
                    state.setdefault("closed_trades", []).append(closed)
                    closed_now.append(closed)
            else:
                _manage_s2_position(
                    sym,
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
                    sym_filter=filters_map.get(sym),
                    enforce_filters=playbook.enforce_exchange_filters,
                    filter_skips=cycle_filter_skips,
                    strategy_version=strategy_version,
                    pyramid_fills=pyramid_fills,
                    bar_flags_out=bar_flags,
                )

    # Evaluate MTM drawdown & Soak Guard (fail-closed: never fall back to stale entry price)
    mark_prices = {sym: float(fr["bar"].close) for sym, fr in frames.items()}
    tickers = live_tickers or {}
    missing_open_mark = False
    for pos in state.get("open_positions", {}).values():
        s = str(pos["symbol"])
        if s in mark_prices:
            continue
        fallback_px = float((tickers.get(s) or {}).get("last_price") or 0.0)
        if fallback_px > 0.0:
            mark_prices[s] = fallback_px
        else:
            missing_open_mark = True
            break
    if missing_open_mark:
        mtm_equity = float(state["equity_usdt"])
        prev_peak = float(state.get("peak_mtm_equity", mtm_equity))
        mtm_dd_pct = float(state.get("mtm_dd_pct", 0.0))
        state["peak_mtm_equity"] = prev_peak
        state["mtm_dd_pct"] = mtm_dd_pct
    else:
        mtm_equity = (
            candidate_mtm_equity(state, mark_prices, fee_rt) if candidate
            else compute_mtm_equity(float(state["equity_usdt"]), state.get("open_positions", {}), mark_prices, fee_rt)
        )
        prev_peak = float(state.get("peak_mtm_equity", state["equity_usdt"]))
        peak_mtm = max(prev_peak, mtm_equity)
        mtm_dd_pct = max(0.0, ((peak_mtm - mtm_equity) / peak_mtm) * 100.0) if peak_mtm > 0.0 else 0.0
        state["peak_mtm_equity"] = peak_mtm if candidate else round(peak_mtm, 2)
        state["mtm_dd_pct"] = mtm_dd_pct if candidate else round(mtm_dd_pct, 4)
    state["active_risk_pct"] = playbook.risk_pct
    closed_liqs = sum(
        1
        for t in state.get("closed_trades", [])
        if str(t.get("exit_reason", "")).upper() == "LIQUIDATION"
    )
    liq_count = max(int(state.get("liquidations_count", 0) or 0), closed_liqs)
    state["liquidations_count"] = liq_count
    soak_status, soak_reason = evaluate_soak_guard(
        mtm_dd_pct,
        liq_count,
        kill_mtm_dd_pct=playbook.soak_kill_mtm_dd_pct,
        kill_liq_max=playbook.soak_kill_liq_max,
    )

    # Phase 2: Entry scans (gated by CB, Macro Halt, Soak Kill, Stale Bar, Adverse Drift, & Exchange Filters)
    if candidate and (funding_blocked or candidate_risk_blocked(state)):
        allow_entries = False
        entries_blocked_reason = "DEGRADED_FUNDING" if funding_blocked else "INSUFFICIENT_EXECUTION_STATE"
    entry_rejections = {
        sym: entries_blocked_reason for sym, fr in frames.items()
        if not allow_entries and fr["bar"].close_time_ms > fr["prev_seen_ms"]
        and sym not in state["open_positions"]
    }
    for sym in (playbook.universe if allow_entries else ()):
        fr = frames.get(sym)
        if fr is None or sym in state.get("open_positions", {}):
            continue
        b = fr["bar"]
        if b.close_time_ms <= fr["prev_seen_ms"]:
            continue

        cb_locked_now, _ = cb.is_locked(cycle_eval_ms, state["equity_usdt"])
        first_gate = next((gate for gate, blocked in (
            ("CB_LOCKED", cb_locked_now), ("MACRO_HALT", macro.get("regime") == "HALT"),
            ("SOAK_KILL", soak_status == "KILL_TRIGGERED"),
        ) if blocked), None)
        if first_gate is not None:
            entry_rejections[sym] = first_gate
            continue

        bar_age_sec = (now_utc.timestamp() * 1000.0 - float(b.close_time_ms)) / 1000.0
        if max_entry_bar_age_sec is not None and bar_age_sec > float(max_entry_bar_age_sec):
            entry_rejections[sym] = "STALE_BAR"
            continue

        is_priority = sym in PRIORITY_MAJORS
        open_core = len(state.get("open_positions", {}))
        wk_key = _iso_week_key(b.close_time_ms)
        if open_core >= (4 if is_priority else 3):
            entry_rejections[sym] = "SLOT_LIMIT"
            continue
        if not is_priority and state.get("week_counts", {}).get(wk_key, 0) >= 5:
            entry_rejections[sym] = "WEEKLY_LIMIT"
            continue

        d = (
            "LONG"
            if (b.close > fr["hi_d"] and b.close > b.open)
            else ("SHORT" if (b.close < fr["lo_d"] and b.close < b.open) else None)
        )
        if not d:
            entry_rejections[sym] = "NO_BREAKOUT"
            continue
        is_long = d == "LONG"
        macro_ok = (is_long and fr["ema50_d"] > fr["ema150_d"]) or ((not is_long) and fr["ema50_d"] < fr["ema150_d"])
        outside_va = (b.close > fr["vah_d"]) if is_long else (b.close < fr["val_d"])
        spot_ok = (fr["si_d"] > 0.0) if is_long else (fr["si_d"] < 0.0)
        first_gate = next((gate for gate, passed in (
            ("EMA_TREND", macro_ok), ("LOW_VOLUME", fr["vol_ratio_d"] >= 1.05),
            ("VOLUME_PROFILE", outside_va), ("SPOT_CVD", spot_ok),
            ("STOCH_PINNED", not fr["pinned_long" if is_long else "pinned_short"]),
        ) if not passed), None)
        if first_gate is not None:
            entry_rejections[sym] = first_gate
            continue

        if max_adverse_drift_bps is not None:
            drift_bps = _adverse_quote_drift_bps(b.close, book_tickers.get(sym), d)
            if drift_bps is None or drift_bps > float(max_adverse_drift_bps):
                entry_rejections[sym] = "MISSING_BOOK" if drift_bps is None else "ADVERSE_QUOTE_DRIFT"
                continue

        atr = fr["atr"]
        if atr <= 0.0 or b.close <= 0.0:
            entry_rejections[sym] = "INVALID_ATR_OR_CLOSE"
            continue

        _, fr_z = _funding_zscore(fr["funding"], b.close_time_ms)
        with_crowd = (is_long and fr_z >= 1.5) or ((not is_long) and fr_z <= -1.5)
        rmult = float(macro.get("size_multiplier", 1.0)) * (0.5 if with_crowd else 1.0)
        entry = b.close * (1.0 + slip_one_way if is_long else 1.0 - slip_one_way)
        sl_dist = max(b.close * 0.015, atr * 3.0)
        eq_val = float(state["equity_usdt"])
        risk_usdt = eq_val * (playbook.risk_pct / 100.0) * rmult

        cur_dir_heat = (
            sum(
                float(p["risk_usdt"])
                for p in state.get("open_positions", {}).values()
                if p.get("direction") == d
            )
            / eq_val
            * 100.0
            if eq_val > 0
            else 0.0
        )
        cand_heat = (risk_usdt / eq_val) * 100.0 if eq_val > 0 else 100.0
        if (cur_dir_heat + cand_heat) > playbook.max_same_dir_heat_pct + 1e-9:
            entry_rejections[sym] = "DIRECTIONAL_HEAT_LIMIT"
            continue

        lev, liq_dist_pct = compute_s2_leverage(
            sl_dist,
            entry,
            max_leverage=playbook.max_leverage,
            liq_buffer_mult=liq_mult,
        )
        notional_cap = eq_val * lev
        full_qty = min(risk_usdt / (sl_dist + entry * (fee_rt + 2.0 * slip_one_way)), notional_cap / entry)
        raw_q1 = full_qty * w1
        raw_q2 = full_qty * w2
        sym_flt = filters_map.get(sym)

        if playbook.enforce_exchange_filters:
            q1, skip_reason = floor_qty_to_exchange_filters(raw_q1, entry, sym_flt)
            if skip_reason is not None or q1 <= 0.0:
                cycle_filter_skips[sym] = cycle_filter_skips.get(sym, 0) + 1
                entry_rejections[sym] = "EXCHANGE_FILTER"
                continue
        else:
            q1 = raw_q1

        notional_1 = q1 * entry
        alloc_margin = 0.0 if candidate else sum(
            float(p.get("margin_allocated_usdt", 0.0)) for p in state.get("open_positions", {}).values()
        )
        leg1_margin = notional_1 / lev
        if eq_val <= 0 or (not candidate and alloc_margin + leg1_margin > eq_val * 0.95):
            entry_rejections[sym] = "MARGIN_LIMIT"
            continue

        p2 = entry + leg2_r * sl_dist if is_long else entry - leg2_r * sl_dist
        init_stop = entry - sl_dist if is_long else entry + sl_dist
        est_liq = entry * (1.0 - liq_dist_pct / 100.0) if is_long else entry * (1.0 + liq_dist_pct / 100.0)
        pending = [{"px": round(p2, 6), "qty": round(raw_q2, 6), "filled": False}] if raw_q2 > 0 else []

        pos = {
            "symbol": sym,
            "sleeve": "CTA",
            "tier": "CORE",
            "direction": d,
            "strategy_version": strategy_version,
            "git_sha": git_sha,
            "code_hash": code_hash,
            "config_hash": config_hash,
            "leverage": lev,
            "margin_allocated_usdt": round(leg1_margin, 2),
            "est_liq_price": round(est_liq, 6),
            "opened_at_ms": b.close_time_ms,
            "leg1_entry": round(entry, 6),
            "leg1_qty": round(q1, 6),
            "entry": round(entry, 6),
            "qty": round(q1, 6),
            "notional": round(notional_1, 2),
            "risk_usdt": round(risk_usdt, 2),
            "initial_stop": round(init_stop, 6),
            "trail_stop": round(init_stop, 6),
            "extreme": round(entry, 6),
            "funding_pnl": 0.0,
            "legs_filled": 1,
            "pending_legs": pending,
        }
        if candidate:
            pos.update(leg1_entry=entry, leg1_qty=q1, entry=entry, qty=q1, notional=notional_1,
                       risk_usdt=risk_usdt, initial_stop=init_stop, trail_stop=init_stop, extreme=entry)
            pos["pending_legs"] = [{"px": p2, "qty": raw_q2, "filled": False}] if raw_q2 > 0 else []
            if not candidate_open_position(state, pos, fee_rt):
                entry_rejections[sym] = "ISOLATED_RISK_LIMIT"
                continue
        state.setdefault("open_positions", {})[sym] = pos
        state.setdefault("week_counts", {})[wk_key] = state.get("week_counts", {}).get(wk_key, 0) + 1
        new_entries.append({"symbol": sym, "sleeve": "CTA", "direction": d, "qty": round(q1, 6), "entry": round(entry, 6)})
        entry_dirs_by_sym[sym] = d

    for s, cnt in cycle_filter_skips.items():
        filter_skips[s] = filter_skips.get(s, 0) + cnt
    state["filter_skips_total"] = filter_skips

    # Recompute post-entry MTM snapshot & soak status
    post_missing_mark = missing_open_mark
    for pos in state.get("open_positions", {}).values():
        s = str(pos["symbol"])
        if s in mark_prices:
            continue
        fallback_px = float((tickers.get(s) or {}).get("last_price") or 0.0)
        if fallback_px > 0.0:
            mark_prices[s] = fallback_px
        else:
            post_missing_mark = True
            break
    if post_missing_mark:
        post_mtm = float(state["equity_usdt"])
        post_peak = float(state.get("peak_mtm_equity", post_mtm))
        post_dd = float(state.get("mtm_dd_pct", 0.0))
        state["peak_mtm_equity"] = post_peak
        state["mtm_dd_pct"] = post_dd
    else:
        post_mtm = (
            candidate_mtm_equity(state, mark_prices, fee_rt) if candidate
            else compute_mtm_equity(float(state["equity_usdt"]), state.get("open_positions", {}), mark_prices, fee_rt)
        )
        post_peak = max(float(state.get("peak_mtm_equity", state["equity_usdt"])), post_mtm)
        post_dd = max(0.0, ((post_peak - post_mtm) / post_peak) * 100.0) if post_peak > 0.0 else 0.0
        state["peak_mtm_equity"] = post_peak if candidate else round(post_peak, 2)
        state["mtm_dd_pct"] = post_dd if candidate else round(post_dd, 4)
    soak_status, soak_reason = evaluate_soak_guard(
        post_dd,
        int(state.get("liquidations_count", 0) or 0),
        kill_mtm_dd_pct=playbook.soak_kill_mtm_dd_pct,
        kill_liq_max=playbook.soak_kill_liq_max,
    )

    cb_locked, cb_reason = cb.is_locked(cycle_eval_ms, state["equity_usdt"])
    for sym in playbook.universe:
        fr = frames.get(sym)
        if fr is None:
            continue
        b = fr["bar"]
        prev_wm = int(state.setdefault("last_bar_ms_by_symbol", {}).get(sym, 0) or 0)
        state["last_bar_ms_by_symbol"][sym] = max(prev_wm, int(b.close_time_ms))
        macro_bias_d = "BULL" if fr["ema50_d"] > fr["ema150_d"] else "BEAR"
        va_pos_d = "ABOVE_VAH" if b.close > fr["vah_d"] else ("BELOW_VAL" if b.close < fr["val_d"] else "INSIDE_VA")
        dist_hi_pct = ((fr["hi_d"] - b.close) / b.close) * 100.0 if b.close > 0 else 0.0
        dist_lo_pct = ((b.close - fr["lo_d"]) / b.close) * 100.0 if b.close > 0 else 0.0

        active_pos = state.get("open_positions", {}).get(sym)
        bar_age_sec = (now_utc.timestamp() * 1000.0 - float(b.close_time_ms)) / 1000.0
        bar_stale = max_entry_bar_age_sec is not None and bar_age_sec > float(max_entry_bar_age_sec)
        cand_dir = "LONG" if macro_bias_d == "BULL" else "SHORT"
        drift_bps = _adverse_quote_drift_bps(b.close, book_tickers.get(sym), cand_dir)

        if active_pos:
            block_msg = f"OPEN CTA {active_pos['direction']}"
        elif soak_status == "KILL_TRIGGERED":
            block_msg = f"SOAK_KILL ({soak_reason})"
        elif macro.get("regime") == "HALT":
            block_msg = "MACRO HALT"
        elif cb_locked:
            block_msg = "KILL-SWITCH LOCKED"
        elif bar_stale:
            block_msg = f"STALE_BAR_MISSED_CLOSE ({int(bar_age_sec // 60)}m old)"
        elif not allow_entries:
            block_msg = entries_blocked_reason
        elif cycle_filter_skips.get(sym, 0) > 0:
            block_msg = "EXCHANGE_FILTER_SKIP"
        elif max_adverse_drift_bps is not None and drift_bps is None:
            block_msg = "MISSING_LIVE_BOOK_TICKER_SKIP"
        elif max_adverse_drift_bps is not None and drift_bps is not None and drift_bps > float(max_adverse_drift_bps):
            block_msg = f"ADVERSE_QUOTE_DRIFT_SKIP (+{drift_bps:.1f}bps)"
        elif macro_bias_d == "BULL" and b.close <= fr["hi_d"]:
            block_msg = f"Need +{dist_hi_pct:.2f}% to 4d High"
        elif macro_bias_d == "BEAR" and b.close >= fr["lo_d"]:
            block_msg = f"Need -{dist_lo_pct:.2f}% to 4d Low"
        elif fr["vol_ratio_d"] < 1.05:
            block_msg = f"Low vol ({fr['vol_ratio_d']:.2f}x < 1.05x)"
        else:
            block_msg = "READY / MONITORED"

        live_px = float((live_tickers.get(sym) or {}).get("last_price") or b.close)
        upnl = None
        if active_pos:
            upnl = round(
                (live_px - active_pos["entry"]) * active_pos["qty"]
                if active_pos["direction"] == "LONG"
                else (active_pos["entry"] - live_px) * active_pos["qty"],
                2,
            )

        sym_flags = bar_flags["by_symbol"].get(sym, {})
        diagnostics[sym] = {
            "live_price": round(live_px, 6),
            "close": round(b.close, 6),
            "macro_bias": macro_bias_d,
            "stoch_rsi_k": round(fr["stoch_k_now"], 1),
            "vol_ratio": round(fr["vol_ratio_d"], 2),
            "va_position": va_pos_d,
            "spot_cvd": round(fr["si_d"], 3),
            "unrealized_pnl_usdt": upnl,
            "blocking_reason": block_msg,
            "bar_close_ms": b.close_time_ms,
            "ambiguous_same_bar_add_stop": bool(sym_flags.get("ambiguous_same_bar_add_stop", False)),
            "gap_through_stop": bool(sym_flags.get("gap_through_stop", False)),
            "open_vs_stop_delta_bps": sym_flags.get("open_vs_stop_delta_bps"),
        }

        bt = book_tickers.get(sym)
        if bt:
            bid = float(bt.get("bid_price") or 0.0)
            ask = float(bt.get("ask_price") or 0.0)
            mid = float(bt.get("mid_price") or 0.0) or ((bid + ask) / 2.0 if bid > 0 and ask > 0 else 0.0)
            t_dir = entry_dirs_by_sym.get(sym) or cand_dir
            sf = _adverse_quote_drift_bps(b.close, bt, t_dir)
            telemetry_rows.append(
                {
                    "account_key": playbook.account_key,
                    "scanned_at_utc": now_utc.isoformat(),
                    "symbol": sym,
                    "bar_close_ms": b.close_time_ms,
                    "event_type": "ENTRY" if sym in entry_dirs_by_sym else "SCAN",
                    "direction": t_dir,
                    "close_t": round(b.close, 6),
                    "best_bid": round(bid, 6) if bid > 0 else None,
                    "best_ask": round(ask, 6) if ask > 0 else None,
                    "mid_price": round(mid, 6) if mid > 0 else None,
                    "spread_bps": round(((ask - bid) / mid) * 10000.0, 3) if mid > 0 else None,
                    "implementation_shortfall_bps": round(sf, 3) if sf is not None else None,
                    "strategy_version": strategy_version,
                }
            )

    if candidate:
        for sym, diag in diagnostics.items():
            evidence = bar_flags["by_symbol"].get(sym, {}).get("execution_evidence", {})
            if sym in state["open_positions"]:
                evidence = evidence | {"exposure": state["open_positions"][sym].get("exposure")}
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
        "mtm_equity_usdt": post_mtm if candidate else round(post_mtm, 2),
        "peak_mtm_equity": state["peak_mtm_equity"],
        "mtm_dd_pct": state["mtm_dd_pct"],
        "soak_status": soak_status,
        "soak_reason": soak_reason,
        "liquidations_count": int(state.get("liquidations_count", 0) or 0),
        "filter_skips": cycle_filter_skips,
        "cycle_eval_ms": cycle_eval_ms,
        "ambiguous_count": int(bar_flags["ambiguous_count"]),
        "funding_blocked": funding_blocked,
        "entry_rejections": entry_rejections,
    }
