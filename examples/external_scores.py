"""Send scores from any evaluation framework to a running ``agentostat watch``.

The evaluator runs in its own process, possibly hours after the answer. It only needs the trace ID
of the run it judged. RAGAS, DeepEval, Pydantic Evals and human ratings all fit this shape, so none
of them has to be a dependency here.
"""

import argparse
import json
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Self

from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import (
    InMemoryLogRecordExporter,
    LogRecordExporter,
    LogRecordExportResult,
    SimpleLogRecordProcessor,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags, set_span_in_context
from pydantic import BaseModel, ConfigDict, Field, model_validator

from quality_engine.ambient.config import check_endpoint


class Score(BaseModel):
    """One result. Give a score, a label or the reason why there is neither."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    trace_id: str = Field(pattern="^[0-9a-f]{32}$")
    span_id: str = Field(pattern="^[0-9a-f]{16}$", description="The span that was judged")
    at: int = Field(gt=0, description="Nanoseconds. Keep it when retrying, or it counts twice")
    name: str = Field(min_length=1)
    score: float | None = None
    label: str | None = None
    error: str | None = None
    conversation: str | None = None

    @model_validator(mode="after")
    def says_something(self) -> Self:
        if (self.score is None and self.label is None) == (self.error is None):
            raise ValueError("Give a result or an error, not both and not neither")
        return self


def send(scores: Iterable[Score], exporter: LogRecordExporter, *, service: str) -> bool:
    """Export ``gen_ai.evaluation.result`` events. False means that nothing can be assumed sent."""
    held = InMemoryLogRecordExporter()
    provider = LoggerProvider(resource=Resource.create({"service.name": service}))
    provider.add_log_record_processor(SimpleLogRecordProcessor(held))
    logger = provider.get_logger("external-evaluator")
    for item in scores:
        judged = SpanContext(
            int(item.trace_id, 16), int(item.span_id, 16), is_remote=True, trace_flags=TraceFlags(1)
        )
        values: dict[str, Any] = {
            "gen_ai.evaluation.name": item.name,
            "gen_ai.evaluation.score.value": item.score,
            "gen_ai.evaluation.score.label": item.label,
            "error.type": item.error,
            "gen_ai.conversation.id": item.conversation,
        }
        logger.emit(
            timestamp=item.at,
            context=set_span_in_context(NonRecordingSpan(judged)),
            event_name="gen_ai.evaluation.result",
            attributes={key: value for key, value in values.items() if value is not None},
        )
    try:
        return exporter.export(held.get_finished_logs()) is LogRecordExportResult.SUCCESS
    finally:
        exporter.shutdown()
        provider.shutdown()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path, help="JSON list of scores")
    parser.add_argument("--endpoint", default="http://127.0.0.1:4319")
    parser.add_argument("--service", default="external-evaluator")
    options = parser.parse_args(argv)
    try:
        rows = json.loads(options.results.read_text(encoding="utf-8"))
        scores = [Score.model_validate(row) for row in rows]
        endpoint = check_endpoint(options.endpoint).rstrip("/")
    except (OSError, TypeError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")
    sent = send(scores, OTLPLogExporter(endpoint=f"{endpoint}/v1/logs"), service=options.service)
    print(f"Sent {len(scores)} scores" if sent else "The agent did not accept the scores")
    return int(not sent)


if __name__ == "__main__":
    raise SystemExit(main())
