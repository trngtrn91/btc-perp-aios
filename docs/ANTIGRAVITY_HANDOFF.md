# Antigravity Handoff — BTC-PERP-AIOS

Updated: 2026-12-13

## Start here

Repository: https://github.com/trngtrn91/btc-perp-aios  
Active implementation branch: `feat/personal-trading-os-foundation`  
Draft PR: https://github.com/trngtrn91/btc-perp-aios/pull/1  
Latest known implementation commit before this handoff: `b7018ca5dd5141e109fed2a2f806b509bd4a4e3b`

The event-ledger foundation has been implemented on the feature branch. The PR is still **draft and not merged**. GitHub Actions passed for the implementation commit: Python test suite, TypeScript strict lint, and web Node tests. Re-check the live PR and branch head before relying on this status.

## Product direction

Build BTC-PERP-AIOS as a **personal trading OS** for one operator, not a SaaS product or another autonomous trading bot.

- Execution model: semi-automated, with explicit human approval.
- Quantitative strategy, sizing, risk limits, and execution gates must remain deterministic.
- AI agents may research, summarize, challenge hypotheses, and present evidence; they must never override deterministic risk gates or independently authorize live orders.
- Prefer a lightweight, single-node architecture. SQLite is appropriate; do not introduce Kafka, Redis, microservices, or distributed infrastructure without a demonstrated need.
- Preserve explainability, auditability, replayability, and a durable personal research/trading memory.

## Current implementation: event-ledger foundation

Read these first:
1. `AGENTS.md` — mandatory repository operating constitution and workflow gates.
2. `docs/specs/personal-trading-os-foundation.md` — approved feature spec and implementation notes.
3. `docs/specs/personal-trading-os-foundation.slices.json` — approved slices, file allow-lists, and verification commands.

Implemented scope:
- Typed, versioned `AdvisorEvent` envelope.
- Append-only event table in the existing Advisor SQLite database.
- UUID identity, UTC timestamps, sequence ordering, source-scoped idempotency, correlation/causation metadata.
- Payload validation, size limits, secret-field rejection, and SQLite triggers preventing UPDATE/DELETE.
- Bounded event read/query APIs.
- Atomic event producers for Advisor signal recording/grading, intel metadata, manual cards, briefs/delivery status, and paper-position open/update/close transitions.
- Tests for migration, persistence, idempotency, concurrency, validation, immutability, rollback, and paper-position lifecycle.

Important implementation boundaries:
- The event ledger is an audit/integration layer, not a replacement for operational domain tables.
- No historical backfill.
- No UI or HTTP API in this slice.
- No strategy-engine, production-config, exchange integration, live database, or live execution changes.
- External intel payloads intentionally avoid raw excerpts and source chat identifiers; do not weaken this privacy boundary.

## Immediate next actions

1. Inspect the live GitHub state: branch head, PR #1, changed files, CI checks, and review comments. Do not assume the SHA or CI status above is still current.
2. Fetch the feature branch and inspect `git status`, `git log`, and `git diff main...HEAD`.
3. Read and obey `AGENTS.md`. Work only in an isolated Git worktree; never develop on `main`.
4. Perform a fresh-context review of the event-ledger diff across correctness, readability, architecture, security, performance, and chaos resilience. Verify that all event writes describing Advisor DB mutations share the same transaction.
5. Run the relevant tests and full regression suite. Do not claim browser verification was performed; this feature has no UI changes.
6. Fix only substantiated findings within the approved scope. Keep PR #1 draft until review is complete and the user explicitly authorizes the next shipping step. Do not merge without explicit user approval.
7. Once this foundation is accepted, propose the next feature spec before coding. A likely next milestone is a Strategy Health Monitor / quantitative research laboratory (walk-forward validation, Monte Carlo, regime attribution, parameter sensitivity, trade attribution, and execution-quality analysis), but do not assume its scope is approved.

## Frozen boundaries

Unless a new spec is explicitly approved, do not modify:
- `engine/**`
- `config/**`
- `data/**`
- `.env`
- `*.sqlite*`
- `*.session`
- exchange integration or live execution paths
- `web/**`

Never commit secrets, local databases, Telegram session material, or patch files.

## Antigravity first prompt

Paste this after opening the repository in Antigravity:

> Read `AGENTS.md`, `docs/ANTIGRAVITY_HANDOFF.md`, `docs/specs/personal-trading-os-foundation.md`, and `docs/specs/personal-trading-os-foundation.slices.json` before making changes. Inspect the current GitHub branch and PR #1 state; do not trust stale commit or CI information in documentation. Work only in a dedicated Git worktree on `feat/personal-trading-os-foundation`, never on `main`. Do not start a new feature yet. First perform a fresh-context review of the existing event-ledger implementation and report concrete findings with file/line references, severity, and evidence. Verify test coverage and transaction atomicity. Do not modify code until I approve the review findings and proposed fixes. Preserve all frozen boundaries and the human-approval / deterministic-risk-gate architecture. Do not merge or mark the PR ready without my explicit approval.

## Operating principle

Small, reviewable vertical slices. Spec first, human approval, plan with exact file allow-lists, TDD implementation, verification, fresh-context review, then explicit human shipping approval.
