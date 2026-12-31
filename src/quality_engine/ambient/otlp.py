"""Decode OTLP/HTTP trace and evaluation-event exports into normalized spans."""

import hashlib
import json
import re
from collections.abc import Iterable, Iterator
from typing import Any, Literal

from google.protobuf.message import DecodeError
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from quality_engine.telemetry.otel import NormalizedSpan

MAX_SPANS = 20_000
EVALUATION = "gen_ai.evaluation.result"
_HEX = re.compile(r"[0-9a-fA-F]+")
_RESOURCE = {
    "service.name",
    "service.version",
    "deployment.environment",
    "deployment.environment.name",
    "agent.revision",
    "kb.version",
    "tenant.id",
    "agentostat.project.id",
}


def _pb_value(value: Any) -> Any:
    kind = value.WhichOneof("value")
    if kind == "array_value":
        return [_pb_value(item) for item in value.array_value.values]
    if kind == "kvlist_value":
        return {item.key: _pb_value(item.value) for item in value.kvlist_value.values}
    return getattr(value, kind) if kind and kind != "bytes_value" else None


def _json_value(value: Any) -> Any:
    if not isinstance(value, dict):
        raise ValueError("Malformed OTLP attribute")
    if "arrayValue" in value:
        return [_json_value(item) for item in value["arrayValue"].get("values", [])]
    if "kvlistValue" in value:
        rows = value["kvlistValue"].get("values", [])
        return {row["key"]: _json_value(row["value"]) for row in rows}
    if "intValue" in value:
        return int(value["intValue"])
    return next((value[k] for k in ("stringValue", "boolValue", "doubleValue") if k in value), None)


def _evaluation(values: dict[str, Any]) -> dict[str, Any]:
    """Keep the result. The explanation often quotes user text, so it is dropped."""
    return {
        "name": values.get("gen_ai.evaluation.name"),
        "label": values.get("gen_ai.evaluation.score.label"),
        "score": values.get("gen_ai.evaluation.score.value"),
        "error": values.get("error.type"),
    }


def _span(
    resource: dict[str, Any],
    attributes: dict[str, Any],
    events: Iterable[tuple[str, dict[str, Any]]],
    *,
    trace: str,
    span: str,
    parent: str,
    name: str,
    start: int,
    end: int,
    code: int,
) -> NormalizedSpan:
    for value, size in ((trace, 32), (span, 16), (parent, 16)):
        if value and (len(value) != size or not _HEX.fullmatch(value)):
            raise ValueError("Invalid OTLP identifier")
    if not int(trace or "0", 16) or not int(span or "0", 16):
        raise ValueError("Missing OTLP identifier")
    attrs = {k: v for k, v in resource.items() if k in _RESOURCE} | attributes
    evaluations = []
    for event, values in events:
        if event == "exception" and values.get("exception.type"):
            attrs.setdefault("exception.type", values["exception.type"])
        elif event == EVALUATION:
            evaluations.append(_evaluation(values))
    if evaluations:
        attrs["agentostat.evaluations"] = json.dumps(evaluations)
    status: Literal["ok", "error", "unset"] = (
        "error" if code == 2 else "ok" if code == 1 else "unset"
    )
    operation = attrs.get("gen_ai.operation.name")
    return NormalizedSpan(
        trace_id=trace.lower(),
        span_id=span.lower(),
        parent_span_id=parent.lower() or None,
        name=name or "unnamed",
        operation_name=str(operation) if operation else None,
        start_time_ns=start,
        end_time_ns=end,
        status=status,
        attributes=attrs,
    )


def _protobuf(raw: bytes) -> Iterator[NormalizedSpan]:
    try:
        request = ExportTraceServiceRequest.FromString(raw)
    except DecodeError as exc:
        raise ValueError("Malformed OTLP protobuf") from exc
    for group in request.resource_spans:
        resource = {a.key: _pb_value(a.value) for a in group.resource.attributes}
        for scope in group.scope_spans:
            for item in scope.spans:
                yield _span(
                    resource,
                    {a.key: _pb_value(a.value) for a in item.attributes},
                    [
                        (e.name, {a.key: _pb_value(a.value) for a in e.attributes})
                        for e in item.events
                    ],
                    trace=item.trace_id.hex(),
                    span=item.span_id.hex(),
                    parent=item.parent_span_id.hex(),
                    name=item.name,
                    start=item.start_time_unix_nano,
                    end=item.end_time_unix_nano,
                    code=item.status.code,
                )


def _attributes(node: dict[str, Any]) -> dict[str, Any]:
    return {a["key"]: _json_value(a["value"]) for a in node.get("attributes") or []}


