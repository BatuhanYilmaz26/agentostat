import json
from dataclasses import replace
from pathlib import Path

import pytest

from examples.optimizer_benchmark import benchmark, fixture, select
from quality_engine.replay import canonical_digest


def test_gepa_comparison(tmp_path: Path) -> None:
    output = tmp_path / "trial"
    records = fixture()
    report = benchmark(output, records)
    choice = json.loads((output / "selection.json").read_text())
    assert choice["development_pairs"] == dict(manual=0, simple=8, gepa=8)
    assert choice["selected"] == "simple"
    assert report["selection_digest"] == canonical_digest(choice)
    assert report["scores"] == dict(manual=1, simple=3, gepa=3)
    assert report["state"] == "draft"
    with pytest.raises(FileExistsError):
        benchmark(output, records)
    with pytest.raises(ValueError):
        benchmark(tmp_path / "repeat", records + records)
    records[-1] = replace(records[-1], gold="abstain")
    assert benchmark(tmp_path / "rejected", records)["state"] == "blocked"
    with pytest.raises(ValueError):
        select("unapproved", "1:1")
