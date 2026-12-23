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
from examples.draft_review import run as run_lookup
from examples.evaluate import evaluate
from examples.optimizer_benchmark import benchmark, fixture
from quality_engine.drafts import Approval, Simulation
from quality_engine.evaluation import (
    Goal,
    Label,
    Transfer,
    calibration_report,
    cohens_kappa,
    freeze,
    paired_family_bootstrap,
    safety_upper_bound,
    select_thresholds,
)
from quality_engine.mcp_auth import (
    DelegatedGrant,
    McpAuthorizationBoundary,
    McpRequestContext,
)
from quality_engine.replay.cli import main as replay
from quality_engine.replay.engine import run_replay_suite
from quality_engine.review import IncidentTracker, Snapshot, review
from quality_engine.schemas.insights import FaultLayer, RCARecord
from quality_engine.schemas.replay import ReplayEnvelope, RevisionSet
from quality_engine.synthesis import (
    CorpusDocument,
    synthesize_rag_suite,
)
from quality_engine.synthesis import (
    search as search_transfers,
)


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

    # 1. Evidence-first four-stratum RAG synthesis and replay verification.
    rag_revs = RevisionSet(agent="a1", policy="p1", prompt="pr1", corpus="kb1", adapter="bm25")
    rag_docs = [
        CorpusDocument("refund", "v2", True, "fam_conflict", "development"),
        CorpusDocument("refund", "v1", False, "fam_conflict", "development"),
        CorpusDocument("shipping", "v1", True, "fam_single", "calibration"),
        CorpusDocument("billing", "v1", True, "fam_multi", "validation"),
        CorpusDocument("tax", "v1", True, "fam_multi", "validation"),
        CorpusDocument("legacy_sla", "v1", False, "fam_unanswerable", "test"),
    ]
    rag_clean, rag_manifest, labels_rag = synthesize_rag_suite(
        rag_docs, partition=("demo", "rag", "ci"), revisions=rag_revs
    )
    rag_bad, _, counter_labels = synthesize_rag_suite(
        rag_docs,
        partition=("demo", "rag", "ci"),
        revisions=rag_revs,
        include_counterexamples=True,
    )
    rag_clean_report = run_replay_suite(rag_clean)
    rag_bad_report = run_replay_suite(rag_bad)
    if rag_clean_report.exit_code != 0 or rag_bad_report.exit_code != 1:
        raise RuntimeError("Unexpected RAG synthesis verdicts")
    if freeze(labels_rag) != freeze(counter_labels):
        raise RuntimeError("Counterexample evidence changed")
    diagnostics = {}
    for label in labels_rag:
        hits = sorted(label.required | label.stale)
        diagnostics[label.stratum] = label.compare(hits, lambda context: context)
    rag_synthesis = {
        "evidence_digest": freeze(labels_rag),
        "cite_all_by_stratum": diagnostics,
        "suite_id": rag_manifest.suite_id,
        "manifest_digest": rag_manifest.manifest_digest,
        "clean_passed": rag_clean_report.passed,
        "counterexample_failed": rag_bad_report.failed,
    }

    # 2. Statistical uncertainty, Cohen's kappa, and advisory threshold selection.
    statistics = {
        "safety_upper_bound_zero_of_300": safety_upper_bound(0, 300, alpha=0.05),
        "validation_kappa": cohens_kappa([[8, 2], [1, 9]]),
        "paired_bootstrap": paired_family_bootstrap(
            [("fam_1", 0.0, 1.0), ("fam_2", 0.0, 1.0), ("fam_3", 1.0, 1.0), ("fam_4", 0.0, 1.0)],
            iterations=500,
            seed=7,
        ),
        "threshold_selection": select_thresholds(
            [
                Label("f1", 0.05, False, False),
                Label("f2", 0.10, False, False),
                Label("f3", 0.45, False, False),
                Label("f4", 0.55, True, True),
                Label("f5", 0.90, True, True),
                Label("f6", 0.95, True, True),
            ],
            max_false_allow=0.0,
            max_review_rate=0.40,
        ),
    }

    # 3. Multi-run incident tracking, 5-layer RCA verification, closure, and recurrence proof.
    base_env = ReplayEnvelope.model_validate_json((evidence / "original.jsonl").read_text("utf-8"))
    tracker = IncidentTracker()
    inc_delta = tracker.ingest(
        review([base_env], seed=9, floor=1.0), operation_ids={base_env.case_id: "op_1"}
    )
    cluster_id = inc_delta["new"][0]
    snap = Snapshot(
        base_env.revisions,
        {FaultLayer.RETRIEVER_CONFIG: {"rank": "first"}},
        frozenset(),
        frozenset(),
        partition=base_env.scope.partition_key,
    )
    rca = RCARecord(
        snapshot_revision=base_env.revisions.agent,
        kb_version=base_env.revisions.corpus,
        fault_layer=FaultLayer.RETRIEVER_CONFIG,
        anchor="rank:1-1",
        mechanism="first result wins",
    )
    tracker.attach_diagnosis(cluster_id, base_env, snap, rca)
    tracker.verify_diagnosis(
        cluster_id,
        base_env,
        ReplayEnvelope.model_validate_json((evidence / "baseline.jsonl").read_bytes()),
        receipt=draft.source,
    )
    tracker.resolve(
        cluster_id,
        fix="release2",
        healthy=True,
        missing_ingested=0,
        exposure=50,
        minimum=20,
        regression_passed=run_replay_suite(
            [ReplayEnvelope.model_validate_json((evidence / "candidate.jsonl").read_bytes())]
        ).exit_code
        == 0,
    )
    recurrence = run_lookup("recurrence", "first")
    delta = tracker.ingest(
        review([recurrence], seed=9, floor=1.0), operation_ids={recurrence.case_id: "op_1"}
    )
    if delta["reopened"] != [cluster_id]:
        raise RuntimeError("Missed recurrence")
    incidents = tracker.summary()

    # 4. Authenticated MCP delegation narrowing and authorization receipt.
    mcp_boundary = McpAuthorizationBoundary(
        resource_uri="https://mcp.eu-west-1.example/tools",
        region="eu_west_1",
        allowed_origins=frozenset({"https://host.eu-west-1.example"}),
        require_origin=True,
    )
    root_grant = DelegatedGrant(
        grant_id="grant_root",
        subject="user_demo",
        delegate="agent_main",
        tenant_id="demo",
        project_id="support_eu",
        environment="ci",
        region="eu_west_1",
        resource_uri="https://mcp.eu-west-1.example/tools",
        task_id="task_1",
        permissions=("read_order", "query_kb"),
        expires_at=2000,
    )
    narrowed = mcp_boundary.narrow_grant(
        root_grant,
        grant_id="grant_child",
        delegate="subagent_lookup",
        permissions=("read_order",),
        expires_at=1500,
        now=1000,
    )
    mcp_receipt = mcp_boundary.authorize_tool_call(
        McpRequestContext(
            audience="https://mcp.eu-west-1.example/tools",
            origin="https://host.eu-west-1.example",
            tenant_id="demo",
            project_id="support_eu",
            environment="ci",
            region="eu_west_1",
            request_id="req_1",
        ),
        narrowed,
        tool_name="check_order_status",
        operation="read_order",
        now=1200,
    )

    # 5. Staged rollout simulation (approval -> shadow -> canary -> rollback).
    approval = Approval(digest=draft.digest, reviewer="independent_reviewer", expires=2000)
    shadow = Simulation(draft).advance(approval, now=1200, healthy=True, exposure=50, minimum=20)
    canary = shadow.advance(approval, now=1300, healthy=True, exposure=100, minimum=20)
    rollback_target = canary.rollback()
    rollout_simulation = {
        "draft_digest": draft.digest,
        "stages_reached": [shadow.stage, canary.stage],
        "rollback_target": rollback_target,
    }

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
        statistics=statistics,
        rag_synthesis=rag_synthesis,
        incidents=incidents,
        mcp_delegation=mcp_receipt.model_dump(mode="json"),
        rollout_simulation=rollout_simulation,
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
