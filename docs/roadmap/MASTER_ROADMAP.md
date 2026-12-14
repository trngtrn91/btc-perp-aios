# BTC-PERP-AIOS — Master Development Roadmap (v2, Codebase-Grounded)

**Document Type:** Canonical Product, Architecture, and Delivery Roadmap  
**Status:** Active Master Baseline (Approved by Operator on 2026-12-14)  
**Repository:** `https://github.com/trngtrn91/btc-perp-aios`  
**Base Commit (`origin/main`):** `c5bc269` (PR #2A — PAPER Transactional Integrity merged)  
**Owner:** Operator (Final approval on specs, plans, strategy changes, merges, and any live capital)  
**Main Architect & Implementer:** Antigravity  

---

## 1. Architectural Reality & System Boundary

BTC-PERP-AIOS is a **personal trading operating system for one operator** — not a SaaS platform, not a multi-user system, and not an autonomous AI trading bot.

The repository currently contains **three distinct subsystems**. This roadmap governs all three explicitly so future milestones never duplicate engines or cross boundaries silently:

| Subsystem | Data Store | Current Role | Roadmap Role |
|---|---|---|---|
| **1. Core Quant Engine** (`engine/`, `config/playbooks.yaml`, `analysis/`) | `data/state.sqlite` + derived atomic JSON snapshots | Deterministic 4H CTA engine running `v3.5-cta-core-h1` (`$10k`, 5%→2.5% H1 MTM hysteresis brake, 3-leg 50/30/20, max 20x) and `cta-s2-500` (`$500`, 1.5% risk, 2-leg 60/40, max 8x, exchange filters + soak guard). | **Primary capital-deployment & live-readiness track.** PR #2A–#2C integrity and execution-realism work targets this engine first. |
| **2. Advisor Sidecar** (`advisor/`) | `data/advisor.sqlite` (owns PR #1 `advisor_events`) | Telethon/Dropbox/Telegram ingestion → LLM extraction → deterministic `grader.py` → manual execution cards + pre-NYC briefs + `advisor_paper_positions`. | **Secondary research & discretionary-card sidecar.** Frozen during PR #2A–#2C. Re-integrated cleanly in PR #4 (AI Research & Override Attribution). Never shares live exchange risk with `engine/` without explicit capital isolation. |
| **3. Operator Cockpit & Runtime** (`web/`, `scripts/`, `deploy/`) | Read-only consumer of SQLite / atomic JSON | Next.js dashboard (port 3001), PowerShell daemons, Docker Compose. Currently has unauthenticated `POST` subprocess triggers (`web/src/app/api/{paper-scan,basket,backtest,positioning}`) and a `.git`-less Docker engine boot. | **Hardened in PR #3A (Runtime, Web & 24/7 Soak Hygiene)** prior to unattended VPS soak or live readiness work. |

### Non-Negotiable Architecture Rules
1. **Deterministic authority:** `engine/` risk gates (`CircuitBreaker`, H1 MTM brake, macro blackout, soak guard, leverage/margin limits) own execution and risk gating. AI may assist research and challenge hypotheses, never bypass controls or authorize orders.
2. **Normalized SQLite is truth:** Operational tables (`paper_account_state`, `paper_positions`, `paper_trades`, `daily_risk_state`, `sheets_outbox`) remain the sole source of truth for current operational state. Append-only event tables (`advisor_events` in `data/advisor.sqlite`, minimal `paper_events` in `data/state.sqlite`) are strictly audit/lineage layers — **zero event sourcing** and **no position reconstruction by event replay**.
3. **Single-node simplicity:** Stay on SQLite (`WAL` + `BEGIN IMMEDIATE`), OS mutex locks, and atomic temp-file + `fsync` + `os.replace` JSON snapshots. No Kafka, Redis, microservices, or distributed brokers.
4. **Edge before ornament:** Do **not** build strategy health monitors, AI research layers, or live-order automation on top of an unproven edge. Re-verify strategy survival under rigorous execution realism (`PR #2C` + **Strategy Viability Gate**) before building PR #3+.

---

## 2. Sequenced Milestone Roadmap & Hard Gates

Delivery is strictly **one milestone per PR** inside an isolated git worktree (`AGENTS.md` §1):  
`/spec` → **Human Approval** → `/plan` (`slices.json`) → **Human Approval** → TDD `/build` → `/test` → Fresh-Context `/review` → **Human Merge**.

External fresh-context review is used for `engine/` PR diffs and PR #2C strategy/math changes before merge.

| Order | Milestone | Primary Objective | Strategy Impact | Prerequisite / Hard Gate |
|---|---|---|---|---|
| **Done** | **PR #1 — Event Ledger Foundation** | Validated, idempotent `advisor_events` ledger with conflict rollback and allow-list payload validation (`advisor/storage.py`). | None | **Merged (`aa839ca4`)** |
| **Done** | **PR #2A — PAPER Transactional Integrity** | Single `BEGIN IMMEDIATE` cycle commit, Tier-2 post-rollback failure audit, Phase 2A/2B duplicate-bar guard, synchronized full-universe bar settlement, account-scoped `sheets_outbox`, append-only `paper_trades`, minimal 7-event `paper_events`, CLI non-zero exit on rollback/playbook failure. | **Frozen (0% change)** | **Merged (`c5bc269`)** |
| **Next** | **PR #2B — Downtime Catch-Up & Fail-Closed Operation** | Chronological multi-bar catch-up for open positions/funding/CB/H1 (zero stale retroactive entries), ambiguity flagging, 5 independent OHLC **characterization tests locking current frozen behavior**, fail-closed partial fetch (ban S2 `pos["entry"]` MTM fallback) + degraded-data exit checks, `exchangeInfo` provenance, daemon `.ps1` outer lock/banner/alerting (`PTI-09`, `PTI-10`, `PTI-17` optional/deferrable in PR #2B `/spec`). | **Frozen (0% change; ambiguity flagged)** | PR #2A merged + standalone `/spec` from `main` (`c5bc269`) |
| **3** | **PR #2C — Strategy Execution Realism & Risk Truth** | Execution-realism rules across `basket_4h.py`, `paper_loop.py`, and `s2_playbook.py`: add `est_liq_price` breach coverage for CTA/H1 and reconcile liquidation-vs-stop ordering against the March 5, 2024 1m forensic audit (distance-ordering + gap-open, not unconditional liquidation-before-stop); evaluate same-bar add-vs-stop collision (`stop-before-add` is optimistic at `-0.50R`/`-0.60R` vs `add-before-stop` at `-1.04R`/`-1.56R`/`-1.40R`); verify funding settlement mechanics on flat/receiving bars; gap-through `open` fill, Leg 2/3 slippage, symmetric entry/exit fees, portfolio margin ceiling, float precision unification (**Option A** baseline; `PTI-11` only if separately approved). | **Alters simulated fills & risk metrics** | PR #2B merged + **Explicit Human Strategy Approval** + Registry v2 `365d` IS/OOS & `2023–2025` holdout validation |
| **GATE** | **HARD GATE — Strategy Viability Decision (`Go` / `Pivot` / `Kill`)** | Re-run `analysis/stats_audit.py` + `analysis/stress_suite.py` + `2023–2025` holdout **under PR #2C realistic fills and liquidation math**. Plainly decide whether `v3.5-cta-core-h1` or `cta-s2-500` retains statistically defensible edge. | Decides whether to proceed or redesign strategy | **Human Go / Pivot / Kill sign-off. Do NOT build PR #3+ on a failed strategy.** |
| **4** | **PR #3A — Runtime, Web & 24/7 Soak Hygiene** | Remove blocking `POST` `spawnSync("python", ...)` routes in `web/src/app/api/{paper-scan,basket,backtest,positioning}`, keep `web/` strictly read-only over SQLite/atomic JSON, fix `deploy/Dockerfile.engine` `.git`-absent identity and boot/cron race, launch clean `30–60d` **uptime and execution-parity soak** (explicitly NOT statistical alpha validation). | None | Strategy Viability Gate = **GO** |
| **5** | **PR #3B — Strategy Health & Governance** | Connect `data/state.sqlite` (`paper_trades`, `paper_events`, `paper_equity_snapshots`) to existing `engine/learning/governance.py` (CUSUM drift, dataset/config/code hashes) and `counterfactual.py`. Rolling expectancy, PF, MTM DD, minimum sample-size guards, and versioned attribution. | Advisory only (zero auto-mutation) | PR #3A merged + live soak data flowing |
| **6** | **PR #4 — Adversarial Trading Intelligence & Override Attribution** | Read-only merged timeline (`state.sqlite:paper_events` + `advisor.sqlite:advisor_events`). Focus AI on **adversarial/falsification briefs** (evidence-linked post-mortems, anomaly checks, devil's-advocate thesis review). Track **operator/AI override attribution** against raw deterministic baseline. | Advisory only | PR #3B merged |
| **7** | **PR #5 — Execution Readiness (Testnet & Controls)** | Design & verify `orders`/`fills` lifecycle state machine, single-owner `(exchange_account_ref, symbol)` One-Way Mode runtime lock, exchange reconciliation loop, explicit human approval gates, kill-switch & uncertain-order fail-safe, secrets audit, chaos/reconciliation drills on Binance Futures Testnet. | Zero autonomous live trading | PR #3B merged + clean `30–60d` **uptime and execution-parity soak** passing all operational & parity checks (not alpha proof) |
| **8** | **Future — Capped Live Pilot (`$500` S2-Class First)** | Separately authorized micro-capital pilot starting with **low-leverage S2 profile (`$500`, `1.5%` risk, `<= 8x`, strict exchange filters)** — NOT `$10k` at `20x` — with hard daily/total loss auto-stop and written incident rollback runbook. | Live micro-capital | PR #5 formal Go/No-Go report + written operator authorization |

---

## 3. Exact Scope & Engineering Contracts for PR #2A → #2B → #2C

### PR #2A — PAPER Transactional Integrity *(Done — `c5bc269`)*
- **Authorized Tables (`data/state.sqlite`):** `paper_account_state`, `paper_positions`, `paper_trades`, `daily_risk_state`, `sheets_outbox`, `paper_cycles`, `paper_equity_snapshots`, `paper_bar_audits`, `paper_quote_telemetry`, plus minimal `paper_events` (strictly 7 essential operational event types). **No speculative `orders`/`fills` tables added** (owned by PR #5).
- **Two-Tier Transaction Failure Semantics:**
  - *Tier 1 (Main Trading Cycle — `BEGIN IMMEDIATE`):* All trading tables, outbox inserts, cycle telemetry, and Tier-1 trading `paper_events` commit or roll back together atomically. Network I/O and `atomic_write_json` run strictly outside the lock (`< 50ms` p95 is a measurable performance target, not an unconditional correctness condition).
  - *Tier 2 (Independent Failure Audit — separate `BEGIN IMMEDIATE` post-rollback):* Records `paper_bar_audits` (`ERROR`) and redacted `paper.cycle.failed.v1` without mutating positions, trades, or risk state (falling back to redacted `stderr` if DB itself is unwritable).
- **CLI Non-Zero Exit (Shipped in PR #2A):** `paper_loop.py:main()` already exits non-zero on Tier-1 rollback, `CycleIdempotencyConflictError`, or uncaught per-playbook exceptions in `run_all_playbooks_cycle()` (leaving degraded-data exit checks and daemon `.ps1` alerting for PR #2B).
- **Durable Idempotency & Conflict Rules:**
  - Enforce `b.close_time_ms > fr["prev_seen_ms"]` across Phase 1, Phase 2A (`CTA`), and Phase 2B (`WICK`).
  - Synchronized full-universe settlement on `(account_key, bar_close_ms)` compares **authoritative closed-bar facts only** (closed OHLCV + funding digest per symbol), explicitly **excluding** transient `live_tickers`, `book_tickers`, and `now_utc` so same-bar retries and partial-fetch recoveries never trigger false conflict errors.
- **Database & Outbox Hygiene:** Account-scoped `sheets_outbox` keys (`trade:{account_key}:{trade_id}`), append-only `paper_trades` insert-once for newly closed trades, `PRAGMA foreign_keys=ON`, `BEGIN IMMEDIATE` schema migrations.

### PR #2B — Downtime Catch-Up & Fail-Closed Operation *(Next Milestone — Starts from `main` `c5bc269`)*
- Chronological replay of missed closed 4H bars `(prev_seen_ms, latest_ms]` for open positions, intermediate 8h funding (at each bar's close and pre-exit active qty), `CircuitBreaker` daily DD/streak state, and causal H1 MTM hysteresis — **zero retroactive entries** on bars older than `max_entry_bar_age_sec` (`900s`).
- Preserves frozen strategy behavior during catch-up while **flagging ambiguous OHLC candles**; adds **5 independent deterministic OHLC characterization tests locking current frozen behavior** (same-candle add+stop touch, gap-through-stop fill discrepancy, multi-bar downtime funding marks/post-exit zeroing, liquidation-vs-stop ordering, ambiguous 3-bar OHLC sequences).
- Fail-closed partial fetch (block sibling entries if any open-position symbol fails REST; ban S2 `pos["entry"]` MTM fallback; exit non-zero on degraded data), `exchangeInfo` fallback provenance, and daemon `.ps1` outer lock + identity banner + failure alerting. `PTI-09` (macro calendar parity/`calendar_stale`), `PTI-10` (WICK diagnostic visibility at `paper_loop.py:1025`), and `PTI-17` (declarative One-Way Mode `exchange_account_ref` validation) are **optional / deferrable** when scoping the standalone PR #2B `/spec` so it stays focused on downtime recovery and fail-closed data handling.

### PR #2C — Strategy Execution Realism & Risk Truth *(Gated on Explicit Strategy Approval)*
- Unifies execution-realism rules in `basket_4h.py`, `paper_loop.py`, and `s2_playbook.py` (**remaining open design items requiring rigorous verification before PR #2C approval**):
  - **Liquidation vs. trailing stop:** Keep `est_liq_price` breach coverage for CTA/H1 in scope, and **reconcile liquidation-vs-stop ordering against the March 5, 2024 1m forensic audit** (evaluating distance-ordering + gap-open rather than unconditionally firing liquidation ahead of an inner trailing stop).
  - **Same-bar add vs. stop collision:** Do **not** assume `stop-before-add` is conservative (`stop-before-add` is optimistic at `-0.50R` CTA / `-0.60R` S2 relative to `add-before-stop` at `-1.04R` with Leg 2 / `-1.56R` with Leg 3 on CTA and `-1.40R` on S2); evaluate intrabar collision ordering rigorously before PR #2C approval.
  - **Funding settlement mechanics:** Verify funding settlement behavior on flat/stopped-out bars and receiving-funding bars against Binance USDⓈ-M settlement mechanics before PR #2C approval (avoid treating forced accrual on stopped bars as universally worst-case).
  - **Fills, fees & margin:** Gap-through `open` fill, Leg 2/3 slippage, symmetric `(entry_notional + exit_notional) * (fee_rt / 2)` fees, Leg 1/2/3 portfolio margin ceiling, and float equity precision unification.
- Proposed baseline is **Option A** (preserve 50/30/20 Chandelier exit rules + compute/report honest `1.56R`/`1.40R` worst-case stop exposure); enforcing worst-case risk in heat-gating or changing `PTI-11` (`week_counts`) requires separate explicit human sign-off and full Registry v2 `365d` + `2023–2025` holdout validation.

---

## 4. Cross-Cutting Engineering & Chaos Standards (`AGENTS.md` §4)

Every milestone MUST explicitly verify and harden against all 5 `AGENTS.md` §4 chaos pillars:
1. **Laptop Sleep & Network Drops:** Supervisor isolation, multi-bar downtime recovery, atomic crash rollback, and zero partial state.
2. **Stale Data & Fail-Closed Execution:** Never fall back to stale entry/bar prices on fetch failures; block new risk when live/fresh market data for open positions is unavailable; alert when macro calendars near expiration.
3. **Double-Clicks & Concurrency:** Execution mutex locks, SQLite `BEGIN IMMEDIATE` transactions, durable idempotency keys, and closed-bar conflict detection.
4. **Config & Process Hygiene:** CWD-safe root resolution, `PRAGMA foreign_keys=ON`, outer daemon locks, and startup identity banners (`git_sha`/build ID, DB path, `playbooks.yaml` path, active accounts).
5. **Zero Silent Failures:** Failed cycles persist independently after Tier-1 rollback, fallback metrics carry provenance flags, and daemon/playbook failures return non-zero exit codes triggering Telegram alerts.

---

## 5. Governance & Decision Register

| Decision | Status | Scope Boundary |
|---|---|---|
| Single-operator personal trading OS (SQLite, no SaaS/Kafka/microservices) | **Approved** | Applies permanently |
| `engine/` + `data/state.sqlite` as primary capital-deployment track; `advisor/` frozen until PR #4 | **Approved** | Protects clean PR #2A–#2C scope |
| Normalized operational tables authoritative; minimal `paper_events` audit-only (no event sourcing) | **Approved** | Enforced in PR #2A+ |
| PR #2 split into **PR #2A** / **PR #2B** / **PR #2C** (`PTI-11` deferred; zero strategy changes in 2A/2B) | **Approved** | Current execution track |
| **Strategy Viability Gate (`Go` / `Pivot` / `Kill`)** mandatory after PR #2C before PR #3+ | **Approved** | Prevents building PR #3+ on unverified edge |
| PR #2C execution-realism & risk-truth rules (**Option A** baseline) & `PTI-11` disposition | **Gated** | Requires separate human strategy approval + holdout validation |
| PR #3B statistical thresholds, PR #4 override attribution & AI permissions, PR #5 Testnet controls, Live Pilot | **Future Gated** | Each requires its own `/spec`, `/plan`, and explicit approval |
