"use client";

import { Activity, ShieldAlert, ShieldCheck, Sparkles } from "lucide-react";
import { StatusBadge, TechBracketBox, TechStatCard } from "@/components/ui/TechPrimitives";
import type { PlaybookDetailResponse } from "@/lib/playbooksConfig";
import { formatSignedUsd, formatUsd, formatUtcShort } from "@/lib/format";
import { NormalizedReturnChart } from "./NormalizedReturnChart";

export function PlaybookDetailView({ detail }: { detail: PlaybookDetailResponse }) {
  const { summary, config, state, latest_audit, equity_series } = detail;
  const openList = Object.values(state.open_positions ?? {});
  const closedTrades = state.closed_trades ?? [];
  const closedNetPnl = closedTrades.reduce((acc, t) => acc + Number(t.net_pnl ?? 0), 0);
  const sharedPool = summary.shared_advisor_pool ? summary.shared_pool ?? null : null;
  const diagnostics = latest_audit?.diagnostics ?? {};
  const filterSkips = Object.entries(latest_audit?.filter_skips ?? {});
  const allocatedMargin = openList.reduce((acc, p) => acc + (p.margin_allocated_usdt ?? 0), 0);
  const freeMargin = Math.max(0, state.equity_usdt - allocatedMargin);
  const maxLegs = config.pyramid_weights.length || 2;
  const dotMap: Record<string, string> = {
    cyan: "bg-cyan-500",
    violet: "bg-violet-600",
    emerald: "bg-emerald-600",
    amber: "bg-amber-600",
  };
  const dotCls = dotMap[config.color_token] ?? "bg-cyan-500";
  const diagnosticEntries = Object.entries(diagnostics);

  const soakStatusBadge =
    summary.soak_guard.status === "KILL_TRIGGERED"
      ? "FAILED"
      : summary.soak_guard.status === "WARN"
        ? "HOLD"
        : summary.soak_guard.status === "PASS"
          ? "PASS"
          : "IGNORED";

  return (
    <div className="space-y-6">
      {detail.has_sample_data ? (
        <div className="font-mono-tech flex flex-wrap items-center justify-between gap-2 border border-violet-300 bg-violet-50 px-4 py-2.5 text-xs text-violet-900">
          <div className="flex items-center gap-2">
            <Sparkles className="h-4 w-4 text-violet-700" />
            <span>
              <strong>SAMPLE PREVIEW DATA</strong> — Viewing seeded preview metrics for{" "}
              <strong>{summary.label}</strong> (isolated from Shared Advisor Pool).
            </span>
          </div>
          <span className="border border-violet-300 bg-white px-2 py-0.5 text-[10px] font-semibold">
            ISOLATED ACCOUNT
          </span>
        </div>
      ) : null}

      {/* Playbook Risk Envelope & Soak Guard Strip */}
      <div className="font-mono-tech flex flex-wrap items-center justify-between gap-3 border border-[#dde1e7] bg-white px-4 py-3 text-[11px]">
        <div className="flex flex-wrap items-center gap-3">
          <span className="inline-flex items-center gap-1.5 border border-[#dde1e7] bg-[#f4f5f7] px-2 py-0.5 text-[10px] font-semibold tracking-[0.12em] text-[#0b0c0f] uppercase">
            <span className={`h-1.5 w-1.5 rounded-full ${dotCls}`} />
            {summary.label} · {summary.account_key}
          </span>
          {summary.status === "AWAITING_SCAN" ? (
            <StatusBadge status="IGNORED" label="AWAITING SCAN" />
          ) : (
            <StatusBadge status={soakStatusBadge} label={`SOAK ${summary.soak_guard.status}`} />
          )}
          <span className="text-[#5c6370]">
            {summary.soak_guard.reason}
          </span>
        </div>

        <div className="tabular-nums flex flex-wrap items-center gap-4 text-[10px] tracking-[0.1em] text-[#5c6370] uppercase">
          <span>
            RISK{" "}
            <strong className="text-[#0b0c0f]">{config.risk_pct.toFixed(1)}%</strong>
          </span>
          <span>
            HEAT CAP{" "}
            <strong className="text-[#0b0c0f]">
              {config.max_same_dir_heat_pct.toFixed(1)}%
            </strong>
          </span>
          <span>
            MAX LEV{" "}
            <strong className="text-[#0b0c0f]">
              {config.max_leverage}x{config.liq_buffer_mult ? ` (${config.liq_buffer_mult}x LIQ)` : ""}
            </strong>
          </span>
          <span>
            DAILY CB{" "}
            <strong className="text-rose-700">
              {config.daily_dd_limit_pct !== null ? `${config.daily_dd_limit_pct.toFixed(1)}%` : "OFF"}
            </strong>
          </span>
        </div>
      </div>

      {/* Ruleset + Exchange Filter Telemetry */}
      <TechBracketBox className="p-4">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2 border-b border-[#dde1e7] pb-2">
          <div className="font-mono-tech text-[10px] font-semibold tracking-[0.18em] text-[#0b0c0f] uppercase">
            // ISOLATED PLAYBOOK SPEC · {summary.account_key}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {summary.cb_locked ? (
              <StatusBadge status="FAILED" label={`CB LOCKED · ${summary.cb_reason ?? "ACTIVE"}`} />
            ) : (
              <span className="font-mono-tech inline-flex items-center gap-1 text-[10px] text-emerald-700">
                <ShieldCheck className="h-3.5 w-3.5" /> CB CLEAR
              </span>
            )}
          </div>
        </div>
        <div className="font-mono-tech grid grid-cols-1 gap-3 text-[11px] sm:grid-cols-2 lg:grid-cols-4">
          <div className="border border-[#dde1e7] bg-white p-3">
            <div className="text-[10px] font-semibold tracking-[0.14em] text-violet-700 uppercase">
              1. STRATEGY &amp; UNIVERSE
            </div>
            <ul className="mt-1.5 space-y-1 text-[#0b0c0f]">
              <li>• Module: {config.strategy_module}</li>
              <li>• {config.universe.length} coins ({config.universe.slice(0, 3).join(", ")}...)</li>
              <li>• Isolated from Shared Advisor Pool</li>
            </ul>
          </div>
          <div className="border border-[#dde1e7] bg-white p-3">
            <div className="text-[10px] font-semibold tracking-[0.14em] text-[#0b0c0f] uppercase">
              2. PYRAMID &amp; SIZING
            </div>
            <ul className="mt-1.5 space-y-1 text-[#0b0c0f]">
              <li>
                • {config.pyramid_weights.map((w) => Math.round(w * 100)).join("/")} legs
                {config.leg2_trigger_r !== null ? ` (+${config.leg2_trigger_r.toFixed(1)}R Leg 2)` : ""}
              </li>
              <li>• {config.risk_pct.toFixed(1)}% risk · {config.max_same_dir_heat_pct.toFixed(1)}% dir heat cap</li>
              <li>• {config.enforce_exchange_filters ? "Live stepSize + MIN_NOTIONAL" : "Standard lot rounding"}</li>
            </ul>
          </div>
          <div className="border border-[#dde1e7] bg-white p-3">
            <div className="text-[10px] font-semibold tracking-[0.14em] text-cyan-700 uppercase">
              3. SOAK GUARDRAILS
            </div>
            <ul className="mt-1.5 space-y-1 text-[#0b0c0f]">
              <li>
                • Kill MTM DD:{" "}
                {config.soak_kill_mtm_dd_pct !== null ? `>=${config.soak_kill_mtm_dd_pct.toFixed(0)}%` : "N/A"}
              </li>
              <li>
                • Max Liquidations: {config.soak_kill_liq_max ?? 0} (Observed: {summary.soak_guard.liquidations_count})
              </li>
              <li>• Stale guard: &gt;900s lag or &gt;65bps drift</li>
            </ul>
          </div>
          <div className="border border-[#dde1e7] bg-white p-3">
            <div className="text-[10px] font-semibold tracking-[0.14em] text-[#5c6370] uppercase">
              4. EXCHANGE FILTER SKIPS
            </div>
            {filterSkips.length === 0 ? (
              <div className="mt-2 text-[#5c6370]">0 stepSize / MIN_NOTIONAL skips logged.</div>
            ) : (
              <div className="mt-2 flex flex-wrap gap-1.5">
                {filterSkips.map(([sym, count]) => (
                  <span
                    key={sym}
                    className="inline-flex items-center gap-1 border border-amber-300 bg-amber-50 px-2 py-0.5 text-[10px] font-semibold text-amber-800"
                  >
                    <ShieldAlert className="h-3 w-3" />
                    {sym} filter skip: {count}
                  </span>
                ))}
              </div>
            )}
          </div>
        </div>
      </TechBracketBox>

      {/* 4 Playbook KPI Cards */}
      <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
        <TechStatCard
          label={sharedPool ? "MTM EQUITY · FREE MARGIN" : "MTM EQUITY · RETURN"}
          value={formatUsd(sharedPool ? sharedPool.combined_mtm_equity_usdt : summary.mtm_equity_usdt)}
          hint={
            sharedPool
              ? `Core ${formatUsd(sharedPool.core_mtm_equity_usdt)} · Advisor ${formatSignedUsd(sharedPool.advisor_net_pnl_usdt)} · Free ${formatUsd(sharedPool.combined_free_margin_usdt)}`
              : `Start ${formatUsd(summary.start_equity_usdt)} · Net ${summary.net_return_pct >= 0 ? "+" : ""}${summary.net_return_pct.toFixed(2)}%`
          }
          accent={sharedPool ? "cyan" : "violet"}
        />
        <TechStatCard
          label="MTM DRAWDOWN · PEAK"
          value={`${summary.mtm_dd_pct.toFixed(2)}%`}
          hint={`Peak MTM ${formatUsd(state.peak_mtm_equity)} · Free ${formatUsd(freeMargin)}`}
          accent="cyan"
        />
        <TechStatCard
          label="PROFIT FACTOR · WIN %"
          value={summary.profit_factor !== null ? summary.profit_factor.toFixed(2) : "—"}
          hint={`Win ${summary.win_rate_pct !== null ? `${summary.win_rate_pct.toFixed(1)}%` : "—"} · ${summary.trades_count} Closed`}
        />
        <TechStatCard
          label="OPEN POSITIONS · LIQUIDATIONS"
          value={`${openList.length} Open · ${summary.soak_guard.liquidations_count} Liq`}
          hint={`Margin ${formatUsd(allocatedMargin)} · ${summary.cb_locked ? "CB LOCKED" : "CB CLEAR"}`}
        />
      </div>

      {/* Normalized Equity Curve */}
      <NormalizedReturnChart
        series={[
          {
            account_key: summary.account_key,
            label: summary.label,
            color_token: summary.color_token,
            points: equity_series,
            summary,
          },
        ]}
        title={`${summary.label} Return Trajectory`}
        subtitle={`// ACCOUNT ${summary.account_key} · NORMALIZED % RETURN`}
      />

      {/* Open Positions */}
      <TechBracketBox className="p-5">
        <div className="mb-3 flex items-center justify-between">
          <div>
            <div className="font-mono-tech text-[10px] tracking-[0.18em] text-[#5c6370] uppercase">
              // ISOLATED PLAYBOOK OPEN BOOK ({openList.length} POSITIONS · ZERO SHARED POOL)
            </div>
            <h3 className="text-base font-bold text-[#0b0c0f]">
              Active Positions ({openList.length})
            </h3>
          </div>
          <Activity className="h-4 w-4 text-violet-600" />
        </div>

        {openList.length === 0 ? (
          <div className="font-mono-tech border border-dashed border-[#dde1e7] bg-white/60 px-4 py-10 text-center text-xs text-[#5c6370]">
            {summary.status === "AWAITING_SCAN"
              ? `// AWAITING SCAN — PLAYBOOK INITIALIZED AT ${formatUsd(summary.start_equity_usdt)} WITH 0 POSITIONS`
              : "// NO OPEN POSITIONS — WATCHING CORE-6 SIGNALS"}
          </div>
        ) : (
          <div className="space-y-3">
            {openList.map((pos) => {
              const diag = diagnostics[pos.symbol];
              const mark = pos.live_price ?? diag?.live_price ?? diag?.close ?? null;
              const upnl =
                typeof pos.unrealized_pnl_usdt === "number"
                  ? pos.unrealized_pnl_usdt
                  : diag?.unrealized_pnl_usdt ?? null;
              const upnlPct =
                typeof upnl === "number" && pos.margin_allocated_usdt > 0
                  ? (upnl / pos.margin_allocated_usdt) * 100
                  : null;
              return (
                <div
                  key={pos.pos_key ?? pos.symbol}
                  className="font-mono-tech flex flex-wrap items-center justify-between gap-3 border border-[#dde1e7] bg-white p-3.5 text-xs"
                >
                  <div className="flex flex-wrap items-center gap-2.5">
                    <span className="text-sm font-bold text-[#0b0c0f]">{pos.symbol}</span>
                    <StatusBadge status={pos.direction} />
                    <span className="border border-violet-300 bg-violet-50 px-1.5 py-0.5 text-[10px] font-semibold text-violet-800">
                      {pos.leverage}x ISO
                    </span>
                    <span className="border border-[#dde1e7] bg-[#f4f5f7] px-1.5 py-0.5 text-[10px] text-[#5c6370]">
                      LEG {pos.legs_filled}/{maxLegs}
                    </span>
                    {typeof upnl === "number" ? (
                      <span
                        className={`tabular-nums border px-1.5 py-0.5 text-[10px] font-semibold ${
                          upnl >= 0
                            ? "border-emerald-300 bg-emerald-50 text-emerald-800"
                            : "border-rose-300 bg-rose-50 text-rose-800"
                        }`}
                      >
                        uPnL {upnl >= 0 ? "+" : ""}
                        {formatUsd(upnl)}
                        {upnlPct !== null ? ` (${upnlPct >= 0 ? "+" : ""}${upnlPct.toFixed(2)}%)` : ""}
                      </span>
                    ) : null}
                  </div>
                  <div className="flex flex-wrap gap-4 text-[11px] text-[#5c6370]">
                    <span>
                      OPENED{" "}
                      <strong className="tabular-nums text-[#0b0c0f]">
                        {formatUtcShort(pos.opened_at_ms)}
                      </strong>
                    </span>
                    <span>
                      MARGIN{" "}
                      <strong className="tabular-nums text-[#0b0c0f]">
                        {formatUsd(pos.margin_allocated_usdt)}
                      </strong>
                    </span>
                    <span>
                      ENTRY{" "}
                      <strong className="tabular-nums text-[#0b0c0f]">
                        {pos.entry.toFixed(4)}
                      </strong>
                    </span>
                    {mark ? (
                      <span>
                        MARK{" "}
                        <strong className="tabular-nums text-[#0b0c0f]">
                          {mark.toFixed(4)}
                        </strong>
                      </span>
                    ) : null}
                    <span>
                      TRAIL SL{" "}
                      <strong className="tabular-nums text-rose-700">
                        {pos.trail_stop.toFixed(4)}
                      </strong>
                    </span>
                    <span>
                      LIQ{" "}
                      <strong className="tabular-nums text-amber-700">
                        {pos.est_liq_price.toFixed(4)}
                      </strong>
                    </span>
                    <span>
                      RISK{" "}
                      <strong className="tabular-nums text-[#0b0c0f]">
                        {formatUsd(pos.risk_usdt)}
                      </strong>
                    </span>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </TechBracketBox>

      {/* Bar Audit Per-Symbol Diagnostics */}
      {diagnosticEntries.length > 0 ? (
        <section className="space-y-3">
          <div className="flex flex-wrap items-end justify-between gap-2 border-b border-[#dde1e7] pb-2">
            <div>
              <div className="font-mono-tech text-[10px] tracking-[0.18em] text-[#5c6370] uppercase">
                // ISOLATED PLAYBOOK BAR AUDIT DIAGNOSTICS
              </div>
              <h3 className="text-base font-bold text-[#0b0c0f]">
                Universe Scanner Status ({diagnosticEntries.length})
              </h3>
            </div>
            <span className="font-mono-tech text-[11px] text-[#5c6370]">
              {latest_audit?.scanned_at_utc
                ? `SCANNED ${latest_audit.scanned_at_utc.slice(0, 19).replace("T", " ")} UTC`
                : "NOT SCANNED YET"}
            </span>
          </div>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {diagnosticEntries.map(([sym, diag]) => {
              const px = diag.live_price ?? diag.close;
              const blocked = diag.blocking_reason ?? "MONITORED";
              const isSkipAlert =
                blocked.startsWith("STALE_BAR") ||
                blocked.startsWith("ADVERSE_QUOTE_DRIFT") ||
                blocked.startsWith("MISSING_LIVE_BOOK_TICKER") ||
                blocked.startsWith("FILTER_") ||
                blocked.startsWith("EXCHANGE_FILTER") ||
                blocked.startsWith("SOAK_KILL");
              return (
                <TechBracketBox key={sym} className="p-3.5">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-mono-tech text-xs font-bold text-[#0b0c0f]">{sym}</span>
                    <StatusBadge
                      status={diag.macro_bias === "BULL" ? "LONG" : "SHORT"}
                      label={diag.macro_bias}
                    />
                  </div>
                  <div className="font-mono-tech mt-1.5 flex items-baseline justify-between text-xs">
                    <span className="tabular-nums font-bold text-[#0b0c0f]">
                      ${px.toLocaleString("en-US", { maximumFractionDigits: 6 })}
                    </span>
                    <span className="tabular-nums text-[10px] text-[#5c6370]">
                      Close ${diag.close.toLocaleString("en-US", { maximumFractionDigits: 5 })}
                    </span>
                  </div>
                  <div
                    className={`font-mono-tech mt-2 truncate border px-2 py-1 text-[10px] ${
                      isSkipAlert
                        ? "border-amber-300 bg-amber-50 text-amber-900"
                        : "border-[#dde1e7] bg-white text-[#0b0c0f]"
                    }`}
                    title={blocked}
                  >
                    {blocked}
                  </div>
                </TechBracketBox>
              );
            })}
          </div>
        </section>
      ) : null}

      {/* Closed Paper Trades */}
      <TechBracketBox className="overflow-hidden">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[#dde1e7] bg-white px-5 py-3.5">
          <div>
            <div className="font-mono-tech text-[10px] tracking-[0.18em] text-[#5c6370] uppercase">
              // ACCOUNT EXECUTION LEDGER · {summary.account_key}
            </div>
            <h3 className="text-base font-bold text-[#0b0c0f]">
              Closed Paper Trades ({closedTrades.length})
            </h3>
          </div>
          {closedTrades.length > 0 ? (
            <span
              className={`font-mono-tech tabular-nums border px-2 py-0.5 text-[10px] font-medium ${
                closedNetPnl > -0.005
                  ? "border-emerald-300 bg-emerald-50 text-[#059669]"
                  : "border-rose-300 bg-rose-50 text-[#e11d48]"
              }`}
            >
              NET {formatSignedUsd(closedNetPnl)}
            </span>
          ) : (
            <span className="font-mono-tech tabular-nums border border-[#dde1e7] bg-[#f4f5f7] px-2 py-0.5 text-[10px] font-medium text-[#5c6370]">
              —
            </span>
          )}
        </div>
        <div className="w-full overflow-x-auto">
          <table className="w-full border-collapse text-left text-[11px]">
            <thead className="font-mono-tech border-b border-[#dde1e7] bg-[#f4f5f7] text-[10px] tracking-[0.05em] text-[#5c6370] uppercase">
              <tr>
                <th className="px-3 py-2.5">Symbol</th>
                <th className="px-3 py-2.5">Opened</th>
                <th className="px-3 py-2.5">Dir</th>
                <th className="px-3 py-2.5">Legs</th>
                <th className="px-3 py-2.5">Lev</th>
                <th className="px-3 py-2.5">Entry → Exit</th>
                <th className="px-3 py-2.5">Fees / Fund</th>
                <th className="px-3 py-2.5">Net PnL / R</th>
                <th className="px-3 py-2.5">Reason</th>
                <th className="px-3 py-2.5 text-right">Equity After</th>
              </tr>
            </thead>
            <tbody className="font-mono-tech divide-y divide-[#dde1e7] bg-white">
              {closedTrades.length === 0 ? (
                <tr>
                  <td colSpan={10} className="px-4 py-10 text-center text-xs text-[#5c6370]">
                    No closed trades recorded for {summary.label} yet.
                  </td>
                </tr>
              ) : (
                [...closedTrades].reverse().map((t) => (
                  <tr key={t.trade_id} className="hover:bg-[#f4f5f7]/60">
                    <td className="px-3 py-2.5 font-bold text-[#0b0c0f]">
                      {t.symbol.replace(/USDT$/, "")}
                    </td>
                    <td className="tabular-nums whitespace-nowrap px-3 py-2.5 text-[#5c6370]">
                      {formatUtcShort(t.opened_at_ms)}
                    </td>
                    <td className="px-3 py-2.5">
                      <StatusBadge status={t.direction} />
                    </td>
                    <td className="tabular-nums px-3 py-2.5 text-[#5c6370]">
                      {t.legs_filled}/{maxLegs}
                    </td>
                    <td className="tabular-nums px-3 py-2.5 font-semibold text-violet-800">
                      {t.leverage ?? 5}x
                    </td>
                    <td className="tabular-nums whitespace-nowrap px-3 py-2.5">
                      {t.entry.toFixed(4)} → {t.exit.toFixed(4)}
                    </td>
                    <td className="tabular-nums whitespace-nowrap px-3 py-2.5 text-[#5c6370]">
                      -{formatUsd(t.fees)}/{t.funding >= 0 ? "+" : ""}
                      {formatUsd(t.funding)}
                    </td>
                    <td
                      className={`tabular-nums whitespace-nowrap px-3 py-2.5 font-semibold ${
                        t.net_pnl >= 0 ? "text-emerald-700" : "text-rose-700"
                      }`}
                    >
                      {t.net_pnl >= 0 ? "+" : ""}
                      {formatUsd(t.net_pnl)} ({t.net_r >= 0 ? "+" : ""}
                      {t.net_r.toFixed(2)}R)
                    </td>
                    <td className="whitespace-nowrap px-3 py-2.5 text-[#5c6370]">
                      {t.exit_reason}
                    </td>
                    <td className="tabular-nums whitespace-nowrap px-3 py-2.5 text-right font-semibold text-[#0b0c0f]">
                      {formatUsd(t.equity_after)}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </TechBracketBox>
    </div>
  );
}
