from pathlib import Path

import pytest

from examples.plain_python_replay import example
from quality_engine.replay import load_replay_suite
from quality_engine.review import RUBRIC, Incident, Label, Snapshot, review
from quality_engine.schemas.insights import FaultLayer, RCARecord
from quality_engine.schemas.replay import ReplayEnvelope, RevisionSet


def test_audit_and_recurrence() -> None:
    cases = load_replay_suite(Path("docs/contracts/cases.jsonl"))
    with pytest.raises(ValueError, match="Run IDs"):
        review(cases, seed=10, floor=0.1)
    for i, case in enumerate(cases):
        scope = case.scope.model_copy(update={"run_id": case.case_id})
        cases[i] = case.model_copy(
            update={
                "scope": scope,
                "events": [e.model_copy(update={"scope": scope}) for e in case.events],
            }
        )
    audit = review(cases, seed=10, floor=0.1)
    assert review(cases[::-1], seed=10, floor=0.1) == audit
    assert sum(r.triggered for r in audit.rows) == 6
    assert audit.estimated_failures is None
    row = audit.rows[0]
    assert row.outcome == "fail" and row.probability == 1
    incident = Incident(cluster=row.clusters[0]).observe(row)
    with pytest.raises(ValueError):
        incident.close(fix="rev2", healthy=False, exposure=50, minimum=20, regression_passed=True)
    closed = incident.close(
        fix="rev2", healthy=True, exposure=50, minimum=20, regression_passed=True
    )
    assert closed.observe(row) == closed
    again = closed.observe(row.model_copy(update={"run_id": "new"}))
    assert not again.resolved and len(again.runs) == 2 and again.closures == ("rev2",)


def test_disagreement_and_nonresponse() -> None:
    case = ReplayEnvelope.model_validate(example())
    votes = [
        Label(reviewer=who, event_id="e1", criterion=k, passed=True)
        for k in RUBRIC
        for who in ("a", "b")
    ]

    def check(missing: int = 0) -> float | None:
        return review(
            [case], seed=0, floor=1, missing=missing, labels={"receipt": votes}
        ).estimated_failures

    assert check() == 0 and check(1) is None
    votes[0] = votes[0].model_copy(update={"passed": False})
    assert check() is None
    votes[1] = votes[1].model_copy(update={"passed": False})
    assert check() == 1
    votes.append(votes[0])
    with pytest.raises(ValueError):
        check()


def test_sampling_estimates_known_total() -> None:
    cases = [ReplayEnvelope.model_validate(example(f"r{i}", f"c{i}")) for i in range(20)]
    votes = {
        c.case_id: [
            Label(reviewer=w, event_id="e1", criterion="state", passed=False) for w in ("a", "b")
        ]
        for c in cases
    }
    estimates = [
        review(cases, seed=i, floor=0.25, labels=votes).estimated_failures for i in range(100)
    ]
    assert 17 < sum(x for x in estimates if x is not None) / 100 < 23


def test_snapshot() -> None:
    rev = RevisionSet(agent="a", corpus="k")
    raw = example()
    raw["revisions"] = rev
    for event in raw["events"]:
        event["revisions"] = rev
    case = ReplayEnvelope.model_validate(raw)
    layer = FaultLayer.PROMPT_INSTRUCTION
    snap = Snapshot(
        rev,
        {layer: {"prompt": "line1"}},
        frozenset(),
        frozenset(),
        partition=case.scope.partition_key,
    )
    r = RCARecord(
        snapshot_revision="a",
        kb_version="k",
        fault_layer=layer,
        anchor="prompt:1-1",
        mechanism="omission",
    )
    assert snap.validate(case, r).startswith("sha256:") and r.verified is False
    for patch in (
        {"anchor": "prompt:1-2"},
        {"snapshot_revision": "fake"},
        {"anchor": "C:\\prompt:1-1"},
    ):
        with pytest.raises(ValueError):
            snap.validate(case, r.model_copy(update=patch))


