# Agentostat API and CLI reference

Distribution name: `agentostat`. Application code imports `agentostat` (`Observer`, `config_path`, `Finding`, `Run`, `Step`, `Kind`, `Severity`, `Limits`). The tools below live in `quality_engine`. License: [MIT](../LICENSE).

## CLI (`agentostat` / `python -m quality_engine.replay.cli`)

Exit codes are `0` (pass), `1` (blocked regression, required inconclusive check or a finding at the chosen severity) and `2` (invalid input or I/O error). Errors name the line and field on stderr without repeating the rejected value. Every command runs offline except `watch`, which contacts only the services you configure.

### Ambient commands

See the [ambient agent guide](ambient.md).

| Subcommand | Purpose | Key flags |
| --- | --- | --- |
| `demo` | Play three find-and-fix stories in a simulated application | `--output` |
| `init [path]` | Write a commented `agentostat.toml`, never overwriting | none |
| `watch` | Receive or poll traces, act on problems, serve the console | `--config`, `--host`, `--port`, `--interval`, `--once` |
| `scan <export.json>` | Check one OTLP JSON export for CI | `--fail-on`, `--json`, `--config` |
| `status`, `show <id>` | List open work, or show one incident or change with its diff | `--config` |
| `approve <id>` | Apply a change after reviewing its diff | `--digest`, `--reviewer`, `--config` |
| `decline`, `rollback`, `ignore <id>` | Reject a change, undo one, or silence an incident | `--reviewer`, `--config` |

`watch` serves `POST /v1/traces` (OTLP/HTTP, protobuf or JSON, optional gzip, 8 MiB compressed), `GET /healthz` and the console.

### Replay commands

| Subcommand | Purpose | Key flags |
| --- | --- | --- |
| `validate <suite.jsonl>` | Validate a bounded `replay/v1` (or legacy `build/v1`) JSONL file and print its canonical `suite_digest`. | — |
| `replay <suite.jsonl>` | Execute deterministic checks (`build/v1`, `tool/v1`, `knowledge/v1`, `hybrid/v1`, `invoice/v1`, `delegation/v1`) and emit `report/v1`. | `--policy`, `--json`, `--output`, `--junit` |
| `compare <base.json> <cand.json>` | Compare two `report/v1` files from the same partition and grader (`replay-engine/0.1.3`) and emit `comparison/v1`. | `--policy`, `--manifest`, `--allow-policy-change`, `--json`, `--output`, `--junit`, `--markdown` |
| `import-otel <spans.json>` | Project an OTLP/HTTP JSON export (up to 8 MiB) carrying `agentostat.event` span attributes into bounded JSONL. | `--output` (refuses overwrite), optional `--response` (paired collector JSON, 64 KiB maximum) |
| `review <suite.jsonl>` | Stratified Bernoulli audit queue sampling, 9-criterion consensus/dispute aggregation, and optional host-frame prevalence/pair audit. | `--seed`, `--floor` or `--frame`, `--labels`, `--pairs`, `--missing`, `--output` |

