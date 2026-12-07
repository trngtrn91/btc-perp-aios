import fs from "node:fs";
import { NextRequest, NextResponse } from "next/server";
import {
  fetchLiveMarkPrices,
  listPaperPositions,
  mapPaperPositionRow,
  openAdvisorDbReadOnly,
  resolveAdvisorDbReadOnlyPath,
  tableExists,
  type NodeSqliteDatabase,
} from "@/lib/advisorDb";
import {
  isValidAccountKey,
  loadEnabledPlaybooks,
  loadPlaybooksConfig,
  type PlaybookBarAudit,
  type PlaybookClosedTradePayload,
  type PlaybookCoinDiagnosticPayload,
  type PlaybookConfig,
  type PlaybookDetailResponse,
  type PlaybookEquityPoint,
  type PlaybookPositionPayload,
  type PlaybooksCompareResponse,
  type PlaybookStatePayload,
  type PlaybookSummary,
  type SharedPoolBreakdown,
  type SoakGuardInfo,
} from "@/lib/playbooksConfig";
import {
  openStateDbReadOnly,
  readJsonWithFallback,
  resolveStateDbPath,
} from "@/lib/stateDb";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

function safeParseJson<T>(raw: unknown, fallback: T): T {
  if (typeof raw !== "string" || !raw.trim()) return fallback;
  try {
    return JSON.parse(raw) as T;
  } catch {
    return fallback;
  }
}

function asNumber(val: unknown, fallback = 0): number {
  const n = Number(val);
  return Number.isFinite(n) ? n : fallback;
}

const KNOWN_TABLES = new Set([
  "paper_account_state",
  "paper_positions",
  "paper_trades",
  "paper_cycles",
  "paper_bar_audits",
  "paper_equity_snapshots",
  "daily_risk_state",
]);

function tableHasColumn(db: NodeSqliteDatabase, tableName: string, columnName: string): boolean {
  if (!KNOWN_TABLES.has(tableName)) return false;
  const rows = db.prepare(`PRAGMA table_info(${tableName})`).all();
  return rows.some((r) => String(r.name ?? "") === columnName);
}

function computePositionUnrealizedPnl(
  pos: PlaybookPositionPayload,
  markPrice: number | null,
): number | null {
  if (typeof pos.unrealized_pnl_usdt === "number" && Number.isFinite(pos.unrealized_pnl_usdt)) {
    return pos.unrealized_pnl_usdt;
  }
  if (markPrice === null || !Number.isFinite(markPrice) || markPrice <= 0) return null;
  const diff = pos.direction === "SHORT" ? pos.entry - markPrice : markPrice - pos.entry;
  return Number((diff * pos.qty + (pos.funding_pnl ?? 0)).toFixed(4));
}

