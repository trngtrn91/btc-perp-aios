"use client";

import {
  Activity,
  CalendarClock,
  Database,
  Play,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  X,
} from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { AdvisorPaperPositionRow } from "@/components/advisor/AdvisorPaperPositionRow";
import { AdvisorSectionContainer } from "@/components/advisor/AdvisorSectionContainer";
import { ClosedAdvisorTradesPanel } from "@/components/advisor/ClosedAdvisorTradesPanel";
import { useAdvisorData } from "@/components/advisor/useAdvisorData";
import { PlaybookCompareView } from "@/components/PlaybookCompareView";
import { PlaybookDetailView } from "@/components/PlaybookDetailView";
import {
  StatusBadge,
  TechBracketBox,
  TechButton,
  TechStatCard,
} from "@/components/ui/TechPrimitives";
import type {
  PlaybookDetailResponse,
  PlaybooksCompareResponse,
} from "@/lib/playbooksConfig";
import { formatBillions, formatSignedUsd, formatUsd, formatUtcShort } from "@/lib/format";

const POLL_INTERVAL_MS = 15_000;

const WATCHLIST = [
  { symbol: "BTCUSDT", tier: "CORE", priority: "P1" },
  { symbol: "ETHUSDT", tier: "CORE", priority: "P2" },
  { symbol: "SOLUSDT", tier: "CORE", priority: "P3" },
  { symbol: "BNBUSDT", tier: "CORE", priority: "P4" },
  { symbol: "XRPUSDT", tier: "CORE", priority: "P5" },
  { symbol: "LINKUSDT", tier: "CORE", priority: "P6" },
  { symbol: "ZECUSDT", tier: "SATELLITE", priority: "SAT" },
  { symbol: "1000PEPEUSDT", tier: "SATELLITE", priority: "SAT" },
];

interface OpenPosition {
  sleeve?: "CTA" | "WICK" | string;
  symbol: string;
  tier: string;
  direction: string;
  leverage: number;
  margin_allocated_usdt: number;
  est_liq_price: number;
  opened_at_ms: number;
  entry: number;
  qty: number;
  notional: number;
  risk_usdt: number;
  trail_stop: number;
  legs_filled: number;
  pending_legs: Array<{ px?: number; price?: number; qty?: number; filled?: boolean }>;
  live_price?: number | null;
  unrealized_pnl_usdt?: number | null;
}

interface ClosedPaperTrade {
  trade_id: string;
  sleeve?: "CTA" | "WICK" | string;
  symbol: string;
  direction: string;
  leverage?: number;
  legs_filled: number;
  opened_at_ms: number;
  closed_at_ms: number;
  entry: number;
  exit: number;
  net_pnl: number;
  net_r: number;
  fees: number;
  funding: number;
  equity_after: number;
  exit_reason: string;
}

interface PaperStatePayload {
  strategy_version: string;
  mode: string;
  initial_equity_usdt: number;
  equity_usdt: number;
  mtm_equity_usdt?: number;
  peak_mtm_equity?: number;
  mtm_dd_pct?: number;
  h1_tier?: "NORMAL_5PCT" | "BRAKE_2_5PCT" | string;
  active_risk_pct?: number;
  open_positions: Record<string, OpenPosition>;
  closed_count: number;
  closed_trades?: ClosedPaperTrade[];
  last_bar_ms_by_symbol: Record<string, number>;
}

interface CoinDiagnostic {
  live_price?: number;
  change_24h_pct?: number;
  close: number;
  macro_bias: "BULL" | "BEAR" | string;
  stoch_rsi_k?: number;
  stoch_pinned?: boolean;
  wick_status?: string;
  dist_to_high_pct: number;
  dist_to_low_pct: number;
  live_dist_to_high_pct?: number;
  live_dist_to_low_pct?: number;
  vol_ratio: number;
  va_position: "ABOVE_VAH" | "BELOW_VAL" | "INSIDE_VA" | string;
  live_va_position?: "ABOVE_VAH" | "BELOW_VAL" | "INSIDE_VA" | string;
  live_breaking?: boolean;
  live_status?: string;
  unrealized_pnl_usdt?: number | null;
  spot_cvd: number;
  blocking_reason: string;
  bar_close_ms: number;
  price_updated_utc?: string;
}

interface PaperScanPayload {
  strategy_version: string;
  profile?: string;
  scanned_at_utc: string;
  peak_mtm_equity?: number;
  mtm_dd_pct?: number;
  h1_tier?: "NORMAL_5PCT" | "BRAKE_2_5PCT" | string;
  active_risk_pct?: number;
  max_same_dir_heat_pct?: number;
  daily_dd_limit_pct?: number;
  macro_regime: string;
  circuit_breaker_locked: boolean;
  circuit_breaker_reason: string | null;
  diagnostics?: Record<string, CoinDiagnostic>;
  sheets_outbox: {
    configured: boolean;
    auth_mode?: string;
    pending: number;
    synced: number;
    failed: number;
  };
  errors: string[];
}

interface MacroPayload {
  regime: "ALLOW" | "REDUCE" | "HALT";
  size_multiplier: number;
  rationale: string;
  next_event: { name: string; region: string; timestamp_utc: string; hours_until: number } | null;
  upcoming_events: Array<{ name: string; region: string; timestamp_utc: string; hours_until: number }>;
}

interface PositioningPayload {
  updated_at_utc: string;
  total_open_interest_btc: number;
  total_open_interest_usd: number;
  oi_weighted_funding_8h: number;
  perp_spot_basis_bps: number;
  coinbase_premium_bps: number;
  exchanges: Record<string, { status: string }>;
}

const DOT_COLOR: Record<string, string> = {
  cyan: "bg-cyan-500",
  violet: "bg-violet-600",
  emerald: "bg-emerald-600",
  amber: "bg-amber-600",
};

