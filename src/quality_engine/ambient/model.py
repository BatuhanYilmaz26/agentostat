"""Vendor-neutral view of one agent run, distilled from ordinary GenAI spans.

Attribute names differ between OpenTelemetry GenAI, OpenInference, OpenLLMetry and Langfuse.
``distill`` maps them onto one small ``Step`` record and drops everything else, so prompts,
outputs and tool arguments are never stored unless the operator turns content capture on.
"""

import hashlib
import hmac
import json
import re
from collections.abc import Mapping, Sequence
from enum import StrEnum
from functools import cached_property
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from quality_engine.telemetry.otel import NormalizedSpan


class Kind(StrEnum):
    MODEL = "model"
    TOOL = "tool"
    RETRIEVAL = "retrieval"
    AGENT = "agent"
    EVALUATION = "evaluation"
    OTHER = "step"


class Severity(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"

    @property
    def rank(self) -> int:
        return list(Severity).index(self)


_KINDS: dict[str, Kind] = {
    # OpenTelemetry gen_ai.operation.name
    "chat": Kind.MODEL,
    "generate_content": Kind.MODEL,
    "text_completion": Kind.MODEL,
    "execute_tool": Kind.TOOL,
    "retrieval": Kind.RETRIEVAL,
    "invoke_agent": Kind.AGENT,
    "create_agent": Kind.AGENT,
    "invoke_workflow": Kind.AGENT,
    # OpenInference, OpenLLMetry and Langfuse kinds, lowercased
    "llm": Kind.MODEL,
    "generation": Kind.MODEL,
    "completion": Kind.MODEL,
    "tool": Kind.TOOL,
    "retriever": Kind.RETRIEVAL,
    "agent": Kind.AGENT,
    "chain": Kind.AGENT,
    "workflow": Kind.AGENT,
    "evaluator": Kind.EVALUATION,
    "evaluation": Kind.EVALUATION,
    "task": Kind.OTHER,
}
_KIND_KEYS = (
    "gen_ai.operation.name",
    "openinference.span.kind",
    "traceloop.span.kind",
    "langfuse.observation.type",
    "llm.request.type",
)
_CONVERSATION = (
    "gen_ai.conversation.id",
    "session.id",
    "langfuse.session.id",
    "traceloop.association.properties.session_id",
)
_ARGUMENTS = ("gen_ai.tool.call.arguments", "traceloop.entity.input", "input.value")
_CONTENT = {
    "input": ("gen_ai.input.messages", "input.value", "gen_ai.retrieval.query.text"),
    "output": ("gen_ai.output.messages", "output.value", "gen_ai.tool.call.result"),
    "documents": ("gen_ai.retrieval.documents",),
}
_OI_DOCUMENT = re.compile(r"^retrieval\.documents\.(\d+)\.")
_CHOICE_FINISH = re.compile(r"^gen_ai\.completion\.\d+\.finish_reason$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
MAX_CONTENT = 8_000


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class Evaluation(_Frozen):
    """One host-side or online evaluator result attached to a span."""

    name: str
    label: str | None = None
    score: float | None = None
    error: str | None = Field(default=None, description="Why the evaluator gave no result")

    @property
    def available(self) -> bool:
        return self.score is not None or self.label is not None


class Step(_Frozen):
    """The facts about one span that detectors may use."""

    trace_id: str
    span_id: str
    parent_id: str | None = None
    kind: Kind = Kind.OTHER
    name: str
    start_ns: int = 0
    end_ns: int = 0
    error: str | None = None
    service: str | None = None
    environment: str | None = None
    revision: str | None = None
    conversation: str | None = None
    tenant: str | None = Field(default=None, description="Keyed digest, never the value")
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    finish: tuple[str, ...] = ()
    arguments: str | None = Field(default=None, description="Keyed digest, never the value")
    documents: int | None = None
    evaluations: tuple[Evaluation, ...] = ()
    approval: Literal["granted", "missing"] | None = None
    event: str | None = Field(default=None, description="Validated agentostat.event projection")
    content: dict[str, str] = Field(default_factory=dict)

    @property
    def subject(self) -> str:
        return f"{self.kind}:{self.name}"

    @property
    def seconds(self) -> float:
        return max(0, self.end_ns - self.start_ns) / 1e9


class Run(_Frozen):
    """All steps of one trace, ordered by start time."""

    trace_id: str
    steps: tuple[Step, ...] = Field(min_length=1)

    @cached_property
    def work(self) -> tuple[Step, ...]:
        """What the application did. A score can arrive hours later from another service."""
        return tuple(s for s in self.steps if s.kind != Kind.EVALUATION) or self.steps

    def _values(self, field: str) -> set[Any]:
        for steps in (self.work, self.steps):
            if values := {v for step in steps if (v := getattr(step, field)) is not None}:
                return values
        return set()

    def _only(self, field: str) -> str | None:
        """Return a value only when every step that reports it agrees."""
        values = self._values(field)
        return str(next(iter(values))) if len(values) == 1 else None

    @cached_property
    def service(self) -> str:
        return self._only("service") or "unknown"

    @cached_property
    def environment(self) -> str:
        return self._only("environment") or "unknown"

    @cached_property
    def revision(self) -> str | None:
        return self._only("revision")

    @cached_property
    def conversation(self) -> str | None:
        return self._only("conversation")

    @cached_property
    def thread(self) -> str | None:
        """Identifies one conversation of one tenant. None if that would have to be guessed."""
        if self.conversation is None or len(self._values("tenant")) > 1:
            return None
        parts = [self._only("tenant"), self.service, self.environment, self.conversation]
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()

    @cached_property
    def children(self) -> dict[str, list[Step]]:
        result: dict[str, list[Step]] = {}
        for step in self.steps:
            if step.parent_id is not None:
                result.setdefault(step.parent_id, []).append(step)
        return result

    def descendants(self, step: Step) -> list[Step]:
        found: list[Step] = []
        seen = {step.span_id}
        queue = [step.span_id]
        while queue:
            for child in self.children.get(queue.pop(), []):
                if child.span_id not in seen:
                    seen.add(child.span_id)
                    found.append(child)
                    queue.append(child.span_id)
        return found

    def of(self, kind: Kind) -> list[Step]:
        return [step for step in self.steps if step.kind == kind]

    @cached_property
    def missing_parents(self) -> int:
        known = {step.span_id for step in self.steps}
        return sum(s.parent_id is not None and s.parent_id not in known for s in self.steps)

    @cached_property
    def started(self) -> float:
        return min(step.start_ns for step in self.work) / 1e9

    @cached_property
    def seconds(self) -> float:
        first = min(step.start_ns for step in self.work)
        return max(0, max(step.end_ns for step in self.work) - first) / 1e9

    @cached_property
    def tokens(self) -> int:
        """Sum leaf model calls. Wrappers often repeat the usage of the call they wrap."""
        return sum(
            (step.input_tokens or 0) + (step.output_tokens or 0)
            for step in self.of(Kind.MODEL)
            if not any(child.kind == Kind.MODEL for child in self.descendants(step))
        )

    @cached_property
    def subjects(self) -> frozenset[str]:
        """What this run exercised. Used as the denominator for failure rates."""
        return frozenset(
            {"run"}
            | {step.subject for step in self.steps}
            | {f"evaluation:{e.name}" for s in self.steps for e in s.evaluations if e.available}
        )


def runs_from_steps(steps: Sequence[Step]) -> list[Run]:
    traces: dict[str, dict[str, Step]] = {}
    for step in steps:
        traces.setdefault(step.trace_id, {})[step.span_id] = step
    return [
        Run(
            trace_id=trace,
            steps=tuple(sorted(items.values(), key=lambda s: (s.start_ns, s.span_id))),
        )
        for trace, items in traces.items()
    ]


def label(value: object, limit: int = 120) -> str:
    """Bound an identifier before it reaches storage, a terminal or a page."""
    return _CONTROL.sub(" ", str(value)).strip()[:limit]


def _first(attrs: Mapping[str, Any], keys: Sequence[str]) -> Any:
    return next((attrs[key] for key in keys if attrs.get(key) not in (None, "")), None)


def _integer(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = int(value)
    except (ValueError, OverflowError):
        return None
    return number if 0 <= number < 2**53 else None


def _json(value: Any) -> Any:
    if isinstance(value, str) and value[:1] in ("[", "{"):
        try:
            return json.loads(value)
        except (ValueError, RecursionError):
            return value
    return value


def _documents(attrs: Mapping[str, Any]) -> int | None:
    count = _integer(attrs.get("agentostat.retrieval.count"))
    if count is not None:
        return count
    for key in ("gen_ai.retrieval.documents", "retrieval.documents"):
        value = _json(attrs.get(key))
        if isinstance(value, (list, tuple)):
            return len(value)
    indexes = {match[1] for key in attrs if (match := _OI_DOCUMENT.match(key))}
    return len(indexes) or None


def _finish(attrs: Mapping[str, Any]) -> tuple[str, ...]:
    raw = _json(attrs.get("gen_ai.response.finish_reasons"))
    values = list(raw) if isinstance(raw, (list, tuple)) else [raw] if raw else []
    values += [value for key, value in attrs.items() if _CHOICE_FINISH.match(key) and value]
    return tuple(sorted({label(value, 40).lower() for value in values}))


def _evaluations(attrs: Mapping[str, Any]) -> tuple[Evaluation, ...]:
    raw = _json(attrs.get("agentostat.evaluations"))
    rows = [row for row in raw if isinstance(row, dict)] if isinstance(raw, list) else []
    if attrs.get("gen_ai.evaluation.name"):
        rows.append(
            {
                "name": attrs["gen_ai.evaluation.name"],
                "label": attrs.get("gen_ai.evaluation.score.label"),
                "score": attrs.get("gen_ai.evaluation.score.value"),
                "error": attrs.get("error.type"),
            }
        )
    result = []
    for row in rows[:32]:
        score, name = row.get("score"), row.get("name")
        if not name:
            continue
        number = (
            float(score)
            if isinstance(score, (int, float)) and not isinstance(score, bool) and score == score
            else None
        )
        result.append(
            Evaluation(
                name=label(name, 80),
                label=label(row["label"], 40).lower() if row.get("label") is not None else None,
                score=number if number is None or abs(number) != float("inf") else None,
                error=label(row["error"], 80) if row.get("error") else None,
            )
        )
    return tuple(result)


def _approval(attrs: Mapping[str, Any]) -> Literal["granted", "missing"] | None:
    """Only judge approval when the host says it was required for a call that executed."""
    if attrs.get("agentostat.tool.approval_required") is not True:
        return None
    if attrs.get("agentostat.tool.status", "success") != "success":
        return None
    return "granted" if attrs.get("agentostat.tool.approved") is True else "missing"


def distill(span: NormalizedSpan, *, secret: bytes, capture_content: bool = False) -> Step:
    """Reduce a span to the facts detectors need."""
    attrs = span.attributes
    raw_kind = next(
        (
            _KINDS[value]
            for key in _KIND_KEYS
            if (value := str(attrs.get(key) or "").lower()) in _KINDS
        ),
        None,
    )
    kind = raw_kind or _KINDS.get(str(span.operation_name or "").lower(), Kind.OTHER)
    model = _first(attrs, ("gen_ai.response.model", "gen_ai.request.model", "llm.model_name"))
    named = {
        Kind.MODEL: _first(attrs, ("gen_ai.request.model", "llm.model_name")) or model,
        Kind.TOOL: _first(attrs, ("gen_ai.tool.name", "tool.name", "traceloop.entity.name")),
        Kind.RETRIEVAL: attrs.get("gen_ai.data_source.id"),
        Kind.AGENT: _first(attrs, ("gen_ai.agent.name", "gen_ai.workflow.name")),
    }.get(kind)
    arguments = _first(attrs, _ARGUMENTS) if kind == Kind.TOOL else None
    digest = attrs.get("agentostat.tool.arguments.digest")
    if digest is None and arguments is not None:
        canonical = json.dumps(_json(arguments), sort_keys=True, default=str)
        digest = hmac.new(secret, canonical.encode(), hashlib.sha256).hexdigest()
    error = attrs.get("error.type") or (
        attrs.get("exception.type") or "error" if span.status == "error" else None
    )
    content = {}
    if capture_content:
        for name, keys in _CONTENT.items():
            value = _first(attrs, keys)
            if value is not None:
                body = value if isinstance(value, str) else json.dumps(value, default=str)
                content[name] = body[:MAX_CONTENT]
    tenant = [attrs.get("tenant.id"), attrs.get("agentostat.project.id")]
    revision = _first(attrs, ("agent.revision", "gen_ai.agent.version", "service.version"))
    event = attrs.get("agentostat.event")

    def text(value: Any) -> str | None:
        return label(value) or None if value is not None else None

    return Step(
        trace_id=label(span.trace_id, 64),
        span_id=label(span.span_id, 64),
        parent_id=label(span.parent_span_id, 64) if span.parent_span_id else None,
        kind=kind,
        name=label(named or span.name) or "unnamed",
        start_ns=span.start_time_ns,
        end_ns=span.end_time_ns,
        error=text(error),
        service=text(attrs.get("service.name")),
        environment=text(_first(attrs, ("deployment.environment.name", "deployment.environment"))),
        revision=text(revision),
        conversation=text(_first(attrs, _CONVERSATION)),
        tenant=hmac.new(
            secret, json.dumps(tenant, default=str).encode(), hashlib.sha256
        ).hexdigest()
        if any(tenant)
        else None,
        model=text(model),
        input_tokens=_integer(
            _first(
                attrs,
                (
                    "gen_ai.usage.input_tokens",
                    "gen_ai.usage.prompt_tokens",
                    "llm.token_count.prompt",
                ),
            )
        ),
        output_tokens=_integer(
            _first(
                attrs,
                (
                    "gen_ai.usage.output_tokens",
                    "gen_ai.usage.completion_tokens",
                    "llm.token_count.completion",
                ),
            )
        ),
        finish=_finish(attrs),
        arguments=label(digest, 64) if digest is not None else None,
        documents=_documents(attrs) if kind == Kind.RETRIEVAL else None,
        evaluations=_evaluations(attrs),
        approval=_approval(attrs),
        event=event if isinstance(event, str) and len(event) <= 65_536 else None,
        content=content,
    )
