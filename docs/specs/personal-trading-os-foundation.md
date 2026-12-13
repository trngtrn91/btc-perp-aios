# Feature Spec: Personal Trading OS Foundation — Event Ledger

**Status:** Approved — implementation complete, pending review  
**Branch:** `feat/personal-trading-os-foundation`  
**Product mode:** Personal, single operator  
**Execution mode:** Semi-automated; live exchange execution is out of scope for this feature  
**Primary goal:** Establish a durable, queryable, append-only history of important AIOS decisions and state transitions.

## 1. Problem and outcome

BTC-PERP-AIOS already has separate quantitative, Advisor, paper-position, and dashboard workflows. As these capabilities grow, it must become possible to reconstruct what the system knew and did at a particular time without relying on mutable current-state snapshots or scattered logs.

This feature introduces a lightweight event ledger in the existing Advisor persistence boundary. It is the first architectural foundation for later trade proposals, human approvals, execution reconciliation, decision replay, and trading memory.

**Success outcome:** for each supported event, the system can answer what happened, when it happened, which entity it affected, which workflow caused it, and which version of the event schema was used.

## 2. Goals

1. Add an append-only event table to the existing Advisor SQLite database.
2. Define a stable, versioned event envelope.
3. Provide typed storage methods to append and query events.
4. Make event insertion atomic with the relevant domain-state mutation wherever both occur in the same Advisor DB transaction.
5. Support idempotent event writes for retried workflows.
6. Preserve sufficient correlation metadata to connect related events.
7. Keep the design suitable for one personal operator and a single-node deployment.
8. Add tests for ordering, idempotency, transaction rollback, malformed payloads, and concurrent writes.

## 3. Non-goals

- No live exchange API, order submission, exchange credentials, or autonomous trading.
- No new AI agents or LLM calls.
- No change to strategy logic, position sizing, playbook parameters, backtest assumptions, or frozen engine behavior.
- No migration of existing domain tables into an event-sourced architecture.
- No Kafka, Redis, message broker, distributed workers, or microservices.
- No dashboard UI in this first slice.
- No promise that historical events can be reconstructed for periods before this feature is enabled.

The event ledger is an audit and integration layer; existing domain tables remain the source of truth for current operational state.

## 4. Event envelope

Every event must be stored with the following logical fields:

| Field | Type | Required | Meaning |
|---|---|---:|---|
| `event_id` | UUID string | yes | Stable unique event identifier |
| `event_type` | string | yes | Namespaced event name |
| `schema_version` | positive integer | yes | Payload schema version |
| `aggregate_type` | string | yes | Entity family, e.g. signal, intel, paper_position, brief |
| `aggregate_id` | string | yes | Identifier of the affected entity |
| `occurred_at_utc` | ISO-8601 UTC | yes | Time the domain event occurred |
| `recorded_at_utc` | ISO-8601 UTC | yes | Time the ledger accepted the event |
| `source` | string | yes | Component that emitted the event |
| `actor` | string | yes | system, operator, or named subsystem |
| `correlation_id` | string | no | Groups a multi-step workflow |
| `causation_id` | string | no | Event that directly caused this event |
| `idempotency_key` | string | no | Deduplicates retries within a defined producer scope |
| `payload_json` | JSON object | yes | Event-specific data; never secrets |

Initial event types:

- `advisor.signal.recorded.v1`
- `advisor.signal.graded.v1`
- `advisor.intel.recorded.v1`
- `advisor.manual_card.created.v1`
- `advisor.paper_position.opened.v1`
- `advisor.paper_position.updated.v1`
- `advisor.paper_position.closed.v1`
- `advisor.brief.generated.v1`
- `advisor.brief.delivery_status_changed.v1`

Event names describe facts that have already happened, not commands or intentions. Do not create an event claiming an exchange order was submitted or filled; exchange execution is explicitly out of scope.

## 5. Storage and API contract

### Storage

- Store events in a new table in the existing Advisor SQLite database.
- Use a monotonically increasing integer sequence as the local ordering key, in addition to the UUID event ID.
- Store payloads as canonical JSON text.
- Add indexes for event time, event type, aggregate identity, correlation ID, and idempotency lookup as justified by SQLite query plans.
- The application must not expose an update or delete method for normal event records.
- Retention is indefinite by default for this personal audit history. Any future pruning must be an explicit maintenance operation with backup and confirmation.

### Python storage interface

The implementation should provide typed methods equivalent to:

- `append_event(event)` — append one validated event; return the persisted event or the existing event when an idempotency key has already been accepted.
- `append_events(events)` — append a related batch atomically.
- `get_event(event_id)` — retrieve one event.
- `list_events(filters, limit, before_sequence)` — retrieve newest-first or sequence-paginated events with a bounded page size.
- `list_aggregate_events(aggregate_type, aggregate_id, limit)` — reconstruct an entity's recorded history.

Exact names may follow existing project conventions, but semantics must remain equivalent.

### Transaction contract

- Event writes that describe a domain mutation must occur in the same SQLite transaction as that mutation when both are owned by the Advisor database.
- If either the domain mutation or its event insert fails, both must roll back.
- Do not open a nested independent connection to append the event from inside an existing transaction.
- External side effects (Telegram delivery, network requests, LLM calls) must not be executed while holding a SQLite write transaction. Record intent/result events around those side effects as appropriate.

### Read API

No HTTP API is required in this feature. The first consumer is Python tests and internal diagnostics. A future read-only dashboard API must use bounded pagination and must not expose raw secrets or unrestricted raw source content.

## 6. Validation and invariants

