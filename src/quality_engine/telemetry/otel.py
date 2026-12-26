"""OpenTelemetry GenAI (`gen_ai.*`) instrumentation and SessionTrajectory normalizer."""

import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any, Literal

from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter
from opentelemetry.trace import Span, Status, StatusCode, Tracer
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic import BaseModel, ConfigDict, Field

from quality_engine.config import Settings, get_settings
from quality_engine.schemas import InteractionContext, RetrievalEvent, ToolExecutionEvent


class NormalizedSpan(BaseModel):
    """Backend-agnostic span representation consumed by AQuA and span-based CI evals."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    trace_id: str = Field(min_length=1)
    span_id: str = Field(min_length=1)
    parent_span_id: str | None = None
    name: str = Field(min_length=1)
    operation_name: str | None = None
    start_time_ns: int = Field(ge=0)
    end_time_ns: int = Field(ge=0)
    status: Literal["ok", "error", "unset"] = "ok"
    attributes: dict[str, Any] = Field(default_factory=dict)

    @property
    def duration_ms(self) -> float:
        """Span duration in milliseconds."""
        return max(0.0, (self.end_time_ns - self.start_time_ns) / 1_000_000.0)


class SessionTrajectory(BaseModel):
    """Multi-turn session grouped by `gen_ai.conversation.id`, independent of host framework."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str | None = None
    project_id: str | None = None
    environment: str | None = None
    run_id: str | None = None
    conversation_id: str = Field(min_length=1)
    agent_revision: str | None = None
    kb_version: str | None = None
    spans: list[NormalizedSpan] = Field(default_factory=list)

    def tool_spans(self) -> list[NormalizedSpan]:
        """Return all `execute_tool` spans in chronological order."""
        return [s for s in self.spans if s.operation_name == "execute_tool"]

    def retrieval_spans(self) -> list[NormalizedSpan]:
        """Return all `retrieval` spans in chronological order."""
        return [s for s in self.spans if s.operation_name == "retrieval"]

    def error_spans(self) -> list[NormalizedSpan]:
        """Return spans ending in error status or carrying an `error.type` attribute."""
        return [s for s in self.spans if s.status == "error" or "error.type" in s.attributes]

    def orphan_span_ids(self) -> list[str]:
        """Return span IDs referencing a missing parent span within this trajectory."""
        known = {(s.trace_id, s.span_id) for s in self.spans}
        return [
            s.span_id
            for s in self.spans
            if s.parent_span_id is not None and (s.trace_id, s.parent_span_id) not in known
        ]

    @property
    def is_trace_complete(self) -> bool:
        """Check each trace is a single rooted tree, even when a session spans traces."""
        parents = {(s.trace_id, s.span_id): s.parent_span_id for s in self.spans}
        if not parents or len(parents) != len(self.spans):
            return False
        roots: set[str] = set()
        visited: set[tuple[str, str]] = set()
        for trace, span in parents:
            path: set[tuple[str, str]] = set()
            node = trace, span
            while node not in visited:
                if node in path or node not in parents:
                    return False
                path.add(node)
                parent = parents[node]
                if parent is None:
                    if trace in roots:
                        return False
                    roots.add(trace)
                    break
                node = trace, parent
            visited.update(path)
        return True


def build_tracer_provider(
    service_name: str = "agentostat",
    settings: Settings | None = None,
    exporter: SpanExporter | None = None,
) -> TracerProvider:
    """Create a TracerProvider exporting OTLP/HTTP spans to the PII-redacting Collector."""
    cfg = settings or get_settings()
    resource = Resource.create(
        attributes={
            SERVICE_NAME: service_name,
            "service.version": cfg.agent_revision,
            "kb.version": cfg.kb_version,
        }
    )
    provider = TracerProvider(resource=resource)
    if exporter is not None:
        # Custom/in-memory exporters use SimpleSpanProcessor for deterministic immediate flush.
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    else:
        otlp_exporter = OTLPSpanExporter(
            endpoint=f"{cfg.otel_exporter_otlp_endpoint.rstrip('/')}/v1/traces"
        )
        provider.add_span_processor(BatchSpanProcessor(otlp_exporter))
    return provider


def current_traceparent() -> str | None:
    """Serialize the active OpenTelemetry span context into a W3C `traceparent` header."""
    carrier: dict[str, str] = {}
    TraceContextTextMapPropagator().inject(carrier)
    return carrier.get("traceparent")


@contextmanager
def operation_span(
    tracer: Tracer,
    name: str,
    context: InteractionContext,
    *,
    parent: str | None = None,
) -> Iterator[Span]:
    """Stamp errors without exporting exception text, stack locals or model inputs."""
    remote = TraceContextTextMapPropagator().extract({"traceparent": parent}) if parent else None
    with tracer.start_as_current_span(
        name, context=remote, record_exception=False, set_status_on_exception=False
    ) as span:
        span.set_attributes(context.to_otel_attributes())
        try:
            yield span
        except Exception as exc:
            span.set_attribute("error.type", type(exc).__name__)
            span.set_status(StatusCode.ERROR)
            span.add_event("exception", {"exception.type": type(exc).__name__})
            raise


