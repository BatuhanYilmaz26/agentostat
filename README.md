# Agentostat

**Model- and platform-agnostic Dual-Loop & Tri-System AI Quality Engine for production AI agents and RAG systems.**

Traditional APM and HTTP monitoring stay green while production AI systems silently fail—citing stale knowledge chunks, rounding numbers in tool arguments, skipping required preconditions, dropping user constraints across turns, or missing high-risk escalations while still returning `HTTP 200` within latency budgets.

**Agentostat** closes that gap with a decoupled, framework-agnostic quality control plane covering inline gating, pre-deployment synthetic verification, post-deployment ambient observability & root-cause analysis, and human-gated reflective optimization.

---

## Why *Agentostat*?

The name comes from **allostasis** (Sterling & Eyer, 1988)—a concept from biology meaning **"achieving stability through change."**

- **Homeostasis** reacts to hold a system near a fixed, static setpoint.
- **Allostasis** *anticipates* stress and *adapts the system itself* to stay reliable as conditions shift.

Agentostat applies allostasis to production AI systems:

| Biological Role | Agentostat Subsystem | What It Does |
| :--- | :--- | :--- |
| **Autonomic Reflex** | **1. Real-Time Decision Plane** | Sub-second probabilistic routing, RAG context-sufficiency checks, and fail-closed high-risk tool gates via unified `/v1/decisions` APIs |
| **Anticipation** | **2. Inner Loop (Pre-Deployment)** | Answer-first multi-step tool synthesis (**ToolGrad** over MCP), evidence-first RAG test generation, and span-based CI regression assertions |
| **Continuous Sensing** | **3. Outer Loop (Post-Deployment)** | Out-of-band **Ambient Quality Agent (AQuA)** over OpenTelemetry `gen_ai.*` traces with hybrid triage, cluster verification, and revision-anchored RCA |
| **Adaptation** | **4. Closed-Loop Evolution** | Reflective prompt, rubric, and tool-schema evolution (**GEPA**) gated by holdout evaluations and human Pull Request approval |

---

## What It Grades (Modular Use Cases)

Agentostat evaluates **retrieval quality, tool-call arguments and sequencing, safety gates, multi-agent handoffs, and final responses** across three pluggable profiles:

- **Knowledge & RAG Systems:** Groundedness, citation validity, retrieval misses, abstention on unanswerable queries, and stale or conflicting knowledge-base versions.
- **Tool-Calling & Autonomous MCP Agents:** Exact parameter precision (numbers, IDs, units), precondition verification before writes, blast-radius gating, duplicate non-idempotent mutations, and handoff continuity.
- **Transactional & Customer-Facing Agents:** Policy compliance, approval pauses on high-risk actions, multi-turn constraint retention, and escalation risk detection.

---

## High-Level Architecture

```mermaid
flowchart TD
    subgraph Host["Host Application (Any Framework: AI Agents & RAG Systems)"]
        App["AI Agent / RAG Service"]
        MCP["Streamable HTTP MCP / KB Store"]
        Snap["Immutable Artifact & Prompt Snapshots<br/>(Git / Langfuse Registry)"]
    end

    subgraph S1["1. Real-Time Decision & Routing Plane (Off Temporal)"]
        GW["FastAPI Sidecar + LiteLLM Proxy<br/>(/v1/decisions & Tiered System 2 Router)"]
    end

    subgraph Obs["Observability Boundary (OTLP gen_ai.*)"]
        OTel["OTel Collector<br/>(PII Redaction)"]
        Store["Telemetry Store Adapter<br/>(Phoenix Local / Langfuse Prod)"]
    end

    subgraph Core["Durable Quality Engine Core (PydanticAI + Temporal Workflows)"]
        subgraph Outer["3. Outer Loop (Post-Deployment AQuA)"]
            Triage["Stage 1 Hybrid Triage<br/>(System 1 Filter + Audit Floor)"]
            AQUA["AQuA 5-Stage Pipeline<br/>(Review -> Cluster -> Verify -> Insights)"]
            RCA["Read-Only Revision-Anchored RCA"]
        end

        subgraph Inner["2. Inner Loop (Pre-Deployment Verification)"]
            TG["ToolGrad (MCP) +<br/>Evidence-First RAG Synth"]
            Eval["pydantic-evals<br/>Span-Based CI Harness"]
        end

        subgraph Loop["4. Closed-Loop Evolution"]
            GEPA["Standalone GEPA Optimizer<br/>(Prompts, Rubrics, Tool Docs)"]
            PR["Human-Approved PR / Registry<br/>(Temporal Signal)"]
        end
    end

    App <-->|"Inline Routing & Risk Gates"| GW
    App -->|"Async gen_ai.* Spans"| OTel
    GW -->|"OTel v2 Spans"| OTel
    OTel --> Store

    Store --> Triage --> AQUA --> RCA
    Snap -.->|"Pinned Revision"| RCA

    MCP -.->|"Sandboxed Tools / KB"| TG
    RCA -->|"Defect Seeds & Replays"| TG
    TG --> Eval

    RCA -->|"Failure Diagnostics (ASI)"| GEPA
    GEPA -->|"Candidates"| Eval
    Eval -->|"Holdout Verified"| PR
    PR -.->|"New Revision"| Snap
```

