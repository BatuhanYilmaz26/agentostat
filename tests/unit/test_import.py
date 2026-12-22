from pathlib import Path

import pytest

from examples.plain_python_replay import example, otlp, spans
from quality_engine.replay import load_replay_suite, run_replay_suite
from quality_engine.replay.cli import main
from quality_engine.schemas.replay import ReplayEnvelope


def test_otlp(tmp_path: Path) -> None:
    first = example()
    a = spans(first)
    b = spans(example("second", "other"), 2)
    a[0]["attributes"].append({"key": "prompt", "value": {"stringValue": "canary"}})
    src = tmp_path / "trace.json"
    dest = tmp_path / "suite.jsonl"
    src.write_text(otlp([a[2], *b[:2], a[1], a[0], a[0]]))
    assert main(["import-otel", str(src), "--output", str(dest)]) == 0
    assert "canary" not in dest.read_text()
    imported = load_replay_suite(dest)
    assert [r.verdict for r in run_replay_suite(imported).results] == ["inconclusive", "pass"]
    assert (
        run_replay_suite(imported[1:]).results
        == run_replay_suite([ReplayEnvelope.model_validate(first)]).results
    )
    assert imported[1].events[2].attempt_id == "two"


@pytest.mark.parametrize("bad", ["scope", "conflict", "content", "missing", "size", "duplicate"])
def test_invalid_projection(tmp_path: Path, bad: str, capsys: pytest.CaptureFixture[str]) -> None:
    case = example()
    a = spans(case)
    if bad == "scope":
        a[2] = spans(example("other"))[2]
    if bad == "conflict":
        a.extend(spans(example("different", "other")))
    if bad == "content":
        case["events"][0]["payload"]["raw"] = "canary"
        a = spans(case)
    if bad == "missing":
        a = []
    src = tmp_path / "spans"
    dest = tmp_path / "cases"
    data = otlp(a)
    if bad == "size":
        data = " " * (8 * 1024 * 1024) + data
    if bad == "duplicate":
        data = '{"resourceSpans":null,' + data[1:]
    src.write_text(data)
    assert main(["import-otel", str(src), "--output", str(dest)]) == 2
    assert not dest.exists() and "canary" not in capsys.readouterr().err


def test_otlp_partial_success_and_completeness_report(tmp_path: Path) -> None:
    import json

    from quality_engine.replay.otel_importer import import_otel_with_report

    first = example()
    ev_spans = spans(first)
    extra_span = {
        "traceId": "1" * 32,
        "spanId": "f" * 16,
        "name": "noise",
        "attributes": [],
    }
    payload = json.loads(otlp([*ev_spans, extra_span]))
    payload["partialSuccess"] = {"rejectedSpans": "2"}
    src = tmp_path / "partial.json"
    src.write_text(json.dumps(payload), encoding="utf-8")

    report = import_otel_with_report(src)
    assert report.partial_success is True
    assert report.rejected_spans == 2
    assert report.total_spans == 4
    assert report.projected_spans == 3
    assert report.skipped_spans == 1
    assert report.cases == 1 and report.incomplete_cases == 0

    payload["partialSuccess"] = {"rejectedSpans": -1}
    bad = tmp_path / "bad_partial.json"
    bad.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="rejectedSpans"):
        import_otel_with_report(bad)


@pytest.mark.parametrize("count", ["1", 0, "0", True, "-1", 2**63, 1.5])
def test_collector_response_gate(
    tmp_path: Path, count: object, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    from quality_engine.replay import import_otel

    src, receipt, out = (tmp_path / name for name in ("spans", "receipt", "suite"))
    src.write_text(otlp(spans(example())))
    receipt.write_text(
        json.dumps({"partialSuccess": {"rejectedSpans": count, "errorMessage": "canary"}})
    )
    code = main(["import-otel", str(src), "--response", str(receipt), "--output", str(out)])
    captured = capsys.readouterr()
    assert "canary" not in captured.out + captured.err
    if count in (0, "0"):
        assert code == 0 and json.loads(captured.out)["warning"]
        assert out.read_text() == import_otel(src, response=receipt)
    else:
        assert code == 2 and not out.exists()
        with pytest.raises(ValueError):
            import_otel(src, response=receipt)
        if count == "1":
            assert json.loads(captured.out)["rejected_spans"] == 1
    receipt.write_text("{}")
    assert import_otel(src, response=receipt) == import_otel(src)
    src.write_text(
        json.dumps(dict(json.loads(src.read_text()), partialSuccess={"rejectedSpans": 1}))
    )
    with pytest.raises(ValueError, match="Ambiguous"):
        import_otel(src, response=receipt)
    with pytest.raises(ValueError, match="rejected"):
        import_otel(src)
