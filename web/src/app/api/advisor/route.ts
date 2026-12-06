import fs from "node:fs";
import { NextResponse } from "next/server";
import type {
  AdvisorApiResponse,
  AdvisorPaperPosition,
  IntelItem,
  ManualCardItem,
  PreNycBrief,
  SignalAuditItem,
} from "@/components/advisor/types";
import {
  DEFAULT_LLM_DAILY_CAP,
  fetchLiveMarkPrices,
  isFutureIso,
  mapPaperPositionRow,
  openAdvisorDbReadOnly,
  parseJsonStringArray,
  parsePyramidLegs,
  resolveDbPath,
  resolveEnvConfig,
  tableExists,
  type NodeSqliteDatabase,
} from "@/lib/advisorDb";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

function defaultWatchChatsFromEnv(): string[] {
  const raw = resolveEnvConfig("ADVISOR_WATCH_CHAT_IDS", "");
  return raw
    .split(",")
    .map((s) => s.trim())
    .filter((s) => s.length > 0);
}

function emptyPayload(dbDisplay: string, dailyCap: number): AdvisorApiResponse {
  return {
    available: false,
    db_path: dbDisplay,
    generated_at_utc: new Date().toISOString(),
    status: {
      latest_brief_at_utc: null,
      latest_brief_date_ict: null,
      latest_brief_status: null,
      llm_calls_today: 0,
      llm_daily_cap: dailyCap,
      active_card_count: 0,
      active_intel_count: 0,
      recent_signal_count: 0,
      open_paper_count: 0,
      closed_paper_count: 0,
      advisor_realized_pnl_usdt: 0,
    },
    active_cards: [],
    recent_signals: [],
    active_intel: [],
    latest_brief: null,
    open_paper_positions: [],
    closed_paper_positions: [],
    approved_card_ids: [],
    watch_chats: defaultWatchChatsFromEnv(),
  };
}

