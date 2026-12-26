"""Read the application evidence projection from OTLP/HTTP JSON exports."""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from quality_engine.replay.business import DELEGATION, INVOICE, validate_business
from quality_engine.replay.engine import run_replay_suite
from quality_engine.schemas.replay import (
    MAX_CASES_PER_SUITE,
    MAX_EVENTS_PER_RUN,
    MAX_LINE_BYTES,
    ReplayEnvelope,
    ReplayEvent,
    RevisionSet,
    ScopeToken,
    TerminalState,
    reject_duplicate_keys,
)

MAX_EXPORT_BYTES = 8 * 1024 * 1024
ATTRIBUTE = "agentostat.event"
_FIELDS = {
    "build_claimed": {"revision"},
    "build_passed": {"revision"},
    "build_failed": {"revision"},
    "tool_proposed": {"tool_name", "idempotency_key", "amount", "currency"},
    "tool_receipt": {"tool_name", "idempotency_key", "amount", "currency", "status"},
    "approval_signal": {"idempotency_key", "approved"},
    "decision_gate": {"idempotency_key", "action"},
    "retrieval": {"active_doc_ids", "stale_doc_ids"},
    "citation_claim": {"cited_doc_ids", "abstained", "content_available"},
}


class Projection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    case_id: ScopeToken
    payload_version: str
    expected_events: int = Field(ge=1, le=MAX_EVENTS_PER_RUN)
    terminal_state: TerminalState
    revisions: RevisionSet
    event: ReplayEvent


def _spans(root: dict[str, Any]) -> list[dict[str, Any]]:
    nodes = [root]
    for key in ("resourceSpans", "scopeSpans", "spans"):
        children = []
        for node in nodes:
            if not isinstance(node.get(key), list):
                raise ValueError("Malformed OTLP span group")
            for child in node[key]:
                if not isinstance(child, dict):
                    raise ValueError("Malformed OTLP object")
                children.append(child)
        nodes = children
    return nodes


def _id(span: dict[str, Any], name: str, size: int) -> str:
    val = span[name]
    if (
        not isinstance(val, str)
        or len(val) != size
        or not re.fullmatch("[a-fA-F0-9]+", val)
        or not int(val, 16)
    ):
        raise ValueError("Invalid OTLP identifier")
    return val.lower()


def project_span(span: dict[str, Any]) -> Projection | None:
    attrs = span.get("attributes", [])
    if not isinstance(attrs, list) or any(not isinstance(a, dict) for a in attrs):
        raise ValueError("Invalid span attributes")
    values = [a["value"] for a in attrs if a.get("key") == ATTRIBUTE]
    if not values:
        return None
    if len(values) != 1 or not isinstance(values[0], dict) or set(values[0]) != {"stringValue"}:
        raise ValueError("Invalid evidence attribute")
    raw = values[0]["stringValue"]
    if not isinstance(raw, str) or len(raw) > MAX_LINE_BYTES:
        raise ValueError("Invalid evidence projection")
    item = Projection.model_validate(json.loads(raw, object_pairs_hook=reject_duplicate_keys))
    ev = item.event
    if (
        ev.trace_id
        or ev.span_id
        or ev.evidence_refs
        or ev.content_class == "restricted"
        or ev.revisions != item.revisions
        or ev.seq > item.expected_events
        or (ev.kind in _FIELDS and ev.payload.keys() - _FIELDS[ev.kind])
    ):
        raise ValueError("Unexpected projection data")
    if ev.kind in INVOICE or ev.kind in DELEGATION:
        validate_business(ev)
    elif ev.kind not in _FIELDS:
        raise ValueError("Unsupported projection")
    for key, value in ev.payload.items() if ev.kind in _FIELDS else []:
        if key in {"approved", "content_available", "abstained"}:
            if type(value) is not bool:
                raise ValueError("Invalid Boolean")
            continue
        tokens = value if key.endswith("_ids") and isinstance(value, list) else [value]
        if any(
            not isinstance(t, str) or not re.fullmatch(r"[a-zA-Z0-9_:@./+-]{1,128}", t)
            for t in tokens
        ):
            raise ValueError("Expected bounded opaque identifier")
    return item.model_copy(
        update={
            "event": ev.model_copy(
                update={"trace_id": _id(span, "traceId", 32), "span_id": _id(span, "spanId", 16)}
            )
        }
    )


