import crypto from "node:crypto";
import fs from "node:fs";
import { NextResponse } from "next/server";
import {
  SIDE_FRICTION,
  fetchLiveMarkPrices,
  isFutureIso,
  mapPaperPositionRow,
  openAdvisorDbReadWrite,
  resolveDbPath,
  validateLocalMutationRequest,
  type NodeSqliteDatabase,
} from "@/lib/advisorDb";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function POST(request: Request) {
  const guard = validateLocalMutationRequest(request);
  if (guard) {
    return NextResponse.json({ error: guard.error }, { status: guard.status });
  }

  let body: { card_id?: unknown };
  try {
    body = (await request.json()) as { card_id?: unknown };
  } catch {
    return NextResponse.json({ error: "Invalid JSON payload" }, { status: 400 });
  }

  const cardId = typeof body.card_id === "string" ? body.card_id.trim() : "";
  if (!cardId) {
    return NextResponse.json({ error: "card_id is required" }, { status: 400 });
  }

  const { absolute: dbPath } = resolveDbPath();
  if (!fs.existsSync(dbPath)) {
    return NextResponse.json({ error: "Advisor database not found" }, { status: 404 });
  }

  let db: NodeSqliteDatabase | null = null;
  try {
    db = await openAdvisorDbReadWrite(dbPath);
    const card = db
      .prepare(`SELECT * FROM advisor_manual_cards WHERE card_id = ? LIMIT 1`)
      .get(cardId);

    if (!card) {
      return NextResponse.json({ error: "Manual execution card not found" }, { status: 404 });
    }

    const nowMs = Date.now();
    if (!isFutureIso(card.expires_at_utc, nowMs)) {
      return NextResponse.json({ error: "Manual execution card has expired" }, { status: 400 });
    }

    const existing = db
      .prepare(`SELECT position_id FROM advisor_paper_positions WHERE card_id = ? LIMIT 1`)
      .get(cardId);
    if (existing) {
      return NextResponse.json(
        { error: "Signal card has already been approved into the paper book" },
        { status: 409 },
      );
    }

    const symbol = String(card.symbol ?? "");
    const existingOpenSym = db
      .prepare(
        `SELECT position_id FROM advisor_paper_positions WHERE symbol = ? AND status = 'OPEN' LIMIT 1`,
      )
      .get(symbol);
    if (existingOpenSym) {
      return NextResponse.json(
        { error: `An open Advisor paper position already exists for ${symbol}` },
        { status: 409 },
      );
    }

    const livePrices = await fetchLiveMarkPrices([symbol]);
    const liveMark = livePrices[symbol];
    const entryRef = Number(card.entry_ref ?? 0);
    const fillPrice = typeof liveMark === "number" && liveMark > 0 ? liveMark : entryRef;
    if (!Number.isFinite(fillPrice) || fillPrice <= 0) {
      return NextResponse.json({ error: "Unable to resolve valid entry fill price" }, { status: 400 });
    }

    const direction = String(card.direction ?? "LONG").toUpperCase() === "SHORT" ? "SHORT" : "LONG";
    const initialStop = Number(card.initial_stop ?? 0);
    if (
      (direction === "LONG" && fillPrice <= initialStop) ||
      (direction === "SHORT" && fillPrice >= initialStop)
    ) {
      return NextResponse.json(
        { error: "Live mark price has already breached the card initial stop" },
        { status: 400 },
      );
    }

    let notional = Number(card.leg1_notional_usdt ?? 0);
    if (!Number.isFinite(notional) || notional <= 0) {
      notional = Number(card.full_notional_usdt ?? 0) * 0.5;
    }
    const leverage = Math.max(1, Number(card.suggested_leverage ?? 5));
    const qty = notional / fillPrice;
    const margin = notional / leverage;
    const fees = notional * SIDE_FRICTION;
    const positionId = `pos-${symbol.toLowerCase()}-${crypto.randomUUID().replace(/-/g, "").slice(0, 10)}`;
    const openedAtUtc = new Date(nowMs).toISOString();

    db.exec("BEGIN IMMEDIATE");
    try {
      const dupCheck = db
        .prepare(`SELECT position_id FROM advisor_paper_positions WHERE card_id = ? LIMIT 1`)
        .get(cardId);
      if (dupCheck) {
        db.exec("ROLLBACK");
        return NextResponse.json(
          { error: "Signal card has already been approved into the paper book" },
          { status: 409 },
        );
      }

      const dupOpenSym = db
        .prepare(
          `SELECT position_id FROM advisor_paper_positions WHERE symbol = ? AND status = 'OPEN' LIMIT 1`,
        )
        .get(symbol);
      if (dupOpenSym) {
        db.exec("ROLLBACK");
        return NextResponse.json(
          { error: `An open Advisor paper position already exists for ${symbol}` },
          { status: 409 },
        );
      }

      db.prepare(
        `INSERT INTO advisor_paper_positions (
          position_id, card_id, signal_id, symbol, direction, status,
          entry_price, initial_stop, trail_stop, est_liq_price, leverage,
          legs_filled, pyramid_legs_json, qty, notional_usdt,
          margin_allocated_usdt, risk_usdt, fees_paid_usdt, opened_at_utc
        ) VALUES (?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)`,
      ).run(
        positionId,
        cardId,
        card.signal_id === undefined ? null : card.signal_id,
        symbol,
        String(card.direction ?? "LONG").toUpperCase() === "SHORT" ? "SHORT" : "LONG",
        fillPrice,
        Number(card.initial_stop ?? 0),
        Number(card.initial_stop ?? 0),
        Number(card.est_liq_price ?? 0),
        leverage,
        String(card.pyramid_legs_json ?? "[]"),
        qty,
        notional,
        margin,
        Number(card.risk_usdt ?? 0),
        fees,
        openedAtUtc,
      );
      db.exec("COMMIT");
    } catch (txErr) {
      try {
        db.exec("ROLLBACK");
      } catch {
        // ignore rollback error
      }
      throw txErr;
    }

    const created = db
      .prepare(`SELECT * FROM advisor_paper_positions WHERE position_id = ? LIMIT 1`)
      .get(positionId);

    return NextResponse.json(
      {
        ok: true,
        position: created ? mapPaperPositionRow(created, { [symbol]: fillPrice }) : null,
      },
      { status: 201 },
    );
  } catch (err) {
    const msg = err instanceof Error ? err.message : "Failed to approve card to paper book";
    if (msg.toLowerCase().includes("unique")) {
      const conflictMsg = msg.toLowerCase().includes("symbol")
        ? "An open Advisor paper position already exists for this symbol"
        : "Signal card has already been approved into the paper book";
      return NextResponse.json({ error: conflictMsg }, { status: 409 });
    }
    console.error("[POST /api/advisor/positions] failed:", err);
    return NextResponse.json({ error: msg }, { status: 500 });
  } finally {
    try {
      db?.close();
    } catch {
      // ignore close errors
    }
  }
}
