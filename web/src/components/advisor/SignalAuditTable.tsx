import { AlertCircle, CheckCircle2, ChevronDown, XCircle } from "lucide-react";
import { StatusBadge, TechBracketBox } from "@/components/ui/TechPrimitives";
import { formatIsoUtcShort } from "./formatters";
import type { SignalAuditItem } from "./types";

interface SignalAuditTableProps {
  signals: SignalAuditItem[];
  isOpen: boolean;
  onToggle: (nextOpen: boolean) => void;
}

function GradeIcon({ grade }: { grade: string }) {
  const upper = grade.toUpperCase();
  if (upper === "PASS") {
    return <CheckCircle2 aria-hidden="true" className="h-3.5 w-3.5 shrink-0 text-emerald-700" />;
  }
  if (upper === "REJECT") {
    return <XCircle aria-hidden="true" className="h-3.5 w-3.5 shrink-0 text-rose-700" />;
  }
  return <AlertCircle aria-hidden="true" className="h-3.5 w-3.5 shrink-0 text-[#5c6370]" />;
}

export function SignalAuditTable({ signals, isOpen, onToggle }: SignalAuditTableProps) {
  return (
    <TechBracketBox className="min-w-0 bg-white">
      <details open={isOpen} className="group">
        <summary
          onClick={(e) => {
            e.preventDefault();
            onToggle(!isOpen);
          }}
          className="flex cursor-pointer list-none items-center justify-between gap-2 px-4 py-3.5 focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-[#0b0c0f] [&::-webkit-details-marker]:hidden"
        >
          <div>
            <span className="font-mono-tech text-[10px] tracking-[0.16em] text-[#5c6370] uppercase">
              Rule Gates G1–G7
            </span>
            <h3 className="text-sm font-bold tracking-tight text-[#0b0c0f]">
              Signal Audit Log ({signals.length})
            </h3>
          </div>
          <div className="flex items-center gap-2">
            <span className="font-mono-tech tabular-nums border border-[#dde1e7] bg-[#f4f5f7] px-2 py-0.5 text-[10px] text-[#5c6370]">
              {signals.length} RECENT
            </span>
            <span className="font-mono-tech inline-flex items-center gap-1 border border-[#dde1e7] bg-[#f4f5f7] px-2 py-1 text-[10px] tracking-[0.12em] text-[#0b0c0f] uppercase">
              {isOpen ? "COLLAPSE" : "EXPAND"}
              <ChevronDown
                aria-hidden="true"
                className={`h-3.5 w-3.5 transition-transform ${isOpen ? "rotate-180" : ""}`}
              />
            </span>
          </div>
        </summary>

        <div className="border-t border-[#dde1e7] p-4">
          {signals.length === 0 ? (
            <div className="font-mono-tech py-6 text-center text-xs text-[#5c6370]">
              No graded signals recorded yet.
            </div>
          ) : (
            <div className="overflow-x-auto border border-[#dde1e7]">
              <table className="w-full border-collapse text-left">
                <thead>
                  <tr className="font-mono-tech border-b border-[#dde1e7] bg-[#f4f5f7] text-[10px] tracking-[0.14em] text-[#5c6370] uppercase">
                    <th className="px-2.5 py-2">Time (UTC)</th>
                    <th className="px-2.5 py-2">Source</th>
                    <th className="px-2.5 py-2">Setup</th>
                    <th className="px-2.5 py-2">Grade</th>
                    <th className="px-2.5 py-2">Gate Reasons</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[#dde1e7] text-xs">
                  {signals.map((sig) => (
                    <tr key={sig.id} className="align-top hover:bg-[#f8fafc]">
                      <td className="font-mono-tech tabular-nums whitespace-nowrap px-2.5 py-2 text-[11px] text-[#5c6370]">
                        {formatIsoUtcShort(sig.created_at_utc)}
                      </td>
                      <td className="font-mono-tech px-2.5 py-2 text-[11px] text-[#0b0c0f]">
                        <div>{sig.source_type}</div>
                        {sig.source_chat_name ? (
                          <div className="max-w-[110px] truncate text-[10px] text-[#5c6370]">
                            {sig.source_chat_name}
                          </div>
                        ) : null}
                      </td>
                      <td className="font-mono-tech whitespace-nowrap px-2.5 py-2 text-[11px] font-medium text-[#0b0c0f]">
                        {sig.symbol ?? "—"}{" "}
                        {sig.direction ? (
                          <span
                            className={
                              sig.direction === "LONG" ? "text-emerald-700" : "text-rose-700"
                            }
                          >
                            {sig.direction}
                          </span>
                        ) : null}
                      </td>
                      <td className="px-2.5 py-2">
                        <span className="inline-flex items-center gap-1">
                          <GradeIcon grade={sig.grade} />
                          <StatusBadge status={sig.grade.toUpperCase()} />
                        </span>
                      </td>
                      <td className="font-mono-tech break-words px-2.5 py-2 text-[11px] text-[#5c6370]">
                        {sig.reject_reasons.length > 0
                          ? sig.reject_reasons.join(" · ")
                          : "ALL_GATES_PASS"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </details>
    </TechBracketBox>
  );
}
