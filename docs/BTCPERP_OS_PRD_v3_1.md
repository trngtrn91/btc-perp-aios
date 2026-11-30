# PRD & Quantitative Specification: BTCPERP.OS — `cta-wick-4h-v3.1`

> **Document Version:** `v3.1` (Updated 2026-11-30)  
> **Runtime Status:** `PAPER` Soak Active (Frozen Ruleset — Trial #6)  
> **Venue & Instruments:** Binance USDⓈ-M Perpetual Futures (`8`-Coin Tiered Universe) + Spot CVD Confirmation  
> **Repository Root:** `btc-perp-aios` · **Canonical Repo Spec:** `docs/specs/btc-trading-aios.md`

---

## 1. Objective & Core Design Philosophy

Build an autonomous, 100% deterministic multi-asset crypto perpetual futures trading system (**BTCPERP.OS**) that compounds capital across both **4H volatility breakouts** and **4H trend-aligned liquidation-wick pullbacks**, survivable net of realistic taker fees, slippage, and 8-hour funding payments, with zero human discretion in the hot path.

> [!IMPORTANT]
> **Hard Architectural Guardrails**
> 1. **100% Deterministic Python Hot Path:** Zero LLMs in signal generation, sizing, or order execution. Every rule is strictly causal (bar-close confirmed, zero lookahead) and reproducible across 365-day walk-forward backtests.
> 2. **Strict Separation of State & Reporting:** Local **SQLite (`state.sqlite`)** + atomic JSON state own execution truth and kill-switches; **Google Sheets** (via idempotent Apps Script webhook outbox) and the **Next.js Live Paper Desk** are non-blocking human audit views.
> 3. **Evidence-Only Promotion:** No indicator, pattern, or sleeve enters the engine unless it improves Out-of-Sample (`180d`) Profit Factor / Calmar net of `0.10%` round-trip taker fees + `1.5 bps`/side slippage.

---

## 2. System Architecture

```mermaid
flowchart LR
    subgraph Feeds["Public Market Feeds ($0/mo)"]
        BN["Binance Perp + Spot 4H Klines & 24h Tickers"]
        MX["Bybit + OKX + Coinbase Positioning"]
        CAL["Tier-1 Macro Calendar JSON"]
    end

    subgraph Engine["Deterministic Python Engine (btc-perp-aios/engine)"]
        FEAT["Causal Features (EMA50/150, Donchian24, 7d VP, Spot CVD, StochRSI, ATR14)"]
        SA["Sleeve A: CTA Breakout + 50/30/20 Pyramid"]
        SB["Sleeve B: Liquidation Wick + StochRSI Flush"]
        RISK["Smart 5x-20x Isolated Lev + SQLite Kill-Switch"]
    end

    subgraph Storage["Persistence & Audit"]
        DB["SQLite (state.sqlite + sheets_outbox)"]
        PS["paper_state.json & paper_scan_latest.json"]
        GS["Google Sheets Live Journal (Webhook)"]
        WEB["Next.js 15 Live Paper Desk (:3001)"]
    end

    BN --> FEAT
    MX --> PS
    CAL --> RISK
    FEAT --> SA
    FEAT --> SB
    SA --> RISK
    SB --> RISK
    RISK --> DB
    RISK --> PS
    DB --> GS
    PS --> WEB
```

---

## 3. Tradable Universe & Portfolio Slot Hierarchy

All signals are evaluated at **confirmed `4H` UTC candle closes** (`00:00, 04:00, 08:00, 12:00, 16:00, 20:00 UTC`) in strict priority order so high-liquidity majors are never starved by lower-tier alts:

| Tier | Symbols | Sleeve A (`CTA`) Base Risk | Sleeve A Slot & Weekly Cap | Sleeve B (`WICK`) Base Risk | Sleeve B Slot Cap |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Tier-0 Priority Majors** | `BTCUSDT`, `ETHUSDT` | `1.00%` equity | Shares 3 Core slots (can burst to `4`th slot); **Unlimited trades/week** | `0.50%` equity | Shares **2 independent `WICK` slots** across universe |
| **Tier-1 Core Alts** | `SOLUSDT`, `BNBUSDT`, `XRPUSDT`, `LINKUSDT` | `1.00%` equity | Max `3` concurrent Core slots; **Max `5` Core entries/week** | `0.50%` equity | Shares **2 independent `WICK` slots** |
| **Tier-2 Satellites** | `ZECUSDT`, `1000PEPEUSDT` *(Spot: `PEPEUSDT`)* | `0.50%` equity | Dedicated **`+1` Satellite slot** (never blocks Core) | `0.25%` equity | Shares **2 independent `WICK` slots** |

> [!NOTE]
> **Why Sleeve B Uses Independent Slots (`max 2`):** Portfolio A/B testing showed that sharing the 3 Core slots caused `0.5%`-risk wick trades to block `1.0%`-risk `CTA` breakouts, cutting 365d return from `+31.16%` to `+23.00%`. Isolating Sleeve B into its own 2-slot pool (`sym:WICK`) preserved 100% of Sleeve A breakouts and raised 365d net return to **`+41.44%`**.

---

## 4. Exact Strategy Specification (`cta-wick-4h-v3.1`)

Every feature at bar index $t$ is computed strictly on closed bars $[0 \dots t]$ (verified by mutation invariance tests in [test_no_lookahead.py](tests/test_no_lookahead.py)).

### 4.1 Shared Indicators (`4H` Timeframe)
- **Macro Trend Filter:** $\text{EMA}_{50}(\text{close})$ vs. $\text{EMA}_{150}(\text{close})$. Bullish iff $\text{EMA}_{50} > \text{EMA}_{150}$; Bearish iff $\text{EMA}_{50} < \text{EMA}_{150}$.
- **Causal Volatility:** $\text{ATR}_{14}$ simple true-range average over $[t-13 \dots t]$.
- **7-Day Causal Volume Profile (`VAH` / `VAL`):** 42-bar lookback $[t-42 \dots t-1]$ partitioned into 28 price bins; expands outward from Point of Control (`POC`) until capturing `70%` of volume.
- **Normalized Spot CVD Imbalance:** Using exact Binance Spot `taker_buy_base_volume`:
  $$\text{CVD\_Imb}_k(t) = \frac{\sum_{j=t-k+1}^{t} (2 \cdot V_{\text{spot, taker\_buy}, j} - V_{\text{spot, total}, j})}{\sum_{j=t-k+1}^{t} V_{\text{spot, total}, j}}$$
- **Causal Stochastic RSI (`14, 14, 3, 3`):** Wilder $\text{RSI}_{14} \rightarrow$ 14-bar min-max stochastic $\rightarrow$ 3-bar SMA ($\%K$) $\rightarrow$ 3-bar SMA ($\%D$).

---

### 4.2 Sleeve A — `CTA` Trend Breakout + 3-Leg Winner Pyramid
Triggers at `4H` close when **all 6 binary gates** pass:
1. **Donchian-24 Breakout:** $\text{close}_t > \max_{t-24 \le j < t}(\text{high}_j)$ and $\text{close}_t > \text{open}_t$ for `LONG` (mirror $\min(\text{low}_j)$ and $\text{close}_t < \text{open}_t$ for `SHORT`).
2. **Macro Trend Alignment:** `LONG` requires $\text{EMA}_{50,t} > \text{EMA}_{150,t}$; `SHORT` requires $\text{EMA}_{50,t} < \text{EMA}_{150,t}$.
3. **Volume Expansion:** $V_{\text{perp}, t} \ge 1.05 \times \text{mean}_{t-24 \le j < t}(V_{\text{perp}, j})$.
4. **Spot Order-Flow Confirmation (3-bar):** $\text{CVD\_Imb}_3(t) > 0$ (`LONG`) or $< 0$ (`SHORT`).
5. **Outside 7d Value Area:** $\text{close}_t > \text{VAH}_t$ (`LONG`) or $\text{close}_t < \text{VAL}_t$ (`SHORT`).
6. **Stoch RSI Exhaustion Guard (`NOT_PINNED_95`):** Veto `LONG` if $\%K_t \ge 95$ **and** $\%K_{t-1} \ge 95$; veto `SHORT` if $\%K_t \le 5$ **and** $\%K_{t-1} \le 5$.

- **Initial Stop Distance:** $d_{\text{SL}} = \max(0.015 \cdot \text{close}_t,\; 3.0 \cdot \text{ATR}_{14,t})$.
- **3-Leg Execution Pyramid:**
  - **Leg 1 (`50%` of full unit):** Market fill at `4H` bar close (fakeouts cost only `-0.5R`).
  - **Leg 2 (`+30%`):** Stop-market add at $\text{entry}_1 \pm 0.80 \cdot d_{\text{SL}}$.
  - **Leg 3 (`+20%`):** Stop-market add at $\text{entry}_1 \pm 1.60 \cdot d_{\text{SL}}$.
- **Exit:** Uncapped Chandelier trailing stop ratcheted every `4H` close:
  $$\text{SL}_{\text{long}, t} = \max\left(\text{SL}_{\text{long}, t-1},\; \text{HighestHigh}_{\text{since entry}} - \max(0.015 \cdot \text{close}_t,\; 3.0 \cdot \text{ATR}_{14,t})\right)$$

---

### 4.3 Sleeve B — `WICK` Trend Liquidation Wick + Stoch RSI Flush
Captures leveraged shakeout wicks **with** the macro trend (trading *away* from the rejection wick, never back into it) when **all 5 gates** pass:
1. **Macro Trend Alignment:** $\text{EMA}_{50,t} > \text{EMA}_{150,t}$ (`LONG`) or $\text{EMA}_{50,t} < \text{EMA}_{150,t}$ (`SHORT`).
2. **Expanded Volatility Bar:** $(\text{high}_t - \text{low}_t) \ge 0.90 \cdot \text{ATR}_{14,t}$.
3. **Dominant Rejection Wick & Strong Close:**
   - `LONG`: Lower wick $\frac{\min(\text{open}_t, \text{close}_t) - \text{low}_t}{\text{high}_t - \text{low}_t} \ge 0.50$ **and** close in top `35%` of bar ($\frac{\text{close}_t - \text{low}_t}{\text{high}_t - \text{low}_t} \ge 0.65$).
   - `SHORT`: Upper wick $\frac{\text{high}_t - \max(\text{open}_t, \text{close}_t)}{\text{high}_t - \text{low}_t} \ge 0.50$ **and** close in bottom `35%` of bar ($\le 0.35$).
4. **Stoch RSI Pullback Flush (3-bar window):** $\min(\%K_{t-2}, \%K_{t-1}, \%K_t) \le 25$ (`LONG`) or $\max(\%K_{t-2}, \%K_{t-1}, \%K_t) \ge 75$ (`SHORT`).
5. **Spot Absorption (2-bar):** $\text{CVD\_Imb}_2(t) > 0$ (`LONG`) or $< 0$ (`SHORT`).

- **Initial Stop Distance:**
  - `LONG`: $\text{raw\_sl} = \min(\text{low}_t - 0.25 \cdot \text{ATR}_{14,t},\; \text{close}_t - 1.5 \cdot \text{ATR}_{14,t})$, floored at $\max(|\text{entry} - \text{raw\_sl}|,\; 0.015 \cdot \text{close}_t,\; 1.0 \cdot \text{ATR}_{14,t})$.
  - `SHORT`: Symmetric above $\text{high}_t + 0.25 \cdot \text{ATR}_{14,t}$.
- **Entry & Exit:** Single `100%` unit at `0.50%` Core (`0.25%` Satellite) risk; rides the exact same uncapped `3.0x ATR` Chandelier trailing stop.

---

## 5. Risk, Leverage & Friction Model

### 5.1 Net-of-Friction Position Sizing
- **Modeled Friction:** `0.10%` round-trip taker fee (`5 bps`/side) + `1.5 bps` one-way slippage (`3 bps` round-trip) + exact `00:00 / 08:00 / 16:00 UTC` 8-hour funding cashflows on open notional.
- **Risk Multipliers ($M_{\text{risk}}$):**
  - Satellite symbol (`ZEC`, `1000PEPE`): $\times 0.50$
  - With-crowd 30d funding extreme ($|z_{\text{funding}}| \ge 1.5$ in trade direction): $\times 0.50$
  - Tier-1 Macro Caution window: $\times 0.50$ (`HALT` window: $\times 0.00$, blocks all new entries)
- **Full Unit Quantity:**
  $$Q_{\text{full}} = \min\left(\frac{\text{Equity} \cdot r_{\text{base}} \cdot M_{\text{risk}}}{d_{\text{SL}} + \text{Entry} \cdot (\text{Fee}_{\text{RT}} + 2 \cdot \text{Slip})},\; \frac{\text{Equity} \cdot L_{\text{iso}}}{\text{Entry}}\right)$$

### 5.2 Smart `5x–20x` Isolated Leverage ([sizing.py](engine/strategy/sizing.py))
Leverage **never** increases dollar risk ($Q_{\text{full}}$ is fixed by $d_{\text{SL}}$); higher safe leverage only reduces margin tied up per position so concurrent positions never starve each other for margin:
- Selects the highest integer $L_{\text{iso}} \in [5, 20]$ such that estimated isolated liquidation distance ($\approx \frac{100\%}{L_{\text{iso}}} - 0.65\%$ MMR/fee buffer) stays **strictly beyond $1.35 \times \text{SL}\%$**:
  - Tight stop (`SL = 2.0%`) $\rightarrow$ `20x` isolated (est. liq `4.35%` > `2.0%` SL)
  - Medium stop (`SL = 6.0%`) $\rightarrow$ `11x` isolated (est. liq `8.44%` > `6.0%` SL)
  - Wide stop (`SL = 12.0%`) $\rightarrow$ `5x` isolated floor (est. liq `19.35%` > `12.0%` SL)

### 5.3 Hard Kill-Switches ([circuit_breaker.py](engine/execution/circuit_breaker.py), [macro_guard.py](engine/strategy/macro_guard.py))
1. **Daily Drawdown Lock:** Realized daily loss $\le -3.0\%$ of start-of-day equity $\rightarrow$ SQLite lock until `00:00 UTC`.
2. **Consecutive Loss Lock:** `3` consecutive losing closed trades $\rightarrow$ SQLite lock until `00:00 UTC` (survives process restarts).
3. **Tier-1 Macro Calendar Blackout:** Automatic `HALT` around `FOMC`, `US CPI`, `US NFP`, `US Core PCE`, and `BoJ` rate decisions.

---

## 6. Empirical Validation & Falsified Hypotheses (365-Day Walk-Forward)

Dataset: `365` days (`185d` In-Sample + `180d` Out-of-Sample) across all 8 coins on Binance Perp + Spot + 8h Funding, shared \$10,000 starting equity, `0.10%` RT fee + `1.5 bps`/side slip.

### 6.1 Champion Progression (`trial_registry.jsonl`)

| Version / Trial | IS (`185d`) | OOS (`180d`) | Full Year (`365d`) | Max DD | Calmar | Trades (`365d`) |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Trial #5: `cta-4h-v3.0-pyramid3`** *(Sleeve A only, no StochRSI)* | `-5.09%` (PF `0.75`) | `+33.92%` (PF `2.58`) | `+26.97%` (PF `1.66`) | `7.29%` | `3.70` | `196` (`3.68/wk`) |
| **Sleeve A + `NOT_PINNED_95` StochRSI** *(standalone)* | `-3.11%` (PF `0.83`) | `+35.37%` (PF `2.87`) | `+31.16%` (PF `1.85`) | `7.15%` | `4.36` | `178` (`3.34/wk`) |
| **Sleeve B `W1B` Wick + StochRSI** *(standalone `0.5%` risk, 2 slots)* | `-0.56%` (PF `0.96`) | `+8.11%` (PF `1.79`) | `+7.51%` (PF `1.30`) | `5.82%` | `1.29` | `108` (`2.03/wk`) |
| **Trial #6: `cta-wick-4h-v3.1` (Active Dual-Engine)** | **`-3.51%` (PF `0.89`)** | **`+46.58%` (PF `2.50`, DD `8.01%`, Calmar `5.82`)** | **`+41.44%` (PF `1.66`)** | **`10.26%`** | **`4.04`** | **`285` (`5.35/wk`)** |

### 6.2 Graveyard of Falsified Ideas (Do Not Re-Introduce)

> [!WARNING]
> External reviewers frequently suggest the ideas below. Every single one was tested on the exact same dataset net of fees and **rejected on empirical grounds**:

| Rejected Idea | 365d Result | Why It Failed |
| :--- | :--- | :--- |
| **`15m` / `1H` SMC Liquidity Sweep + Reclaim** | `PF < 0.90` (Negative) | Stop distances are small relative to `0.13%` RT fee+slippage friction; high noise. |
| **Fixed `nPOC` / `HVN` Volume Profile Targets** | `PF < 1.00` (Negative) | Capping winners at `1.5–2R` destroys right-tail skew needed to pay for chop losses. |
| **Both-Sides Range Fading (`BB+RSI`, `VAH/VAL→POC`, Funding Fade)** | `-8.40%` to `+0.31%` (`PF 0.70–1.02`) | Win 50–56% of small midline bounces, then get run over by trend breakouts. |
| **Strict 2-Touch Horizontal Box + Reclaim + StochRSI** | `+3.68%` (`PF 2.64`), **only `11` trades/yr** | Clean 2-touch horizontal boxes occur on `<5%` of 4H bars — sample size too small to trust. |
| **Skipping Breakouts When StochRSI `> 80` / `< 20`** | Cut trades `-45%` (`196 → 109`), IS `PF 0.57` | Real momentum breakouts live at StochRSI `80–90`; only `>=95`/`<=5` 2-bar pinning is exhaustion. |
| **Raw 4H Liquidation Wick *Without* StochRSI (`W1`)** | **`-10.10%`** (`PF 0.80`, DD `25.94%`) | Mid-trend wicks without an oversold/overbought StochRSI flush are distribution, not shakeouts. |
| **"4H Wicks Always Fill 50%" Magnet Trade** | **`-37.54%`** (`PF 0.73`, `727` trades) | **Random-walk illusion:** `88.4%` fill within 7 days *without* a stop, but `1:1` TP:SL wins only `48.1%` (price moves *away* from rejection wicks first). |
| **50%-Wick Limit Retrace Sniper (`W3`)** | `+3.28%` (`PF 1.06`, DD `17.35%`) | Adverse selection: strongest wick rejections run immediately; losers come back, fill the limit, and hit SL. |

---

## 7. Tech Stack, Commands & Project Structure

- **Engine:** Python `3.12` (100% stdlib HTTP/SQLite/math — zero fragile C/pip dependencies).
- **Dashboard:** Next.js `15.5`, React `19`, TypeScript, Tailwind CSS (`http://127.0.0.1:3001`).
- **Reporting & Ops:** SQLite outbox $\rightarrow$ Google Apps Script Webhook (Live Paper Journal — URL redacted; configured via `GOOGLE_SHEETS_WEBHOOK_URL`); Docker Compose + UTC `cron` (`5 */4 * * *`) for non-US VPS (`Singapore / Tokyo / EU` — avoids Binance US `HTTP 451`).

### Executable Commands
```powershell
# Run from repository root (btc-perp-aios/)
# Run full Python unit test suite (no-lookahead, sizing/leverage, circuit breaker, governance, Sheets webhook)
python -m unittest discover -s tests -v

# Execute one live 4H PAPER cycle + update live 24h prices & diagnostics
python -m engine.execution.paper_loop

# Refresh $0 cross-exchange BTC positioning (Binance + Bybit + OKX + Coinbase)
python -m engine.cli positioning

# Re-run 365-day (185d IS + 180d OOS) Dual-Engine portfolio backtest
python -m engine.backtest.basket_4h

# Typecheck & build Next.js Live Paper Desk
Push-Location web; npx.cmd tsc --noEmit; npm.cmd run build; Pop-Location
```

### Key File Map
```text
btc-perp-aios/
├── config/macro_calendar.json           # Tier-1 FOMC/CPI/NFP/PCE/BoJ blackout timestamps
├── engine/
│   ├── features/causal_smc.py           # Causal EMA, ATR14, Wilder RSI, StochRSI (%K, %D)
│   ├── providers/binance_rest.py        # Closed-bar Perp/Spot klines, 8h funding, live 24hr tickers
│   ├── providers/multi_exchange.py      # $0 OI, funding, basis & Coinbase premium aggregator
│   ├── strategy/sizing.py               # Net-of-fee sizing & smart 5x-20x isolated leverage
│   ├── strategy/macro_guard.py          # Tier-1 macro HALT / REDUCE (0.5x) evaluator
│   ├── execution/paper_loop.py          # Live stateful 4H PAPER runner (cta-wick-4h-v3.1)
│   ├── execution/circuit_breaker.py     # Persistent -3% daily DD & 3-loss SQLite lock
│   ├── reporting/sheets_reporter.py     # Idempotent SQLite outbox -> Google Sheets webhook
│   └── backtest/basket_4h.py            # 8-coin shared-equity walk-forward simulator + Trial Registry
├── scripts/
│   ├── run-paper-daemon.ps1             # Local 4H loop runner
│   └── google_apps_script.gs            # Google Sheets webhook receiver (dedupes on idempotency_key)
├── deploy/                              # 5-minute 24/7 Docker + cron (5 */4 * * * UTC) VPS kit
├── web/src/app/page.tsx                 # Live Paper Desk UI (port 3001, zero backtest data)
└── tests/                               # 12 deterministic unit tests
```

---

## 8. Boundaries, Promotion Gates & V2 Backlog

### Three-Tier Operational Boundaries
- **Always:** Keep `cta-wick-4h-v3.1` rules frozen during the `20–30` trade `PAPER` soak; run `unittest` + `tsc` before deploying; model fees, slippage, and funding on every backtest.
- **Ask First:** Changing universe coins, risk percentages, slot caps, leverage bounds, or promoting `PAPER` $\rightarrow$ `LIVE`.
- **Never:** Trade on unclosed `4H` candles; mix backtest rows into the live Paper Desk or Google Sheet; deploy to US IP regions (`HTTP 451`); commit `.env` secrets or exchange API keys.

### Success Criteria to Exit `PAPER` Soak $\rightarrow$ V2 `LIVE` Micro Rollout
1. Accumulate **`20–30` closed `PAPER` trades** (~4–6 weeks at `5.35/wk`) with **`0` unhandled daemon errors** and **`100%` Google Sheets sync parity**.
2. Live `PAPER` Profit Factor $> 1.25$ and Max Drawdown $< 12\%$, with no `CUSUM` structural drift alert.
3. **Out of Scope for V1 (`Deferred to V2`):**
   - Authenticated Binance Futures `LIVE` broker (`live_broker.py` with atomic `STOP_MARKET` exchange brackets + 30s orphan-position reconciler, starting at `0.25%` micro-risk).
   - Push notifications (Telegram / Discord webhook on entry, pyramid leg fill, and trail exit).

---

## 9. Targeted Questions for External Cross-Checkers

If you share this PRD with other systematic traders or quants, ask them to scrutinize these **5 specific points**:
1. **Same-Coin Coexistence (`sym` + `sym:WICK`):** When transitioning from `PAPER` to Binance `LIVE` One-Way mode, an open `WICK` position (`0.5%` risk) and a subsequent `CTA` breakout (`1.0%` risk) on the same coin share one net Binance position. Should `LIVE` V2 maintain virtual sub-ledger stops via reduce-only `STOP_MARKET` qty splits, or cap exposure to 1 sleeve per symbol?
2. **Execution Slippage on Alts (`ZECUSDT`, `1000PEPEUSDT`):** Is `1.5 bps` one-way slippage (`0.13%` total RT friction with `0.10%` taker fees) conservative enough at `00:00 / 04:00 / 08:00 / 12:00 / 16:00 / 20:00 UTC` bar transitions, or should Satellites model `3–5 bps` one-way slippage?
3. **In-Sample Chop Regime (`IS -3.51%` vs `OOS +46.58%`):** Trend-following systems naturally bleed slightly (`-3.5%`) in multi-month sideways chop before harvesting `+40%+` in expansion regimes. Are we psychologically prepared to sit through a `-8%` to `-10%` flat/choppy quarter without turning the bot off right before the trend hits?
4. **Correlated Alt Beta:** Even with `3` Core + `1` Sat + `2` Wick slots, all 6 open positions could simultaneously be `LONG` crypto beta during a sudden flash crash. Should V2 add a **total portfolio heat cap** (e.g., max `3.5%` aggregate open stop-loss risk across all sleeves combined)?
5. **7-Day Volume Profile Approximated from `4H` Bars:** `VAH/VAL` is currently distributed uniformly across each `4H` bar's `[low, high]` range (`28` bins over `42` bars). Does `15m`/`1m` intrabar Volume Profile materially improve `VAH/VAL` accuracy, or is `4H` bin resolution sufficient at `4H` breakout horizons?
