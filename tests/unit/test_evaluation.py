import pytest

from quality_engine.evaluation import (
    EvidenceCase,
    Goal,
    Label,
    calibrate,
    calibration_report,
    freeze,
)


def test_sandbox_oracle() -> None:
    goal = Goal("demo", 5000, 2000, 1)
    assert goal.synthesize() == {
        "wrong_amount": "amount",
        "missing_approval": "grant",
        "wrong_owner": "grant",
        "stale": "grant",
        "duplicate_effect": "wrong_terminal_state",
        "retry": "accepted",
    }
    assert "retry" not in goal.synthesize(3)
    with pytest.raises(ValueError):
        Goal("demo", 5000, 0, 1)


def test_diagnostics() -> None:
    cases = [
        EvidenceCase("a", "development", frozenset(["a@2"]), frozenset(["a@1"])),
        EvidenceCase("b", "calibration", frozenset(["b@1"])),
        EvidenceCase("c", "validation", frozenset(["c@1", "d@1"])),
        EvidenceCase("e", "test", frozenset()),
    ]
    assert [r.stratum for r in cases] == ["conflict", "single", "multi", "unanswerable"]
    assert freeze(cases).startswith("sha256:")
    assert cases[2].compare(["c@1"], lambda docs: docs) == dict(
        retrieval=False, answer=False, gold_answer=True
    )
    assert not cases[3].compare(["decoy"], lambda docs: docs)["answer"]
    with pytest.raises(ValueError, match="Contaminated"):
        freeze([*cases, EvidenceCase("another", "test", frozenset(["a@3"]))])


def test_calibration() -> None:
    fit = [Label("a", 0.9, False), Label("b", 0.1, True)]
    result = calibrate(fit, [Label("x", 0.9, False), Label("y", 0.1, True, False)])
    assert result["scaled_brier"] < result["raw_brier"] and result["disputed"] == 1
    with pytest.raises(ValueError):
        calibrate(fit, fit)


def test_reliability_reports_include_empty_bins_and_disputed_counts() -> None:
    from typing import Any

    fit = [Label("a", 0.9, False), Label("b", 0.1, True)]
    labels = [
        Label("c", 1.0, True, True),
        Label("d", 0.0, False, False),
        Label("e", 0.6, False, True),
        Label("f", 0.5, True),
    ]
    result: dict[str, Any] = calibration_report(fit, labels)
    assert result["comparison"] == "raw"
    assert result["validation"] == dict(
        total=4, paired=3, scored=3, unpaired=1, matrix=[[1, 1], [0, 1]], agreement=2 / 3
    )
    assert result["fit"]["agreement"] is None
    for key in ("raw", "scaled"):
        assert len(result[key]) == 10
        assert sum(b["count"] for b in result[key]) == 3
    assert result["raw"][0]["observed"] == 0 and result["raw"][-1]["observed"] == 1
    assert result["raw"][5]["mean_probability"] == 0.5
    assert result["raw"][2]["observed"] is None
    assert calibration_report(fit, [Label("c", 0.9, False)])["comparison"] == "scaled"
    for row in [
        Label(" A ", 0.7, True),
        Label("c", True, True),
        Label("c", float("nan"), False),
        Label("c", 0.5, False, True),
    ]:
        with pytest.raises(ValueError):
            calibration_report(fit, [row])


def test_versioned_source_families() -> None:
    cases = [
        EvidenceCase("a", "development", frozenset({"policy@v1"})),
        EvidenceCase("b", "calibration", frozenset({"b@v1"})),
        EvidenceCase("c", "validation", frozenset({"c@v1"})),
    ]
    for bad in [
        EvidenceCase("d", "test", frozenset({"POLICY@v2"})),
        EvidenceCase(" A ", "test", frozenset()),
        EvidenceCase("d", "test", frozenset({"draft"})),
        EvidenceCase("d", "test", frozenset({"doc@v1"}), frozenset({"doc@v1"})),
    ]:
        with pytest.raises(ValueError):
            freeze([*cases, bad])
    with pytest.raises(ValueError):
        Goal("demo", 5000, 2000, 1).synthesize(True)


def test_synthetic_search_and_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    from quality_engine.evaluation import Transfer
    from quality_engine.synthesis import search

    goal = Goal("demo", 5000, 2000, 1)
    step = Transfer("demo", 2000, 1, True, "intent")
    proposals = [
        (replace(step, approved=False),),
        (replace(step, amount=20000),),
        (step, replace(step, key="other")),
    ]
    result = search(goal, proposals, budget=6, fanout=3)
    assert [r.feedback for r in result.attempts] == [
        "grant",
        "amount",
        "wrong_terminal_state",
        "accepted",
        "accepted",
    ]
    assert result.executions == 6 and result.request and result.selected == 3
    assert result == search(goal, proposals, budget=6, fanout=3)
    blocked = search(goal, proposals, budget=5, fanout=3)
    assert blocked.stop == "budget" and blocked.selected is None and not blocked.request
    denied = search(goal, [proposals[0], proposals[0]], budget=6)
    assert denied.stop == "no_progress" and denied.executions == 1 and not denied.request
    with pytest.raises(ValueError):
        search(goal, [(step,)], budget=0)
    with pytest.raises(ValueError):
        search(goal, [(replace(step, amount=True),)], budget=3)
    monkeypatch.setattr(Goal, "execute", lambda self, steps: (3000, 1, "accepted"))
    invalid = search(goal, [proposals[0]], budget=4)
    assert invalid.attempts[0].feedback == "invalid_preconditions" and not invalid.request
    states = iter([(3000, 1, "accepted"), (5000, 0, "accepted")])
    monkeypatch.setattr(Goal, "execute", lambda self, steps: next(states))
    with pytest.raises(ValueError, match="Unstable"):
        search(goal, [(step,)], budget=2)
