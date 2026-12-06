"use client";

import { useState } from "react";
import { TechBracketBox } from "@/components/ui/TechPrimitives";
import type { PlaybookEquityPoint, PlaybookSummary } from "@/lib/playbooksConfig";
import { formatUsd, formatUtcShort } from "@/lib/format";

export interface NormalizedSeriesItem {
  account_key: string;
  label: string;
  color_token: string;
  points: PlaybookEquityPoint[];
  summary?: PlaybookSummary;
}

const STROKE_MAP: Record<string, { stroke: string; dot: string; badge: string }> = {
  cyan: {
    stroke: "#06b6d4",
    dot: "bg-cyan-500",
    badge: "border-cyan-300 bg-cyan-50 text-cyan-800",
  },
  violet: {
    stroke: "#7c3aed",
    dot: "bg-violet-600",
    badge: "border-violet-300 bg-violet-50 text-violet-800",
  },
  emerald: {
    stroke: "#059669",
    dot: "bg-emerald-600",
    badge: "border-emerald-300 bg-emerald-50 text-emerald-800",
  },
  amber: {
    stroke: "#d97706",
    dot: "bg-amber-600",
    badge: "border-amber-300 bg-amber-50 text-amber-800",
  },
};

function getStyleForColor(token: string) {
  return STROKE_MAP[token] ?? STROKE_MAP.cyan;
}

