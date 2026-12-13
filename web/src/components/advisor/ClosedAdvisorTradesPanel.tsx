import { StatusBadge, TechBracketBox } from "@/components/ui/TechPrimitives";
import { formatUsd } from "@/lib/format";
import { formatIsoUtcShort, formatPrice } from "./formatters";
import type { AdvisorPaperPosition } from "./types";

interface ClosedAdvisorTradesPanelProps {
  positions: AdvisorPaperPosition[];
  totalRealizedPnl: number;
  totalClosedCount: number;
}

export function ClosedAdvisorTradesPanel({
  positions,
  totalRealizedPnl,
  totalClosedCount,
}: ClosedAdvisorTradesPanelProps) {
  return (
    <section className="min-w-0 space-y-3">
      <div className="flex flex-wrap items-end justify-between gap-2 border-b border-[#dde1e7] pb-2">
        <div>
          <div className="font-mono-tech text-[10px] tracking-[0.18em] text-[#5c6370] uppercase">
            // MANUAL PAPER LEDGER (ADVISOR SIDECAR)
          </div>
          <h2 className="text-lg font-bold tracking-tight text-[#0b0c0f]">
            Closed Advisor Paper Trades ({totalClosedCount})
          </h2>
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

      <TechBracketBox className="overflow-hidden bg-white">
        <div className="w-full overflow-x-auto">
          <table className="w-full border-collapse text-left text-[10.5px]">
          <thead className="font-mono-tech border-b border-[#dde1e7] bg-[#f4f5f7] text-[9.5px] tracking-[0.05em] text-[#5c6370] uppercase">
            <tr>
              <th className="px-1.5 py-2.5">Symbol</th>
              <th className="px-1.5 py-2.5">Opened</th>
              <th className="px-1.5 py-2.5">Dir</th>
              <th className="px-1.5 py-2.5">Lev</th>
              <th className="px-1.5 py-2.5">Entry → Exit</th>
              <th className="px-1.5 py-2.5">Fees / Fund</th>
              <th className="px-1.5 py-2.5">Net PnL / R</th>
              <th className="px-1.5 py-2.5">Status</th>
            </tr>
          </thead>
          <tbody className="font-mono-tech divide-y divide-[#dde1e7]">
            {positions.length === 0 ? (
              <tr>
                <td colSpan={8} className="px-4 py-10 text-center text-xs text-[#5c6370]">
                  No closed Advisor paper trades yet.
                </td>
              </tr>
            ) : (
              positions.map((pos) => {
                const pnl = pos.realized_pnl_usdt ?? 0;
                const rMult = pos.realized_r_multiple ?? 0;
                return (
                  <tr key={pos.position_id} className="hover:bg-[#f8fafc]">
                    <td className="px-1.5 py-2 font-bold text-[#0b0c0f]">
                      {pos.symbol.replace(/USDT$/, "")}
                    </td>
                    <td className="tabular-nums whitespace-nowrap px-1.5 py-2 text-[#5c6370]">
                      {formatIsoUtcShort(pos.opened_at_utc).replace(" UTC", "")}
                    </td>
                    <td className="px-1.5 py-2">
                      <StatusBadge status={pos.direction} />
                    </td>
                    <td className="tabular-nums px-1.5 py-2 font-semibold text-cyan-800">
                      {pos.leverage.toFixed(0)}x
                    </td>
                    <td className="tabular-nums whitespace-nowrap px-1.5 py-2 text-[#0b0c0f]">
                      {formatPrice(pos.entry_price)} →{" "}
                      {pos.exit_price !== null ? formatPrice(pos.exit_price) : "—"}
                    </td>
                    <td className="tabular-nums whitespace-nowrap px-1.5 py-2 text-[#5c6370]">
                      <div>-{formatUsd(pos.fees_paid_usdt)}</div>
                      {Math.abs(pos.funding_paid_usdt ?? 0) >= 0.01 ? (
                        <div
                          className={`text-[9.5px] ${
                            -(pos.funding_paid_usdt ?? 0) >= 0 ? "text-emerald-700" : "text-rose-700"
                          }`}
                        >
                          {-(pos.funding_paid_usdt ?? 0) >= 0 ? "+" : "-"}
                          {formatUsd(Math.abs(pos.funding_paid_usdt ?? 0))} fund
                        </div>
                      ) : null}
                    </td>
                    <td
                      className={`tabular-nums whitespace-nowrap px-1.5 py-2 font-semibold ${
                        pnl >= 0 ? "text-emerald-700" : "text-rose-700"
                      }`}
                    >
                      {pnl >= 0 ? "+" : ""}
                      {formatUsd(pnl)} ({rMult >= 0 ? "+" : ""}
                      {rMult.toFixed(2)}R)
                    </td>
                    <td className="px-1.5 py-2">
                      <StatusBadge
                        status={pos.status}
                        label={pos.status.replace("CLOSED_", "")}
                      />
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
        </div>
      </TechBracketBox>
    </section>
  );
}