function deriveSoakGuard(
  cfg: PlaybookConfig,
  mtmDdPct: number,
  latestAudit: PlaybookBarAudit | null,
  hasActivity: boolean,
): SoakGuardInfo {
  const liquidations = latestAudit?.liquidations_count ?? 0;
  const auditSoak = (latestAudit?.soak_status ?? "").toUpperCase();

  if (cfg.soak_kill_mtm_dd_pct === null && cfg.soak_kill_liq_max === null) {
    if (auditSoak === "PASS" || auditSoak === "WARN" || auditSoak === "KILL_TRIGGERED") {
      return {
        status: auditSoak as SoakGuardInfo["status"],
        kill_mtm_dd_pct: null,
        liquidations_count: liquidations,
        reason: `MTM DD ${mtmDdPct.toFixed(2)}% · liq=${liquidations}`,
      };
    }
    return {
      status: hasActivity ? "PASS" : "N/A",
      kill_mtm_dd_pct: null,
      liquidations_count: liquidations,
      reason: hasActivity ? "Active (H1 risk brake managed)" : "Awaiting first scan",
    };
  }

  const maxLiq = cfg.soak_kill_liq_max ?? 0;
  const killDd = cfg.soak_kill_mtm_dd_pct ?? 25.0;

  if (auditSoak === "KILL_TRIGGERED" || liquidations > maxLiq || mtmDdPct >= killDd) {
    const reasons: string[] = [];
    if (liquidations > maxLiq) reasons.push(`liq=${liquidations} > ${maxLiq}`);
    if (mtmDdPct >= killDd) reasons.push(`MTM DD ${mtmDdPct.toFixed(2)}% >= ${killDd.toFixed(1)}%`);
    return {
      status: "KILL_TRIGGERED",
      kill_mtm_dd_pct: killDd,
      liquidations_count: liquidations,
      reason: reasons.join("; ") || "Soak guard kill threshold triggered",
    };
  }

  if (auditSoak === "WARN" || mtmDdPct >= 18.0) {
    return {
      status: "WARN",
      kill_mtm_dd_pct: killDd,
      liquidations_count: liquidations,
      reason: `MTM DD ${mtmDdPct.toFixed(2)}% >= 18.0% warning`,
    };
  }

  return {
    status: "PASS",
    kill_mtm_dd_pct: killDd,
    liquidations_count: liquidations,
    reason: `MTM DD ${mtmDdPct.toFixed(2)}% / ${killDd.toFixed(1)}% · ${liquidations} liq`,
  };
}