def _status(value: Any) -> int:
    return {"STATUS_CODE_ERROR": 2, "STATUS_CODE_OK": 1}.get(str(value), 0) or (
        value if value in (1, 2) else 0
    )


def _json(raw: bytes) -> Iterator[NormalizedSpan]:
    root = json.loads(raw)
    for group in root["resourceSpans"]:
        resource = _attributes(group.get("resource") or {})
        for scope in group.get("scopeSpans") or []:
            for item in scope.get("spans") or []:
                yield _span(
                    resource,
                    _attributes(item),
                    [(str(e.get("name")), _attributes(e)) for e in item.get("events") or []],
                    trace=item["traceId"],
                    span=item["spanId"],
                    parent=item.get("parentSpanId") or "",
                    name=str(item.get("name") or ""),
                    start=int(item.get("startTimeUnixNano") or 0),
                    end=int(item.get("endTimeUnixNano") or 0),
                    code=_status((item.get("status") or {}).get("code")),
                )


def decode(raw: bytes, *, protobuf: bool) -> list[NormalizedSpan]:
    """Decode one export request. Any malformed span rejects the whole request."""
    result: list[NormalizedSpan] = []
    try:
        for span in _protobuf(raw) if protobuf else _json(raw):
            result.append(span)
            if len(result) > MAX_SPANS:
                raise ValueError("Too many spans in one export")
    except (KeyError, TypeError, AttributeError, RecursionError, OverflowError) as exc:
        raise ValueError("Malformed OTLP export") from exc
    return result


_Record = tuple[dict[str, Any], dict[str, Any], str, str, str, int]


def _log_protobuf(raw: bytes) -> Iterator[_Record]:
    try:
        request = ExportLogsServiceRequest.FromString(raw)
    except DecodeError as exc:
        raise ValueError("Malformed OTLP protobuf") from exc
    for group in request.resource_logs:
        resource = {a.key: _pb_value(a.value) for a in group.resource.attributes}
        for scope in group.scope_logs:
            for item in scope.log_records:
                yield (
                    resource,
                    {a.key: _pb_value(a.value) for a in item.attributes},
                    item.event_name,
                    item.trace_id.hex(),
                    item.span_id.hex(),
                    item.time_unix_nano or item.observed_time_unix_nano,
                )


def _log_json(raw: bytes) -> Iterator[_Record]:
    for group in json.loads(raw)["resourceLogs"]:
        resource = _attributes(group.get("resource") or {})
        for scope in group.get("scopeLogs") or []:
            for item in scope.get("logRecords") or []:
                yield (
                    resource,
                    _attributes(item),
                    str(item.get("eventName") or ""),
                    str(item.get("traceId") or "").lower(),
                    str(item.get("spanId") or "").lower(),
                    int(item.get("timeUnixNano") or item.get("observedTimeUnixNano") or 0),
                )


def decode_logs(raw: bytes, *, protobuf: bool) -> tuple[list[NormalizedSpan], int]:
    """Turn evaluation events into child spans of what they judged. Other logs are discarded.

    Also returns how many evaluation events could not be placed, because a score without a trace,
    a name or a time cannot be attributed to a run.
    """
    spans: list[NormalizedSpan] = []
    rejected = 0
    try:
        for resource, values, event, trace, span, at in (
            _log_protobuf(raw) if protobuf else _log_json(raw)
        ):
            if (event or values.get("event.name")) != EVALUATION:
                continue
            name = values.get("gen_ai.evaluation.name")
            if not name or not at or not trace.strip("0"):
                rejected += 1
                continue
            parent = span if span.strip("0") else ""
            # Derived from the event, so an exporter's retry does not count twice.
            seed = json.dumps([trace, parent, str(name), at]).encode()
            attributes = {k: v for k, v in values.items() if k == "gen_ai.conversation.id"}
            attributes["gen_ai.operation.name"] = "evaluation"
            spans.append(
                _span(
                    resource,
                    attributes,
                    [(EVALUATION, values)],
                    trace=trace,
                    span=hashlib.sha256(seed).hexdigest()[:16],
                    parent=parent,
                    name=EVALUATION,
                    start=at,
                    end=at,
                    code=0,
                )
            )
            if len(spans) > MAX_SPANS:
                raise ValueError("Too many events in one export")
    except (KeyError, TypeError, AttributeError, RecursionError, OverflowError) as exc:
        raise ValueError("Malformed OTLP export") from exc
    return spans, rejected


def decode_file(raw: bytes) -> list[NormalizedSpan]:
    """Read one JSON export or the collector file exporter's one-export-per-line format."""
    try:
        return decode(raw, protobuf=False)
    except json.JSONDecodeError:
        lines = [line for line in raw.splitlines() if line.strip()]
        if len(lines) < 2:
            raise
        return [span for line in lines for span in decode(line, protobuf=False)]
