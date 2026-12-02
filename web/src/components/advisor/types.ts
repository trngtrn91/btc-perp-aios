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
}