export default function LivePaperDashboardPage() {
  const [activeTab, setActiveTab] = useState<string>("compare");
  const activeTabRef = useRef<string>("compare");
  const [compareData, setCompareData] = useState<PlaybooksCompareResponse | null>(null);
  const [detailByKey, setDetailByKey] = useState<Record<string, PlaybookDetailResponse>>({});
  const [paperState, setPaperState] = useState<PaperStatePayload | null>(null);
  const [paperScan, setPaperScan] = useState<PaperScanPayload | null>(null);
  const [macro, setMacro] = useState<MacroPayload | null>(null);
  const [positioning, setPositioning] = useState<PositioningPayload | null>(null);
  const [loading, setLoading] = useState(true);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [scanning, setScanning] = useState(false);
  const [refreshingPos, setRefreshingPos] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const advisor = useAdvisorData();

  const fetchPlaybookDetail = useCallback(async (accountKey: string) => {
    const res = await fetch(
      `/api/playbooks?account_key=${encodeURIComponent(accountKey)}`,
      { cache: "no-store" },
    );
    if (!res.ok) {
      throw new Error(`Playbook ${accountKey} HTTP ${res.status}`);
    }
    const payload = (await res.json()) as PlaybookDetailResponse;
    setDetailByKey((prev) => ({ ...prev, [accountKey]: payload }));
    return payload;
  }, []);

  const loadDashboard = useCallback(
    async (silent = false, explicitTab?: string) => {
      if (silent) {
        setIsRefreshing(true);
      }
      const tabToLoad = explicitTab ?? activeTabRef.current;
      try {
        const [overviewRes, playbooksRes] = await Promise.all([
          fetch("/api/overview", { cache: "no-store" }),
          fetch("/api/playbooks", { cache: "no-store" }),
        ]);
        if (!overviewRes.ok) {
          throw new Error(`Overview HTTP ${overviewRes.status}`);
        }
        if (!playbooksRes.ok) {
          throw new Error(`Playbooks HTTP ${playbooksRes.status}`);
        }
        const [overviewData, playbooksData] = await Promise.all([
          overviewRes.json(),
          playbooksRes.json() as Promise<PlaybooksCompareResponse>,
        ]);

        setPaperState(overviewData.paperState);
        setPaperScan(overviewData.paperScan);
        setMacro(overviewData.macro);
        if (overviewData.positioning) {
          setPositioning(overviewData.positioning);
        }
        setCompareData(playbooksData);

        if (tabToLoad !== "compare" && tabToLoad !== "advisor") {
          await fetchPlaybookDetail(tabToLoad);
        }
        setErrorMsg(null);
      } catch (err) {
        setErrorMsg(
          err instanceof Error ? err.message : "Failed to load live multi-playbook telemetry.",
        );
      } finally {
        setLoading(false);
        setIsRefreshing(false);
      }
    },
    [fetchPlaybookDetail],
  );

  useEffect(() => {
    const paramTab = new URLSearchParams(window.location.search).get("tab")?.trim();
    const initialTab = paramTab || "compare";
    activeTabRef.current = initialTab;
    setActiveTab(initialTab);
    void loadDashboard(false, initialTab);

    const timer = window.setInterval(() => {
      void loadDashboard(true);
    }, POLL_INTERVAL_MS);
    return () => window.clearInterval(timer);
  }, [loadDashboard]);

  const handleSelectTab = (nextTab: string) => {
    activeTabRef.current = nextTab;
    setActiveTab(nextTab);
    const url = new URL(window.location.href);
    url.searchParams.set("tab", nextTab);
    window.history.replaceState(null, "", url.toString());

    if (nextTab !== "compare" && nextTab !== "advisor") {
      void fetchPlaybookDetail(nextTab).catch((err) => {
        setErrorMsg(err instanceof Error ? err.message : "Failed to load playbook tab.");
      });
    }
  };

  const handleRunPaperScan = async () => {
    setScanning(true);
    setErrorMsg(null);
    try {
      const res = await fetch("/api/paper-scan", { method: "POST" });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "PAPER scan failed");
      setPaperState(data.paperState);
      setPaperScan(data.paperScan);
      setMacro(data.macro);
      if (data.positioning) {
        setPositioning(data.positioning);
      }
      await loadDashboard(true);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "Scan error");
    } finally {
      setScanning(false);
    }
  };

  const handleRefreshPositioning = async () => {
    setRefreshingPos(true);
    setErrorMsg(null);
    try {
      const res = await fetch("/api/positioning", { method: "POST" });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Positioning refresh failed");
      setPositioning(data.positioning);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : "Positioning error");
    } finally {
      setRefreshingPos(false);
    }
  };

  if (loading) {
    return (
      <div className="space-y-6" aria-busy="true" aria-label="Loading live paper telemetry">
        <div className="flex flex-col justify-between gap-4 border-b border-[#dde1e7] pb-6 lg:flex-row lg:items-end">
          <div className="space-y-2">
            <div className="h-3 w-64 animate-pulse bg-[#dde1e7]" />
            <div className="h-9 w-80 animate-pulse bg-[#dde1e7]" />
          </div>
          <div className="flex gap-3">
            <div className="h-9 w-36 animate-pulse border border-[#dde1e7] bg-white" />
            <div className="h-9 w-40 animate-pulse bg-[#dde1e7]" />
          </div>
        </div>
        <div className="h-12 w-full animate-pulse border border-[#dde1e7] bg-white" />
        <div className="h-56 w-full animate-pulse border border-[#dde1e7] bg-white p-4">
          <div className="h-4 w-56 bg-[#f4f5f7]" />
          <div className="mt-4 space-y-3">
            <div className="h-8 w-full bg-[#f4f5f7]" />
            <div className="h-8 w-full bg-[#f4f5f7]" />
          </div>
        </div>
        <div className="h-[280px] w-full animate-pulse border border-[#dde1e7] bg-white" />
      </div>
    );
  }

  const playbooksList = compareData?.playbooks ?? [];
  const activeDetail =
    activeTab !== "compare" && activeTab !== "advisor" ? detailByKey[activeTab] ?? null : null;
  const activeSummary = playbooksList.find((p) => p.account_key === activeTab) ?? null;

  // Hydrate primary shared-pool view (Core H1) from SQLite detail when available, preserving overview fallback
  const primaryDetail = activeDetail?.summary.shared_advisor_pool ? activeDetail : null;
  const effectivePaperState: PaperStatePayload | null = primaryDetail
    ? {
        strategy_version: primaryDetail.state.strategy_version,
        mode: primaryDetail.state.mode,
        initial_equity_usdt: primaryDetail.state.initial_equity_usdt,
        equity_usdt: primaryDetail.state.equity_usdt,
        mtm_equity_usdt: primaryDetail.state.mtm_equity_usdt,
        peak_mtm_equity: primaryDetail.state.peak_mtm_equity,
        mtm_dd_pct: primaryDetail.state.mtm_dd_pct,
        h1_tier: primaryDetail.state.h1_tier ?? primaryDetail.summary.h1_tier ?? undefined,
        active_risk_pct: primaryDetail.state.active_risk_pct,
        open_positions: primaryDetail.state.open_positions,
        closed_count: primaryDetail.state.closed_count,
        closed_trades: primaryDetail.state.closed_trades,
        last_bar_ms_by_symbol: primaryDetail.state.last_bar_ms_by_symbol,
      }
    : paperState;

  const hasTelemetry = Boolean(
    effectivePaperState || paperScan || primaryDetail?.summary.status === "ACTIVE",
  );
  const activeProfile =
    effectivePaperState?.strategy_version ?? paperScan?.strategy_version ?? "v3.5-cta-core-h1";
  const isV35H1 = activeProfile === "v3.5-cta-core-h1";
  const isCore6Only = isV35H1 || activeProfile === "v3.2-cta-core";
  const activeWatchlist = isCore6Only ? WATCHLIST.filter((item) => item.tier === "CORE") : WATCHLIST;
  const equity = effectivePaperState?.equity_usdt ?? 10000;
  const mtmEquity = effectivePaperState?.mtm_equity_usdt ?? primaryDetail?.summary.mtm_equity_usdt ?? equity;
  const initEq = effectivePaperState?.initial_equity_usdt ?? 10000;
  const netReturnPct = ((mtmEquity - initEq) / initEq) * 100;
  const h1Tier =
    (effectivePaperState?.h1_tier ?? paperScan?.h1_tier ?? "NORMAL_5PCT") === "BRAKE_2_5PCT"
      ? "BRAKE_2_5PCT"
      : "NORMAL_5PCT";
  const isBrakeTier = h1Tier === "BRAKE_2_5PCT";
  const activeRiskPct =
    effectivePaperState?.active_risk_pct ??
    paperScan?.active_risk_pct ??
    (isV35H1 ? (isBrakeTier ? 2.5 : 5.0) : 1.0);
  const mtmDdPct = Math.max(
    0,
    effectivePaperState?.mtm_dd_pct ?? paperScan?.mtm_dd_pct ?? 0,
  );
  const peakMtmEquity =
    effectivePaperState?.peak_mtm_equity ?? paperScan?.peak_mtm_equity ?? mtmEquity;
  const rawMaxHeatPct =
    paperScan?.max_same_dir_heat_pct !== undefined
      ? paperScan.max_same_dir_heat_pct
      : isV35H1
        ? activeRiskPct * 2
        : activeProfile === "v3.2-cta-core"
          ? 3.5
          : null;
  const maxSameDirHeatPct = rawMaxHeatPct ?? activeRiskPct * 2;
  const dailyDdLimitPct =
    paperScan?.daily_dd_limit_pct ?? (isV35H1 ? Math.min(7.5, activeRiskPct * 3) : 3.0);
  const mtmDdToneClass =
    mtmDdPct >= 15
      ? "text-rose-700"
      : mtmDdPct >= 10
        ? "text-amber-700"
        : "text-[#0b0c0f]";

  const openList = Object.values(effectivePaperState?.open_positions ?? {});
  const openCta = openList.filter((p) => (p.sleeve ?? "CTA") === "CTA").length;
  const openWick = openList.filter((p) => p.sleeve === "WICK").length;
  const allocatedMargin = openList.reduce((acc, p) => acc + (p.margin_allocated_usdt ?? 0), 0);
  const closedTrades = effectivePaperState?.closed_trades ?? [];
  const closedCoreNetPnl = closedTrades.reduce((acc, t) => acc + Number(t.net_pnl ?? 0), 0);
  const openAdvisorPositions = advisor.data?.open_paper_positions ?? [];
  const advisorRealizedPnl = advisor.data?.status.advisor_realized_pnl_usdt ?? 0;
  const advisorUnrealizedPnl = openAdvisorPositions.reduce(
    (acc, p) => acc + (typeof p.unrealized_pnl_usdt === "number" ? p.unrealized_pnl_usdt : 0),
    0,
  );
  const advisorUsedMargin = openAdvisorPositions.reduce(
    (acc, p) => acc + (p.margin_allocated_usdt ?? 0),
    0,
  );
  const sharedPool = primaryDetail?.summary.shared_pool ?? null;
  const coreMtmEquity = sharedPool ? sharedPool.core_mtm_equity_usdt : mtmEquity;
  const advisorNetPnl = sharedPool
    ? sharedPool.advisor_net_pnl_usdt
    : advisorRealizedPnl + advisorUnrealizedPnl;
  const combinedMtmEquity = sharedPool
    ? sharedPool.combined_mtm_equity_usdt
    : coreMtmEquity + advisorNetPnl;
  const combinedFreeMargin = sharedPool
    ? sharedPool.combined_free_margin_usdt
    : Math.max(0, equity + advisorRealizedPnl - allocatedMargin - advisorUsedMargin);
  const totalOpenBookCount = openList.length + openAdvisorPositions.length;
  const wins = closedTrades.filter((t) => t.net_pnl > 0).length;
  const winRate = closedTrades.length > 0 ? ((wins / closedTrades.length) * 100).toFixed(1) : "—";
  const effectiveDiagnostics: Record<string, CoinDiagnostic> = {
    ...(paperScan?.diagnostics ?? {}),
    ...((primaryDetail?.latest_audit?.diagnostics as Record<string, CoinDiagnostic> | undefined) ?? {}),
  };

  return (
    <div className="space-y-6">
      {/* Header Row */}
      <div className="space-y-4 border-b border-[#dde1e7] pb-5">
        <div className="flex flex-col justify-between gap-4 lg:flex-row lg:items-end">
          <div>
            <div className="font-mono-tech text-[10px] tracking-[0.2em] text-[#5c6370] uppercase">
              // MULTI-PLAYBOOK PAPER ENGINE · 4H BAR-CLOSE · STRICT RO TELEMETRY
            </div>
            <h1 className="mt-1 text-3xl tracking-tight text-[#0b0c0f] sm:text-4xl">
              <span className="font-bold">BTCPERP.OS </span>
              <span className="font-light">Live Paper Desk</span>
            </h1>
          </div>

          <div className="flex flex-wrap items-center gap-3">
            <TechButton
              variant="bracket"
              onClick={() => void loadDashboard(true)}
              disabled={isRefreshing}
            >
              <RefreshCw className={`h-3.5 w-3.5 ${isRefreshing ? "animate-spin" : ""}`} />
              {isRefreshing ? "SYNCING..." : "SYNC OVERVIEW"}
            </TechButton>

            <TechButton
              variant="bracket"
              onClick={handleRefreshPositioning}
              disabled={refreshingPos}
            >
              <RefreshCw className={`h-3.5 w-3.5 ${refreshingPos ? "animate-spin" : ""}`} />
              {refreshingPos ? "SYNCING..." : "REFRESH $0 FEEDS"}
            </TechButton>

            <TechButton variant="solid" onClick={handleRunPaperScan} disabled={scanning}>
              <Play className="h-3.5 w-3.5" />
              {scanning ? "SCANNING PLAYBOOKS..." : "RUN 4H PAPER SCAN"}
            </TechButton>
          </div>
        </div>

        {/* Config-Driven Segmented Playbook Tab Bar */}
        <nav
          aria-label="Playbook Switcher Tabs"
          className="glass-panel font-mono-tech flex items-center gap-1.5 overflow-x-auto border border-[#dde1e7] p-1.5 whitespace-nowrap"
        >
          <button
            type="button"
            onClick={() => handleSelectTab("compare")}
            aria-current={activeTab === "compare" ? "page" : undefined}
            className={`inline-flex shrink-0 cursor-pointer items-center gap-2 px-3 py-2 text-[11px] font-semibold tracking-[0.08em] uppercase transition-colors ${
              activeTab === "compare"
                ? "bg-[#0b0c0f] text-white"
                : "border border-transparent bg-transparent text-[#5c6370] hover:border-[#dde1e7] hover:bg-white hover:text-[#0b0c0f]"
            }`}
          >
            <span>Compare All</span>
            <span
              className={`tabular-nums px-1.5 py-0.5 text-[10px] ${
                activeTab === "compare"
                  ? "bg-white/15 text-white"
                  : "border border-[#dde1e7] bg-[#f4f5f7] text-[#0b0c0f]"
              }`}
            >
              {playbooksList.length}
            </span>
          </button>

          {playbooksList.map((pb) => {
            const isSelected = activeTab === pb.account_key;
            const dotCls = DOT_COLOR[pb.color_token] ?? "bg-cyan-500";
            return (
              <button
                key={pb.account_key}
                type="button"
                onClick={() => handleSelectTab(pb.account_key)}
                aria-current={isSelected ? "page" : undefined}
                className={`inline-flex shrink-0 cursor-pointer items-center gap-2 px-3 py-2 text-[11px] font-semibold tracking-[0.06em] uppercase transition-colors ${
                  isSelected
                    ? "bg-[#0b0c0f] text-white"
                    : "border border-transparent bg-transparent text-[#5c6370] hover:border-[#dde1e7] hover:bg-white hover:text-[#0b0c0f]"
                }`}
              >
                <span className={`h-2 w-2 shrink-0 rounded-full ${dotCls}`} />
                <span>{pb.label}</span>
                <span
                  className={`tabular-nums px-1.5 py-0.5 text-[10px] font-bold ${
                    isSelected
                      ? "bg-white/15 text-white"
                      : pb.net_return_pct >= 0
                        ? "border border-emerald-200 bg-emerald-50 text-emerald-700"
                        : "border border-rose-200 bg-rose-50 text-rose-700"
                  }`}
                >
                  {pb.status === "AWAITING_SCAN"
                    ? "WAIT"
                    : `${pb.net_return_pct >= 0 ? "+" : ""}${pb.net_return_pct.toFixed(2)}%`}
                </span>
              </button>
            );
          })}

          <button
            type="button"
            onClick={() => handleSelectTab("advisor")}
            aria-current={activeTab === "advisor" ? "page" : undefined}
            className={`inline-flex shrink-0 cursor-pointer items-center gap-2 px-3 py-2 text-[11px] font-semibold tracking-[0.08em] uppercase transition-colors ${
              activeTab === "advisor"
                ? "bg-[#0b0c0f] text-white"
                : "border border-transparent bg-transparent text-[#5c6370] hover:border-[#dde1e7] hover:bg-white hover:text-[#0b0c0f]"
            }`}
          >
            <span>Advisor Desk</span>
            <span
              className={`tabular-nums px-1.5 py-0.5 text-[10px] ${
                activeTab === "advisor"
                  ? "bg-white/15 text-white"
                  : "border border-[#dde1e7] bg-[#f4f5f7] text-[#0b0c0f]"
              }`}
            >
              {openAdvisorPositions.length}
            </span>
          </button>

          <div className="ml-auto hidden shrink-0 items-center gap-1.5 pr-2 text-[10px] text-[#5c6370] lg:inline-flex">
            <span
              className={`h-1.5 w-1.5 rounded-full ${isRefreshing ? "animate-ping bg-cyan-500" : "bg-emerald-500"}`}
            />
            <span>15s POLL</span>
          </div>
        </nav>
      </div>

      {/* Non-Blocking Error Banner */}
      {errorMsg ? (
        <div className="font-mono-tech flex flex-wrap items-center justify-between gap-3 border border-rose-300 bg-rose-50 px-4 py-3 text-xs text-rose-700">
          <span>{errorMsg}</span>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => void loadDashboard(true)}
              className="cursor-pointer border border-rose-300 bg-white px-2.5 py-1 text-[10px] font-semibold text-rose-800 hover:bg-rose-100"
            >
              RETRY
            </button>
            <button
              type="button"
              aria-label="Dismiss error"
              onClick={() => setErrorMsg(null)}
              className="cursor-pointer p-1 text-rose-700 hover:text-rose-900"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
        </div>
      ) : null}

      {/* View Dispatch by Active Tab */}
      {activeTab === "compare" && compareData ? (
        <PlaybookCompareView
          data={compareData}
          onSelectPlaybook={(key) => handleSelectTab(key)}
        />
      ) : null}

      {activeTab === "advisor" ? (
        <AdvisorSectionContainer advisor={advisor} />
      ) : null}

      {activeTab !== "compare" &&
      activeTab !== "advisor" &&
      activeDetail &&
      !activeDetail.summary.shared_advisor_pool ? (
        <PlaybookDetailView detail={activeDetail} />
      ) : null}

      {activeTab !== "compare" &&
      activeTab !== "advisor" &&
      !activeDetail &&
      activeSummary &&
      !activeSummary.shared_advisor_pool ? (
        <TechBracketBox className="p-8 text-center">
          <div className="font-mono-tech text-xs text-[#5c6370]">
            Loading {activeSummary.label} telemetry...
          </div>
        </TechBracketBox>
      ) : null}

      {/* Primary Shared-Pool View (v3.5-cta-core-h1) */}
      {activeTab !== "compare" &&
      activeTab !== "advisor" &&
      (activeSummary?.shared_advisor_pool ?? activeTab === "v3.5-cta-core-h1") ? (
        <div className="space-y-8">
          {/* H1 Dynamic Sizing & MTM Drawdown Status Strip */}
          <div
            data-testid="h1-status-strip"
            className="font-mono-tech flex flex-wrap items-center justify-between gap-3 border border-[#dde1e7] bg-white px-4 py-2.5 text-[11px]"
          >
            <div className="flex flex-wrap items-center gap-3">
              <span className="inline-flex items-center gap-1.5 border border-[#dde1e7] bg-[#f4f5f7] px-2 py-0.5 text-[10px] font-semibold tracking-[0.12em] text-[#0b0c0f] uppercase">
                <span className="h-1.5 w-1.5 rounded-full bg-cyan-500" />
                PROFILE {activeProfile}
              </span>

              {!hasTelemetry ? (
                <StatusBadge status="IGNORED" label="AWAITING SCAN" />
              ) : isV35H1 ? (
                <StatusBadge
                  status={h1Tier}
                  label={
                    isBrakeTier
                      ? `BRAKE · ${activeRiskPct.toFixed(1)}% RISK`
                      : `NORMAL · ${activeRiskPct.toFixed(1)}% RISK`
                  }
                />
              ) : (
                <StatusBadge status="BASELINE" label={`FIXED · ${activeRiskPct.toFixed(1)}% RISK`} />
              )}

              <div className="flex flex-wrap items-center gap-1.5 text-[#5c6370]">
                <span className="tracking-[0.12em] uppercase">MTM DD</span>
                <strong
                  className={`tabular-nums font-bold ${hasTelemetry ? mtmDdToneClass : "text-[#5c6370]"}`}
                >
                  {hasTelemetry ? `${mtmDdPct.toFixed(2)}%` : "—"}
                </strong>
                {isV35H1 ? (
                  <span className="text-[10px] text-[#5c6370]">
                    (&gt;=15% BRAKE · &lt;10% RESET)
                  </span>
                ) : null}
              </div>
            </div>

            <div className="tabular-nums flex flex-wrap items-center gap-4 text-[10px] tracking-[0.12em] text-[#5c6370] uppercase">
              <span>
                PEAK MTM{" "}
                <strong className="text-[#0b0c0f]">
                  {hasTelemetry ? formatUsd(peakMtmEquity) : "—"}
                </strong>
              </span>
              <span>
                HEAT CAP{" "}
                <strong className="text-[#0b0c0f]">
                  {!hasTelemetry
                    ? "—"
                    : rawMaxHeatPct === null
                      ? "UNLIMITED"
                      : `${rawMaxHeatPct.toFixed(1)}%`}
                </strong>
              </span>
              <span>
                DAILY CB{" "}
                <strong className={hasTelemetry ? "text-rose-700" : "text-[#0b0c0f]"}>
                  {hasTelemetry ? `-${dailyDdLimitPct.toFixed(1)}%` : "—"}
                </strong>
              </span>
            </div>
          </div>

          {/* Active Trading Rules & Capital Policy */}
          <TechBracketBox className="p-4">
            <div className="mb-3 flex flex-wrap items-center justify-between gap-2 border-b border-[#dde1e7] pb-2">
              <div className="font-mono-tech text-[10px] font-semibold tracking-[0.18em] text-[#0b0c0f] uppercase">
                // ACTIVE RULESET · {activeProfile}
              </div>
              <span className="font-mono-tech text-[10px] text-[#5c6370]">
                {isV35H1
                  ? "CORE-6 CTA BREAKOUT · CAUSAL H1 DYNAMIC SIZING · SHARED ADVISOR POOL"
                  : "SLEEVE A (BREAKOUT CTA) + SLEEVE B (LIQUIDATION WICK) · LOCKED FOR PAPER SOAK"}
              </span>
            </div>
            <div className="font-mono-tech grid grid-cols-1 gap-3 text-[11px] sm:grid-cols-2 lg:grid-cols-4">
              <div className="border border-[#dde1e7] bg-white p-3">
                <div className="text-[10px] font-semibold tracking-[0.14em] text-cyan-700 uppercase">
                  1. SLEEVE A · 4H BREAKOUT CTA
                </div>
                <ul className="mt-1.5 space-y-1 text-[#0b0c0f]">
                  <li>• Donchian-24 + EMA50/150 + Vol &gt;= 1.05x</li>
                  <li>• Outside 7d VAH/VAL + 4H Spot CVD</li>
                  <li>• StochRSI Guard (skip pinned &gt;=95 / &lt;=5)</li>
                </ul>
              </div>
              <div className="border border-[#dde1e7] bg-white p-3">
                <div className="text-[10px] font-semibold tracking-[0.14em] text-violet-700 uppercase">
                  {isV35H1 ? "2. H1 DYNAMIC SIZING" : "2. SLEEVE B · 4H LIQ WICK"}
                </div>
                {isV35H1 ? (
                  <ul className="mt-1.5 space-y-1 text-[#0b0c0f]">
                    <li>• 5.0% risk normal (&lt;15% MTM DD)</li>
                    <li>• 2.5% brake (&gt;=15% MTM DD)</li>
                    <li>• Resets to 5.0% only at &lt;10% MTM DD</li>
                  </ul>
                ) : (
                  <ul className="mt-1.5 space-y-1 text-[#0b0c0f]">
                    <li>• Trend EMA50/150 + &gt;=50% Rejection Wick</li>
                    <li>• StochRSI Flush (&lt;=25 Long / &gt;=75 Short)</li>
                    <li>• Spot CVD Absorption · 0.5% risk · 2 slots</li>
                  </ul>
                )}
              </div>
              <div className="border border-[#dde1e7] bg-white p-3">
                <div className="text-[10px] font-semibold tracking-[0.14em] text-[#0b0c0f] uppercase">
                  3. PYRAMID, TRAIL &amp; CAPS
                </div>
                <ul className="mt-1.5 space-y-1 text-[#0b0c0f]">
                  <li>• Core-6 CTA · 50/30/20 Pyramid</li>
                  <li>• 2x heat cap ({maxSameDirHeatPct.toFixed(1)}% same-dir)</li>
                  <li>• 3.0x ATR Chandelier trail</li>
                </ul>
              </div>
              <div className="border border-[#dde1e7] bg-white p-3">
                <div className="text-[10px] font-semibold tracking-[0.14em] text-rose-700 uppercase">
                  4. LEVERAGE &amp; KILL-SWITCH
                </div>
                <ul className="mt-1.5 space-y-1 text-[#0b0c0f]">
                  <li>• Isolated 5x–20x (liq always &gt; SL)</li>
                  <li>• -{dailyDdLimitPct.toFixed(1)}% Daily DD or 3 losses → LOCK</li>
                  <li>• FOMC/CPI/NFP/BoJ HALT · Crowd 0.5x</li>
                </ul>
              </div>
            </div>
          </TechBracketBox>

          {/* Macro Blackout & Google Sheets Outbox */}
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-3">
            <TechBracketBox className="flex flex-col justify-between gap-3 p-4 sm:flex-row sm:items-center lg:col-span-2">
              <div className="flex items-start gap-3">
                {macro?.regime === "HALT" ? (
                  <ShieldAlert className="mt-0.5 h-5 w-5 shrink-0 text-rose-600" />
                ) : (
                  <ShieldCheck className="mt-0.5 h-5 w-5 shrink-0 text-emerald-600" />
                )}
                <div>
                  <div className="font-mono-tech text-[10px] tracking-[0.16em] text-[#5c6370] uppercase">
                    // MACRO CALENDAR BLACKOUT (FOMC · CPI · NFP · PCE · BOJ)
                  </div>
                  <div className="text-sm font-semibold text-[#0b0c0f]">
                    {macro?.rationale ?? "Macro regime active."}
                  </div>
                  {macro?.next_event ? (
                    <div className="font-mono-tech mt-1 text-[11px] text-[#5c6370]">
                      NEXT TIER-1: {macro.next_event.name} ({macro.next_event.region}) in{" "}
                      <span className="font-semibold text-[#0b0c0f]">
                        {macro.next_event.hours_until}h
                      </span>
                    </div>
                  ) : null}
                </div>
              </div>
              <StatusBadge
                status={macro?.regime === "ALLOW" ? "PASS" : "HOLD"}
                label={`${macro?.regime ?? "ALLOW"} · ${macro?.size_multiplier ?? 1}x`}
              />
            </TechBracketBox>

            <TechBracketBox className="flex items-center justify-between p-4">
              <div className="flex items-start gap-3">
                <Database className="mt-0.5 h-5 w-5 shrink-0 text-cyan-600" />
                <div>
                  <div className="font-mono-tech text-[10px] tracking-[0.16em] text-[#5c6370] uppercase">
                    // GOOGLE SHEETS OUTBOX
                  </div>
                  <div className="text-sm font-semibold text-[#0b0c0f]">
                    {paperScan?.sheets_outbox?.pending ?? 0} Queued ·{" "}
                    {paperScan?.sheets_outbox?.synced ?? 0} Synced
                  </div>
                  <div className="font-mono-tech mt-0.5 text-[10px] text-[#5c6370]">
                    {paperScan?.sheets_outbox?.configured
                      ? paperScan?.sheets_outbox?.auth_mode === "webhook"
                        ? "Webhook Active (Apps Script)"
                        : "Service Account Active"
                      : "Local SQLite Queue (Ready)"}
                  </div>
                </div>
              </div>
              <StatusBadge
                status={paperScan?.sheets_outbox?.configured ? "PASS" : "BASELINE"}
                label={paperScan?.sheets_outbox?.configured ? "LIVE" : "READY"}
              />
            </TechBracketBox>
          </div>

          {/* 4 Live PAPER KPI Cards */}
          <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
            <TechStatCard
              label="MTM EQUITY · FREE MARGIN"
              value={formatUsd(combinedMtmEquity)}
              hint={`Core ${formatUsd(coreMtmEquity)} · Advisor ${formatSignedUsd(advisorNetPnl)} · Free ${formatUsd(combinedFreeMargin)}`}
              accent="cyan"
            />
            <TechStatCard
              label="ISOLATED LEVERAGE POLICY"
              value="5x – 20x"
              hint="Auto-sized by SL% (liq always beyond SL)"
              accent="violet"
            />
            <TechStatCard
              label="OPEN POSITIONS · SHARED POOL"
              value={`${openList.length} / ${isCore6Only ? 4 : 6}`}
              hint={
                isCore6Only
                  ? `CTA ${openCta}/4 · Advisor ${openAdvisorPositions.length}`
                  : `CTA ${openCta}/4 · WICK ${openWick}/2 · Advisor ${openAdvisorPositions.length}`
              }
            />
            <TechStatCard
              label="CLOSED TRADES · KILL-SWITCH"
              value={`${closedTrades.length} · ${(primaryDetail?.summary.cb_locked ?? paperScan?.circuit_breaker_locked) ? "LOCKED" : "CLEAR"}`}
              hint={
                closedTrades.length > 0
                  ? `Win ${winRate}% · Net ${netReturnPct >= 0 ? "+" : ""}${netReturnPct.toFixed(2)}%`
                  : `-${dailyDdLimitPct.toFixed(1)}% Daily DD / 3-Loss Cap`
              }
            />
          </div>

          {/* Live Open Positions + Upcoming Macro Events */}
          <div id="active-paper-positions" className="grid grid-cols-1 gap-6 lg:grid-cols-3">
            <TechBracketBox className="p-5 lg:col-span-2">
              <div className="mb-3 flex items-center justify-between">
                <div>
                  <div className="font-mono-tech text-[10px] tracking-[0.18em] text-[#5c6370] uppercase">
                    // ACTIVE PAPER POSITIONS (3-LEG PYRAMID 50/30/20 · SHARED ADVISOR POOL)
                  </div>
                  <h3 className="text-base font-bold text-[#0b0c0f]">
                    Open Book ({totalOpenBookCount})
                  </h3>
                </div>
                <Activity className="h-4 w-4 text-cyan-600" />
              </div>

              {totalOpenBookCount === 0 ? (
                <div className="font-mono-tech border border-dashed border-[#dde1e7] bg-white/60 px-4 py-10 text-center text-xs text-[#5c6370]">
                  {isCore6Only
                    ? "// NO OPEN PAPER POSITIONS — WATCHING CORE-6 4H BREAKOUT CTA"
                    : "// NO OPEN PAPER POSITIONS — WATCHING SLEEVE A (4H BREAKOUT) & SLEEVE B (4H LIQ WICK + STOCHRSI)"}
                </div>
              ) : (
                <div className="space-y-3">
                  {openList.map((pos) => {
                    const liveDiag = effectiveDiagnostics[pos.symbol];
                    const upnl =
                      typeof pos.unrealized_pnl_usdt === "number"
                        ? pos.unrealized_pnl_usdt
                        : liveDiag?.unrealized_pnl_usdt;
                    const markPrice = pos.live_price ?? liveDiag?.live_price;
                    const upnlPct =
                      typeof upnl === "number" &&
                      Number.isFinite(upnl) &&
                      pos.margin_allocated_usdt > 0
                        ? (upnl / pos.margin_allocated_usdt) * 100
                        : null;
                    const sleeve = pos.sleeve ?? "CTA";
                    return (
                      <div
                        key={`${pos.symbol}-${sleeve}`}
                        className="font-mono-tech flex flex-wrap items-center justify-between gap-3 border border-[#dde1e7] bg-white p-3.5 text-xs"
                      >
                        <div className="flex flex-wrap items-center gap-2.5">
                          <span className="text-sm font-bold text-[#0b0c0f]">{pos.symbol}</span>
                          <span
                            className={`border px-1.5 py-0.5 text-[10px] font-semibold ${
                              sleeve === "WICK"
                                ? "border-violet-300 bg-violet-50 text-violet-800"
                                : "border-cyan-300 bg-cyan-50 text-cyan-800"
                            }`}
                          >
                            {sleeve}
                          </span>
                          <StatusBadge status={pos.direction} />
                          <span className="border border-cyan-300 bg-cyan-50 px-1.5 py-0.5 text-[10px] font-semibold text-cyan-800">
                            {pos.leverage}x ISO
                          </span>
                          <span className="border border-[#dde1e7] bg-[#f4f5f7] px-1.5 py-0.5 text-[10px] text-[#5c6370]">
                            {pos.tier} · {sleeve === "WICK" ? "FULL" : `LEG ${pos.legs_filled}/3`}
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
                          {markPrice ? (
                            <span>
                              MARK{" "}
                              <strong className="tabular-nums text-[#0b0c0f]">
                                {markPrice.toFixed(4)}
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
                  {openAdvisorPositions.map((advPos) => {
                    const scanDiag = effectiveDiagnostics[advPos.symbol];
                    const scanPrice = scanDiag ? (scanDiag.live_price ?? scanDiag.close) : undefined;
                    return (
                      <AdvisorPaperPositionRow
                        key={advPos.position_id}
                        pos={advPos}
                        fallbackMarkPrice={scanPrice}
                        isBusy={advisor.busyPositionId === advPos.position_id}
                        onAddLeg={(pid, expectedLeg) => {
                          void advisor.addLeg(pid, expectedLeg).then(() => {
                            if (activeTab !== "compare" && activeTab !== "advisor") {
                              void fetchPlaybookDetail(activeTab).catch(() => undefined);
                            }
                          });
                        }}
                        onClose={(pid) => {
                          void advisor.closePosition(pid).then(() => {
                            if (activeTab !== "compare" && activeTab !== "advisor") {
                              void fetchPlaybookDetail(activeTab).catch(() => undefined);
                            }
                          });
                        }}
                      />
                    );
                  })}
                </div>
              )}
            </TechBracketBox>

            <TechBracketBox className="p-5">
              <div className="mb-3 flex items-center justify-between">
                <div>
                  <div className="font-mono-tech text-[10px] tracking-[0.18em] text-[#5c6370] uppercase">
                    // UPCOMING TIER-1 BLACKOUTS
                  </div>
                  <h3 className="text-base font-bold text-[#0b0c0f]">FOMC · CPI · NFP · BoJ</h3>
                </div>
                <CalendarClock className="h-4 w-4 text-violet-600" />
              </div>
              <div className="space-y-2">
                {(macro?.upcoming_events ?? []).map((ev) => (
                  <div
                    key={`${ev.name}-${ev.timestamp_utc}`}
                    className="font-mono-tech border border-[#dde1e7] bg-white px-3 py-2 text-[11px]"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-semibold text-[#0b0c0f]">{ev.name}</span>
                      <span className="border border-violet-200 bg-violet-50 px-1.5 py-0.5 text-[9px] text-violet-800">
                        {ev.region}
                      </span>
                    </div>
                    <div className="mt-0.5 text-[10px] text-[#5c6370]">
                      {ev.timestamp_utc.replace("T", " ").replace("Z", " UTC")} · in {ev.hours_until}h
                    </div>
                  </div>
                ))}
              </div>
            </TechBracketBox>
          </div>

          {/* Priority Live Watchlist */}
          <section className="space-y-3">
            <div className="flex flex-wrap items-end justify-between gap-2 border-b border-[#dde1e7] pb-2">
              <div>
                <div className="font-mono-tech text-[10px] tracking-[0.18em] text-[#5c6370] uppercase">
                  {isCore6Only
                    ? "// PRIORITY WATCHLIST (BTC → ETH TOP PRIORITY · CORE-6 1x)"
                    : "// PRIORITY WATCHLIST (BTC → ETH TOP PRIORITY · CORE 1x / SATELLITE 0.5x)"}
                </div>
                <h2 className="text-lg font-bold tracking-tight text-[#0b0c0f]">
                  {isCore6Only ? "Live Core-6 Scanner Status" : "Live 8-Coin Scanner Status"}
                </h2>
              </div>
              <span className="font-mono-tech text-[11px] text-[#5c6370]">
                {paperScan?.scanned_at_utc
                  ? `SCANNED ${paperScan.scanned_at_utc.slice(0, 19).replace("T", " ")} UTC`
                  : primaryDetail?.summary.last_scanned_at_utc
                    ? `SCANNED ${primaryDetail.summary.last_scanned_at_utc.slice(0, 19).replace("T", " ")} UTC`
                    : "NOT SCANNED YET"}
              </span>
            </div>

            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
              {activeWatchlist.map((item) => {
                const openPos =
                  effectivePaperState?.open_positions?.[item.symbol] ??
                  effectivePaperState?.open_positions?.[`${item.symbol}:WICK`];
                const diag = effectiveDiagnostics[item.symbol];
                const lastBar =
                  diag?.bar_close_ms ?? effectivePaperState?.last_bar_ms_by_symbol?.[item.symbol];
                const displayPrice = diag ? (diag.live_price ?? diag.close) : null;
                const chg24h = diag?.change_24h_pct;
                const stochK = diag?.stoch_rsi_k;
                const liveToBreakout = diag
                  ? diag.macro_bias === "BULL"
                    ? (diag.live_dist_to_high_pct ?? diag.dist_to_high_pct) <= 0
                      ? `ABOVE 4d Hi (+${Math.abs(diag.live_dist_to_high_pct ?? 0).toFixed(2)}%)`
                      : `+${(diag.live_dist_to_high_pct ?? diag.dist_to_high_pct).toFixed(2)}% to 4d Hi`
                    : (diag.live_dist_to_low_pct ?? diag.dist_to_low_pct) <= 0
                      ? `BELOW 4d Lo (-${Math.abs(diag.live_dist_to_low_pct ?? 0).toFixed(2)}%)`
                      : `-${(diag.live_dist_to_low_pct ?? diag.dist_to_low_pct).toFixed(2)}% to 4d Lo`
                  : null;
                return (
                  <TechBracketBox key={item.symbol} className="p-4">
                    <div className="flex items-center justify-between gap-1">
                      <span className="font-mono-tech text-xs font-bold text-[#0b0c0f]">
                        {item.symbol}
                      </span>
                      <div className="flex items-center gap-1.5">
                        {typeof chg24h === "number" ? (
                          <span
                            className={`font-mono-tech text-[10px] font-semibold ${
                              chg24h >= 0 ? "text-emerald-700" : "text-rose-700"
                            }`}
                          >
                            {chg24h >= 0 ? "+" : ""}
                            {chg24h.toFixed(2)}%
                          </span>
                        ) : null}
                        <span
                          className={`font-mono-tech border px-1.5 py-0.5 text-[9px] uppercase ${
                            item.tier === "SATELLITE"
                              ? "border-violet-200 bg-violet-50 text-violet-800"
                              : "border-[#dde1e7] bg-[#f4f5f7] text-[#5c6370]"
                          }`}
                        >
                          {item.tier === "SATELLITE" ? "SAT 0.5x" : `${item.priority} · 1x`}
                        </span>
                      </div>
                    </div>

                    <div className="mt-2 flex items-baseline justify-between gap-2">
                      <span className="font-mono-tech text-base font-bold text-[#0b0c0f]">
                        {displayPrice !== null
                          ? `$${displayPrice.toLocaleString("en-US", { maximumFractionDigits: 6 })}`
                          : "—"}
                      </span>
                      <StatusBadge
                        status={openPos ? openPos.direction : diag?.macro_bias === "BULL" ? "LONG" : "SHORT"}
                        label={
                          openPos
                            ? `${openPos.sleeve ?? "CTA"} ${openPos.direction}`
                            : `${diag?.macro_bias ?? "—"} · FLAT`
                        }
                      />
                    </div>

                    {diag ? (
                      <div className="font-mono-tech mt-2.5 space-y-1 border-t border-[#dde1e7] pt-2 text-[10px] text-[#5c6370]">
                        <div className="flex justify-between">
                          <span>LIVE TO 4d</span>
                          <span
                            className={`font-semibold ${
                              diag.live_breaking ? "text-cyan-700" : "text-[#0b0c0f]"
                            }`}
                          >
                            {liveToBreakout}
                          </span>
                        </div>
                        <div className="flex justify-between">
                          <span>STOCH RSI / WICK</span>
                          <span
                            className={
                              diag.stoch_pinned
                                ? "font-semibold text-amber-700"
                                : typeof stochK === "number" && (stochK <= 25 || stochK >= 75)
                                  ? "font-semibold text-violet-700"
                                  : "text-[#0b0c0f]"
                            }
                          >
                            {typeof stochK === "number" ? `${stochK.toFixed(0)}` : "—"} ·{" "}
                            {diag.wick_status?.startsWith("FLUSH") ||
                            diag.wick_status?.startsWith("SPIKE")
                              ? "ARMED"
                              : "WAIT"}
                          </span>
                        </div>
                        <div className="flex justify-between">
                          <span>4H VOL / VP</span>
                          <span className="text-[#0b0c0f]">
                            {diag.vol_ratio.toFixed(2)}x · {diag.live_va_position ?? diag.va_position}
                          </span>
                        </div>
                        <div className="flex justify-between">
                          <span>4H SPOT CVD</span>
                          <span className={diag.spot_cvd >= 0 ? "text-emerald-700" : "text-rose-700"}>
                            {diag.spot_cvd >= 0 ? "+" : ""}
                            {diag.spot_cvd.toFixed(2)}
                          </span>
                        </div>
                        <div
                          className={`truncate border px-2 py-1 text-[10px] ${
                            diag.live_breaking
                              ? "border-cyan-300 bg-cyan-50 text-cyan-900"
                              : "border-[#dde1e7] bg-white text-[#0b0c0f]"
                          }`}
                          title={`${diag.live_status ?? ""} | CTA Gate: ${diag.blocking_reason} | Wick: ${diag.wick_status ?? ""}`}
                        >
                          {diag.live_status ?? diag.blocking_reason}
                        </div>
                      </div>
                    ) : null}

                    <div className="font-mono-tech mt-2 flex items-center justify-between text-[10px] text-[#5c6370]">
                      <span>{lastBar ? `4H CLOSE: ${formatUtcShort(lastBar)}` : "NOT SCANNED"}</span>
                      {diag ? (
                        <span>
                          ${diag.close.toLocaleString("en-US", { maximumFractionDigits: 5 })}
                        </span>
                      ) : null}
                    </div>
                  </TechBracketBox>
                );
              })}
            </div>
          </section>

          {/* Live $0 Multi-Exchange Positioning Strip */}
          <section className="space-y-3">
            <div className="flex items-end justify-between border-b border-[#dde1e7] pb-2">
              <div>
                <div className="font-mono-tech text-[10px] tracking-[0.18em] text-[#5c6370] uppercase">
                  // $0 MINI-COINGLASS AGGREGATOR
                </div>
                <h2 className="text-lg font-bold tracking-tight text-[#0b0c0f]">
                  Live Cross-Exchange BTC Positioning
                </h2>
              </div>
              <span className="font-mono-tech text-[11px] text-[#5c6370]">
                {positioning ? `SYNCED ${positioning.updated_at_utc.slice(11, 19)} UTC` : "NOT SYNCED"}
              </span>
            </div>

            <div className="grid grid-cols-2 gap-4 lg:grid-cols-4">
              <TechBracketBox className="p-4">
                <div className="font-mono-tech text-[10px] tracking-[0.14em] text-[#5c6370] uppercase">
                  AGG OPEN INTEREST
                </div>
                <div className="mt-1.5 text-xl font-bold">
                  {positioning ? `${positioning.total_open_interest_btc.toLocaleString()} BTC` : "—"}
                </div>
                <div className="font-mono-tech mt-0.5 text-[11px] text-[#5c6370]">
                  {positioning ? formatBillions(positioning.total_open_interest_usd) : "Binance+Bybit+OKX"}
                </div>
              </TechBracketBox>
              <TechBracketBox className="p-4">
                <div className="font-mono-tech text-[10px] tracking-[0.14em] text-[#5c6370] uppercase">
                  OI-WEIGHTED FUNDING (8H)
                </div>
                <div className="mt-1.5 text-xl font-bold">
                  {positioning ? `${(positioning.oi_weighted_funding_8h * 100).toFixed(4)}%` : "—"}
                </div>
                <div className="font-mono-tech mt-0.5 text-[11px] text-[#5c6370]">
                  Crowding regime 0.5x throttle
                </div>
              </TechBracketBox>
              <TechBracketBox className="p-4">
                <div className="font-mono-tech text-[10px] tracking-[0.14em] text-[#5c6370] uppercase">
                  PERP–SPOT BASIS
                </div>
                <div className="mt-1.5 text-xl font-bold">
                  {positioning ? `${positioning.perp_spot_basis_bps.toFixed(2)} bps` : "—"}
                </div>
                <div className="font-mono-tech mt-0.5 text-[11px] text-[#5c6370]">
                  Mark vs Spot Index
                </div>
              </TechBracketBox>
              <TechBracketBox className="p-4">
                <div className="font-mono-tech text-[10px] tracking-[0.14em] text-[#5c6370] uppercase">
                  COINBASE SPOT PREMIUM
                </div>
                <div className="mt-1.5 text-xl font-bold">
                  {positioning ? `${positioning.coinbase_premium_bps.toFixed(2)} bps` : "—"}
                </div>
                <div className="font-mono-tech mt-0.5 flex flex-wrap gap-1.5 text-[10px] text-[#5c6370]">
                  {positioning
                    ? Object.entries(positioning.exchanges).map(([k, v]) => (
                        <span
                          key={k}
                          className={v.status === "ok" ? "text-emerald-700" : "text-amber-700"}
                        >
                          {k}:{v.status}
                        </span>
                      ))
                    : null}
                </div>
              </TechBracketBox>
            </div>
          </section>

          {/* Live Closed PAPER Trades + Closed Advisor Paper Trades */}
          <div className="grid grid-cols-1 gap-6 xl:grid-cols-2">
            <section className="min-w-0 space-y-3">
              <div className="flex flex-wrap items-end justify-between gap-2 border-b border-[#dde1e7] pb-2">
                <div>
                  <div className="font-mono-tech text-[10px] tracking-[0.18em] text-[#5c6370] uppercase">
                    // LIVE PAPER EXECUTION LEDGER (NO BACKTEST DATA)
                  </div>
                  <h2 className="text-lg font-bold tracking-tight text-[#0b0c0f]">
                    Closed Paper Trades ({closedTrades.length})
                  </h2>
                </div>
                {closedTrades.length > 0 ? (
                  <span
                    className={`font-mono-tech tabular-nums border px-2 py-0.5 text-[10px] font-medium ${
                      closedCoreNetPnl > -0.005
                        ? "border-emerald-300 bg-emerald-50 text-[#059669]"
                        : "border-rose-300 bg-rose-50 text-[#e11d48]"
                    }`}
                  >
                    NET {formatSignedUsd(closedCoreNetPnl)}
                  </span>
                ) : (
                  <span className="font-mono-tech tabular-nums border border-[#dde1e7] bg-[#f4f5f7] px-2 py-0.5 text-[10px] font-medium text-[#5c6370]">
                    —
                  </span>
                )}
              </div>

              <TechBracketBox className="overflow-hidden">
                <div className="w-full overflow-x-auto">
                  <table className="w-full border-collapse text-left text-[10.5px]">
                    <thead className="font-mono-tech border-b border-[#dde1e7] bg-[#f4f5f7] text-[9.5px] tracking-[0.05em] text-[#5c6370] uppercase">
                      <tr>
                        <th className="px-1.5 py-2.5">Symbol</th>
                        <th className="px-1.5 py-2.5">Opened</th>
                        <th className="px-1.5 py-2.5">Dir</th>
                        <th className="px-1.5 py-2.5">Lev</th>
                        <th className="px-1.5 py-2.5">Entry → Exit</th>
                        <th className="px-1.5 py-2.5">Fees / Fund</th>
                        <th className="px-1.5 py-2.5">Net PnL / R</th>
                        <th className="px-1.5 py-2.5">Equity</th>
                      </tr>
                    </thead>
                    <tbody className="font-mono-tech divide-y divide-[#dde1e7]">
                      {closedTrades.length === 0 ? (
                        <tr>
                          <td colSpan={8} className="px-4 py-10 text-center text-xs text-[#5c6370]">
                            No closed PAPER trades yet.
                          </td>
                        </tr>
                      ) : (
                        [...closedTrades].reverse().map((t) => (
                          <tr key={t.trade_id} className="hover:bg-white">
                            <td className="px-1.5 py-2 font-bold text-[#0b0c0f]">
                              {t.symbol.replace(/USDT$/, "")}{" "}
                              <span className="text-[10px] font-normal text-[#5c6370]">
                                [{t.sleeve ?? "CTA"}]
                              </span>
                            </td>
                            <td className="tabular-nums whitespace-nowrap px-1.5 py-2 text-[#5c6370]">
                              {formatUtcShort(t.opened_at_ms).replace(" UTC", "")}
                            </td>
                            <td className="px-1.5 py-2">
                              <StatusBadge status={t.direction} />
                            </td>
                            <td className="tabular-nums px-1.5 py-2 font-semibold text-cyan-800">
                              {t.leverage ?? 5}x
                            </td>
                            <td className="tabular-nums whitespace-nowrap px-1.5 py-2">
                              {t.entry.toFixed(2)} → {t.exit.toFixed(2)}
                            </td>
                            <td className="tabular-nums whitespace-nowrap px-1.5 py-2 text-[#5c6370]">
                              -{formatUsd(t.fees)}/{t.funding >= 0 ? "+" : ""}
                              {formatUsd(t.funding)}
                            </td>
                            <td
                              className={`tabular-nums whitespace-nowrap px-1.5 py-2 font-semibold ${
                                t.net_pnl >= 0 ? "text-emerald-700" : "text-rose-700"
                              }`}
                            >
                              {formatUsd(t.net_pnl)} ({t.net_r >= 0 ? "+" : ""}
                              {t.net_r}R)
                            </td>
                            <td className="tabular-nums whitespace-nowrap px-1.5 py-2">
                              {formatUsd(t.equity_after)}
                            </td>
                          </tr>
                        ))
                      )}
                    </tbody>
                  </table>
                </div>
              </TechBracketBox>
            </section>

            <ClosedAdvisorTradesPanel
              positions={advisor.data?.closed_paper_positions ?? []}
              totalRealizedPnl={advisor.data?.status.advisor_realized_pnl_usdt ?? 0}
              totalClosedCount={advisor.data?.status.closed_paper_count ?? 0}
            />
          </div>
        </div>
      ) : null}

      <div className="font-mono-tech flex items-center justify-between border-t border-[#dde1e7] pt-4 text-[11px] text-[#5c6370]">
        <span>
          BTCPERP.OS // MULTI-PLAYBOOK PAPER DESK · {activeTab.toUpperCase()}
        </span>
        <span>LOCALHOST · STRICT RO VIEW</span>
      </div>
    </div>
  );
}
