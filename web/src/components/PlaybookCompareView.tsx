"use client";

import { Layers, Sparkles } from "lucide-react";
import { StatusBadge, TechBracketBox } from "@/components/ui/TechPrimitives";
import type { PlaybookConfig, PlaybooksCompareResponse, PlaybookSummary } from "@/lib/playbooksConfig";
import { formatUsd } from "@/lib/format";
import { NormalizedReturnChart } from "./NormalizedReturnChart";

const DOT_CLASS_MAP: Record<string, string> = {
  cyan: "bg-cyan-500",
  violet: "bg-violet-600",
  emerald: "bg-emerald-600",
  amber: "bg-amber-600",
};

function soakBadgeStatus(status: PlaybookSummary["soak_guard"]["status"]) {
  if (status === "KILL_TRIGGERED") return "FAILED";
  if (status === "WARN") return "HOLD";
  if (status === "PASS") return "PASS";
  return "IGNORED";
}

export function PlaybookCompareView({
  data,
  onSelectPlaybook,
}: {
  data: PlaybooksCompareResponse;
  onSelectPlaybook: (accountKey: string) => void;
  configsByKey?: Record<string, PlaybookConfig>;
}) {
  const chartSeries = data.playbooks.map((pb) => ({
    account_key: pb.account_key,
    label: pb.label,
    color_token: pb.color_token,
    points: data.equity_series[pb.account_key] ?? [],
    summary: pb,
  }));

  return (
    <div className="space-y-6">
      {data.has_sample_data ? (
        <div className="font-mono-tech flex flex-wrap items-center justify-between gap-2 border border-violet-300 bg-violet-50 px-4 py-2.5 text-xs text-violet-900">
          <div className="flex items-center gap-2">
            <Sparkles className="h-4 w-4 text-violet-700" />
            <span>
              <strong>SAMPLE PREVIEW DATA ACTIVE</strong> — Local worktree preview seeded via{" "}
              <code>scripts/sample_playbooks_data.py</code> (source:{" "}
              <code>{data.db_path}</code>).
            </span>
          </div>
          <span className="border border-violet-300 bg-white px-2 py-0.5 text-[10px] font-semibold">
            REVERSIBLE PREVIEW
          </span>
        </div>
      ) : null}

      <TechBracketBox className="overflow-hidden">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#dde1e7] bg-white px-5 py-3.5">
          <div>
            <div className="font-mono-tech text-[10px] tracking-[0.18em] text-[#5c6370] uppercase">
              // SIDE-BY-SIDE PLAYBOOK COMPARISON MATRIX
            </div>
            <h2 className="text-base font-bold text-[#0b0c0f]">
              Enabled Paper Playbooks ({data.playbooks.length})
            </h2>
          </div>
          <div className="font-mono-tech flex items-center gap-2 text-[11px] text-[#5c6370]">
            <Layers className="h-3.5 w-3.5 text-cyan-600" />
            <span>
              DB: <strong className="text-[#0b0c0f]">{data.db_path}</strong> ({data.db_source})
            </span>
          </div>
        </div>

        <div className="w-full overflow-x-auto">
          <table className="w-full border-collapse text-left text-xs">
            <thead className="font-mono-tech border-b border-[#dde1e7] bg-[#f4f5f7] text-[10px] tracking-[0.06em] text-[#5c6370] uppercase">
              <tr>
                <th className="whitespace-nowrap px-4 py-3">Playbook</th>
                <th className="whitespace-nowrap px-3 py-3 text-right">Start $</th>
                <th className="whitespace-nowrap px-3 py-3 text-right">Equity $</th>
                <th className="whitespace-nowrap px-3 py-3 text-right">Net %</th>
                <th className="whitespace-nowrap px-3 py-3 text-right">MTM DD %</th>
                <th className="whitespace-nowrap px-3 py-3">Soak Guard</th>
                <th className="whitespace-nowrap px-3 py-3 text-right">Profit Factor</th>
                <th className="whitespace-nowrap px-3 py-3 text-right">Win %</th>
                <th className="whitespace-nowrap px-3 py-3 text-right">Trades</th>
                <th className="whitespace-nowrap px-4 py-3 text-right">Open Positions</th>
              </tr>
            </thead>
            <tbody className="font-mono-tech divide-y divide-[#dde1e7] bg-white">
              {data.playbooks.map((pb) => {
                const dotCls = DOT_CLASS_MAP[pb.color_token] ?? "bg-cyan-500";
                const awaiting = pb.status === "AWAITING_SCAN";
                return (
                  <tr
                    key={pb.account_key}
                    onClick={() => onSelectPlaybook(pb.account_key)}
                    className="cursor-pointer transition-colors hover:bg-[#f4f5f7]/70"
                  >
                    <td className="whitespace-nowrap px-4 py-3.5">
                      <div className="flex items-center gap-2.5">
                        <span className={`h-2.5 w-2.5 shrink-0 rounded-full ${dotCls}`} />
                        <div>
                          <div className="font-sans text-sm font-bold text-[#0b0c0f]">
                            {pb.label}
                          </div>
                          <div className="flex items-center gap-1.5 text-[10px] text-[#5c6370]">
                            <span>{pb.account_key}</span>
                            {pb.shared_advisor_pool ? (
                              <span className="border border-cyan-300 bg-cyan-50 px-1 py-0.2 text-[9px] text-cyan-800">
                                SHARED POOL
                              </span>
                            ) : (
                              <span className="border border-[#dde1e7] bg-[#f4f5f7] px-1 py-0.2 text-[9px] text-[#5c6370]">
                                ISOLATED
                              </span>
                            )}
                            {awaiting ? (
                              <StatusBadge status="IGNORED" label="AWAITING SCAN" />
                            ) : null}
                          </div>
                        </div>
                      </div>
                    </td>
                    <td className="tabular-nums whitespace-nowrap px-3 py-3.5 text-right text-[#5c6370]">
                      {formatUsd(pb.start_equity_usdt)}
                    </td>
                    <td className="tabular-nums whitespace-nowrap px-3 py-3.5 text-right font-bold text-[#0b0c0f]">
                      {formatUsd(pb.mtm_equity_usdt)}
                    </td>
                    <td
                      className={`tabular-nums whitespace-nowrap px-3 py-3.5 text-right font-semibold ${
                        pb.net_return_pct > 0
                          ? "text-emerald-700"
                          : pb.net_return_pct < 0
                            ? "text-rose-700"
                            : "text-[#5c6370]"
                      }`}
                    >
                      {pb.net_return_pct >= 0 ? "+" : ""}
                      {pb.net_return_pct.toFixed(2)}%
                    </td>
                    <td
                      className={`tabular-nums whitespace-nowrap px-3 py-3.5 text-right font-semibold ${
                        pb.mtm_dd_pct >= 18
                          ? "text-rose-700"
                          : pb.mtm_dd_pct >= 10
                            ? "text-amber-700"
                            : "text-[#0b0c0f]"
                      }`}
                    >
                      {pb.mtm_dd_pct.toFixed(2)}%
                    </td>
                    <td className="whitespace-nowrap px-3 py-3.5">
                      <StatusBadge
                        status={soakBadgeStatus(pb.soak_guard.status)}
                        label={pb.soak_guard.status}
                      />
                    </td>
                    <td className="tabular-nums whitespace-nowrap px-3 py-3.5 text-right text-[#0b0c0f]">
                      {pb.profit_factor !== null ? pb.profit_factor.toFixed(2) : "—"}
                    </td>
                    <td className="tabular-nums whitespace-nowrap px-3 py-3.5 text-right text-[#0b0c0f]">
                      {pb.win_rate_pct !== null ? `${pb.win_rate_pct.toFixed(1)}%` : "—"}
                    </td>
                    <td className="tabular-nums whitespace-nowrap px-3 py-3.5 text-right text-[#0b0c0f]">
                      {pb.trades_count}
                    </td>
                    <td className="tabular-nums whitespace-nowrap px-4 py-3.5 text-right font-semibold text-[#0b0c0f]">
                      {pb.open_positions_count}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </TechBracketBox>

      <NormalizedReturnChart series={chartSeries} />
    </div>
  );
}
