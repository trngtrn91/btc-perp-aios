import fs from "node:fs";
import { NextResponse } from "next/server";
import {
  SIDE_FRICTION,
  computeRealizedClose,
  computeWeightedAvgEntry,
  mapPaperPositionRow,
  openAdvisorDbReadWrite,
  parsePyramidLegs,
  resolveDbPath,
  resolveLiveOrExplicitPrice,
  selectPaperPositionById,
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
  let positionId = "";
  try {
    positionId = decodeURIComponent(id || "").trim();
  } catch {
    return NextResponse.json({ error: "Invalid position id encoding" }, { status: 400 });
  }
  if (!positionId) {
    return NextResponse.json({ error: "position id is required" }, { status: 400 });
  }

  let body: { action?: unknown; expected_leg?: unknown; fill_price?: unknown; exit_price?: unknown };
  try {
    body = (await request.json()) as {
      action?: unknown;
      expected_leg?: unknown;
      fill_price?: unknown;
      exit_price?: unknown;
    };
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

    if (action === "ADD_LEG") {
      const legsFilled = Number(existing.legs_filled ?? 1);
      if (body.expected_leg !== undefined && body.expected_leg !== null) {
        const expectedLeg = Number(body.expected_leg);
        if (!Number.isInteger(expectedLeg) || expectedLeg !== legsFilled + 1) {
          return NextResponse.json(
            {
              error: `Expected Leg ${String(body.expected_leg)} but position is currently on Leg ${legsFilled}; please refresh`,
            },
            { status: 409 },
          );
        }
      }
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

      const resolved = await resolveLiveOrExplicitPrice(symbol, body.fill_price);
      if (!resolved.ok) {
        return NextResponse.json({ error: resolved.error }, { status: resolved.status });
      }
      const fillPrice = resolved.price;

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

      const updated = selectPaperPositionById(db, positionId);
      return NextResponse.json({
        ok: true,
        position: updated ? mapPaperPositionRow(updated, { [symbol]: fillPrice }) : null,
      });
    }

    // action === "CLOSE"
    const resolvedClose = await resolveLiveOrExplicitPrice(symbol, body.exit_price);
    if (!resolvedClose.ok) {
      return NextResponse.json({ error: resolvedClose.error }, { status: resolvedClose.status });
    }
    const exitPrice = resolvedClose.price;
    const closedAtUtc = new Date().toISOString();

    db.exec("BEGIN IMMEDIATE");
    try {
      const lockedRow = db
        .prepare(`SELECT * FROM advisor_paper_positions WHERE position_id = ? LIMIT 1`)
        .get(positionId);
      if (!lockedRow || String(lockedRow.status ?? "") !== "OPEN") {
        db.exec("ROLLBACK");
        return NextResponse.json(
          { error: "Position is already closed" },
          { status: 409 },
        );
      }

      const lockedDirection =
        String(lockedRow.direction ?? "LONG").toUpperCase() === "SHORT" ? "SHORT" : "LONG";
      const qty = Number(lockedRow.qty ?? 0);
      const entryPrice = Number(lockedRow.entry_price ?? 0);
      const feesPaid = Number(lockedRow.fees_paid_usdt ?? 0);
      const fundingPaid = Number(lockedRow.funding_paid_usdt ?? 0);
      const riskUsdt = Number(lockedRow.risk_usdt ?? 0);
      const { totalFees, realizedPnl, realizedR } = computeRealizedClose(
        lockedDirection,
        entryPrice,
        exitPrice,
        qty,
        feesPaid,
        riskUsdt,
        Number.isFinite(fundingPaid) ? fundingPaid : 0,
      );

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

    const updated = selectPaperPositionById(db, positionId);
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
