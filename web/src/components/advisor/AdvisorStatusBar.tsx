import { RefreshCw } from "lucide-react";
import { StatusBadge, TechButton } from "@/components/ui/TechPrimitives";
import { formatIsoUtcShort } from "./formatters";
import type { AdvisorStatusSummary } from "./types";

interface AdvisorStatusBarProps {
  available: boolean;
  dbPath: string;
  generatedAtUtc: string | null;
  status: AdvisorStatusSummary;
  isRefreshing: boolean;
  onRefresh: () => void;
}

export function AdvisorStatusBar({
  available,
  dbPath,
  generatedAtUtc,
  status,
  isRefreshing,
  onRefresh,
}: AdvisorStatusBarProps) {
  const quotaPct =
    status.llm_daily_cap > 0
      ? Math.min(100, Math.round((status.llm_calls_today / status.llm_daily_cap) * 100))
      : 0;

  return (
    <div className="flex flex-wrap items-center justify-between gap-3 border border-[#dde1e7] bg-white px-4 py-3">
      <div className="flex flex-wrap items-center gap-3">
        <span className="font-mono-tech inline-flex items-center gap-2 border border-[#dde1e7] bg-[#f4f5f7] px-2.5 py-1 text-[11px] font-medium tracking-[0.12em] text-[#0b0c0f] uppercase">
          <span
            aria-hidden="true"
            className={`h-2 w-2 rounded-full ${available ? "bg-emerald-500" : "bg-amber-500"}`}
          />
          {available ? "ADVISOR DB LINKED" : "ADVISOR DB STANDBY"}
        </span>

        <div className="font-mono-tech flex items-center gap-2 text-[11px] text-[#5c6370]">
          <span className="tracking-[0.12em] uppercase">19:15 ICT BRIEF:</span>
          {status.latest_brief_date_ict ? (
            <>
              <span className="tabular-nums font-medium text-[#0b0c0f]">
                {status.latest_brief_date_ict}
              </span>
              {status.latest_brief_status ? (
                <StatusBadge status={status.latest_brief_status} />
              ) : null}
            </>
          ) : (
            <span className="text-[#5c6370]">NONE</span>
          )}
        </div>

        <span className="hidden text-[#dde1e7] sm:inline" aria-hidden="true">
          |
        </span>

        <div className="font-mono-tech flex items-center gap-2 text-[11px] text-[#5c6370]">
          <span className="tracking-[0.12em] uppercase">GEMINI QUOTA:</span>
          <span className="tabular-nums font-medium text-[#0b0c0f]">
            {status.llm_calls_today} / {status.llm_daily_cap}
          </span>
          <span className="tabular-nums text-[10px] text-[#5c6370]">({quotaPct}%)</span>
        </div>

        <span className="hidden text-[#dde1e7] md:inline" aria-hidden="true">
          |
        </span>

        <div className="font-mono-tech flex items-center gap-3 text-[11px] text-[#5c6370]">
          <span>
            CARDS{" "}
            <strong className="tabular-nums font-medium text-[#0b0c0f]">
              {status.active_card_count}
            </strong>
          </span>
          <span>
            INTEL{" "}
            <strong className="tabular-nums font-medium text-[#0b0c0f]">
              {status.active_intel_count}
            </strong>
          </span>
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-3">
        <span
          className="font-mono-tech hidden text-[10px] tracking-[0.1em] text-[#5c6370] uppercase xl:inline"
          title={dbPath}
        >
          SIDECAR DB · {dbPath}
        </span>
        {generatedAtUtc ? (
          <span className="font-mono-tech tabular-nums text-[10px] tracking-[0.1em] text-[#5c6370] uppercase">
            SYNC {formatIsoUtcShort(generatedAtUtc)}
          </span>
        ) : null}
        <TechButton
          onClick={onRefresh}
          disabled={isRefreshing}
          className="inline-flex items-center gap-1.5 px-2.5 py-1 text-[10px] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#0b0c0f]"
        >
          <RefreshCw
            aria-hidden="true"
            className={`h-3 w-3 ${isRefreshing ? "animate-spin" : ""}`}
          />
          {isRefreshing ? "SYNCING" : "REFRESH"}
        </TechButton>
      </div>
    </div>
  );
}
