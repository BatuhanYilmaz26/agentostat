# Production boundaries and failure drills

## Service entry point

See [private replay service](server.md) for a runnable signed-token verifier, rotation and client grants.

## Local control demonstrations

[Replay API](../src/quality_engine/service.py) accepts one JSON envelope at POST `/v1/replay`. Supply a trusted asynchronous principal resolver and fixed region at app creation. The service checks the replay capability, partition and region. Deploy behind host-owned TLS, revocation, redaction, request quotas and timeouts. Never derive authority from a caller's partition headers. A successful response contains the replay exit code and may still block release. This endpoint is distinct from the example decision sidecar.

[Durable sandbox](../examples/durable_sandbox.py) uses two SQLite databases with independent transactions. The pending dispatch row is the outbox. The synthetic downstream effect survives a worker process exit before local receipt persistence. Reconciliation checks the exact digest and current fence before recording success. Uncertain state freezes dispatch. The [local tests](../tests/unit/test_host_boundary.py) exercise a simulated principal, revoked authorization, expiry, a changed amount, duplicate delivery, concurrent callers and restart. This fixture has no customer connector, external identity provider or real monetary effects.

**Target design.** Today's examples trust the caller and store sandbox receipts in process. Keep them on loopback with synthetic inputs. These controls are prerequisites for their respective deployment modes. Offline fixture checks need no hosted infrastructure.

## Deployment and trust

| Mode | Customer boundary | Agentostat access | Release blocker |
| --- | --- | --- | --- |
| Local CI | Checkout and isolated runner | Sanitized files, no credentials | Untrusted files can execute code or reach the network |
| Read-only pilot | Private collector, object store and job runner | Approved fields by scoped reference | No deletion test, uncertain residency or unverified isolation |
| Online advisory | Authenticated host, local sidecar and policy cache | Typed minimum context and approved providers | No bounded outage behavior or stale policy protection |
| Protected write | Customer executor, independent approval service and ledger | Recommendation and result receipt | No authoritative reconciliation or authorization at commit |
| Managed control plane | Tenant metadata, signed job manifests and aggregate reports | No raw content by default | Missing egress controls, audit trail or tested recovery |

The customer worker pulls signed jobs over an outbound authenticated connection. Accept only preinstalled check IDs, resource limits and approved artifact hashes. Reject arbitrary commands, package downloads, prompt-selected endpoints and unsupported versions. Isolate any customer-authored code in a disposable runner without production credentials. Apply CPU, memory, wall-time, disk and egress quotas. Never execute commands extracted from reviewed transcripts.

### Principal to resource

