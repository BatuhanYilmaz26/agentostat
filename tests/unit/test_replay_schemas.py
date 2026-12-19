"""Offline unit tests for Step 6.0a portable replay contracts and backward reader."""

import json
from pathlib import Path
from typing import Any

import jsonschema  # type: ignore[import-untyped]
import pytest
from pydantic import ValidationError

from quality_engine.schemas import (
    ENVELOPE_SCHEMA_V1,
    UNKNOWN_REVISION,
    CheckResult,
    EvidenceRef,
    ReplayEnvelope,
    RevisionSet,
    RunScope,
    SuiteManifest,
    export_replay_json_schema,
    parse_replay_line,
)
from quality_engine.schemas.replay import MAX_LINE_BYTES

DIGEST = "sha256:" + "a" * 64


def _scope(tenant: str = "acme", run_id: str = "run-1") -> dict[str, str]:
    return {
        "tenant_id": tenant,
        "project_id": "coding",
        "environment": "ci",
        "run_id": run_id,
    }


def _valid_envelope_dict() -> dict[str, Any]:
    scope = _scope()
    return {
        "envelope_version": ENVELOPE_SCHEMA_V1,
        "payload_version": "build/v1",
        "case_id": "case-1",
        "scope": scope,
        "complete": True,
        "events": [
            {
                "event_id": "e2",
                "seq": 2,
                "scope": scope,
                "kind": "build_claimed",
                "parent_event_id": "e1",
                "event_time": "2026-12-13T20:01:00Z",
                "payload": {"revision": "rev-a"},
            },
            {
                "event_id": "e1",
                "seq": 1,
                "scope": scope,
                "kind": "build_passed",
                "event_time": "2026-12-13T20:00:00Z",
                "payload": {"revision": "rev-a"},
            },
        ],
    }


def test_run_scope_revisions_and_dedup_ordering() -> None:
    s1 = RunScope.model_validate(_scope("acme", "r1"))
    s2 = RunScope.model_validate(_scope("acme", "r2"))
    s3 = RunScope.model_validate(_scope("other", "r1"))
    assert s1.conversation_id is None
    assert s1.same_partition(s2) and not s1.same_partition(s3)

    rev = RevisionSet(agent="sha-123", corpus="kb-2026-12")
    assert rev.policy == UNKNOWN_REVISION
    assert len(rev.unknown_fields) == 5

    raw = _valid_envelope_dict()
    raw["events"].append(raw["events"][1])  # Identical redelivery is harmless.
    env = parse_replay_line(json.dumps(raw))
    assert [e.event_id for e in env.ordered_events()] == ["e1", "e2"]
    assert not env.has_sequence_gap

    gapped = _valid_envelope_dict()
    gapped["events"][0]["seq"] = 3
    assert ReplayEnvelope.model_validate(gapped).has_sequence_gap is True


def test_evidence_ref_result_and_suite_manifest_guards() -> None:
    ref = EvidenceRef(
        ref_id="ref-1",
        uri="artifact://acme/coding/build-log.txt",
        sha256=DIGEST,
    )
    assert ref.content_class == "redacted"

    with pytest.raises(ValidationError):
        EvidenceRef(ref_id="ref-bad", uri="https://evil.example/log", sha256=DIGEST)
    with pytest.raises(ValidationError):
        EvidenceRef(ref_id="ref-trav", uri="artifact://acme/../secret", sha256=DIGEST)

    result = CheckResult(
        case_id="case-1",
        check_id="build_claim",
        family="coding",
        policy_id="pol-build",
        verdict="fail",
        reason="build_failed",
        evidence_ids=["e1", "e2"],
        digest=DIGEST,
    )
    assert result.cost_usd is None
    assert len(result.revisions.unknown_fields) == 7

    manifest = SuiteManifest(
        suite_id="suite-build",
        policy_id="pol-build",
        grader_version="v1.0.0",
        required_cases=["case-1", "case-2"],
        manifest_digest=DIGEST,
    )
    assert manifest.schema_version == "suite/v1"
    with pytest.raises(ValidationError, match="unique"):
        SuiteManifest(
            suite_id="suite-dup",
            policy_id="pol-build",
            grader_version="v1.0.0",
            required_cases=["case-1", "case-1"],
            manifest_digest=DIGEST,
        )


