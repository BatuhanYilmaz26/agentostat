import hashlib
import json
from pathlib import Path

import pytest

from examples.acceptance import walkthrough


def test_acceptance(tmp_path: Path) -> None:
    output = tmp_path / "proof"
    summary = walkthrough(output)
    assert summary["scope"] == "offline"
    assert summary["optimizer"]["state"] == "draft"
    assert summary["candidate_exit"] == 0 and summary["baseline_exit"] == 1
    assert summary["calibration"]["validation"]["scored"] == 2
    assert summary["ledger"]["missing_approval"] == "grant"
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
