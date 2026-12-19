"""Run one offline acceptance walkthrough and write inspectable synthetic evidence."""

import asyncio
import hashlib
import json
import subprocess
import sys
import tempfile
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from examples.business_replay import example
from examples.draft_review import demonstrate
from examples.evaluate import evaluate
from examples.optimizer_benchmark import benchmark, fixture
from quality_engine.evaluation import Goal, Label, Transfer, calibration_report
from quality_engine.replay.cli import main as replay
from quality_engine.synthesis import search as search_transfers


def expect(status: int, expected: int) -> None:
    if status != expected:
        raise RuntimeError(f"Expected exit {expected}, observed {status}")


def walkthrough(root: Path) -> dict[str, Any]:
    root.mkdir(exist_ok=False, parents=True)
    evidence = root / "evidence"
    draft = demonstrate(evidence)
    for name, status in [("baseline", 1), ("candidate", 0)]:
        expect(
            replay(
                [
                    "replay",
                    str(evidence / (name + ".jsonl")),
                    "--output",
                    str(root / (name + ".json")),
                    "--junit",
                    str(root / (name + ".xml")),
                ]
            ),
            status,
        )
    expect(
        replay(
            [
                "compare",
                str(root / "baseline.json"),
                str(root / "candidate.json"),
                "--markdown",
                str(root / "comparison.md"),
                "--output",
                str(root / "comparison.json"),
            ]
        ),
        0,
    )
    for name, corrected in [("before", False), ("after", True)]:
        path = root / f"workloads-{name}.jsonl"
        path.write_text(
            "".join(
                json.dumps(example(f, corrected=corrected)) + "\n"
                for f in ("invoice", "delegation")
            ),
            encoding="utf-8",
        )
        expect(
            replay(["replay", str(path), "--output", str(path.with_suffix(".json"))]),
            0 if corrected else 1,
        )
    expect(
        replay(
            [
                "compare",
                str(root / "workloads-before.json"),
                str(root / "workloads-after.json"),
                "--output",
                str(root / "workloads.json"),
            ]
        ),
        0,
    )
    if json.loads((root / "workloads.json").read_bytes())["fixed"] != 2:
        raise RuntimeError("Unexpected workload results")
    counterexamples = subprocess.run(
        [sys.executable, "-m", "examples.span_evaluation", "--regressions"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    expect(counterexamples.returncode, 1)
    spans = json.loads(counterexamples.stdout)
    if set(spans) != {"ordinary", "retry", "late", "missing", "detached", "duplicate"} or any(
        spans[k]
        != {
            "causal_order": k in ("ordinary", "retry", "duplicate"),
            "terminal_state": k != "duplicate",
        }
        for k in spans
    ):
        raise RuntimeError("Unexpected trajectory verdicts")
    retrieval = asyncio.run(evaluate(compare_all=True))
    if set(retrieval) != {"hybrid", "lexical", "vector", "reranked"} or any(
        r["evidence_hits"] != r["required_documents"]
        or not isinstance(r["required_documents"], int)
        or r["required_documents"] <= 0
        for r in (retrieval["lexical"], retrieval["hybrid"])
    ):
        raise RuntimeError("Unexpected retrieval regression")
    calibration = calibration_report(
        [Label("fit_a", 0.85, False), Label("fit_b", 0.15, True)],
        [
            Label("v_a", 0.9, False, False),
            Label("v_b", 0.1, True, True),
            Label("v_c", 0.5, True, False),
        ],
    )
    goal = Goal("demo", 5000, 2000, 1)
    ledger = goal.synthesize()
    step = Transfer("demo", 2000, 1, True, "fixture")
    plan = search_transfers(
        goal,
        [
            (replace(step, approved=False),),
            (replace(step, amount=20000),),
            (step, replace(step, key="second")),
        ],
        budget=6,
        fanout=3,
    )
    if plan.selected is None or plan.executions > 6:
        raise RuntimeError("No verified candidate")
    (root / "transfers.json").write_text(json.dumps(asdict(plan), indent=2), encoding="utf-8")
    if ledger["duplicate_effect"] != "wrong_terminal_state" or ledger["retry"] != "accepted":
        raise RuntimeError("Unexpected sandbox result")
    search = benchmark(root / "search", fixture())
    if search["state"] != "draft":
        raise RuntimeError("Candidate blocked")
    report = dict(
        kind="synthetic",
        draft_digest=draft.digest,
        scope="offline",
        baseline_exit=1,
        candidate_exit=0,
        comparison_exit=0,
        spans=spans,
        retrieval=retrieval,
        optimizer=search,
        calibration=calibration,
        ledger=ledger,
        files={
            f.relative_to(root).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
            for f in sorted(root.rglob("*"))
            if f.is_file()
        },
    )
    with (root / "summary.json").open("x", encoding="utf-8") as out:
        json.dump(report, out, indent=2, sort_keys=True)
    return report


if __name__ == "__main__":
    base = Path("artifacts")
    base.mkdir(exist_ok=True)
    target = Path(tempfile.mkdtemp(dir=base, prefix="acceptance-")) / "results"
    walkthrough(target)
    print("Synthetic checks passed. See", target.resolve() / "summary.json")
