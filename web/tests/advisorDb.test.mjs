import assert from "node:assert/strict";
import fs from "node:fs";
import { createRequire } from "node:module";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import {
  ADVISOR_PAPER_POSITIONS_DDL,
  computeRealizedClose,
  computeUnrealizedPnl,
  extractTakeProfit,
  listPaperPositions,
  loadAttributionSummary,
  mapPaperPositionRow,
  resolveLiveOrExplicitPrice,
  resolveProjectRoot,
  selectPaperPositionById,
} from "../src/lib/advisorDb.ts";

const require = createRequire(import.meta.url);

function openMemoryDb() {
  const { DatabaseSync } = require("node:sqlite");
  return new DatabaseSync(":memory:");
}

function seedPosition(db, { positionId, cardId, signalId, status }) {
  db.prepare(
    `INSERT INTO advisor_paper_positions (
      position_id, card_id, signal_id, symbol, direction, status,
      entry_price, initial_stop, trail_stop, est_liq_price, leverage,
      legs_filled, pyramid_legs_json, qty, notional_usdt,
      margin_allocated_usdt, risk_usdt, fees_paid_usdt, opened_at_utc, closed_at_utc, exit_price
    ) VALUES (?, ?, ?, 'BTCUSDT', 'SHORT', ?, 52690.3, 55000.0, 55000.0, 57500.0, 10.0, 1, '[]', 0.01, 526.9, 52.69, 100.0, 0.31, '2026-12-05T01:00:00Z', ?, ?)`,
  ).run(
    positionId,
    cardId,
    signalId,
    status,
    status === "OPEN" ? null : "2026-12-05T05:00:00Z",
    status === "OPEN" ? null : 49500.0,
  );
}

test("extractTakeProfit parses valid positive targets and rejects malformed or non-numeric inputs", () => {
  assert.equal(extractTakeProfit(JSON.stringify({ take_profit: 49380.0 })), 49380.0);
  assert.equal(extractTakeProfit(JSON.stringify({ take_profit: "49380.5" })), 49380.5);
  assert.equal(extractTakeProfit(JSON.stringify({ take_profit: null })), null);
  assert.equal(extractTakeProfit(JSON.stringify({ take_profit: 0 })), null);
  assert.equal(extractTakeProfit(JSON.stringify({ take_profit: -10 })), null);
  assert.equal(extractTakeProfit(JSON.stringify({ take_profit: true })), null);
  assert.equal(extractTakeProfit(JSON.stringify({ take_profit: [49380] })), null);
  assert.equal(extractTakeProfit("{invalid json"), null);
  assert.equal(extractTakeProfit(null), null);
});

test("selectPaperPositionById and listPaperPositions join advisor_signals when present", () => {
  const db = openMemoryDb();
  try {
    db.exec(ADVISOR_PAPER_POSITIONS_DDL);
    db.exec(`CREATE TABLE advisor_signals (id INTEGER PRIMARY KEY, parsed_json TEXT NOT NULL);`);
    db.prepare(`INSERT INTO advisor_signals (id, parsed_json) VALUES (?, ?)`).run(
      1,
      JSON.stringify({ take_profit: 49380.0 }),
    );
    db.prepare(`INSERT INTO advisor_signals (id, parsed_json) VALUES (?, ?)`).run(
      2,
      JSON.stringify({ take_profit: null }),
    );
    seedPosition(db, { positionId: "pos-open", cardId: "card-1", signalId: 1, status: "OPEN" });
    seedPosition(db, { positionId: "pos-closed", cardId: "card-2", signalId: 2, status: "CLOSED_MANUAL" });

    const single = selectPaperPositionById(db, "pos-open");
    assert.ok(single);
    const mappedOpen = mapPaperPositionRow(single, { BTCUSDT: 51000 });
    assert.equal(mappedOpen.take_profit, 49380.0);

    const openRows = listPaperPositions(db, { status: "OPEN" });
    assert.equal(openRows.length, 1);
    assert.equal(mapPaperPositionRow(openRows[0]).take_profit, 49380.0);

    const closedRows = listPaperPositions(db, { status: "CLOSED", limit: 20 });
    assert.equal(closedRows.length, 1);
    assert.equal(mapPaperPositionRow(closedRows[0]).take_profit, null);
  } finally {
    db.close();
  }
});

test("selectPaperPositionById and listPaperPositions fall back safely without advisor_signals table", () => {
  const db = openMemoryDb();
  try {
    db.exec(ADVISOR_PAPER_POSITIONS_DDL);
    seedPosition(db, { positionId: "pos-no-sig-table", cardId: "card-3", signalId: 99, status: "OPEN" });

    const single = selectPaperPositionById(db, "pos-no-sig-table");
    assert.ok(single);
    assert.equal(mapPaperPositionRow(single).take_profit, null);

    const openRows = listPaperPositions(db, { status: "OPEN" });
    assert.equal(openRows.length, 1);
    assert.equal(mapPaperPositionRow(openRows[0]).take_profit, null);
  } finally {
    db.close();
  }
});

