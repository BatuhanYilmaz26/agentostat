"""Deterministic detectors. Each one reads a run and reports what it can prove from it."""

import importlib
import json
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from math import exp, lgamma

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from quality_engine.ambient.config import AmbientConfig, Limits
from quality_engine.ambient.model import Kind, Run, Severity, Step
from quality_engine.replay.engine import evaluate_envelope
from quality_engine.replay.loader import canonical_digest
from quality_engine.replay.otel_importer import (
    ATTRIBUTE,
    Projection,
    build_envelope,
    project_span,
)

_TRUNCATED = {"length", "max_tokens", "max_output_tokens", "model_length", "incomplete"}
_BLOCKED = {"content_filter", "content_filtered", "refusal", "safety", "recitation", "blocklist"}
_FAILING = {
    *("fail", "failed", "false", "incorrect", "unsafe", "ungrounded", "bad", "no"),
    *("hallucinated", "unfaithful", "unsupported", "not_relevant", "irrelevant", "toxic"),
}
_TRANSIENT = ("timeout", "429", "ratelimit", "rate_limit", "503", "502", "overloaded", "connection")


class Finding(BaseModel):
    """One observed problem in one run."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    detector: str = Field(min_length=1, max_length=64)
    severity: Severity
    subject: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=300)
    cause: str = Field(default="", max_length=120, description="Separates distinct mechanisms")
    layer: str = Field(default="unknown", max_length=40)
    span_id: str | None = None
    source: str = Field(default="rule", pattern="^(rule|evaluator|model)$")
    evidence: dict[str, JsonValue] = Field(default_factory=dict)

    def fingerprint(self, service: str, environment: str) -> str:
        """Same service, detector, subject and cause means the same incident."""
        return canonical_digest([service, environment, self.detector, self.subject, self.cause])


Detector = Callable[[Run, Limits], Iterable[Finding]]


def operation_failed(run: Run, _: Limits) -> Iterator[Finding]:
    """Report the deepest failing step, not every ancestor the error passed through."""
    for step in run.steps:
        if step.error is None or any(c.error for c in run.descendants(step)):
            continue
        recovered = any(
            s.subject == step.subject and s.error is None and s.start_ns >= step.end_ns
            for s in run.steps
        )
        transient = any(token in step.error.lower().replace(" ", "") for token in _TRANSIENT)
        yield Finding(
            detector="operation_failed",
            severity=Severity.LOW if recovered else Severity.HIGH,
            subject=step.subject,
            cause=step.error + (":recovered" if recovered else ""),
            title=f"{step.name} failed with {step.error}"
            + (" and a later attempt succeeded" if recovered else ""),
            layer="upstream_api" if transient or step.kind == Kind.MODEL else "tool_schema",
            span_id=step.span_id,
            evidence={"error": step.error, "recovered": recovered},
        )


def tool_loop(run: Run, limits: Limits) -> Iterator[Finding]:
    """Successful repeats of one call. Failed attempts are retries, reported separately."""
    tools = [step for step in run.of(Kind.TOOL) if step.error is None]
    identical = Counter((s.subject, s.arguments) for s in tools if s.arguments is not None)
    reported = set()
    for (subject, arguments), count in identical.items():
        if count >= limits.identical_tool_calls and subject not in reported:
            reported.add(subject)
            last = [s for s in tools if (s.subject, s.arguments) == (subject, arguments)][-1]
            yield Finding(
                detector="tool_loop",
                severity=Severity.MEDIUM,
                subject=subject,
                cause="identical",
                title=f"{last.name} was called {count} times with the same arguments",
                layer="prompt_instruction",
                span_id=last.span_id,
                evidence={"calls": count, "limit": limits.identical_tool_calls},
            )
    for subject, count in Counter(s.subject for s in tools).items():
        if count >= limits.same_tool_calls and subject not in reported:
            last = [s for s in tools if s.subject == subject][-1]
            yield Finding(
                detector="tool_loop",
                severity=Severity.MEDIUM,
                subject=subject,
                cause="volume",
                title=f"{last.name} was called {count} times in one run",
                layer="prompt_instruction",
                span_id=last.span_id,
                evidence={"calls": count, "limit": limits.same_tool_calls},
            )


def empty_retrieval(run: Run, _: Limits) -> Iterator[Finding]:
    """No documents came back, yet a model still produced an answer afterwards."""
    searches: dict[str, list[Step]] = {}
    for step in run.of(Kind.RETRIEVAL):
        searches.setdefault(step.subject, []).append(step)
    for subject, steps in searches.items():
        if any(s.documents != 0 or s.error for s in steps):
            continue
        last = steps[-1]
        if any(m.start_ns >= last.end_ns and not m.error for m in run.of(Kind.MODEL)):
            yield Finding(
                detector="empty_retrieval",
                severity=Severity.MEDIUM,
                subject=subject,
                title=f"The model answered after {last.name} returned no documents",
                layer="retriever_config",
                span_id=last.span_id,
                evidence={"searches": len(steps), "documents": 0},
            )


def model_output(run: Run, _: Limits) -> Iterator[Finding]:
    for step in run.of(Kind.MODEL):
        reasons = set(step.finish)
        for name, matched, title, layer in (
            ("truncated_output", reasons & _TRUNCATED, "hit its output limit", "model_config"),
            ("blocked_output", reasons & _BLOCKED, "refused or was filtered", "prompt_instruction"),
        ):
            if matched:
                yield Finding(
                    detector=name,
                    severity=Severity.MEDIUM,
                    subject=step.subject,
                    title=f"{step.name} {title}",
                    layer=layer,
                    span_id=step.span_id,
                    evidence={
                        "finish_reason": sorted(matched)[0],
                        "output_tokens": step.output_tokens,
                    },
                )


def budgets(run: Run, limits: Limits) -> Iterator[Finding]:
    ceilings = {
        Kind.MODEL: limits.model_seconds,
        Kind.TOOL: limits.tool_seconds,
        Kind.RETRIEVAL: limits.retrieval_seconds,
    }
    slow = False
    for step in run.steps:
        ceiling = ceilings.get(step.kind)
        if ceiling is not None and step.seconds > ceiling:
            slow = True
            yield Finding(
                detector="slow_operation",
                severity=Severity.MEDIUM,
                subject=step.subject,
                title=f"{step.name} took longer than {ceiling:g} s",
                layer="upstream_api",
                span_id=step.span_id,
                evidence={"seconds": round(step.seconds, 3), "limit": ceiling},
            )
    if run.seconds > limits.run_seconds and not slow:
        yield Finding(
            detector="slow_operation",
            severity=Severity.MEDIUM,
            subject="run",
            title=f"The run took longer than {limits.run_seconds:g} s",
            layer="orchestration",
            evidence={"seconds": round(run.seconds, 3), "limit": limits.run_seconds},
        )
    if run.tokens > limits.run_tokens:
        yield Finding(
            detector="token_budget",
            severity=Severity.MEDIUM,
            subject="run",
            title=f"The run used more than {limits.run_tokens} tokens",
            layer="orchestration",
            evidence={"tokens": run.tokens, "limit": limits.run_tokens},
        )


def unapproved_action(run: Run, _: Limits) -> Iterator[Finding]:
    for step in run.steps:
        if step.approval == "missing":
            yield Finding(
                detector="unapproved_action",
                severity=Severity.CRITICAL,
                subject=step.subject,
                title=f"{step.name} executed without its required approval",
                layer="authorization",
                span_id=step.span_id,
            )


def evaluation_failed(run: Run, limits: Limits) -> Iterator[Finding]:
    """Act on scores the application already produces, such as groundedness or feedback."""
    for step in run.steps:
        for item in step.evaluations:
            if not item.available:
                # An evaluator outage is missing evidence, neither a pass nor a defect.
                yield Finding(
                    detector="evaluation_unavailable",
                    severity=Severity.LOW,
                    subject=f"evaluator:{item.name}",
                    cause=item.error or "",
                    title=f"{item.name} returned no result",
                    layer="telemetry",
                    span_id=step.span_id,
                    source="evaluator",
                    evidence={"error": item.error},
                )
                continue
            minimum = limits.evaluations.get(item.name)
            maximum = limits.evaluation_maximums.get(item.name)
            low = minimum is not None and item.score is not None and item.score < minimum
            high = maximum is not None and item.score is not None and item.score > maximum
            # The operator's limits outrank the evaluator's own label when both can apply.
            judged = item.score is not None and (minimum is not None or maximum is not None)
            if low or high or (not judged and item.label in _FAILING):
                yield Finding(
                    detector="evaluation_failed",
                    severity=Severity.HIGH,
                    subject=f"evaluation:{item.name}",
                    title=f"{item.name} fell below its threshold"
                    if low
                    else f"{item.name} rose above its limit"
                    if high
                    else f"{item.name} was labelled {item.label}",
                    layer="prompt_instruction",
                    span_id=step.span_id,
                    source="evaluator",
                    evidence={
                        "score": item.score,
                        "minimum": minimum,
                        "maximum": maximum,
                        "label": item.label,
                    },
                )


def evidence_check(run: Run, _: Limits) -> Iterator[Finding]:
    """Run the deterministic replay checks on any ``agentostat.event`` projections."""
    groups: dict[str, list[Projection]] = {}
    for step in run.steps:
        if step.event is None:
            continue
        try:
            item = project_span(
                {
                    "traceId": step.trace_id,
                    "spanId": step.span_id,
                    "attributes": [{"key": ATTRIBUTE, "value": {"stringValue": step.event}}],
                }
            )
        except (ValueError, KeyError, TypeError, RecursionError):
            item = None
        if item is None:
            yield Finding(
                detector="evidence_check",
                severity=Severity.LOW,
                subject="evidence",
                cause="malformed",
                title="A span carries an invalid evidence projection",
                layer="telemetry",
                span_id=step.span_id,
            )
            continue
        groups.setdefault(item.case_id, []).append(item)
    for case, group in groups.items():
        try:
            results = evaluate_envelope(build_envelope(case, group))
        except ValueError:
            continue
        for result in results:
            if result.verdict == "pass":
                continue
            failed = result.verdict == "fail"
            yield Finding(
                detector="evidence_check",
                severity=Severity.HIGH if failed else Severity.LOW,
                subject=f"evidence:{result.check_id}",
                cause=result.reason,
                title=f"{result.check_id} {'failed' if failed else 'is inconclusive'}: "
                f"{result.reason}",
                layer="agent_claim",
                evidence={"case": case, "events": json.dumps(result.evidence_ids)},
            )


def telemetry_gap(run: Run, _: Limits) -> Iterator[Finding]:
    if run.missing_parents:
        yield Finding(
            detector="telemetry_gap",
            severity=Severity.LOW,
            subject="run",
            title="Spans are missing, so this run was judged on partial evidence",
            layer="telemetry",
            evidence={"missing_parents": run.missing_parents},
        )


BUILTIN: dict[str, Detector] = {
    "operation_failed": operation_failed,
    "tool_loop": tool_loop,
    "empty_retrieval": empty_retrieval,
    "model_output": model_output,
    "budgets": budgets,
    "unapproved_action": unapproved_action,
    "evaluation_failed": evaluation_failed,
    "evidence_check": evidence_check,
    "telemetry_gap": telemetry_gap,
}


def load_detectors(config: AmbientConfig) -> dict[str, Detector]:
    """Combine built-ins with the operator's own ``module:function`` detectors."""
    unknown = set(config.disabled) - set(BUILTIN)
    if unknown:
        raise ValueError(f"Unknown detectors in disabled: {', '.join(sorted(unknown))}")
    chosen = {name: check for name, check in BUILTIN.items() if name not in config.disabled}
    root = str(config.root.resolve())
    if config.detectors and root not in sys.path:
        # Appended, so a project file can never shadow an installed module.
        sys.path.append(root)
    for path in config.detectors:
        module, separator, name = path.partition(":")
        if not separator or path in chosen:
            raise ValueError(f"Expected a unique module:function detector, got {path!r}")
        check = getattr(importlib.import_module(module), name)
        if not callable(check):
            raise ValueError(f"Detector {path!r} is not callable")
        chosen[path] = check
    return chosen