export async function GET() {
  const { absolute: dbPath, display: dbDisplay } = resolveDbPath();
  const capRaw = Number(resolveEnvConfig("ADVISOR_LLM_DAILY_CAP", String(DEFAULT_LLM_DAILY_CAP)));
  const llmDailyCap =
    Number.isFinite(capRaw) && capRaw > 0 ? Math.floor(capRaw) : DEFAULT_LLM_DAILY_CAP;

  if (!fs.existsSync(dbPath)) {
    return NextResponse.json(emptyPayload(dbDisplay, llmDailyCap));
  }

  let db: NodeSqliteDatabase | null = null;
  try {
    db = await openAdvisorDbReadOnly(dbPath);
    const nowMs = Date.now();
    const todayUtc = new Date(nowMs).toISOString().slice(0, 10);

    const cardRows = tableExists(db, "advisor_manual_cards")
      ? db
          .prepare(
            `SELECT card_id, signal_id, symbol, direction, entry_low, entry_high, entry_ref,
                    initial_stop, sl_distance_pct, atr14_pct, suggested_leverage, est_liq_price,
                    equity_snapshot_usdt, risk_pct_applied, macro_size_mult, funding_size_mult,
                    warnings_json, risk_usdt, full_notional_usdt, full_qty,
                    leg1_notional_usdt, leg1_qty, leg1_margin_usdt, pyramid_legs_json,
                    rendered_text, delivered_to_telegram, created_at_utc, expires_at_utc
             FROM advisor_manual_cards
             ORDER BY created_at_utc DESC
             LIMIT 50`,
          )
          .all()
      : [];

    const activeCards: ManualCardItem[] = cardRows
      .filter((row) => isFutureIso(row.expires_at_utc, nowMs))
      .map((row) => ({
        card_id: String(row.card_id ?? ""),
        signal_id: row.signal_id === null || row.signal_id === undefined ? null : Number(row.signal_id),
        symbol: String(row.symbol ?? ""),
        direction: String(row.direction ?? "LONG").toUpperCase() === "SHORT" ? "SHORT" : "LONG",
        entry_low: Number(row.entry_low ?? 0),
        entry_high: Number(row.entry_high ?? 0),
        entry_ref: Number(row.entry_ref ?? 0),
        initial_stop: Number(row.initial_stop ?? 0),
        sl_distance_pct: Number(row.sl_distance_pct ?? 0),
        atr14_pct: Number(row.atr14_pct ?? 0),
        suggested_leverage: Number(row.suggested_leverage ?? 0),
        est_liq_price: Number(row.est_liq_price ?? 0),
        equity_snapshot_usdt: Number(row.equity_snapshot_usdt ?? 0),
        risk_pct_applied: Number(row.risk_pct_applied ?? 0),
        macro_size_mult: Number(row.macro_size_mult ?? 1),
        funding_size_mult: Number(row.funding_size_mult ?? 1),
        warnings: parseJsonStringArray(row.warnings_json),
        risk_usdt: Number(row.risk_usdt ?? 0),
        full_notional_usdt: Number(row.full_notional_usdt ?? 0),
        full_qty: Number(row.full_qty ?? 0),
        leg1_notional_usdt: Number(row.leg1_notional_usdt ?? 0),
        leg1_qty: Number(row.leg1_qty ?? 0),
        leg1_margin_usdt: Number(row.leg1_margin_usdt ?? 0),
        pyramid_legs: parsePyramidLegs(row.pyramid_legs_json),
        rendered_text: String(row.rendered_text ?? ""),
        delivered_to_telegram: Boolean(row.delivered_to_telegram),
        created_at_utc: String(row.created_at_utc ?? ""),
        expires_at_utc: String(row.expires_at_utc ?? ""),
      }));

    const signalRows = tableExists(db, "advisor_signals")
      ? db
          .prepare(
            `SELECT id, source_type, source_chat_name, symbol, direction, grade,
                    reject_reasons_json, confidence, created_at_utc, expires_at_utc
             FROM advisor_signals
             ORDER BY id DESC
             LIMIT 25`,
          )
          .all()
      : [];

    const recentSignals: SignalAuditItem[] = signalRows.map((row) => ({
      id: Number(row.id ?? 0),
      source_type: String(row.source_type ?? ""),
      source_chat_name: row.source_chat_name ? String(row.source_chat_name) : null,
      symbol: row.symbol ? String(row.symbol) : null,
      direction: row.direction ? String(row.direction) : null,
      grade: String(row.grade ?? "IGNORED"),
      reject_reasons: parseJsonStringArray(row.reject_reasons_json),
      confidence: row.confidence === null || row.confidence === undefined ? null : Number(row.confidence),
      created_at_utc: String(row.created_at_utc ?? ""),
      expires_at_utc: String(row.expires_at_utc ?? ""),
    }));

    const intelRows = tableExists(db, "advisor_intel_items")
      ? db
          .prepare(
            `SELECT id, source_type, source_url, ticker, bias, key_levels_json,
                    timeframe, summary, parser_backend, created_at_utc, expires_at_utc
             FROM advisor_intel_items
             ORDER BY id DESC
             LIMIT 40`,
          )
          .all()
      : [];

    const activeIntel: IntelItem[] = intelRows
      .filter((row) => isFutureIso(row.expires_at_utc, nowMs))
      .slice(0, 20)
      .map((row) => ({
        id: Number(row.id ?? 0),
        source_type: String(row.source_type ?? "NOTE"),
        source_url: row.source_url ? String(row.source_url) : null,
        ticker: row.ticker ? String(row.ticker) : null,
        bias: String(row.bias ?? "NEUTRAL"),
        key_levels: parseJsonStringArray(row.key_levels_json),
        timeframe: row.timeframe ? String(row.timeframe) : null,
        summary: String(row.summary ?? ""),
        parser_backend: row.parser_backend ? String(row.parser_backend) : null,
        created_at_utc: String(row.created_at_utc ?? ""),
        expires_at_utc: String(row.expires_at_utc ?? ""),
      }));

    const briefRow = tableExists(db, "advisor_briefs")
      ? db
          .prepare(
            `SELECT id, brief_date_ict, scheduled_for_utc, sent_at_utc, status, rendered_text
             FROM advisor_briefs
             ORDER BY id DESC
             LIMIT 1`,
          )
          .get()
      : undefined;

    const latestBrief: PreNycBrief | null = briefRow
      ? {
          id: Number(briefRow.id ?? 0),
          brief_date_ict: String(briefRow.brief_date_ict ?? ""),
          scheduled_for_utc: String(briefRow.scheduled_for_utc ?? ""),
          sent_at_utc: briefRow.sent_at_utc ? String(briefRow.sent_at_utc) : null,
          status: String(briefRow.status ?? "DRY_RUN"),
          rendered_text: String(briefRow.rendered_text ?? ""),
        }
      : null;

    let openPaperRows: Record<string, unknown>[] = [];
    let closedPaperRows: Record<string, unknown>[] = [];
    let approvedCardIds: string[] = [];
    let totalClosedCount = 0;
    let totalRealizedPnl = 0;

    if (tableExists(db, "advisor_paper_positions")) {
      const hasSignalsTable = tableExists(db, "advisor_signals");
      openPaperRows = db
        .prepare(
          hasSignalsTable
            ? `SELECT p.*, s.parsed_json AS signal_parsed_json
               FROM advisor_paper_positions p
               LEFT JOIN advisor_signals s ON s.id = p.signal_id
               WHERE p.status = 'OPEN'
               ORDER BY p.opened_at_utc DESC`
            : `SELECT * FROM advisor_paper_positions
               WHERE status = 'OPEN'
               ORDER BY opened_at_utc DESC`,
        )
        .all();

      closedPaperRows = db
        .prepare(
          hasSignalsTable
            ? `SELECT p.*, s.parsed_json AS signal_parsed_json
               FROM advisor_paper_positions p
               LEFT JOIN advisor_signals s ON s.id = p.signal_id
               WHERE p.status != 'OPEN'
               ORDER BY p.closed_at_utc DESC
               LIMIT 20`
            : `SELECT * FROM advisor_paper_positions
               WHERE status != 'OPEN'
               ORDER BY closed_at_utc DESC
               LIMIT 20`,
        )
        .all();

      approvedCardIds = db
        .prepare(`SELECT DISTINCT card_id FROM advisor_paper_positions`)
        .all()
        .map((r) => String(r.card_id ?? ""))
        .filter((s) => s.length > 0);

      const summaryRow = db
        .prepare(
          `SELECT COUNT(*) AS cnt, COALESCE(SUM(realized_pnl_usdt), 0.0) AS total_pnl
           FROM advisor_paper_positions
           WHERE status != 'OPEN'`,
        )
        .get();
      totalClosedCount = Number(summaryRow?.cnt ?? 0);
      totalRealizedPnl = Number(summaryRow?.total_pnl ?? 0);
    }

    const openSymbols = openPaperRows.map((r) => String(r.symbol ?? ""));
    const livePrices = openSymbols.length > 0 ? await fetchLiveMarkPrices(openSymbols) : {};

    const openPaperPositions: AdvisorPaperPosition[] = openPaperRows.map((row) =>
      mapPaperPositionRow(row, livePrices),
    );
    const closedPaperPositions: AdvisorPaperPosition[] = closedPaperRows.map((row) =>
      mapPaperPositionRow(row, {}),
    );

    const hasKvTable = tableExists(db, "advisor_kv_state");
    let llmCallsToday = 0;
    const kvRow = hasKvTable
      ? db
          .prepare(`SELECT value_json FROM advisor_kv_state WHERE key = ? LIMIT 1`)
          .get(`llm_daily:${todayUtc}`)
      : undefined;
    if (kvRow && typeof kvRow.value_json === "string") {
      try {
        const parsed: unknown = JSON.parse(kvRow.value_json);
        if (typeof parsed === "number" && Number.isFinite(parsed)) {
          llmCallsToday = Math.max(0, Math.floor(parsed));
        } else if (typeof parsed === "object" && parsed !== null && "count" in parsed) {
          const cnt = Number((parsed as Record<string, unknown>).count ?? 0);
          if (Number.isFinite(cnt)) llmCallsToday = Math.max(0, Math.floor(cnt));
        }
      } catch {
        llmCallsToday = 0;
      }
    }

    let watchChats: string[] = defaultWatchChatsFromEnv();
    const watchRow = hasKvTable
      ? db
          .prepare(`SELECT value_json FROM advisor_kv_state WHERE key = ? LIMIT 1`)
          .get("telethon_watch_chats_v1")
      : undefined;
    if (watchRow && typeof watchRow.value_json === "string") {
      try {
        const parsedWatch: unknown = JSON.parse(watchRow.value_json);
        if (Array.isArray(parsedWatch)) {
          watchChats = parsedWatch
            .map((x) => String(x ?? "").trim())
            .filter((x) => x.length > 0);
        }
      } catch {
        // fallback to env watchChats
      }
    }

    const payload: AdvisorApiResponse = {
      available: true,
      db_path: dbDisplay,
      generated_at_utc: new Date(nowMs).toISOString(),
      status: {
        latest_brief_at_utc: latestBrief ? (latestBrief.sent_at_utc ?? latestBrief.scheduled_for_utc) : null,
        latest_brief_date_ict: latestBrief ? latestBrief.brief_date_ict : null,
        latest_brief_status: latestBrief ? latestBrief.status : null,
        llm_calls_today: llmCallsToday,
        llm_daily_cap: llmDailyCap,
        active_card_count: activeCards.length,
        active_intel_count: activeIntel.length,
        recent_signal_count: recentSignals.length,
        open_paper_count: openPaperPositions.length,
        closed_paper_count: totalClosedCount,
        advisor_realized_pnl_usdt: totalRealizedPnl,
      },
      active_cards: activeCards,
      recent_signals: recentSignals,
      active_intel: activeIntel,
      latest_brief: latestBrief,
      open_paper_positions: openPaperPositions,
      closed_paper_positions: closedPaperPositions,
      approved_card_ids: approvedCardIds,
      watch_chats: watchChats,
    };

    return NextResponse.json(payload);
  } catch (err) {
    console.error("[/api/advisor] SQLite read failed:", err);
    return NextResponse.json(
      { error: "Failed to read advisor database in read-only mode." },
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
