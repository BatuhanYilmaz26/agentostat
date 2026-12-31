# Verification ledger

## 31 December 2026 · conversations, judges and external scores

Local offline checks passed 306 tests and three subtests with ten stack and load checks skipped. Strict mypy passed for Python 3.12 and 3.14.

| Area | Executed evidence | Still needs independent evidence |
| --- | --- | --- |
| Conversations | [Tests](../tests/unit/test_conversation.py) ran a scripted user against a synthetic agent. Four planted defects failed the expected check: asking again, a duplicate effect, an ignored second request and an endless loop | A real chatbot, real customer language and languages written without spaces |
| Semantic judge | `LLMJudge` ran on 29 constructed decisions through an offline stand-in that only compares numbers. The audit rejected it: one of four ungrounded answers caught, no other defect caught. With a local Gemma model (`gemma4:e2b-it-qat`, one run) the same path caught nine of 11 defects with one false alarm in 18 clean decisions, and was also rejected | Two human reviewers, repeated runs and at least 29 independent families per class and criterion |
| External scores | A separate process sent four results to a running watcher with the OpenTelemetry HTTP exporter, twice. Each was stored once and reached the judged run. RAGAS 0.4.4 and DeepEval 4.3.7, installed in separate environments, then scored synthetic answers and conversations with the same Gemma model. All eight scores reached the right runs. RAGAS gave the correct answer 0.75 and the wrong one 0.5. DeepEval faithfulness gave both 0.5 and knowledge retention gave both its cases 0.5, so this model could not separate them there | Larger models, real conversations, other metrics and later versions |
| Review with history | [Tests](../tests/unit/test_ambient_scores.py) with simulated replies checked tenant, service and conversation separation, prompt size and late scores | Accuracy of a real reviewer model |

## 23 December 2026 · recovery and release candidate