function buildSyntheticConfig(accountKey: string, initialEquity: number): PlaybookConfig {
  return {
    account_key: accountKey,
    label: accountKey,
    initial_equity: initialEquity,
    enabled: true,
    is_primary: false,
    shared_advisor_pool: false,
    strategy_module: "cta_h1_profile",
    profile_name: null,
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

interface AdvisorSharedPoolMetrics {
  advisor_realized_pnl: number;
  advisor_unrealized_pnl: number;
  advisor_used_margin: number;
}

async function loadAdvisorSharedPoolMetrics(): Promise<AdvisorSharedPoolMetrics> {
  const { absolute: advisorDbPath } = resolveAdvisorDbReadOnlyPath();
  if (!fs.existsSync(advisorDbPath)) {
    return { advisor_realized_pnl: 0, advisor_unrealized_pnl: 0, advisor_used_margin: 0 };
  }
  let advDb: NodeSqliteDatabase | null = null;
  try {
    advDb = await openAdvisorDbReadOnly(advisorDbPath);
    if (!tableExists(advDb, "advisor_paper_positions")) {
      return { advisor_realized_pnl: 0, advisor_unrealized_pnl: 0, advisor_used_margin: 0 };
    }
    const closedRow = advDb
      .prepare(
        "SELECT COALESCE(SUM(realized_pnl_usdt), 0.0) AS total_pnl FROM advisor_paper_positions WHERE status != 'OPEN'",
      )
      .get();
    const advisorRealizedPnl = asNumber(closedRow?.total_pnl, 0);

    const openRows = listPaperPositions(advDb, { status: "OPEN" });
    if (openRows.length === 0) {
      return {
        advisor_realized_pnl: advisorRealizedPnl,
        advisor_unrealized_pnl: 0,
        advisor_used_margin: 0,
      };
    }
    const openSymbols = openRows.map((r) => String(r.symbol ?? ""));
    const livePrices = await fetchLiveMarkPrices(openSymbols);
    let advisorUnrealizedPnl = 0;
    let advisorUsedMargin = 0;
    for (const row of openRows) {
      const mapped = mapPaperPositionRow(row, livePrices);
      advisorUnrealizedPnl +=
        typeof mapped.unrealized_pnl_usdt === "number" && Number.isFinite(mapped.unrealized_pnl_usdt)
          ? mapped.unrealized_pnl_usdt
          : 0;
      advisorUsedMargin += Number.isFinite(mapped.margin_allocated_usdt)
        ? mapped.margin_allocated_usdt
        : 0;
    }
    return {
      advisor_realized_pnl: advisorRealizedPnl,
      advisor_unrealized_pnl: advisorUnrealizedPnl,
      advisor_used_margin: advisorUsedMargin,
    };
  } catch {
    return { advisor_realized_pnl: 0, advisor_unrealized_pnl: 0, advisor_used_margin: 0 };
  } finally {
    try {
      advDb?.close();
    } catch {
      // ignore close errors
    }
  }
}

interface LoadedPlaybookData {
  summary: PlaybookSummary;
  state: PlaybookStatePayload;
  latest_audit: PlaybookBarAudit | null;
  equity_series: PlaybookEquityPoint[];
}

function loadPlaybookFromDb(
  db: NodeSqliteDatabase | null,
  cfg: PlaybookConfig,
  dateUtc: string,
  advisorMetrics: AdvisorSharedPoolMetrics | null = null,
): LoadedPlaybookData {
  const accountKey = cfg.account_key;
  let acctRow: Record<string, unknown> | undefined;
  let posRows: Record<string, unknown>[] = [];
  let tradeRows: Record<string, unknown>[] = [];
  let cycleRow: Record<string, unknown> | undefined;
  let auditRow: Record<string, unknown> | undefined;
  let snapshotRows: Record<string, unknown>[] = [];
  let riskRow: Record<string, unknown> | undefined;

  if (db) {
    if (tableExists(db, "paper_account_state")) {
      acctRow = db
        .prepare("SELECT * FROM paper_account_state WHERE account_key = ? LIMIT 1")
        .get(accountKey);
    }
    if (tableExists(db, "paper_positions")) {
      posRows = db
        .prepare("SELECT * FROM paper_positions WHERE account_key = ? ORDER BY opened_at_ms ASC")
        .all(accountKey);
    }
    if (tableExists(db, "paper_trades")) {
      tradeRows = db
        .prepare("SELECT * FROM paper_trades WHERE account_key = ? ORDER BY closed_at_ms ASC")
        .all(accountKey);
    }
    if (tableExists(db, "paper_cycles")) {
      if (tableHasColumn(db, "paper_cycles", "account_key")) {
        cycleRow = db
          .prepare("SELECT * FROM paper_cycles WHERE account_key = ? ORDER BY id DESC LIMIT 1")
          .get(accountKey);
      } else if (cfg.is_primary) {
        cycleRow = db
          .prepare("SELECT * FROM paper_cycles WHERE strategy_version = ? ORDER BY id DESC LIMIT 1")
          .get(cfg.profile_name ?? accountKey);
      }
    }
    if (tableExists(db, "paper_bar_audits")) {
      auditRow = db
        .prepare(
          "SELECT * FROM paper_bar_audits WHERE account_key = ? ORDER BY bar_close_ms DESC, scanned_at_utc DESC LIMIT 1",
        )
        .get(accountKey);
    }
    if (tableExists(db, "paper_equity_snapshots")) {
      snapshotRows = db
        .prepare(
          "SELECT * FROM (SELECT * FROM paper_equity_snapshots WHERE account_key = ? ORDER BY bar_close_ms DESC, scanned_at_utc DESC LIMIT 1000) ORDER BY bar_close_ms ASC, scanned_at_utc ASC",
        )
        .all(accountKey);
    }
    if (tableExists(db, "daily_risk_state")) {
      riskRow = db
        .prepare(
          "SELECT * FROM daily_risk_state WHERE account_key = ? AND date_utc = ? LIMIT 1",
        )
        .get(accountKey, dateUtc);
    }
  }

  // Fallback to per-playbook derived JSON snapshot only if DB has no state row yet
  let jsonFallback: Record<string, unknown> | null = null;
  if (!acctRow) {
    jsonFallback =
      readJsonWithFallback<Record<string, unknown>>(`paper_state_${accountKey}.json`) ??
      (cfg.is_primary ? readJsonWithFallback<Record<string, unknown>>("paper_state.json") : null);
  }

  const diagnostics = auditRow
    ? safeParseJson<Record<string, PlaybookCoinDiagnosticPayload>>(auditRow.diagnostics_json, {})
    : {};
  const filterSkips = auditRow
    ? safeParseJson<Record<string, number>>(auditRow.filter_skips_json, {})
    : {};
  const auditErrors = auditRow ? safeParseJson<string[]>(auditRow.errors_json, []) : [];
  const cycleErrors = cycleRow ? safeParseJson<string[]>(cycleRow.errors_json, []) : [];

  const latestAudit: PlaybookBarAudit | null = auditRow
    ? {
        scanned_at_utc: String(auditRow.scanned_at_utc ?? ""),
        bar_close_ms: asNumber(auditRow.bar_close_ms, 0),
        strategy_version: String(auditRow.strategy_version ?? cfg.strategy_module),
        macro_regime: String(auditRow.macro_regime ?? "ALLOW"),
        cb_locked: Boolean(asNumber(auditRow.cb_locked, 0)),
        cb_reason: auditRow.cb_reason ? String(auditRow.cb_reason) : null,
        soak_status: String(auditRow.soak_status ?? "PASS"),
        liquidations_count: asNumber(auditRow.liquidations_count, 0),
        diagnostics,
        filter_skips: filterSkips,
        errors: auditErrors,
        is_sample: Boolean(asNumber(auditRow.is_sample, 0)),
      }
    : null;

  const openPositions: Record<string, PlaybookPositionPayload> = {};
  if (posRows.length > 0) {
    for (const row of posRows) {
      const payload = safeParseJson<Record<string, unknown>>(row.payload_json, {});
      const posKey = String(row.pos_key ?? row.symbol ?? "");
      const symbol = String(row.symbol ?? posKey.split(":")[0] ?? "");
      const diag = diagnostics[symbol];
      const markPrice =
        diag?.live_price ??
        diag?.close ??
        (typeof payload.live_price === "number" ? payload.live_price : null);
      const pos: PlaybookPositionPayload = {
        pos_key: posKey,
        sleeve: String(row.sleeve ?? payload.sleeve ?? "CTA"),
        symbol,
        tier: String(row.tier ?? payload.tier ?? "CORE"),
        direction: String(row.direction ?? payload.direction ?? "LONG"),
        leverage: asNumber(row.leverage ?? payload.leverage, 1),
        margin_allocated_usdt: asNumber(
          row.margin_allocated_usdt ?? payload.margin_allocated_usdt,
          0,
        ),
        est_liq_price: asNumber(row.est_liq_price ?? payload.est_liq_price, 0),
        opened_at_ms: asNumber(row.opened_at_ms ?? payload.opened_at_ms, 0),
        entry: asNumber(row.entry ?? payload.entry, 0),
        qty: asNumber(row.qty ?? payload.qty, 0),
        notional: asNumber(row.notional ?? payload.notional, 0),
        risk_usdt: asNumber(row.risk_usdt ?? payload.risk_usdt, 0),
        trail_stop: asNumber(row.trail_stop ?? payload.trail_stop, 0),
        extreme: asNumber(row.extreme ?? payload.extreme, 0),
        funding_pnl: asNumber(row.funding_pnl ?? payload.funding_pnl, 0),
        legs_filled: asNumber(row.legs_filled ?? payload.legs_filled, 1),
        pending_legs: safeParseJson<Array<{ px?: number; price?: number; qty?: number; filled?: boolean }>>(
          row.pending_legs_json,
          Array.isArray(payload.pending_legs) ? payload.pending_legs : [],
        ),
        live_price: markPrice,
        unrealized_pnl_usdt:
          typeof payload.unrealized_pnl_usdt === "number"
            ? payload.unrealized_pnl_usdt
            : diag && typeof diag.unrealized_pnl_usdt === "number"
              ? diag.unrealized_pnl_usdt
              : null,
      };
      if (pos.unrealized_pnl_usdt === null || pos.unrealized_pnl_usdt === undefined) {
        pos.unrealized_pnl_usdt = computePositionUnrealizedPnl(pos, markPrice);
      }
      openPositions[posKey] = pos;
    }
  } else if (jsonFallback && typeof jsonFallback.open_positions === "object" && jsonFallback.open_positions) {
    const rawMap = jsonFallback.open_positions as Record<string, PlaybookPositionPayload>;
    for (const [k, pos] of Object.entries(rawMap)) {
      const diag = diagnostics[pos.symbol];
      const markPrice = diag?.live_price ?? diag?.close ?? pos.live_price ?? null;
      openPositions[k] = {
        ...pos,
        pos_key: k,
        live_price: markPrice,
        unrealized_pnl_usdt: computePositionUnrealizedPnl(pos, markPrice),
      };
    }
  }

  const closedTrades: PlaybookClosedTradePayload[] =
    tradeRows.length > 0
      ? tradeRows.map((row) => ({
          trade_id: String(row.trade_id ?? ""),
          sleeve: String(row.sleeve ?? "CTA"),
          symbol: String(row.symbol ?? ""),
          direction: String(row.direction ?? "LONG"),
          leverage: asNumber(row.leverage, 5),
          legs_filled: asNumber(row.legs_filled, 1),
          opened_at_ms: asNumber(row.opened_at_ms, 0),
          closed_at_ms: asNumber(row.closed_at_ms, 0),
          entry: asNumber(row.entry, 0),
          exit: asNumber(row.exit, 0),
          net_pnl: asNumber(row.net_pnl, 0),
          net_r: asNumber(row.net_r, 0),
          fees: asNumber(row.fees, 0),
          funding: asNumber(row.funding, 0),
          equity_after: asNumber(row.equity_after, 0),
          exit_reason: String(row.exit_reason ?? ""),
        }))
      : Array.isArray(jsonFallback?.closed_trades)
        ? (jsonFallback.closed_trades as PlaybookClosedTradePayload[])
        : [];

  const startEquity = asNumber(
    acctRow?.initial_equity_usdt ?? jsonFallback?.initial_equity_usdt,
    cfg.initial_equity,
  );
  const equityUsdt = asNumber(
    acctRow?.equity_usdt ?? jsonFallback?.equity_usdt,
    cfg.initial_equity,
  );

  const openUpnlSum = Object.values(openPositions).reduce(
    (acc, pos) => acc + (typeof pos.unrealized_pnl_usdt === "number" ? pos.unrealized_pnl_usdt : 0),
    0,
  );
  const latestSnap = snapshotRows.length > 0 ? snapshotRows[snapshotRows.length - 1] : undefined;
  const hasAnyUpnl = Object.values(openPositions).some(
    (pos) => typeof pos.unrealized_pnl_usdt === "number",
  );
  const mtmEquity = latestSnap
    ? asNumber(latestSnap.mtm_equity_usdt, equityUsdt)
    : hasAnyUpnl
      ? Number((equityUsdt + openUpnlSum).toFixed(2))
      : equityUsdt;

  const peakMtm = asNumber(
    acctRow?.peak_mtm_equity ?? latestSnap?.peak_mtm_equity ?? jsonFallback?.peak_mtm_equity,
    Math.max(startEquity, mtmEquity),
  );
  const mtmDdPct = asNumber(
    acctRow?.mtm_dd_pct ?? latestSnap?.mtm_dd_pct ?? jsonFallback?.mtm_dd_pct,
    peakMtm > 0 ? Math.max(0, ((peakMtm - mtmEquity) / peakMtm) * 100) : 0,
  );

  const netReturnPct =
    startEquity > 0 ? Number((((mtmEquity / startEquity) - 1) * 100).toFixed(2)) : 0;

  // Profit factor & Win %
  let winsCount = 0;
  let grossProfit = 0;
  let grossLoss = 0;
  for (const t of closedTrades) {
    if (t.net_pnl > 0) {
      winsCount += 1;
      grossProfit += t.net_pnl;
    } else if (t.net_pnl < 0) {
      grossLoss += Math.abs(t.net_pnl);
    }
  }
  const tradesCount = Math.max(
    closedTrades.length,
    asNumber(acctRow?.closed_count ?? jsonFallback?.closed_count, 0),
  );
  const winRatePct =
    closedTrades.length > 0
      ? Number(((winsCount / closedTrades.length) * 100).toFixed(1))
      : null;
  const profitFactor =
    closedTrades.length === 0
      ? null
      : grossLoss > 0
        ? Number((grossProfit / grossLoss).toFixed(2))
        : grossProfit > 0
          ? 99.9
          : 0;

  // Equity series: prefer paper_equity_snapshots, else reconstruct from closedTrades
  let equitySeries: PlaybookEquityPoint[] = [];
  if (snapshotRows.length > 0) {
    equitySeries = snapshotRows.map((row) => {
      const mtmEq = asNumber(row.mtm_equity_usdt, asNumber(row.equity_usdt, startEquity));
      return {
        timestamp_ms: asNumber(row.bar_close_ms, 0),
        scanned_at_utc: String(row.scanned_at_utc ?? ""),
        equity_usdt: asNumber(row.equity_usdt, startEquity),
        mtm_equity_usdt: mtmEq,
        mtm_dd_pct: asNumber(row.mtm_dd_pct, 0),
        return_pct: startEquity > 0 ? Number((((mtmEq / startEquity) - 1) * 100).toFixed(3)) : 0,
        is_sample: Boolean(asNumber(row.is_sample, 0)),
      };
    });
  } else if (closedTrades.length > 0) {
    const firstOpened = closedTrades[0].opened_at_ms;
    equitySeries = [
      {
        timestamp_ms: firstOpened,
        scanned_at_utc: new Date(firstOpened).toISOString(),
        equity_usdt: startEquity,
        mtm_equity_usdt: startEquity,
        mtm_dd_pct: 0,
        return_pct: 0,
        is_sample: false,
      },
      ...closedTrades.map((t) => ({
        timestamp_ms: t.closed_at_ms,
        scanned_at_utc: new Date(t.closed_at_ms).toISOString(),
        equity_usdt: t.equity_after,
        mtm_equity_usdt: t.equity_after,
        mtm_dd_pct: 0,
        return_pct:
          startEquity > 0 ? Number((((t.equity_after / startEquity) - 1) * 100).toFixed(3)) : 0,
        is_sample: false,
      })),
    ];
  }

  const lastScannedAt =
    latestAudit?.scanned_at_utc ||
    (cycleRow?.scanned_at_utc ? String(cycleRow.scanned_at_utc) : null) ||
    (acctRow?.updated_at_utc ? String(acctRow.updated_at_utc) : null);

  const openPositionsCount = Object.keys(openPositions).length;
  const hasActivity = Boolean(
    lastScannedAt || tradesCount > 0 || openPositionsCount > 0 || equitySeries.length > 0,
  );
  const cbLocked = Boolean(
    latestAudit?.cb_locked ||
      asNumber(cycleRow?.cb_locked, 0) ||
      asNumber(riskRow?.locked, 0),
  );
  const cbReason =
    latestAudit?.cb_reason ?? (riskRow?.lock_reason ? String(riskRow.lock_reason) : null);

  const soakGuard = deriveSoakGuard(cfg, mtmDdPct, latestAudit, hasActivity);
  const combinedErrors = [...auditErrors, ...cycleErrors].filter(Boolean);

  let status: PlaybookSummary["status"] = "ACTIVE";
  if (!hasActivity) {
    status = "AWAITING_SCAN";
  } else if (soakGuard.status === "KILL_TRIGGERED") {
    status = "KILL_TRIGGERED";
  } else if (cbLocked) {
    status = "CB_LOCKED";
  }

  const isSample = Boolean(
    latestAudit?.is_sample || equitySeries.some((pt) => pt.is_sample),
  );

  const strategyVersion = String(
    acctRow?.strategy_version ??
      latestAudit?.strategy_version ??
      jsonFallback?.strategy_version ??
      (cfg.profile_name || cfg.strategy_module),
  );

  const statePayload: PlaybookStatePayload = {
    account_key: accountKey,
    strategy_version: strategyVersion,
    mode: String(acctRow?.mode ?? jsonFallback?.mode ?? "PAPER"),
    initial_equity_usdt: startEquity,
    equity_usdt: equityUsdt,
    mtm_equity_usdt: mtmEquity,
    peak_mtm_equity: peakMtm,
    mtm_dd_pct: Number(mtmDdPct.toFixed(2)),
    h1_tier: acctRow?.h1_tier
      ? String(acctRow.h1_tier)
      : typeof jsonFallback?.h1_tier === "string"
        ? jsonFallback.h1_tier
        : undefined,
    active_risk_pct: asNumber(
      acctRow?.active_risk_pct ?? jsonFallback?.active_risk_pct,
      cfg.risk_pct,
    ),
    open_positions: openPositions,
    closed_count: tradesCount,
    closed_trades: closedTrades,
    last_bar_ms_by_symbol: safeParseJson<Record<string, number>>(
      acctRow?.last_bar_ms_json,
      (jsonFallback?.last_bar_ms_by_symbol as Record<string, number>) ?? {},
    ),
  };

  const coreUsedMargin = Object.values(openPositions).reduce(
    (acc, pos) => acc + (typeof pos.margin_allocated_usdt === "number" ? pos.margin_allocated_usdt : 0),
    0,
  );
  let sharedPool: SharedPoolBreakdown | null = null;
  if (cfg.shared_advisor_pool && advisorMetrics) {
    const advisorRealized = advisorMetrics.advisor_realized_pnl;
    const advisorUnrealized = advisorMetrics.advisor_unrealized_pnl;
    const advisorNet = advisorRealized + advisorUnrealized;
    const combinedMtm = mtmEquity + advisorRealized + advisorUnrealized;
    const combinedFree = Math.max(
      0,
      equityUsdt + advisorRealized - coreUsedMargin - advisorMetrics.advisor_used_margin,
    );
    sharedPool = {
      core_mtm_equity_usdt: Number(mtmEquity.toFixed(2)),
      core_closed_equity_usdt: Number(equityUsdt.toFixed(2)),
      core_used_margin_usdt: Number(coreUsedMargin.toFixed(2)),
      advisor_realized_pnl_usdt: Number(advisorRealized.toFixed(2)),
      advisor_unrealized_pnl_usdt: Number(advisorUnrealized.toFixed(2)),
      advisor_net_pnl_usdt: Number(advisorNet.toFixed(2)),
      advisor_used_margin_usdt: Number(advisorMetrics.advisor_used_margin.toFixed(2)),
      combined_mtm_equity_usdt: Number(combinedMtm.toFixed(2)),
      combined_free_margin_usdt: Number(combinedFree.toFixed(2)),
    };
  }

  const summary: PlaybookSummary = {
    account_key: accountKey,
    label: cfg.label,
    enabled: cfg.enabled,
    is_primary: cfg.is_primary,
    shared_advisor_pool: cfg.shared_advisor_pool,
    strategy_module: cfg.strategy_module,
    color_token: cfg.color_token,
    start_equity_usdt: Number(startEquity.toFixed(2)),
    equity_usdt: Number(equityUsdt.toFixed(2)),
    mtm_equity_usdt: Number(mtmEquity.toFixed(2)),
    ...(sharedPool
      ? {
          combined_mtm_equity_usdt: sharedPool.combined_mtm_equity_usdt,
          combined_free_margin_usdt: sharedPool.combined_free_margin_usdt,
          shared_pool: sharedPool,
        }
      : { shared_pool: null }),
    net_return_pct: netReturnPct,
    mtm_dd_pct: Number(mtmDdPct.toFixed(2)),
    h1_tier: statePayload.h1_tier ?? null,
    active_risk_pct: statePayload.active_risk_pct,
    soak_guard: soakGuard,
    profit_factor: profitFactor,
    win_rate_pct: winRatePct,
    trades_count: tradesCount,
    open_positions_count: openPositionsCount,
    cb_locked: cbLocked,
    cb_reason: cbReason,
    last_scanned_at_utc: lastScannedAt,
    status,
    is_sample: isSample,
    last_error: combinedErrors.length > 0 ? combinedErrors[combinedErrors.length - 1] : null,
  };

  return {
    summary,
    state: statePayload,
    latest_audit: latestAudit,
    equity_series: equitySeries,
  };
}

export async function GET(req: NextRequest) {
  const accountKeyParam = req.nextUrl.searchParams.get("account_key")?.trim() ?? "";
  const resolved = resolveStateDbPath();
  const dateUtc = new Date().toISOString().slice(0, 10);
  const nowUtc = new Date().toISOString();

  let db: NodeSqliteDatabase | null = null;
  try {
    db = await openStateDbReadOnly(resolved);
    const enabledConfigs = loadEnabledPlaybooks();
    const allConfigs = loadPlaybooksConfig();

    if (!accountKeyParam || accountKeyParam.toLowerCase() === "all") {
      const advisorMetrics = enabledConfigs.some((cfg) => cfg.shared_advisor_pool)
        ? await loadAdvisorSharedPoolMetrics()
        : null;
      const summaries: PlaybookSummary[] = [];
      const seriesMap: Record<string, PlaybookEquityPoint[]> = {};
      let hasSample = false;

      for (const cfg of enabledConfigs) {
        const loaded = loadPlaybookFromDb(
          db,
          cfg,
          dateUtc,
          cfg.shared_advisor_pool ? advisorMetrics : null,
        );
        summaries.push(loaded.summary);
        seriesMap[cfg.account_key] = loaded.equity_series;
        if (loaded.summary.is_sample) hasSample = true;
      }

      const body: PlaybooksCompareResponse = {
        mode: "compare",
        db_source: resolved.source,
        db_path: resolved.display,
        has_sample_data: hasSample,
        playbooks: summaries,
        equity_series: seriesMap,
        updated_at_utc: nowUtc,
      };
      return NextResponse.json(body);
    }

    if (!isValidAccountKey(accountKeyParam)) {
      return NextResponse.json({ error: "Invalid account_key format." }, { status: 400 });
    }

    let cfg = allConfigs.find((p) => p.account_key === accountKeyParam) ?? null;
    if (!cfg) {
      let existsInDb = false;
      let dbInitialEq = 10000;
      if (db && tableExists(db, "paper_account_state")) {
        const row = db
          .prepare(
            "SELECT initial_equity_usdt FROM paper_account_state WHERE account_key = ? LIMIT 1",
          )
          .get(accountKeyParam);
        if (row) {
          existsInDb = true;
          dbInitialEq = asNumber(row.initial_equity_usdt, 10000);
        }
      }
      if (!existsInDb) {
        return NextResponse.json(
          { error: `Unknown playbook account_key: ${accountKeyParam}` },
          { status: 404 },
        );
      }
      cfg = buildSyntheticConfig(accountKeyParam, dbInitialEq);
    }

    const advisorMetrics = cfg.shared_advisor_pool ? await loadAdvisorSharedPoolMetrics() : null;
    const loaded = loadPlaybookFromDb(db, cfg, dateUtc, advisorMetrics);
    const detailBody: PlaybookDetailResponse = {
      mode: "detail",
      db_source: resolved.source,
      db_path: resolved.display,
      has_sample_data: loaded.summary.is_sample,
      summary: loaded.summary,
      config: cfg,
      state: loaded.state,
      latest_audit: loaded.latest_audit,
      equity_series: loaded.equity_series,
      updated_at_utc: nowUtc,
    };
    return NextResponse.json(detailBody);
  } catch (err) {
    return NextResponse.json(
      { error: err instanceof Error ? err.message : "Failed to query playbooks state." },
      { status: 500 },
    );
  } finally {
    try {
      db?.close();
    } catch {
      // ignore close errors
    }
  }
}
