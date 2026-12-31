# Agentostat

**An ambient quality agent for LLM applications. It watches the traces your app already emits, finds problems, tests a fix with your own checks, and applies it or asks you first.**

```mermaid
flowchart LR
    A[Your LLM app] -->|OpenTelemetry| D[Detect]
    D --> I[Incident]
    I --> F[Propose a bounded fix]
    F --> C[Run your check on a staged copy]
    C -->|allowed by your policy| P[Apply]
    C -->|anything else| H[Ask a person]
    H -->|approved| P
    P --> M[Compare failure rates]
    M -->|better| K[Keep]
    M -->|worse| U[Undo]
```

It runs beside the application, never in the request path. It works with any framework or model that exports OpenTelemetry GenAI, OpenInference or OpenLLMetry spans, and it can poll Phoenix or Langfuse. Detection uses deterministic rules and needs no model or API key.

## Quickstart

You need Python 3.12+, [uv](https://docs.astral.sh/uv/) and a checkout of this repository.

```powershell
uv sync --locked
```

Watch it find, fix and undo problems in a simulated application:

```powershell
uv run --no-sync agentostat demo
```

Then watch your own application. `init` writes a commented configuration file and `watch` prints a console link.

```powershell
uv run --no-sync agentostat init
```

```powershell
uv run --no-sync agentostat watch
```

```powershell
$env:OTEL_EXPORTER_OTLP_ENDPOINT = "http://127.0.0.1:4319"
```

No tracing yet? `from agentostat import Observer` records runs, searches, model calls and tools in a few lines. The [ambient agent guide](docs/ambient.md) covers both paths, every setting and how to write your own detector.

## What it does and does not do

- **Finds** failed and repeated tool calls, answers given after an empty search, cut-off or blocked output, slow or expensive runs, tools that ran without approval, failed evaluations, and versions that fail more often than the one before. You can add rules in plain Python.
- **Fixes** only the values and prompts you list, within the limits you set. Automatic changes are off by default. Prompt edits, model suggestions and untested changes always wait for a person.
- **Checks its own work** by comparing real failure rates before and after, and undoes a change that made things worse.
- **Keeps content out.** Prompts, answers and tool arguments are dropped on arrival unless you turn capture on.
- **Does not** notice a fluent wrong answer unless an [evaluator score](docs/ambient.md#use-scores-from-other-evaluators), user rating or the optional model review points to it. It never edits code or permissions.

The name comes from *allostasis*, achieving stability through change. This is a pre-release tested with synthetic data. It has not run against a production application, and no package is published yet. See [what has been verified](docs/verification.md).

## What else is in the box

The ambient agent sits on a set of tools that also work alone.

| Part | Use it to | Start here |
| --- | --- | --- |
| Evidence replay | Turn one failure into a regression test and block it in CI | [Replay your own cases](#replay-your-own-synthetic-cases) |
| Review and evaluation | Test whole conversations, sample runs for people, check judges against human labels | [Evaluation protocol](docs/evaluation.md) |
| Decision sidecar | Gate routing, tools and retrieval inside the request | [How the examples work](#how-the-examples-work) |
| Private services | Authenticated multi-reviewer approval on PostgreSQL | [Private services](docs/server.md) |

## Test the replay tools

Run the [offline acceptance walkthrough](examples/acceptance.py) from a checkout with the locked development environment. The command creates a new run under artifacts. It does not start Docker, contact a provider or modify an existing report.

```powershell
uv run --offline --no-sync python -m examples.acceptance
```

Open the printed folder. Start with comparison.md to see a superseded citation fail and a corrected lookup pass. Then inspect summary.json for causal span failures, retrieval diagnostics, held-out search results and output hashes. baseline.xml and candidate.xml are the corresponding JUnit reports. A blocked baseline is expected. Open workloads.json to inspect the two [invoice and delegation fixes](docs/evaluation.md#invoice-and-delegation-replay). The optimizer can produce a draft only.

| If you want to test | Use |
| --- | --- |
| Ambient agent setup, detectors and policy | [Ambient agent guide](docs/ambient.md) |
| Complete step-by-step manual walkthrough | [Manual testing guide](docs/manual-testing.md) |
| CLI subcommands, Python modules and HTTP routes | [API and CLI reference](docs/api-reference.md) |
| Read-only MCP replay with scoped access tokens | [MCP resource](docs/api-reference.md#mcp-replay-resource) |
| Review grants, two independent reviewers and deletion | [Private services](docs/server.md) |
| Background runs, worker recovery and stopping jobs | [Temporal operations](docs/schedules.md) |
| Cloud credentials and a cost-bounded test plan | [Three-cloud setup](docs/cloud-sandbox.md) |
| Kubernetes networking, container build, probes and rollback | [Deployment recipe](docs/deployment.md) and [server Dockerfile](deploy/Dockerfile) |
| Measured results and open release requirements | [Verification ledger](docs/verification.md) |

## Try the local walkthrough

From this checkout with an existing Python environment, run the synthetic example. No services or API keys are needed.

```powershell
uv run --offline --no-sync python -m examples.draft_review
```

Open the printed folder under `artifacts`. The [example](examples/draft_review.py) detects a superseded policy citation, validates a source line, reruns the faulty lookup, and compares two retrieval strategies on three independent synthetic families. Inspect `draft.json` for the hypothesis, evidence IDs, reviewer simulation, evaluation counts and proposed change. Replay `baseline.jsonl` and `candidate.jsonl` individually to see the failure and fix. The [SQLite archive](src/quality_engine/archive.py) reconciles three synthetic runs (original failure, reproduction and corrected lookup). A draft grants no authority. The [approval tests](tests/unit/test_drafts.py) simulate stale and expired approval, shadow evaluation, canary and rollback selection.

For durable local processing, the [Temporal example](examples/quality_jobs.py) offers bounded review, sandbox synthesis and comparison activities with per-partition input directories. The [integration test](tests/integration/test_quality_jobs.py) starts a worker, runs one job and replays its history. [Scheduling](docs/schedules.md) is opt-in. The example uses synthetic records and a local SQLite result store.

## Catch a false build claim

From a checkout with Python 3.12 or newer, run the [standalone evidence check](docs/contracts/README.md). It uses only the standard library.

```powershell
python docs/contracts/check_examples.py
```

The agent claims success after its build failed. The checker points to the failed receipt and the claim. It also catches a pass on the wrong revision and marks a truncated run inconclusive. The self-test succeeds when all eight expected outcomes match, including the deliberate failures. This is a runnable design example for the replay CLI.

## Replay your own synthetic cases

Use the installed environment from the repository root. Start in an empty output directory. The importer refuses to overwrite an existing file.

```powershell
New-Item -ItemType Directory -Force artifacts
uv run --offline --no-sync python -m examples.plain_python_replay --otel | Set-Content -Encoding ascii artifacts/spans.json
uv run --offline --no-sync python -m quality_engine.replay.cli import-otel artifacts/spans.json --output artifacts/run.jsonl
uv run --offline --no-sync python -m quality_engine.replay.cli replay artifacts/run.jsonl --output artifacts/report.json --junit artifacts/report.xml
node examples/producer.ts | Set-Content -Encoding ascii artifacts/node.jsonl
uv run --offline --no-sync python -m quality_engine.replay.cli replay artifacts/node.jsonl --output artifacts/node.json
uv run --offline --no-sync python -m quality_engine.replay.cli compare artifacts/report.json artifacts/node.json --markdown artifacts/diff.md
```

The optional Node example uses built-in TypeScript support (tested on Node 26). Both producers should pass the same receipt check. Replay or compare returns 1 for a blocked result and 2 for invalid input. The eight-case fixture deliberately blocks. Compare matched cases from one partition only. Regenerate older reports without a partition digest before comparing. The single candidate fixture cannot replace an eight-case suite. Treat reports as trusted CI artifacts. The digest checks consistency, with no authentication of the producer.

The [OTLP JSON importer](src/quality_engine/replay/otel_importer.py) accepts one bounded export up to 8 MiB. Emit one span per event with a unique nonzero trace/span pair. Set the string attribute `agentostat.event` to a JSON object with `case_id`, `payload_version`, `expected_events`, `terminal_state`, `revisions` and `event` as in the [producer](examples/plain_python_replay.py). Use one independent case and run per execution. Include a stable intent across attempts. A complete run requires contiguous positions up to the declared count. Missing required claim records can invalidate the file. Reconcile entire missing runs against an external manifest.

Use only synthetic or pre-redacted opaque identifiers. Other span attributes are discarded. The importer cannot detect personal data encoded in IDs or derive business facts from arbitrary GenAI spans. It never fetches references. Inspect the [portable schema](src/quality_engine/schemas/replay.py) for limits and [Node example](examples/producer.ts) for direct JSONL.

See [causal evaluation](docs/evaluation.md#causal-span-gate) for the in-memory trace gate and [conversations](docs/evaluation.md#conversations) for multi-turn checks.

## Sample a review queue

```powershell
uv run --offline --no-sync python -m quality_engine.replay.cli review docs/contracts/candidate.jsonl --seed 42 --floor 1
```

A successful export returns 0 even when the queue contains failures. Use replay and compare for CI. Keep run IDs unique. Supply a fraction between 2⁻⁵³ and 1 inclusive for the random cohort. Failures and incomplete checks are always selected. The optional `--labels` JSON maps case IDs to lists of `reviewer`, `criterion`, `event_id` and Boolean `passed` records. See [the nine criteria](src/quality_engine/review.py). Unresolved judgments remain unknown. Two different reviewer IDs cannot establish independence by themselves. Supply the number of absent runs via `--missing`. Estimates assume a complete sampling frame, independently chosen seed and complete selected outcomes.

For checks against a complete host manifest, use the [stratified field audit](docs/evaluation.md#stratified-field-audit).

## Compare four retrieval methods

Use Python 3.12+ and uv from a Git checkout. The development run was on Python 3.14. For the retrieval experiment, only the RAG group is needed. No Docker, model weights, API keys or cloud account are required after setup.

```powershell
uv sync --locked --group rag-lab
uv run --no-sync python -m examples.evaluate
```

[The evaluation set](examples/evaluate.py) uses 15 questions and four eligible [active policies](examples/rag_service_pydantic_ai/retriever.py). Hybrid ranking fuses BM25 and signed feature hashing. The vector baseline uses positive cosine scores from the same hash vectors. The reranker orders hybrid candidates by shared adjacent word pairs. All return at most two documents. The hash vectors have no learned semantics.

| Regression check | BM25 | Hybrid | Vector | Reranked |
| --- | ---: | ---: | ---: | ---: |
| Required documents found across eight answerable questions | 10/10 | 10/10 | 9/10 | 10/10 |
| Unrelated queries returning no documents | 4/4 | 4/4 | 0/4 | 4/4 |
| Unanswerable questions with word overlap returning candidates | 3/3 | 3/3 | 3/3 | 3/3 |
| Exact matches when citing every result | 8/15 | 8/15 | 2/15 | 8/15 |

**Start with BM25 for this fixture.** Neither hybrid nor reranking improved recall or exact matches. The third row is diagnostic and excluded from the pass count. For example, “Does priority support include video calls?” retrieves the SLA policy. It specifies response time but says nothing about video. This is why the service asks a separate sufficiency question before generation. Checking a citation ID alone cannot establish that the answer follows from the document.

## How the examples work

```mermaid
flowchart LR
    Q[Policy question] --> R[Retrieve active policies]
    R --> S[FastAPI decision sidecar]
    C[Refund request] --> L[LangGraph planner and order lookup]
    L --> S
    S --> D[LiteLLM decisions]
    D --> S
    S -->|Sufficient| A[Generate and check citations]
    S -->|Insufficient or unavailable| X[Abstain or pause]
    S -->|Review| H[Temporal approval]
    S -->|Allowed| M[MCP sandbox]
    H -->|Approved| M
    R -.-> O[OTel collector]
    M -.-> O
    O --> P[Phoenix]
```

- **[Decision sidecar](src/quality_engine/decision_plane/app.py)** exposes route, tool and RAG gates. It sends typed questions to the [LiteLLM Decisions API](https://docs.litellm.ai/docs/decisions). It validates names, types and probability distributions before applying policy. Routing can fall back to a default tier. A failed tool check pauses for review, and a failed sufficiency check prevents generation.
- **[Refund workflow](examples/cx_agent_langgraph_temporal/graph.py)** uses PydanticAI to draft an action, LangGraph to branch and [Temporal](https://docs.temporal.io/develop/python/integrations/langgraph) to resume after a worker stops. The fixture accepts an explicit request such as `Refund $49.95 on O-7781`. The sandbox checks ownership, status, delivery window, exact cents and approval. It returns the original receipt on a retry and rejects a different payload under the same key.
- **[Policy service](examples/rag_service_pydantic_ai/app.py)** uses FastAPI and PydanticAI. The memory backend uses BM25. PostgreSQL uses pgvector and [full-text cover density ranking](https://www.postgresql.org/docs/17/textsearch-controls.html#TEXTSEARCH-RANKING). Both filter stale evidence before synthesis. A reranker can reorder the candidate pool. It cannot introduce new documents.
- **[Telemetry and prompts](src/quality_engine/telemetry)** group spans by tenant and conversation. Mixed revisions remain visible per span. Full Git commit IDs read committed blobs. Local staging writes content-addressed candidates. Phoenix has a local round-trip test. Langfuse adapters have mocked HTTP tests.

## Run the checks

**Dependency caveat.** The checkout-only `cx-lab` group currently pulls in `orjson 3.13.0` with [open advisories](docs/verification.md#dependency-review). Keep that example isolated and use trusted synthetic inputs. The core and retrieval experiment can run without this group.

The following full-suite setup includes both example hosts. The tests inject deterministic model outputs and HTTP failures. They exercise FastAPI, PydanticAI, LangGraph, MCP and OpenTelemetry without paid inference.

```powershell
uv sync --locked --group checks --group evaluation-lab --group rag-lab --group cx-lab --extra server
uv run --no-sync ruff format --check src examples tests docs/contracts
uv run --no-sync ruff check src examples tests docs/contracts
uv run --no-sync mypy src examples tests docs/contracts
uv run --no-sync python docs/contracts/check_examples.py
uv run --no-sync python docs/contracts/test_examples.py
uv run --no-sync python -m pytest -q
```

### Optional local integration lab

For a self-cleaning test run alongside other applications, use the [isolated stack harness](docs/manual-testing.md#6-optional-local-docker-integration-stack) with existing cached images. It discovers temporary loopback ports and exercises restore and load checks.

```powershell
uv run --offline --no-sync python -m examples.stack_check --full --load
```

For interactive inspection, use a disposable local stack with ports 4000, 4317, 4318, 5432, 6006, 7233 and 8233 available. The integration checks write fixture policies to the local database. Use an empty environment for provider keys. The checks use a synthetic approval, an HTTP MCP server on a temporary loopback port and a simulated gateway outage.

```powershell
docker compose -p agentostat-lab up -d
docker compose -p agentostat-lab ps
$env:AGENTOSTAT_LOCAL_STACK = "1"
uv run --no-sync python -m pytest -q tests/integration
Remove-Item Env:AGENTOSTAT_LOCAL_STACK
```

Inspect [Phoenix](http://127.0.0.1:6006) and [Temporal](http://127.0.0.1:8233) while the stack is running. Stop the lab with the following command. The named database volumes are retained.

```powershell
docker compose -p agentostat-lab down
```

### HTTP entry points

With the stack running, launch each factory in its own terminal. The sidecar exposes `/healthz`, `/v1/gate/route`, `/v1/gate/tool` and `/v1/gate/rag`. The RAG service exposes `/healthz` and `/v1/rag/query`. Both have interactive documentation at `/docs`.

```powershell
uv run --no-sync uvicorn quality_engine.decision_plane.app:create_decision_app --factory --port 8001
```

```powershell
uv run --no-sync uvicorn examples.rag_service_pydantic_ai.app:create_rag_app --factory --port 8000
```

Live inference requires provider credentials corresponding to [the routing configuration](configs/litellm_config.yaml). Copy [.env.example](.env.example) to a private `.env` before starting Compose if using credentials. OpenRouter requires changing the routes. Set `RAG_BACKEND=postgres` to query the seeded database. The default is in-memory. Health checks establish liveness only.

## Scope and next experiments

The demo trusts host-supplied identity and approval data. The MCP ledger lasts for the server process. The separate [recovery example](examples/durable_sandbox.py) persists synthetic effects across restarts. Keep the services on loopback. Content capture defaults off, and the collector masks selected patterns. No hosted model accuracy, calibration, cost or latency target has been established.

The replay CLI produces JSON and JUnit reports and Markdown comparisons. Hosted provider acceptance, authenticated production writes and a multi-user ambient console remain planned.

| To explore | Start here |
| --- | --- |
| What has actually run | [Verification ledger](docs/verification.md) |
| Workloads, event format and provider boundaries | [Architecture](docs/architecture.md) |
| Delivery plan and framework qualification | [Delivery plan](docs/delivery.md) |
| AWS, Google Cloud and Azure sandbox setup | [Cloud sandbox](docs/cloud-sandbox.md) |
| Direct Amazon Bedrock path and other proposed adapters | [Enterprise integrations](docs/enterprise-integrations.md) |
| Authorization, crash recovery and data isolation | [Production design](docs/production.md) |
| Evaluation, calibration and candidate selection | [Evaluation protocol](docs/evaluation.md) |

## Sharing a reproducer

[Contribution guide](CONTRIBUTING.md) · [Security reporting](SECURITY.md) · [Changes and compatibility](CHANGELOG.md)

Use synthetic examples in issues and pull requests. Replace real identifiers, prompts, tool arguments and provider responses with minimal fixtures. Keep credentials, raw traces and environment files out of the repository. The example database password and gateway key are for the isolated loopback lab only.

## License

Agentostat is available under the [MIT License](LICENSE). Dependencies, models and external services retain their own terms.
