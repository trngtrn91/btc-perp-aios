import fs from "node:fs";
import path from "node:path";
import { PROJECT_ROOT } from "./advisorDb";

export interface PlaybookConfig {
  account_key: string;
  label: string;
  initial_equity: number;
  enabled: boolean;
  is_primary: boolean;
  shared_advisor_pool: boolean;
  strategy_module: string;
  profile_name: string | null;
  color_token: string;
  universe: string[];
  risk_pct: number;
  max_same_dir_heat_pct: number;
  pyramid_weights: number[];
  leg2_trigger_r: number | null;
  max_leverage: number;
  liq_buffer_mult: number | null;
  daily_dd_limit_pct: number | null;
  max_consecutive_losses: number | null;
  enforce_exchange_filters: boolean;
  soak_kill_mtm_dd_pct: number | null;
  soak_kill_liq_max: number | null;
  fee_rt: number;
  slip_one_way: number;
}

const ACCOUNT_KEY_RE = /^[a-z0-9][a-z0-9._-]{1,47}$/;

export function isValidAccountKey(key: string): boolean {
  return ACCOUNT_KEY_RE.test(key);
}

export function defaultPrimaryPlaybook(): PlaybookConfig {
  return {
    account_key: "v3.5-cta-core-h1",
    label: "Core H1 · $10k",
    initial_equity: 10000.0,
    enabled: true,
    is_primary: true,
    shared_advisor_pool: true,
    strategy_module: "cta_h1_profile",
    profile_name: "v3.5-cta-core-h1",
    color_token: "cyan",
    universe: ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT", "XRPUSDT", "LINKUSDT"],
    risk_pct: 5.0,
    max_same_dir_heat_pct: 10.0,
    pyramid_weights: [0.5, 0.3, 0.2],
    leg2_trigger_r: null,
    max_leverage: 20,
    liq_buffer_mult: null,
    daily_dd_limit_pct: -7.5,
    max_consecutive_losses: 3,
    enforce_exchange_filters: false,
    soak_kill_mtm_dd_pct: null,
    soak_kill_liq_max: null,
    fee_rt: 0.001,
    slip_one_way: 0.00015,
  };
}

function stripInlineComment(line: string): string {
  let quote: string | null = null;
  for (let i = 0; i < line.length; i += 1) {
    const ch = line[i];
    if (quote !== null) {
      if (ch === quote && line[i - 1] !== "\\") {
        quote = null;
      }
      continue;
    }
    if (ch === '"' || ch === "'") {
      quote = ch;
    } else if (ch === "#") {
      return line.slice(0, i).trimEnd();
    }
  }
  return line;
}

