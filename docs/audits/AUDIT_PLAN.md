# BTCPERP.OS v3.1 — Independent Quantitative, Statistical & Production Audit

## Mission

Act as an independent senior quantitative researcher, systematic trading architect, Python engineer, and production trading-systems auditor.

You are auditing the existing BTCPERP.OS repository.

Read these source documents first:

1. `BTCPERP_OS_PRD_v3_1.md`
2. `trial_registry.jsonl`
3. `BTCPERP.OS v3.1 — Review Brief & Agent Work Plan.md`

Then inspect the actual source code and tests.

You must combine the concerns in the review brief with an independent source-code assessment.

Do not blindly agree with either review. Do not assume that a documented problem exists in code until verified.

The central objective:

**Determine whether CTA-WICK v3.1 has a genuine, reproducible statistical edge, whether its actual implementation respects its stated risk budget, and whether the system can operate reliably under realistic market and exchange conditions.**

This is an audit-first project, not a strategy-optimization project.

---

# 1. Non-Negotiable Rules

1. Freeze `cta-wick-4h-v3.1`.
2. Do not change entry or exit conditions.
3. Do not change risk percentages, slot caps, leverage limits or universe.
4. Do not connect to a live trading account.
5. Do not implement authenticated live order execution.
6. Never request, expose or modify exchange API secrets.
7. Never optimize parameters against the existing 365-day dataset.
8. Preserve historical trial records.
9. Keep `engine/` standard-library-only.
10. Place statistical research and visualization code in `analysis/`.
11. Never mix backtest records into live paper reporting.
12. Every new experiment must have a reproducible registry record.
13. Every confirmed implementation correction must have regression tests.
14. Never silently choose an interpretation when the specification is ambiguous.

Use a separate Git branch for audit work.

Before modifying files, record the original Git state and create a recovery point.

No strategy-changing modifications without explicit approval.

---

# 2. Phase A — Repository and Specification Reconciliation

Inspect the entire repository.

Pay particular attention to:

- `engine/backtest/basket_4h.py`
- `engine/strategy/sizing.py`
- `engine/execution/paper_loop.py`
- `engine/execution/circuit_breaker.py`
- `engine/strategy/macro_guard.py`
- `engine/providers/binance_rest.py`
- `engine/providers/multi_exchange.py`
- `engine/features/causal_smc.py`
- `engine/reporting/sheets_reporter.py`
- `tests/`
- `config/`
- `deploy/`

Compare:

1. What the PRD says.
2. What the source code does.
3. What the backtest actually simulates.
4. What the paper daemon actually executes.

Create a discrepancy matrix.

Every observation must be classified as:

- Confirmed implementation bug.
- Mathematical inconsistency.
- Documentation inconsistency.
- Statistical uncertainty.
- Untested assumption.
- Operational risk.
- No issue found.

Include the exact file, function and relevant test for every confirmed issue.

Do not claim a bug merely because the PRD lacks implementation details.

---

# 3. Phase B — Research Integrity and Reproducibility (P0)

## B1. Trial registry reconciliation

Audit all 10 existing registry records.

Investigate:

- Why Trials 2–5 are identical.
- Why Trials 6 and 7 share the same configuration hash but have different results.
- Why Trials 8 and 9 share a strategy version but have different hashes.
- Why every recorded Git SHA is `untracked`.
- Why the PRD identifies the active dual-engine version as Trial #6 while the registry identifies it as Trial #10.
- Why Trial 8's PRD IS result differs from the IS return derived from the displayed full-year and OOS returns.
- Whether Trial 10 used the same historical date range as earlier trials.

Do not overwrite the historical records.

Treat derived IS values as derived, not observed, until the underlying equity curves confirm them.

## B2. Experiment identity

Implement an append-only registry v2.

Each experiment must record:

