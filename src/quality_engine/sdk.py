"""Small instrumentation helper for applications that have no tracing yet.

Apps that already emit OpenTelemetry GenAI, OpenInference or OpenLLMetry spans do not need
this module. They only need to export to the agent's OTLP endpoint.
"""

import hashlib
import hmac
import json
import os
import secrets
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter
from opentelemetry.trace import Span, StatusCode, get_current_span

from quality_engine.tuning import config_path

__all__ = ["DEFAULT_ENDPOINT", "Observer", "Operation", "config_path"]

DEFAULT_ENDPOINT = "http://127.0.0.1:4319"


class Operation:
    """Records facts on one span. Text is attached only when content capture is on."""

    def __init__(self, span: Span, capture: bool) -> None:
        self.span = span
        self._capture = capture

    def usage(self, input_tokens: int, output_tokens: int) -> None:
        self.span.set_attribute("gen_ai.usage.input_tokens", input_tokens)
        self.span.set_attribute("gen_ai.usage.output_tokens", output_tokens)

    def finish(self, reason: str) -> None:
        self.span.set_attribute("gen_ai.response.finish_reasons", [reason])

    def documents(self, ids: Sequence[str]) -> None:
        self.span.set_attribute("agentostat.retrieval.count", len(ids))

    def approved(self, value: bool) -> None:
        self.span.set_attribute("agentostat.tool.approved", value)

    def content(self, *, input: str | None = None, output: str | None = None) -> None:
        if self._capture:
            if input is not None:
                self.span.set_attribute("input.value", input)
            if output is not None:
                self.span.set_attribute("output.value", output)


class Observer:
    """Create one per process and close it on shutdown. Works in sync and async code."""

    def __init__(
        self,
        service: str,
        *,
        revision: str,
        environment: str = "local",
        endpoint: str | None = None,
        exporter: SpanExporter | None = None,
        capture_content: bool = False,
    ) -> None:
        self._capture = capture_content
        self._key = secrets.token_bytes(32)
        # Repeated on run spans because some trace stores do not return resource attributes.
        self._identity = {
            "service.name": service,
            "agent.revision": revision,
            "deployment.environment.name": environment,
        }
        self._provider = TracerProvider(
            resource=Resource.create(
                {
                    "service.name": service,
                    "service.version": revision,
                    "deployment.environment.name": environment,
                }
            )
        )
        if exporter is None:
            # Imported here because it loads an HTTP stack that in-process users never need.
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            base = endpoint or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or DEFAULT_ENDPOINT
            remote = OTLPSpanExporter(endpoint=f"{base.rstrip('/')}/v1/traces")
            self._provider.add_span_processor(BatchSpanProcessor(remote))
        else:
            self._provider.add_span_processor(SimpleSpanProcessor(exporter))
        self._tracer = self._provider.get_tracer("agentostat")

    def close(self) -> None:
        """Flush buffered spans. Without this the last run of a short script can be lost."""
        self._provider.shutdown()

    def __enter__(self) -> "Observer":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @contextmanager
    def _operation(self, name: str, attributes: Mapping[str, Any]) -> Iterator[Operation]:
        with self._tracer.start_as_current_span(
            name, attributes=attributes, record_exception=False, set_status_on_exception=False
        ) as span:
            try:
                yield Operation(span, self._capture)
            except BaseException as exc:
                # The type is enough to group failures. Messages often contain user data.
                span.set_attribute("error.type", type(exc).__name__)
                span.set_status(StatusCode.ERROR)
                raise

    @contextmanager
    def run(self, name: str, *, conversation: str | None = None) -> Iterator[Operation]:
        attributes = {
            **self._identity,
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": name,
        }
        if conversation:
            attributes["gen_ai.conversation.id"] = conversation
        with self._operation(f"invoke_agent {name}", attributes) as operation:
            yield operation

    @contextmanager
    def model(self, name: str, *, provider: str = "unknown") -> Iterator[Operation]:
        attributes = {
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": name,
            "gen_ai.provider.name": provider,
        }
        with self._operation(f"chat {name}", attributes) as operation:
            yield operation

    @contextmanager
    def retrieval(self, source: str) -> Iterator[Operation]:
        attributes = {"gen_ai.operation.name": "retrieval", "gen_ai.data_source.id": source}
        with self._operation(f"retrieval {source}", attributes) as operation:
            yield operation

    @contextmanager
    def tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        approval_required: bool = False,
    ) -> Iterator[Operation]:
        attributes: dict[str, Any] = {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": name,
        }
        if arguments is not None:
            raw = json.dumps(arguments, sort_keys=True, default=str).encode()
            attributes["agentostat.tool.arguments.digest"] = hmac.new(
                self._key, raw, hashlib.sha256
            ).hexdigest()
        if approval_required:
            attributes["agentostat.tool.approval_required"] = True
        with self._operation(f"execute_tool {name}", attributes) as operation:
            yield operation

    def evaluation(
        self,
        name: str,
        *,
        score: float | None = None,
        label: str | None = None,
        error: str | None = None,
    ) -> None:
        """Attach an evaluator result or user feedback to the current span.

        Pass ``error`` alone when the evaluator failed, so that the gap is visible.
        """
        values: dict[str, Any] = {"gen_ai.evaluation.name": name}
        if score is not None:
            values["gen_ai.evaluation.score.value"] = score
        if label is not None:
            values["gen_ai.evaluation.score.label"] = label
        if error is not None:
            values["error.type"] = error
        get_current_span().add_event("gen_ai.evaluation.result", values)
