import { formatUtcShort } from "@/lib/format";
import type { ManualCardItem } from "./types";

export function formatIsoUtcShort(isoStr: string | null): string {
  if (!isoStr) return "—";
  const ms = Date.parse(isoStr);
  if (!Number.isFinite(ms)) return "—";
  return formatUtcShort(ms);
}

export function formatPrice(value: number): string {
  if (!Number.isFinite(value)) return "—";
  const abs = Math.abs(value);
  const decimals = abs >= 1000 ? 2 : abs >= 1 ? 3 : 4;
  return new Intl.NumberFormat("en-US", {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  }).format(value);
}

export function formatQty(value: number): string {
  if (!Number.isFinite(value)) return "—";
  const abs = Math.abs(value);
  const decimals = abs >= 100 ? 2 : abs >= 1 ? 3 : 4;
  return value.toFixed(decimals);
}

export function formatExpiryCountdown(expiresAtUtc: string, nowMs: number): string {
  const target = Date.parse(expiresAtUtc);
  if (!Number.isFinite(target)) return "—";
  const diffMs = target - nowMs;
  if (diffMs <= 0) return "EXPIRED";
  const totalMinutes = Math.floor(diffMs / 60_000);
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  if (hours >= 24) {
    const days = Math.floor(hours / 24);
    const remHours = hours % 24;
    return `${days}d ${remHours}h left`;
  }
  if (hours > 0) {
    return `${hours}h ${minutes}m left`;
  }
  return `${Math.max(1, minutes)}m left`;
}

export function isSafeHttpUrl(raw: string | null): string | null {
  if (!raw) return null;
  try {
    const parsed = new URL(raw);
    if (parsed.protocol === "https:" || parsed.protocol === "http:") {
      return parsed.toString();
    }
    return null;
  } catch {
    return null;
  }
}

export function buildClipboardPayload(card: ManualCardItem): string {
  const legsLines = card.pyramid_legs.map(
    (leg) =>
      `Leg ${leg.leg_num} (${leg.allocation_pct}%): @ ${formatPrice(leg.price)} | Qty ${formatQty(leg.qty)} | Notional $${leg.notional_usdt.toFixed(2)} | Margin $${leg.margin_usdt.toFixed(2)}`,
  );

  return [
    `ADVISOR MANUAL EXECUTION PARAMS // ${card.symbol} ${card.direction}`,
    `Card ID: ${card.card_id}`,
    `Entry Zone: ${formatPrice(card.entry_low)} - ${formatPrice(card.entry_high)} (Ref: ${formatPrice(card.entry_ref)})`,
    `Initial Stop: ${formatPrice(card.initial_stop)} (-${card.sl_distance_pct.toFixed(2)}% | ATR14: ${card.atr14_pct.toFixed(2)}%)`,
    `Isolated Leverage: ${card.suggested_leverage.toFixed(0)}x | Est. Liq: ${formatPrice(card.est_liq_price)}`,
    `Sizing: Risk $${card.risk_usdt.toFixed(2)} (${card.risk_pct_applied.toFixed(2)}% of $${card.equity_snapshot_usdt.toFixed(2)}) | Full Qty ${formatQty(card.full_qty)} ($${card.full_notional_usdt.toFixed(2)})`,
    ...legsLines,
    card.warnings.length > 0 ? `Warnings: ${card.warnings.join(", ")}` : "Warnings: None",
  ].join("\n");
}