test("resolveProjectRoot resolves root from both repo root and web subdirectory", () => {
  const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "advisor-root-"));
  try {
    fs.mkdirSync(path.join(tmpRoot, "advisor"));
    fs.mkdirSync(path.join(tmpRoot, "engine"));
    const webDir = path.join(tmpRoot, "web");
    fs.mkdirSync(webDir);

    assert.equal(resolveProjectRoot(tmpRoot), tmpRoot);
    assert.equal(resolveProjectRoot(webDir), tmpRoot);
  } finally {
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
});

test("resolveLiveOrExplicitPrice fails closed when live price is unavailable and accepts explicit positive prices", async () => {
  const unavailable = await resolveLiveOrExplicitPrice("BTCUSDT", undefined, async () => ({}));
  assert.equal(unavailable.ok, false);
  if (!unavailable.ok) assert.equal(unavailable.status, 503);

  const invalidNeg = await resolveLiveOrExplicitPrice("BTCUSDT", -100, async () => ({ BTCUSDT: 61250.5 }));
  assert.equal(invalidNeg.ok, false);
  if (!invalidNeg.ok) assert.equal(invalidNeg.status, 400);

  const invalidStr = await resolveLiveOrExplicitPrice("BTCUSDT", "abc", async () => ({ BTCUSDT: 61250.5 }));
  assert.equal(invalidStr.ok, false);
  if (!invalidStr.ok) assert.equal(invalidStr.status, 400);

  const live = await resolveLiveOrExplicitPrice("BTCUSDT", undefined, async () => ({ BTCUSDT: 61250.5 }));
  assert.deepEqual(live, { ok: true, price: 61250.5 });

  const explicit = await resolveLiveOrExplicitPrice("BTCUSDT", 60900, async () => ({}));
  assert.deepEqual(explicit, { ok: true, price: 60900 });
});

test("computeUnrealizedPnl and computeRealizedClose net fundingPaidUsdt accurately", () => {
  const upnl = computeUnrealizedPnl("LONG", 100, 110, 2, 0.5, 1.25);
  // gross = 20, exitFee = 110 * 2 * 0.0006 = 0.132, net = 20 - 0.5 - 0.132 - 1.25 = 18.118
  assert.ok(Math.abs(upnl - 18.118) < 1e-6);

  const close = computeRealizedClose("LONG", 100, 110, 2, 0.5, 10, 1.25);
  assert.ok(Math.abs(close.realizedPnl - 18.118) < 1e-6);
  assert.ok(Math.abs(close.realizedR - 1.8118) < 1e-6);
});

test("loadAttributionSummary aggregates sources and counterfactual gates and falls back cleanly", () => {
  const db = openMemoryDb();
  try {
    assert.deepEqual(loadAttributionSummary(db), {
      sources: [],
      gates: [],
      evaluated_count: 0,
      pending_count: 0,
    });

    db.exec(ADVISOR_PAPER_POSITIONS_DDL);
    db.exec(`
      CREATE TABLE advisor_signals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_type TEXT NOT NULL,
        source_chat_name TEXT NOT NULL DEFAULT '',
        grade TEXT NOT NULL,
        reject_reasons_json TEXT NOT NULL DEFAULT '[]',
        parsed_json TEXT NOT NULL DEFAULT '{}'
      );
      CREATE TABLE advisor_signal_counterfactuals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        signal_id INTEGER UNIQUE NOT NULL,
        eval_24h_r REAL,
        eval_24h_outcome TEXT,
        eval_72h_r REAL,
        eval_72h_outcome TEXT,
        status TEXT NOT NULL
      );
    `);

    db.prepare(
      `INSERT INTO advisor_signals (source_type, source_chat_name, grade, reject_reasons_json)
       VALUES ('TELETHON', 'Alpha Desk', 'REJECT', '["COUNTER_TREND_4H_EMA"]')`,
    ).run();
    db.prepare(
      `INSERT INTO advisor_signals (source_type, source_chat_name, grade, reject_reasons_json)
       VALUES ('TELETHON', 'Alpha Desk', 'PASS', '[]')`,
    ).run();
    db.prepare(
      `INSERT INTO advisor_signal_counterfactuals (signal_id, eval_24h_r, eval_24h_outcome, eval_72h_r, eval_72h_outcome, status)
       VALUES (1, 1.5, 'WIN', 2.0, 'WIN', 'COMPLETE')`,
    ).run();

    const summary = loadAttributionSummary(db);
    assert.equal(summary.evaluated_count, 1);
    assert.equal(summary.pending_count, 0);
    assert.equal(summary.sources[0].source_name, "Alpha Desk");
    assert.equal(summary.sources[0].total_signals, 2);
    assert.equal(summary.gates[0].reason_code, "COUNTER_TREND_4H_EMA");
    assert.equal(summary.gates[0].avg_24h_r, 1.5);
    assert.equal(summary.gates[0].avg_72h_r, 2.0);
  } finally {
    db.close();
  }
});
