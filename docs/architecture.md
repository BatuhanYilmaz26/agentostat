# Agentostat architecture

[Delivery plan and framework qualification](delivery.md)

**Architecture · 19 December 2026** · [What runs today](verification.md) · [Enterprise adapters](enterprise-integrations.md)

A document extraction agent sends an invoice to the wrong queue. A developer agent reports success despite a failed build. A refund workflow loses the amount the user approved. Each incident starts with the same questions. What outcome did the application promise? What did it actually do? Which revision changed that behavior?

Build the first public release around **turning one observed failure into a portable regression test**. A team should be able to bring a sanitized execution record, reproduce a failed invariant, compare a candidate and keep a machine-readable result in CI without replacing its agent framework, model provider or trace store.

## Implemented boundaries

- The [ambient agent](ambient.md) is a separate process with one SQLite state file. It accepts OTLP or polls a trace store, reduces spans to facts, runs deterministic detectors and groups findings into incidents. Its only write access is to operator-listed files, through a check on staged copies, a policy decision and a rollback comparison. It is outside the request path and holds no provider credentials unless the optional model review is configured.
- The [offline gate](../examples/acceptance.py) produces replay and comparison artifacts without provider access. The replay engine checks builds, tool receipts, citations, [synthetic invoices and delegated scope](evaluation.md#invoice-and-delegation-replay). The evaluation dependencies remain in the checkout. The wheel has one optional server extra.
- The [replay service](server.md) authenticates a short-lived access token and checks the requested partition against mounted operator policy. The separate review service stores outcomes and nine evidence-linked marks per reviewer in PostgreSQL. Append-only release receipts bind a proposed change, baseline and evaluation. Only a host can execute a change.
- The [reporting consumer](../src/quality_engine/projection.py) applies paged changes, deduplicates redelivery and carries erasure into a second store. A [notification queue](server.md#private-review-notifications) requires a recent complete projection and a scoped reviewer. The host still owns transcript access, export completeness and deletion at every other sink.
- [Scheduled jobs](schedules.md) operate on digest-checked synthetic files. [Cloud probes](cloud-sandbox.md) and [regional manifests](deployment.md) have separate authorization and verification steps. None are required for an offline comparison.

## Adoption paths

| Entry point | Minimum input | Output | Data and privileges |
| --- | --- | --- | --- |
| Local replay | Bounded JSONL, policy and fixture state | Per-case evidence, exit status, JSON and JUnit | No network, provider key, database or production write capability |
| Passive observation | Redacted OTLP export or read-only trace source | Triage queue, verified incidents and candidate regression cases | Read scope per tenant and project. Separate audited permission to resolve sensitive evidence |
| Ambient agent | OTLP spans or a trace store, plus an operator file listing editable targets | Incidents, tested changes, approvals, rollbacks and a hash-chained log | Loopback listener, local state, write access to listed files only |
| Inline decisions | Authenticated host, typed request, configured policy | Route, review, block, escalate or allow decision | Host retains final authority and checks the resource again before writing |
| Managed evaluation | Versioned suite, isolated runner and approved model budgets | Signed comparison, approval history and rollback reference | Customer worker can keep raw content inside its network. Central service can receive aggregates only |

Each path works independently. An application can use Bedrock for generation, keep its existing observability system, and run only local regression checks. Recording an observation must never implicitly turn on blocking, model calls, raw message capture or paid jobs.

```mermaid
flowchart TB
    subgraph Customer["Application trust boundary"]
        Host["Agent, chain, batch job or model endpoint"]
        Gate["Optional local policy and decision service"]
        Mutate["Host authorization and mutation ledger"]
        Runtime["Configured model provider"]
        Collector["Collector and data minimization"]
        Host -->|proposal| Gate
        Gate -->|advice| Host
        Host -->|authorized intent| Mutate
        Host --> Runtime
        Host -.->|spans| Collector
    end
    subgraph Review["Isolated evaluation environment"]
        Files["Sanitized fixtures"]
        Adapter["Event normalization and completeness"]
        Replay["Replay and deterministic checks"]
        Audit["Sample, review, verify and diagnose"]
        Proposal["Candidate and independent evaluation"]
        Files --> Adapter
        Adapter --> Replay
        Adapter --> Audit
        Audit -->|verified failures| Files
        Audit --> Proposal
        Proposal --> Replay
    end
    Collector -.->|approved export| Adapter
    Replay --> Report["Versioned evidence report"]
    Report --> Human["Reviewer and existing release pipeline"]
```

There is no network path from replay tools to production mutation endpoints. The approval service can submit a candidate to a release workflow. Only the host's release identity may deploy it. The ambient agent is the one component that changes files, and only those its operator lists.

## Workloads and evidence

A pack declares its required event fields, terminal condition, deterministic checks, optional judges and the cases where it must return **inconclusive**. Only enable relevant checks. Every policy names the unit of analysis and the boundary of the observed run.

| Workload | What the host supplies | First deterministic check | Insufficient evidence |
| --- | --- | --- | --- |
| Extraction and classification | Field schema, source references, gold values and routing table | Exact typed fields, units and allowed destinations | Missing ground truth for semantic fields |
| Knowledge and search | Query, corpus revision, authorized candidates, citations and claims | Retrieval recall, active version, access scope and source membership | A citation exists but its contents are unavailable |
| Transactional tools | Intent, authorization, proposal, result and committed receipt | Preconditions, exact decimals, approval binding and duplicate effects | Client timed out and no authoritative status exists |
| Coding and operations | Isolated repository revision, allowed paths, command results, test artifacts | Modified paths within scope and successful required checks before success claim | Missing runner receipt |
| Multi-agent delegation | Parent and child run IDs, scoped grants, constraints and handoff acknowledgements | A child cannot widen permissions or drop required constraints | Missing child trace or ambiguous ordering |
| Browser and computer use | Synthetic application state, interaction IDs and postcondition snapshots | Confirmed target and resulting state match the authorized intent | Screen image alone cannot establish commitment |
| Streaming, voice and multimodal | Ordered segment IDs, interruption, cancellation, tool commit and content references | Suppress incomplete calls and effects initiated after cancellation | Incomplete stream or inaccessible media |
| Scheduled and event-driven jobs | Source offset, batch ID, partition, retry identity and sink receipt | Deduplicate deliveries and reconcile expected rows to accepted and rejected rows | Unknown upstream completeness |

Use the transactional example and a non-RAG read-only workflow to validate the replay boundary before adding another framework adapter. Other packs are targets. Never advertise support based on a provider name alone.

## Portable event boundary

Use [OpenTelemetry GenAI](https://github.com/open-telemetry/semantic-conventions-genai) for instrumentation and [OTLP](https://opentelemetry.io/docs/specs/otlp/) for transport. Keep a versioned domain record for durable evaluation. Span trees describe execution. A committed business receipt is stronger evidence of a write than an HTTP status or assistant message.

- Partition by authenticated tenant, project and environment. Within a partition identify conversation, run and event separately. One conversation can span revisions. For non-conversational jobs use a batch or workflow ID. Never synthesize a shared conversation for missing IDs.
- Preserve source trace and span identifiers, causal links, source sequence, event and ingestion times, attempt ID, terminal state and content classification. Use causal links or an authoritative sequencer for order assertions. Time alone cannot order concurrent events.
- Carry agent, policy, prompt, schema, corpus, model deployment and adapter revisions where applicable. Mark unavailable values unknown. Keep a digest of the immutable evaluation manifest. Resolve evidence by scoped reference and digest. Do not fetch arbitrary URLs from submitted records.
- Version the envelope separately from the workload payload. Validate size, nesting, finite numbers, enums, identifiers and required fields at ingestion. Quarantine unknown major versions. Preserve the source revision for reproducibility. Never guess a missing approval, tenant or cost.
- Idempotent ingest uses partition, source and event ID. Identical redelivery is a no-op. Conflicting bytes cause quarantine. Process late events with a new report revision and a link to the superseded report. Bound reorder windows and watermark lag.
- The [executable fixture contract](contracts/README.md) fixes a narrow test case for release automation. It is intentionally smaller than the target ingestion format.

## Code boundaries

| Module or target | Contract and responsibility | Excluded dependencies or authority |
| --- | --- | --- |
| `quality_engine.schemas` | Versioned domain types, JSON Schema and backward readers | Provider SDKs, network access |
| `quality_engine.replay` | Read fixtures, validate evidence, execute pure checks, emit results | Model access and write-capable tools |
| `quality_engine.providers` | Bedrock text and assessment, Raven binary review. Separate embedding and reranking ports remain proposed | Trust decisions about principal or ownership |
| `quality_engine.decision_plane` | FastAPI gates, optional gateway deployment allowlist, bounded provider requests and typed fallback. Authenticated policy lookup remains a host duty | Temporal, long-running evaluation and business mutations |
| `quality_engine.telemetry` | Normalize spans and retrieve immutable artifacts | Treating trace tags as verified identity |
| `evaluation`, `synthesis`, `review`, `field`, `drafts`, `optimizer` | Generate sandbox cases, audit and diagnose, propose improvements | Direct deployment rights |
| `identity`, `review_server`, `rollout` | Verify operator grants, enforce scoped ballots and record staged releases | Customer identity issuance and traffic changes |
| `projection`, `notifications`, `recovery` | Apply change pages, lease review notices and reconcile deletions | Sending messages, host console and full disaster recovery |
| `metrics` | Authenticated bounded process counters and histograms | Cross-process service objectives |
| `service`, `archive` | Host-authenticated HTTP replay and separate synthetic evidence store | External identity issuance or customer storage |
| `examples/quality_jobs.py` | Temporal worker, schedules, bounded retries and local results | Raw transcripts in workflow history |
| `examples/` | Host-specific wiring including LangGraph, typed model calls and MCP | Imports from examples into core |

Keep the distribution name `agentostat` and existing import `quality_engine` through the prototype. Decide the public namespace before the first release. Maintain one repository and one Python distribution with extras until connectors actually require independent release cycles. HTTP and JSON Schema are the first non-Python integration surfaces. Demonstrate a TypeScript producer before committing to a second SDK.

## Provider choice and enforcement

The existing sidecar speaks [LiteLLM Decisions](https://docs.litellm.ai/docs/decisions). Split routing configuration by capability so replacing generation does not quietly replace decision policy.

| Port | Result | Permitted use |
| --- | --- | --- |
| Generation | Message blocks, tool proposals, stop reason and optional usage | Draft content or propose a call |
| Structured extraction | Parsed schema plus validation evidence | Format and field checks |
| Content assessment | Policy version, input or output stage, intervention and assessed categories | Apply a configured content policy |
| Probabilistic decision | Typed question, full label distribution, model revision and calibration ID | Apply the matching validated thresholds only |
| Embedding or reranking | Dimensions and embedding revision, or ordered candidate IDs and scores | Retrieve or reorder eligible evidence |
| Deterministic check | Rule ID, policy digest, observations and outcome | Enforce non-negotiable business invariants |

A provider can expose one or several ports. A generated confidence string, a valid JSON object and a guardrail pass cannot be substituted for a calibrated distribution. Fail startup if a required capability is missing. A runtime outage must use the declared failure path. Only allow a fallback across providers when the destination satisfies region, data class, capability, policy, cost and calibration constraints.

### Decision policy

1. Authenticate, derive scope and load a server-owned, versioned policy. Treat caller risk labels and policy text in the current demo as untrusted outside that demo.
2. Run deterministic denials first. Denial wins over escalation, review and allow. Separate user escalation from mutation authority. Logging-only observations cannot authorize writes.
3. For noncritical routing, default to the configured conservative route. Insufficient knowledge means abstain or ask for clarification. Ambiguous protected actions pause. Missing authentication, a positive denial or an invalid grant blocks execution. A human cannot override a non-overridable denial.
4. A human review caused by an outage requires fresh mandatory checks or a distinct authorized manual procedure. A signal alone cannot skip a failed security check.
5. The host revalidates the action at commit, stores its receipt and reports the final outcome. Keep requested alias, resolved revision, reason, fallback classification, elapsed time and known/unknown cost separate.

## Why these components

- Start with a library for replay and a stateless HTTP service for optional inline decisions. Most checks only need a file and rules. Avoid running a workflow service on every request.
- Use PostgreSQL for consistent state, authorization scope and deduplication. Use object storage for versioned large evidence and a trace backend for exploration. Add a separate analytical store only after measuring query latency, ingest cost and retention pressure.
- Use the existing Temporal pattern for long jobs and reviewer waits. The [LangGraph integration](https://docs.temporal.io/develop/python/integrations/langgraph) remains a host example. Keep I/O in activities. A host whose own orchestrator already persists execution can integrate over HTTP or events.
- Prefer deterministic validators for policy, numbers, schemas and order. Pay for semantic review only where it changes an evaluation outcome. Add GEPA after a baseline and independent evaluation are available.

See [production controls](production.md) and [evaluation protocol](evaluation.md).
