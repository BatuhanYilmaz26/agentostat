# Verification ledger

## 12 December 2026 · offline and fresh-stack recheck

The [coding-agent example](contracts/README.md) matched all eight expected verdicts, reasons and evidence lists. Two cases passed, four deliberate regressions failed and two incomplete records were inconclusive. The standalone file gate returned 0 for the corrected fixture and 1 for the mixed suite. The [file-mode test](contracts/test_examples.py) checked 20 inputs including duplicate keys, cross-scope data, conflicting IDs, future versions, invalid types, nesting and size limits. Both fixture files passed [schema](contracts/build.schema.json) validation using the installed Draft 2020-12 validator. Five malformed schema examples were rejected. These checks use synthetic fixtures. A general replay CLI remains open.

The retrieval comparison again found all ten required documents for both methods. Both returned candidates for all three adjacent unanswerable probes. The offline suite passed 52 tests with three opt-in integration checks skipped and one FastAPI OpenTelemetry deprecation warning. Ruff formatting and lint passed. Strict mypy passed on 31 files targeting Python 3.12 and 3.14. These target checks ran on 3.14. They do not establish a 3.12 runtime result.

No hosted service, direct Bedrock adapter, production identity, persistent mutation ledger, published distribution or managed product was verified by this recheck. Build and dependency results below are from the earlier checkpoint. The package now includes a Python typing marker in the source tree. Standalone mypy checks also passed on the integration test.

The full run passed all 55 tests on a fresh Docker stack with synthetic data. The first run exposed a race when Phoenix received the first project query before the collector delivered its batch. The integration test now polls through that initial 404 within its existing retry limit. A second run with empty volumes reproduced the 404, observed the trace arrive and verified both masked attributes. Other HTTP failures still propagate.

## 11 December 2026 · local stack checkpoint

These results cover a development checkout on Windows and Python 3.14. The [quickstart](../README.md) contains the reproduction commands. [Product invariants](../configs/goal.md) describe what the example policies require.

### Local results

The offline suite passed 52 tests. With Docker enabled, the same suite plus three integration tests passed all 55. Ruff checked formatting and lint. Strict mypy checked 29 Python files against the declared 3.12 target and 3.14. A FastAPI dependency emitted an OpenTelemetry logging deprecation warning. Hatchling built the wheel locally and all 14 core source files matched the checkout. The wheel excludes example apps and private files.

### What the tests establish

| Requirement | Implementation and entry point | Evidence | Status and limits |
| --- | --- | --- | --- |
| Keep host dependencies optional | Wheel metadata, `cx-app` and `rag-app` extras | Lock diff and wheel contents | verified for the local build |
| Validate configuration and typed inputs | Settings and Pydantic contracts | [Schema tests](../tests/unit/test_schemas.py) | verified for fixture cases |
| Route safely on gateway errors | Sidecar route handler and decision client | [Decision tests](../tests/unit/test_decision_plane.py) and [boundary tests](../tests/unit/test_boundaries.py) | verified with injected HTTP faults |
| Reject incomplete or contradictory evidence | Client validation and gate fallback records | Malformed batches and invalid probability types | verified for tested forms |
| Calibrate policy thresholds | Temperature scaling helper and risk policies | Synthetic probabilities only | partial, no fitted calibration set |
| Reject unauthorized or imprecise refunds | LangGraph gate and MCP mutation code | [Host tests](../tests/unit/test_phase5_host_apps.py) cover another owner, excess precision, expired orders and non-boolean approval | verified for the sandbox |
| Replay one mutation without double charging | Locked sandbox ledger and request fingerprint | Receipt replay and conflicting payload tests | partial, state ends with the MCP process |
| Resume a paused workflow on another worker | Temporal workflow, approval query and signal | [Integration test](../tests/integration/test_local_stack.py) with Streamable HTTP MCP | verified for a process exit during the approval wait |
| Find active evidence | In-memory BM25 and hashed retrieval, PostgreSQL full-text and pgvector | [Evaluation cases](../examples/evaluate.py) and repeated database bootstrap and upsert | verified on the sample corpus |
| Reject missing or stale citations | RAG response checker after typed generation | ASGI tests with deterministic PydanticAI outputs | verified for citation membership |
| Establish factual support for every claim | Sufficiency gate, prompt and citation check | Overlapping unanswerable probes show retrieval limitations | partial, no independent entailment evaluation |
| Mask selected trace attributes | Collector to Phoenix | Synthetic email and password round trip | verified for these two patterns only |
| Separate tenant sessions and preserve revisions | OTLP and trace adapter normalization | Multi-page fixture with reused conversation ID and mixed revisions | verified for tagged records |
| Resolve immutable prompt references | Git blob reads and digest-addressed staging | Full commit reference, bounds and staging tests | verified with a Git checkout and full commit ID |
| Query remote telemetry and prompts | Langfuse adapters | [Mock HTTP tests](../tests/unit/test_telemetry.py) | partial, no hosted instance |
| Validate live decision and generation providers | LiteLLM routing configuration | Local proxy liveness and fixture responses | unverified for paid inference, model availability, cost or latency |
| Enforce production identity and authorization | Host supplies identity, policy and approval | Synthetic sandbox only | missing authenticated ingress and durable authorization |

The integration test deliberately returns a gateway outage, waits for the approval query to expose the draft, terminates the dedicated worker process, starts a new worker on the same queue and signals approval. The sandbox server stays alive. This tests Temporal recovery while waiting. A crash immediately after an external payment commits needs its own test against a durable transaction ledger.

The decision client defaults to a 400 ms network deadline. This is a configuration budget. No production latency percentile has been measured. Gate records can contain the logical route when the actual provider checkpoint is unavailable. Fallback cost fields use zero as a placeholder and should be excluded from cost estimates.

## Dependency review

The local uv audit reported no known advisories for the 36 core packages on the review date. The full graph included four findings for `orjson 3.13.0` through the optional LangGraph stack. The audit listed no fixed version. Review [PYSEC-2026-4403](https://osv.dev/vulnerability/PYSEC-2026-4403), [4404](https://osv.dev/vulnerability/PYSEC-2026-4404), [4405](https://osv.dev/vulnerability/PYSEC-2026-4405) and [4406](https://osv.dev/vulnerability/CVE-2026-120506) before using the transactional example with external inputs. Audit results describe dependency versions, not application-level reachability.

```powershell
uv lock --check
uv pip check
uv audit --frozen --no-build --no-extra cx-app --no-extra rag-app --no-extra dev
uv audit --frozen --no-build
uv tree --frozen --invert --package orjson
```

## Open engineering work

The next target is offline replay across workloads. The [enterprise matrix](enterprise-integrations.md) assigns tests to individual adapters. The [production drills](production.md) describe the checks required before using protected data or executing real transactions.
