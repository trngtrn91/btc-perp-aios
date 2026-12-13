"use client";

import { Plus, X } from "lucide-react";
import { StatusBadge } from "@/components/ui/TechPrimitives";
import { formatUsd } from "@/lib/format";
import { formatIsoUtcShort, formatPrice } from "./formatters";
import type { AdvisorPaperPosition } from "./types";

const SIDE_FRICTION = 0.0006;

interface AdvisorPaperPositionRowProps {
  pos: AdvisorPaperPosition;
  fallbackMarkPrice?: number;
  isBusy: boolean;
  onAddLeg: (positionId: string, expectedLeg: number) => void;
  onClose: (positionId: string) => void;
}

export function AdvisorPaperPositionRow({
  pos,
  fallbackMarkPrice,
  isBusy,
  onAddLeg,
  onClose,
}: AdvisorPaperPositionRowProps) {
  const resolvedMark =
    pos.mark_price ?? (typeof fallbackMarkPrice === "number" ? fallbackMarkPrice : null);

  let upnl: number | null = pos.unrealized_pnl_usdt;
  if (upnl === null && resolvedMark !== null) {
    const gross =
      pos.direction === "LONG"
        ? (resolvedMark - pos.entry_price) * pos.qty
        : (pos.entry_price - resolvedMark) * pos.qty;
    const estExitFee = resolvedMark * pos.qty * SIDE_FRICTION;
    upnl = gross - pos.fees_paid_usdt - estExitFee - (pos.funding_paid_usdt ?? 0);
  }
  const upnlPct =
    typeof upnl === "number" && Number.isFinite(upnl) && pos.margin_allocated_usdt > 0
      ? (upnl / pos.margin_allocated_usdt) * 100
      : null;

  return (
    <div className="font-mono-tech flex flex-col gap-3 border border-[#dde1e7] bg-white p-3.5 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-sm font-bold text-[#0b0c0f]">{pos.symbol}</span>
          <StatusBadge status="ADVISOR" label="ADVISOR" />
          <StatusBadge status={pos.direction} />
          <span className="tabular-nums border border-cyan-300 bg-cyan-50 px-1.5 py-0.5 text-[10px] font-semibold text-cyan-800">
            {pos.leverage.toFixed(0)}x ISO
          </span>
          <span className="tabular-nums border border-[#dde1e7] bg-[#f4f5f7] px-1.5 py-0.5 text-[10px] text-[#5c6370]">
            LEG {pos.legs_filled}/3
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

        <div className="flex flex-wrap items-center gap-2">
          {pos.legs_filled < 3 ? (
            <button
              type="button"
              disabled={isBusy}
              onClick={() => onAddLeg(pos.position_id, pos.legs_filled + 1)}
              className="font-mono-tech inline-flex cursor-pointer items-center gap-1 border border-[#0b0c0f] bg-white px-2.5 py-1 text-[10px] font-medium tracking-[0.1em] text-[#0b0c0f] uppercase transition-colors hover:bg-[#f4f5f7] disabled:cursor-not-allowed disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#0b0c0f]"
            >
              <Plus aria-hidden="true" className="h-3 w-3" />
              LEG {pos.legs_filled + 1}
            </button>
          ) : null}
          <button
            type="button"
            disabled={isBusy}
            onClick={() => onClose(pos.position_id)}
            className="font-mono-tech inline-flex cursor-pointer items-center gap-1 border border-rose-300 bg-rose-50 px-2.5 py-1 text-[10px] font-medium tracking-[0.1em] text-rose-800 uppercase transition-colors hover:border-rose-500 hover:bg-rose-100 disabled:cursor-not-allowed disabled:opacity-50 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#0b0c0f]"
          >
            <X aria-hidden="true" className="h-3 w-3" />
            {isBusy ? "SAVING..." : "CLOSE"}
          </button>
        </div>
      </div>

      <div className="flex flex-wrap gap-x-4 gap-y-1.5 text-[11px] text-[#5c6370]">
        <span>
          OPENED{" "}
          <strong className="tabular-nums text-[#0b0c0f]">
            {formatIsoUtcShort(pos.opened_at_utc)}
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
            {formatPrice(pos.entry_price)}
          </strong>
        </span>
        {resolvedMark !== null ? (
          <span>
            MARK{" "}
            <strong className="tabular-nums text-[#0b0c0f]">{formatPrice(resolvedMark)}</strong>
          </span>
        ) : null}
        <span>
          SL{" "}
          <strong className="tabular-nums text-rose-700">
            {formatPrice(pos.trail_stop > 0 ? pos.trail_stop : pos.initial_stop)}
          </strong>
        </span>
        <span>
          TP{" "}
          {typeof pos.take_profit === "number" &&
          Number.isFinite(pos.take_profit) &&
          pos.take_profit > 0 ? (
            <strong className="tabular-nums text-emerald-700">
              {formatPrice(pos.take_profit)}
            </strong>
          ) : (
            <strong className="tabular-nums text-[#5c6370]">TRAIL</strong>
          )}
        </span>
        <span>
          LIQ{" "}
          <strong className="tabular-nums text-amber-700">
            {formatPrice(pos.est_liq_price)}
          </strong>
        </span>
        <span>
          RISK{" "}
          <strong className="tabular-nums text-[#0b0c0f]">{formatUsd(pos.risk_usdt)}</strong>
        </span>
        <span>
          FUNDING{" "}
          {(() => {
            const netFund = -(pos.funding_paid_usdt ?? 0);
            const cls =
              Math.abs(netFund) < 0.01
                ? "text-[#5c6370]"
                : netFund > 0
                  ? "text-emerald-700"
                  : "text-rose-700";
            const sign = Math.abs(netFund) < 0.01 ? "" : netFund > 0 ? "+" : "-";
            return (
              <strong className={`tabular-nums ${cls}`}>
                {sign}
                {formatUsd(Math.abs(netFund))}
              </strong>
            );
          })()}
        </span>
      </div>
    </div>
  );
}