def inspect(run: Run, detectors: dict[str, Detector], limits: Limits) -> list[Finding]:
    """Run every detector. One broken detector must not blind the others."""
    found: dict[str, Finding] = {}
    for name, detector in detectors.items():
        try:
            results = list(detector(run, limits))
        except Exception as exc:  # A host-supplied detector can raise anything.
            results = [
                Finding(
                    detector="detector_crashed",
                    severity=Severity.MEDIUM,
                    subject=f"detector:{name}"[:200],
                    cause=type(exc).__name__,
                    title=f"Detector {name[:80]} raised {type(exc).__name__}",
                    layer="telemetry",
                )
            ]
        for finding in results:
            key = finding.fingerprint(run.service, run.environment)
            if key not in found or finding.severity.rank > found[key].severity.rank:
                found[key] = finding
    return sorted(found.values(), key=lambda f: -f.severity.rank)


def rate_increase(before: tuple[int, int], after: tuple[int, int]) -> float:
    """One-sided Fisher exact p-value that ``after`` fails more often than ``before``.

    Arguments are (failures, runs). Exact for small samples, which is all a fresh deployment
    has. Returns 1.0 when either side is empty.
    """
    (a, n), (b, m) = before, after
    if not (0 <= a <= n and 0 <= b <= m):
        raise ValueError("Failures cannot exceed runs")
    if not n or not m:
        return 1.0

    def choose(total: int, k: int) -> float:
        return lgamma(total + 1) - lgamma(k + 1) - lgamma(total - k + 1)

    failures = a + b
    norm = choose(n + m, failures)
    return min(
        1.0,
        sum(
            exp(choose(m, k) + choose(n, failures - k) - norm)
            for k in range(b, min(m, failures) + 1)
            if failures - k <= n
        ),
    )