At [88472af](https://github.com/BatuhanYilmaz26/agentostat/commit/88472af), [hosted CI](https://github.com/BatuhanYilmaz26/agentostat/actions/runs/51288753409) and [evidence contracts](https://github.com/BatuhanYilmaz26/agentostat/actions/runs/51288753488) passed. Local offline checks passed 179 tests and three subtests with nine stack checks skipped. The [isolated Docker run](manual-testing.md#6-optional-local-docker-integration-stack) passed 188 tests and three subtests with the stack enabled. The three burst checks ran separately and passed. An OpenTelemetry deprecation warning remains. Python OTLP and the TypeScript producer under Node 26.15.0 reported the same passing tool receipt with three evidence IDs and unknown cost.

| Area | Executed evidence | Still needs independent evidence |
| --- | --- | --- |
| Replay and diagnosis | [Trace checks](../src/quality_engine/replay/otel_importer.py) reject incomplete evidence. [Five diagnosis layers](../tests/unit/test_review.py) check scoped sources, observed documents and trace/span pairs. A fresh failed rerun and matching harvest receipt are required to reproduce a symptom | Upstream exporter behavior, approved source access and expert causal assessment |
| Host recovery | [Process-loss test](../tests/unit/test_host_boundary.py) killed a synthetic worker after the effect committed. Eight retries reconciled one receipt. [PostgreSQL restores](../tests/integration/test_review_server.py) included an older dump, three interleaved erasures for two tenants and a second pass with zero pending deletions | Authoritative effect connector, independent inventory, full log recovery and measured regional objectives |
| Services and jobs | [MCP replay](api-reference.md#mcp-replay-resource) ran with local signed tokens and a Python client over ASGI. [Temporal](schedules.md) exercised retries, cancellation and scoped admission limits. [Provider probes](cloud-sandbox.md) exercised shared local spend reservations with fixtures | External issuer, ingress, authenticated destination, sustained schedules, real budget reconciliation and deployment drills |
| Evaluation | [Field tests](../tests/unit/test_field.py) checked stratified estimates across 120 seeds. [Optimizer benchmark](../tests/unit/test_optimizer_benchmark.py) used eight synthetic development pairs per search method and a manual comparator | Independent double review, provider calibration, externally measured quality, cost and canary outcomes |

The frozen audit reported no findings in 41 server packages. Across 126 checkout packages it reported eight entries for four CVEs in `orjson 3.13.0` with no listed fix. Keep the optional CX lab restricted to synthetic inputs. CI checks the server SBOM and rebuilds the wheel from the source distribution. The [release workflow](../.github/workflows/release.yml) is separate. No registry upload, production rollout or paid inference is implied by these checks.

## 20 December 2026 · release engineering, multi-Python CI and evaluation hardening

- **Multi-Python hosted CI (`ubuntu-24.04`):** [CI workflow](../.github/workflows/ci.yml) verified formatting, linting, strict mypy (Python 3.12 and 3.14), full offline pytest suite, server-only `uv audit` (41 packages, 0 vulnerabilities), CycloneDX SBOM isolation, and fresh clean wheel installation with CLI exits `1 / 0 / 2` across **Python 3.12, 3.13, and 3.14** (initial green run [50610115980](https://github.com/BatuhanYilmaz26/agentostat/actions/runs/50610115980)).
- **Trusted Publishing release pipeline:** [Release workflow](../.github/workflows/release.yml) prepared for manual `workflow_dispatch` to protected `testpypi` and `pypi` environments with immutable tag checks, SHA-256 manifest verification, CycloneDX SBOM, multi-Python isolated install checks, and GitHub Artifact Attestations. No registry upload executed; both `pypi.org/pypi/agentostat/json` and `test.pypi.org/pypi/agentostat/json` returned `404` on 20 December 2026.
- **Dependency advisory reassessment:** Re-ran `uv audit --frozen --no-build` on 20 December 2026: **0 vulnerabilities in 41 server packages**; the same 4 advisories on `orjson 3.13.0` (`PYSEC-2026-4403`, `4404`, `4405`, `4406`) remain unfixed upstream and strictly isolated to the checkout-only `cx-lab` dependency group (absent from wheels, SBOM, and [deploy/Dockerfile](../deploy/Dockerfile)).
- **New verified offline capabilities:** Statistical evaluation bounds (`safety_upper_bound`, `cohens_kappa`, `paired_family_bootstrap`, `select_thresholds`), evidence-first four-stratum RAG suite synthesis (`synthesize_rag_suite`), multi-run `IncidentTracker` clustering/recurrence/5-layer RCA verification, caller-owned native `AzureFoundry` & `VertexAI` runtime adapters (mock HTTP), framework-independent `McpAuthorizationBoundary` delegation guard, OTLP `partialSuccess` import reporting, `SessionTrajectory.is_trace_complete`, hardened `deploy/Dockerfile`, [manual testing guide](manual-testing.md), and [API reference](api-reference.md).
- **Remaining external gates:** Live cloud provider qualification with operator credentials and budget ([cloud-sandbox.md](cloud-sandbox.md)), real human dual-reviewer adjudication labels (500+ cases for GA), production IdP/OIDC federation, live Kubernetes cluster rollout and multi-region DR, GitHub Private Vulnerability Reporting toggle, and owner approval to publish to TestPyPI/PyPI.

## 19 December 2026 · release readiness

At [ca476ae](https://github.com/BatuhanYilmaz26/agentostat/commit/ca476ae34dd46fb844356073ddab6acc14b38057), 149 tests passed with all eight local stack checks enabled, including the disposable PostgreSQL restore. Two subtests also passed. FastAPI emitted one OpenTelemetry deprecation warning. The three burst tests ran separately. The frozen audit found no listed findings in 41 server dependencies and four unresolved advisories in the isolated CX group across the 126-package lock. GitHub recognized the MIT license. No index upload, identity-provider setup, external messages, paid inference or hosted deployment occurred.

See [release changes and compatibility](../CHANGELOG.md), [contributing](../CONTRIBUTING.md) and [security reporting](../SECURITY.md). The [public link check](../tests/check_public.py) checks relative inline Markdown targets in the Git index. External sites and section anchors need separate review.

The [one-command test](../examples/acceptance.py) writes synthetic evidence, baseline and candidate JUnit reports, a Markdown comparison, trace verdicts, retrieval diagnostics, optimization results and file hashes. Its test rechecks every output digest and refuses directory reuse. No paid inference or account configuration is needed.

| Area | Verified scope | Outstanding acceptance |
| --- | --- | --- |
| 6.0e, P6 | Clean [90feb8b](https://github.com/BatuhanYilmaz26/agentostat/commit/90feb8bd8a89d3f022e2892a22d472b421308946) MIT wheel and rebuild from source matched. Server imports and console entry points passed. The [temporary install](#installed-wheel-check) also tested the generated launcher. [GitHub](https://github.com/BatuhanYilmaz26/agentostat/actions/runs/50540870833) runs file, deployment, syntax and dependency checks | Full runtime tests with fresh dependencies across Python versions, clean release environment, registry access, signing and publication. Keep the affected CX group isolated |
| 6.1–3, 7.1–4 | Synthetic causal spans, four rankers, transfer search, typed extraction, delegated scope, calibration bins and stratified audit | Independent data, calibrated limits, expert assessment of false merges and actual reviewer operations |
| 8.2, 9.1–3 | Replay of a prior workflow, in-flight cancellation, duplicate harvesting controls, deterministic GEPA comparison, scoped stage ledger and rollback receipt | Long-running cadence, SDK upgrades, model reflection, authentic reviewer decisions and measured canary/rollback |
| P1–P5 | Signed tokens, forced row security, scoped synthetic dispatch, expiry, pre-erasure restoration, metrics and bounded services | External issuer, production host and effect reconciliation, multi-partition recovery, retention, regional objectives and provider verification |
| 9.4a–i | See [integration matrix](enterprise-integrations.md) for executable paths | Cloud, cluster, live observability, authenticated delegation, enterprise search, warehouse and notification acceptance depend on specific hosts |

Detailed results for the current additions follow the earlier checkpoints below. The full Docker-enabled suite is run separately from GitHub Actions. A green hosted workflow alone does not establish server, database or provider acceptance.

## 19 December 2026 · earlier local preview

Code checkpoint [9219823](https://github.com/BatuhanYilmaz26/agentostat/commit/92198231752b0be40e24d730eedb99c4a789b481). Python 3.14.0 on Windows. The earlier dated entries below are historical. The local walkthrough is ready for synthetic evaluation. Production acceptance and package distribution remain open.

| Requirement | Execution and evidence | Status and boundary |
| --- | --- | --- |
| 1–5 · hosts | Isolated loopback Compose with cached images, PostgreSQL version filtering, LiteLLM liveness, Collector to Phoenix masking and replacement Temporal worker | Verified locally. Synthetic models, in-memory MCP and simulated outage |
| 6.0a–d · portability | [CLI](../src/quality_engine/replay/cli.py), [OTLP tests](../tests/unit/test_import.py), Python and Node 26.15.0 producers returned the same three evidence IDs and passing receipt. Malformed imports, cross-partition reports, missing spans and conflicting redelivery blocked | Verified locally for the explicit projection. Generic GenAI spans need a host mapper |
| 6.0e · packaging | Existing Hatchling 1.33.0 built a wheel and sdist. Both direct and rebuilt wheels contained 31 package files plus metadata. Both executed the corrected fixture outside the checkout via isolated Python with existing dependencies | Partial. Archive smoke only. Fresh installs, Python 3.12 runtime, license, namespace and registry release unverified |
| 6.1–3 · evaluation | [Sandbox and calibration](../tests/unit/test_evaluation.py) and [retrieval](../examples/evaluate.py). Both rankers found 10/10 required documents. Citing all returned IDs matched exactly 8/15 cases for each, compared with 15/15 using the supplied gold IDs | Partial. Synthetic state oracle and fixed cases. No learned generation, Pydantic Evals runner, calibrated release limits or independent human benchmark |
| 7.1–4 · field review | [Review tests](../tests/unit/test_review.py) exercise seeded sampling across 100 simulations, two-reviewer disagreement, missing outcomes, incident reopening and source ranges | Partial. Human labels, ingestion completeness, false merge rates and full production anchor coverage unverified |
| 8.1–2 · durable work | [Quality jobs](../tests/integration/test_quality_jobs.py) stored one result per duplicate, rejected bad scope, changed input and budget excess. A local Temporal worker executed a job and replayed the captured history | Partial. Schedule definition only. Long-running operation, upgrade replay, schedule cancellation and rotation drills open |
| 9.1–3 · improvement | [Draft walkthrough](../examples/draft_review.py) and [approval tests](../tests/unit/test_drafts.py) reproduce one defect and archive two failures and one fix. [Grouped scoring](../tests/unit/test_optimizer.py) uses a test double | Partial. No live GEPA, external reviewer grant, field shadow or release. Simulated rollback returns the prior ID |
| P1–P3 · containment | [HTTP and effects tests](../tests/unit/test_host_boundary.py) and [archive tests](../tests/unit/test_archive.py) cover host-supplied identity, two local databases, concurrent dispatch, interruption after commit, digest reads, erasure and tombstones | Partial. No real IAM, customer writes, multi-region storage, backup erasure or downstream deletion |
| P4–P6 · providers and operations | [Provider tests](../tests/unit/test_providers.py) and [gateway boundaries](../tests/unit/test_boundaries.py) inject failures, test deployment mapping, blocked region, stream closure and Unicode evidence. Audit details below | Partial. No paid calls, qualified deployment, load objective, recovery SLA or published release |
| 9.4a–i · integrations | [Compatibility matrix](enterprise-integrations.md) and [hosted evidence check](https://github.com/BatuhanYilmaz26/agentostat/actions/runs/50476950609) | Partial. Hosted CI runs standalone fixtures only. Native cloud, live tracing, authenticated MCP, delegation, identity, enterprise search, warehouse, reviewer links, notifications and cluster deployments require separate acceptance |

### Commands and observations

The following checks ran from the repository root with installed dependencies. The integration flag was set only for a disposable stack with five loopback services. Use a unique project, unused ports and no provider credentials.

```powershell
uv run --offline --no-sync ruff format --check src examples tests docs/contracts
uv run --offline --no-sync ruff check src examples tests docs/contracts
uv run --offline --no-sync mypy src examples tests docs/contracts
uv run --offline --no-sync mypy --python-version 3.14 src examples tests docs/contracts
$env:AGENTOSTAT_LOCAL_STACK = "1"
uv run --offline --no-sync python -m pytest -q
Remove-Item Env:AGENTOSTAT_LOCAL_STACK
uv run --offline --no-sync python docs/contracts/check_examples.py
uv run --offline --no-sync python docs/contracts/test_examples.py
git diff --check
```

96 tests passed with the local stack enabled. Ruff passed across 64 files and strict mypy passed on 63 source files for both targets. Eight expected fixture verdicts and 20 file-mode probes matched. One FastAPI warning about the deprecated OpenTelemetry logs import remains.

At e4d2610 the parent Python process observed 3,259 of 3,702 mapped lines across the core during a separate 92-test run using sys.monitoring. This diagnostic omits child-process activity and gives no branch or final-revision coverage guarantee.

The 19 December `uv pip check --offline` found 123 installed packages compatible. The frozen no-build OSV audit found no listed vulnerabilities in 36 core packages and four orjson advisories in the complete 124-package dependency graph. No fixed version was reported. See [dependency review](#dependency-review) and [FastMCP assessment](delivery.md#version-review). Keep the optional CX stack restricted to trusted synthetic fixtures. Compatibility and advisory checks cannot establish package safety.

## 12 December 2026 · offline and fresh-stack recheck

The [coding-agent example](contracts/README.md) matched all eight expected verdicts, reasons and evidence lists. Two cases passed, four deliberate regressions failed and two incomplete records were inconclusive. The standalone file gate returned 0 for the corrected fixture and 1 for the mixed suite. The [file-mode test](contracts/test_examples.py) checked 20 inputs including duplicate keys, cross-scope data, conflicting IDs, future versions, invalid types, nesting and size limits. Both fixture files passed [schema](contracts/build.schema.json) validation using the installed Draft 2020-12 validator. Five malformed schema examples were rejected. These checks use synthetic fixtures. At this checkpoint the general CLI was still open.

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
uv audit --frozen --no-build --no-group cx-lab --no-group checks --no-group rag-lab --no-extra server
uv audit --frozen --no-build
uv tree --frozen --invert --package orjson
```

## Open engineering work

The next release decisions concern dependency isolation, distribution and externally qualified deployments. The [enterprise matrix](enterprise-integrations.md) assigns tests to individual adapters. The [production drills](production.md) describe the checks required before using protected data or executing real transactions.

## Reproducible distribution check

Run `python tests/release_check.py dist/check-001` from the checkout with the pinned
Hatchling backend, locked runtime and uv already available. Use a new directory each
time. This checks exact archive membership, byte-identical wheel reconstruction from
the sdist, two isolated CLI replays with existing dependencies, and a locked server
CycloneDX inventory. The manifest records dirty state, revision and file hashes.
Pass `--install-check` only after reviewing the candidate and its dependencies. The optional step installs the hash-checked local wheel in a temporary environment and exercises the generated CLI. It borrows existing third-party packages. Neither mode publishes, signs or installs dependencies. Reject dirty builds.
The checkout-only CX, RAG and checks groups are absent from wheel extras. The server
audit covered 41 packages with no reported advisories at the time of this check.
The separate CX lab advisory remains open.

## Cloud probe

[Setup and cost controls](cloud-sandbox.md) cover three native paths. The [probe tests](../tests/unit/test_cloud_probe.py) use CLI doubles and HTTP mock transports, including model mismatch, repeated approval, stale permits and wrong account. No provider qualification or billed consumption is established.

## Authenticated replay

[Identity tests](../tests/unit/test_identity.py) used a real Uvicorn loopback socket with signed synthetic access tokens. ASGI checks included revocation mid-body, unknown keys, duplicate authorization headers, expiry, scope and rate limits. Real identity federation, TLS ingress and multi-replica rollout remain unverified.

## PostgreSQL review

[Integration test](../tests/integration/test_review_server.py) used a fresh database and non-owner login in the local Compose stack. Verified concurrent duplicate delivery, changed evidence, blinded independent ballots, conflict, denial to a different tenant, reconnect, single-session reuse, direct SQL without scope, owner rejection, tombstones and cursor delivery. This is a local database with ephemeral signing keys. No hosted database, external reviewers or downstream deletion were exercised.

## Recovery and burst checks

In the disposable Compose project the [database drill](../tests/integration/test_review_server.py)
streamed a custom-format pg_dump into pg_restore in a second database. The restored
login saw one surviving review, one tombstone and five changes, including one erasure.
No rows were visible outside the scoped transaction. This snapshot was taken after
erasure. Older backups still require an independent deletion journal before serving.

The [loopback load test](../tests/unit/load_replay.py) used one ephemeral signed client,
a synthetic tool case and a fresh Uvicorn process configuration per run. Of 144 calls
in each run, 60 succeeded and 84 returned 429. Success p95 was 12.9 ms at concurrency
two and 69.3 ms at twelve. Fixed-window timing and machine load affect the counts.
These are local observations with intentional throttling, no TLS or regional network.
They do not establish a production latency or availability objective.

Use only a disposable stack with the repository's Compose configuration on loopback.
Set the actual Compose project name to enable the extra restore step. This creates
and removes temporary databases and a role and requires a local Docker CLI.

```powershell
$env:AGENTOSTAT_LOCAL_STACK = "1"
$env:AGENTOSTAT_RESTORE_PROJECT = "YOUR_DISPOSABLE_PROJECT"
uv run --offline --no-sync python -m pytest -q tests/integration/test_review_server.py
Remove-Item Env:AGENTOSTAT_RESTORE_PROJECT
uv run --offline --no-sync python -m pytest -q -s tests/unit/load_replay.py
Remove-Item Env:AGENTOSTAT_LOCAL_STACK
```

## Temporal schedule lifecycle

[Schedule tests](../tests/integration/test_quality_jobs.py) on Temporal Python 1.38.0 use disposable schedules, explicit triggers, workflow replay for review, candidate and synthesis jobs, cancellation before a replacement worker starts, expiry rejection and schedule cleanup. [Operating guide](schedules.md). A delayed activity received cancellation through heartbeats and rolled back without a report. A simulated clock advanced past expiry during computation and blocked the write. The [replay fixture](../tests/fixtures/quality-v1.json) retains eleven sanitized events from a synthetic review run with the earlier [worker definition](https://github.com/BatuhanYilmaz26/agentostat/blob/b5e4de7b44e0315827f604ed832dc0308c727314/examples/quality_jobs.py) and the same SDK. The current worker [replayed](https://docs.temporal.io/develop/python/best-practices/testing-suite) the pre-expiry job. This checks workflow command compatibility. SDK upgrades, a cancellation arriving after the final check, long-running cadence and hosted mTLS remain separate concerns.

## Deployment contracts

[Private cluster manifests](deployment.md) have offline tests for pinned references, network scope, database isolation, minimum rollout capacity and a read-only non-root runtime. Readiness was exercised through the application with valid and invalid policy and a live local PostgreSQL connection. No cluster API, registry or cloud rollout was used.

## Reporting feed

The local PostgreSQL integration test delivered a signed-in export to an independent SQLite consumer and applied the erasure after reopening the database. [Projection tests](../tests/unit/test_projection.py) check replay, changed delivery, pagination, incomplete pages, stale cursors and atomic rollback. The HTTP transport is simulated.

## Release receipts

[Integration checks](../tests/integration/test_review_server.py) exercise a scoped append-only PostgreSQL ledger with synthetic identities, concurrent advancement, digest replacement, token revocation, stale stage, insufficient exposure and rollback. Shadow and canary are recorded stages only. Actual traffic and measurements belong to the host.

## Pydantic Evals · 19 December 2026

The [runner](evaluation.md#causal-span-gate) executed two controls and four counterexamples with actual in-memory spans. All six expected pairs of causal and outcome judgments matched. The process tests distinguish deliberate blocking from runtime failure.

Selected [pydantic-evals 2.80.0](https://pypi.org/project/pydantic-evals/2.80.0/) to match the existing pydantic-ai-slim. Reviewed [release fixes](https://github.com/pydantic/pydantic-ai/releases/tag/v2.80.0), [maintainer advisories](https://github.com/pydantic/pydantic-ai/security/advisories), [registry provenance](https://pypi.org/integrity/pydantic-evals/2.80.0/pydantic_evals-2.80.0-py3-none-any.whl/provenance), exact OSV query and recent PyPI incident searches. No relevant compromise or applicable advisory was identified in the checked sources. Publisher metadata referenced pydantic/pydantic-ai. Wheel SHA256 `d6824a2dcefb114d715bea400d86d5d286d1a4203b9274cc85692dba4a4224d2` matched the lock and registry. Installed that wheel with required hash, no builds or transitive changes. The evaluation graph audit returned no listed issues across 50 packages. Advisory and registry evidence has limits.

## GEPA · 19 December 2026

[Benchmark](evaluation.md#reproduce-the-search-comparison) on seven synthetic families. Simple search tied GEPA on the three held-out cases at 3/3 each. Manual newest-revision selection scored 1/3. Simple search won by the predefined tie order. A changed held-out label blocked the draft. This tests the real engine with a deterministic proposer and gives no estimate of learned reflection quality.

Reviewed [GEPA 0.1.4 metadata](https://pypi.org/project/gepa/0.1.4/), [immutable release](https://github.com/gepa-ai/gepa/releases/tag/v0.1.4), [maintainer advisory feed](https://api.github.com/repos/gepa-ai/gepa/security-advisories), exact-version OSV query and recent PyPI incident reports. No relevant compromise or applicable advisory was identified in the checked sources. PyPI offered no provenance attestation. The release author matched the registry owner. Before execution, all 92 package files in the wheel matched blob hashes from the [release source tree](https://github.com/gepa-ai/gepa/tree/8b0ce6cd99a234f6b74daf37558a2ac0ce18f975). Five distribution metadata entries were outside that comparison. SHA256 `12b971039599625c156d2231f6d72a29c31a22e9c237689459b5f1a3c353f532` matched PyPI and the lock. Only the pinned wheel was installed offline. No full extras or other dependency changes. The 51-package evaluation audit reported no listed issues.

## Licensing

The [MIT notice](../LICENSE) covers Agentostat. The [distribution check](../tests/check_distribution.py) checks the source declaration. The [archive test](../tests/release_check.py) also requires both built formats to contain that notice and the MIT SPDX expression in their package metadata. Third-party dependencies and model terms require separate review.

## Distribution boundary and support floor

The [standard-library check](../tests/check_distribution.py) inspected artifact origins and SHA256 metadata for 126 registry dependencies, walked the server dependency graph (41 packages) and rejected direct lab imports in src. Python 3.12.13 ran the distribution check, offline deployment tests, file contract probes and syntax compilation of src, examples and tests. The full runtime suite uses Python 3.14.0. The archive test resolved the declared console entry point from each wheel and imported both signed HTTP servers outside the checkout with site initialization disabled and the existing dependency directory explicitly supplied. Candidate manifests require a clean stable Git revision, an offline lock consistency check and a fresh output directory under dist.

## Pre-erasure restore

The [restore drill](../tests/integration/test_review_server.py) now restores both a pre-deletion and a post-deletion dump into separate disposable databases. On the older copy the [recovery procedure](server.md#restore-an-older-backup-without-resurrecting-erased-reviews) checked the reporting journal, detected one outstanding deletion, left the row intact during preview, erased it on apply and reported zero on replay. A different target name or wrong checkpoint was rejected. Coverage is one synthetic partition with an erasure-only gap, independent of any cloud provider.

## Service monitoring

[ASGI tests](../tests/unit/test_metrics.py) exercise disabled scraping, rotation, invalid credentials, bounded labels, failed checks inside successful responses, saturation and cancellation. The [dashboard](../configs/agentostat-dashboard.json) queries were checked against exported metric names. A real Prometheus scrape and Grafana rendering have not been verified.

## Field audit

[Audit tests](../tests/unit/test_field.py) exercise a fixed synthetic population of 24, 120 seeded draws, two sampling rates, forced inclusion, incomplete inputs, duplicate pair labels, disagreement, false merges and false splits. Independent expert labels and representative field data remain outstanding.

## Local evidence lifecycle

[Archive tests](../tests/unit/test_archive.py) cover migration with an existing run, incomplete and inconsistent deployments, swapped references, cross-partition reads and cleanup, deadline changes, expiration before cleanup, bounded deletion and rejected re-ingestion. [Operational limits](production.md#synthetic-archive-retention) apply. This is synthetic SQLite evidence only.

## Reproduction and split checks

[Draft tests](../tests/unit/test_drafts.py) used four concurrent attempts with a single receipt and two run hashes. They rejected changed lineage, an unauthorized grant, a changed review, wrong partition and a normalized held-out query. The [GEPA comparison](../tests/unit/test_optimizer_benchmark.py) refused an aliased test input before creating a training directory.

## Installed wheel check

On 19 December 2026 the [archive test](../tests/release_check.py) rejected a deliberately incorrect digest before installation. The local Agentostat 0.1.0 wheel from [dacaff1](https://github.com/BatuhanYilmaz26/agentostat/commit/dacaff1fca32eefc32ec9b4efa7fc4225c9099e0) passed the hash check. [uv](https://docs.astral.sh/uv/reference/cli/) 0.11.23 installed only this wheel with index access, builds, dependency installation and Python downloads disabled. Windows CPython 3.14.0 imported the package and service modules from the temporary environment. The generated launcher blocked the baseline, accepted the correction and rejected the missing input with exit codes 1, 0 and 2. A [plain path](https://docs.python.org/3/library/site.html) supplied existing third-party dependencies. This does not test a newly resolved dependency tree.

Checked the [project releases](https://github.com/BatuhanYilmaz26/agentostat/releases), [advisories](https://github.com/BatuhanYilmaz26/agentostat/security/advisories), [PyPI](https://pypi.org/pypi/agentostat/json), [TestPyPI](https://test.pypi.org/pypi/agentostat/json), exact [OSV](https://osv.dev/) query and recent incidents including [pyxcp](https://www.endorlabs.com/learn/pyxcp-0-31-1-a-hijacked-maintainer-account-turned-a-signed-pypi-release-into-an-import-time-dropper), absent from the lock. Both registry lookups returned 404, which does not establish name ownership. No known relevant issue was found for this local wheel in the sources checked that day. The frozen audit reported no listed findings in the 41-package server graph. Checkout-only groups are separate. See [dependency review](#dependency-review).

## Notification delivery contract

[Projection tests](../tests/unit/test_projection.py) gave four concurrent claimants one lease. They checked stable redelivery, stale acknowledgment, duplicate confirmation, exhaustion, unfinished pages, scope, expiry and erasure. The [PostgreSQL test](../tests/integration/test_review_server.py) resolved a pending item for a locally signed reviewer and blocked the same link after the second ballot. No message left the test process. [Deployment responsibilities](server.md#private-review-notifications) include the console, authoritative access check and receiver.

## Audit backlog and monitoring deployment

The [backlog test](../tests/unit/load_replay.py) observed four pending Temporal activities with both worker slots occupied. During that interval the signed replay endpoint accepted 60 of 144 requests and returned 84 intentional 429 responses at concurrency 12. Successful p95 was 67.6 ms. All four reviews then completed with distinct digests. The same run without the backlog observed 112.1 ms at concurrency 12 and 14.6 ms at concurrency two, with the same status counts. These single local runs exercise bounded progress during a wait. They cannot establish a speedup, CPU isolation or hosted capacity.

[Renderer tests](../tests/unit/test_deployment.py) cover opt-in metrics token mounts for both services without changing network access. They reject a trailing dash in a region that would create an invalid [namespace name](https://kubernetes.io/docs/concepts/overview/working-with-objects/names/). No cluster was contacted.

## Synthetic invoice and delegation cases

The [workload tests](../tests/unit/test_business.py) exercise JSONL and OTLP parity, document changes, strict amount types, calendar validation, scoped permissions, cancellation, duplicate uses, expiry, missing evidence and mixed revisions. The [walkthrough](../examples/acceptance.py) blocks a tenfold invoice error and a new write permission, then counts two fixes. This tests deterministic receipt checks with independent fixture values. No OCR engine, remote delegate or production grant was used.

## Synthetic host interruption drill

[Host tests](../tests/unit/test_host_boundary.py) used the same operation across two environments, rejected cross-partition actions, persisted revocation, simulated interruption before dispatch and after commit, fenced stale recovery and rejected altered receipt amounts. Legacy and mismatched stores were refused. The existing twelve-caller retry test still checks the committed total. See [recovery constraints](production.md#synthetic-host-recovery).

## Evaluation accounting

The [calibration tests](../tests/unit/test_evaluation.py) check exact zero and one, a bin edge, null empty rates, a disputed vote, a missing second label, the raw fallback and the scaled comparison. They reject invalid probabilities, wholly disputed validation, relabeled families, unversioned documents and reused source lineages. The offline summary includes all six synthetic ledger outcomes and the fit and validation counts.

## Synthetic transfer search

[Search tests](../tests/unit/test_evaluation.py) rejected missing approval, the wrong amount and duplicate debit. Two repaired proposals passed. The shorter one repeated on clean state at execution six. A budget of five withheld selection. The tests also supplied a false success response and an unstable confirmation and verified both were blocked.

## Four retrieval methods

The [retrieval comparison](../examples/evaluate.py) logged rankings against snapshot `sha256:90aff80b0460549014dd66a83ed66ee8794519103c5188f986cf3366e7697d73` covering the ordered policy corpus and all 15 labeled queries. The [results](../README.md#compare-four-retrieval-methods) include false positives. Gold-context citation copied the expected IDs on 15/15 by construction. The [test](../tests/unit/test_phase5_host_apps.py) verifies the same snapshot, four active sources, top-two budget and exclusion of superseded documents. Only lexical and hybrid retrieval gate the walkthrough. These are development cases with fixed synthetic labels. No learned vector model, neural reranker, production search ACL or independent accuracy estimate is involved.

## Ambient agent

Checked on 26 December 2026 on Windows with Python 3.14.0. All traffic was synthetic and no model was called.

- **Loop.** [Agent tests](../tests/unit/test_ambient_agent.py) apply a bounded change, confirm it from later runs, undo a harmful one and never propose it again. They also cover a failing check, a check that never loads the file, an expired or stale approval, a human edit after the change, a crash during a write, an edited decision log and a model that quotes text absent from the run.
- **Detection.** [Detector tests](../tests/unit/test_ambient_detect.py) pair each problem with a healthy run that must stay silent, across OpenTelemetry GenAI, OpenInference, OpenLLMetry and Langfuse attribute names. The rate comparison matches hand-computed exact values.
- **Access.** [Server tests](../tests/unit/test_ambient_server.py) reject foreign hosts, missing sessions, forged forms, wrong digests, oversized or expanding bodies and an ingest token used on the console. Script tags in trace names are escaped.
- **Real processes.** A separate program exported OTLP over HTTP to a running `watch`. A prompt change approved in the browser reached the file, was confirmed after 100 later runs without recurrence, and was then undone from the console.
- **Example service.** The [policy retrieval service](../tests/unit/test_phase5_host_apps.py) in this repository was observed without changes to its request handling. The agent reported a simulated gate outage and stayed silent on a correct refusal.
- **Third-party instrumentation.** Traces from PydanticAI 2.80.0 with its own OpenTelemetry output revealed a repeated call, a failed tool and a cut-off answer. None of the prompt, argument or result text reached the state file.
- **Trace store.** An [integration test](../tests/integration/test_local_stack.py) sent runs through the local collector into Phoenix and found the incident by polling. Langfuse polling has mocked HTTP tests only.

256 offline tests, 15 container integration tests and three load checks passed, with strict type checks for Python 3.12 and 3.14. The full runtime ran on 3.14 only.

Not established: detection accuracy on real traffic, usefulness of the built-in prompt edits, quality of model review with a real model, behaviour with a production application, and throughput. The before and after comparison is observational.
