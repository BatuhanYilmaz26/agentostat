from types import SimpleNamespace
from typing import Any

import pytest

from examples.draft_review import lookup
from quality_engine.drafts import Trial
from quality_engine.optimizer import Proposal, propose


def test_grouped_search() -> None:
    def fake(**kwargs: Any) -> SimpleNamespace:
        assert "test_set" not in kwargs and "valset" not in kwargs
        (row,) = kwargs["dataset"]
        scores = kwargs["batch_evaluator"]([("first", row), ("active", row)])
        assert scores == [(0.0, {"matched": False}), (1.0, {"matched": True})]
        return SimpleNamespace(best_candidate="active")

    def run(budget: int, row: Trial) -> Proposal:
        return propose(
            fake,
            seed="first",
            development=[row],
            evaluate=lookup,
            config=object(),
            max_pairs=budget,
            forbidden=frozenset({"private"}),
        )

    dev = Trial("a", "development", "a@2", "a@2")
    assert run(2, dev) == Proposal("active", 2)
    with pytest.raises(ValueError):
        run(1, dev)
    with pytest.raises(ValueError):
        run(2, Trial("a", "test", "a@2", "a@2"))
    with pytest.raises(ValueError):
        run(2, Trial("private", "development", "a@2", "a@2"))
    with pytest.raises(ValueError):
        run(2, Trial(" PRIVATE ", "development", "a@2", "a@2"))
