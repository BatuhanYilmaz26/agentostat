"""Span dialects, privacy, detectors and the rate test."""

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from ambient_fixtures import run_of, scored, step
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from quality_engine.ambient.config import AmbientConfig, Limits
from quality_engine.ambient.detectors import (
    BUILTIN,
    Finding,
    inspect,
    load_detectors,
    rate_increase,
)
from quality_engine.ambient.model import Kind, Run, Severity, distill, runs_from_steps
from quality_engine.ambient.otlp import decode, decode_file
from quality_engine.sdk import Observer
from quality_engine.telemetry.otel import NormalizedSpan, normalize_readable_spans

KEY = b"k" * 32


def span(**attributes: Any) -> NormalizedSpan:
    return NormalizedSpan(
        trace_id="a" * 32,
        span_id="b" * 16,
        name="op",
        start_time_ns=1,
        end_time_ns=2,
        status="unset",
        attributes=attributes,
    )


@pytest.mark.parametrize(
    ("attributes", "kind", "name"),
    [
        ({"gen_ai.operation.name": "chat", "gen_ai.request.model": "m"}, Kind.MODEL, "m"),
        ({"openinference.span.kind": "LLM", "llm.model_name": "m"}, Kind.MODEL, "m"),
        ({"openinference.span.kind": "TOOL", "tool.name": "f"}, Kind.TOOL, "f"),
        ({"traceloop.span.kind": "tool", "traceloop.entity.name": "f"}, Kind.TOOL, "f"),
        ({"langfuse.observation.type": "generation"}, Kind.MODEL, "op"),
        ({"gen_ai.operation.name": "retrieval", "gen_ai.data_source.id": "kb"}, "retrieval", "kb"),
        ({"http.method": "GET"}, Kind.OTHER, "op"),
    ],
)
def test_common_instrumentation_dialects_map_to_one_shape(
    attributes: dict[str, Any], kind: Kind, name: str
) -> None:
    result = distill(span(**attributes), secret=KEY)
    assert (result.kind, result.name) == (kind, name)


def test_dialects_agree_on_usage_finish_and_documents() -> None:
    otel = distill(
        span(
            **{
                "gen_ai.operation.name": "chat",
                "gen_ai.usage.input_tokens": 5,
                "gen_ai.usage.output_tokens": 7,
                "gen_ai.response.finish_reasons": ["length"],
            }
        ),
        secret=KEY,
    )
    lmetry = distill(
        span(
            **{
                "llm.request.type": "chat",
                "gen_ai.usage.prompt_tokens": 5,
                "gen_ai.usage.completion_tokens": 7,
                "gen_ai.completion.0.finish_reason": "length",
            }
        ),
        secret=KEY,
    )
    assert (otel.input_tokens, otel.output_tokens, otel.finish) == (5, 7, ("length",))
    assert (lmetry.input_tokens, lmetry.output_tokens, lmetry.finish) == (5, 7, ("length",))
    base = {"openinference.span.kind": "RETRIEVER"}
    found = distill(
        span(**base, **{f"retrieval.documents.{i}.document.id": "x" for i in range(3)}), secret=KEY
    )
    none = distill(span(**base, **{"retrieval.documents": "[]"}), secret=KEY)
    unknown = distill(span(**base), secret=KEY)
    assert (found.documents, none.documents, unknown.documents) == (3, 0, None)


def test_content_is_dropped_unless_capture_is_enabled() -> None:
    raw = span(
        **{
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.call.arguments": '{"iban":"SECRET-1"}',
            "gen_ai.tool.call.result": "SECRET-2",
            "input.value": "SECRET-3",
            "custom.note": "SECRET-4",
        }
    )
    closed = distill(raw, secret=KEY)
    assert "SECRET" not in closed.model_dump_json()
    assert closed.arguments and closed.arguments != distill(raw, secret=b"other").arguments
    opened = distill(raw, secret=KEY, capture_content=True)
    assert "SECRET-2" in opened.content["output"] and "SECRET-4" not in opened.model_dump_json()


