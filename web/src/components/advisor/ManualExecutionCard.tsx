"use client";

import { useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowUpRight,
  Check,
  CheckCircle2,
  Copy,
  ShieldCheck,
  TrendingDown,
  TrendingUp,
} from "lucide-react";
import { StatusBadge, TechBracketBox } from "@/components/ui/TechPrimitives";
import { formatUsd } from "@/lib/format";
import {
  buildClipboardPayload,
  formatExpiryCountdown,
  formatIsoUtcShort,
  formatPrice,
  formatQty,
} from "./formatters";
import type { ManualCardItem } from "./types";

interface ManualExecutionCardProps {
  card: ManualCardItem;
  nowMs: number;
  isApproved?: boolean;
  isApproving?: boolean;
  onApprove?: (cardId: string) => void;
}

export function ManualExecutionCard({
  card,
  nowMs,
  isApproved = false,
  isApproving = false,
  onApprove,
}: ManualExecutionCardProps) {
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    return () => {
      if (timerRef.current) clearTimeout(timerRef.current);
    };
  }, []);

  async function handleCopy() {
    const payload = buildClipboardPayload(card);
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(payload);
      } else {
        const textarea = document.createElement("textarea");
        textarea.value = payload;
        textarea.setAttribute("readonly", "");
        textarea.style.position = "fixed";
        textarea.style.opacity = "0";
        document.body.appendChild(textarea);
        textarea.select();
        document.execCommand("copy");
        document.body.removeChild(textarea);
      }
      setCopied(true);
      if (timerRef.current) clearTimeout(timerRef.current);
      timerRef.current = setTimeout(() => setCopied(false), 2500);
    } catch {
      setCopied(false);
    }
  }

  const isLong = card.direction === "LONG";
  const DirectionIcon = isLong ? TrendingUp : TrendingDown;
  const effMult = card.macro_size_mult * card.funding_size_mult;
  const leg1R = (0.5 * effMult).toFixed(2);
  const max3LegR = (1.56 * effMult).toFixed(2);

  return (
    <TechBracketBox className="bg-white p-4 sm:p-5">
      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-[#dde1e7] pb-3">
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-base font-bold tracking-tight text-[#0b0c0f]">{card.symbol}</h3>
            <span className="inline-flex items-center gap-1">
              <StatusBadge status={card.direction} />
            </span>
            <span className="font-mono-tech inline-flex items-center gap-1 border border-emerald-300 bg-emerald-50 px-2 py-0.5 text-[10px] tracking-[0.12em] text-emerald-800 uppercase">
              <ShieldCheck aria-hidden="true" className="h-3 w-3" />
              PASS
            </span>
            <DirectionIcon
              aria-hidden="true"
              className={`h-4 w-4 ${isLong ? "text-emerald-700" : "text-rose-700"}`}
            />
          </div>
          <p className="font-mono-tech tabular-nums text-[11px] text-[#5c6370]">
            CARD {card.card_id} · CREATED {formatIsoUtcShort(card.created_at_utc)} ·{" "}
            <span className="font-medium text-[#0b0c0f]">
              {formatExpiryCountdown(card.expires_at_utc, nowMs)}
            </span>
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <span role="status" aria-live="polite" className="sr-only">
            {copied ? `Copied order parameters for ${card.symbol}` : ""}
          </span>

          {isApproved ? (
            <a
              href="#active-paper-positions"
              className="font-mono-tech inline-flex items-center gap-1.5 border border-amber-300 bg-amber-50 px-3 py-1.5 text-[11px] font-medium tracking-[0.12em] text-amber-900 uppercase transition-colors hover:bg-amber-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#0b0c0f]"
            >
              <CheckCircle2 aria-hidden="true" className="h-3.5 w-3.5 text-amber-700" />
              IN PAPER BOOK
              <ArrowUpRight aria-hidden="true" className="h-3.5 w-3.5" />
            </a>
          ) : onApprove ? (
            <button
              type="button"
              disabled={isApproving}
              onClick={() => onApprove(card.card_id)}
              className="font-mono-tech inline-flex cursor-pointer items-center gap-1.5 border border-emerald-700 bg-emerald-700 px-3 py-1.5 text-[11px] font-medium tracking-[0.12em] text-white uppercase transition-colors hover:bg-emerald-800 disabled:cursor-not-allowed disabled:opacity-60 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#0b0c0f]"
            >
              <CheckCircle2 aria-hidden="true" className="h-3.5 w-3.5" />
              {isApproving ? "Approving..." : "Approve → Paper"}
            </button>
          ) : null}

          <button
            type="button"
            onClick={handleCopy}
            className="font-mono-tech inline-flex cursor-pointer items-center gap-1.5 border border-[#0b0c0f] bg-[#0b0c0f] px-3 py-1.5 text-[11px] font-medium tracking-[0.12em] text-white uppercase transition-colors hover:bg-[#1e222b] focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#0b0c0f]"
          >
            {copied ? (
              <>
                <Check aria-hidden="true" className="h-3.5 w-3.5 text-emerald-300" />
                Copied!
              </>
            ) : (
              <>
                <Copy aria-hidden="true" className="h-3.5 w-3.5" />
                Copy Order Params
              </>
            )}
          </button>
        </div>
      </div>

      <div className="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <div className="border border-[#dde1e7] bg-[#f8fafc] p-3">
          <div className="font-mono-tech text-[10px] tracking-[0.14em] text-[#5c6370] uppercase">
            Entry Zone
          </div>
          <div className="font-mono-tech tabular-nums mt-1 text-sm font-bold text-[#0b0c0f]">
            {formatPrice(card.entry_low)} – {formatPrice(card.entry_high)}
          </div>
          <div className="font-mono-tech tabular-nums mt-0.5 text-[11px] text-[#5c6370]">
            Ref {formatPrice(card.entry_ref)}
          </div>
        </div>

        <div className="border border-[#dde1e7] bg-[#f8fafc] p-3">
          <div className="font-mono-tech text-[10px] tracking-[0.14em] text-[#5c6370] uppercase">
            Initial Stop max(1.5%, 3*ATR14)
          </div>
          <div className="font-mono-tech tabular-nums mt-1 text-sm font-bold text-rose-700">
            {formatPrice(card.initial_stop)}
          </div>
          <div className="font-mono-tech tabular-nums mt-0.5 text-[11px] text-[#5c6370]">
            Dist {card.sl_distance_pct.toFixed(2)}% · ATR14 {card.atr14_pct.toFixed(2)}%
          </div>
        </div>

        <div className="border border-[#dde1e7] bg-[#f8fafc] p-3">
          <div className="font-mono-tech text-[10px] tracking-[0.14em] text-[#5c6370] uppercase">
            Isolated Leverage (5x–20x)
          </div>
          <div className="font-mono-tech tabular-nums mt-1 text-sm font-bold text-[#0b0c0f]">
            {card.suggested_leverage.toFixed(0)}x ISOLATED
          </div>
          <div className="font-mono-tech tabular-nums mt-0.5 text-[11px] text-[#5c6370]">
            Est. Liq {formatPrice(card.est_liq_price)}
          </div>
        </div>

        <div className="border border-[#dde1e7] bg-[#f8fafc] p-3">
          <div className="font-mono-tech text-[10px] tracking-[0.14em] text-[#5c6370] uppercase">
            Full Position Risk
          </div>
          <div className="font-mono-tech tabular-nums mt-1 text-sm font-bold text-[#0b0c0f]">
            {formatUsd(card.risk_usdt)} ({card.risk_pct_applied.toFixed(2)}%)
          </div>
          <div className="font-mono-tech tabular-nums mt-0.5 text-[11px] text-[#5c6370]">
            Eq {formatUsd(card.equity_snapshot_usdt)} · Qty {formatQty(card.full_qty)}
          </div>
        </div>
      </div>

      {card.warnings.length > 0 ? (
        <div className="mt-3 flex flex-wrap items-center gap-2 border border-amber-300 bg-amber-50 px-3 py-2 text-xs text-amber-900">
          <AlertTriangle aria-hidden="true" className="h-3.5 w-3.5 shrink-0 text-amber-700" />
          <span className="font-mono-tech text-[10px] font-medium tracking-[0.12em] uppercase">
            Warnings:
          </span>
          {card.warnings.map((w) => (
            <span
              key={w}
              className="font-mono-tech border border-amber-300 bg-white px-1.5 py-0.5 text-[10px] text-amber-900"
            >
              {w}
            </span>
          ))}
        </div>
      ) : null}

      {card.pyramid_legs.length > 0 ? (
        <div className="mt-4 overflow-x-auto border border-[#dde1e7]">
          <table className="w-full min-w-[540px] border-collapse text-left">
            <thead>
              <tr className="font-mono-tech border-b border-[#dde1e7] bg-[#f4f5f7] text-[10px] tracking-[0.14em] text-[#5c6370] uppercase">
                <th className="px-3 py-2">50/30/20 Pyramid</th>
                <th className="px-3 py-2 text-right">Alloc</th>
                <th className="px-3 py-2 text-right">Limit Price</th>
                <th className="px-3 py-2 text-right">Qty</th>
                <th className="px-3 py-2 text-right">Notional</th>
                <th className="px-3 py-2 text-right">Est. Margin</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[#dde1e7] text-xs">
              {card.pyramid_legs.map((leg) => (
                <tr key={leg.leg_num} className="hover:bg-[#f8fafc]">
                  <td className="font-mono-tech px-3 py-2 font-medium text-[#0b0c0f]">
                    LEG {leg.leg_num}
                  </td>
                  <td className="font-mono-tech tabular-nums px-3 py-2 text-right text-[#5c6370]">
                    {leg.allocation_pct}%
                  </td>
                  <td className="font-mono-tech tabular-nums px-3 py-2 text-right font-medium text-[#0b0c0f]">
                    {formatPrice(leg.price)}
                  </td>
                  <td className="font-mono-tech tabular-nums px-3 py-2 text-right text-[#0b0c0f]">
                    {formatQty(leg.qty)}
                  </td>
                  <td className="font-mono-tech tabular-nums px-3 py-2 text-right text-[#0b0c0f]">
                    {formatUsd(leg.notional_usdt)}
                  </td>
                  <td className="font-mono-tech tabular-nums px-3 py-2 text-right text-[#5c6370]">
                    {formatUsd(leg.margin_usdt)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}

      <div className="font-mono-tech mt-3 flex flex-wrap items-center justify-between gap-2 border-t border-[#dde1e7] pt-3 text-[11px] text-[#5c6370]">
        <span className="tabular-nums text-[#0b0c0f]">
          Leg 1 risk: {leg1R}R | Max 3-leg initial-stop risk: {max3LegR}R
          {effMult < 1 ? " (base cap 1.56R)" : ""}
        </span>
        <span className="tracking-[0.1em] uppercase">
          {card.delivered_to_telegram ? "DM SENT" : "LOGGED ONLY"} · MULT {effMult.toFixed(2)}X
        </span>
      </div>
    </TechBracketBox>
  );
}
