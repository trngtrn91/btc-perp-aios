import fs from "node:fs";
import { NextResponse } from "next/server";
import {
  SIDE_FRICTION,
  computeRealizedClose,
  computeWeightedAvgEntry,
  fetchLiveMarkPrices,
  mapPaperPositionRow,
  openAdvisorDbReadWrite,
  parsePyramidLegs,
  resolveDbPath,
  validateLocalMutationRequest,
  type NodeSqliteDatabase,
} from "@/lib/advisorDb";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function PATCH(
  request: Request,
  context: { params: Promise<{ id: string }> },
) {
  const guard = validateLocalMutationRequest(request);
  if (guard) {
    return NextResponse.json({ error: guard.error }, { status: guard.status });
  }

  const { id } = await context.params;
  const positionId = decodeURIComponent(id || "").trim();
  if (!positionId) {
    return NextResponse.json({ error: "position id is required" }, { status: 400 });
  }

  let body: { action?: unknown; exit_price?: unknown };
  try {
    body = (await request.json()) as { action?: unknown; exit_price?: unknown };
  } catch {
    return NextResponse.json({ error: "Invalid JSON payload" }, { status: 400 });
  }

  const action = typeof body.action === "string" ? body.action.trim().toUpperCase() : "";
  if (action !== "ADD_LEG" && action !== "CLOSE") {
    return NextResponse.json({ error: "action must be ADD_LEG or CLOSE" }, { status: 400 });
  }

  const { absolute: dbPath } = resolveDbPath();
  if (!fs.existsSync(dbPath)) {
    return NextResponse.json({ error: "Advisor database not found" }, { status: 404 });
  }

  let db: NodeSqliteDatabase | null = null;
  try {
    db = await openAdvisorDbReadWrite(dbPath);
    const existing = db
      .prepare(`SELECT * FROM advisor_paper_positions WHERE position_id = ? LIMIT 1`)
      .get(positionId);

    if (!existing) {
      return NextResponse.json({ error: "Advisor paper position not found" }, { status: 404 });
    }
    if (String(existing.status ?? "") !== "OPEN") {
      return NextResponse.json(
        { error: `Position is already closed (${String(existing.status)})` },
        { status: 409 },
      );
    }

    const symbol = String(existing.symbol ?? "");
    const direction = String(existing.direction ?? "LONG").toUpperCase() === "SHORT" ? "SHORT" : "LONG";

    if (action === "ADD_LEG") {
      const legsFilled = Number(existing.legs_filled ?? 1);
      if (legsFilled >= 3) {
        return NextResponse.json(
          { error: "All 3 pyramid legs are already filled" },
          { status: 400 },
        );
      }

      const legs = parsePyramidLegs(existing.pyramid_legs_json);
      const nextLegNum = legsFilled + 1;
      const nextLeg =
        legs.find((leg) => leg.leg_num === nextLegNum) ?? legs[legsFilled] ?? null;
      if (!nextLeg || nextLeg.notional_usdt <= 0) {
        return NextResponse.json(
          { error: `Missing pyramid leg configuration for Leg ${nextLegNum}` },
          { status: 400 },
        );
      }

      const livePrices = await fetchLiveMarkPrices([symbol]);
      const liveMark = livePrices[symbol];
      const fillPrice =
        typeof liveMark === "number" && liveMark > 0 ? liveMark : nextLeg.price;
      if (!Number.isFinite(fillPrice) || fillPrice <= 0) {
        return NextResponse.json({ error: "Unable to resolve leg fill price" }, { status: 400 });
      }

      const addNotional = nextLeg.notional_usdt;
      const addQty = addNotional / fillPrice;
      const leverage = Math.max(1, Number(existing.leverage ?? 5));
      const addMargin = addNotional / leverage;
      const addFees = addNotional * SIDE_FRICTION;

      const oldQty = Number(existing.qty ?? 0);
      const oldEntry = Number(existing.entry_price ?? 0);
      const newQty = oldQty + addQty;
      const newEntry = computeWeightedAvgEntry(oldEntry, oldQty, fillPrice, addQty);

      db.exec("BEGIN IMMEDIATE");
      try {
        const res = db
          .prepare(
            `UPDATE advisor_paper_positions
             SET entry_price = ?,
                 legs_filled = ?,
                 qty = ?,
                 notional_usdt = notional_usdt + ?,
                 margin_allocated_usdt = margin_allocated_usdt + ?,
                 fees_paid_usdt = fees_paid_usdt + ?
             WHERE position_id = ? AND status = 'OPEN' AND legs_filled = ?`,
          )
          .run(
            newEntry,
            nextLegNum,
            newQty,
            addNotional,
            addMargin,
            addFees,
            positionId,
            legsFilled,
          );
        if (Number(res.changes ?? 0) !== 1) {
          db.exec("ROLLBACK");
          return NextResponse.json(
            { error: "Position state changed concurrently; please refresh" },
            { status: 409 },
          );
        }
        db.exec("COMMIT");
      } catch (txErr) {
        try {
          db.exec("ROLLBACK");
        } catch {
          // ignore
        }
        throw txErr;
      }

      const updated = db
        .prepare(`SELECT * FROM advisor_paper_positions WHERE position_id = ? LIMIT 1`)
        .get(positionId);
      return NextResponse.json({
        ok: true,
        position: updated ? mapPaperPositionRow(updated, { [symbol]: fillPrice }) : null,
      });
    }

    // action === "CLOSE"
    const requestedExit = Number(body.exit_price ?? NaN);
    let exitPrice =
      Number.isFinite(requestedExit) && requestedExit > 0 ? requestedExit : NaN;
    if (!Number.isFinite(exitPrice)) {
      const livePrices = await fetchLiveMarkPrices([symbol]);
      if (typeof livePrices[symbol] === "number" && livePrices[symbol] > 0) {
        exitPrice = livePrices[symbol];
      } else {
        exitPrice = Number(existing.entry_price ?? 0);
      }
    }
    if (!Number.isFinite(exitPrice) || exitPrice <= 0) {
      return NextResponse.json({ error: "Unable to resolve valid exit price" }, { status: 400 });
    }

    const qty = Number(existing.qty ?? 0);
    const entryPrice = Number(existing.entry_price ?? 0);
    const feesPaid = Number(existing.fees_paid_usdt ?? 0);
    const riskUsdt = Number(existing.risk_usdt ?? 0);
    const { totalFees, realizedPnl, realizedR } = computeRealizedClose(
      direction,
      entryPrice,
      exitPrice,
      qty,
      feesPaid,
      riskUsdt,
    );
    const closedAtUtc = new Date().toISOString();

    db.exec("BEGIN IMMEDIATE");
    try {
      const res = db
        .prepare(
          `UPDATE advisor_paper_positions
           SET status = 'CLOSED_MANUAL',
               closed_at_utc = ?,
               exit_price = ?,
               fees_paid_usdt = ?,
               realized_pnl_usdt = ?,
               realized_r_multiple = ?
           WHERE position_id = ? AND status = 'OPEN'`,
        )
        .run(closedAtUtc, exitPrice, totalFees, realizedPnl, realizedR, positionId);
      if (Number(res.changes ?? 0) !== 1) {
        db.exec("ROLLBACK");
        return NextResponse.json(
          { error: "Position is already closed" },
          { status: 409 },
        );
      }
      db.exec("COMMIT");
    } catch (txErr) {
      try {
        db.exec("ROLLBACK");
      } catch {
        // ignore
      }
      throw txErr;
    }

    const updated = db
      .prepare(`SELECT * FROM advisor_paper_positions WHERE position_id = ? LIMIT 1`)
      .get(positionId);
    return NextResponse.json({
      ok: true,
      position: updated ? mapPaperPositionRow(updated, {}) : null,
    });
  } catch (err) {
    console.error("[PATCH /api/advisor/positions/[id]] failed:", err);
    return NextResponse.json(
      { error: err instanceof Error ? err.message : "Failed to update paper position" },
      { status: 500 },
    );
  } finally {
    try {
      db?.close();
    } catch {
      // ignore
    }
  }
}
