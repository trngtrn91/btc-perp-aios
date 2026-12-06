import fs from "node:fs";
import path from "node:path";
import {
  loadNodeSqlite,
  PROJECT_ROOT,
  readDotEnvValue,
  type NodeSqliteDatabase,
} from "./advisorDb";

export interface ResolvedStateDb {
  absolute: string;
  display: string;
  source: "env" | "worktree" | "sibling_ro" | "missing";
  exists: boolean;
}

const SIBLING_ROOT = path.resolve(PROJECT_ROOT, "..", "btc-perp-aios");

export function resolveStateDbPath(): ResolvedStateDb {
  const envConfigured =
    process.env.STATE_DB_PATH?.trim() ||
    process.env.ADVISOR_STATE_DB_PATH?.trim() ||
    readDotEnvValue("STATE_DB_PATH")?.trim() ||
    readDotEnvValue("ADVISOR_STATE_DB_PATH")?.trim();

  if (envConfigured) {
    const absolute = path.isAbsolute(envConfigured)
      ? envConfigured
      : path.resolve(PROJECT_ROOT, envConfigured);
    return {
      absolute,
      display: (path.relative(PROJECT_ROOT, absolute) || envConfigured).replace(/\\/g, "/"),
      source: "env",
      exists: fs.existsSync(absolute),
    };
  }

  const localDb = path.join(PROJECT_ROOT, "data", "state.sqlite");
  if (fs.existsSync(localDb)) {
    return {
      absolute: localDb,
      display: "data/state.sqlite",
      source: "worktree",
      exists: true,
    };
  }

  const siblingDb = path.join(SIBLING_ROOT, "data", "state.sqlite");
  if (fs.existsSync(siblingDb)) {
    return {
      absolute: siblingDb,
      display: "../btc-perp-aios/data/state.sqlite",
      source: "sibling_ro",
      exists: true,
    };
  }

  return {
    absolute: localDb,
    display: "data/state.sqlite",
    source: "missing",
    exists: false,
  };
}

export function resolveDataDirReadOnly(): string {
  const localData = path.join(PROJECT_ROOT, "data");
  if (fs.existsSync(localData)) {
    return localData;
  }
  const siblingData = path.join(SIBLING_ROOT, "data");
  if (fs.existsSync(siblingData)) {
    return siblingData;
  }
  return localData;
}

export async function openStateDbReadOnly(
  resolved: ResolvedStateDb = resolveStateDbPath(),
): Promise<NodeSqliteDatabase | null> {
  if (!resolved.exists) {
    return null;
  }
  const { DatabaseSync } = await loadNodeSqlite();
  const db = new DatabaseSync(resolved.absolute, { readOnly: true, timeout: 5000 });
  db.exec("PRAGMA query_only = ON;");
  return db;
}

export function readJsonWithFallback<T = unknown>(relPath: string): T | null {
  const localFile = path.join(PROJECT_ROOT, "data", relPath);
  if (fs.existsSync(localFile)) {
    try {
      return JSON.parse(fs.readFileSync(localFile, "utf8")) as T;
    } catch {
      // fall through
    }
  }
  const siblingFile = path.join(SIBLING_ROOT, "data", relPath);
  if (fs.existsSync(siblingFile)) {
    try {
      return JSON.parse(fs.readFileSync(siblingFile, "utf8")) as T;
    } catch {
      return null;
    }
  }
  return null;
}