---

## Core Design Principles

- **Framework-Agnostic Core:** `src/quality_engine/` has zero dependency on any host agent framework. Host applications integrate strictly via **HTTP** (inline gates), **OTLP `gen_ai.*`** (async telemetry), and **Streamable HTTP MCP** (sandboxed verification).
- **2-Layer Model Routing:** Application code references **logical capability tiers** (`decision-*`, `system2-fast`, `system2-balanced`, `system2-frontier`) rather than hardcoded vendor strings. Concrete pinned checkpoints and cross-provider fallbacks live exclusively in `configs/litellm_config.yaml`.
- **Privacy-First Telemetry Boundary:** All spans flow through the OpenTelemetry Collector `redaction` processor before reaching trace storage (with optional LiteLLM Presidio guardrails for unstructured NER PII).
- **Cloud- & Storage-Agnostic:** Trace storage and prompt versioning sit behind `TelemetryStoreAdapter` and `PromptRegistryAdapter`—running single-container Arize Phoenix + Git snapshots locally and swapping cleanly to Langfuse, ClickHouse, PostgreSQL, or cloud trace backends in production.
- **Read-Only Autonomy & Human-Gated Mutation:** Production RCA and optimization pipelines never auto-mutate live prompts, tools, or knowledge bases—every candidate change is holdout-verified and approved by humans.

---

## Tech Stack

| Layer | Technologies |
| :--- | :--- |
| **Core Language & Tooling** | Python 3.12+, `uv` (`src/`-layout), Pydantic v2, `pydantic-settings`, Ruff, mypy (`strict`), pytest |
| **Inline Decision & Model Routing** | FastAPI, LiteLLM Proxy (`/v1/decisions`, `/v1/systemone`, `/v1/chat/completions`, OTel v2) |
| **Quality Engine Internals** | PydanticAI, Temporal (`temporalio` durable execution & Signals), `pydantic-evals`, standalone `gepa` |
| **Observability & Prompt Versioning** | OpenTelemetry GenAI (`gen_ai.*`), OTel Collector Contrib (PII redaction), Arize Phoenix (local) / Langfuse (prod) |
| **Storage & Tool Sandboxing** | PostgreSQL 17 + `pgvector` (hybrid vector + BM25), FastMCP (Streamable HTTP) |
| **Reference Host Apps (`examples/`)** | **App A:** LangGraph + PydanticAI + Temporal (`temporalio-langgraph`) · **App B:** Lightweight PydanticAI + FastAPI RAG Service |

---

## Local Quickstart

