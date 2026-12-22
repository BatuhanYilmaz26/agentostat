import hashlib
import json
from pathlib import Path

import pytest

from examples.acceptance import walkthrough


def test_acceptance(tmp_path: Path) -> None:
    output = tmp_path / "proof"
    summary = walkthrough(output)
    assert summary["scope"] == "offline"
    (incident,) = summary["incidents"].values()
    assert incident["diagnosis_verified"] and incident["reopened_count"] == 1
    assert incident["unique_runs"] == 2 and incident["unique_operations"] == 1
    assert not incident["resolved"] and incident["closures"] == ["release2"]
    assert summary["optimizer"]["state"] == "draft"
    assert summary["candidate_exit"] == 0 and summary["baseline_exit"] == 1
    assert summary["calibration"]["validation"]["scored"] == 2
    assert summary["ledger"]["missing_approval"] == "grant"
    diagnostics = summary["rag_synthesis"]["cite_all_by_stratum"]
    assert len(diagnostics) == 4 and all(row["gold_answer"] for row in diagnostics.values())
    assert not diagnostics["unanswerable"]["retrieval"] and not diagnostics["conflict"]["answer"]
    assert summary["rag_synthesis"]["clean_passed"] == 4
    assert summary["rag_synthesis"]["counterexample_failed"] == 2
    assert summary["statistics"]["threshold_selection"]["feasible"] is True
    assert summary["mcp_delegation"]["grant_id"] == "grant_child"
    assert summary["rollout_simulation"]["stages_reached"] == ["shadow", "canary"]
    assert summary["rollout_simulation"]["rollback_target"] == "release1"
    saved = json.loads((output / "summary.json").read_text())
    for name, value in saved["files"].items():
        assert hashlib.sha256((output / name).read_bytes()).hexdigest() == value
    assert {
        "transfers.json",
        "workloads.json",
        "baseline.xml",
        "candidate.xml",
        "comparison.md",
        "evidence/draft.json",
        "search/selection.json",
    } <= saved["files"].keys()
    with pytest.raises(FileExistsError):
        walkthrough(output)
