# Enterprise integrations · step 9.4

[Delivery plan and framework qualification](delivery.md)

**Proposed targets, 19 December 2026.** [Current evidence](verification.md) · [Architecture](architecture.md) · [Operational prerequisites](production.md)

Start with one customer workflow. Import a failed agent run, convert it into a regression case, run a candidate against the same rule, and attach the comparison to a pull request. Test the same cases across hosts. A list of products tells us where to investigate compatibility. It says nothing about market share, certification or tested coverage.

## How to read support claims

| Current path | Strongest evidence in this repository | Unverified boundary |
| --- | --- | --- |
| Python, TypeScript, OTLP JSON, HTTP | Local replay parity, OTLP `partialSuccess` diagnostics, signed access tokens and loopback HTTP | Live framework exporters and workload identity |
| SQLite and Temporal | Local archive, triggered schedules, cancellation, history replay and [effect reconciliation](../examples/durable_sandbox.py) | Multi-node operation and an external sink |
| Bedrock, Azure Foundry, Vertex AI and Raven | Caller-owned runtime adapters (`Bedrock`, `AzureFoundry`, `VertexAI`, `raven`) + [cloud probes](cloud-sandbox.md), CLI and HTTP mock contract tests | Live credentials, costs, residency, refusal and model identity |
| Authenticated MCP and delegation | [Read-only MCP replay](api-reference.md#mcp-replay-resource) with signed JWTs, Python MCP 2.3.0 over ASGI, plus [delegation guards](../src/quality_engine/mcp_auth.py) | External issuer, ingress, mutating tools and durable cancellation |
| GEPA and Pydantic Evals | [Synthetic optimization and causal checks](evaluation.md) with the actual libraries | Model-based reflection and independent field labels |
| PydanticAI, LangGraph, Temporal, FastMCP | Local simulated failure and approval recovery, separate [process-loss drill](../tests/unit/test_host_boundary.py) after a synthetic effect committed | Authenticated mutation and reconciliation at a real sink |
| FastAPI, PostgreSQL and pgvector | Forced row policies, scoped review and approval, recovery, reporting sink and deterministic retrieval | Hosted isolation, scale and semantic accuracy |
| OTel Collector and Phoenix | Local trace, orphan-span completeness checks and two redaction patterns | Other exporters and data classes |
| Langfuse trace and prompt readers | Mock HTTP | Actual server version, paging, rate limits and permission boundaries |
| LiteLLM | Local health and injected Decisions responses | Live generation, probability quality, failover and billing |
| Review delivery | [Local queue](server.md#private-review-notifications), leased retries and signed reviewer lookup | Host UI, real destination and receiver deduplication |
| Kubernetes and containers | [Manifest rendering](deployment.md), hardened [server Dockerfile](../deploy/Dockerfile), health probes and offline assertions | Admission, private networking, rollout and rollback in an actual cluster |
| Remaining targets below | Proposed | No live provider acceptance |

Offer **native adapters** where the product must translate provider semantics. Offer **protocol compatibility** for shared wire formats, with named implementations tested separately. Offer **deployment recipes** for infrastructure that runs existing components. Keep the distinction in the README and any marketplace listing.

## Native reference adapters

[Provider module](../src/quality_engine/providers.py) · [synthetic contract tests](../tests/unit/test_providers.py)

- Bedrock accepts a caller-owned regional Runtime client with an explicit approved deployment tuple. The host sets credentials, destination, socket timeouts, retry limits and budget. [Converse](https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_Converse.html) and buffered ConverseStream use text only. The adapter checks input and output via [ApplyGuardrail](https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_ApplyGuardrail.html) and closes the stream on failure. Include both assessment calls in the budget. The generation reports the requested model only. Establish actual deployment provenance separately before using a result for calibration.
- The [LangSmith Raven-1 beta](https://docs.langchain.com/langsmith/trajectory-model-llm-gateway) requires access and explicit US routing approval. Disable it for strict EU data. Supply a dedicated caller-owned HTTPX client and synthetic text only. The supported subset sends 1–10 binary questions. Each evidence quotation must match one original text field at the returned Unicode code point offsets. Missing or unsupported evidence requires review. Scores confer no authority. The adapter does not submit arbitrary stored traces.
- Both paths are opt-in library calls. Tests substitute the network boundary. No cloud account, entitlement, performance, price, quota, regional guarantee or end-to-end live route was verified.

## First production slice · AWS without a gateway

A team already using Bedrock should be able to evaluate runs without rerouting inference. First add a passive importer. Next support optional native generation for replay. Only then consider online checks. Each mode can be disabled independently.

```mermaid
flowchart LR
    App["Customer application"] --> Native["Bedrock Runtime"]
    App --> Collect["Local collector and scrubber"]
    Collect --> Export["Approved evidence in S3"]
    Export --> Worker["Read-only replay worker"]
    Worker --> Checks["Rules and comparison"]
    Worker -.->|optional synthetic generation| Native
    Checks --> CI["CI artifact"]
    App -.->|optional assessment| Guard["ApplyGuardrail"]
    App --> Host["Host policy and authorized executor"]
```

### Implementation recipe

1. **Capture.** Start with redacted spans from a host or [AgentCore observability](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/observability-telemetry.html). Record trace ID, request ID, workflow, step, attempt, operation, region, deployment target, stop reason, usage when returned, and a digest of the tool proposal. Obtain final execution receipts independently. Compare with [AgentCore code evaluators](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/code-based-evaluators.html) on the same fixtures before building duplicate functionality.
2. **Configure a deployment manifest.** Bind logical role to provider, account, approved region, model ID or inference profile, capability set, schema digest, timeout, token and spend bounds, policy revision and permitted data classes. Persist the requested target and observed revision separately. Reject unapproved destinations. A [cross-region profile](https://docs.aws.amazon.com/bedrock/latest/userguide/cross-region-inference.html) requires explicit approval for every possible destination. Use a single approved region if the requirement demands it and the chosen model supports it.
3. **Isolate credentials.** Use temporary workload credentials. Separate importer, inference, assessment and deploy roles. Grant scoped object reads, decryption and report writes only where needed. Restrict the inference role to required resources and actions, including underlying destinations for profiles. No production tool access in the replay account. For private routing verify DNS, endpoint policy and egress using [Bedrock VPC endpoints](https://docs.aws.amazon.com/bedrock/latest/userguide/vpc-interface-endpoints.html).
4. **Generate.** Implement an optional provider behind the generation port. Map system instructions, message blocks, `modelId`, `inferenceConfig` and allowed `toolConfig` to [Converse](https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_Converse.html) with `bedrock:InvokeModel`. Normalize the response message, `stopReason`, usage and request metadata. For [ConverseStream](https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_ConverseStream.html) require `bedrock:InvokeModelWithResponseStream`. Assemble deltas by block index. Discard incomplete tool calls on cancellation, truncation or stream error. Never execute a partial proposal.
5. **Validate.** Negotiate [structured output support](https://docs.aws.amazon.com/bedrock/latest/userguide/structured-output.html) for the exact target. Use `outputConfig.textFormat` or strict tool schemas where supported. Parse again locally. Reject extra keys, ambiguous numbers, invalid units and unknown tools. Correlate each result with its native tool use ID. The host checks authorization, commits once and returns a tool result. Replay supplies recorded or sandbox results only.
6. **Assess content separately.** For independent checks call [ApplyGuardrail](https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_ApplyGuardrail.html) with `bedrock:ApplyGuardrail`, pinned `guardrailIdentifier`, `guardrailVersion`, `source` (`INPUT` or `OUTPUT`) and scoped `content`. On intervention withhold the original, record a minimal category and apply the configured response. Revalidate any transformed content. A non-intervention says nothing about ownership, truth or calibrated risk. Missing mandatory assessment stops release of the protected output.
7. **Choose the gate explicitly.** A fully native setup can use deterministic rules plus mandatory review for ambiguous actions. Use an independently validated classifier if the policy needs probabilities. Keep [LiteLLM Decisions](https://docs.litellm.ai/docs/decisions) as an optional port. Reject configuration that assigns a generation-only target to a probabilistic gate. Do not silently downgrade an existing gate during migration.
8. **Run an isolated canary.** Start with a synthetic claim and a read-only tool. Compare direct and existing routes on identical inputs, fixed concurrency and a capped budget. Save sanitized request IDs, traces, outcomes, errors, token counts, billed units, cold and warm timings. Validate against provider billing later. Roll back by restoring the previous signed manifest. Reconcile any in-flight side effects first.

| AWS conformance test | Expected result |
| --- | --- |
| Gateway disabled and no gateway credentials | Native adapter completes a synthetic request without a gateway call |
| Wrong account, denied IAM permission or disallowed destination | Classified denial, zero fallback to another destination |
| Unsupported schema or tool capability | Explicit configuration rejection or documented validated mode |
| Partial stream, malformed arguments, throttling or timeout | No mutation, bounded retries only for safe operations, record unknown usage |
| Guardrail intervention, assessment outage and allowed benign content | Distinct outcomes, no unassessed protected content released |
| Missing trace segment, duplicate object or mismatched digest | Inconclusive, deduplicated or quarantined respectively |
| Private network and logging inspection | Only approved endpoints and scrubbed metadata visible |
| Same model alias resolves differently | Separate evidence series, calibration invalidated until reviewed |

## Next native stacks

**Microsoft Azure.** Select the [Foundry endpoint family](https://learn.microsoft.com/en-us/azure/foundry/foundry-models/concepts/endpoints) and deployment explicitly. Record resource, deployment, underlying version when observable, API contract and region. Use managed identity with the correct audience and least privilege. Correlate request IDs and [Foundry traces](https://learn.microsoft.com/en-us/azure/foundry/observability/how-to/trace-agent-setup) in Application Insights. Test an expired credential, wrong resource, content filter, deployment change, interrupted stream and disabled public network. Keep Azure OpenAI and project-level agent operations as separate compatibility rows.

**Google Cloud.** Bind project, location, resource and workload identity. Normalize [function calls](https://docs.cloud.google.com/vertex-ai/generative-ai/docs/multimodal/function-calling) and responses without losing provider-specific continuation data or part ordering. Integrate [Agent Engine traces](https://docs.cloud.google.com/agent-builder/agent-engine/manage/tracing) through an allowlisted exporter. Test multiple proposed calls, blocked candidates, missing usage, wrong project, quota errors and location constraints. Compare a Google ADK host to a plain endpoint on identical evidence.

**Other runtime choices.** Validate OpenAI Responses, Anthropic Messages and Gemini as separate native contracts where semantics warrant it. For OpenRouter, LiteLLM Proxy, vLLM, Ollama or a private compatible endpoint, negotiate exact features per target. Test tool IDs, JSON adherence, streaming termination, token accounting and refusal propagation. Never infer provider parity from a shared base URL format.

## Delivery matrix

A is the first reference stack. B expands only after a repeatable pilot. C is demand-driven. Each cell lists candidates. A single passing recipe does not qualify its neighbors.

| Step and owner | A | B | C | Minimum proof per target |
| --- | --- | --- | --- | --- |
| 9.4a · SDK | Python, JSONL, HTTP, OTLP, PydanticAI, LangGraph | TypeScript producer, LangChain, LlamaIndex, OpenAI Agents SDK, Google ADK | Microsoft Agent Framework, AutoGen, CrewAI, DSPy, Spring AI, Semantic Kernel | Same case IDs, revisions and outcomes across two hosts and an uninstrumented export |
| 9.4b · inference | Direct Bedrock, existing gateway | Foundry, Vertex AI, OpenAI, Anthropic | Private endpoints, vLLM, OpenRouter, Ollama | Native success, denial, unsupported capability, cancellation, quota and region tests |
| 9.4c · tracing | OTel Collector, Phoenix, CloudWatch, Prometheus | Grafana Cloud or Tempo, Jaeger, Langfuse v4, Datadog LLM Observability, Azure Monitor, Cloud Trace | Splunk, Elastic, Honeycomb, LangSmith, MLflow on Databricks | Trace round trip with missing spans, pagination, sampling and redaction |
| 9.4d · tools and events | MCP Streamable HTTP, REST, Temporal | A2A handoff, Kafka, SQS and EventBridge | Pub/Sub, Azure Service Bus, RabbitMQ, webhooks, Step Functions | No widened grants or duplicate effects after replay, delayed messages or cancellation |
| 9.4e · identity and data protection | OIDC, AWS IAM, Secrets Manager, KMS, Presidio | Entra ID, Okta, Auth0, Vault, Key Vault, Google Secret Manager | Enterprise SSO, SCIM, customer-managed keys, OPA policies | Tenant isolation, revoked grants, key rotation and privacy canaries |
| 9.4f · evidence and search | PostgreSQL, pgvector, S3 references | GCS, Azure Blob, OpenSearch, Qdrant, Azure AI Search | Pinecone, Weaviate, Milvus, Turbopuffer, Redis | ACL and version filters before ranking, deleted evidence, digest and recall checks |
| 9.4g · analytics | PostgreSQL rollups, portable exports | ClickHouse, BigQuery, Snowflake, Databricks | Existing warehouse-native agent views | Counts reconcile to source offsets and deletion requests across partitions |
| 9.4h · delivery and response | GitHub Actions, JUnit, reviewer console | Slack and Teams review links, Jira, Linear, PagerDuty, GitLab CI | Azure DevOps, Jenkins, ServiceNow, existing on-call systems | Authenticated reviewer, duplicate callback, redacted notification, failing CI and incident closure |
| 9.4i · platform | Containers, Kubernetes, EKS, RDS | AKS, GKE, managed PostgreSQL, ECS, Cloud Run, Azure Container Apps | Helm, Terraform, Argo CD, OpenShift, private or disconnected install | Restore, rolling upgrade, rollback, private egress, queue drain and load report |

## Adapter qualification

1. Start with one owner, one user need, an upstream contract link, a maintained version range and a removal plan. Prefer an existing protocol unless provider semantics would be lost. Compare support cost, privacy exposure and pilot adoption before adding an SDK.
2. Implement normalization against scrubbed fixtures first. Carry the original operation and source version. Distinguish missing, unsupported and explicitly negative values. Test malformed data, pagination, rate limits, credentials, partial success and concurrent tenants.
3. Run a real isolated integration with synthetic inputs and bounded spend. Record the date, commit, adapter and SDK versions, environment, region, permitted capabilities, test IDs, result counts, redacted artifacts and limitations. Keep account identifiers and tokens private.
4. Publish one compatibility row per capability and version. Use proposed, fixture-tested, local integration, sandbox-verified or pilot-verified. A production recommendation requires owner sign-off on security, service objectives, recovery and support. Downgrade stale evidence when an upstream contract or deployment changes.
5. Re-run scheduled canaries only with explicit credentials and budget. On incompatibility quarantine the adapter version and restore the last validated route. Preserve the offline path.

Useful mapping references include [Langfuse OpenTelemetry](https://langfuse.com/docs/opentelemetry), [Phoenix OpenInference](https://arize.com/docs/phoenix/tracing/concepts-tracing/otel-openinference/overview), [MLflow tracing](https://docs.databricks.com/aws/en/mlflow3/genai/tracing/faq) and [Snowflake Cortex Agents](https://docs.snowflake.com/en/user-guide/snowflake-cortex/cortex-agents). Recheck exact upstream releases during implementation.