@pytest.mark.parametrize(
    ("run", "expected"),
    [
        (run_of(step("f", Kind.TOOL, error="KeyError")), {("operation_failed", "high")}),
        (
            run_of(step("f", Kind.TOOL, 0, error="Timeout"), step("f", Kind.TOOL, 2)),
            {("operation_failed", "low")},
        ),
        (
            run_of(*(step("f", Kind.TOOL, i, arguments="same") for i in range(3))),
            {("tool_loop", "medium")},
        ),
        (run_of(*(step("f", Kind.TOOL, i, arguments=str(i)) for i in range(3))), set()),
        (
            run_of(step("kb", Kind.RETRIEVAL, 0, documents=0), step("m", Kind.MODEL, 2)),
            {("empty_retrieval", "medium")},
        ),
        # A second search that found something, or no answer at all, is healthy.
        (
            run_of(
                step("kb", Kind.RETRIEVAL, 0, documents=0),
                step("kb", Kind.RETRIEVAL, 1, documents=2),
                step("m", Kind.MODEL, 3),
            ),
            set(),
        ),
        (run_of(step("kb", Kind.RETRIEVAL, documents=0)), set()),
        (run_of(step("kb", Kind.RETRIEVAL), step("m", Kind.MODEL, 2)), set()),
        (run_of(step("m", Kind.MODEL, finish=("max_tokens",))), {("truncated_output", "medium")}),
        (run_of(step("m", Kind.MODEL, finish=("refusal",))), {("blocked_output", "medium")}),
        (run_of(step("m", Kind.MODEL, seconds=61)), {("slow_operation", "medium")}),
        (run_of(step("m", Kind.MODEL, input_tokens=200_001)), {("token_budget", "medium")}),
        (run_of(step("pay", Kind.TOOL, approval="missing")), {("unapproved_action", "critical")}),
        (run_of(step("pay", Kind.TOOL, approval="granted")), set()),
        (run_of(scored("grounded", label="fail")), {("evaluation_failed", "high")}),
        (run_of(scored("grounded", label="pass")), set()),
        (run_of(scored("faithful", score=0.4)), {("evaluation_failed", "high")}),
        (run_of(scored("faithful", score=0.9)), set()),
        (run_of(step("m", Kind.MODEL, parent_id="gone")), {("telemetry_gap", "low")}),
        (run_of(step("m", Kind.MODEL, event="{}")), {("evidence_check", "low")}),
    ],
)
def test_detectors_report_defects_and_stay_quiet_otherwise(
    run: Run, expected: set[tuple[str, str]]
) -> None:
    findings = inspect(run, BUILTIN, Limits(evaluations={"faithful": 0.7}))
    assert {(f.detector, f.severity.value) for f in findings} == expected


def test_only_the_deepest_failure_is_reported_and_wrapped_usage_counts_once() -> None:
    run = run_of(
        step("agent", Kind.AGENT, error="Boom", span_id="root", seconds=9),
        step("f", Kind.TOOL, 1, error="Boom", parent_id="root"),
        step("wrap", Kind.MODEL, 3, span_id="w", input_tokens=10, parent_id="root"),
        step("raw", Kind.MODEL, 3, input_tokens=10, parent_id="w"),
    )
    assert [f.subject for f in inspect(run, BUILTIN, Limits())] == ["tool:f"]
    assert run.tokens == 10


def test_a_broken_custom_detector_is_reported_and_others_still_run() -> None:
    def broken(run: Run, limits: Limits) -> list[Finding]:
        raise RuntimeError("private detail")

    run = run_of(step("f", Kind.TOOL, error="KeyError"))
    found = inspect(run, {**BUILTIN, "mine": broken}, Limits())
    assert {f.detector for f in found} == {"operation_failed", "detector_crashed"}
    assert "private detail" not in "".join(f.model_dump_json() for f in found)


def test_detector_configuration_can_add_and_disable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "path", list(sys.path))
    (tmp_path / "shop_checks_fixture.py").write_text("def refunds(run, limits):\n    return []\n")
    own = "shop_checks_fixture:refunds"
    assert own in load_detectors(AmbientConfig(root=tmp_path, detectors=(own,)))
    with pytest.raises(ValueError, match="Unknown detectors"):
        load_detectors(AmbientConfig(disabled=("budget",)))
    path = "quality_engine.ambient.detectors:tool_loop"
    chosen = load_detectors(AmbientConfig(detectors=(path,), disabled=("budgets",)))
    assert path in chosen and "budgets" not in chosen
    with pytest.raises(ValueError, match="module:function"):
        load_detectors(AmbientConfig(detectors=("nothing",)))


