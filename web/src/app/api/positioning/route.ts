import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { NextResponse } from "next/server";

const PROJECT_ROOT = path.resolve(process.cwd(), "..");

export async function POST() {
  const run = spawnSync("python", ["-m", "engine.cli", "positioning"], {
    cwd: PROJECT_ROOT,
    encoding: "utf8",
    timeout: 25_000,
  });

  if (run.status !== 0) {
    return NextResponse.json(
      { error: run.stderr || run.stdout || "Positioning fetch failed" },
      { status: 500 },
    );
  }

  const posPath = path.join(PROJECT_ROOT, "data", "cache", "positioning_state.json");
  const positioning = JSON.parse(fs.readFileSync(posPath, "utf8"));
  return NextResponse.json({ ok: true, positioning });
}
