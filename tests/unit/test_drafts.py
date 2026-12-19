from dataclasses import replace
from pathlib import Path

import pytest

from examples.draft_review import demonstrate, lookup, run
from quality_engine.drafts import Approval, Simulation, Trial, harvest, search
from quality_engine.replay import load_replay_suite, run_replay_suite
from quality_engine.review import review


def test_failure_to_draft(tmp_path: Path) -> None:
    output = tmp_path / "proof"
    draft = demonstrate(output)
    assert draft.gate_passed and draft.text == "active" and draft.evaluated_pairs == 6
    assert run_replay_suite(load_replay_suite(output / "baseline.jsonl")).failed == 1
    assert run_replay_suite(load_replay_suite(output / "candidate.jsonl")).passed == 1
    approval = Approval(draft.digest, "human", 100)
    start = Simulation(draft)
    for invalid in [
        replace(approval, expires=1),
        replace(approval, digest="stale"),
        replace(approval, reviewer="author"),
    ]:
        with pytest.raises(ValueError):
            start.advance(invalid, 1, healthy=True, exposure=1, minimum=1)
    shadow = start.advance(approval, 1, healthy=True, exposure=1, minimum=1)
    with pytest.raises(ValueError):
        shadow.advance(approval, 2, healthy=True, exposure=1, minimum=2)
    canary = shadow.advance(approval, 2, healthy=True, exposure=2, minimum=2)
    assert canary.rollback() == "release1" and start.stage == "draft"
    trials = [
        Trial("policy", "development", "a@1", "a@1"),
        Trial("policy", "validation", "a@1", "a@1"),
    ]
    with pytest.raises(ValueError, match="Contaminated"):
        search(
            source=draft.source,
            manual="first",
            alternatives=["active"],
            trials=trials,
            evaluate=lookup,
            budget=6,
            author="author",
            rollback="release1",
        )


def test_clean_rerun_required() -> None:
    case = run("a", "first")
    row = review([case], seed=7, floor=1).rows[0]
    for rerun in [case, run("b", "active")]:
        with pytest.raises(ValueError):
            harvest(
                case,
                row,
                rerun,
                family="a",
                held_out=frozenset(),
                reviewer="human",
                authorized=True,
                diagnosis_digest="revision",
            )
