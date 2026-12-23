"""An offline regression and draft walkthrough. All data and identities are synthetic."""

import json
import tempfile
from dataclasses import asdict
from pathlib import Path

from quality_engine.archive import Archive
from quality_engine.drafts import Draft, HarvestLedger, Trial, harvest, search
from quality_engine.replay import compare_reports, run_replay_suite
from quality_engine.review import Snapshot, review
from quality_engine.schemas.insights import FaultLayer, RCARecord
from quality_engine.schemas.replay import ReplayEnvelope


def lookup(strategy: str, query: str) -> str:
    # Each query points to the current revision, with the superseded one first in search.
    doc, version = query.split("@")
    hits = [f"{doc}@{int(version) - 1}", query]
    if strategy == "active":
        return hits[-1]
    if strategy == "first":
        return hits[0]
    raise ValueError("Unknown draft")


def run(run_id: str, strategy: str) -> ReplayEnvelope:
    scope = dict(tenant_id="demo", project_id="support_eu", environment="ci", run_id=run_id)
    rev = dict(
        agent="release1",
        corpus="kb2",
        prompt="v1",
        adapter=strategy,
        schema_version="knowledge/v1",
        model_deployment="fixture",
        policy="v2",
    )
    return ReplayEnvelope.model_validate(
        dict(
            case_id="stale",
            payload_version="knowledge/v1",
            scope=scope,
            complete=True,
            revisions=rev,
            events=[
                dict(
                    event_id="fetch",
                    seq=1,
                    kind="retrieval",
                    scope=scope,
                    revisions=rev,
                    payload=dict(active_doc_ids=["policy@2"], stale_doc_ids=["policy@1"]),
                ),
                dict(
                    event_id="answer",
                    seq=2,
                    kind="citation_claim",
                    scope=scope,
                    revisions=rev,
                    payload=dict(cited_doc_ids=[lookup(strategy, "policy@2")]),
                ),
            ],
        )
    )


def demonstrate(output: Path) -> Draft:
    output.mkdir(parents=True, exist_ok=False)
    case = run("original", "first")
    archive = Archive(output / "evidence.sqlite3", case.scope.partition_key)
    ref = archive.reference(archive.put(case, offset=1))
    case = archive.resolve(ref, expected=case.revisions)
    row = review([case], seed=9, floor=0.05).rows[0]
    diagnosis = RCARecord(
        snapshot_revision="release1",
        kb_version="kb2",
        fault_layer=FaultLayer.RETRIEVER_CONFIG,
        anchor="rank:1-1",
        mechanism="first result wins",
    )
    snapshot = Snapshot(
        case.revisions,
        {FaultLayer.RETRIEVER_CONFIG: {"rank": "first"}},
        frozenset(),
        frozenset(),
        partition=case.scope.partition_key,
    )
    rerun = run("reproduction", "first")
    receipt = harvest(
        case,
        row,
        rerun,
        family="policy",
        held_out=frozenset({"shipping", "hours"}),
        reviewer="reviewer",
        authorized=True,
        ledger=HarvestLedger(output / "harvest.sqlite3", case.scope.partition_key),
        diagnosis_digest=snapshot.validate(case, diagnosis),
    )
    trials = [
        Trial("policy", "development", "policy@2", "policy@2"),
        Trial("shipping", "validation", "shipping@4", "shipping@4"),
        Trial("hours", "test", "hours@5", "hours@5"),
    ]
    draft = search(
        source=receipt,
        manual="first",
        alternatives=["active"],
        trials=trials,
        evaluate=lookup,
        budget=6,
        author="author",
        rollback="release1",
    )
    candidate = run("candidate", draft.text)
    archive.put(rerun, offset=2)
    archive.put(candidate, offset=3)
    comparison = compare_reports(run_replay_suite([rerun]), run_replay_suite([candidate]))
    if comparison.exit_code or not draft.gate_passed:
        raise ValueError("Blocked draft")
    for name, env in [("original", case), ("baseline", rerun), ("candidate", candidate)]:
        (output / (name + ".jsonl")).write_text(env.model_dump_json() + "\n", encoding="utf-8")
    (output / "draft.json").write_text(
        json.dumps(
            {
                "state": "draft",
                "archive_counts": archive.rollup(through=3),
                "digest": draft.digest,
                "proposal": asdict(draft),
                "diagnosis": diagnosis.model_dump(mode="json"),
                "review": row.model_dump(mode="json"),
                "comparison": comparison.model_dump(mode="json"),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return draft


if __name__ == "__main__":
    root = Path("artifacts")
    root.mkdir(exist_ok=True)
    path = Path(tempfile.mkdtemp(dir=root)) / "review"
    draft = demonstrate(path)
    print("Draft only", draft.digest, path)
