import fs from "node:fs";
import path from "node:path";
import { NextResponse } from "next/server";
import {
  openAdvisorDbReadWrite,
  resolveDbPath,
  resolveEnvConfig,
  validateLocalMutationRequest,
  type NodeSqliteDatabase,
} from "@/lib/advisorDb";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

const WATCH_CHATS_KV_KEY = "telethon_watch_chats_v1";

function fallbackWatchChats(): string[] {
  return resolveEnvConfig("ADVISOR_WATCH_CHAT_IDS", "")
    .split(",")
    .map((s) => s.trim())
    .filter((s) => s.length > 0);
}

const GENERIC_CHAT_ERROR =
  "Enter a numeric Telegram chat ID (e.g. -1001234567890) or valid @username (5-32 chars)";
const PRIVATE_LINK_ERROR =
  "Private Telegram links cannot be watched by URL — enter the numeric chat ID (e.g. -1001234567890) instead";

function validateAndNormalizeWatchChat(raw: unknown): { value?: string; error?: string } {
  const cleaned = typeof raw === "string" ? raw.trim() : "";
  if (!cleaned || cleaned.length > 128 || /[\r\n\x00-\x1f\s]/.test(cleaned)) {
    return { error: GENERIC_CHAT_ERROR };
  }
  if (/^-?\d{4,20}$/.test(cleaned)) {
    return { value: cleaned };
  }
  const tmeMatch = cleaned.match(
    /^(?:https?:\/\/)?(?:www\.)?(?:t\.me|telegram\.me)\/([^/?#]+)\/?$/i,
  );
  if (tmeMatch) {
    const slug = tmeMatch[1] ?? "";
    const lowerSlug = slug.toLowerCase();
    if (slug.startsWith("+") || lowerSlug === "joinchat" || lowerSlug === "c") {
      return { error: PRIVATE_LINK_ERROR };
    }
    if (/^[A-Za-z][A-Za-z0-9_]{4,31}$/.test(slug)) {
      return { value: `@${slug}` };
    }
    return { error: GENERIC_CHAT_ERROR };
  }
  const userMatch = cleaned.match(/^@([A-Za-z][A-Za-z0-9_]{4,31})$/);
  if (userMatch) {
    return { value: `@${userMatch[1]}` };
  }
  return { error: GENERIC_CHAT_ERROR };
}

function watchChatKey(item: string): string {
  if (/^-?\d+$/.test(item)) return item;
  return item.replace(/^@+/, "").toLowerCase();
}

async function handleWatchChatMutation(request: Request, mode: "ADD" | "REMOVE") {
  const guard = validateLocalMutationRequest(request);
  if (guard) {
    return NextResponse.json({ error: guard.error }, { status: guard.status });
  }

  let body: { chat?: unknown };
  try {
    body = (await request.json()) as { chat?: unknown };
  } catch {
    return NextResponse.json({ error: "Invalid JSON payload" }, { status: 400 });
  }

  const rawChat = typeof body.chat === "string" ? body.chat.trim() : "";
  if (!rawChat || rawChat.length > 128 || /[\r\n\x00-\x1f\s]/.test(rawChat)) {
    return NextResponse.json({ error: GENERIC_CHAT_ERROR }, { status: 400 });
  }
  const normalized = validateAndNormalizeWatchChat(rawChat);
  if (mode === "ADD" && !normalized.value) {
    return NextResponse.json(
      { error: normalized.error ?? GENERIC_CHAT_ERROR },
      { status: 400 },
    );
  }
  const chat = normalized.value ?? rawChat;

  const { absolute: dbPath } = resolveDbPath();
  fs.mkdirSync(path.dirname(dbPath), { recursive: true });

  let db: NodeSqliteDatabase | null = null;
  try {
    db = await openAdvisorDbReadWrite(dbPath);
    const targetKey = watchChatKey(chat);
    const nowIso = new Date().toISOString();
    let updatedChats: string[] = [];

    db.exec("BEGIN IMMEDIATE");
    try {
      db.exec(`
        CREATE TABLE IF NOT EXISTS advisor_kv_state (
          key TEXT PRIMARY KEY,
          value_json TEXT NOT NULL,
          updated_at_utc TEXT NOT NULL
        );
      `);
      const row = db
        .prepare(`SELECT value_json FROM advisor_kv_state WHERE key = ? LIMIT 1`)
        .get(WATCH_CHATS_KV_KEY);
      let current: string[] = fallbackWatchChats();
      if (row && typeof row.value_json === "string") {
        try {
          const parsed: unknown = JSON.parse(row.value_json);
          if (Array.isArray(parsed)) {
            current = parsed
              .map((x) => String(x ?? "").trim())
              .filter((x) => x.length > 0);
          }
        } catch {
          // keep fallback
        }
      }

      if (mode === "ADD") {
        const exists = current.some((item) => watchChatKey(item) === targetKey);
        updatedChats = exists ? current : [...current, chat];
      } else {
        updatedChats = current.filter((item) => watchChatKey(item) !== targetKey);
      }

      db.prepare(
        `INSERT INTO advisor_kv_state (key, value_json, updated_at_utc)
         VALUES (?, ?, ?)
         ON CONFLICT(key) DO UPDATE SET
           value_json = excluded.value_json,
           updated_at_utc = excluded.updated_at_utc`,
      ).run(WATCH_CHATS_KV_KEY, JSON.stringify(updatedChats), nowIso);

      db.exec("COMMIT");
    } catch (txErr) {
      try {
        db.exec("ROLLBACK");
      } catch {
        // ignore
      }
      throw txErr;
    }

    return NextResponse.json({ ok: true, watch_chats: updatedChats });
  } catch (err) {
    console.error("[/api/advisor/watch-chats] failed:", err);
    return NextResponse.json(
      { error: err instanceof Error ? err.message : "Failed to update Telethon watchlist" },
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

export async function POST(request: Request) {
  return handleWatchChatMutation(request, "ADD");
}

export async function DELETE(request: Request) {
  return handleWatchChatMutation(request, "REMOVE");
}