- Trial ID.
- Parent trial.
- Status: promoted, rejected, rerun, exploratory.
- Reason for experiment and decision.
- Strategy version.
- Git commit SHA.
- Working-tree status.
- Canonical configuration hash.
- Code source hash.
- Backtest engine version.
- Execution model version.
- Friction model version.
- Python/runtime environment.
- Dataset start and end timestamps.
- Dataset checksum.
- Symbol universe.
- IS/OOS boundaries.
- Fee assumptions.
- Entry slippage.
- Exit/stop slippage.
- Funding methodology.
- IS/OOS/full metrics.
- Per-sleeve results.
- Trade ledger and equity-curve references.

Changing behavior or a material configuration must produce a different experiment identity.

Repeated deterministic runs should be recorded as reproducibility checks, not counted as independent strategy discoveries.

Backfill the existing records without fabricating unavailable fields. Mark derived and approximate information explicitly.

Add the historical rejected hypotheses from PRD §6.2 as backfilled records where possible.

## B3. Dataset integrity

Establish whether the historical dataset is fixed or rolling.

Record:

- Exact start timestamp.
- Exact end timestamp.
- Raw data checksums.
- Data source.
- Instrument identity.
- Historical symbol availability.
- Missing candle policy.
- Duplicate candle policy.
- Spot/perpetual timestamp alignment.
- Data preprocessing version.
- IS/OOS cutoff.

Determine whether ZEC and 1000PEPE were selected using information from the tested historical period.

Investigate survivorship and universe-selection bias.

A dataset label alone does not establish dataset identity.

## B4. Freeze enforcement

Once v3.1 is committed and tagged:

- Log Git SHA and hashes on every paper cycle.
- Identify dirty working trees.
- Refuse production paper execution on unapproved dirty builds.
- Allow an explicit development override.
- Store the active version identity with every trade.

Do not accidentally count trades from different strategy versions as one paper soak.

---

# 4. Phase C — Backtest and Statistical Audit (P0)

Create a complete trade ledger.

Export at least:

- Trade ID.
- Symbol.
- Sleeve.
- Side.
- Tier.
- Entry timestamp.
- Exit timestamp.
- Entry price.
- Exit price.
- Each pyramid leg.
- Position quantity.
- Risk budget.
- Initial stop.
- Exit reason.
- R multiple.
- Gross PnL.
- Net PnL.
- Fees.
- Funding.
- Modeled slippage.
- Holding period.
- Concurrent open positions.
- Portfolio exposure at entry.

## C1. Recalculate actual performance

Calculate:

- Net return.
- Profit Factor.
- Win rate.
- Expectancy per trade in R.
- Average winning R.
- Average losing R.
- Median trade R.
- Maximum consecutive losses.
- Maximum drawdown.
- Recovery duration.
- Monthly PnL.
- Equity volatility.
- Annualized Calmar.
- Per-symbol and per-sleeve performance.

Explicitly define all formulas.

Do not derive actual trade expectancy from portfolio compound return divided by trade count.

Do not use an assumed average risk percentage when actual trade-level risk is available.

Explain whether the previously reported Calmar numbers are based on annualized returns or simple period return divided by drawdown.

## C2. Statistical dependence

Trades are not independent observations.

Preserve simultaneous positions and cross-asset dependence.

Build portfolio-level daily or 4H net PnL series.

Implement block-bootstrap analysis:

- At least 10,000 resamples.
- Contiguous calendar blocks.
- Multiple block-length sensitivities: 1, 2 and 4 weeks.
- Preserve cross-sectional dependence.
- Reconstruct equity curves for each resample.

Report:

- PF confidence intervals.
- Return confidence intervals.
- Probability of PF below 1.
- Maximum drawdown distribution.
- Median, 95th and 99th percentile drawdown.
- Probability of a losing year.
- Probability of breaching pre-defined drawdown levels.

Use appropriate methods for serially dependent and overlapping portfolio exposure.

Do not resample individual trades independently and present the resulting confidence intervals as if they represented the whole portfolio.

Where assumptions make an estimate unreliable, state that limitation.

## C3. Concentration and robustness

Calculate:

- Percentage of profits generated by the best 1, 3 and 5 trades.
- Percentage of profit generated by the top 10% of trades.
- Return after removing the best 1, 3 and 5 trades.
- Performance by month.
- Percentage of OOS profits attributable to the best four weeks.
- PnL when three or more positions share the same direction.
- Performance during high-correlation periods.
- Maximum and 95th-percentile concurrent exposure.

