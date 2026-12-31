# Agentostat changes

## Unreleased · 0.1.0 development line

The repository is available under [MIT](LICENSE). No package index publication is implied. See the [verification ledger](docs/verification.md) for what has run.

### Ambient agent

- Added [`agentostat watch`](docs/ambient.md): an OTLP receiver and Phoenix/Langfuse poller that finds problems, groups them into incidents, tests bounded fixes with the host's own check, applies them or waits for approval, and undoes changes that make failures more frequent. `demo`, `init`, `scan`, `status`, `show`, `approve`, `decline`, `rollback` and `ignore` complete the command line.
- Added the `agentostat` import package with `Observer` for applications without tracing and `config_path` for files the agent may stage.
- Added an OTLP logs endpoint for `gen_ai.evaluation.result` events, so RAGAS, DeepEval or any other evaluator can [send scores later](docs/ambient.md#use-scores-from-other-evaluators) from its own process. Added maximum scores and a finding for evaluators that return no result.
- The optional model review now sees earlier turns of the same conversation and tenant.
- Changes are limited to operator-listed targets. `auto_apply` is off by default, and text changes always need a person.

### Evaluation

- Added [multi-turn conversation checks](docs/evaluation.md#conversations) with a scripted user, and semantic checks with `LLMJudge` that include correct citations next to wrong facts.
- Added a [judge audit](docs/evaluation.md#check-the-judge) against blinded labels from two people.

### Fixes

- A failing evaluator label without a number was ignored when a minimum score was configured for that evaluator.
- A late span no longer repeats or erases a model review of unchanged content.

- Spans that carry conversation or tenant only on the root are now grouped with their trace. Previously one run could split into several sessions and be reported as incomplete.
- The Langfuse adapter now requests and maps model, token usage and environment. These fields were silently missing.
- `replay`, `compare` and `import-otel` name the line, field and reason of an input error. Exit codes are unchanged.
- Policy retrieval spans report the number of documents without content capture.

### Migration notes for source users

- Build [diagnosis snapshots](docs/api-reference.md#diagnosis-evidence) with the deployment partition and approved trace/span pairs. Pass the original failure, fresh rerun and a matching harvest receipt to `IncidentTracker.verify_diagnosis`. A digest by itself no longer verifies reproduction.
- Treat rejected or missing spans as incomplete evidence. Check the OTLP import diagnostics before deciding a run passed.
- Include a shared `budget_id` for permits in the same [cloud spending window](docs/cloud-sandbox.md). [Temporal schedules](docs/schedules.md) now require the staged approval digest and a shared admission directory.
- Added a [read-only MCP endpoint](docs/api-reference.md#mcp-replay-resource), [multi-partition deletion recovery](docs/server.md), isolated Docker checks, and release bundle verification before registry promotion.

### Replay and evaluation

- Grader replay-engine/0.1.3 adds synthetic invoice field checks and delegation scope checks to replay/v1. Recompute both sides of any comparison using the same grader. Older readers must be upgraded before sending the new event kinds.
- Added exact one-sided binomial safety upper bounds (`safety_upper_bound`), Cohen's kappa (`cohens_kappa`), paired family-level bootstrap confidence intervals (`paired_family_bootstrap`), and advisory calibrated threshold selection (`select_thresholds`) in `quality_engine.evaluation`.
- Added deterministic evidence-first four-stratum RAG suite synthesis (`CorpusDocument`, `synthesize_rag_suite`) in `quality_engine.synthesis`, and multi-run `IncidentTracker` clustering, recurrence, ingestion-gap closure guards, and 5-layer RCA diagnosis verification in `quality_engine.review`.
- Added `import_otel_with_report()` in `quality_engine.replay.otel_importer` to surface OTLP `partialSuccess.rejectedSpans` and incomplete-run diagnostics, plus `SessionTrajectory.is_trace_complete` / `orphan_span_ids()` in `quality_engine.telemetry.otel`.
- The [walkthrough](examples/acceptance.py) writes local reports for synthetic failures, corrections, transfer search, RAG synthesis, statistical uncertainty, incident tracking, MCP delegation, rollout simulation, calibration and retrieval. The baseline intentionally blocks. The last step produces a draft only.
- Harvesting now requires a selected review, known matching revisions, a digest-shaped diagnosis and synthetic evidence. Use the optional partition ledger for durable duplicate detection. Replace split aliases and repeated queries before evaluation.

### Native adapters, security and release engineering

- Added caller-owned, zero-gateway native runtime adapters `AzureFoundry` and `VertexAI` alongside `Bedrock` and `raven()` in `quality_engine.providers` (mock HTTP contract tested; live cloud runs require operator sandbox approval via [cloud-sandbox.md](docs/cloud-sandbox.md)).
- Added framework-independent authenticated MCP and delegation boundary enforcement (`DelegatedGrant`, `McpRequestContext`, `McpAuthorizationBoundary`) in `quality_engine.mcp_auth` enforcing audience binding, origin allowlists, revocation, cancellation, and strict scope narrowing.
- Hardened private HTTP replay/review services (`Content-Type` case-insensitive parsing, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`), added bounded `Projection.pull_all()` drain and SQLite `busy_timeout`, and added hardened multi-stage [deploy/Dockerfile](deploy/Dockerfile) (non-root UID 10001, locked server-only wheel).
- Added [PyPI packaging metadata](pyproject.toml), [full multi-Python Linux CI](.github/workflows/ci.yml) (3.12, 3.13, 3.14 lint, strict mypy, pytest matrix, server `uv audit`, and isolated clean wheel installs), [manual Trusted Publishing release workflow](.github/workflows/release.yml) for TestPyPI/PyPI with SBOM and artifact attestations, [manual testing guide](docs/manual-testing.md), and [API reference](docs/api-reference.md).

### Private operation

- Review services enforce scoped access and store blind ballots, stage receipts and deletion events. Use the [restore drill](docs/server.md#restore-an-older-backup-without-resurrecting-erased-reviews) before returning a recovered database to service. Refresh reporting projections before activating notification delivery.
- A [local archive migration](docs/production.md#synthetic-archive-retention) adds optional deadlines. Stop old writers before upgrading. Existing synthetic rows have no automatic expiry.
- The [synthetic host](docs/production.md#synthetic-host-recovery) requires paired stores and explicit partitions. Reconcile any earlier fixtures separately before starting a new directory.
- Bounded workers recheck expiry and cancellation before saving. Metrics require a separate credential. No public ingress or vendor account is created.

### Compatibility

| Surface | Evidence and limits |
| --- | --- |
| Python | Declared minimum 3.12. Full offline test suite, strict typing, and clean isolated server-wheel installations pass across Python 3.12, 3.13, and 3.14 on Linux CI and locally on Windows |
| CI on Linux | Standard-library evidence contracts plus full multi-Python (3.12/3.13/3.14) lint, strict mypy, pytest, server-only `uv audit`, and isolated wheel/CLI verification |
| Server extra | Signed access, PostgreSQL, metrics, and clean Linux/Windows wheel installs tested. Zero listed advisories in the 41-package server graph |
| Optional labs | Synthetic data only. Keep the affected CX dependencies isolated (`orjson 3.13.0` still has 4 advisories with no upstream fix). See [security guidance](SECURITY.md) |
| External adapters | Review each [integration](docs/enterprise-integrations.md) for its measured coverage before adoption |
