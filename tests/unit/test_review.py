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
    case = ReplayEnvelope.model_validate(example()).model_copy(update={"revisions": rev})
    layer = FaultLayer.PROMPT_INSTRUCTION
    snap = Snapshot(rev, {layer: {"prompt": "line1"}}, frozenset(), frozenset())
    r = RCARecord(
        snapshot_revision="a",
        kb_version="k",
        fault_layer=layer,
        anchor="prompt:1-1",
        mechanism="omission",
    )
    assert snap.validate(case, r).startswith("sha256:") and r.verified is False
    for patch in ({"anchor": "prompt:1-2"}, {"snapshot_revision": "fake"}):
        with pytest.raises(ValueError):
            snap.validate(case, r.model_copy(update=patch))
