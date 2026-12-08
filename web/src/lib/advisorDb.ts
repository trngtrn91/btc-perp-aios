import fs from "node:fs";
import path from "node:path";
import type { AdvisorPaperPosition, PyramidLeg } from "../components/advisor/types";

export function resolveProjectRoot(cwd: string = process.cwd()): string {
  const normalized = path.resolve(cwd);
  if (
    fs.existsSync(path.join(normalized, "advisor")) &&
    fs.existsSync(path.join(normalized, "engine"))
  ) {
    return normalized;
  }
  const parent = path.resolve(normalized, "..");
  if (
    fs.existsSync(path.join(parent, "advisor")) &&
    fs.existsSync(path.join(parent, "engine"))
  ) {
    return parent;
  }
  return normalized;
}

export const PROJECT_ROOT = resolveProjectRoot();
export const DEFAULT_DB_REL = path.join("data", "advisor.sqlite");
export const DEFAULT_LLM_DAILY_CAP = 60;
export const SIDE_FRICTION = 0.0006; // 0.04% taker fee + 0.02% slippage matching core

export const ADVISOR_PAPER_POSITIONS_DDL = `
CREATE TABLE IF NOT EXISTS advisor_paper_positions (
    position_id TEXT PRIMARY KEY,
    card_id TEXT UNIQUE NOT NULL,
    signal_id INTEGER,
    symbol TEXT NOT NULL,
    direction TEXT NOT NULL CHECK (direction IN ('LONG', 'SHORT')),
    status TEXT NOT NULL CHECK (status IN ('OPEN', 'CLOSED_MANUAL', 'CLOSED_SL', 'CLOSED_LIQ', 'CLOSED_TP', 'CLOSED_TRAIL')),
    entry_price REAL NOT NULL,
    initial_stop REAL NOT NULL,
    trail_stop REAL NOT NULL,
    extreme_price REAL,
    last_trail_bar_ms INTEGER,
    est_liq_price REAL NOT NULL,
    leverage REAL NOT NULL,
    legs_filled INTEGER NOT NULL CHECK (legs_filled BETWEEN 1 AND 3),
    pyramid_legs_json TEXT NOT NULL,
    qty REAL NOT NULL,
    notional_usdt REAL NOT NULL,
    margin_allocated_usdt REAL NOT NULL,
    risk_usdt REAL NOT NULL,
    fees_paid_usdt REAL NOT NULL DEFAULT 0.0,
    opened_at_utc TEXT NOT NULL,
    closed_at_utc TEXT,
    exit_price REAL,
    exit_reason TEXT,
    realized_pnl_usdt REAL,
    realized_r_multiple REAL
);

CREATE INDEX IF NOT EXISTS idx_advisor_paper_status_opened
    ON advisor_paper_positions (status, opened_at_utc DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_advisor_paper_open_symbol
    ON advisor_paper_positions (symbol) WHERE status = 'OPEN';
`;

export interface NodeSqliteRunResult {
  changes?: number | bigint;
  lastInsertRowid?: number | bigint;
}

export interface NodeSqliteStatement {
  all: (...params: unknown[]) => Record<string, unknown>[];
  get: (...params: unknown[]) => Record<string, unknown> | undefined;
  run: (...params: unknown[]) => NodeSqliteRunResult;
}

export interface NodeSqliteDatabase {
  prepare: (sql: string) => NodeSqliteStatement;
  exec: (sql: string) => void;
  close: () => void;
}

interface NodeSqliteModule {
  DatabaseSync: new (
    filename: string,
    options?: { readOnly?: boolean; timeout?: number },
  ) => NodeSqliteDatabase;
}

export async function loadNodeSqlite(): Promise<NodeSqliteModule> {
  const proc = process as unknown as {
    getBuiltinModule?: (id: string) => unknown;
  };
  const builtin = proc.getBuiltinModule?.("node:sqlite");
  if (builtin) {
    return builtin as NodeSqliteModule;
  }
  return (await import(/* webpackIgnore: true */ "node:sqlite")) as unknown as NodeSqliteModule;
}

