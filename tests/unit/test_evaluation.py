import pytest

from quality_engine.evaluation import EvidenceCase, Goal, Label, calibrate, freeze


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
