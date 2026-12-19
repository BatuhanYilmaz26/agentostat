# Release plan and integration choices

Reviewed 19 December 2026. Use [execution evidence](verification.md) to check implementation status. These are engineering decisions and qualification tests. A vendor link identifies the upstream contract only.

## Delivery sequence

1. **Portable proof (6.0, 9.4a/h).** Run a redacted failure through JSONL, a constrained OTLP JSON projection and two languages. Keep case identity stable across candidate runs. Reject missing checks, ambiguous inputs and contradictory receipts. Publish CI comparisons with a reproducible CLI and bounded archives.
2. **Development evaluation (6.1–3).** Generate isolated counterexamples against an independent state oracle, split source families before synthesis, and separate retrieval from answer failure. Pair each safety failure with a benign control and report unknown outcomes.
3. **Field review (7, P1/P3).** Review one authorized partition at a time. Combine mandatory alerts and random sampling. Preserve inclusion probabilities, disagreement, immutable revision anchors and exposure. Establish read-only import before enabling a remote evaluator.
4. **Operations (8, P2/P4/P5).** Give one scheduler ownership of each job. Keep network I/O in activities, treat retries as deliveries of the same intent and bound attempts, cost and retention. Use isolated synthetic data until identity, reconciliation and privacy drills pass.
5. **Improvement (9, P6).** Convert independently confirmed failures to development cases, compare a manual candidate and search under equal budgets, then run one frozen evaluation. Emit a draft. The host owns split-duty approval, shadow, canary, rollback and receipts. See [evaluation](evaluation.md), [production gates](production.md) and [connector qualifications](enterprise-integrations.md).

## One shared seam

The host persists policy decisions, versioned citations and authoritative effects in its own transaction with an outbox. The regional reader reconciles redacted traces against that outbox. A missing trace is a coverage gap. No collector, workflow or judge participates in the interactive request. Record deployment and provider separately, including failed attempts. Use a distinct project per region within a tenant. A scope tag cannot authenticate a caller.

Keep one Python distribution, `agentostat`, importing `quality_engine`. The current core also installs FastAPI, Uvicorn, httpx and OTel. A JSONL producer needs none of those dependencies. Preserve the existing optional examples. Use a shared [OTLP wire format](https://opentelemetry.io/docs/specs/otlp/) with explicit application evidence before investing in independent SDKs.

| Candidate producer | Adapter acceptance test |
| --- | --- |
| [LangGraph](https://docs.langchain.com/oss/python/langgraph/interrupts) | Capture the interrupt and every resume. Re-execution before an interrupt must produce one effect. |
| [OpenAI Agents SDK](https://openai.github.io/openai-agents-python/tracing) | Disable sensitive tracing. Map handoffs and tools to host-owned IDs, including cancelled runs. |
| [Microsoft Agent Framework](https://learn.microsoft.com/en-us/agent-framework/agents/observability) | Project .NET and Python spans to the same cases. Compare delegated and parent permissions. |
| [Google ADK](https://google.github.io/adk-docs/api-reference/java/com/google/adk/telemetry/Tracing.html) | Retain invocation and branch IDs. Rejoin resumed function responses against durable receipts. |
| [LlamaIndex](https://docs.llamaindex.ai/en/stable/api_reference/instrumentation) | Instrument retrieval and postprocessors separately. Require the exact indexed version after rerank. |
| [Haystack](https://docs.haystack.deepset.ai/docs/tracing) | Carry pipeline branch and component IDs. Prove a missing retriever cannot become an empty successful answer. |
| [CrewAI](https://docs.crewai.com/v1.15.44/en/telemetry) | Use explicit task events. Distinguish anonymous telemetry, tracing and the actual final tool receipt. |
| [Vercel AI SDK](https://ai-sdk.dev/docs/ai-sdk-core/telemetry) | Turn off input and output recording. Handle disconnect before stream finish and late tool results. |
| [Amazon Bedrock AgentCore](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/observability-configure.html) | Reconcile sampled spans with an unsampled regional operation ledger and actual inference profile. |
| [Vertex AI Agent Engine](https://docs.cloud.google.com/agent-builder/agent-engine/manage/tracing) | Check region, exporter IAM, session scope and trace loss under sampling. |
| [Spring AI](https://docs.spring.io/spring-ai/reference/observability/index.html) | Bridge Micrometer observations and trace IDs. Keep long-lived business IDs outside metric labels. |

## Cost and quality decisions

Prefer deterministic receipt checks for every available run. Test [Raven-1](https://www.langchain.com/blog/raven-1-evaluating-agent-trajectories) asynchronously for ambiguous trajectories only after approving the destination. Its [long-context design](https://www.langchain.com/blog/how-we-built-raven-1-million-token-trajectories) supports multiple questions and evidence localization. Measure evidence recall on long, conflicting histories, including missed middle steps. A model citation must resolve to the original event. Keep answers advisory and abstain on partial traces. Compare one grouped request with independent reviews by cost per confirmed finding, disagreement and missed high-risk events.

For retrieval hosts, benchmark [Parse 5.1](https://docs.cohere.com/changelog/parse-v5-1) against native extraction and a local OCR baseline on identical authorized pages. Pin page, parser and corpus revision in the source manifest. Require improvement in field accuracy and supported answers after accounting for extra storage and review.

Use [Pydantic Evals](https://pydantic.dev/docs/ai/evals/evaluators/span-based/) for optional host span assertions. Keep causal checks independent. [GEPA grouped scoring](https://github.com/gepa-ai/gepa/blob/54f5a0c55c8a801147888d5022199da81b9a5632/src/gepa/optimize_anything.py) is a separate experiment. Count every pair, retry and reflection call, even when the provider bills a batch.

## Version review

The lock records FastAPI 0.165.0, Pydantic 2.14.4, HTTPX 0.29.0, OTel SDK 1.46.1, Uvicorn 0.55.0, asyncpg 0.32.0 and pgvector Python 0.5.1. Evaluate [FastAPI release changes](https://github.com/fastapi/fastapi/releases) with disconnect, lifespan and schema tests before changing the lock. The transactional example uses LangGraph 1.3.0, temporalio 1.38.0, temporalio-langgraph 1.0.0, FastMCP 4.2.7 and PydanticAI slim 2.80.0. The latter includes the [MCP App credential fix](https://github.com/pydantic/pydantic-ai/security/advisories/GHSA-h696-j8vf-685g). Keep credentials out of arguments. [FastMCP 4.2.10](https://github.com/PrefectHQ/fastmcp/releases/tag/v4.2.10) documents further security fixes including OpenAPI parameter handling. Quarantine this optional stack from untrusted input pending review of those fixes and the [orjson findings](verification.md#dependency-review). No dependency upgrade is implied.