def test_rejects_mixed_scope_conflicts_future_major_and_malformed_lines() -> None:
    # Mixed partition
    mixed = _valid_envelope_dict()
    mixed["events"][0]["scope"] = _scope("other-tenant")
    with pytest.raises(ValidationError, match="scope differs"):
        ReplayEnvelope.model_validate(mixed)

    # Conflicting redelivery
    conflict = _valid_envelope_dict()
    conflict["events"].append({**conflict["events"][1], "payload": {"revision": "rev-b"}})
    with pytest.raises(ValidationError, match="Conflicting redelivery"):
        ReplayEnvelope.model_validate(conflict)

    # Duplicate sequence position
    dup_seq = _valid_envelope_dict()
    dup_seq["events"][0]["seq"] = 1
    with pytest.raises(ValidationError, match="Duplicate sequence"):
        ReplayEnvelope.model_validate(dup_seq)

    # Self-parent causal cycle
    cycle = _valid_envelope_dict()
    cycle["events"][0]["parent_event_id"] = "e2"
    with pytest.raises(ValidationError, match="cannot reference itself"):
        ReplayEnvelope.model_validate(cycle)

    # Strict types: numeric bool, bool seq, epoch int timestamp, naive timestamp
    bad_variants: list[dict[str, Any]] = [
        {**_valid_envelope_dict(), "complete": 1},
        {
            **_valid_envelope_dict(),
            "events": [{**_valid_envelope_dict()["events"][1], "seq": True}],
        },
        {
            **_valid_envelope_dict(),
            "events": [{**_valid_envelope_dict()["events"][1], "event_time": 1700000000}],
        },
        {
            **_valid_envelope_dict(),
            "events": [
                {**_valid_envelope_dict()["events"][1], "event_time": "2026-12-13T20:00:00"}
            ],
        },
    ]
    for bad in bad_variants:
        with pytest.raises(ValidationError):
            ReplayEnvelope.model_validate(bad)

    # Bounded line parser: future major, duplicate key, NaN, oversize, deep nesting, empty
    bad_lines = [
        "",
        "[]",
        '{"envelope_version":"replay/v2","payload_version":"build/v1"}',
        '{"schema":"build/v2","case":"c1"}',
        '{"envelope_version":"replay/v1","envelope_version":"replay/v1"}',
        '{"envelope_version":"replay/v1","x":NaN}',
        "{" + " " * MAX_LINE_BYTES + "}",
        "[" * 1300 + "]" * 1300,
    ]
    for raw in bad_lines:
        with pytest.raises(ValueError):
            parse_replay_line(raw)


def test_backward_reader_upgrades_build_v1_fixtures_and_exports_json_schema() -> None:
    fixture_lines = Path("docs/contracts/cases.jsonl").read_bytes().splitlines()
    envelopes = [parse_replay_line(line) for line in fixture_lines]
    assert len(envelopes) == 8
    by_case = {env.case_id: env for env in envelopes}
    assert by_case["baseline"].payload_version == "build/v1"
    assert len(by_case["baseline"].revisions.unknown_fields) == 7
    assert by_case["truncated"].complete is False
    assert by_case["missing_event"].has_sequence_gap is True
    assert len(by_case["redelivery"].ordered_events()) == 2

    schema = export_replay_json_schema()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    jsonschema.Draft202012Validator.check_schema(schema)
    assert {"ReplayEnvelope", "CheckResult", "SuiteManifest"} <= set(schema["$defs"])

    env_schema = ReplayEnvelope.model_json_schema()
    valid_json = parse_replay_line(json.dumps(_valid_envelope_dict())).model_dump(mode="json")
    jsonschema.Draft202012Validator(env_schema).validate(valid_json)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.Draft202012Validator(env_schema).validate({**valid_json, "extra": True})


def test_causal_parents_and_redelivery_types() -> None:
    for parent in ("missing", "e2"):
        raw = _valid_envelope_dict()
        raw["events"][1]["parent_event_id"] = parent
        with pytest.raises(ValueError):
            parse_replay_line(json.dumps(raw))
    raw = _valid_envelope_dict()
    e = raw["events"][0]
    e["payload"]["flag"] = True
    raw["events"].append({**e, "payload": {**e["payload"], "flag": 1}})
    with pytest.raises(ValueError):
        parse_replay_line(json.dumps(raw))
    with pytest.raises(ValueError):
        parse_replay_line(json.dumps(_valid_envelope_dict()).replace('"rev-a"', "1e999"))