Investigate whether a small number of winners explain most of the result.

## C4. Out-of-sample contamination

Identify how many distinct parameter configurations and hypotheses were evaluated using the existing dataset.

Distinguish:

- Repeated runs.
- Actual configuration changes.
- Strategy hypotheses.
- Portfolio allocation experiments.
- Changes made after observing OOS results.

The historical OOS period must no longer be used as an untouched holdout.

Implement or design multiple rolling chronological walk-forward windows and a new untouched final evaluation period.

Calculate Deflated Sharpe Ratio and Probability of Backtest Overfitting only with clearly documented assumptions and an honest estimate of the number of independent research trials.

Do not present these statistics as definitive if the experiment history is incomplete.

## C5. Baselines and benchmarks

Compare against:

- BTC buy and hold.
- Equal-weighted eight-coin exposure.
- Basic Donchian-24 plus EMA50/EMA150.
- Cash/no-trade baseline.

Use the same historical windows.

Where meaningful, compare matched-risk as well as nominal-return performance.

---

# 5. Phase D — Sleeve Attribution and Strategy Diagnostics

Do not modify the active strategy.

Produce diagnostic experiments only.

## D1. Portfolio attribution

Compare:

1. CTA standalone.
2. CTA with NOT_PINNED_95.
3. WICK standalone.
4. CTA + WICK.
5. CTA + WICK with shared slots.
6. CTA + WICK with independent slots.

Report IS, OOS and full-period:

- Return.
- PF.
- Maximum DD.
- Annualized Calmar.
- Expectancy in R.
- Trade count.
- Risk utilization.
- Maximum portfolio heat.

Repeat comparisons under matched portfolio risk and capital allocation.

Investigate whether the WICK sleeve adds genuine diversification or primarily increases exposure and turnover.

## D2. Gate ablation

For every entry gate:

- Calculate its conditional rejection rate.
- Measure how frequently it is the sole reason an otherwise valid signal is rejected.
- Compare results when the gate is removed.
- Identify potential redundant filters.

Do not promote any resulting alternative based on the same OOS dataset.

## D3. Parameter stability

Report-only sensitivity tests:

- NOT_PINNED threshold: 90, 93, 95, 97.
- WICK ratio: 0.40, 0.50, 0.60.
- StochRSI flush: 20, 25, 30.
- ATR expansion condition using current versus previous-bar ATR.
- Volume Profile methodology.

Determine whether results are stable across a broad region or dependent on narrow parameter choices.

These are diagnostics, not permission to change v3.1.

## D4. Specific technical investigations

Investigate:

- Whether Donchian-24 and VAH/VAL breakout gates provide independent information.
- Whether the 1.05× volume filter actually filters unusual volume.
- Whether positive Spot CVD is independently predictive.
- Whether WICK's CVD rule genuinely establishes absorption.
- Whether current-bar ATR weakens the WICK expansion requirement.
- Whether the 4H uniform-volume approximation materially changes trading decisions.

Keep the current entry conditions frozen.

---

# 6. Phase E — Execution Realism (P0)

## E1. Signal-to-fill delay

The current daemon runs five minutes after each four-hour UTC close.

Compare backtest assumptions using:

- Historical bar close.
- Close + 1 minute.
- Close + 5 minutes.
- Close + 15 minutes.
- Next 4H bar open.

Use appropriate lower-timeframe or quote data.

Measure signed price drift, execution shortfall and signal degradation.

## E2. Slippage model

Replace the assumption of one fixed universal slippage number in research comparisons with an explicit sensitivity model.

Test:

| Model | Entry slippage | Stop/exit slippage |
|---|---:|---:|
| Base | 1.5 bps | 1.5 bps |
| Moderate | 3 bps | 5 bps |
| Stress | 5 bps | 10 bps |
| Extreme | 8 bps | 20 bps |

These are research scenarios, not claims about actual exchange execution.

Analyze Tier-2 assets separately.

Include the effect of volatility, order size and liquidity where data allows.