export function readDotEnvValue(key: string): string | undefined {
  const envPath = path.join(PROJECT_ROOT, ".env");
  if (!fs.existsSync(envPath)) {
    return undefined;
  }
  try {
    const raw = fs.readFileSync(envPath, "utf8");
    for (const line of raw.split(/\r?\n/)) {
      const trimmed = line.trim();
      if (!trimmed || trimmed.startsWith("#")) continue;
      const eqIdx = trimmed.indexOf("=");
      if (eqIdx === -1) continue;
      const k = trimmed.slice(0, eqIdx).trim();
      if (k !== key) continue;
      let val = trimmed.slice(eqIdx + 1).trim();
      if (
        (val.startsWith('"') && val.endsWith('"')) ||
        (val.startsWith("'") && val.endsWith("'"))
      ) {
        val = val.slice(1, -1);
      }
      return val;
    }
  } catch {
    return undefined;
  }
  return undefined;
}

export function resolveEnvConfig(key: string, fallback: string): string {
  const fromProc = process.env[key];
  if (fromProc !== undefined && fromProc.trim() !== "") {
    return fromProc.trim();
  }
  const fromFile = readDotEnvValue(key);
  if (fromFile !== undefined && fromFile.trim() !== "") {
    return fromFile.trim();
  }
  return fallback;
}

export function resolveDbPath(): { absolute: string; display: string } {
  const configured = resolveEnvConfig("ADVISOR_DB_PATH", DEFAULT_DB_REL);
  const absolute = path.isAbsolute(configured)
    ? configured
    : path.resolve(PROJECT_ROOT, configured);
  const display = path.relative(PROJECT_ROOT, absolute) || configured;
  return { absolute, display: display.replace(/\\/g, "/") };
}

export function resolveAdvisorDbReadOnlyPath(): { absolute: string; display: string } {
  const local = resolveDbPath();
  const configuredEnv =
    process.env.ADVISOR_DB_PATH?.trim() || readDotEnvValue("ADVISOR_DB_PATH")?.trim();
  if (!configuredEnv && !fs.existsSync(local.absolute)) {
    const sibling = path.resolve(PROJECT_ROOT, "..", "btc-perp-aios", "data", "advisor.sqlite");
    if (fs.existsSync(sibling)) {
      return {
        absolute: sibling,
        display: "../btc-perp-aios/data/advisor.sqlite",
      };
    }
  }
  return local;
}

export async function openAdvisorDbReadOnly(dbPath: string): Promise<NodeSqliteDatabase> {
  const { DatabaseSync } = await loadNodeSqlite();
  const db = new DatabaseSync(dbPath, { readOnly: true, timeout: 5000 });
  db.exec("PRAGMA query_only = ON;");
  return db;
}

export async function openAdvisorDbReadWrite(dbPath: string): Promise<NodeSqliteDatabase> {
  const configuredEnv =
    process.env.ADVISOR_DB_PATH?.trim() || readDotEnvValue("ADVISOR_DB_PATH")?.trim();
  const resolved = path.resolve(dbPath);
  const normalized = resolved.toLowerCase().replace(/\\/g, "/");
  const projNorm = PROJECT_ROOT.toLowerCase().replace(/\\/g, "/");
  if (!configuredEnv && normalized.includes("/btc-perp-aios/") && !projNorm.endsWith("/btc-perp-aios")) {
    throw new Error(
      `REFUSED: openAdvisorDbReadWrite blocked sibling production DB path: ${resolved}`,
    );
  }
  const { DatabaseSync } = await loadNodeSqlite();
  const db = new DatabaseSync(dbPath, { timeout: 15000 });
  db.exec("PRAGMA busy_timeout=15000; PRAGMA foreign_keys=ON;");
  db.exec(ADVISOR_PAPER_POSITIONS_DDL);
  return db;
}

