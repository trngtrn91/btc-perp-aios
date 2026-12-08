import type { ButtonHTMLAttributes, ReactNode } from "react";
import { cn } from "@/lib/format";

export function TechBracketBox({
  children,
  className,
}: {
  children: ReactNode;
  className?: string;
}) {
  return (
    <div className={cn("glass-panel relative border border-[#dde1e7]", className)}>
      <span aria-hidden="true" className="pointer-events-none absolute -top-px -left-px h-2.5 w-2.5 border-t border-l border-[#0b0c0f]/75" />
      <span aria-hidden="true" className="pointer-events-none absolute -top-px -right-px h-2.5 w-2.5 border-t border-r border-[#0b0c0f]/75" />
      <span aria-hidden="true" className="pointer-events-none absolute -bottom-px -left-px h-2.5 w-2.5 border-b border-l border-[#0b0c0f]/75" />
      <span aria-hidden="true" className="pointer-events-none absolute -right-px -bottom-px h-2.5 w-2.5 border-r border-b border-[#0b0c0f]/75" />
      {children}
    </div>
  );
}

export function TechStatCard({
  value,
  label,
  hint,
  accent = "default",
}: {
  value: string | number;
  label: string;
  hint?: string;
  accent?: "default" | "cyan" | "violet";
}) {
  const accentDot =
    accent === "cyan"
      ? "bg-cyan-500"
      : accent === "violet"
        ? "bg-violet-600"
        : "bg-[#0b0c0f]";

  return (
    <TechBracketBox className="p-4 sm:p-5">
      <div className="flex items-center justify-between gap-2">
        <span className="font-mono-tech text-[10px] font-medium tracking-[0.16em] text-[#5c6370] uppercase">
          {label}
        </span>
        <span className={`h-1.5 w-1.5 rounded-full ${accentDot}`} />
      </div>
      <div className="tabular-nums mt-2.5 text-2xl font-bold tracking-tight text-[#0b0c0f] sm:text-3xl">
        {value}
      </div>
      {hint ? (
        <div className="font-mono-tech tabular-nums mt-1 text-[11px] text-[#5c6370]">{hint}</div>
      ) : null}
    </TechBracketBox>
  );
}

export function TechButton({
  variant = "solid",
  className,
  children,
  type = "button",
  ...props
}: ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: "solid" | "bracket";
  children: ReactNode;
}) {
  if (variant === "bracket") {
    return (
      <button
        type={type}
        {...props}
        className={cn(
          "font-mono-tech glass-panel relative inline-flex cursor-pointer items-center justify-center gap-2 border border-[#dde1e7] px-4 py-2.5 text-xs font-medium tracking-[0.14em] text-[#0b0c0f] uppercase transition hover:border-[#0b0c0f]/45 hover:bg-white disabled:cursor-not-allowed disabled:opacity-45",
          className,
        )}
      >
        <span aria-hidden="true" className="pointer-events-none absolute -top-px -left-px h-2 w-2 border-t border-l border-[#0b0c0f]" />
        <span aria-hidden="true" className="pointer-events-none absolute -top-px -right-px h-2 w-2 border-t border-r border-[#0b0c0f]" />
        <span aria-hidden="true" className="pointer-events-none absolute -bottom-px -left-px h-2 w-2 border-b border-l border-[#0b0c0f]" />
        <span aria-hidden="true" className="pointer-events-none absolute -right-px -bottom-px h-2 w-2 border-r border-b border-[#0b0c0f]" />
        {children}
      </button>
    );
  }

  return (
    <button
      type={type}
      {...props}
      className={cn(
        "font-mono-tech inline-flex cursor-pointer items-center justify-center gap-2 border border-[#0b0c0f] bg-[#0b0c0f] px-4 py-2.5 text-xs font-medium tracking-[0.14em] text-white uppercase transition hover:bg-[#1e212a] disabled:cursor-not-allowed disabled:opacity-45",
        className,
      )}
    >
      {children}
    </button>
  );
}

const BADGE_MAP: Record<string, string> = {
  LONG: "border-emerald-300 bg-emerald-50 text-emerald-800",
  SHORT: "border-rose-300 bg-rose-50 text-rose-800",
  KEEP: "border-emerald-300 bg-emerald-50 text-emerald-800",
  DROP: "border-rose-200 bg-rose-50 text-rose-700",
  BASELINE: "border-cyan-300 bg-cyan-50 text-cyan-800",
  TP_HIT: "border-emerald-300 bg-emerald-50 text-emerald-800",
  SL_HIT: "border-rose-200 bg-rose-50 text-rose-700",
  TIME_STOP: "border-amber-300 bg-amber-50 text-amber-800",
  PASS: "border-emerald-300 bg-emerald-50 text-emerald-800",
  HOLD: "border-amber-300 bg-amber-50 text-amber-800",
  NEEDS_SL: "border-amber-300 bg-amber-50 text-amber-800",
  REJECT: "border-rose-300 bg-rose-50 text-rose-800",
  IGNORED: "border-[#dde1e7] bg-[#f4f5f7] text-[#5c6370]",
  BULLISH: "border-emerald-300 bg-emerald-50 text-emerald-800",
  BEARISH: "border-rose-300 bg-rose-50 text-rose-800",
  NEUTRAL: "border-[#dde1e7] bg-[#f4f5f7] text-[#5c6370]",
  MIXED: "border-amber-300 bg-amber-50 text-amber-800",
  SENT: "border-emerald-300 bg-emerald-50 text-emerald-800",
  DRY_RUN: "border-amber-300 bg-amber-50 text-amber-800",
  FAILED: "border-rose-300 bg-rose-50 text-rose-800",
  ADVISOR: "border-amber-300 bg-amber-50 text-amber-800",
  CLOSED_MANUAL: "border-[#dde1e7] bg-[#f4f5f7] text-[#5c6370]",
  CLOSED_TP: "border-emerald-300 bg-emerald-50 text-emerald-800",
  CLOSED_TRAIL: "border-emerald-300 bg-emerald-50 text-emerald-800",
  CLOSED_SL: "border-rose-300 bg-rose-50 text-rose-800",
  CLOSED_LIQ: "border-rose-300 bg-rose-50 text-rose-800",
  OPEN: "border-cyan-300 bg-cyan-50 text-cyan-800",
  NORMAL_5PCT: "border-emerald-300 bg-emerald-50 text-emerald-800",
  BRAKE_2_5PCT: "border-amber-300 bg-amber-50 text-amber-800",
};

export function StatusBadge({ status, label }: { status: string; label?: string }) {
  return (
    <span
      className={cn(
        "font-mono-tech tabular-nums inline-flex items-center gap-1.5 border px-2 py-0.5 text-[10px] font-medium tracking-[0.12em] uppercase",
        BADGE_MAP[status] ?? "border-[#dde1e7] bg-white text-[#5c6370]",
      )}
    >
      {label ?? status.replace(/_/g, " ")}
    </span>
  );
}
