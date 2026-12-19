import json
from pathlib import Path
from typing import Any

import pytest

from examples.business_replay import example
from examples.plain_python_replay import otlp, spans
from quality_engine.replay import ReplaySuiteError, run_replay_suite
from quality_engine.replay.otel_importer import import_otel
from quality_engine.schemas.replay import CheckResult, ReplayEnvelope, parse_replay_line


def grade(case: dict[str, Any]) -> CheckResult:
    return run_replay_suite([ReplayEnvelope.model_validate(case)]).results[0]


@pytest.mark.parametrize(
    "family,reason", [("delegation", "expanded_grant"), ("invoice", "mismatch_total_minor")]
)
def test_business_round_trip(family: str, reason: str, tmp_path: Path) -> None:
    case = example(family, corrected=False)
    assert grade(case).reason == reason
    blob = tmp_path / "spans.json"
    blob.write_text(otlp(spans(case)))
    imported = parse_replay_line(import_otel(blob))
    assert run_replay_suite([imported]).results == [grade(case)]
    fixed = example(family, corrected=True)
    assert grade(fixed).verdict == "pass"
    unknown = example(family, corrected=True)
    unknown["revisions"].pop("policy")
    assert grade(unknown).reason == "missing_revision"
    assert grade(dict(fixed, complete=False)).verdict == "inconclusive"
    claim = fixed["events"][1]
    claim.pop("parent_event_id")
    assert grade(fixed).reason == "unbound_claim"
    claim["parent_event_id"] = "source"
    claim["revisions"] = {"policy": "changed"}
    assert grade(fixed).reason == "mixed_revisions"
    claim["revisions"] = fixed["revisions"]
    claim["payload"]["extra"] = "private_data"
    with pytest.raises(ReplaySuiteError) as error:
        grade(fixed)
    assert "private_data" not in str(error.value)
    blob.write_text(otlp(spans(fixed)))
    with pytest.raises(ValueError):
        import_otel(blob)


def test_invoice_types_and_digests() -> None:
    case = example("invoice", corrected=True)
    fields = case["events"][1]["payload"]
    fields["document"] = "sha256:" + "0" * 64
    result = grade(case)
    assert result.reason == "mismatch_document" and "inv_1" not in result.model_dump_json()
    for change in (
        {"total_minor": True},
        {"total_minor": 2400.0},
        {"due_date": "2026-02-29"},
        {"currency": "USD "},
        {"number": 32},
    ):
        case = example("invoice", corrected=True)
        case["events"][1]["payload"].update(change)
        with pytest.raises(ReplaySuiteError):
            grade(case)


def test_delegation_denials_and_partial_telemetry() -> None:
    for key in ("task", "resource", "delegate"):
        case = example("delegation", corrected=True)
        case["events"][1]["payload"][key] = "other"
        assert grade(case).reason == "wrong_delegation"
    case = example("delegation", corrected=True)
    grant, claim = case["events"]
    claim["payload"]["expires_at"] += 1
    assert grade(case).reason == "expanded_grant"
    claim["payload"]["expires_at"] -= 1
    claim["event_time"] = "2026-01-01T00:01:00Z"
    assert grade(case).reason == "invalid_grant_time"
    claim.pop("event_time")
    assert grade(case).verdict == "inconclusive"
    claim["event_time"] = "2026-01-01T00:00:20Z"
    claim["seq"] = 3
    cancel = dict(
        claim,
        kind="delegation_cancelled",
        payload={},
        seq=2,
        event_id="cancel",
        event_time="2026-01-01T00:00:10Z",
    )
    case["events"] = [claim, grant, cancel]
    assert grade(case).reason == "cancelled_grant"
    claim["seq"] = 2
    case["events"] = [grant, claim, dict(claim, seq=3, event_id="again")]
    assert grade(case).reason == "ambiguous_evidence"
    case["events"] = [grant]
    assert grade(case).verdict == "inconclusive"
    assert "worker" not in json.dumps(grade(case).model_dump())
