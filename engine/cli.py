from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from engine.backtest.runner import run_backtest
from engine.backtest.walk_forward import run_ablation_suite
from engine.features.strategies import STRATEGY_META
from engine.providers.binance_rest import load_or_download_dataset
from engine.providers.multi_exchange import fetch_multi_exchange_positioning
from engine.storage.db import StateDB

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
CONFIG_PATH = ROOT / "config" / "default.json"


def cmd_backtest(args: argparse.Namespace) -> None:
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    if args.risk_pct is not None:
        config["risk_pct_equity"] = args.risk_pct
    if args.min_confluences is not None:
        config["min_confluences"] = args.min_confluences
    if args.min_sl_pct is not None:
        config["min_sl_pct"] = args.min_sl_pct

    strategy_id = args.strategy
    if strategy_id not in STRATEGY_META:
        raise SystemExit(f"Unknown strategy: {strategy_id}")

    # Load 1h dataset (for Strategies B & C) and 15m dataset (for Strategy A)
    ds_by_tf = {}
    for sid, meta in STRATEGY_META.items():
        tf = meta["timeframe"]
        if tf not in ds_by_tf:
            # Cap 15m comparison lookback at 60d to keep downloads snappy; 1h runs full requested days
            tf_days = min(args.days, 60) if tf == "15m" else args.days
            ds_by_tf[tf] = load_or_download_dataset(
                DATA_DIR, symbol=config["symbol"], days=tf_days, interval=tf, refresh=args.refresh
            )

    active_tf = STRATEGY_META[strategy_id]["timeframe"]
    active_ds = ds_by_tf[active_tf]

    res = run_backtest(
        perp_bars=active_ds["perp_bars"],
        spot_bars=active_ds["spot_bars"],
        perp_4h=active_ds["perp_4h"],
        funding=active_ds["funding"],
        oi_bars=active_ds["oi_bars"],
        config=config,
        strategy_id=strategy_id,
    )
    ablation = run_ablation_suite(
        perp_bars=active_ds["perp_bars"],
        spot_bars=active_ds["spot_bars"],
        perp_4h=active_ds["perp_4h"],
        funding=active_ds["funding"],
        oi_bars=active_ds["oi_bars"],
        config=config,
        strategy_id=strategy_id,
    )

    # Side-by-side comparison across all 3 strategies
    strategy_comparison = []
    for sid, meta in STRATEGY_META.items():
        ds = ds_by_tf[meta["timeframe"]]
        cmp_res = (
            res
            if sid == strategy_id
            else run_backtest(
                perp_bars=ds["perp_bars"],
                spot_bars=ds["spot_bars"],
                perp_4h=ds["perp_4h"],
                funding=ds["funding"],
                oi_bars=ds["oi_bars"],
                config=config,
                strategy_id=sid,
            )
        )
        cm = cmp_res["metrics"]
        strategy_comparison.append(
            {
                "strategy_id": sid,
                "label": meta["label"],
                "timeframe": meta["timeframe"],
                "days": ds["days"],
                "trades_count": cm["trades_count"],
                "win_rate_pct": cm["win_rate_pct"],
                "profit_factor": cm["profit_factor"],
                "avg_net_r": cm["avg_net_r"],
                "net_return_pct": cm["net_return_pct"],
                "max_drawdown_pct": cm["max_drawdown_pct"],
                "promotion_gate_passed": cm["promotion_gate_passed"],
            }
        )

    out_payload = {
        "generated_at_utc": datetime.now(tz=timezone.utc).isoformat(),
        "symbol": config["symbol"],
        "days": active_ds["days"],
        "bars_count": len(active_ds["perp_bars"]),
        "bars_15m": len(active_ds["perp_bars"]),
        "config": config,
        **res,
        "ablation": ablation,
        "strategy_comparison": strategy_comparison,
    }

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "latest_backtest.json").write_text(
        json.dumps(out_payload, indent=2), encoding="utf-8"
    )

    db = StateDB(DATA_DIR / "state.sqlite")
    try:
        db.replace_backtest_trades(res["trades"])
    finally:
        db.close()

    for row in strategy_comparison:
        marker = "*" if row["strategy_id"] == strategy_id else " "
        print(
            f"{marker} {row['label']} ({row['days']}d {row['timeframe']}): "
            f"trades={row['trades_count']} win={row['win_rate_pct']}% PF={row['profit_factor']} "
            f"net={row['net_return_pct']}% avgR={row['avg_net_r']} maxDD={row['max_drawdown_pct']}% "
            f"gate={'PASS' if row['promotion_gate_passed'] else 'HOLD'}"
        )


def cmd_positioning(_args: argparse.Namespace) -> None:
    snap = fetch_multi_exchange_positioning()
    cache_dir = DATA_DIR / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    (cache_dir / "positioning_state.json").write_text(
        json.dumps(snap, indent=2), encoding="utf-8"
    )
    print(json.dumps(snap))


def main() -> None:
    parser = argparse.ArgumentParser(prog="btc-perp-aios")
    sub = parser.add_subparsers(dest="command", required=True)

    bt = sub.add_parser("backtest", help="Download Binance data & run zero-lookahead backtest + comparison")
    bt.add_argument("--days", type=int, default=180)
    bt.add_argument(
        "--strategy",
        type=str,
        default="trend_breakout_1h",
        choices=list(STRATEGY_META.keys()),
    )
    bt.add_argument("--risk-pct", type=float, default=None)
    bt.add_argument("--min-confluences", type=int, default=None)
    bt.add_argument("--min-sl-pct", type=float, default=None)
    bt.add_argument("--refresh", action="store_true")
    bt.set_defaults(func=cmd_backtest)

    pos = sub.add_parser("positioning", help="Fetch $0 multi-exchange positioning snapshot")
    pos.set_defaults(func=cmd_positioning)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
