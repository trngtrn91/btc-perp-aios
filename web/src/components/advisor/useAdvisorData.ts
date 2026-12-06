"use client";

import { useCallback, useEffect, useState } from "react";
import type { AdvisorApiResponse } from "./types";

const POLL_INTERVAL_MS = 15_000;

export interface UseAdvisorDataResult {
  data: AdvisorApiResponse | null;
  loading: boolean;
  refreshing: boolean;
  error: string | null;
  actionError: string | null;
  busyCardId: string | null;
  busyPositionId: string | null;
  busyWatchChat: boolean;
  nowMs: number;
  refresh: () => Promise<void>;
  approveCard: (cardId: string) => Promise<void>;
  addLeg: (positionId: string, expectedLeg?: number) => Promise<void>;
  closePosition: (positionId: string) => Promise<void>;
  addWatchChat: (chat: string) => Promise<boolean>;
  removeWatchChat: (chat: string) => Promise<void>;
  clearActionError: () => void;
}

export function useAdvisorData(): UseAdvisorDataResult {
  const [data, setData] = useState<AdvisorApiResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [busyCardId, setBusyCardId] = useState<string | null>(null);
  const [busyPositionId, setBusyPositionId] = useState<string | null>(null);
  const [busyWatchChat, setBusyWatchChat] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());

  const fetchAdvisor = useCallback(async (isInitial: boolean) => {
    if (!isInitial) setRefreshing(true);
    try {
      const res = await fetch("/api/advisor", { cache: "no-store" });
      if (!res.ok) {
        throw new Error(`HTTP ${res.status}`);
      }
      const json = (await res.json()) as AdvisorApiResponse;
      setData(json);
      setNowMs(Date.now());
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load Advisor data");
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    void fetchAdvisor(true);
    const id = setInterval(() => {
      void fetchAdvisor(false);
    }, POLL_INTERVAL_MS);
    return () => clearInterval(id);
  }, [fetchAdvisor]);

  const refresh = useCallback(async () => {
    await fetchAdvisor(false);
  }, [fetchAdvisor]);

  const approveCard = useCallback(
    async (cardId: string) => {
      setBusyCardId(cardId);
      setActionError(null);
      try {
        const res = await fetch("/api/advisor/positions", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ card_id: cardId }),
        });
        const body = (await res.json().catch(() => ({}))) as { error?: string };
        if (!res.ok) {
          throw new Error(body.error ?? `HTTP ${res.status}`);
        }
        await fetchAdvisor(false);
      } catch (err) {
        setActionError(
          err instanceof Error ? err.message : "Failed to approve card into paper book",
        );
      } finally {
        setBusyCardId(null);
      }
    },
    [fetchAdvisor],
  );

  const mutatePosition = useCallback(
    async (positionId: string, action: "ADD_LEG" | "CLOSE", expectedLeg?: number) => {
      setBusyPositionId(positionId);
      setActionError(null);
      try {
        const payload =
          action === "ADD_LEG" && typeof expectedLeg === "number"
            ? { action, expected_leg: expectedLeg }
            : { action };
        const res = await fetch(
          `/api/advisor/positions/${encodeURIComponent(positionId)}`,
          {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          },
        );
        const body = (await res.json().catch(() => ({}))) as { error?: string };
        if (!res.ok) {
          throw new Error(body.error ?? `HTTP ${res.status}`);
        }
        await fetchAdvisor(false);
      } catch (err) {
        setActionError(
          err instanceof Error ? err.message : `Failed to execute ${action}`,
        );
      } finally {
        setBusyPositionId(null);
      }
    },
    [fetchAdvisor],
  );

  const addLeg = useCallback(
    async (positionId: string, expectedLeg?: number) => {
      await mutatePosition(positionId, "ADD_LEG", expectedLeg);
    },
    [mutatePosition],
  );

  const closePosition = useCallback(
    async (positionId: string) => {
      await mutatePosition(positionId, "CLOSE");
    },
    [mutatePosition],
  );

  const addWatchChat = useCallback(
    async (chat: string): Promise<boolean> => {
      setBusyWatchChat(true);
      setActionError(null);
      try {
        const res = await fetch("/api/advisor/watch-chats", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ chat }),
        });
        const body = (await res.json().catch(() => ({}))) as { error?: string };
        if (!res.ok) {
          throw new Error(body.error ?? `HTTP ${res.status}`);
        }
        await fetchAdvisor(false);
        return true;
      } catch (err) {
        setActionError(err instanceof Error ? err.message : "Failed to add Telethon group");
        return false;
      } finally {
        setBusyWatchChat(false);
      }
    },
    [fetchAdvisor],
  );

  const removeWatchChat = useCallback(
    async (chat: string) => {
      setBusyWatchChat(true);
      setActionError(null);
      try {
        const res = await fetch("/api/advisor/watch-chats", {
          method: "DELETE",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ chat }),
        });
        const body = (await res.json().catch(() => ({}))) as { error?: string };
        if (!res.ok) {
          throw new Error(body.error ?? `HTTP ${res.status}`);
        }
        await fetchAdvisor(false);
      } catch (err) {
        setActionError(err instanceof Error ? err.message : "Failed to remove Telethon group");
      } finally {
        setBusyWatchChat(false);
      }
    },
    [fetchAdvisor],
  );

  const clearActionError = useCallback(() => {
    setActionError(null);
  }, []);

  return {
    data,
    loading,
    refreshing,
    error,
    actionError,
    busyCardId,
    busyPositionId,
    busyWatchChat,
    nowMs,
    refresh,
    approveCard,
    addLeg,
    closePosition,
    addWatchChat,
    removeWatchChat,
    clearActionError,
  };
}
