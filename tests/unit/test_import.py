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
