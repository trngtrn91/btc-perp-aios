import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { NextResponse } from "next/server";

const PROJECT_ROOT = path.resolve(process.cwd(), "..");

export async function POST() {
  const run = spawnSync("python", ["-m", "engine.execution.paper_loop", "--lock-timeout", "2"], {
    cwd: PROJECT_ROOT,
    encoding: "utf8",
    timeout: 90_000,
  });

  if (run.status === 3) {
    return NextResponse.json(
      { error: run.stderr || "PAPER scan already running", locked: true },
      { status: 409 },
    );
  }

  if (run.status === 2) {
    return NextResponse.json(
      { error: run.stderr || "Refused on dirty working tree", dirtyTree: true },
      { status: 409 },
    );
  }

  if (run.status !== 0) {
    return NextResponse.json(
      { error: run.stderr || run.stdout || "PAPER scan failed" },
      { status: 500 },
    );
  }

  // Also refresh cross-exchange positioning cache (best-effort)
  spawnSync("python", ["-m", "engine.cli", "positioning"], {
    cwd: PROJECT_ROOT,
    encoding: "utf8",
    timeout: 20_000,
  });

  const read = (p: string) => (fs.existsSync(p) ? JSON.parse(fs.readFileSync(p, "utf8")) : null);
  return NextResponse.json({
    ok: true,
    paperState: read(path.join(PROJECT_ROOT, "data", "paper_state.json")),
    paperScan: read(path.join(PROJECT_ROOT, "data", "cache", "paper_scan_latest.json")),
    macro: read(path.join(PROJECT_ROOT, "data", "cache", "macro_regime.json")),
    positioning: read(path.join(PROJECT_ROOT, "data", "cache", "positioning_state.json")),
  });
}
