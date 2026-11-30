import fs from "node:fs";
import path from "node:path";
import { NextResponse } from "next/server";

const PROJECT_ROOT = path.resolve(process.cwd(), "..");
const PAPER_STATE_PATH = path.join(PROJECT_ROOT, "data", "paper_state.json");
const PAPER_SCAN_PATH = path.join(PROJECT_ROOT, "data", "cache", "paper_scan_latest.json");
const MACRO_PATH = path.join(PROJECT_ROOT, "data", "cache", "macro_regime.json");
const POSITIONING_PATH = path.join(PROJECT_ROOT, "data", "cache", "positioning_state.json");

function readJson(p: string) {
  return fs.existsSync(p) ? JSON.parse(fs.readFileSync(p, "utf8")) : null;
}

export async function GET() {
  return NextResponse.json({
    paperState: readJson(PAPER_STATE_PATH),
    paperScan: readJson(PAPER_SCAN_PATH),
    macro: readJson(MACRO_PATH),
    positioning: readJson(POSITIONING_PATH),
  });
}