def test_rate_test_matches_exact_values() -> None:
    assert rate_increase((0, 4), (4, 4)) == pytest.approx(1 / 70)
    assert rate_increase((1, 4), (3, 4)) == pytest.approx(17 / 70)
    assert rate_increase((5, 10), (0, 10)) == pytest.approx(1)
    assert rate_increase((0, 0), (5, 5)) == 1
    with pytest.raises(ValueError):
        rate_increase((3, 2), (0, 1))


def test_sdk_spans_survive_the_wire_format_without_leaking() -> None:
    memory = InMemorySpanExporter()
    observer = Observer("shop", revision="r7", environment="dev", exporter=memory)
    with pytest.raises(ValueError), observer.run("assistant", conversation="c1"):
        with observer.retrieval("kb") as search:
            search.documents([])
        with observer.model("m1") as call:
            call.usage(3, 4)
            call.finish("stop")
            call.content(output="SECRET")
            observer.evaluation("faithful", score=0.25)
        with observer.tool("refund", {"card": "SECRET"}, approval_required=True):
            pass
        raise ValueError("SECRET")
    raw = encode_spans(memory.get_finished_spans()).SerializeToString()
    assert b"SECRET" not in raw
    (run,) = runs_from_steps([distill(s, secret=KEY) for s in decode(raw, protobuf=True)])
    assert (run.service, run.environment, run.revision) == ("shop", "dev", "r7")
    assert (run.conversation, run.tokens) == ("c1", 7)
    found = {f.detector for f in inspect(run, BUILTIN, Limits(evaluations={"faithful": 0.5}))}
    assert found == {
        "operation_failed",
        "empty_retrieval",
        "evaluation_failed",
        "unapproved_action",
    }


def test_json_and_protobuf_exports_decode_alike(tmp_path: Path) -> None:
    def attribute(key: str, value: dict[str, Any]) -> dict[str, Any]:
        return {"key": key, "value": value}

    item = {
        "traceId": "A" * 32,
        "spanId": "b" * 16,
        "name": "chat",
        "startTimeUnixNano": "10",
        "endTimeUnixNano": "20",
        "status": {"code": 2},
        "events": [
            {
                "name": "exception",
                "attributes": [attribute("exception.type", {"stringValue": "RateLimitError"})],
            }
        ],
        "attributes": [
            attribute("gen_ai.operation.name", {"stringValue": "chat"}),
            attribute("gen_ai.usage.input_tokens", {"intValue": "12"}),
            attribute(
                "gen_ai.response.finish_reasons",
                {"arrayValue": {"values": [{"stringValue": "length"}]}},
            ),
        ],
    }
    export = {"resourceSpans": [{"scopeSpans": [{"spans": [item]}]}]}
    line = json.dumps(export).encode()
    (one,) = decode(line, protobuf=False)
    result = distill(one, secret=KEY)
    assert (result.error, result.input_tokens, result.finish) == ("RateLimitError", 12, ("length",))
    assert one.trace_id == "a" * 32
    assert len(decode_file(line + b"\n" + line)) == 2  # Collector file exporter format.
    for damage in ({"traceId": "zz"}, {"spanId": "0" * 16}, {"attributes": [{"key": "x"}]}):
        broken = {"resourceSpans": [{"scopeSpans": [{"spans": [{**item, **damage}]}]}]}
        with pytest.raises(ValueError):
            decode(json.dumps(broken).encode(), protobuf=False)
    with pytest.raises(ValueError):
        decode(b"\xff\xff\xff", protobuf=True)


def test_scope_on_the_root_span_covers_the_trace_but_conflicts_do_not_merge() -> None:
    memory = InMemorySpanExporter()
    tracer = Observer("s", revision="r", exporter=memory)._tracer
    with tracer.start_as_current_span("root", attributes={"session.id": "c", "tenant.id": "a"}):
        tracer.start_span("child").end()
    (session,) = normalize_readable_spans(memory.get_finished_spans())
    assert (session.conversation_id, session.tenant_id, len(session.spans)) == ("c", "a", 2)
    assert session.is_trace_complete
    memory.clear()
    with tracer.start_as_current_span("root", attributes={"tenant.id": "a"}):
        tracer.start_span("other", attributes={"tenant.id": "b"}).end()
        tracer.start_span("unlabelled").end()
    tenants = {s.tenant_id for s in normalize_readable_spans(memory.get_finished_spans())}
    assert tenants == {"a", "b", None}


def test_severity_orders_from_low_to_critical() -> None:
    assert [s.rank for s in Severity] == [0, 1, 2, 3]
