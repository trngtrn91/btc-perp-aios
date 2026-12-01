import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { NextResponse } from "next/server";

const PROJECT_ROOT = path.resolve(process.cwd(), "..");

export async function POST(req: Request) {
  const body = await req.json().catch(() => ({}));
  const maxConcurrent = Math.min(6, Math.max(1, Number(body.max_concurrent ?? 3)));
  const maxPerWeek = Math.min(10, Math.max(1, Number(body.max_per_week ?? 5)));
  const riskPct = Math.min(2.0, Math.max(0.25, Number(body.risk_pct ?? 1.0)));

  const run = spawnSync(
    "python",
    [
      "-m",
      "engine.backtest.basket_4h",
      "--max-concurrent",
      String(maxConcurrent),
      "--max-per-week",
      String(maxPerWeek),
      "--risk-pct",
      String(riskPct),
      "--lock-timeout",
      "2",
    ],
    { cwd: PROJECT_ROOT, encoding: "utf8", timeout: 120_000 },
  );

  if (run.status === 3) {
    return NextResponse.json(
      { error: run.stderr || "Basket backtest already running", locked: true },
      { status: 409 },
    );
  }

  if (run.status !== 0) {
    return NextResponse.json(
      { error: run.stderr || run.stdout || "Basket backtest failed" },
      { status: 500 },
    );
  }

  const basket = JSON.parse(
    fs.readFileSync(path.join(PROJECT_ROOT, "data", "basket_8coin_4h_365d.json"), "utf8"),
  );
  const macro = JSON.parse(
    fs.readFileSync(path.join(PROJECT_ROOT, "data", "cache", "macro_regime.json"), "utf8"),
  );
  return NextResponse.json({ ok: true, basket, macro });
}
