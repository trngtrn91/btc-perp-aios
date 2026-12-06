import { spawnSync } from "node:child_process";
import { PROJECT_ROOT } from "@/lib/advisorDb";
import { readJsonWithFallback } from "@/lib/stateDb";
import { NextResponse } from "next/server";

export async function POST() {
  const run = spawnSync(
    "python",
    ["-m", "engine.execution.paper_loop", "--all-playbooks", "--lock-timeout", "2"],
    {
      cwd: PROJECT_ROOT,
      encoding: "utf8",
      timeout: 90_000,
    },
  );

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

  const paperState =
    readJsonWithFallback("paper_state_v3.5-cta-core-h1.json") ??
    readJsonWithFallback("paper_state.json");
  return NextResponse.json({
    ok: true,
    paperState,
    paperScan: readJsonWithFallback("cache/paper_scan_latest.json"),
    macro: readJsonWithFallback("cache/macro_regime.json"),
    positioning: readJsonWithFallback("cache/positioning_state.json"),
  });
}
