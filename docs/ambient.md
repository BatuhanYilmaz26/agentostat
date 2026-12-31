# The ambient agent

`agentostat watch` runs next to your application. It reads the traces the application already emits, finds problems, prepares a fix, tests that fix with your own check, and then applies it or asks you. After a change goes live it compares failure rates and undoes the change if things got worse.

It works with any application that can export OpenTelemetry. It never sits in the request path, so stopping it does not affect your users.

## See it work

```powershell
uv run --offline --no-sync agentostat demo
```

The demo creates a small project under `artifacts`, simulates traffic in the same process and plays three stories: a limit that the agent raises by itself, a prompt edit that waits for a person, and a harmful change that it undoes. It needs no network, model or key.

## Watch your own application

1. Write a commented configuration file in your project folder.

   ```powershell
   agentostat init
   ```

2. Start the agent. It prints a console link that contains a one-time token for this process.

   ```powershell
   agentostat watch
   ```

3. Point your application at it.

   ```powershell
   $env:OTEL_EXPORTER_OTLP_ENDPOINT = "http://127.0.0.1:4319"
   ```

Applications instrumented with OpenTelemetry GenAI conventions, OpenInference or OpenLLMetry need nothing else. The exporter must use OTLP over HTTP (protobuf or JSON). Set `service.name`, `service.version` and `deployment.environment.name` on the resource. The agent uses the version to compare deployments.

Some frameworks can leave message content out of their traces. That also removes tool arguments, so identical repeated calls can no longer be recognised. The agent drops that text on arrival either way.

Already using Phoenix or Langfuse? Set `source.kind` to `phoenix` or `langfuse` and the agent polls it. The endpoint and keys come from the environment variables in [.env.example](../.env.example), never from `agentostat.toml`.

### No tracing yet

`Observer` is a small helper that emits the facts the detectors need.

```python
from agentostat import Observer

with Observer("support", revision="2026.12.1") as observer:
    with observer.run("answer_question", conversation="c-81"):
        with observer.retrieval("policies") as search:
            documents = find(question)
            search.documents([d.id for d in documents])
        with observer.model("my-model-2026-01") as call:
            reply = generate(question, documents)
            call.usage(reply.input_tokens, reply.output_tokens)
            call.finish(reply.finish_reason)
        with observer.tool("refund", {"order": "O-1"}, approval_required=True) as tool:
            tool.approved(True)
            refund("O-1")
        observer.evaluation("groundedness", score=0.91)
```

It works in synchronous and asynchronous code. Exceptions pass through unchanged. Only the exception type is recorded, because messages often contain user data. Tool arguments are recorded as a keyed digest, which is enough to notice repeated calls.

## What it detects

