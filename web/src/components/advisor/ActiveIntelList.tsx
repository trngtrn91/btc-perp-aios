import { ChevronDown, ExternalLink, Minus, TrendingDown, TrendingUp } from "lucide-react";
import { StatusBadge, TechBracketBox } from "@/components/ui/TechPrimitives";
import { formatExpiryCountdown, formatIsoUtcShort, isSafeHttpUrl } from "./formatters";
import type { IntelItem } from "./types";

interface ActiveIntelListProps {
  items: IntelItem[];
  nowMs: number;
  isOpen: boolean;
  onToggle: (nextOpen: boolean) => void;
}

function BiasIcon({ bias }: { bias: string }) {
  const upper = bias.toUpperCase();
  if (upper === "BULLISH") {
    return <TrendingUp aria-hidden="true" className="h-3.5 w-3.5 text-emerald-700" />;
  }
  if (upper === "BEARISH") {
    return <TrendingDown aria-hidden="true" className="h-3.5 w-3.5 text-rose-700" />;
  }
  return <Minus aria-hidden="true" className="h-3.5 w-3.5 text-[#5c6370]" />;
}

export function ActiveIntelList({ items, nowMs, isOpen, onToggle }: ActiveIntelListProps) {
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
              Secondary Intel Feed
            </span>
            <h3 className="text-sm font-bold tracking-tight text-[#0b0c0f]">
              Active X &amp; YouTube Intel ({items.length})
            </h3>
          </div>
          <div className="flex items-center gap-2">
            <span className="font-mono-tech tabular-nums border border-[#dde1e7] bg-[#f4f5f7] px-2 py-0.5 text-[10px] text-[#5c6370]">
              {items.length} ACTIVE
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
          {items.length === 0 ? (
            <div className="font-mono-tech py-6 text-center text-xs text-[#5c6370]">
              No active X or YouTube intel items.
            </div>
          ) : (
            <ul className="divide-y divide-[#dde1e7]">
              {items.map((item) => {
                const safeUrl = isSafeHttpUrl(item.source_url);
                return (
                  <li key={item.id} className="space-y-2 py-3 first:pt-1 last:pb-1">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-mono-tech border border-[#dde1e7] bg-[#f4f5f7] px-1.5 py-0.5 text-[10px] font-medium tracking-[0.1em] text-[#0b0c0f] uppercase">
                          {item.source_type}
                        </span>
                        <span className="font-mono-tech text-xs font-bold text-[#0b0c0f]">
                          {item.ticker ?? "MACRO"}
                        </span>
                        <span className="inline-flex items-center gap-1">
                          <BiasIcon bias={item.bias} />
                          <StatusBadge status={item.bias.toUpperCase()} />
                        </span>
                        {item.timeframe ? (
                          <span className="font-mono-tech text-[10px] tracking-[0.1em] text-[#5c6370] uppercase">
                            TF {item.timeframe}
                          </span>
                        ) : null}
                      </div>
                      <span className="font-mono-tech tabular-nums text-[10px] text-[#5c6370]">
                        {formatExpiryCountdown(item.expires_at_utc, nowMs)}
                      </span>
                    </div>

                    <p className="break-words text-xs leading-relaxed text-[#0b0c0f]">
                      {item.summary}
                    </p>

                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-1.5">
                        {item.key_levels.map((lvl, idx) => (
                          <span
                            key={`${item.id}-lvl-${idx}`}
                            className="font-mono-tech tabular-nums border border-cyan-200 bg-cyan-50 px-1.5 py-0.5 text-[10px] text-cyan-900"
                          >
                            {lvl}
                          </span>
                        ))}
                      </div>
                      <div className="flex items-center gap-2">
                        <span className="font-mono-tech tabular-nums text-[10px] text-[#5c6370]">
                          {formatIsoUtcShort(item.created_at_utc)}
                        </span>
                        {safeUrl ? (
                          <a
                            href={safeUrl}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="font-mono-tech inline-flex items-center gap-1 text-[10px] font-medium tracking-[0.1em] text-cyan-800 uppercase hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-[#0b0c0f]"
                          >
                            SOURCE
                            <ExternalLink aria-hidden="true" className="h-3 w-3" />
                          </a>
                        ) : null}
                      </div>
                    </div>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      </details>
    </TechBracketBox>
  );
}