Pair an export with the response from the same request. The importer cannot authenticate that pairing. Following the [OTLP response format](https://opentelemetry.io/docs/specs/otlp/#partial-success), the CLI reports counts and a message flag without printing collector text. A warning with zero rejections permits import. A positive rejection count blocks JSONL output (exit 2) because the response cannot identify the affected cases. With no receipt, response_present is false and delivery remains unverified. Embedded partialSuccess is supported for combined fixtures. For diagnostics only, import_otel_with_report returns the projected data even on rejection.

## Core Python modules (`quality_engine`)

| Module | Primary entry points | Scope and boundaries |
| --- | --- | --- |
| `quality_engine.schemas.replay` | `RunScope`, `RevisionSet`, `ReplayEvent`, `ReplayEnvelope`, `CheckResult`, `SuiteManifest`, `parse_replay_line`, `export_replay_json_schema` | Strict Pydantic v2 wire contracts; rejects extra keys, duplicate JSON keys, coercion, and non-finite numbers. |
| `quality_engine.ambient` | `agent.Agent`, `store.Store`, `config.load_config`, `detectors.inspect`, `server.create_ambient_app` | The loop behind `agentostat watch`. Internal modules, subject to change before 1.0. |
| `quality_engine.replay` | `load_replay_suite`, `run_replay_suite`, `compare_reports`, `import_otel`, `import_otel_with_report`, `canonical_digest` | Pure offline replay, comparison, JUnit/Markdown reporters, and OTLP `partialSuccess` import diagnostics. |
| `quality_engine.evaluation` | `Goal`, `Transfer`, `EvidenceCase`, `freeze`, `Label`, `calibrate`, `calibration_report`, `safety_upper_bound`, `cohens_kappa`, `paired_family_bootstrap`, `select_thresholds` | Development sandbox, partition contamination checks, temperature scaling, reliability bins, exact binomial bounds, and bootstrap CIs. |
| `quality_engine.conversation` | `Scenario`, `Turn`, `simulate`, `Transcript`, `check_transcript` | Scripted multi-turn user with exact checks for completion, repeated questions and effects. No model. |
| `quality_engine.judging` | `Question`, `label_sheet`, `read_sheets`, `JudgeLabel`, `JudgeVerdict`, `Requirements`, `audit_judge` | Blinded two-person labels and a per-criterion audit of a semantic judge. Constructed labels never qualify one. |
| `quality_engine.synthesis` | `search`, `CorpusDocument`, `synthesize_rag_suite` | Bounded parallel transfer counterfactual search and evidence-first four-stratum RAG suite synthesis. |
| `quality_engine.review` & `quality_engine.field` | `RUBRIC`, `review`, `Snapshot`, `Incident`, `IncidentTracker`, `Frame`, `Pair`, `assess` | Nine-criterion sampling, 5-layer read-only RCA validation, multi-run incident clustering/recurrence/closure, and design-based prevalence. |
| `quality_engine.drafts` & `quality_engine.optimizer` | `HarvestLedger`, `harvest`, `Trial`, `validate_trials`, `search`, `Approval`, `Simulation`, `propose` | Deduplicated failure harvesting, split isolation, optional GEPA grouped scoring, and staged rollout simulation. |
| `quality_engine.providers` & `quality_engine.cloud_probe` | `Bedrock`, `AzureFoundry`, `VertexAI`, `raven`, `Permit`, `probe` | Caller-owned native adapters (no mandatory gateway) with approved deployment allowlists and one-shot synthetic probes. |
| `quality_engine.mcp_server` | `create_mcp_app`, `app` | Private read-only Streamable HTTP endpoint with signed access tokens and aggregate replay results. |
| `quality_engine.mcp_auth` | `DelegatedGrant`, `McpRequestContext`, `AuthorizationReceipt`, `McpAuthorizationBoundary` | Authenticated MCP resource-audience checks, origin allowlists, revocation, cancellation, and strict delegation narrowing. |
| `quality_engine.decision_plane` | `DecisionClient`, `DecisionGatePolicy`, `evaluate_predicate_gate`, `evaluate_choice_gate`, `handle_gateway_failure`, `create_decision_app` | Inline System 1 routing, tool-risk, and RAG-sufficiency gates with fail-closed defaults for writes. |
| `quality_engine.telemetry` | `build_tracer_provider`, `operation_span`, `SessionTrajectory`, `PhoenixTelemetryAdapter`, `LangfuseTelemetryAdapter`, `GitSnapshotPromptAdapter`, `LangfusePromptAdapter` | OTel GenAI instrumentation, orphan-span completeness checks, bounded trace pagination, and immutable prompt snapshots. |
| `quality_engine.archive` | `Archive` | Partition-scoped content-addressed SQLite evidence store with `expires_at`, `purge_expired()`, and tombstones. |
| `quality_engine.identity`, `service`, `review_server`, `rollout`, `projection`, `notifications`, `recovery`, `metrics` | `Access`, `create_replay_app`, `api`, `migrate`, `Projection`, `Notifications`, `Snapshot`, `recover`, `observe` | Private HTTP replay/review/rollout services (requires `agentostat[server]`), forced PostgreSQL RLS, change feed, leased notices, backup erasure recovery, and Prometheus `/metrics`. |

## Private HTTP endpoints (`agentostat[server]`)

Every `/v1/*` route requires `Authorization: Bearer <at+jwt>` (RS256, 2048+ bit key, `<=900s` lifetime, matching audience/region/capability) and `Content-Type: application/json`, and returns `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, and `Referrer-Policy: no-referrer`.

- **Replay service** (`quality_engine.identity:app`): `POST /v1/replay`, `GET /livez`, `GET /readyz`, optional `GET /metrics` (separate bearer token file).
- **Review & release ledger service** (`quality_engine.review_server:app`): `POST /v1/submit`, `POST /v1/review`, `POST /v1/read`, `POST /v1/erase`, `POST /v1/export`, `POST /v1/nominate`, `POST /v1/approve`, `POST /v1/advance`, `POST /v1/inspect`, `POST /v1/rollback`, `GET /livez`, `GET /readyz`, optional `GET /metrics`.

See [server.md](server.md) for the exact request/response schemas and operator deployment rules.

## MCP replay resource

Run the server extra behind a private TLS ingress. Use a separate policy file with the same format as the replay HTTP service. Set its audience to the exact HTTPS resource URL ending in /mcp. Set AGENTOSTAT_MCP_RESOURCE to that URL, AGENTOSTAT_REGION to the policy region and AGENTOSTAT_POLICY_FILE to the mounted policy. AGENTOSTAT_MCP_ORIGINS is an optional space-separated list of trusted browser origins. By default requests with an Origin header are denied. Keep access logging and body capture off.

```powershell
uv run --offline --no-sync uvicorn quality_engine.mcp_server:app --factory --host 127.0.0.1 --port 8082 --no-access-log
```

Route both /mcp and /.well-known/oauth-protected-resource/mcp. Use an external authorization server to issue short-lived access tokens with agentostat.replay scope for this resource. The operator policy must also grant replay to the subject and client. Key and revocation changes take effect on reread. Restart after an intentional issuer or audience change.

The single tool agentostat_replay accepts one case object under arguments.case. It rejects foreign partitions, restricted events and external references. The result contains counts, suite digest and authorization digest. A failed replay is a successful tool invocation with failed checks. Treat the two digests as sensitive correlation data. The endpoint does no tool execution, token forwarding, long-running work or mutation. Host-created delegation grants are trusted policy objects and are never accepted as request input.

The Python MCP 2.3.0 test client exercises the [2026-07-28 request metadata and discovery protocol](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http) and the [2025-11-25 handshake](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports). This implementation uses JSON responses only. It has no SSE subscription, OAuth issuer or persisted MCP sessions. Validate ingress, external tokens and origin policy on the intended deployment before allowing traffic.

## Incident evidence

IncidentTracker.verify_diagnosis now takes the cluster, original case, fresh rerun and keyword receipt from an authorized harvest. A digest alone is insufficient. Replaying a different run with identical failed checks establishes reproduction of the symptom. The proposed causal mechanism remains a hypothesis. The host authenticates the reviewer and provides the authorized receipt. The in-memory tracker rejects changed operation identities on redelivery and retains an ingestion gap until reconcile_ingestion receives a complete audit covering the known failures. The acceptance example shows a later recurrence reopening the incident after a passing correction.

### Diagnosis evidence

The host constructs `review.Snapshot` with an explicit partition tuple (tenant, project, environment), approved source files by fault layer, versioned document IDs and trace/span ID pairs. Authorize the snapshot before making it available. Every event must match the case scope and deployment. An upstream reference must resolve to exactly one trace. A knowledge reference must be present in both the approved snapshot and a retrieval event. A validated anchor establishes evidence location only.

## Generation budgets

The native adapters request 512 output tokens by default, with explicit limits from 1 to 4096. They reject reported output above the requested limit. The Vertex adapter counts [additional thinking tokens](https://cloud.google.com/vertex-ai/generative-ai/docs/reference/rest/v1/GenerateContentResponse) separately and applies the local acceptance limit to the sum. A rejected response may already have incurred charges. Keep a conservative pre-call reservation and reconcile actual billing. The [sandbox probe](cloud-sandbox.md) also requires a shared budget_id for permits in the same spending window.