export function tableExists(db: NodeSqliteDatabase, tableName: string): boolean {
  const row = db
    .prepare("SELECT 1 AS ok FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1")
    .get(tableName);
  return row !== undefined;
}

export function parseJsonStringArray(raw: unknown): string[] {
  if (typeof raw !== "string" || !raw.trim()) return [];
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.map((item) => String(item)).filter((s) => s.length > 0);
  } catch {
    return [];
  }
}

export function parsePyramidLegs(raw: unknown): PyramidLeg[] {
  if (typeof raw !== "string" || !raw.trim()) return [];
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed
      .filter((item): item is Record<string, unknown> => typeof item === "object" && item !== null)
      .map((item, idx) => ({
        leg_num: Number(item.leg_num ?? idx + 1),
        allocation_pct: Number(item.allocation_pct ?? 0),
        price: Number(item.price ?? 0),
        qty: Number(item.qty ?? 0),
        notional_usdt: Number(item.notional_usdt ?? 0),
        margin_usdt: Number(item.margin_usdt ?? 0),
      }));
  } catch {
    return [];
  }
}

export function isFutureIso(isoStr: unknown, nowMs: number): boolean {
  if (typeof isoStr !== "string" || !isoStr.trim()) return false;
  const parsed = Date.parse(isoStr);
  return Number.isFinite(parsed) && parsed > nowMs;
}

const VALID_SYMBOL_RE = /^[A-Z0-9]{4,20}$/;
const MARK_CACHE_TTL_MS = 5000;
const markPriceCache = new Map<string, { price: number; fetchedAtMs: number }>();

export async function fetchLiveMarkPrices(symbols: string[]): Promise<Record<string, number>> {
  const distinct = Array.from(
    new Set(
      symbols
        .map((s) => s.trim().toUpperCase())
        .filter((s) => VALID_SYMBOL_RE.test(s)),
    ),
  );
  if (distinct.length === 0) return {};

  const nowMs = Date.now();
  const result: Record<string, number> = {};
  const toFetch: string[] = [];

  for (const sym of distinct) {
    const cached = markPriceCache.get(sym);
    if (cached && nowMs - cached.fetchedAtMs < MARK_CACHE_TTL_MS) {
      result[sym] = cached.price;
    } else {
      toFetch.push(sym);
    }
  }

  await Promise.all(
    toFetch.map(async (sym) => {
      try {
        const url = `https://fapi.binance.com/fapi/v1/ticker/price?symbol=${encodeURIComponent(sym)}`;
        const res = await fetch(url, {
          cache: "no-store",
          signal: AbortSignal.timeout(4000),
        });
        if (!res.ok) return;
        const body = (await res.json()) as { price?: string };
        const price = Number(body.price ?? NaN);
        if (Number.isFinite(price) && price > 0) {
          markPriceCache.set(sym, { price, fetchedAtMs: Date.now() });
          result[sym] = price;
        }
      } catch {
        // Best-effort live price enrichment; callers fall back gracefully.
      }
    }),
  );

  return result;
}

export async function resolveLiveOrExplicitPrice(
  symbol: string,
  explicitRaw: unknown,
  fetcher: (syms: string[]) => Promise<Record<string, number>> = fetchLiveMarkPrices,
): Promise<{ ok: true; price: number } | { ok: false; status: 400 | 503; error: string }> {
  if (explicitRaw !== undefined && explicitRaw !== null) {
    const requested =
      typeof explicitRaw === "number" ||
      (typeof explicitRaw === "string" && explicitRaw.trim() !== "")
        ? Number(explicitRaw)
        : NaN;
    if (!Number.isFinite(requested) || requested <= 0) {
      return {
        ok: false,
        status: 400,
        error: "Explicit price must be a finite positive number",
      };
    }
    return { ok: true, price: requested };
  }
  const livePrices = await fetcher([symbol]);
  const liveMark = livePrices[symbol];
  if (typeof liveMark === "number" && Number.isFinite(liveMark) && liveMark > 0) {
    return { ok: true, price: liveMark };
  }
  return {
    ok: false,
    status: 503,
    error: `Live mark price unavailable for ${symbol}; retry once network recovers`,
  };
}