def populate_retrieval_span(
    span: Span,
    context: InteractionContext,
    event: RetrievalEvent,
    *,
    capture_content: bool = False,
) -> None:
    """Attach canonical `gen_ai.retrieval` attributes onto an active OpenTelemetry span."""
    span.set_attribute("gen_ai.operation.name", "retrieval")
    span.set_attribute("gen_ai.retrieval.top_k", event.top_k)
    span.set_attribute("gen_ai.data_source.id", event.data_source_id)
    # The count is safe without content capture and is what reveals an empty retrieval.
    span.set_attribute("agentostat.retrieval.count", len(event.documents))
    for key, value in context.to_otel_attributes().items():
        span.set_attribute(key, value)
    if capture_content:
        span.set_attribute("gen_ai.retrieval.query.text", event.query_text)
        span.set_attribute("gen_ai.retrieval.documents", json.dumps(event.to_otel_documents()))


def record_retrieval_span(
    tracer: Tracer,
    context: InteractionContext,
    event: RetrievalEvent,
    *,
    capture_content: bool = False,
) -> None:
    """Emit a canonical `gen_ai.retrieval` span for RAG observability and AQuA RCA."""
    with tracer.start_as_current_span("retrieval") as span:
        populate_retrieval_span(span, context, event, capture_content=capture_content)


def record_tool_span(
    tracer: Tracer,
    context: InteractionContext,
    event: ToolExecutionEvent,
    *,
    capture_content: bool = False,
) -> None:
    """Emit a canonical `execute_tool {tool_name}` span conforming to OTel GenAI SemConv."""
    with tracer.start_as_current_span(f"execute_tool {event.tool_name}") as span:
        for key, value in context.to_otel_attributes().items():
            span.set_attribute(key, value)
        for key, value in event.to_otel_attributes().items():
            span.set_attribute(key, value)
        span.set_attribute("agentostat.tool.risk_tier", str(event.risk_tier))
        span.set_attribute("agentostat.tool.status", event.status)
        if capture_content:
            span.set_attribute("gen_ai.tool.call.arguments", json.dumps(event.arguments))
        if event.status == "error":
            span.set_status(Status(StatusCode.ERROR, event.error_type or "tool_error"))
        else:
            span.set_status(Status(StatusCode.OK))


def normalize_readable_spans(spans: Sequence[ReadableSpan]) -> list[SessionTrajectory]:
    """Group OpenTelemetry `ReadableSpan` objects by `gen_ai.conversation.id`."""
    records: list[tuple[str, NormalizedSpan]] = []
    for raw in spans:
        if raw.context is None:
            continue
        attrs = dict(raw.attributes or {})
        conv_id = str(
            attrs.get("gen_ai.conversation.id")
            or attrs.get("session.id")
            or f"trace-{raw.context.trace_id:032x}"
        )
        status_code = raw.status.status_code
        status: Literal["ok", "error", "unset"] = (
            "error"
            if status_code == StatusCode.ERROR
            else ("ok" if status_code == StatusCode.OK else "unset")
        )
        normalized = NormalizedSpan(
            trace_id=f"{raw.context.trace_id:032x}",
            span_id=f"{raw.context.span_id:016x}",
            parent_span_id=f"{raw.parent.span_id:016x}" if raw.parent is not None else None,
            name=raw.name,
            operation_name=str(attrs["gen_ai.operation.name"])
            if "gen_ai.operation.name" in attrs
            else None,
            start_time_ns=raw.start_time or 0,
            end_time_ns=raw.end_time or 0,
            status=status,
            attributes=attrs,
        )
        records.append((conv_id, normalized))
    return group_spans(records)


_SCOPE_KEYS = (
    "tenant.id",
    "agentostat.project.id",
    "deployment.environment.name",
    "agentostat.run.id",
)


def group_spans(records: Sequence[tuple[str, NormalizedSpan]]) -> list[SessionTrajectory]:
    """Never merge tenants or attribute a mixed-revision session to one deployment.

    Most instrumentation stamps scope on the root span only. A span without a scope value
    inherits it from its own trace when that trace carries exactly one value. Conflicting
    values are never resolved by guessing, so those spans stay in separate groups.
    """
    stamped: dict[tuple[str, str], set[str]] = {}
    for conv_id, span in records:
        if conv_id != f"trace-{span.trace_id}":
            stamped.setdefault((span.trace_id, "conversation"), set()).add(conv_id)
        for key in _SCOPE_KEYS:
            value = span.attributes.get(key)
            if value is None:
                continue
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Invalid telemetry scope")
            stamped.setdefault((span.trace_id, key), set()).add(value)

    def inherit(span: NormalizedSpan, key: str, own: str | None) -> str | None:
        values = stamped.get((span.trace_id, key), set())
        return next(iter(values)) if own is None and len(values) == 1 else own

    groups: dict[
        tuple[str | None, str, str | None, str | None, str | None], list[NormalizedSpan]
    ] = {}
    for conv_id, span in records:
        tenant, project, environment, run = (
            inherit(span, key, span.attributes.get(key)) for key in _SCOPE_KEYS
        )
        fallback = f"trace-{span.trace_id}"
        own = None if conv_id == fallback else conv_id
        conversation = inherit(span, "conversation", own) or fallback
        groups.setdefault((tenant, conversation, project, environment, run), []).append(span)

    def common(items: list[NormalizedSpan], key: str) -> str | None:
        if any(not s.attributes.get(key) for s in items):
            return None
        values = {str(s.attributes[key]) for s in items}
        return next(iter(values)) if len(values) == 1 else None

    return [
        SessionTrajectory(
            tenant_id=tenant,
            project_id=project,
            environment=environment,
            run_id=run,
            conversation_id=conv,
            agent_revision=common(items, "agent.revision"),
            kb_version=common(items, "kb.version"),
            spans=sorted(items, key=lambda span: (span.start_time_ns, span.span_id)),
        )
        for (tenant, conv, project, environment, run), items in groups.items()
    ]