Calculate break-even slippage for each sleeve.

## E3. Paper execution measurement

Record bid, ask and mid-price observations at:

- Signal time.
- +5 seconds.
- +30 seconds.
- +60 seconds.
- +5 minutes.

Store observations in SQLite without blocking the hot path.

Generate an implementation-shortfall report.

Clearly distinguish observed quote drift from actual execution fills and market impact.

## E4. Intrabar sequencing

Explicitly define the handling of:

- Add order and stop touched in the same candle.
- Multiple additions touched in one candle.
- Partial pyramid fills.
- Stop movement at candle close.
- Gaps across entry or stop levels.

Use worst-case conservative sequencing when historical OHLC data cannot determine which event occurred first.

Test both long and short positions.

## E5. Stop trigger semantics

Document and test:

- Mark price.
- Contract/last price.
- Trigger reference used in simulation.
- Actual intended exchange trigger reference.

Ensure paper simulation and backtest assumptions are consistent.

---

# 7. Phase F — Risk and Position Management (P0/P1)

## F1. Pyramid risk

Verify whether the 50/30/20 additions can exceed the original 1R risk budget.

Recalculate total loss under all realistic price sequences.

Include commissions, slippage and partial fills.

Document the actual risk contribution of each leg.

Do not change position quantities or entry rules without approval.

## F2. Portfolio heat

Calculate three independent measures:

1. Initial portfolio risk.
2. Current mark-to-stop open risk.
3. Stressed risk including gaps, stop slippage and outstanding additions.

Include:

- All sleeves.
- Pending pyramid orders.
- Cross-symbol correlated positions.
- Directional concentration.
- Stress liquidation conditions.

Evaluate pre-registered heat scenarios such as 3.0%, 3.5% and 4.0%.

Do not automatically select the configuration with the highest historical return.

## F3. Satellite risk multiplier

Verify whether the lower Satellite base risk and additional 0.50 multiplier are intentional.

Document effective risk for every combination of symbol tier, sleeve and additional multiplier.

## F4. Daily and cumulative drawdown controls

Audit the realized-only daily drawdown lock.

Investigate adding marked-to-market unrealized PnL, fees and funding.

Define:

- Daily drawdown threshold.
- Peak-to-trough portfolio drawdown.
- Consecutive-loss lock.
- Rolling expectancy/drift alarm.
- Entry-blocking behavior.
- Pending order cancellation.
- Existing position handling.
- Recovery and unlock conditions.

Keep proposed new rules behind disabled feature flags until approved.

Do not treat a 15–20% drawdown tolerance as statistically established without analysis.

## F5. Leverage and liquidation

Verify leverage against actual symbol-specific margin brackets and liquidation calculations.

Do not assume the 0.65% maintenance-margin buffer is universal.

Compare modeled liquidation price against exchange-derived liquidation price where available.

---

# 8. Phase G — Execution Infrastructure and Recovery (P0)

## G1. Position ownership and One-Way Mode

Test:

- WICK LONG with subsequent CTA LONG.
- WICK LONG with subsequent CTA SHORT.
- WICK exit while CTA remains active.
- CTA pyramid addition during a WICK position.
- Multiple conditional exits.
- Partial reductions.
- Simultaneous stop triggers.

For the first LIVE design, evaluate one strategy owner per symbol.

Do not assume virtual sleeve positions exist independently on the exchange.

Document when signals should be accepted, rejected or deferred.

## G2. Order lifecycle

Implement and test a deterministic state machine covering:

- Signal generated.
- Risk approved.
- Order submitted.
- Exchange acknowledgement.
- Partial fill.
- Complete fill.
- Stop placement.
- Stop rejection.
- Cancellation.
- Exit.
- Reconciliation.

Test:

- Timeout after exchange acceptance.
- Duplicate request.
- Partial fill.
- Rejected stop.
- Cancel/replace race.
- Process crash.
- Restart.
- Orphan position.
- Orphan conditional order.

Use idempotent client order identifiers.

Never assume a timed-out order was not executed.

## G3. Fail-closed data behavior

No new entries when required market data is:

- Missing.
- Stale.
- Incomplete.
- Inconsistent.
- Invalid.
- Misaligned across Spot and Perpetual timestamps.

## G4. State ownership

SQLite is the authoritative execution state.

JSON is a derived atomic reporting snapshot.

Google Sheets is a non-blocking external audit layer.

The Next.js dashboard must not become an execution authority.

Test recovery after crashes at each important transaction boundary.

---

# 9. Phase H — Rebuild the PAPER Validation Gate

The 20–30 trade target may remain as an operational checkpoint only.

Restart the soak clock using the exact v3.1 code, configuration and dataset identity.

Trades from previous strategy versions must not count.

Implement signal-parity replay:

1. Replay exact market bars collected by the paper daemon.
2. Recalculate signals.
3. Compare signal timestamps, symbol, sleeve, side and reason.
4. Compare intended trade quantities and stop levels.
5. Compare reconstructed position state against recorded paper state.
6. Report every mismatch.

Proposed operational exit criteria:

- Zero unexplained paper/replay mismatches.
- Zero unhandled daemon failures.
- Reliable state recovery.
- Complete order/event audit trail.
- Correct cancellation and reconciliation behavior.
- Google Sheets synchronization treated as an operational check.
- Measured quote-based implementation shortfall compared against model assumptions.

Do not interpret 20–30 paper trades as evidence of a proven statistical edge.

PAPER PnL should be compared against the previously established distribution as a monitoring measure, not as a standalone promotion test.

Sleeve A and Sleeve B should be evaluated independently.

Create stop-the-soak rules before collecting additional observations.

---

# 10. Required Deliverables

## A. Full audit

`docs/audits/BTCPERP_V31_AUDIT.md`

Include:

- Executive verdict.
- Prioritized issues.
- Confirmed bugs versus hypotheses.
- Exact evidence and source references.
- Mathematical reasoning.
- Research methodology limitations.
- Open questions.
- Recommended actions.

## B. Research report

`analysis/REPORT.md`

Include:

- Trade-level performance.
- Portfolio-level performance.
- Bootstrap distributions.
- Walk-forward results where available.
- Concentration analysis.
- Sleeve attribution.
- Gate ablation.
- Baselines.
- Latency and slippage sensitivity.
- Risk utilization.
- Drawdown analysis.

## C. Experiment registry

Implement append-only Registry v2, preserving all historical records.

## D. Recovery and regression tests

Expand test coverage for backtesting, order management, state persistence, risk and data integrity.

## E. Final readiness assessment

Produce a matrix:

| Question | Status | Evidence |
|---|---|---|
| Reproducible historical results? | PASS/FAIL/NEEDS INVESTIGATION | |
| No-lookahead and causal alignment? | | |
| Realistic fill assumptions? | | |
| Correct pyramid risk? | | |
| Correct aggregate portfolio risk? | | |
| Funding and fee accuracy? | | |
| Correct exchange position behavior? | | |
| Reliable state recovery? | | |
| PAPER signal parity? | | |
| Statistical edge supported? | | |
| Ready for micro-LIVE consideration? | | |

Use PASS only when supported by actual tests and evidence.

---

# 11. Working Sequence

1. Repository discovery.
2. Source-code and PRD reconciliation.
3. Baseline snapshot and audit report.
4. Research registry and reproducibility.
5. Trade ledger and statistical diagnostics.
6. Execution and risk audit.
7. Approved remediation.
8. Regression and deterministic replay.
9. Final PAPER readiness assessment.

Do not skip directly to implementation.

Do not change the active strategy simply because an alternative looks better in historical testing.

Before changing any material trading behavior, present the finding, proposed change, expected trade-offs and testing plan for approval.

## Final philosophy

We are not trying to make the backtest look better.

We are trying to answer three difficult questions:

1. Does the strategy actually have an edge?
2. Can the portfolio risk be measured and controlled correctly?
3. Can the system execute reliably without relying on optimistic assumptions?

A negative research result is a successful audit if it prevents a flawed strategy from reaching live capital.

**Correctness, reproducibility and survival come before profitability.