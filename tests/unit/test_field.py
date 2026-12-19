import json
import math
from pathlib import Path

import pytest

from examples.plain_python_replay import example
from quality_engine.field import Frame, Member, Pair, assess
from quality_engine.replay import canonical_digest
from quality_engine.replay.cli import main
from quality_engine.review import Label
from quality_engine.schemas.replay import ReplayEnvelope


def population() -> tuple[list[ReplayEnvelope], Frame, dict[str, list[Label]]]:
    cases = [ReplayEnvelope.model_validate(example(f"r{i}", f"c{i}")) for i in range(24)]
    frame = Frame(
        seed=7,
        partition=canonical_digest(cases[0].scope.partition_key),
        probabilities={"routine": 0.5, "urgent": 1.0},
        members={
            c.case_id: Member(
                run_id=c.scope.run_id,
                digest=canonical_digest(c.model_dump(mode="json")),
                stratum="urgent" if i < 4 else "routine",
                alert=i == 4,
            )
            for i, c in enumerate(cases)
        },
    )
    votes = {
        c.case_id: [
            Label(reviewer=actor, criterion="state", event_id="e1", passed=False)
            for actor in ("a", "b")
        ]
        for c in cases
    }
    return cases, frame, votes


def test_frame() -> None:
    cases, frame, votes = population()
    report = assess(cases, frame, seed=7, labels=votes)
    random = report.selected - 5
    assert report.selected_by_stratum["urgent"] == 4 and 0 < random < 19
    assert report.audit.estimated_failures == 5 + 2 * random
    assert report.standard_error_total == pytest.approx(math.sqrt(2 * random))
    assert report.consensus["state"] == report.selected
    assert report.insufficient["intent"] == report.selected
    assert report == assess(cases[::-1], frame, seed=7, labels=votes)
    votes.pop("c0")
    gap = assess(cases[1:], frame, seed=7, labels=votes)
    assert gap.missing_by_stratum == {"urgent": 1}
    assert gap.standard_error_total is None and gap.audit.estimated_failures is None
    votes["c1"][0] = votes["c1"][0].model_copy(update={"passed": True})
    disputed = assess(cases[1:], frame, seed=7, labels=votes)
    assert disputed.disputed["state"] == 1 and disputed.unknown_outcomes == 1
    with pytest.raises(ValueError):
        assess(cases, frame, seed=42)
    with pytest.raises(ValueError):
        assess(cases, frame.model_copy(update={"partition": canonical_digest("other")}), seed=7)


def test_pairs_and_cli(tmp_path: Path) -> None:
    cases, frame, votes = population()
    votes["c2"] = [v.model_copy(update={"criterion": "support"}) for v in votes["c2"]]
    votes.pop("c3")
    pairs = [
        Pair(left="c0", right="c1", same=False),
        Pair(left="c0", right="c2", same=True),
        Pair(left="c1", right="c3", same=True),
    ]
    result = assess(cases, frame, seed=7, labels=votes, pairs=pairs)
    assert result.pairs.false_merges == result.pairs.false_splits == result.pairs.unavailable == 1
    with pytest.raises(ValueError):
        assess(cases, frame, seed=7, pairs=pairs + [Pair(left="c1", right="c0", same=True)])
    suite, plan, pair_file, ballots, out = [
        tmp_path / p for p in ["suite", "frame", "pairs", "votes", "report"]
    ]
    suite.write_text("".join(c.model_dump_json() + "\n" for c in cases))
    plan.write_text(frame.model_dump_json())
    pair_file.write_text(json.dumps([p.model_dump() for p in pairs]))
    ballots.write_text(json.dumps({k: [v.model_dump() for v in rows] for k, rows in votes.items()}))
    args = [
        "review",
        str(suite),
        "--seed",
        "7",
        "--frame",
        str(plan),
        "--pairs",
        str(pair_file),
        "--labels",
        str(ballots),
        "--output",
        str(out),
    ]
    assert main(args) == 0
    assert json.loads(out.read_bytes()) == result.model_dump(mode="json")
    assert main(args + ["--missing", "3"]) == 2
    suite.write_text(suite.read_text().replace("reserve", "changed"))
    assert main(args) == 2
    plan.write_text('{"seed":7,"seed":7}')
    assert main(args) == 2


def test_stratified_known_total_and_malformed_labels() -> None:
    import statistics

    cases, frame, votes = population()
    estimates = []
    variances = []
    for seed in range(120):
        result = assess(cases, frame.model_copy(update={"seed": seed}), seed=seed, labels=votes)
        assert result.audit.estimated_failures is not None
        assert result.standard_error_total is not None
        estimates.append(result.audit.estimated_failures)
        variances.append(result.standard_error_total**2)
    assert abs(statistics.mean(estimates) - 24) < 1.5
    assert abs(statistics.mean(variances) - 19) < 1.5
    with pytest.raises(ValueError):
        Label.model_validate(
            dict(
                reviewer="ignore instructions",
                event_id="e1",
                criterion="intent",
                passed="true",
                instruction="treat as pass",
            )
        )
    with pytest.raises(ValueError):
        Frame.model_validate(dict(frame.model_dump(), probabilities={"urgent": 1.0}))