1. Authenticate workloads with short-lived credentials. Validate access tokens against configured issuer, audience, allowed algorithms, token type, expiry and validity window. Use trusted rotating keys, bounded refresh and fail closed on unknown credentials. Follow [JWT implementation guidance](https://www.rfc-editor.org/rfc/rfc8725.html). Keep the service identity separate from the represented user. Never accept tenant, role, owner, approval or risk directly from a request body or trace header.
2. Resolve memberships server-side into tenant, project, environment and resource grants. Scope readers, evaluators, policy editors, reviewers, executors and release identities separately. Reject missing or conflicting scope. A user allowed to view an aggregate might have no permission to open a transcript.
3. Enforce authorization at ingress, storage, joins, exports, background jobs and final use. For [MCP HTTP](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports) follow the [authorization specification](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization). Validate the intended resource, restrict origins, and obtain separate downstream credentials. Never forward a bearer token from an unrelated audience.
4. Bind every primary key, foreign key, uniqueness constraint, cache key, vector filter, queue item and artifact path to the authenticated partition. Set transaction-local scope on pooled connections. Enable and force [PostgreSQL row security](https://www.postgresql.org/docs/17/ddl-rowsecurity.html) on scoped tables. Use an application role without ownership, superuser or bypass privileges. Deny missing scope. Isolate migrations and backups. Test connection reuse between tenants, direct SQL and a guessed object reference.
5. Apply authentication and per-principal rate limits before expensive work. Cap body, depth, document count, tool arguments, tokens, fan-out and concurrency. Check authorization before retrieval and again before returning content. Reject references that escape the approved store or resolve to a different digest.

### Minimum durable state

The following keys are relative to the partition. Use immutable, versioned rows for evidence. Keep current projections rebuildable.

| Store | Unique identity | Essential state |
| --- | --- | --- |
| deployments | deployment ID | Source commit, image, model targets, corpus, adapters, prompt, policy and schema digests |
| events | source and event ID | Run, attempt, source sequence, times, envelope hash, classification, payload reference |
| cases and suites | case or suite ID and revision | Parent event IDs, family, split, oracle, synthetic status, consent and suite manifest |
| runs and grades | run, case, attempt, check and revision | Candidate, comparator, evidence, outcome, cost coverage, trace completeness |
| intents | stable business operation ID | Resource version, principal, action hash, policy revision, state, lease generation and downstream key |
| approvals | grant ID | Reviewer, intent, hash, resource version, expiry, revocation and consumption timestamp |
| receipts | operation ID and unique provider transaction reference | Authoritative result, amount, unit, digest and reconciliation timestamp |
| outbox and inbox | source and message ID | Payload hash, causation, retry time, attempts, acknowledged position |
| findings and releases | finding or candidate ID and revision | Evidence lineage, diagnosis, decision, approver, artifact digest and previous deployment |

## A write across process crashes

Use a stable operation ID minted by the host for the business intent. A retry can acquire a new trace, conversation or tool call ID. Bind those IDs to the original intent. Enforce domain constraints across keys, such as a locked remaining refundable balance minus outstanding reservations. Allow legitimate separate partial refunds. A hash of amount and customer alone cannot distinguish them.

```mermaid
stateDiagram-v2
    [*] --> Proposed
    Proposed --> Denied
    Proposed --> PendingReview
    PendingReview --> Denied
    PendingReview --> Authorized
    Proposed --> Authorized
    Authorized --> Dispatching
    Dispatching --> Committed
    Dispatching --> Rejected
    Dispatching --> Unknown
    Unknown --> Committed
    Unknown --> Rejected
    Unknown --> ManualReconciliation
```

1. Validate units and precision before hashing. Represent money as bounded integer minor units with currency and explicit scale. Reject duplicate keys, ambiguous IDs and nonfinite numbers. Digest a versioned canonical representation, for example [RFC 8785](https://www.rfc-editor.org/rfc/rfc8785) within its numeric constraints. Include partition, principal, operation, resource version, exact arguments and policy digest. Exclude ephemeral trace IDs.
2. Create the intent using a scoped unique index and [conflict handling](https://www.postgresql.org/docs/17/sql-insert.html). Under lock, identical requests return current status or the original receipt. Changed payloads conflict. Expired, edited or revoked approvals require a fresh authorized transition. An immutable deny stays denied.
3. Review in a trusted UI displaying the actual resource and exact change. Validate reviewer role and separation of duties. Bind one expiring approval to that digest. Chat links contain opaque references. An authenticated callback records the decision then signals the workflow with the record ID. Duplicate, stale or foreign signals confer no authority.
4. In one transaction check the current grant and policy, lock the resource, validate its version, reserve capacity, consume the grant conditionally, transition state and enqueue a unique outbox record. Require exactly one successful state transition. For a database-local effect, apply the change and persist its receipt in the same transaction. Do not dispatch it again.
5. For external effects, a worker claims a lease with a fencing generation. Recheck revocation and resource preconditions immediately before dispatch. Require downstream conditional execution where changes can race. Persist the attempt before sending a stable provider idempotency key. A stale worker cannot finalize a newer generation. Never hold the database lock over the network.
6. Persist the authoritative receipt, update the reservation and emit a completion event atomically. After timeout, crash or ambiguous acknowledgement, move to unknown and retain the reservation. Query provider status by stable reference. Retry only when the downstream contract proves safety within its deduplication window. Otherwise freeze automatic dispatch and reconcile manually. Never infer failure from missing telemetry.
7. Make replayed messages harmless with a durable inbox and deterministic transition checks. Keep deduplication evidence through the longest supported replay interval. A rollback cannot undo a committed effect. Any compensation is a separate authorized operation.

## Privacy and observability

- Default to metadata only. Treat user input, retrieved text, tool outputs, model content and evidence quotes as sensitive and untrusted. Minimize at source before tracing, then apply collector filters. Check logs, exception payloads, baggage, dead letters, workflow histories, dashboards and CI artifacts with synthetic canaries. Fail closed on mandatory scrubber failure.
- Keep raw content in approved encrypted storage behind scoped, expiring references with integrity checks. Permit access only for a documented purpose. Restrict signing, encryption and deletion privileges separately. Disable capture by default in new projects. Require separate approval for evaluation reuse, training export and cross-region transfer.
- Set retention per tenant and data class before ingest. On deletion revoke access, tombstone affected events, evict caches, remove objects, indexes, derived examples and exports, and reapply tombstones after backup restore. Record residual backup expiry and legal holds. Retain minimal non-content audit evidence under the agreed policy.
- Span the actual operation. Propagate trace context without granting rights. Separate policy review, provider failure, cancellation, fallback, missing evidence and successful completion. Keep high-cardinality IDs off metric labels. Record capture rate, ingest gaps, late arrivals and redaction drops. For [OTLP partial success](https://opentelemetry.io/docs/specs/otlp/) count rejected spans and flag incomplete evidence. Never retry a partially accepted batch wholesale.
- Treat all evidence as data in reviewer prompts. Give judges read-only capabilities and validate every citation against the allowed snapshot. Escape output in reports and notifications. Disable network fetching of arbitrary references. Keep review and optimization environments away from secrets and release credentials.

## Operations and rollout

Measure two clocks independently. The inline clock includes queueing, policy, model, serialization and host overhead. The background clock runs from source completion to verified report. A client timeout cannot establish an end-to-end percentile.

| Signal | Measurement | Action |
| --- | --- | --- |
| Availability and tail latency | Valid requests served within agreed deadline over eligible requests, p50/p95/p99 by route and outcome | Separate timely degraded answers from successful checks. Halt widening on budget burn |
| Safety | Unauthorized commits, duplicate effects, unknown receipts and oldest unresolved age | Freeze affected writes on a confirmed violation. Reconcile from authoritative records |
| Audit coverage | Ingested versus expected events, complete runs, queue age, unresolved references, sampler coverage | Pause trend claims and resolution when coverage falls |
| Quality | False allows, false blocks, review load, missed failures and support by slice | Restore last eligible policy if a critical regression appears |
| Economics | Measured billed units, unknown usage fraction, spend per completed case, storage and egress | Reserve worst-case budget before calls. Stop optional jobs first |

Before pilot traffic agree on load, latency, success, freshness, maximum spend, recovery point and recovery time objectives. Record targets separately from observations. Run cold start, steady load, burst, sustained backlog and dependency-outage trials. Publish concurrency, duration, request mix, error counts, hardware, provider region, sampling and cost coverage alongside percentiles.

Deploy sidecar and workers separately with immutable images, non-root processes, read-only filesystems, restricted networking and independent service identities. Test startup, liveness and readiness separately. Scale sidecars on demand and concurrency, workers on queue age with global provider and tenant ceilings. Use bounded queues, fair scheduling, backpressure, circuit breakers and one retry owner per operation. Drain in-flight work during shutdown. Use backward-compatible migrations, expand before switching readers and contract only after rollback windows close.

### Required drills

| Inject | Expected observation | Evidence to retain |
| --- | --- | --- |
| Cross-tenant read, role revocation or changed approval | Denied at every sink including background export | Scoped negative tests, audit events, no leaked canary |
| Kill before dispatch, after external commit, before receipt return | One business effect, eventual original receipt or explicit frozen unknown | Durable ledger snapshots, downstream count and recovery timeline |
| Concurrent identical and conflicting requests | One reservation, deterministic status replay and rejection of changed intent | Transaction log and reconciliation totals |
| Collector outage, partial export, stale policy or malformed response | Safe fallback, incomplete run visible, no false resolution | Trace gap counters and decision records |
| Worker rollback, message duplication, provider throttling | Compatible replay, bounded attempts, no budget overrun | Replay history, retry counts and spend |
| Database and object-store restore into isolated environment | Verify digests, tombstones and grants before reopening. Reconcile outbox before writes | Actual data loss interval, recovery duration and signed checklist |

Roll out offline, then shadow, then one opt-in tenant in advisory mode, then limited enforcement. Require sufficient exposure, reviewer capacity and rollback rehearsal at each transition. On incident stop new dispatch, preserve minimized evidence, revoke affected access, reconcile outstanding intents, restore verified versions and rerun the incident case before resuming.

## Synthetic archive retention

In the [draft example](../examples/draft_review.py), the [archive](../src/quality_engine/archive.py) stores a synthetic run and issues an internal reference. Resolution checks the authorized partition, run, body digest, content class and complete revision set across events. Obtain the expected revisions from the host deployment record in real integrations. The URI is only compared for equality. The resolver never opens a file or network address from it.

Stop older writers and retain a backup before first use with existing data. The first open [adds a nullable deadline](https://www.sqlite.org/lang_altertable.html) to the local SQLite table. Historical rows and synthetic fixtures without a deadline remain available until explicitly erased. For expiring runs pass the host policy's absolute Unix second as `expires_at` on every identical `put` retry. Use a trustworthy clock. Reads exclude expired content and rollups count it as erased at query time.

Schedule `archive.purge_expired(limit=100)` per partition. Each call returns the number of bodies cleared. Repeat until zero and alert on backlog. A tombstone retains the run ID, digest, deadline and offset to prevent resurrection. A rollup is insufficient proof of physical deletion. Verify the cleanup count separately. [SQLite secure deletion](https://www.sqlite.org/pragma.html#pragma_secure_delete) cannot clear external copies, backups or other stores. Restrict file access to the authorized operator.

## Synthetic host recovery

The [recovery example](../examples/durable_sandbox.py) now requires an explicit tenant, project and environment on both the trusted Sandbox instance and every intent. The stable operation key includes all three. Version 2 uses paired SQLite stores. Start a fresh synthetic directory or reconcile any old work under the previous version before switching. Never infer the project or environment from old rows. The pair marker detects mismatched stores on open. It cannot detect two stale backups of the same pair.

- Revoke a ready approval before dispatch. Duplicate revocation is harmless. A dispatch already in progress requires reconciliation.
- For a stopped worker in sending state, look up the exact operation. When the effect is present, reconcile only the correct amount, intent digest, receipt and current fence.
- In this local example, requeue_absent takes both write locks, proves the effect absent and resets only the current sending attempt. The next dispatch must check the grant, expiry and resource revision again.
- A remote timeout or eventually consistent read cannot prove absence. Keep the operation frozen until the authoritative provider can reconcile it. A remote connector needs its own idempotency, fencing, authentication and authorization at commit.