### Prerequisites
- Python **3.12+** and [`uv`](https://docs.astral.sh/uv/)
- Docker Desktop (Compose v2+)

### 1. Install Dependencies
```bash
git clone https://github.com/BatuhanYilmaz26/agentostat.git
cd agentostat
uv sync --extra dev
```

### 2. Configure Environment
```bash
cp .env.example .env
```
*(All 5 local infrastructure services run without cloud accounts. Add an `OPENROUTER_API_KEY` or direct provider keys in `.env` when running live model calls.)*

### 3. Start Local Infrastructure
```bash
docker compose up -d
docker compose ps
```

| Service | Local Endpoint | Role |
| :--- | :--- | :--- |
| **Arize Phoenix UI** | http://localhost:6006 | Local OTel `gen_ai.*` trace & span inspection |
| **Temporal Web UI** | http://localhost:8233 | Durable workflow executions, retries, and Signals |
| **LiteLLM Proxy** | http://localhost:4000 | Unified `/v1/decisions` & tiered System 2 router |
| **OTel Collector** | `localhost:4317` (gRPC) / `4318` (HTTP) | OTLP ingest + PII redaction pipeline |
| **PostgreSQL + `pgvector`** | `localhost:5432` | Relational state & hybrid RAG vector store |

### 4. Run Quality Checks & Tests
```bash
uv run ruff check src tests
uv run mypy src tests
uv run pytest -v
```

### 5. Run the Decision Sidecar *(Optional)*
```bash
uv run uvicorn quality_engine.decision_plane.app:app --port 8001
```
*(Exposes `GET /healthz`, `POST /v1/gate/route`, `POST /v1/gate/tool`, and `POST /v1/gate/rag`.)*

---

## Repository Layout

```text
agentostat/
├── configs/
│   ├── litellm_config.yaml         # Pinned System 1 & tiered System 2 router + fallbacks
│   ├── otel_collector_config.yaml  # OTLP ingest, PII redaction, exporter-level batching
│   └── goal.md                     # Plain-English AQuA quality invariants & Ignore rules
├── docker-compose.yml              # 5-service local stack (Postgres, Phoenix, OTel, LiteLLM, Temporal)
├── src/quality_engine/             # Framework-agnostic core engine
│   ├── config.py                   # Fail-fast router-backed pydantic-settings
│   ├── schemas/                    # Canonical Pydantic v2 contracts (context, decisions, insights/RCA)
│   ├── decision_plane/             # LiteLLM /v1/decisions client, 3-band calibrated gates & FastAPI sidecar
│   └── telemetry/                  # OTel gen_ai.* helpers, Phoenix/Langfuse v4 trace stores & prompt registries
├── tests/
│   └── unit/                       # Offline unit & ASGI tests (schemas, decision plane, telemetry)
└── examples/                       # (Planned, Phase 5) LangGraph+Temporal agent & PydanticAI RAG apps
```

---

## Roadmap & Build Status

- [x] **Phase 1:** Project bootstrap (`uv`), fail-fast router-backed settings, LiteLLM 2-layer routing, OTel PII-redaction collector, AQuA `goal.md`, and 5-service Docker Compose stack
- [x] **Phase 2:** Canonical Pydantic v2 contracts (Context, Retrieval, Tools, Decisions, Insights, RCA) + unit tests
- [x] **Phase 3:** Subsystem 1 — Unified `/v1/decisions` client, calibrated 3-band risk gates (`fail_closed`/`fail_open`), FastAPI Decision Sidecar + ASGI test suite
- [x] **Phase 4:** OTel `gen_ai.*` instrumentation, `SessionTrajectory` normalizer, `TelemetryStoreAdapter` (Phoenix/Langfuse v4), and `PromptRegistryAdapter` (Git Snapshots/Langfuse TTL cache) + unit tests
- [ ] **Phase 5:** Dual Reference Host Apps (LangGraph+PydanticAI+Temporal transactional agent & PydanticAI RAG service)
- [ ] **Phase 6:** Subsystem 2 — Inner Loop (ToolGrad over MCP, Evidence-First RAG synthesis, `pydantic-evals` span CI)
- [ ] **Phase 7:** Subsystem 3 — Outer Loop (Platform-agnostic AQuA 5-stage pipeline & revision-anchored RCA)
- [ ] **Phase 8:** Temporal durable execution layer for Quality Engine pipelines & human-approval Signals
- [ ] **Phase 9:** Subsystem 4 — Closed-loop standalone GEPA optimization, enterprise integration recipes & end-to-end demo

---

## Foundational Research & Standards

Agentostat builds on four open standards and research foundations:

- **ToolGrad** — Answer-first synthetic tool-use trajectory generation with textual gradients (ACL 2026 Findings).
- **Ambient Quality Agent (AQuA)** — Out-of-band 5-stage production quality pipeline with independent cluster verification and revision-anchored RCA (`google/adk-recipes`, Apache-2.0).
- **OpenTelemetry GenAI Semantic Conventions (`gen_ai.*`)** — Vendor-neutral OTLP trace schema for agents, retrieval, and tool execution (`open-telemetry/semantic-conventions-genai`).
- **GEPA** — Genetic-Pareto reflective prompt and artifact optimization (`gepa-ai/gepa`, ICLR 2026).
