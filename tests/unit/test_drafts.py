from dataclasses import replace
from pathlib import Path

import pytest

from examples.draft_review import demonstrate, lookup, run
from quality_engine.drafts import Approval, HarvestLedger, Simulation, Trial, harvest, search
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
                diagnosis_digest="sha256:" + "a" * 64,
            )


def test_reproduction_ledger_and_holdouts(tmp_path: Path) -> None:
    import sqlite3
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing

    case = run("source", "first")
    row = review([case], seed=7, floor=1).rows[0]
    rerun = run("repeat", "first")
    ledger = HarvestLedger(tmp_path / "ledger.sqlite3", case.scope.partition_key)

    def save(name: str, *, family: str = "policy", authorized: bool = True) -> str:
        return harvest(
            case,
            row,
            run(name, "first"),
            family=family,
            held_out=frozenset({"travel"}),
            reviewer="human",
            authorized=authorized,
            diagnosis_digest="sha256:" + "a" * 64,
            ledger=ledger,
        ).source_digest

    with pytest.raises(ValueError):
        save("repeat", authorized=False)
    with pytest.raises(ValueError):
        save("repeat", family=" TRAVEL ")
    assert not ledger.database.exists()
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert set(pool.map(save, ["repeat"] * 4)) == {row.source_digest}
    with pytest.raises(ValueError, match="Conflicting"):
        save("different")
    with pytest.raises(ValueError, match="Conflicting"):
        save("repeat", family="alias")
    with closing(sqlite3.connect(ledger.database)) as db:
        records = db.execute("SELECT * FROM harvest").fetchall()
        assert len(records) == 2 and len({v for _, v, _ in records}) == 1
        assert "human" not in repr(records) and "policy" not in repr(records)

    for original, observation in [
        (case, row.model_copy(update={"run_id": "other"})),
        (case, row.model_copy(update={"selected": False})),
    ]:
        with pytest.raises(ValueError):
            harvest(
                original,
                observation,
                rerun,
                family="policy",
                held_out=frozenset(),
                reviewer="human",
                authorized=True,
                diagnosis_digest="sha256:" + "a" * 64,
            )
    with pytest.raises(ValueError, match="lineage"):
        harvest(
            case,
            row,
            rerun,
            family="policy",
            held_out=frozenset(),
            reviewer="human",
            authorized=True,
            diagnosis_digest="sha256:" + "a" * 64,
            ledger=replace(ledger, partition=("other", "support_eu", "ci")),
        )


def test_normalized_query_leakage(tmp_path: Path) -> None:
    source = demonstrate(tmp_path / "review").source
    rows = [
        Trial("policy", "development", "policy@2", "policy@2"),
        Trial("shipping", "validation", "shipping@4", "shipping@4"),
        Trial("different", "test", "  POLICY\uff202 ", "policy@2"),
    ]
    with pytest.raises(ValueError, match="Contaminated"):
        search(
            source=source,
            manual="first",
            alternatives=["active"],
            trials=rows,
            evaluate=lookup,
            budget=6,
            author="author",
            rollback="release1",
        )