| Detector | Reports | Default severity |
| --- | --- | --- |
| `operation_failed` | The deepest failing step. Low severity if a later attempt succeeded | high |
| `unapproved_action` | A tool that required approval ran without it | critical |
| `tool_loop` | The same call repeated, or one tool called too often | medium |
| `empty_retrieval` | The model answered although every search returned nothing | medium |
| `truncated_output`, `blocked_output` | The model hit its output limit or was stopped by a filter | medium |
| `slow_operation`, `token_budget` | A step or run went over its limit | medium |
| `evaluation_failed` | An evaluator or user rating attached to the trace failed | high |
| `evaluation_unavailable` | An evaluator reported an error or no result, so the run was not judged | low |
| `evidence_check` | A recorded [replay event](api-reference.md#incident-evidence) contradicts the agent's claim | varies |
| `revision_regression` | A new version fails significantly more often than the previous one | high |
| `telemetry_gap` | Spans are missing, so a clean result would be unreliable | low |

Findings with the same service, environment, detector, subject and cause form one incident. A resolved incident reopens if the problem returns.

These rules see only what the trace contains. A fluent wrong answer with no failed evaluation looks healthy to them. Attach [evaluator scores](#use-scores-from-other-evaluators), or turn on the optional model review below.

To add a rule, write a function and list it as `detectors = ["my_checks:large_refund"]`. Modules in the folder of `agentostat.toml` can be imported.

```python
from agentostat import Finding, Limits, Run, Severity


def large_refund(run: Run, limits: Limits) -> list[Finding]:
    calls = [s for s in run.steps if s.name == "refund"]
    if len(calls) < 2:
        return []
    return [
        Finding(
            detector="double_refund",
            severity=Severity.CRITICAL,
            subject="tool:refund",
            title="Two refunds in one run",
        )
    ]
```

Rules of your own can be opened as incidents and routed to a target exactly like the built-in ones. Turn a built-in off with its function name, for example `disabled = ["budgets"]`. The names are `operation_failed`, `tool_loop`, `empty_retrieval`, `model_output`, `budgets`, `unapproved_action`, `evaluation_failed`, `evidence_check` and `telemetry_gap`.

## Use scores from other evaluators

RAGAS, DeepEval, Pydantic Evals, your own checks and human ratings can all feed the agent. None of them is a dependency of Agentostat. The agent reads the OpenTelemetry [`gen_ai.evaluation.result`](https://github.com/open-telemetry/semantic-conventions-genai) event in two forms:

- **While the answer is produced**, as an event on a span. `Observer.evaluation()` does this.
- **Later, from another process**, as a log record sent to `/v1/logs` with the trace ID and span ID of the answer. The run is then judged again with the new score. Its start time, duration, service and version stay those of your application.

Decide what counts as a failure in `agentostat.toml`. A limit applies to the number and outranks the evaluator's own label. Without a limit, or without a number, a label such as `fail` or `hallucinated` counts.

```toml
[limits]
evaluations = { faithfulness = 0.7 }        # lowest acceptable score
evaluation_maximums = { toxicity = 0.2 }    # highest acceptable score
```

The [sender example](../examples/external_scores.py) covers the second form. It takes a JSON list:

```json
[
  {
    "trace_id": "4bf92f3577b34da6a3ce929d0e0e4736",
    "span_id": "00f067aa0ba902b7",
    "at": 1798700000000000000,
    "name": "faithfulness",
    "score": 0.42
  }
]
```

```powershell
uv run --offline --no-sync python -m examples.external_scores scores.json
```

Install the framework in its own environment, not in this one. RAGAS and DeepEval need other versions of packages that Agentostat pins. These calls were tested with RAGAS 0.4.4, DeepEval 4.3.7 and a local model:

```python
# RAGAS. Set RAGAS_DO_NOT_TRACK=true to turn its telemetry off.
from openai import AsyncOpenAI
from ragas.llms import llm_factory
from ragas.metrics.collections import Faithfulness

llm = llm_factory("my-judge", client=AsyncOpenAI(base_url="http://127.0.0.1:11434/v1", api_key="local"))
result = await Faithfulness(llm=llm).ascore(
    user_input=question, response=answer, retrieved_contexts=documents
)
score = result.value
```

```python
# DeepEval. Set DEEPEVAL_TELEMETRY_OPT_OUT=1 to turn its telemetry off.
from deepeval.metrics import ConversationCompletenessMetric
from deepeval.models import LocalModel
from deepeval.test_case import ConversationalTestCase, Turn

model = LocalModel(model="my-judge", base_url="http://127.0.0.1:11434/v1", api_key="local")
metric = ConversationCompletenessMetric(model=model)
metric.measure(ConversationalTestCase(turns=[Turn(role=r, content=text) for r, text in chat]))
score = metric.score
```

With Pydantic Evals, read `case.scores[name].value` or `case.assertions[name].value` from the report.

- Use RAGAS 0.4.4 or later. A fresh install of 0.4.3 fails on import, and 0.4.4 also [fixes a security vulnerability](https://github.com/vibrantlabsai/ragas/releases/tag/v0.4.4).
- RAGAS returns `NaN` when it finds nothing to check. The sender refuses such a file. Send `"error": "no_claims"` for that row instead.
- If the evaluator itself fails, send `error` with a short type such as `timeout` instead of a score. The gap then shows up and does not count as a pass.
- Keep `at` unchanged when you retry. The same event is stored once.
- An event without a name, trace ID or time is rejected and counted in the OTLP response. Other log records are accepted and discarded. The explanation text is dropped because it often quotes users.
- The convention is still marked as in development, so names may change. Phoenix and Langfuse polling does not read scores stored in those tools. Send them as events.

A score is only as good as the judge behind it. [Check the judge](evaluation.md#check-the-judge) before you let its result decide anything.

## What it may change

The agent can edit only the targets you list. Everything else, including `agentostat.toml` itself, is out of reach.

```toml
[policy]
auto_apply = true

[verify]
command = ["python", "-m", "pytest", "-q", "tests/evals"]

[[target]]
id = "max-output-tokens"
file = "config/agent.json"
pointer = "/max_output_tokens"
kind = "number"
minimum = 256
maximum = 8192
factor = 2
fixes = ["truncated_output"]
mode = "auto"

[[target]]
id = "system-prompt"
file = "prompts/system.md"
kind = "text"
fixes = ["empty_retrieval", "evaluation_failed"]
```

- `number` moves in steps of `factor` and never leaves `minimum` and `maximum`.
- `choice` switches between the listed `choices`, for example two retrieval strategies.
- `text` is a whole file such as a prompt. The built-in edit adds one instruction, which you can replace with `guidance`.
- Use `pointer` for JSON files and `pattern`, a regular expression with one group around the value, for anything else.
- `subject` limits a target to one incident subject, such as `tool:search`.

### When it acts and when it asks

| Situation | Result |
| --- | --- |
| Number or choice, `mode = "auto"`, `auto_apply = true`, check passed with the new file loaded | Applied, then observed |
| Any prompt or other text change | Waits for a person |
| Problem or edit suggested by a model | Waits for a person |
| No check configured, or the check never loaded the file | Waits for a person, marked unproven |
| Another change is still being observed, or the daily limit is reached | Waits for a person |
| The check fails with the change | Never offered |
| Authorization problem | Reported with advice. The agent does not edit permissions |

`auto_apply` is off by default. An approval is bound to a digest of the exact change. It fails if the file was edited in the meantime, and it expires after `approval_hours`.

### Make the check test the proposed file

A passing test suite proves nothing if it still reads the old prompt. The agent therefore copies the target files to a temporary folder, runs your check once on the current version and once on the proposed one, and looks for a receipt that the file was opened. Read your files through one function and this works without further setup:

```python
from agentostat import config_path

prompt = config_path("prompts/system.md").read_text(encoding="utf-8")
```

In production the function returns the normal path. During a check it returns the staged copy and records that it was read. Programs in other languages can do the same: resolve files below `AGENTOSTAT_CONFIG_ROOT` when it is set, and append the relative path as a line to the file named by `AGENTOSTAT_CONFIG_RECEIPT`.

A check that fails before and passes after is reported as proven. One that passes both times is reported as safe, which means only that it found no regression.

### After a change

The agent waits for `monitor_runs` runs before it decides. It keeps a change that clearly reduced the failure rate and undoes one that raised it. If the improvement is only partial, the change stays and the incident reopens for the next step. A change with no measurable effect after five times `monitor_runs` is undone too. Undoing never overwrites an edit a person made later. Use `[reload]` with a `command` if your application must be told to read the file again.

Before and after are different traffic, so this comparison is evidence and not a controlled experiment. For high-stakes changes keep `mode = "review"` and use your own staged rollout.

## Review changes

The console shows each proposed change with its evidence, its check result and a diff. The same actions work in a terminal:

```powershell
agentostat status
```

```powershell
agentostat show fix_0123456789ab
```

`show` prints the exact `approve` command including the digest. `decline`, `rollback` and `ignore` take the same ID. Add `--reviewer` to record a name other than your login.

To hear about incidents, set `[notify] webhook_env = "TEAM_WEBHOOK"` and put an https URL in that variable. Messages contain a title and an ID, no trace content. Delivery is attempted up to five times.

## Use it in CI

`scan` checks an OTLP JSON export once and leaves no files behind. It exits with 1 if a finding reaches `--fail-on` (default `high`), 0 if none does and 2 if the input is invalid.

```powershell
agentostat scan artifacts/spans.json --fail-on medium
```

## Optional model help

Rules need no model. With an OpenAI-compatible gateway the agent can also read a sample of runs for problems that rules cannot see, and draft prompt edits.

```toml
[source]
capture_content = true

[model]
base_url = "http://127.0.0.1:4000/v1"
name = "reviewer-2026-01"
review_rate = 0.05
propose = true
max_calls_per_day = 50
```

The key is read from `LITELLM_API_KEY` or the variable in `api_key_env`. When a run names its conversation (`gen_ai.conversation.id`, `session.id` or `Observer.run(conversation=...)`), the review also receives up to ten earlier turns, so it can notice a forgotten detail or a contradiction. Turns are matched by conversation, service, environment and tenant. Set `tenant.id` on your spans if two customers could ever share a conversation ID. If a run names several tenants, no history is sent. The same content is reviewed once, even if a score arrives later.

A model finding is dropped unless it quotes the current run word for word, and an edit is dropped unless it matches the file exactly once. Neither can be applied without a person. This path is tested with simulated responses only. Its accuracy on real traffic has not been measured.

## Data and access

- Without `capture_content` the agent stores names, times, counts, finish reasons and digests. Prompts, answers, tool arguments and results are dropped on arrival. With it, that text is stored in the state file and sent to the configured model, including earlier turns of the same conversation. Tenant IDs are stored as a keyed digest.
- State is one SQLite file, `.agentostat/state.sqlite3`, in a folder that ignores itself in Git. Run facts are deleted after `retention_days`. Incidents, changes and the decision log stay.
- Decisions form a hash chain, so an edited or removed entry in the middle is detectable. Someone who can rewrite the whole file can rebuild the chain.
- `watch` listens on loopback. Any local program can then send traces, and names in them are treated as untrusted. To listen on another address, set `AGENTOSTAT_INGEST_TOKEN`, have exporters send it as a bearer token, and put TLS in front. That token cannot open the console.
- The verify and reload commands run with your permissions and environment. Treat `agentostat.toml` like a CI configuration file and review changes to it.
- One agent process per state file. There is no multi-user sign-in. For shared, authenticated review use the [private services](server.md).

## Settings

Every setting has a default. An unknown key is an error, so a typo cannot silently disable a rule.

| Section | Keys and defaults |
| --- | --- |
| top level | `state`, `detectors = []`, `disabled = []` |
| `[source]` | `kind = "otlp"`, `project = "default"`, `lookback_minutes = 10`, `settle_seconds = 5`, `capture_content = false`, `retention_days = 7` |
| `[limits]` | `identical_tool_calls = 3`, `same_tool_calls = 15`, `run_seconds = 120`, `model_seconds = 60`, `tool_seconds = 30`, `retrieval_seconds = 10`, `run_tokens = 200000`, `evaluations = {}` (minimum score per evaluator), `evaluation_maximums = {}` |
| `[policy]` | `auto_apply = false`, `min_severity = "medium"`, `min_occurrences = 2`, `max_auto_changes_per_day = 3`, `approval_hours = 72`, `monitor_runs = 20`, `auto_rollback = true` |
| `[verify]` | `command`, `timeout_seconds = 300` |
| `[reload]` | `command`, `timeout_seconds = 60` |
| `[notify]` | `webhook_env`, `min_severity = "high"` |
| `[model]` | `base_url`, `name`, `api_key_env = "LITELLM_API_KEY"`, `review_rate = 0`, `propose = false`, `max_calls_per_day = 50`, `timeout_seconds = 60` |
| `[[target]]` | `id`, `file`, `kind`, `fixes`, `subject`, `mode = "review"`, `pointer` or `pattern`, `minimum`, `maximum`, `factor`, `choices`, `guidance` |