function parseScalar(raw: string): unknown {
  const val = raw.trim();
  const lower = val.toLowerCase();
  if (val === "" || lower === "null" || val === "~") return null;
  if (lower === "true") return true;
  if (lower === "false") return false;
  if (val.startsWith("[") && val.endsWith("]")) {
    const inner = val.slice(1, -1).trim();
    if (!inner) return [];
    const items: unknown[] = [];
    let current = "";
    let quote: string | null = null;
    for (let i = 0; i < inner.length; i += 1) {
      const ch = inner[i];
      if (quote !== null) {
        current += ch;
        if (ch === quote && inner[i - 1] !== "\\") {
          quote = null;
        }
        continue;
      }
      if (ch === '"' || ch === "'") {
        quote = ch;
        current += ch;
      } else if (ch === ",") {
        items.push(parseScalar(current));
        current = "";
      } else {
        current += ch;
      }
    }
    if (current.trim()) {
      items.push(parseScalar(current));
    }
    return items;
  }
  if (
    (val.startsWith('"') && val.endsWith('"')) ||
    (val.startsWith("'") && val.endsWith("'"))
  ) {
    return val.slice(1, -1);
  }
  if (/^[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?$/.test(val)) {
    const n = Number(val);
    if (Number.isFinite(n)) return n;
  }
  return val;
}

function coerceStringArray(v: unknown, fallback: string[]): string[] {
  if (!Array.isArray(v)) return fallback;
  return v.map((item) => String(item).trim()).filter(Boolean);
}

function coerceNumberArray(v: unknown, fallback: number[]): number[] {
  if (!Array.isArray(v)) return fallback;
  const nums = v.map((item) => Number(item)).filter((n) => Number.isFinite(n));
  return nums.length > 0 ? nums : fallback;
}

function coerceOptionalNumber(v: unknown): number | null {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

function toPlaybookConfig(raw: Record<string, unknown>): PlaybookConfig | null {
  const accountKey = typeof raw.account_key === "string" ? raw.account_key.trim() : "";
  if (!accountKey || !isValidAccountKey(accountKey)) {
    return null;
  }
  const defaults = defaultPrimaryPlaybook();
  return {
    account_key: accountKey,
    label: typeof raw.label === "string" && raw.label.trim() ? raw.label.trim() : accountKey,
    initial_equity: Number(raw.initial_equity ?? defaults.initial_equity),
    enabled: typeof raw.enabled === "boolean" ? raw.enabled : true,
    is_primary: typeof raw.is_primary === "boolean" ? raw.is_primary : false,
    shared_advisor_pool:
      typeof raw.shared_advisor_pool === "boolean" ? raw.shared_advisor_pool : false,
    strategy_module:
      typeof raw.strategy_module === "string" && raw.strategy_module.trim()
        ? raw.strategy_module.trim()
        : "cta_h1_profile",
    profile_name:
      raw.profile_name === null || raw.profile_name === undefined
        ? null
        : String(raw.profile_name).trim() || null,
    color_token:
      typeof raw.color_token === "string" && raw.color_token.trim()
        ? raw.color_token.trim()
        : "cyan",
    universe: coerceStringArray(raw.universe, defaults.universe),
    risk_pct: Number(raw.risk_pct ?? defaults.risk_pct),
    max_same_dir_heat_pct: Number(raw.max_same_dir_heat_pct ?? defaults.max_same_dir_heat_pct),
    pyramid_weights: coerceNumberArray(raw.pyramid_weights, defaults.pyramid_weights),
    leg2_trigger_r: coerceOptionalNumber(raw.leg2_trigger_r),
    max_leverage: Math.max(1, Math.round(Number(raw.max_leverage ?? defaults.max_leverage))),
    liq_buffer_mult: coerceOptionalNumber(raw.liq_buffer_mult),
    daily_dd_limit_pct: coerceOptionalNumber(raw.daily_dd_limit_pct),
    max_consecutive_losses: coerceOptionalNumber(raw.max_consecutive_losses),
    enforce_exchange_filters:
      typeof raw.enforce_exchange_filters === "boolean" ? raw.enforce_exchange_filters : true,
    soak_kill_mtm_dd_pct: coerceOptionalNumber(raw.soak_kill_mtm_dd_pct),
    soak_kill_liq_max: coerceOptionalNumber(raw.soak_kill_liq_max),
    fee_rt: Number(raw.fee_rt ?? defaults.fee_rt),
    slip_one_way: Number(raw.slip_one_way ?? defaults.slip_one_way),
  };
}

export function parsePlaybooksYaml(text: string): PlaybookConfig[] {
  const entries: Record<string, unknown>[] = [];
  let inPlaybooks = false;
  let current: Record<string, unknown> | null = null;
  let currentListKey: string | null = null;
  let listItemIndent: number | null = null;

  for (const rawLine of text.split(/\r?\n/)) {
    const leadingWs = rawLine.slice(0, rawLine.length - rawLine.trimStart().length);
    if (leadingWs.includes("\t")) {
      return [defaultPrimaryPlaybook()];
    }
    const cleaned = stripInlineComment(rawLine);
    const trimmed = cleaned.trim();
    if (!trimmed) continue;

    if (!inPlaybooks) {
      if (trimmed === "playbooks:") {
        inPlaybooks = true;
      }
      continue;
    }

    const indent = cleaned.length - cleaned.trimStart().length;
    if (indent === 0 && !trimmed.startsWith("-")) {
      break;
    }

    if (trimmed.startsWith("- ")) {
      if (current && currentListKey && Array.isArray(current[currentListKey]) && indent > (listItemIndent ?? 0)) {
        (current[currentListKey] as unknown[]).push(parseScalar(trimmed.slice(2)));
        continue;
      }
      if (current) entries.push(current);
      current = {};
      currentListKey = null;
      listItemIndent = indent;
      const rest = trimmed.slice(2).trim();
      const colonIdx = rest.indexOf(":");
      if (colonIdx > 0) {
        const key = rest.slice(0, colonIdx).trim();
        const valPart = rest.slice(colonIdx + 1).trim();
        if (valPart === "") {
          current[key] = [];
          currentListKey = key;
        } else {
          current[key] = parseScalar(valPart);
        }
      }
      continue;
    }

    currentListKey = null;
    if (current) {
      const colonIdx = trimmed.indexOf(":");
      if (colonIdx > 0) {
        const key = trimmed.slice(0, colonIdx).trim();
        const valPart = trimmed.slice(colonIdx + 1).trim();
        if (valPart === "") {
          current[key] = [];
          currentListKey = key;
          listItemIndent = indent;
        } else {
          current[key] = parseScalar(valPart);
        }
      }
    }
  }

  if (current) entries.push(current);

  const parsed: PlaybookConfig[] = [];
  const seen = new Set<string>();
  for (const entry of entries) {
    const cfg = toPlaybookConfig(entry);
    if (!cfg || seen.has(cfg.account_key)) continue;
    seen.add(cfg.account_key);
    parsed.push(cfg);
  }
  return parsed.length > 0 ? parsed : [defaultPrimaryPlaybook()];
}

export function resolvePlaybooksYamlPath(): string | null {
  const localPath = path.join(PROJECT_ROOT, "config", "playbooks.yaml");
  if (fs.existsSync(localPath)) return localPath;
  const siblingPath = path.resolve(PROJECT_ROOT, "..", "btc-perp-aios", "config", "playbooks.yaml");
  if (fs.existsSync(siblingPath)) return siblingPath;
  return null;
}

export function loadPlaybooksConfig(): PlaybookConfig[] {
  const yamlPath = resolvePlaybooksYamlPath();
  if (!yamlPath) {
    return [defaultPrimaryPlaybook()];
  }
  try {
    const raw = fs.readFileSync(yamlPath, "utf8");
    return parsePlaybooksYaml(raw);
  } catch {
    return [defaultPrimaryPlaybook()];
  }
}

export interface SoakGuardInfo {
  status: "PASS" | "WARN" | "KILL_TRIGGERED" | "N/A";
  kill_mtm_dd_pct: number | null;
  liquidations_count: number;
  reason: string;
}

export interface PlaybookEquityPoint {
  timestamp_ms: number;
  scanned_at_utc: string;
  equity_usdt: number;
  mtm_equity_usdt: number;
  mtm_dd_pct: number;
  return_pct: number;
  is_sample: boolean;
}

export interface SharedPoolBreakdown {
  core_mtm_equity_usdt: number;
  core_closed_equity_usdt: number;
  core_used_margin_usdt: number;
  advisor_realized_pnl_usdt: number;
  advisor_unrealized_pnl_usdt: number;
  advisor_net_pnl_usdt: number;
  advisor_used_margin_usdt: number;
  combined_mtm_equity_usdt: number;
  combined_free_margin_usdt: number;
}

export interface PlaybookSummary {
  account_key: string;
  label: string;
  enabled: boolean;
  is_primary: boolean;
  shared_advisor_pool: boolean;
  strategy_module: string;
  color_token: string;
  start_equity_usdt: number;
  equity_usdt: number;
  mtm_equity_usdt: number;
  combined_mtm_equity_usdt?: number;
  combined_free_margin_usdt?: number;
  shared_pool?: SharedPoolBreakdown | null;
  net_return_pct: number;
  mtm_dd_pct: number;
  h1_tier: string | null;
  active_risk_pct: number;
  soak_guard: SoakGuardInfo;
  profit_factor: number | null;
  win_rate_pct: number | null;
  trades_count: number;
  open_positions_count: number;
  cb_locked: boolean;
  cb_reason: string | null;
  last_scanned_at_utc: string | null;
  status: "AWAITING_SCAN" | "ACTIVE" | "CB_LOCKED" | "KILL_TRIGGERED";
  is_sample: boolean;
  last_error: string | null;
}

export interface PlaybookPositionPayload {
  pos_key?: string;
  sleeve?: "CTA" | "WICK" | string;
  symbol: string;
  tier: string;
  direction: string;
  leverage: number;
  margin_allocated_usdt: number;
  est_liq_price: number;
  opened_at_ms: number;
  entry: number;
  qty: number;
  notional: number;
  risk_usdt: number;
  trail_stop: number;
  extreme?: number;
  funding_pnl?: number;
  legs_filled: number;
  pending_legs: Array<{ px?: number; price?: number; qty?: number; filled?: boolean }>;
  live_price?: number | null;
  unrealized_pnl_usdt?: number | null;
}

export interface PlaybookClosedTradePayload {
  trade_id: string;
  sleeve?: "CTA" | "WICK" | string;
  symbol: string;
  direction: string;
  leverage?: number;
  legs_filled: number;
  opened_at_ms: number;
  closed_at_ms: number;
  entry: number;
  exit: number;
  net_pnl: number;
  net_r: number;
  fees: number;
  funding: number;
  equity_after: number;
  exit_reason: string;
}

export interface PlaybookCoinDiagnosticPayload {
  live_price?: number;
  change_24h_pct?: number;
  close: number;
  macro_bias: "BULL" | "BEAR" | string;
  stoch_rsi_k?: number;
  stoch_pinned?: boolean;
  wick_status?: string;
  dist_to_high_pct?: number;
  dist_to_low_pct?: number;
  live_dist_to_high_pct?: number;
  live_dist_to_low_pct?: number;
  vol_ratio?: number;
  va_position?: string;
  live_va_position?: string;
  live_breaking?: boolean;
  live_status?: string;
  unrealized_pnl_usdt?: number | null;
  spot_cvd?: number;
  blocking_reason?: string;
  bar_close_ms?: number;
  price_updated_utc?: string;
}

export interface PlaybookBarAudit {
  scanned_at_utc: string;
  bar_close_ms: number;
  strategy_version: string;
  macro_regime: string;
  cb_locked: boolean;
  cb_reason: string | null;
  soak_status: string;
  liquidations_count: number;
  diagnostics: Record<string, PlaybookCoinDiagnosticPayload>;
  filter_skips: Record<string, number>;
  errors: string[];
  is_sample: boolean;
}

export interface PlaybookStatePayload {
  account_key: string;
  strategy_version: string;
  mode: string;
  initial_equity_usdt: number;
  equity_usdt: number;
  mtm_equity_usdt: number;
  peak_mtm_equity: number;
  mtm_dd_pct: number;
  h1_tier?: string;
  active_risk_pct: number;
  open_positions: Record<string, PlaybookPositionPayload>;
  closed_count: number;
  closed_trades: PlaybookClosedTradePayload[];
  last_bar_ms_by_symbol: Record<string, number>;
}

export interface PlaybooksCompareResponse {
  mode: "compare";
  db_source: "env" | "worktree" | "sibling_ro" | "missing";
  db_path: string;
  has_sample_data: boolean;
  playbooks: PlaybookSummary[];
  equity_series: Record<string, PlaybookEquityPoint[]>;
  updated_at_utc: string;
}

export interface PlaybookDetailResponse {
  mode: "detail";
  db_source: "env" | "worktree" | "sibling_ro" | "missing";
  db_path: string;
  has_sample_data: boolean;
  summary: PlaybookSummary;
  config: PlaybookConfig;
  state: PlaybookStatePayload;
  latest_audit: PlaybookBarAudit | null;
  equity_series: PlaybookEquityPoint[];
  updated_at_utc: string;
}

export function loadEnabledPlaybooks(): PlaybookConfig[] {
  const all = loadPlaybooksConfig();
  const enabled = all.filter((p) => p.enabled);
  return enabled.length > 0 ? enabled : [defaultPrimaryPlaybook()];
}