def test_incident_tracker_lifecycle_and_diagnosis() -> None:
    from dataclasses import replace

    from examples.draft_review import run
    from quality_engine.drafts import harvest
    from quality_engine.review import IncidentTracker

    failing = [run("run_0", "first"), run("run_1", "first")]
    rev = failing[0].revisions
    audit1 = review([failing[0]], seed=1, floor=1.0)
    tracker = IncidentTracker()
    delta1 = tracker.ingest(audit1, operation_ids={failing[0].case_id: "op_shared"})
    assert len(delta1["new"]) == 1 and not delta1["recurring"] and not delta1["reopened"]
    cid = delta1["new"][0]

    # Attach validated 5-layer RCA diagnosis; starts unverified until separate reproduction.
    snap = Snapshot(
        rev,
        {FaultLayer.PROMPT_INSTRUCTION: {"prompt": "line1"}},
        frozenset(),
        frozenset(),
        partition=failing[0].scope.partition_key,
    )
    rca = RCARecord(
        snapshot_revision=rev.agent,
        kb_version=rev.corpus,
        fault_layer=FaultLayer.PROMPT_INSTRUCTION,
        anchor="prompt:1-1",
        mechanism="missing_check",
    )
    diag = tracker.attach_diagnosis(cid, failing[0], snap, rca)
    assert not diag.verified
    with pytest.raises(ValueError, match="unverified"):
        tracker.attach_diagnosis(cid, failing[0], snap, rca.model_copy(update={"verified": True}))
    with pytest.raises(ValueError, match="bound"):
        tracker.attach_diagnosis(cid, failing[1], snap, rca)
    with pytest.raises(ValueError, match="Conflicting"):
        tracker.ingest(audit1, operation_ids={failing[0].case_id: "changed"})
    assert tracker.summary()[cid]["unique_operations"] == 1
    receipt = harvest(
        failing[0],
        audit1.rows[0],
        failing[1],
        family="policy",
        held_out=frozenset(),
        reviewer="reviewer",
        authorized=True,
        diagnosis_digest=diag.diagnosis_digest,
    )
    for wrong in [
        replace(receipt, diagnosis_digest="sha256:" + "a" * 64),
        replace(receipt, replay_digest="not-a-digest"),
        replace(receipt, source_digest="sha256:" + "f" * 64),
    ]:
        with pytest.raises(ValueError):
            tracker.verify_diagnosis(cid, *failing, receipt=wrong)
    with pytest.raises(ValueError):
        tracker.verify_diagnosis(cid, failing[0], failing[0], receipt=receipt)
    assert not tracker.summary()[cid]["diagnosis_verified"]
    verified_diag = tracker.verify_diagnosis(cid, *failing, receipt=receipt)
    assert verified_diag.verified
    tracker.ingest(
        audit1.model_copy(update={"missing": 1}), operation_ids={failing[0].case_id: "op_shared"}
    )
    with pytest.raises(ValueError, match="Ingestion gap"):
        tracker.resolve(
            cid,
            fix="rev2",
            healthy=True,
            missing_ingested=0,
            exposure=100,
            minimum=50,
            regression_passed=True,
        )
    with pytest.raises(ValueError, match="Incomplete"):
        tracker.reconcile_ingestion(cid, review([failing[1]], seed=1, floor=1.0))
    tracker.reconcile_ingestion(cid, audit1)
    with pytest.raises(ValueError):
        tracker.resolve(
            cid,
            fix="rev2",
            healthy=True,
            missing_ingested=0,
            exposure=True,
            minimum=1,
            regression_passed=True,
        )

    # Ingestion gap (missing_ingested > 0) must block closure even if healthy=True.
    with pytest.raises(ValueError, match="Ingestion gap"):
        tracker.resolve(
            cid,
            fix="rev2",
            healthy=True,
            missing_ingested=1,
            exposure=100,
            minimum=50,
            regression_passed=True,
        )
    tracker.resolve(
        cid,
        fix="rev2",
        healthy=True,
        missing_ingested=0,
        exposure=100,
        minimum=50,
        regression_passed=True,
    )
    assert tracker.summary()[cid]["resolved"] is True

    # Recurrence on a new run with the same operation ID reopens incident & separates counts.
    recur_case = failing[0].model_copy(
        update={
            "scope": failing[0].scope.model_copy(update={"run_id": "run_recur"}),
            "events": [
                e.model_copy(
                    update={"scope": failing[0].scope.model_copy(update={"run_id": "run_recur"})}
                )
                for e in failing[0].events
            ],
        }
    )
    audit2 = review([recur_case], seed=1, floor=1.0)
    delta2 = tracker.ingest(audit2, operation_ids={recur_case.case_id: "op_shared"})
    assert delta2["reopened"] == [cid]
    stats = tracker.summary()[cid]
    assert stats["unique_runs"] == 2
    assert stats["unique_operations"] == 1
    assert stats["reopened_count"] == 1
    assert stats["resolved"] is False
    assert stats["diagnosis_verified"] is True