export function computeUnrealizedPnl(
  direction: "LONG" | "SHORT",
  entryPrice: number,
  markPrice: number,
  qty: number,
  feesPaidUsdt: number,
): number {
  const gross =
    direction === "LONG" ? (markPrice - entryPrice) * qty : (entryPrice - markPrice) * qty;
  const estExitFee = markPrice * qty * SIDE_FRICTION;
  return gross - feesPaidUsdt - estExitFee;
}

export function computeWeightedAvgEntry(
  oldEntry: number,
  oldQty: number,
  fillPrice: number,
  addQty: number,
): number {
  const totalQty = oldQty + addQty;
  if (totalQty <= 0) return fillPrice;
  return (oldEntry * oldQty + fillPrice * addQty) / totalQty;
}

export function computeRealizedClose(
  direction: "LONG" | "SHORT",
  entryPrice: number,
  exitPrice: number,
  qty: number,
  feesPaidUsdt: number,
  riskUsdt: number,
): { totalFees: number; realizedPnl: number; realizedR: number } {
  const exitFees = exitPrice * qty * SIDE_FRICTION;
  const totalFees = feesPaidUsdt + exitFees;
  const gross =
    direction === "LONG" ? (exitPrice - entryPrice) * qty : (entryPrice - exitPrice) * qty;
  const realizedPnl = gross - totalFees;
  const realizedR = riskUsdt > 0 ? realizedPnl / riskUsdt : 0;
  return { totalFees, realizedPnl, realizedR };
}

export function extractTakeProfit(rawParsedJson: unknown): number | null {
  if (typeof rawParsedJson !== "string" || !rawParsedJson.trim()) return null;
  try {
    const parsed: unknown = JSON.parse(rawParsedJson);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return null;
    const rawTp = (parsed as Record<string, unknown>).take_profit;
    if (typeof rawTp !== "number" && (typeof rawTp !== "string" || rawTp.trim() === "")) {
      return null;
    }
    const tp = Number(rawTp);
    return Number.isFinite(tp) && tp > 0 ? tp : null;
  } catch {
    return null;
  }
}

function buildPaperPositionSelect(db: NodeSqliteDatabase): string {
  if (tableExists(db, "advisor_signals")) {
    return (
      "SELECT p.*, s.parsed_json AS signal_parsed_json " +
      "FROM advisor_paper_positions p " +
      "LEFT JOIN advisor_signals s ON s.id = p.signal_id"
    );
  }
  return "SELECT p.* FROM advisor_paper_positions p";
}

export function selectPaperPositionById(
  db: NodeSqliteDatabase,
  positionId: string,
): Record<string, unknown> | undefined {
  return db
    .prepare(`${buildPaperPositionSelect(db)} WHERE p.position_id = ? LIMIT 1`)
    .get(positionId);
}

export function listPaperPositions(
  db: NodeSqliteDatabase,
  opts: { status: "OPEN" | "CLOSED"; limit?: number },
): Record<string, unknown>[] {
  const selectSql = buildPaperPositionSelect(db);
  if (opts.status === "OPEN") {
    return db
      .prepare(`${selectSql} WHERE p.status = 'OPEN' ORDER BY p.opened_at_utc DESC`)
      .all();
  }
  const limit = Math.max(1, Math.min(200, Math.floor(opts.limit ?? 20)));
  return db
    .prepare(`${selectSql} WHERE p.status != 'OPEN' ORDER BY p.closed_at_utc DESC LIMIT ?`)
    .all(limit);
}

