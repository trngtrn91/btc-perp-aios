import { ChevronDown } from "lucide-react";
import { TechBracketBox } from "@/components/ui/TechPrimitives";
import { formatUsd } from "@/lib/format";
import type { AdvisorAttributionSummary } from "./types";

interface CallerAttributionPanelProps {
  attribution?: AdvisorAttributionSummary;
  isOpen: boolean;
  onToggle: (nextOpen: boolean) => void;
}

export function CallerAttributionPanel({
  attribution,
  isOpen,
  onToggle,
}: CallerAttributionPanelProps) {
  const sources = attribution?.sources ?? [];
  const gates = attribution?.gates ?? [];
  const evaluatedCount = attribution?.evaluated_count ?? 0;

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
              Source Leaderboard &amp; Rejected-Signal Outcomes
            </span>
            <h3 className="text-sm font-bold tracking-tight text-[#0b0c0f]">
              Caller Attribution &amp; Gate Counterfactuals ({sources.length} sources · {evaluatedCount} scored)
            </h3>
          </div>
          <div className="flex items-center gap-2">
            <span className="font-mono-tech tabular-nums border border-[#dde1e7] bg-[#f4f5f7] px-2 py-0.5 text-[10px] text-[#5c6370]">
              {gates.length} GATES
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

        <div className="grid grid-cols-1 gap-4 border-t border-[#dde1e7] p-4 lg:grid-cols-2">
          <div className="min-w-0 space-y-2">
            <div className="font-mono-tech text-[10px] font-medium tracking-[0.14em] text-[#5c6370] uppercase">
              Caller / Source Leaderboard
            </div>
            {sources.length === 0 ? (
              <div className="font-mono-tech border border-[#dde1e7] bg-[#f8fafc] px-3 py-6 text-center text-xs text-[#5c6370]">
                No Telegram or Drop-Box signal sources recorded yet.
              </div>
            ) : (
              <div className="overflow-x-auto border border-[#dde1e7]">
                <table className="w-full border-collapse text-left">
                  <thead>
                    <tr className="font-mono-tech border-b border-[#dde1e7] bg-[#f4f5f7] text-[10px] tracking-[0.12em] text-[#5c6370] uppercase">
                      <th className="px-2 py-2">Source</th>
                      <th className="px-2 py-2">Sig (P/R)</th>
                      <th className="px-2 py-2">Closed</th>
                      <th className="px-2 py-2">Win%</th>
                      <th className="px-2 py-2">Avg R</th>
                      <th className="px-2 py-2">Net PnL</th>
                    </tr>
                  </thead>
                  <tbody className="font-mono-tech divide-y divide-[#dde1e7] text-[11px]">
                    {sources.map((src) => (
                      <tr key={`${src.source_type}-${src.source_name}`} className="hover:bg-[#f8fafc]">
                        <td className="max-w-[140px] truncate px-2 py-2 font-semibold text-[#0b0c0f]">
                          {src.source_name}
                        </td>
                        <td className="tabular-nums whitespace-nowrap px-2 py-2 text-[#5c6370]">
                          {src.total_signals} ({src.pass_count}/{src.reject_count})
                        </td>
                        <td className="tabular-nums px-2 py-2 text-[#0b0c0f]">{src.closed_trades}</td>
                        <td className="tabular-nums px-2 py-2 text-[#0b0c0f]">
                          {src.win_rate_pct !== null ? `${src.win_rate_pct.toFixed(0)}%` : "—"}
                        </td>
                        <td className="tabular-nums px-2 py-2 text-[#0b0c0f]">
                          {src.avg_r !== null ? `${src.avg_r >= 0 ? "+" : ""}${src.avg_r.toFixed(2)}R` : "—"}
                        </td>
                        <td
                          className={`tabular-nums whitespace-nowrap px-2 py-2 font-semibold ${
                            src.net_pnl_usdt >= 0 ? "text-emerald-700" : "text-rose-700"
                          }`}
                        >
                          {src.net_pnl_usdt >= 0 ? "+" : "-"}
                          {formatUsd(Math.abs(src.net_pnl_usdt))}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          <div className="min-w-0 space-y-2">
            <div className="font-mono-tech text-[10px] font-medium tracking-[0.14em] text-[#5c6370] uppercase">
              Gate Counterfactual Audit (24h / 72h)
            </div>
            {gates.length === 0 ? (
              <div className="font-mono-tech border border-[#dde1e7] bg-[#f8fafc] px-3 py-6 text-center text-xs text-[#5c6370]">
                No rejected signals scored yet (24h+ horizon required).
              </div>
            ) : (
              <div className="overflow-x-auto border border-[#dde1e7]">
                <table className="w-full border-collapse text-left">
                  <thead>
                    <tr className="font-mono-tech border-b border-[#dde1e7] bg-[#f4f5f7] text-[10px] tracking-[0.12em] text-[#5c6370] uppercase">
                      <th className="px-2 py-2">Gate</th>
                      <th className="px-2 py-2">Blocked</th>
                      <th className="px-2 py-2">24h (n)</th>
                      <th className="px-2 py-2">24h Win%</th>
                      <th className="px-2 py-2">24h R</th>
                      <th className="px-2 py-2">72h R</th>
                    </tr>
                  </thead>
                  <tbody className="font-mono-tech divide-y divide-[#dde1e7] text-[11px]">
                    {gates.map((g) => (
                      <tr key={g.reason_code} className="hover:bg-[#f8fafc]">
                        <td className="max-w-[160px] truncate px-2 py-2 font-semibold text-[#0b0c0f]">
                          {g.reason_code}
                        </td>
                        <td className="tabular-nums px-2 py-2 text-[#0b0c0f]">{g.rejected_count}</td>
                        <td className="tabular-nums px-2 py-2 text-[#5c6370]">
                          {g.evaluated_24h_count}
                        </td>
                        <td className="tabular-nums px-2 py-2 text-[#0b0c0f]">
                          {g.hypothetical_win_rate_24h_pct !== null
                            ? `${g.hypothetical_win_rate_24h_pct.toFixed(0)}%`
                            : "—"}
                        </td>
                        <td
                          className={`tabular-nums px-2 py-2 font-semibold ${
                            g.avg_24h_r === null
                              ? "text-[#5c6370]"
                              : g.avg_24h_r >= 0
                                ? "text-emerald-700"
                                : "text-rose-700"
                          }`}
                        >
                          {g.avg_24h_r !== null
                            ? `${g.avg_24h_r >= 0 ? "+" : ""}${g.avg_24h_r.toFixed(2)}R`
                            : "—"}
                        </td>
                        <td
                          className={`tabular-nums px-2 py-2 font-semibold ${
                            g.avg_72h_r === null
                              ? "text-[#5c6370]"
                              : g.avg_72h_r >= 0
                                ? "text-emerald-700"
                                : "text-rose-700"
                          }`}
                        >
                          {g.avg_72h_r !== null
                            ? `${g.avg_72h_r >= 0 ? "+" : ""}${g.avg_72h_r.toFixed(2)}R`
                            : "—"}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </div>
      </details>
    </TechBracketBox>
  );
}