def build_envelope(case_id: str, group: Sequence[Projection]) -> ReplayEnvelope:
    """Order one case's projections and mark it complete only when every event arrived."""
    head = group[0]
    events = sorted([p.event for p in group], key=lambda e: e.seq)
    return ReplayEnvelope.model_validate(
        dict(
            case_id=case_id,
            scope=head.event.scope,
            payload_version=head.payload_version,
            events=events,
            revisions=head.revisions,
            terminal_state=head.terminal_state,
            complete=len(events) == head.expected_events and head.terminal_state == "completed",
        )
    )


@dataclass(frozen=True)
class OtlpImportReport:
    """Projected JSONL alongside OTLP partial-success and span-completeness diagnostics."""

    jsonl: str
    total_spans: int
    projected_spans: int
    skipped_spans: int
    rejected_spans: int
    cases: int
    incomplete_cases: int
    warning: bool = False
    response_present: bool = False

    @property
    def partial_success(self) -> bool:
        return self.rejected_spans > 0


def _read_object(path: Path, limit: int) -> dict[str, Any]:
    with path.open("rb") as source:
        raw = source.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("OTLP input exceeds limit")
    root = json.loads(raw.decode("utf-8"), object_pairs_hook=reject_duplicate_keys)
    if not isinstance(root, dict):
        raise ValueError("Expected OTLP object")
    return root


def _receipt(root: dict[str, Any]) -> tuple[int, bool]:
    partial = root.get("partialSuccess", {})
    if not isinstance(partial, dict) or partial.keys() - {"rejectedSpans", "errorMessage"}:
        raise ValueError("Invalid OTLP partialSuccess object")
    raw = partial.get("rejectedSpans", 0)
    if isinstance(raw, str) and re.fullmatch(r"[0-9]{1,19}", raw):
        raw = int(raw)
    if type(raw) is not int or not 0 <= raw < 2**63:
        raise ValueError("Invalid OTLP rejectedSpans count")
    message = partial.get("errorMessage", "")
    if not isinstance(message, str):
        raise ValueError("Invalid OTLP message")
    return raw, bool(message)


def import_otel_with_report(path: Path, *, response: Path | None = None) -> OtlpImportReport:
    """Inspect an export with its optional OTLP/HTTP JSON response, without echoing errors."""
    groups: dict[str, list[Projection]] = {}
    by_span: dict[tuple[str | None, str | None], Projection] = {}
    runs: dict[str, str] = {}
    total_spans = 0
    skipped_spans = 0
    try:
        root = _read_object(path, MAX_EXPORT_BYTES)
        receipt = root
        if response is not None:
            receipt = _read_object(response, 65536)
            if "partialSuccess" in root or receipt.keys() - {"partialSuccess"}:
                raise ValueError("Ambiguous or invalid OTLP response")
        rejected, warning = _receipt(receipt)
        for span in _spans(root):
            total_spans += 1
            item = project_span(span)
            if item is None:
                skipped_spans += 1
                continue
            ev = item.event
            identity = (ev.trace_id, ev.span_id)
            if identity in by_span:
                if by_span[identity] != item:
                    raise ValueError("Conflicting span")
                continue
            by_span[identity] = item
            if runs.setdefault(ev.scope.run_id, item.case_id) != item.case_id:
                raise ValueError("Run reused across cases")
            group = groups.setdefault(item.case_id, [])
            if len(groups) > MAX_CASES_PER_SUITE or len(group) >= item.expected_events:
                raise ValueError("Export exceeds expected size")
            if group and group[0].model_dump(exclude={"event"}) != item.model_dump(
                exclude={"event"}
            ):
                raise ValueError("Conflicting run metadata")
            group.append(item)
    except (KeyError, TypeError, RecursionError) as exc:
        raise ValueError("Malformed OTLP JSON") from exc
    envelopes = []
    lines = []
    for case, group in sorted(groups.items()):
        env = build_envelope(case, group)
        line = env.model_dump_json(exclude_none=True) + "\n"
        if len(line.encode()) > MAX_LINE_BYTES:
            raise ValueError("Projected run exceeds replay limit")
        envelopes.append(env)
        lines.append(line)
    run_replay_suite(envelopes)
    return OtlpImportReport(
        jsonl="".join(lines),
        total_spans=total_spans,
        projected_spans=len(by_span),
        skipped_spans=skipped_spans,
        rejected_spans=rejected,
        warning=warning,
        response_present=response is not None or "partialSuccess" in root,
        cases=len(envelopes),
        incomplete_cases=sum(not env.complete for env in envelopes),
    )


def import_otel(path: Path, *, response: Path | None = None) -> str:
    """Return JSONL only for exports with no reported span loss."""
    report = import_otel_with_report(path, response=response)
    if report.partial_success:
        raise ValueError("Collector rejected spans")
    return report.jsonl
