import { NextResponse } from "next/server";
import { readJsonWithFallback } from "@/lib/stateDb";

export const dynamic = "force-dynamic";

export async function GET() {
  const paperState =
    readJsonWithFallback("paper_state_v3.5-cta-core-h1.json") ??
    readJsonWithFallback("paper_state.json");
  return NextResponse.json({
    paperState,
    paperScan: readJsonWithFallback("cache/paper_scan_latest.json"),
    macro: readJsonWithFallback("cache/macro_regime.json"),
    positioning: readJsonWithFallback("cache/positioning_state.json"),
  });
}
