"use client";

import { formatUsd, formatUtcShort } from "@/lib/format";

interface EquityPoint {
  timestamp_ms: number;
  equity: number;
}

export function EquityChart({
  points,
  initialEquity,
}: {
  points: EquityPoint[];
  initialEquity: number;
}) {
  if (!points || points.length < 2) {
    return (
      <div className="font-mono-tech flex h-56 items-center justify-center border border-dashed border-[#dde1e7] text-xs text-[#5c6370]">
        // NOT ENOUGH EQUITY POINTS TO RENDER CURVE
      </div>
    );
  }

  const width = 820;
  const height = 220;
  const padX = 48;
  const padY = 20;
  const values = points.map((p) => p.equity);
  const minVal = Math.min(...values, initialEquity) * 0.995;
  const maxVal = Math.max(...values, initialEquity) * 1.005;
  const range = Math.max(1, maxVal - minVal);

  const toX = (idx: number) =>
    padX + (idx / (points.length - 1)) * (width - padX * 2);
  const toY = (val: number) =>
    height - padY - ((val - minVal) / range) * (height - padY * 2);

  const linePath = points
    .map((p, idx) => `${idx === 0 ? "M" : "L"}${toX(idx).toFixed(1)},${toY(p.equity).toFixed(1)}`)
    .join(" ");

  const areaPath = `${linePath} L${toX(points.length - 1).toFixed(1)},${height - padY} L${toX(0).toFixed(1)},${height - padY} Z`;
  const baselineY = toY(initialEquity);
  const lastEquity = values[values.length - 1];
  const isPositive = lastEquity >= initialEquity;
  const strokeColor = isPositive ? "#06b6d4" : "#e11d48";

  return (
    <div className="w-full overflow-x-auto">
      <svg viewBox={`0 0 ${width} ${height}`} className="h-56 w-full min-w-[520px]">
        <defs>
          <linearGradient id="eqFill" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor={strokeColor} stopOpacity="0.22" />
            <stop offset="100%" stopColor={strokeColor} stopOpacity="0.0" />
          </linearGradient>
        </defs>

        {/* Baseline initial equity */}
        <line
          x1={padX}
          x2={width - padX}
          y1={baselineY}
          y2={baselineY}
          stroke="#94a3b8"
          strokeDasharray="4 4"
          strokeWidth="1"
        />

        {/* Area & Line */}
        <path d={areaPath} fill="url(#eqFill)" />
        <path d={linePath} fill="none" stroke={strokeColor} strokeWidth="2.2" />

        {/* Points */}
        {points.map((p, idx) => (
          <circle
            key={`${p.timestamp_ms}-${idx}`}
            cx={toX(idx)}
            cy={toY(p.equity)}
            r={idx === points.length - 1 ? 4 : 2.5}
            fill={idx === points.length - 1 ? "#0b0c0f" : strokeColor}
          />
        ))}

        {/* Axis labels */}
        <text x={6} y={padY + 4} className="fill-[#5c6370] font-mono text-[10px]">
          {formatUsd(maxVal)}
        </text>
        <text x={6} y={height - padY} className="fill-[#5c6370] font-mono text-[10px]">
          {formatUsd(minVal)}
        </text>
        <text x={padX} y={height - 4} className="fill-[#5c6370] font-mono text-[10px]">
          {formatUtcShort(points[0].timestamp_ms)} UTC
        </text>
        <text
          x={width - padX}
          y={height - 4}
          textAnchor="end"
          className="fill-[#5c6370] font-mono text-[10px]"
        >
          {formatUtcShort(points[points.length - 1].timestamp_ms)} UTC
        </text>
      </svg>
    </div>
  );
}