export function mapPaperPositionRow(
  row: Record<string, unknown>,
  livePrices: Record<string, number> = {},
): AdvisorPaperPosition {
  const symbol = String(row.symbol ?? "");
  const direction = String(row.direction ?? "LONG").toUpperCase() === "SHORT" ? "SHORT" : "LONG";
  const rawStatus = String(row.status ?? "OPEN").toUpperCase();
  const status: AdvisorPaperPosition["status"] =
    rawStatus === "CLOSED_MANUAL" ||
    rawStatus === "CLOSED_SL" ||
    rawStatus === "CLOSED_LIQ" ||
    rawStatus === "CLOSED_TP" ||
    rawStatus === "CLOSED_TRAIL"
      ? rawStatus
      : "OPEN";
  const entryPrice = Number(row.entry_price ?? 0);
  const qty = Number(row.qty ?? 0);
  const feesPaid = Number(row.fees_paid_usdt ?? 0);
  const riskUsdt = Number(row.risk_usdt ?? 0);

  const liveMark =
    status === "OPEN" && typeof livePrices[symbol] === "number" ? livePrices[symbol] : null;
  const unrealizedPnl =
    liveMark !== null ? computeUnrealizedPnl(direction, entryPrice, liveMark, qty, feesPaid) : null;
  const unrealizedR =
    unrealizedPnl !== null && riskUsdt > 0 ? unrealizedPnl / riskUsdt : null;

  return {
    position_id: String(row.position_id ?? ""),
    card_id: String(row.card_id ?? ""),
    signal_id: row.signal_id === null || row.signal_id === undefined ? null : Number(row.signal_id),
    symbol,
    direction,
    status,
    entry_price: entryPrice,
    initial_stop: Number(row.initial_stop ?? 0),
    trail_stop: Number(row.trail_stop ?? 0),
    est_liq_price: Number(row.est_liq_price ?? 0),
    leverage: Number(row.leverage ?? 0),
    legs_filled: Number(row.legs_filled ?? 1),
    pyramid_legs: parsePyramidLegs(row.pyramid_legs_json),
    qty,
    notional_usdt: Number(row.notional_usdt ?? 0),
    margin_allocated_usdt: Number(row.margin_allocated_usdt ?? 0),
    risk_usdt: riskUsdt,
    fees_paid_usdt: feesPaid,
    opened_at_utc: String(row.opened_at_utc ?? ""),
    closed_at_utc: row.closed_at_utc ? String(row.closed_at_utc) : null,
    exit_price: row.exit_price === null || row.exit_price === undefined ? null : Number(row.exit_price),
    realized_pnl_usdt:
      row.realized_pnl_usdt === null || row.realized_pnl_usdt === undefined
        ? null
        : Number(row.realized_pnl_usdt),
    realized_r_multiple:
      row.realized_r_multiple === null || row.realized_r_multiple === undefined
        ? null
        : Number(row.realized_r_multiple),
    mark_price: liveMark,
    unrealized_pnl_usdt: unrealizedPnl,
    unrealized_r: unrealizedR,
    take_profit: extractTakeProfit(row.signal_parsed_json),
  };
}

export function validateLocalMutationRequest(
  request: Request,
): { status: number; error: string } | null {
  const contentType = (request.headers.get("content-type") ?? "").toLowerCase();
  if (!contentType.startsWith("application/json")) {
    return { status: 415, error: "Content-Type must be application/json" };
  }

  const secFetchSite = request.headers.get("sec-fetch-site")?.toLowerCase();
  if (secFetchSite && secFetchSite !== "same-origin" && secFetchSite !== "none") {
    return { status: 403, error: "Cross-site mutation rejected" };
  }

  const origin = request.headers.get("origin");
  if (origin) {
    try {
      const originHost = new URL(origin).hostname.toLowerCase();
      const reqHost = request.headers.get("host")?.split(":")[0]?.toLowerCase();
      const isAllowed =
        originHost === "localhost" ||
        originHost === "127.0.0.1" ||
        (Boolean(reqHost) && originHost === reqHost);
      if (!isAllowed) {
        return { status: 403, error: "Cross-origin mutation rejected" };
      }
    } catch {
      return { status: 403, error: "Invalid Origin header" };
    }
  }

  return null;
}
