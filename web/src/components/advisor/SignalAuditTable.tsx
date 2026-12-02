import { AlertCircle, CheckCircle2, XCircle } from "lucide-react";
import { StatusBadge, TechBracketBox } from "@/components/ui/TechPrimitives";
import { formatIsoUtcShort } from "./formatters";
import type { SignalAuditItem } from "./types";

interface SignalAuditTableProps {
  signals: SignalAuditItem[];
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

export function SignalAuditTable({ signals }: SignalAuditTableProps) {
  return (
    <TechBracketBox className="flex h-full min-w-0 flex-col bg-white p-4">
      <div className="flex items-center justify-between gap-2 border-b border-[#dde1e7] pb-3">
        <div>
          <span className="font-mono-tech text-[10px] tracking-[0.16em] text-[#5c6370] uppercase">
            Rule Gates G1–G7
          </span>
          <h3 className="text-sm font-bold tracking-tight text-[#0b0c0f]">Signal Audit Log</h3>
        </div>
        <span className="font-mono-tech tabular-nums border border-[#dde1e7] bg-[#f4f5f7] px-2 py-0.5 text-[10px] text-[#5c6370]">
          {signals.length} RECENT
        </span>
      </div>

      {signals.length === 0 ? (
        <div className="font-mono-tech py-8 text-center text-xs text-[#5c6370]">
          No graded signals recorded yet.
        </div>
      ) : (
        <div className="mt-3 overflow-x-auto border border-[#dde1e7]">
          <table className="w-full min-w-[460px] border-collapse text-left">
            <thead>
              <tr className="font-mono-tech border-b border-[#dde1e7] bg-[#f4f5f7] text-[10px] tracking-[0.14em] text-[#5c6370] uppercase">
                <th className="px-3 py-2">Time (UTC)</th>
                <th className="px-3 py-2">Source</th>
                <th className="px-3 py-2">Setup</th>
                <th className="px-3 py-2">Grade</th>
                <th className="px-3 py-2">Gate Reasons</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[#dde1e7] text-xs">
              {signals.map((sig) => (
                <tr key={sig.id} className="align-top hover:bg-[#f8fafc]">
                  <td className="font-mono-tech tabular-nums whitespace-nowrap px-3 py-2 text-[11px] text-[#5c6370]">
                    {formatIsoUtcShort(sig.created_at_utc)}
                  </td>
                  <td className="font-mono-tech px-3 py-2 text-[11px] text-[#0b0c0f]">
                    <div>{sig.source_type}</div>
                    {sig.source_chat_name ? (
                      <div className="max-w-[110px] truncate text-[10px] text-[#5c6370]">
                        {sig.source_chat_name}
                      </div>
                    ) : null}
                  </td>
                  <td className="font-mono-tech whitespace-nowrap px-3 py-2 text-[11px] font-medium text-[#0b0c0f]">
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
                  <td className="px-3 py-2">
                    <span className="inline-flex items-center gap-1">
                      <GradeIcon grade={sig.grade} />
                      <StatusBadge status={sig.grade.toUpperCase()} />
                    </span>
                  </td>
                  <td className="font-mono-tech px-3 py-2 text-[11px] text-[#5c6370] break-words">
                    {sig.reject_reasons.length > 0 ? sig.reject_reasons.join(" · ") : "ALL_GATES_PASS"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </TechBracketBox>
  );
}
