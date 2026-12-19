# Spec: PR #2C — Strategy Execution Realism & Risk Truth — V2 (Approved)

**Status** — V2 and the slice plan are approved.

**Baseline** — `50461ca2488906512d642d903da5191bf8ea6d35`, including PR #2B

**Operator** — Single PAPER trading operator and reviewer of the subsequent Strategy Viability Gate A

## 1. Objective and scope

Make simulated H1 and S2 fills, funding, liquidation, margin and stop exposure explainable and comparable across PAPER, replay and research. Keep signal selection, profile risk parameters, pyramid weights and Chandelier rules fixed. Execution changes can still alter fills, realized equity, downstream risk state and selected trades. Those effects are part of the comparison.

This delta follows [Master Roadmap §3](../roadmap/MASTER_ROADMAP.md), [Paper Trading Integrity](paper-trading-integrity.md), [PR #2B](pr-2b-paper-recovery.md) and the Session 01 verification. The roadmap reopens the old spec's blanket stop-first, liquidation-first and stopped-bar funding assumptions. PR #2B characterization tests remain evidence of the legacy path.

| Finding | Scope for approval |
|---|---|
| PTI-04 | Option A. Measure filled and contingent stop exposure while retaining nominal heat accounting and existing trail rules. |
| PTI-05 | Define event ordering, ordering uncertainty and funding by settlement-time quantity. |
| PTI-06 | Add estimated liquidation coverage for H1. Apply a consistent, evidence-based stop/liquidation policy and account margin ceiling to every leg. |
| PTI-12 | Model gap-through stops, add-leg slippage and fees on actual entry and exit notional. |
| PTI-14 | Align calculation precision and persistence across active execution paths and references. |
| PTI-09 | Deferred. Disclose calendar mode and coverage in all comparisons. Route calendar typo corrections through the separately authorized one-commit fix. |
| PTI-11 | Deferred under the roadmap's separate approval gate. Preserve the current weekly counter and priority bypass. |

H1 starts at $10,000, with 5%/2.5% active risk, 50/30/20 legs and +0.8R/+1.6R adds. S2 starts at $500, with 1.5% risk, 60/40 legs and a +1.0R add. Both use Core-6. Preserve H1 hysteresis, S2 exchange filters, quote drift and soak policy, the circuit breaker, portfolio slot rules, funding crowding signal, approved leverage limits and legacy WICK behavior. Dormant cross-sleeve ownership rules from the umbrella spec remain deferred.

## 2. Execution contract

### 2.1 Inputs and causality

Evaluate an account using its persisted state, a versioned execution policy, validated closed perp/spot bars, available timestamped trade and mark evidence, funding records and filter/margin inputs with source and effective timestamp. Wall time governs PAPER entry freshness. Market event time governs fill, funding and risk accounting. Replay only consumes information available at each decision. Complete intrabar evidence may reconstruct management of orders already eligible during that interval. It cannot influence an earlier order decision.

Preserve PR #2B's account isolation, per-symbol watermarks, closed-bar idempotency and prohibition on retroactive initial entries. Use timestamped evidence only when it covers the relevant interval and trigger source. Missing data and an OHLC bar that genuinely admits multiple paths have distinct statuses.

### 2.2 Gaps, stops and pyramid collisions

- Apply the opening gap check first. Fill a breached stop at the adverse opening price and a non-gap stop at the active stop. Apply adverse stop slippage once. For adds, use the trigger or worse opening price plus adverse slippage. Existing Chandelier trail rules carry forward.
- Where time-aligned evidence establishes the order, apply that order. Where a comparable price path starts on the safe side and moves continuously through nested stop and liquidation levels, the nearer level triggers first. Both H1 and S2 check estimated liquidation. A stop strictly inside liquidation wins on that path unless the opening state or finer evidence establishes a different outcome. The plan records the proposed rule for a gap through both levels or unresolved ties across price sources.
- With ambiguous 4H add/stop range touches and no timestamped evidence, the canonical PAPER fallback fills eligible Leg 2 and, if touched and eligible, Leg 3 against the pre-bar stop before exiting. Replay always reports labeled stop-before-add as the alternative. Record touched levels, evidence and outcome. A leg blocked by filters or margin is skipped for the bar, leaves position state unchanged, and remains eligible on a later bar if the position survives. Apply liquidation model recalculation and margin checks after each accepted event.
- PAPER uses the existing 4H OHLC and quote telemetry. Minute reconstruction belongs to offline replay or forensic review. Verify the March 5, 2024 artifact independently before citing a 3 → 0 result in Gate A. Its absence leaves the claim unverified and does not block planning or build.

### 2.3 Liquidation and margin

- Use a versioned Core-6 static isolated maintenance margin rate and amount table labeled MODEL_APPROX_MMR. Recalculate estimated liquidation after additions, collateral changes and tier changes. Label the trigger and valuation sources, including any proxy. Record modeled liquidation clearance costs separately from trading fees. Exact brackets, model coverage and proposed clearance treatment appear in the plan.
- Cap aggregate filled isolated margin for all positions in an account at 95% of current realized equity, excluding unrealized PnL. Use filtered filled quantity, actual modeled fill price and effective leverage. Check projected margin before every risk increase. Unfilled legs reserve no margin. Accounts, including Advisor, remain isolated. Reject increases above the cap or with nonpositive equity. Risk-reducing exits remain eligible.
- Apply a forward-only cutover. Rebuild liquidation and exposure estimates from trustworthy persisted facts. Insufficient inputs produce null metrics with INSUFFICIENT_STATE and block new account risk until resolved. Preserve existing settled trades and historical fills.

### 2.4 Settlement, fees and equity

- Use the actual contract fundingTime series, including 8h, 4h and 1h intervals. Apply the signed funding rate to active settled quantity and valuation mark. Flat-at-settlement cash flow is zero and receipts are credited. Prefer venue markPrice. When unavailable historically, use the labeled PROXY_PERP_CLOSE and report sensitivity.
- Use strictly causal entry_time < fundingTime <= exit_time for each leg, with actual event times when available and 4H open/close bounds otherwise. Flag settlements inside entry, add or exit bars or within Binance's 15-second timing deviation window as AMBIGUOUS_FUNDING_TIMING. Report the alternate boundary outcome offline. Assign a funding record to one interval and post it once per account, position and funding event. The plan specifies the proposed mapping of inferred fills to bounds.
- Charge half the configured round-trip rate on the actual notional of each entry and exit fill. Apply configured slippage to each modeled fill. Label separate liquidation costs and prevent double-charging. Preserve full finite IEEE-754 float internally through sizing, margin, MTM, circuit breakers and SQLite. Round at presentation and exchange quantization boundaries. Compare equity, PnL and quantities on reload using absolute tolerance 1e-8 or relative tolerance 1e-9. Preserve frozen v3.1 and historical v3.2 reproducibility.

### 2.5 Risk reporting under Option A

Report nominal risk, current gross stop exposure, contingent exposure if eligible pending legs fill before the stop, and modeled friction components separately. Include the account denominator, active risk tier and assumptions. Report gross loss at the unchanged original stop in units of full intended quantity times initial stop distance. The characterization cases are 0.50, 1.04 and 1.56 for CTA and 0.60 and 1.40 for S2. This geometry assumes ideal triggers, the original stop, and unfloored quantities. Actual risk can exceed the nominal budget. These figures do not bound gap, funding or liquidation loss. Keep the existing heat gate's nominal risk definition.

## 3. Data and interface contracts

Python strategy evaluation supplies its existing cycle result and versioned execution evidence through the existing audit and replay seams. SQLite remains authoritative. Prefer additive fields in existing audit payloads and offline artifacts. A required schema migration or consumer contract change must be surfaced for approval before build.

| Contract | Required content |
|---|---|
| Account/bar evaluation | Account key, policy version, market close UTC, settlement digest, feed provenance, completeness, entry eligibility and per-symbol outcomes. Preserve existing exit precedence and barrier between degraded commits and transaction failures. |
| Fill and exit evidence | Position and leg identity, event order, side, trigger and fill reference, executed price, quantity, notional, fee, price source, reason and ambiguity status. Reasons distinguish stop, gap-through stop, estimated liquidation and blocked leg. |
| Funding evidence | Stable event identity, UTC timestamp, rate, quantity, valuation price/source, signed cash flow and evidence status. |
| Exposure evidence | Nominal risk amount, current and contingent stop exposure, allocated margin, account limit, estimated liquidation price and model provenance. Use explicit null for unavailable estimates. |
| Replay and Registry v2 | Versioned policy, code and config hashes, exact account/universe and per-symbol input manifests, window boundaries, calendar and evidence modes, coverage, scenarios, trade reconciliation and outcome deltas. |

Financial fields carry units and full internal precision. Audit keys are additive and optional for existing readers. No route, new UI surface or background worker is proposed. Existing HTTP contracts and core read-only access remain in force.

### UI states for existing consumers

| State | Expected behavior at the read boundary |
|---|---|
| Empty | Existing zero-trade view remains usable. Missing execution evidence is absent or unknown. |
| Initial skeleton loading | Existing initial skeleton remains the loading state before the first successful payload. |
| Silent background refresh | Keep the current view while the next coherent result loads. Publish from committed state. |
| Non-blocking error | Existing data stays visible with its timestamp. Degraded or unavailable new evidence can be distinguished from fresh values. A snapshot error cannot invalidate SQLite truth. |

## 4. Chaos & Failure Modes

| Guardrail | Failure mode | Expected outcome and verification |
|---|---|---|
| Laptop sleep and network drops | Missed bars or interruption after some bars commit | Resume chronologically from durable watermarks. Apply eligible management once and suppress historical initial entries. Verify with interruption and replay fixtures. Preserve supervisor isolation and shutdown behavior. |
| Stale data and fail-closed execution | Required price, funding, filters or margin inputs are stale, malformed or absent | Block new and increased exposure for the affected account when the input is required. Manage exits with sufficient evidence, leave unapplied events retryable, preserve PR #2B mixed-feed semantics and surface degraded status. Exercise one-symbol and synchronized stale-feed cases. |
| Double-clicks and concurrency | Duplicate scan, contested leg or repeated funding record | Keep the existing OS lock and per-bar `BEGIN IMMEDIATE` transaction. Check current state and expected leg before advancing and use stable event identities. Matching retries are idempotent. Conflicting settled facts fail closed and are audited. |
| Config and process hygiene | Wrong working directory, unknown policy or missing required inputs | Preserve repository-relative paths, startup identity and single-instance semantics. Record account and policy identity in cycle evidence. An unknown or incompatible policy blocks execution. |
| Zero silent failures | Provider rate limit, stale-bar skip, snapshot error or failed commit | Surface sanitized errors and preserve original failure cause. Keep independent post-rollback audit and post-commit snapshot semantics. Verify exit precedence, no duplicate notifications and a compound snapshot/audit failure path. |

## 5. Acceptance and verification

1. **Synthetic event cases.** Verify exact fills and state for long/short normal touches, gap opens across stop only and across both levels, distinct mark and trade series, add/stop collisions with zero/one/multiple adds, and repeat evaluation. Every unresolved order has evidence and labeled alternatives. Confirm H1 liquidation and S2 stop-first outcomes where evidence supports them.
2. **Accounting.** Verify funding collected and paid, flat-before-settlement, add-before/after-settlement, boundary ties, variable funding intervals and a missing settlement mark. Validate fees for mixed-price legs, adverse slippage on each add, recalculated liquidation and aggregate margin just below, at and above the approved ceiling. Reconcile cash flows and persisted equity after restart. Verify the stated Option A geometry and actual filtered exposure separately.
3. **Recovery and compatibility.** Pass existing PR #2A/#2B transactional, partial-outage, idempotency, stale-entry and Windows stubbed-daemon tests. Preserve legacy expected results and frozen v3.1 hashes. If an approved version change affects the active core guardrail, record the deliberate version-specific transition while preserving the legacy reference. Keep live state and operational credentials outside verification.
4. **Parity and research.** Compare both active profiles at fill, funding, fees, exit reason, equity, margin and risk-state level using the same inputs and scenario rules. Check matched runners against independently calculated fixtures. H1's 360-bar and v3.2's 240-bar checks and synthetic S2 parity are baseline regressions. They provide limited coverage for new-policy validation.
5. **Registry v2 evidence.** Run reproducible legacy versus proposed-policy comparisons for each active profile over approved recent IS/OOS and 2023–2025 holdout windows before shipping. Start H1 at $10,000 and S2 at $500. Record exact exclusive/inclusive boundaries and warmup, disclose prior v3.1 exposure to the holdout, and forbid overlap of scored intervals. The current reduced holdout and recent start share a timestamp. Require exact Core-6 manifests, prevalidated offline data and sensitivity summaries for price/funding proxies and ambiguity. Use the proposed exact UTC cutover, scoring bounds and preflight contract in the slice plan, subject to its approval.
6. **Gate A after PR #2C.** Reconcile the instrumented simulator with active-policy outputs before statistical inference. Adapt profile inputs and capital denominators, then evaluate concentration, dependence-aware bootstrap, walk-forward/holdout evidence and friction sensitivity through the approved research workflow. Operator records Go, Pivot or Kill. PR #2D remains Multi-Asset Sleeve & Risk Governor R&D after Gate A. PR #3A onward remains gated.

Applicable verification commands for later stages include `python -B -m unittest discover -s tests -v`, `python -B -m unittest tests.test_paper_recovery tests.test_paper_atomicity tests.test_multi_playbook tests.test_h1_paper_parity tests.test_session3_hardening tests.test_sizing_and_fees tests.test_advisor_guardrails -v`, and `npm run lint` from `web/`. Validate caches before invoking download-capable tests and use isolated temporary data. Follow the repository's later-stage browser, fresh-context review and playtest requirements. Research commands require an approved offline input and artifact contract because the legacy scripts can fetch and write data.

## 6. Frozen boundaries and approval record

- **Always** preserve account isolation, exact input provenance, deterministic replay, transactional settlement, append-only historical evidence and the frozen baseline.
- **Candidates for the later allow-list** are the basket, PAPER, S2, parity, sizing and MTM modules, their targeted tests and narrowly scoped Registry/research compatibility. The approved plan must enumerate exact files.
- **Ask first** for production activation, active-profile version/cutover changes, any core schema migration, audit consumer change, configuration edit, dependency, risk gate or change to strategy parameters. Exact live-execution and research authority is governed by later milestones.
- **Frozen in this draft** are production configuration and databases, historical cache files, historical result artifacts and v3.1 references, Advisor, web, deploy, daemon scripts, wider ops work and independent research tracks. Preserve current data/credential and exchange isolation.

### Operator approval record

| Decision | Locked choice |
|---|---|
| Option A and deferred scope | Report nominal, current and contingent gross stop exposure and modeled friction separately. Preserve nominal heat and Chandelier rules. Defer PTI-09 and PTI-11. |
| Ordering and friction | Opening gap first, then distance ordering on a comparable price path. Check H1 and S2 liquidation. Canonical add-before-stop for ambiguous 4H range collisions with labeled stop-before-add in replay. Taker-style gap and add fills. Rejected adds remain eligible. Minute evidence is offline only. |
| Funding | Actual contract timestamps, settlement-time quantity and signed cash flow, venue mark or labeled historical perp-close proxy, causal bounds with timing flags and replay alternatives. |
| Margin and rollout | 95% realized-equity cap on filled isolated margin after reserving the prospective entry fee at each risk increase. Static Core-6 approximation and separate clearance accounting. Forward-only cutover with INSUFFICIENT_STATE handling. |
| Precision and fees | Symmetric fees on actual fills, existing slippage, finite internal floats and 1e-8 absolute or 1e-9 relative restart tolerance. |
| Validation and frozen boundaries | Zero shared scored UTC bars, offline manifests, exact proposed windows in the plan and preserved frozen boundaries. March 5 is a separate evidence item. |

V2 and the slice plan are approved for implementation and offline validation. The validation split, recorded as validation_split_cutover_ms, is the first scored Recent IS close at 2025-11-27T15:59:59.999Z. Each of the three scored windows has inclusive bounds and 160 complete warmup bars ending one bar before its first scored close. Validation registry rows have exploratory status. Production activation remains separately gated.
