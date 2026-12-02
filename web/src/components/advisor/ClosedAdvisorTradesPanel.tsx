import { ChevronDown, History } from "lucide-react";
import { StatusBadge, TechBracketBox } from "@/components/ui/TechPrimitives";
import { formatUsd } from "@/lib/format";
import { formatIsoUtcShort, formatPrice } from "./formatters";
import type { AdvisorPaperPosition } from "./types";

interface ClosedAdvisorTradesPanelProps {
  positions: AdvisorPaperPosition[];
  totalRealizedPnl: number;
  totalClosedCount: number;
  isOpen: boolean;
  onToggle: (nextOpen: boolean) => void;
}

export function ClosedAdvisorTradesPanel({
  positions,
  totalRealizedPnl,
  totalClosedCount,
  isOpen,
  onToggle,
}: ClosedAdvisorTradesPanelProps) {
  return (
    <TechBracketBox className="bg-white">
      <details open={isOpen} className="group">
        <summary
          onClick={(e) => {
            e.preventDefault();
            onToggle(!isOpen);
          }}
          className="flex cursor-pointer list-none items-center justify-between gap-3 px-4 py-3.5 focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-[#0b0c0f] [&::-webkit-details-marker]:hidden"
        >
          <div className="flex flex-wrap items-center gap-2.5">
            <History aria-hidden="true" className="h-4 w-4 text-[#0b0c0f]" />
            <div>
              <span className="font-mono-tech block text-[10px] tracking-[0.16em] text-[#5c6370] uppercase">
                Manual Paper Ledger
              </span>
              <h3 className="text-sm font-bold tracking-tight text-[#0b0c0f]">
                Closed Advisor Paper Trades ({totalClosedCount})
              </h3>
            </div>
            {totalClosedCount > 0 ? (
              <span
                className={`font-mono-tech tabular-nums border px-2 py-0.5 text-[10px] font-medium ${
                  totalRealizedPnl >= 0
                    ? "border-emerald-300 bg-emerald-50 text-emerald-800"
                    : "border-rose-300 bg-rose-50 text-rose-800"
                }`}
              >
                NET {totalRealizedPnl >= 0 ? "+" : ""}
                {formatUsd(totalRealizedPnl)}
              </span>
            ) : null}
          </div>

          <span className="font-mono-tech inline-flex items-center gap-1 border border-[#dde1e7] bg-[#f4f5f7] px-2 py-1 text-[10px] tracking-[0.12em] text-[#0b0c0f] uppercase">
            {isOpen ? "COLLAPSE" : "EXPAND"}
            <ChevronDown
              aria-hidden="true"
              className={`h-3.5 w-3.5 transition-transform ${isOpen ? "rotate-180" : ""}`}
            />
          </span>
        </summary>

        <div className="border-t border-[#dde1e7] bg-[#f8fafc] p-4">
          {positions.length === 0 ? (
            <p className="font-mono-tech text-xs text-[#5c6370]">
              No closed Advisor paper positions yet.
            </p>
          ) : (
            <div className="overflow-x-auto border border-[#dde1e7] bg-white">
              <table className="w-full min-w-[600px] border-collapse text-left">
                <thead>
                  <tr className="font-mono-tech border-b border-[#dde1e7] bg-[#f4f5f7] text-[10px] tracking-[0.14em] text-[#5c6370] uppercase">
                    <th className="px-3 py-2">Closed (UTC)</th>
                    <th className="px-3 py-2">Symbol</th>
                    <th className="px-3 py-2">Dir</th>
                    <th className="px-3 py-2 text-right">Legs</th>
                    <th className="px-3 py-2 text-right">Entry → Exit</th>
                    <th className="px-3 py-2 text-right">Net PnL</th>
                    <th className="px-3 py-2 text-right">Net R</th>
                    <th className="px-3 py-2">Status</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[#dde1e7] text-xs">
                  {positions.map((pos) => {
                    const pnl = pos.realized_pnl_usdt ?? 0;
                    const rMult = pos.realized_r_multiple ?? 0;
                    return (
                      <tr key={pos.position_id} className="hover:bg-[#f8fafc]">
                        <td className="font-mono-tech tabular-nums whitespace-nowrap px-3 py-2 text-[11px] text-[#5c6370]">
                          {formatIsoUtcShort(pos.closed_at_utc)}
                        </td>
                        <td className="font-mono-tech px-3 py-2 font-medium text-[#0b0c0f]">
                          {pos.symbol}
                        </td>
                        <td className="px-3 py-2">
                          <StatusBadge status={pos.direction} />
                        </td>
                        <td className="font-mono-tech tabular-nums px-3 py-2 text-right text-[#5c6370]">
                          {pos.legs_filled}/3
                        </td>
                        <td className="font-mono-tech tabular-nums whitespace-nowrap px-3 py-2 text-right text-[#0b0c0f]">
                          {formatPrice(pos.entry_price)} →{" "}
                          {pos.exit_price !== null ? formatPrice(pos.exit_price) : "—"}
                        </td>
                        <td
                          className={`font-mono-tech tabular-nums whitespace-nowrap px-3 py-2 text-right font-semibold ${
                            pnl >= 0 ? "text-emerald-700" : "text-rose-700"
                          }`}
                        >
                          {pnl >= 0 ? "+" : ""}
                          {formatUsd(pnl)}
                        </td>
                        <td
                          className={`font-mono-tech tabular-nums whitespace-nowrap px-3 py-2 text-right font-medium ${
                            rMult >= 0 ? "text-emerald-700" : "text-rose-700"
                          }`}
                        >
                          {rMult >= 0 ? "+" : ""}
                          {rMult.toFixed(2)}R
                        </td>
                        <td className="px-3 py-2">
                          <StatusBadge status={pos.status} />
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </details>
    </TechBracketBox>
  );
}
