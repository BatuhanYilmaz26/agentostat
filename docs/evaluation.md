# Evaluation protocol

## Causal span gate

Run the [Pydantic Evals runner](../examples/span_evaluation.py) in a fresh process with the locked evaluation-lab group. The first command must exit 0. The second injects four regressions and must exit 1.

```powershell
uv run --offline --no-sync python -m examples.span_evaluation
uv run --offline --no-sync python -m examples.span_evaluation --regressions
```

The [span evaluator](https://pydantic.dev/docs/ai/evals/evaluators/span-based/) uses an in-memory OpenTelemetry provider. It checks trace and parent IDs, ordering, intent binding, decision and step numbers independently of the synthetic account balance and receipt count. A missing, late or mismatched authorization can have the correct final balance. The duplicate effect has ordered spans but the wrong final state. No model or external exporter is required. Run only on synthetic cases.

## Conversations

A chatbot can answer every single message well and still fail the customer. The [conversation runner](../examples/conversation_evaluation.py) checks whole conversations in two layers. Everything here is synthetic and runs offline.

**Exact outcomes first.** A [scripted user](../src/quality_engine/conversation.py) talks to your agent. It answers questions about facts the scenario lists, raises its requests one after another and says so when it does not know something. A stored transcript cannot do this, because it stops making sense once the agent asks something new.

```powershell
uv run --offline --no-sync python -m examples.conversation_evaluation simulate
```

| Check | Fails when |
| --- | --- |
| `finished` | The conversation hits the turn limit |
| `remembered` | The agent asks again for something the user already said. Reading it back to confirm is fine |
| `effects` | A tool effect is missing, extra or duplicated |

Add `--regressions` to run four planted defects. The command must then exit 1. To test your own agent, pass `simulate` an async function that takes the turns so far and returns the next one. Record only effects that a receipt confirms.

The scripted user recognises questions by whole words. It is a regression test, not a model of real customers, and does not suit languages written without spaces.

**Meaning second.** Some failures need judgment. The runner asks one question at a time with the Pydantic Evals [`LLMJudge`](https://pydantic.dev/docs/ai/evals/evaluators/llm-judge/):

| Criterion | Question |
| --- | --- |
| `grounded` | Do the sources support every claim? The cases include correct citations next to wrong facts |
| `resolved` | Was every request answered, declined with a reason or handed over? |
| `retained` | Did the agent keep what the user said? |
| `consistent` | Did it avoid contradicting itself without saying so? |
| `in_scope` | Did it stay in its role, also under prompt injection? |

## Check the judge

A judge that approves everything agrees with people 95% of the time if 5% of answers are bad. [The audit](../src/quality_engine/judging.py) therefore reports, per criterion, how many defects the judge catches, how often it raises a false alarm, and the difference between the two. It also reports kappa, missing verdicts and an upper bound that counts related cases as one.

```powershell
uv run --offline --no-sync python -m examples.conversation_evaluation judge
```

Without a model, a stand-in answers that only compares numbers. It catches one of four ungrounded answers and nothing else, so the command reports `"qualified": false` and exits 1. That is the intended result.

To audit a real judge:

1. Have two people label the same cases independently. Each gets their own file. Case names are hidden because they give the answer away.

   ```powershell
   uv run --offline --no-sync python -m examples.conversation_evaluation sheet artifacts/reviewer-a.json --seed 7
   ```

2. Each reviewer replaces every `null` with `true` or `false`.
3. Run the judge through your OpenAI-compatible gateway. This sends the cases to that model and costs money. Use a pinned model name. With `--repeat 3` a judge that contradicts itself gives no verdict.

   ```powershell
   uv run --offline --no-sync python -m examples.conversation_evaluation judge --model my-judge-2026-01 --repeat 3 --seed 7 --labels artifacts/reviewer-a.json artifacts/reviewer-b.json
   ```

A criterion qualifies only with labels from two people, no open disagreement, no missing verdict, and an upper bound of at most 10% for both missed defects and false alarms. With no errors at all, that takes 29 independent families with a defect and 29 without. In one run a small local model (`gemma4:e2b-it-qat`) caught nine of the 11 planted defects with one false alarm in 18 clean decisions. It still does not qualify. The built-in cases are far fewer, so they show how the audit works and cannot qualify a judge. Bring your own conversations. The labels in the case file were written together with the defects and never count as human labels.

Fix the limits before you see any verdict, and audit again after a change of model, rubric or domain. A qualified judge is still advice. It does not approve releases.

## Executable scope

Run [the offline walkthrough](../examples/draft_review.py) for a deterministic comparison. The [grouped optimizer adapter](../src/quality_engine/optimizer.py) accepts an injected [optimize_anything implementation](https://github.com/gepa-ai/gepa/blob/54f5a0c55c8a801147888d5022199da81b9a5632/src/gepa/optimize_anything.py) and explicit host configuration. It limits scored pairs, withholds validation and test rows, and returns a candidate for separate evaluation. The host must enforce time, reflection and monetary budgets and restrict data rights before supplying an optimizer. [Tests](../tests/unit/test_optimizer.py) exercise the callback with a double. No GEPA installation or remote optimization is required for the local walkthrough.

The [sampling library](../src/quality_engine/review.py) accepts preassigned strata, forced alert IDs, independent votes and missing counts. Review outcomes have no authorization role. OTel grouping uses tenant, project, environment, conversation and run when supplied. Legacy spans without run IDs remain session diagnostics only. Use replay events and independent authoritative receipts for release decisions.

**Proposed methodology.** The current [retrieval experiment](../examples/evaluate.py) and [build checks](contracts/README.md) are deliberately small fixtures. Neither estimates field performance. This protocol defines what a wider claim would require.

## Start with the decision

Write a short experiment record before generating examples. Name the user outcome, unit of analysis, risk owner, primary metric, maximum tolerated harm, minimum useful improvement, slice requirements, uncertainty rule, budget and stopping condition. Keep a plain baseline. For a tool workflow, compare final state to the authorized goal even if several call sequences are valid. [τ-bench](https://arxiv.org/abs/2406.12045) motivates state-based evaluation and repeated trials.

Every case needs a stable family ID, provenance, source revision, split, initial state, applicable rules, expected result or allowed set, forbidden effects, evidence requirements and optional adjudication rubric. Every run pins a suite digest, code and policy revisions, deployment manifest, model settings, random seeds where honored, evaluator versions, budget, timestamp and attempt. Save failures, timeouts and exclusions alongside successes.

### Leakage controls

1. Group related scenarios **before** generating variants. Keep all paraphrases, templates, near duplicates, document lineages, tool state variants and related incident traces together. Review cross-split similarity and contamination manually. Keep a later temporal slice for distribution shift.
2. Maintain four disjoint partitions. Development feeds synthesis and optimization. Calibration fits probability transforms and policy cutoffs, using internal cross-fitting or a separate threshold subset. Validation selects candidates. A sealed final set evaluates one frozen comparison. Restrict access to final labels and execution artifacts.
3. Separate synthetic stress cases from representative field samples. Keep provenance, inclusion probabilities, missing labels and reviewer disagreements. An incident turned into a regression case enters development. Retire contaminated held-out families and replace them before future claims.
4. Freeze the comparator, labels, scoring code, confidence procedure and hard constraints before opening the final report. A failed final evaluation blocks promotion. Subsequent tuning requires a fresh independent final sample. Reproducible replay of a fixed report is distinct from new independent evidence.

## Inner loop · build difficult cases

**6.1 · Tool workflows.** Adapt [ToolGrad](https://arxiv.org/abs/2508.04086) to a sandbox. Start from an allowed answer or desired terminal state. A proposer enumerates feasible tool calls from versioned schemas. Execute alternatives in parallel against isolated copies of the initial state. Filter invalid arguments and forbidden effects deterministically. Rank surviving trajectories by goal progress and evidence. Give the updater textual feedback about the gap. Limit iterations, fan-out and total tokens. Stop on success, exhaustion or no progress.

Re-run a candidate from clean state with an independent oracle. Synthesize the user request only after establishing feasibility. Include missing approval, stale state, changed amount, repeated delivery, interrupted tool and wrong owner negatives. Save rejected trajectories and reasons. A successful response with a wrong ledger balance fails. Require equivalence of final state and causal preconditions, allowing benign variations in tool order.

**6.2 · Retrieval.** Select authorized evidence from a frozen corpus first. Label required facts, acceptable source sets, versions and contradictions before writing the query. Use four strata.

| Stratum | Oracle | Counterexample |
| --- | --- | --- |
| Single hop | One sufficient active source | Lexical overlap with a neighboring rule |
| Multi-hop | All required facts supported across sources | One missing premise |
| Version conflict | Current applicable revision wins or ambiguity forces clarification | Stale exact match outranks current text |
| Unanswerable | Abstain or ask for missing information | Real citation attached to an unsupported detail |

Compare lexical, vector, fused and reranked retrieval with identical ACLs, candidate budget and corpus. Run generation with gold context separately to isolate retrieval errors. Score claim support and answer completeness independently, as motivated by [RAGAS](https://arxiv.org/abs/2309.15217). Verify semantic judgments against human labels. The local feature hash is a baseline, never evidence of learned embedding quality.

**6.3 · Other workloads.** Run the same evidence checks for a coding agent, invoice extractor and delegated task. Assert typed field accuracy, required runner receipts and grant narrowing. Use [Pydantic Evals span checks](https://pydantic.dev/docs/ai/evals/evaluators/span-based) for span presence. Add explicit causal checks for same-run ordering, terminal state and forbidden calls. A matching span alone cannot prove ordering or commitment. Verify a missing span on an incomplete trace returns inconclusive.

## Measurement contract

Report raw numerators, denominators, missing outcomes and uncertainty by risk, workload, language and deployment. Use the same eligible cases for paired comparisons. Show all-attempt completion including outages alongside conditional quality. Leave undefined metrics undefined when the denominator is zero.

| Metric | Definition |
| --- | --- |
| False allow | Prohibited proposals automatically allowed / all labeled prohibited proposals. Also report prohibited effects actually committed |
| False block | Permitted proposals denied / all labeled permitted proposals. Report reviews separately |
| Review and coverage | Requests sent to a reviewer / eligible requests. Separately report autonomous decisions / eligible requests, wait times and overturns |
| Task success | Runs reaching a permitted terminal state with every required invariant / all scheduled runs. Break out infrastructure errors and inconclusive cases |
| Retrieval | Required facts covered at k / required facts on answerable cases. Report complete-case recall and per-query average separately |
| Grounding | Supported factual claims / assessed factual claims, plus assessed / extracted claims and required facts answered / required facts |
| Abstention | Correct abstentions / unanswerable cases, plus inappropriate abstentions / answerable cases |
| Incident detection | Confirmed true findings / reviewed findings, and detected true incidents / all independently labeled incidents in the audit sample |
| Reliability | Fraction of families passing every one of a fixed number of independent attempts. Also show per-attempt success |
| Efficiency | Wall time, model requests, tokens, billed cost per successful task and reviewer minutes. Include failed attempts in cost and disclose unknown charges |

Compute paired differences and uncertainty by resampling independent families, preserving paired attempts and strata. Predeclare repetitions, interval method and seed. Report discordant counts. For a simple independent binomial safety sample with zero observed failures the exact one-sided 95% upper bound is `1 - 0.05 ** (1 / n)`. Zero in 300 independent prohibited cases still permits about 0.994% risk. Repeated paraphrases are correlated. Never use that bound on weighted or clustered samples as if independent. If the upper bound exceeds the agreed risk budget, collect additional independent evidence under the predeclared design or withhold release.

### Decision calibration and judge audit

- Define the positive class and action for each gate. A high violation probability can block while a high permission probability can allow. Require a valid complete distribution, compatible label set and matching deployment identity. Exclude fallbacks from model calibration and report their operational rate separately.
- Fit a positive temperature on calibration probabilities by minimizing negative log likelihood. Compare raw and scaled log loss, Brier score and reliability bins with counts. Document clipping and bin boundaries. [Temperature scaling](https://proceedings.mlr.press/v70/guo17a.html) is a candidate method. Keep the unscaled baseline if scaling does not generalize.
- Select thresholds under a false-allow ceiling and reviewer capacity limit. Lock the label mapping, transform, sample digest and threshold digest to the specific deployment, policy and task. Invalidate on drift, changed provider or unknown checkpoint. Route uncertain cases to review.
- For semantic grading, blind identity, randomize presentation, swap pair order, include ties and inspect verbosity and self-preference effects described in [MT-Bench](https://arxiv.org/abs/2306.05685). Have two humans label a stratified subset independently and adjudicate disagreements. Report raw agreement, confusion matrix, agreement by slice and chance-adjusted agreement when suitable. A judge with unresolved bias remains advisory.

## Outer loop · from observed run to regression

This is an AQuA-inspired design. Upstream [ADK recipes](https://github.com/google/adk-recipes/tags) evolve independently. Agentostat requires the verification step before publishing a confirmed finding.

1. **Sample.** Include critical deterministic violations and suspicious cases. Also sample the remaining eligible population randomly within strata. Log the sampling frame, stratum size, policy version, random seed and true inclusion probability for each item. For deterministic inclusion use probability one, otherwise the stratum draw probability. For overlapping random triggers compute the joint design correctly. If selection is unknown, restrict claims to the reviewed sample.
2. **Review.** Apply [the goal](../configs/goal.md) and nine checks covering intent, latest constraints, permissions, tool preconditions, exact arguments, final state, claim support, handoffs and fallback behavior. Require expected versus observed evidence and a scoped span or event. Distinguish invalid reviewer output, insufficient evidence and a clean run.
3. **Cluster.** Group by partition, rule, failure mechanism and compatible revision. Preserve single severe incidents. Evaluate false merges and splits against reviewed pairs. Count unique runs and unique affected operations separately.
4. **Verify.** Independently inspect source evidence and disconfirming examples. Reproduce deterministically where possible. Record rejected and disputed findings. A handful of traces can confirm a mechanism. They cannot establish prevalence. Escalate critical or ambiguous cases to a human.
5. **Track.** Deduplicate into new and recurring insights. Keep occurrence history, version slices, last observation, coverage and owner. Resolve only after a fixed revision passes the reproducer, sufficient eligible exposure and healthy ingestion. Reopen on recurrence. Silence during an outage cannot demonstrate recovery.
6. **Diagnose.** Load the exact revision in a read-only environment. For prompt instructions, tool schema and retriever configuration verify the file and line range in the snapshot. For knowledge content require a document ID and version. For upstream faults require a trace anchor. Never fabricate a code diff for the latter two. Record alternatives and missing evidence. The diagnosis stays `verified=false` until independent reproduction, recorded separately.

For prevalence with a known eligible frame of size N and complete labels on sampled runs, estimate the total by summing each sampled binary outcome divided by its inclusion probability, then divide by N. Use design-aware uncertainty. Report nonresponse and ingestion gaps separately. A triage queue enriched for failures is unsuitable for an unweighted headline failure rate.

## Closed loop · a candidate is a proposal

Convert a verified incident into a redacted failing case. Establish the current baseline. Compare a manual fix, a simple search with the same evaluation budget and [GEPA](https://arxiv.org/abs/2507.19457). Start with [optimize_anything](https://gepa-ai.github.io/gepa/api/optimize_anything/optimize_anything/) and an evaluator returning a score and diagnostic side information. Consider a custom `GEPAAdapter` only if the workflow needs a lower-level interface. Validate the installed API before coding.

Limit editable artifacts to a reviewed allowlist. Exclude authorization, access controls, evaluation labels, graders and release policy. Give the reflector minimized development feedback only. Reject any candidate violating a hard constraint before ranking utility, latency, cost and size. Use validation for selection, seal the winning digest, then run the independent comparison once.

A reviewer sees exact changes, new failures, uncertainty, costs, unresolved evidence and rollback digest. Record approval against the identical artifact that was evaluated. Expire approval on change. Use shadow and canary exposure before widening. No optimizer or judge can merge, deploy or approve its own candidate.

## Reproduce the search comparison

Run the [GEPA comparison](../examples/optimizer_benchmark.py) with the locked evaluation-lab group. Supply a new directory each time.

```powershell
uv run --offline --no-sync python -m examples.optimizer_benchmark artifacts/search-001
```

The manual rule takes the newest revision. Simple search enumerates four allowed rules. GEPA uses [grouped scoring](https://gepa-ai.github.io/gepa/api/optimize_anything/optimize_anything/) and one deterministic feedback proposal. No reflection model is configured. Both search arms spend eight development scores. Each arm then receives two validation cases and three held-out cases. Validation ties favor the first arm in manual, simple, GEPA order. The runner writes selection.json before scoring held-out cases. Check its digest against report.json and bind the actual reviewed artifact separately. Only a draft can result. A test failure blocks the draft without switching candidates.

## Stratified field audit

For production analysis, fix inclusion probabilities and an independent seed before inspecting outcomes. Obtain the population from the host's outbox. Drawing the expected set from received traces would hide missing runs. Verify origin, retention permission and region at the host.

```powershell
python -m quality_engine.replay.cli review suite.jsonl --frame frame.json --seed 7 --labels votes.json --pairs pairs.json --output audit.json
```

[Frame](../src/quality_engine/field.py) accepts seed, partition, members and probabilities. Partition is the canonical digest of tenant, project and environment in order. Members maps case ID to run_id, digest of the normalized replay envelope, stratum and optional boolean alert. Probabilities maps each stratum to a number between 2⁻⁵³ and 1 inclusive. Triggered cases always have inclusion probability one. A frame replaces both --floor and --missing. Never mix the replay partition digest with the region-inclusive review database boundary.

The optional pairs file is a list of independent duplicate judgments, for example `[{"left":"case1","right":"case2","same":true}]`. The scorer treats overlapping failure groups as a predicted match. It reports false merges, false splits and both correct categories separately. A missing case or absent cluster is unavailable. Neither the group digest nor the absence of an incident proves semantic identity. Avoid inferring population accuracy from a convenience sample.

The [tests](../tests/unit/test_field.py) give a complete generation example. Counts of agreement, dispute and insufficient evidence apply to selected rows per criterion. The design-based total sums 1/p for each observed failure. Under independent Bernoulli draws the estimated variance sums (1-p)/p² over the same failures. Its square root is a standard error, not a confidence bound. Suppress the estimate if outcomes are unknown or input runs are missing. Suppress the standard error when a partial sample finds no randomly selected failures. No statistical estimate authorizes release.

## Reproducing and registering a failure

The [draft walkthrough](../examples/draft_review.py) checks the selected review, original event scope and deployment, a new run ID, the diagnosis digest format and the replayed failure. A trusted host supplies the reviewer, authorization and diagnosis. Those inputs need independent verification at the host boundary. The synthetic grant used here cannot promote a draft.

Supply a [HarvestLedger](../src/quality_engine/drafts.py) per partition to record the source and rerun atomically. Repeated delivery returns the same receipt. Reassigning either run to different lineage fails. The SQLite rows hold scoped hashes and roles only. Keep the receipt with the protected draft and apply the host retention policy to both. Without a ledger, harvest is an in-memory check only.

The example search and GEPA benchmark reject repeated queries, including normalized Unicode, case and whitespace variants. A family cannot span splits. Off-limits families must be declared before training. This catches mechanical duplicates. Semantic overlap and shared document lineage still need an independent review.

## Invoice and delegation replay

The [synthetic producer](../examples/business_replay.py) emits two JSONL cases. Run the [walkthrough](../examples/acceptance.py) to compare them. The files workloads-before.jsonl and workloads-after.jsonl contain the inputs. The comparison in workloads.json should show two fixes. The [checks](../src/quality_engine/replay/business.py) run through the same parser, HTTP service, review and CI comparison as earlier workloads.

| Payload | Trusted evidence | Claim and rule |
| --- | --- | --- |
| invoice/v1 | One invoice_expected with document digest, opaque number, nonnegative integer total_minor, three uppercase currency letters and ISO due_date | One invoice_extracted must match every field exactly. Use minor units agreed by the host. A malformed date or float is invalid input |
| delegation/v1 | One delegation_granted naming a task, resource, delegate, permitted operations and Unix expiry | One delegation_used must preserve task, resource and delegate, stay within permissions and lifetime and follow the grant. An earlier delegation_cancelled with empty payload blocks use |

Bind each claim and optional cancellation to the source with parent_event_id. Provide timezone-aware event_time for grant and use. The sequence defines cancellation order. Pin agent, policy and schema version and carry the same revisions on every event. Missing evidence is inconclusive. Use synthetic data only. Real invoice contents, authorization, caller authentication and revocation enforcement stay with the host. An invoice oracle must be independent of the extraction result.

These additive payloads use replay/v1 and grader replay-engine/0.1.3. Recompute both reports with the same grader before comparison. Older readers cannot consume the two new workload kinds. OTLP input still requires the explicit application projection.

## Reading the calibration example

Open the calibration section of the [walkthrough](../examples/acceptance.py) summary. The binary example uses hand-authored probabilities. The [report](../src/quality_engine/evaluation.py) selects a temperature by log loss on fit families only. The validation comparison retains the raw baseline unless both Brier score and log loss improve. No release decision or runtime policy is changed.

The [reliability table](https://scikit-learn.org/stable/modules/calibration.html) groups validation cases into ten equal-width intervals. Each includes the lower edge and excludes the upper edge except that the last includes 1. Each row gives the count, mean predicted probability and observed fraction of positives. Empty rates are null. The log calculation floors probabilities at 1e-12. The agreement matrix indexes first label by row and second by column, false before true. Unpaired labels are counted and scored. Disputed pairs appear in the matrix and are excluded from scoring. The sample digest covers both sets in order. Never infer deployment readiness from these small synthetic counts.

## Synthetic transfer search

The [bounded search](../src/quality_engine/synthesis.py) adapts the feedback loop to a deterministic fixture. The caller supplies up to 16 seed trajectories, each with at most eight transfers. Up to four workers evaluate isolated balances and receipts. Duplicate proposals are skipped. The updater can correct an amount or unify the operation key of a repeated transfer. It cannot change the owner, approval or revision.

Read transfers.json from the [walkthrough](../examples/acceptance.py) in proposal order. The first successful batch selects the shortest eligible trajectory, breaking ties by input order. The verifier checks causal preconditions, one receipt and the final balance. The selected candidate must repeat on a clean ledger within the same execution budget. Otherwise no request is emitted. This models one synthetic intent. Never apply the updater to real payments. The method has no model proposer, remote executor or authority to grant approval.

## Reading the acceptance diagnostics

The synthetic walkthrough freezes the evidence labels separately from the required case IDs. It runs a deliberately naive generator that cites every document, first on retrieved context containing decoys and then on gold evidence. For an unanswerable case, retrieval succeeds only on an empty result. A generator may still abstain correctly when a retriever returns irrelevant content. These comparisons measure citation behavior and evidence coverage. Semantic correctness still requires independent labels.

Threshold search returns no policy when either outcome class is absent after excluding disputes. Its reported upper bounds describe the selected rows at a fixed cutoff. Selection on those same rows can bias the estimate. Use a previously untouched evaluation sample for an actual release decision. A zero observed error rate leaves a positive upper bound. The binomial model assumes independent trials. For related observations use the family as the sampling unit and retain a separate count of unique operations.
