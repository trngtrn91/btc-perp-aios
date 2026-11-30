import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { NextResponse } from "next/server";

const PROJECT_ROOT = path.resolve(process.cwd(), "..");

export async function POST(req: Request) {
  const body = await req.json().catch(() => ({}));
  const days = Math.min(365, Math.max(7, Number(body.days ?? 180)));
  const minConfluences = Math.min(4, Math.max(0, Number(body.min_confluences ?? 1)));
  const riskPct = Math.min(2.0, Math.max(0.25, Number(body.risk_pct ?? 1.0)));
  const allowedStrategies = [
    "trend_breakout_1h",
    "funding_exhaustion_1h",
    "sweep_reclaim_15m",
  ];
  const strategy = allowedStrategies.includes(String(body.strategy))
    ? String(body.strategy)
    : "trend_breakout_1h";

  const args = [
    "-m",
    "engine.cli",
    "backtest",
    "--days",
    String(days),
    "--strategy",
    strategy,
    "--min-confluences",
    String(minConfluences),
    "--risk-pct",
    String(riskPct),
  ];

  const run = spawnSync("python", args, {
    cwd: PROJECT_ROOT,
    encoding: "utf8",
    timeout: 120_000,
  });

  if (run.status !== 0) {
    return NextResponse.json(
      { error: run.stderr || run.stdout || "Backtest failed" },
      { status: 500 },
    );
  }

  const backtestPath = path.join(PROJECT_ROOT, "data", "latest_backtest.json");
  const backtest = JSON.parse(fs.readFileSync(backtestPath, "utf8"));
  return NextResponse.json({ ok: true, backtest });
}