@pytest.mark.parametrize("layer", list(FaultLayer))
def test_scoped_diagnosis_all_layers(layer: FaultLayer) -> None:
    from dataclasses import replace

    from examples.draft_review import run

    base = run("a", "first")
    fetch, answer = base.events
    case = base.model_copy(
        update={"events": [fetch.model_copy(update={"trace_id": "aa", "span_id": "bb"}), answer]}
    )
    snapshot = Snapshot(
        case.revisions,
        {layer: {"src/config": "one\ntwo"}},
        frozenset({"policy@1", "unseen@1"}),
        frozenset({("aa", "bb")}),
        case.scope.partition_key,
    )
    anchor = {FaultLayer.KB_CONTENT: "policy@1", FaultLayer.UPSTREAM_API: "span:bb"}.get(
        layer, "src/config:1-2"
    )
    record = RCARecord(
        snapshot_revision=case.revisions.agent,
        kb_version=case.revisions.corpus,
        fault_layer=layer,
        anchor=anchor,
        mechanism="hypothesis",
    )
    assert snapshot.validate(case, record).startswith("sha256:") and not record.verified
    with pytest.raises(ValueError, match="deployment"):
        replace(snapshot, partition=("foreign", "support_eu", "ci")).validate(case, record)
    with pytest.raises(ValueError, match="deployment"):
        snapshot.validate(
            case.model_copy(
                update={"events": [fetch, answer.model_copy(update={"revisions": RevisionSet()})]}
            ),
            record,
        )
    with pytest.raises(ValueError, match="deployment"):
        other_run = run("other", "first")
        snapshot.validate(case.model_copy(update={"events": [fetch, other_run.events[1]]}), record)
    if layer == FaultLayer.KB_CONTENT:
        with pytest.raises(ValueError, match="Unknown document"):
            replace(snapshot, documents=frozenset()).validate(case, record)
        with pytest.raises(ValueError, match="Unknown document"):
            snapshot.validate(case, record.model_copy(update={"anchor": "unseen@1"}))
        invalid = fetch.model_copy(update={"payload": {"stale_doc_ids": "policy@1"}})
        with pytest.raises(ValueError, match="Malformed"):
            snapshot.validate(case.model_copy(update={"events": [invalid, answer]}), record)
    elif layer == FaultLayer.UPSTREAM_API:
        with pytest.raises(ValueError, match="Unknown span"):
            replace(snapshot, spans=frozenset({("ff", "bb")})).validate(case, record)
        other = answer.model_copy(update={"trace_id": "ff", "span_id": "bb"})
        with pytest.raises(ValueError, match="ambiguous"):
            snapshot.validate(case.model_copy(update={"events": [case.events[0], other]}), record)
    else:
        with pytest.raises(ValueError, match="source range"):
            replace(snapshot, files={}).validate(case, record)