- Reject unknown event types unless explicitly registered or namespaced as an allowed extension.
- Reject invalid timestamps, non-object payloads, invalid schema versions, and oversized payloads.
- Normalize timestamps to UTC consistently.
- Never serialize API keys, tokens, cookies, Telegram session material, private user identifiers, or raw environment configuration into event payloads.
- Idempotency must be deterministic: same producer scope and key cannot create duplicate accepted events.
- Two distinct events may share the same timestamp; sequence ordering must still be deterministic.
- Event records are immutable after insertion.
- Query limits must be bounded to prevent unbounded memory use.
- Event history must not be treated as proof of exchange execution; this feature records only the Advisor/paper events listed above.

## 7. Existing-state compatibility

- Existing tables and read paths must continue to work.
- Existing SQLite database files must migrate forward automatically and safely.
- Migration must be idempotent and safe on startup after interruption.
- Existing historical rows must not be fabricated into events unless a separate, reviewed backfill is specified.
- Do not alter frozen engine files, active production configs, live databases, or existing strategy behavior.
- Preserve current Advisor database ownership and WAL/busy-timeout/foreign-key settings.

## 8. Security and privacy

- The event ledger is private operational data.
- Do not add a public endpoint or new network exposure.
- Do not store secrets or unnecessary personal data.
- Ensure event payloads are serialized from explicit allow-listed fields rather than dumping arbitrary model objects.
- Treat all external text (Telegram, X, YouTube) as untrusted data; it must not become executable instructions.

## 9. UI states

This feature has no user-facing UI. No Empty, Initial Loading, Background Refresh, or Error UI states are applicable. If a future event viewer is proposed, its specification must define all four states before implementation.

## 10. Test and acceptance criteria

1. Fresh database initialization creates the event table and indexes.
2. Existing database migration is idempotent and preserves existing domain rows.
3. A valid event can be appended and read back with all envelope fields intact.
4. Invalid event envelopes and invalid JSON payload types are rejected.
5. Repeated idempotency keys do not create duplicate events.
6. Batch append is atomic: a failure leaves no partial batch.
7. Domain mutation plus event insertion rolls back together on failure.
8. Concurrent writers do not create duplicate idempotent events or corrupt ordering.
9. Event records cannot be modified through the public storage interface.
10. Existing Advisor and web test suites continue to pass.
11. No changes are made to engine strategy logic, production playbook configs, exchange execution, or live trading behavior.

## 11. Chaos & failure modes

| Scenario | Required behavior |
|---|---|
| Laptop sleeps or process restarts during append | SQLite transaction either commits fully or rolls back; no partial event |
| Network disconnect during external ingestion | No event claims ingestion succeeded unless persistence completed; retry is idempotent |
| Stale market data | Ledger records source timestamps/status only; it must not turn stale data into a valid trading signal |
| Duplicate callback / double click / retried worker | Idempotency key prevents duplicate event insertion |
| Concurrent Advisor writers | Use existing SQLite locking discipline and atomic transactions; no lost updates |
| Invalid or oversized external payload | Reject or store only a bounded, sanitized summary; never persist secrets |
| Disk full / SQLite I/O error | Fail the enclosing domain mutation when its event is required; surface a clear error |
| Clock skew / malformed timestamp | Normalize valid timezone-aware timestamps; reject invalid timestamps; preserve occurred vs recorded time |
| Process starts from another working directory | Resolve the same configured project/database path using existing project-root conventions |
| Daemon exits non-zero | Existing supervision/logging path must surface failure; do not silently drop events |

## 12. Frozen boundaries and allowed scope

**Allowed after spec approval:** Advisor persistence schema and storage methods, Advisor-domain event emission points, tests covering the new ledger, and narrowly scoped documentation.

**Frozen:** quantitative engine strategy implementation, production strategy/playbook configs, backtest and paper execution behavior, live databases, exchange integration, secrets, and unrelated dashboard redesign.

Before the planning stage, inspect the current branch and identify the smallest exact file allow-list. No implementation begins until the spec is approved.

## 13. Rollout and rollback

- Additive SQLite migration only.
- Feature must be safe if no event producers are enabled.
- Rollback means disabling producers while retaining the event table and recorded history.
- Do not drop the event table or delete event history during rollback.
- No live-trading or exchange-execution feature flag is introduced by this work.

## Implementation notes

The approved first implementation uses `AdvisorDB` in `advisor/storage.py` as the event ledger owner.

Implemented event families:
- Signal recorded and graded.
- External intelligence recorded (metadata and URL hash only; no raw excerpt).
- Manual execution card created.
- Brief generated and delivery status changed.
- Paper position opened, updated (pyramid leg, trail change, funding), and closed.

The ledger exposes typed append and bounded read methods, uses source-scoped idempotency, and protects rows with SQLite update/delete triggers. Domain-state writes and their events share the existing Advisor DB transaction. The ledger does not backfill old rows, expose an HTTP endpoint, or authorize exchange execution.

On `(source, idempotency_key)` collision, the ledger compares `(event_type, schema_version, aggregate_type, aggregate_id, occurred_at_utc [normalized UTC], actor, correlation_id, causation_id, canonical payload_json)` against the persisted event. Including normalized `occurred_at_utc` treats event occurrence time as part of the immutable domain fact (same instant in different timezone offsets still deduplicates), while excluding per-attempt `event_id` and ledger-assigned `recorded_at_utc` so legitimate retries return the original row. Reusing an idempotency key with different identity, occurrence time, or payload raises `EventIdempotencyConflictError` and rolls back any enclosing transaction.

## 14. Approved decisions

1. The Advisor SQLite database is the initial ledger owner; revisit a separate system-wide database only if a second persistence owner is introduced.
2. The initial event set is limited to Advisor and paper-position events.
3. No UI or HTTP API is included in the first implementation slice.
4. Personal event history is retained indefinitely by default.
