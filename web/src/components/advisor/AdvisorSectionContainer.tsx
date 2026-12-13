"use client";

import { useState } from "react";
import { AlertTriangle, RefreshCw, Terminal, X } from "lucide-react";
import { TechBracketBox, TechButton } from "@/components/ui/TechPrimitives";
import { ActiveIntelList } from "./ActiveIntelList";
import { AdvisorStatusBar } from "./AdvisorStatusBar";
import { CallerAttributionPanel } from "./CallerAttributionPanel";
import { ManualExecutionCard } from "./ManualExecutionCard";
import { PreNycBriefDrawer } from "./PreNycBriefDrawer";
import { SignalAuditTable } from "./SignalAuditTable";
import { TelethonWatchlistCard } from "./TelethonWatchlistCard";
import { type UseAdvisorDataResult } from "./useAdvisorData";

interface AdvisorSectionContainerProps {
  advisor: UseAdvisorDataResult;
}

export function AdvisorSectionContainer({ advisor }: AdvisorSectionContainerProps) {
  const {
    data,
    loading,
    refreshing,
    error,
    actionError,
    busyCardId,
    busyWatchChat,
    nowMs,
    refresh,
    approveCard,
    addWatchChat,
    removeWatchChat,
    clearActionError,
  } = advisor;

  const [briefOpen, setBriefOpen] = useState(false);
  const [intelOpen, setIntelOpen] = useState(false);
  const [auditOpen, setAuditOpen] = useState(false);
  const [attributionOpen, setAttributionOpen] = useState(false);

  const approvedCardSet = new Set(data?.approved_card_ids ?? []);
  const visibleCards = (data?.active_cards ?? []).filter(
    (card) => !approvedCardSet.has(card.card_id),
  );

  const isEmptyState =
    data !== null &&
    (!data.available ||
      (data.active_cards.length === 0 &&
        data.recent_signals.length === 0 &&
        data.active_intel.length === 0 &&
        data.latest_brief === null &&
        data.open_paper_positions.length === 0 &&
        data.closed_paper_positions.length === 0));

  return (
    <section aria-labelledby="advisor-section-heading" className="space-y-4">
      <div className="flex flex-wrap items-end justify-between gap-2">
        <div>
          <span className="font-mono-tech text-[10px] tracking-[0.18em] text-[#5c6370] uppercase">
            Module 02 · Isolated Sidecar Paper Desk
          </span>
          <h2
            id="advisor-section-heading"
            className="text-lg font-bold tracking-tight text-[#0b0c0f]"
          >
            Advisor Sidecar &amp; Manual Execution Cards
          </h2>
        </div>
        <span className="font-mono-tech text-[11px] text-[#5c6370]">
          AUTO-SYNC 15S · CORE ENGINE ISOLATED
        </span>
      </div>

      {error ? (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-3 border border-rose-300 bg-rose-50 px-4 py-3 text-xs text-rose-700"
        >
          <div className="flex items-center gap-2">
            <AlertTriangle aria-hidden="true" className="h-4 w-4 shrink-0" />
            <span>Advisor API notice: {error}</span>
          </div>
          <TechButton
            onClick={() => void refresh()}
            className="inline-flex items-center gap-1.5 border-rose-300 px-2.5 py-1 text-[10px] text-rose-800 hover:border-rose-500"
          >
            <RefreshCw aria-hidden="true" className="h-3 w-3" />
            RETRY
          </TechButton>
        </div>
      ) : null}

      {actionError ? (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-3 border border-amber-300 bg-amber-50 px-4 py-3 text-xs text-amber-900"
        >
          <div className="flex items-center gap-2">
            <AlertTriangle aria-hidden="true" className="h-4 w-4 shrink-0 text-amber-700" />
            <span>Paper action notice: {actionError}</span>
          </div>
          <button
            type="button"
            onClick={clearActionError}
            className="font-mono-tech inline-flex cursor-pointer items-center gap-1 border border-amber-300 bg-white px-2 py-0.5 text-[10px] text-amber-900 uppercase hover:border-amber-500"
          >
            <X aria-hidden="true" className="h-3 w-3" />
            DISMISS
          </button>
        </div>
      ) : null}

      {loading ? (
        <div aria-busy="true" className="space-y-4">
          <div className="h-12 animate-pulse border border-[#dde1e7] bg-white" />
          <div className="h-56 animate-pulse border border-[#dde1e7] bg-white" />
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            <div className="h-48 animate-pulse border border-[#dde1e7] bg-white" />
            <div className="h-48 animate-pulse border border-[#dde1e7] bg-white" />
          </div>
        </div>
      ) : data ? (
        <>
          <AdvisorStatusBar
            available={data.available}
            dbPath={data.db_path}
            generatedAtUtc={data.generated_at_utc}
            status={data.status}
            isRefreshing={refreshing}
            onRefresh={() => void refresh()}
          />

          <TelethonWatchlistCard
            watchChats={data.watch_chats ?? []}
            isBusy={busyWatchChat}
            onAdd={addWatchChat}
            onRemove={removeWatchChat}
          />

          {isEmptyState ? (
            <TechBracketBox className="bg-white p-6">
              <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
                <div className="space-y-2">
                  <div className="flex items-center gap-2">
                    <Terminal aria-hidden="true" className="h-4 w-4 text-[#0b0c0f]" />
                    <h3 className="text-sm font-bold tracking-tight text-[#0b0c0f]">
                      {data.available
                        ? "Advisor Database Linked — Waiting for First Setup or Intel"
                        : "Advisor Database Not Found (Standby Mode)"}
                    </h3>
                  </div>
                  <p className="max-w-2xl text-xs leading-relaxed text-[#5c6370]">
                    {data.available
                      ? "No active manual execution cards, graded signals, X/YouTube intel, or Pre-NYC briefs are stored yet. Grade a setup or drop a link in @btcperp_advisor_bot to populate this desk."
                      : `No SQLite database was found at ${data.db_path}. Once the read-only Advisor sidecar creates data/advisor.sqlite, cards, intel, gate audit logs, and Pre-NYC briefs will appear here automatically.`}
                  </p>
                </div>
                <div className="font-mono-tech shrink-0 border border-[#dde1e7] bg-[#f4f5f7] px-3 py-2 text-[11px] text-[#0b0c0f]">
                  python -m advisor.cli pre-nyc-brief --dry-run
                </div>
              </div>
            </TechBracketBox>
          ) : (
            <>
              <div className="space-y-3">
                <div className="flex items-center justify-between">
                  <h3 className="font-mono-tech text-[11px] font-medium tracking-[0.16em] text-[#5c6370] uppercase">
                    Active Manual Execution Cards ({visibleCards.length})
                  </h3>
                  <span className="font-mono-tech text-[10px] text-[#5c6370] uppercase">
                    UNBOOKED PASS SETUPS ONLY
                  </span>
                </div>

                {visibleCards.length === 0 ? (
                  <TechBracketBox className="bg-white p-5">
                    <p className="font-mono-tech text-xs text-[#5c6370]">
                      No unbooked active PASS Manual Execution Cards right now.
                    </p>
                  </TechBracketBox>
                ) : (
                  <div className="space-y-4">
                    {visibleCards.map((card) => (
                      <ManualExecutionCard
                        key={card.card_id}
                        card={card}
                        nowMs={nowMs}
                        isApproved={false}
                        isApproving={busyCardId === card.card_id}
                        onApprove={(cid) => void approveCard(cid)}
                      />
                    ))}
                  </div>
                )}
              </div>

              <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
                <ActiveIntelList
                  items={data.active_intel}
                  nowMs={nowMs}
                  isOpen={intelOpen}
                  onToggle={setIntelOpen}
                />
                <SignalAuditTable
                  signals={data.recent_signals}
                  isOpen={auditOpen}
                  onToggle={setAuditOpen}
                />
              </div>

              <CallerAttributionPanel
                attribution={data.attribution}
                isOpen={attributionOpen}
                onToggle={setAttributionOpen}
              />

              <PreNycBriefDrawer
                brief={data.latest_brief}
                isOpen={briefOpen}
                onToggle={setBriefOpen}
              />
            </>
          )}
        </>
      ) : null}
    </section>
  );
}
