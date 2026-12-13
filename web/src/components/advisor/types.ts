export interface PyramidLeg {
  leg_num: number;
  allocation_pct: number;
  price: number;
  qty: number;
  notional_usdt: number;
  margin_usdt: number;
}

export interface ManualCardItem {
  card_id: string;
  signal_id: number | null;
  symbol: string;
  direction: "LONG" | "SHORT";
  entry_low: number;
  entry_high: number;
  entry_ref: number;
  initial_stop: number;
  sl_distance_pct: number;
  atr14_pct: number;
  suggested_leverage: number;
  est_liq_price: number;
  equity_snapshot_usdt: number;
  risk_pct_applied: number;
  macro_size_mult: number;
  funding_size_mult: number;
  warnings: string[];
  risk_usdt: number;
  full_notional_usdt: number;
  full_qty: number;
  leg1_notional_usdt: number;
  leg1_qty: number;
  leg1_margin_usdt: number;
  pyramid_legs: PyramidLeg[];
  rendered_text: string;
  delivered_to_telegram: boolean;
  created_at_utc: string;
  expires_at_utc: string;
}

export interface AdvisorPaperPosition {
  position_id: string;
  card_id: string;
  signal_id: number | null;
  symbol: string;
  direction: "LONG" | "SHORT";
  status: "OPEN" | "CLOSED_MANUAL" | "CLOSED_SL" | "CLOSED_LIQ" | "CLOSED_TP" | "CLOSED_TRAIL";
  entry_price: number;
  initial_stop: number;
  trail_stop: number;
  est_liq_price: number;
  leverage: number;
  legs_filled: number;
  pyramid_legs: PyramidLeg[];
  qty: number;
  notional_usdt: number;
  margin_allocated_usdt: number;
  risk_usdt: number;
  fees_paid_usdt: number;
  funding_paid_usdt: number;
  opened_at_utc: string;
  closed_at_utc: string | null;
  exit_price: number | null;
  realized_pnl_usdt: number | null;
  realized_r_multiple: number | null;
  mark_price: number | null;
  unrealized_pnl_usdt: number | null;
  unrealized_r: number | null;
  take_profit: number | null;
}

export interface SignalAuditItem {
  id: number;
  source_type: string;
  source_chat_name: string | null;
  symbol: string | null;
  direction: string | null;
  grade: string;
  reject_reasons: string[];
  confidence: number | null;
  created_at_utc: string;
  expires_at_utc: string;
}

export interface IntelItem {
  id: number;
  source_type: string;
  source_url: string | null;
  ticker: string | null;
  bias: string;
  key_levels: string[];
  timeframe: string | null;
  summary: string;
  parser_backend: string | null;
  created_at_utc: string;
  expires_at_utc: string;
}

export interface PreNycBrief {
  id: number;
  brief_date_ict: string;
  scheduled_for_utc: string;
  sent_at_utc: string | null;
  status: string;
  rendered_text: string;
}

export interface AdvisorStatusSummary {
  latest_brief_at_utc: string | null;
  latest_brief_date_ict: string | null;
  latest_brief_status: string | null;
  llm_calls_today: number;
  llm_daily_cap: number;
  active_card_count: number;
  active_intel_count: number;
  recent_signal_count: number;
  open_paper_count: number;
  closed_paper_count: number;
  advisor_realized_pnl_usdt: number;
}

export interface SourceAttributionRow {
  source_name: string;
  source_type: string;
  total_signals: number;
  pass_count: number;
  reject_count: number;
  needs_sl_count: number;
  closed_trades: number;
  win_count: number;
  win_rate_pct: number | null;
  avg_r: number | null;
  net_pnl_usdt: number;
}

export interface GateAttributionRow {
  reason_code: string;
  rejected_count: number;
  evaluated_24h_count: number;
  hypothetical_win_rate_24h_pct: number | null;
  avg_24h_r: number | null;
  evaluated_72h_count: number;
  hypothetical_win_rate_72h_pct: number | null;
  avg_72h_r: number | null;
}

export interface AdvisorAttributionSummary {
  sources: SourceAttributionRow[];
  gates: GateAttributionRow[];
  evaluated_count: number;
  pending_count: number;
}

export interface AdvisorApiResponse {
  available: boolean;
  db_path: string;
  generated_at_utc: string;
  status: AdvisorStatusSummary;
  active_cards: ManualCardItem[];
  recent_signals: SignalAuditItem[];
  active_intel: IntelItem[];
  latest_brief: PreNycBrief | null;
  open_paper_positions: AdvisorPaperPosition[];
  closed_paper_positions: AdvisorPaperPosition[];
  approved_card_ids: string[];
  watch_chats: string[];
  attribution: AdvisorAttributionSummary;
}