export function NormalizedReturnChart({
  series,
  title = "Normalized % Return Curve (Zero-Baseline Comparison)",
  subtitle = "// MULTI-PLAYBOOK EQUITY RETURN · (MTM / START - 1) × 100",
}: {
  series: NormalizedSeriesItem[];
  title?: string;
  subtitle?: string;
}) {
  const [hiddenKeys, setHiddenKeys] = useState<Record<string, boolean>>({});

  const toggleKey = (key: string) => {
    setHiddenKeys((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const visibleSeries = series.filter(
    (s) => !hiddenKeys[s.account_key] && s.points.length >= 2,
  );
  const anyHasPoints = series.some((s) => s.points.length >= 2);

  const width = 820;
  const height = 240;
  const padL = 58;
  const padR = 20;
  const padT = 18;
  const padB = 30;
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;

  const allPoints = visibleSeries.flatMap((s) => s.points);
  const allTimestamps = allPoints.map((p) => p.timestamp_ms);
  const minTs = allTimestamps.length > 0 ? Math.min(...allTimestamps) : 0;
  const maxTs = allTimestamps.length > 0 ? Math.max(...allTimestamps) : 1;
  const tsSpan = Math.max(1, maxTs - minTs);

  const allReturns = allPoints.map((p) => p.return_pct);
  const rawMinR = allReturns.length > 0 ? Math.min(0, ...allReturns) : -1;
  const rawMaxR = allReturns.length > 0 ? Math.max(0, ...allReturns) : 1;
  const rPad = Math.max(0.5, (rawMaxR - rawMinR) * 0.14);
  const minR = rawMinR - rPad;
  const maxR = rawMaxR + rPad;
  const rSpan = Math.max(0.1, maxR - minR);

  const mapX = (ts: number) => padL + ((ts - minTs) / tsSpan) * plotW;
  const mapY = (retPct: number) => padT + plotH - ((retPct - minR) / rSpan) * plotH;
  const zeroY = mapY(0);

  return (
    <TechBracketBox className="p-5">
      <div className="mb-3 flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="font-mono-tech text-[10px] tracking-[0.18em] text-[#5c6370] uppercase">
            {subtitle}
          </div>
          <h3 className="text-base font-bold text-[#0b0c0f]">{title}</h3>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {series.map((s) => {
            const style = getStyleForColor(s.color_token);
            const isHidden = Boolean(hiddenKeys[s.account_key]);
            const lastPt = s.points[s.points.length - 1];
            const latestPct = s.summary?.net_return_pct ?? lastPt?.return_pct ?? 0;
            return (
              <button
                key={s.account_key}
                type="button"
                onClick={() => toggleKey(s.account_key)}
                aria-pressed={!isHidden}
                className={`font-mono-tech inline-flex cursor-pointer items-center gap-2 border px-2.5 py-1 text-[11px] transition-opacity ${
                  isHidden
                    ? "border-[#dde1e7] bg-[#f4f5f7] text-[#5c6370] opacity-55"
                    : `${style.badge}`
                }`}
              >
                <span className={`h-2 w-2 rounded-full ${style.dot}`} />
                <span className="font-semibold">{s.label}</span>
                <span className="tabular-nums font-bold">
                  {latestPct >= 0 ? "+" : ""}
                  {latestPct.toFixed(2)}%
                </span>
                {lastPt ? (
                  <span className="hidden text-[10px] opacity-80 sm:inline">
                    ({formatUsd(lastPt.mtm_equity_usdt)})
                  </span>
                ) : null}
              </button>
            );
          })}
        </div>
      </div>

      {!anyHasPoints || visibleSeries.length === 0 ? (
        <div className="font-mono-tech flex h-[240px] items-center justify-center border border-dashed border-[#dde1e7] bg-white/70 px-4 text-center text-xs text-[#5c6370]">
          {!anyHasPoints
            ? "// AWAITING MULTI-BAR TELEMETRY — CURVES RENDER AFTER 2+ SCANNED 4H SNAPSHOTS"
            : "// ALL CURVES HIDDEN — CLICK A PLAYBOOK LEGEND PILL ABOVE TO RESTORE"}
        </div>
      ) : (
        <div className="w-full overflow-x-auto">
          <svg
            viewBox={`0 0 ${width} ${height}`}
            className="h-[240px] w-full min-w-[520px] select-none"
            role="img"
            aria-label={title}
          >
            {[0, 0.25, 0.5, 0.75, 1].map((t) => {
              const y = padT + t * plotH;
              const val = maxR - t * rSpan;
              return (
                <g key={t}>
                  <line
                    x1={padL}
                    x2={width - padR}
                    y1={y}
                    y2={y}
                    stroke="#dde1e7"
                    strokeDasharray="3 3"
                  />
                  <text
                    x={padL - 8}
                    y={y + 3}
                    textAnchor="end"
                    fontSize="10"
                    fill="#5c6370"
                    fontFamily="var(--font-mono-tech), monospace"
                  >
                    {val >= 0 ? "+" : ""}
                    {val.toFixed(1)}%
                  </text>
                </g>
              );
            })}

            {zeroY >= padT && zeroY <= padT + plotH ? (
              <line
                x1={padL}
                x2={width - padR}
                y1={zeroY}
                y2={zeroY}
                stroke="#5c6370"
                strokeWidth="1"
                strokeDasharray="4 4"
                opacity="0.7"
              />
            ) : null}

            {visibleSeries.map((s) => {
              const style = getStyleForColor(s.color_token);
              const d = s.points
                .map(
                  (pt, idx) =>
                    `${idx === 0 ? "M" : "L"}${mapX(pt.timestamp_ms).toFixed(1)},${mapY(pt.return_pct).toFixed(1)}`,
                )
                .join(" ");
              const lastPt = s.points[s.points.length - 1];
              return (
                <g key={s.account_key}>
                  <path
                    d={d}
                    fill="none"
                    stroke={style.stroke}
                    strokeWidth="2.2"
                    strokeLinejoin="round"
                    strokeLinecap="round"
                  />
                  <circle
                    cx={mapX(lastPt.timestamp_ms)}
                    cy={mapY(lastPt.return_pct)}
                    r="3.8"
                    fill={style.stroke}
                    stroke="#ffffff"
                    strokeWidth="1.5"
                  />
                </g>
              );
            })}

            <text
              x={padL}
              y={height - 6}
              fontSize="10"
              fill="#5c6370"
              fontFamily="var(--font-mono-tech), monospace"
            >
              {minTs > 0 ? formatUtcShort(minTs) : ""}
            </text>
            <text
              x={width - padR}
              y={height - 6}
              textAnchor="end"
              fontSize="10"
              fill="#5c6370"
              fontFamily="var(--font-mono-tech), monospace"
            >
              {maxTs > 1 ? formatUtcShort(maxTs) : ""}
            </text>
          </svg>
        </div>
      )}
    </TechBracketBox>
  );
}
