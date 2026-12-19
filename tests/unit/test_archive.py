import sqlite3
from pathlib import Path

import pytest

from examples.draft_review import run
from quality_engine.archive import Archive


def test_reconciled_deletion(tmp_path: Path) -> None:
    stale = run("a", "first")
    fixed = run("b", "active")
    store = Archive(tmp_path / "data.sqlite3", stale.scope.partition_key)
    digest = store.put(stale, offset=1)
    assert store.put(stale, offset=1) == digest
    with pytest.raises(ValueError):
        store.put(fixed, offset=3)
    with pytest.raises(ValueError):
        store.put(run("a", "active"), offset=1)
    other = Archive(store.database, ("other", "support_eu", "ci"))
    with pytest.raises(LookupError):
        other.get(digest)
    with pytest.raises(ValueError):
        other.put(stale, offset=1)
    assert store.get(digest) == stale
    second = store.put(fixed, offset=2)
    assert store.rollup(through=2) == {"fail": 1, "pass": 1, "inconclusive": 0, "erased": 0}
    store.erase(digest)
    with pytest.raises(LookupError):
        store.get(digest)
    with pytest.raises(ValueError):
        store.put(stale, offset=1)
    assert store.rollup(through=2) == {"fail": 0, "pass": 1, "inconclusive": 0, "erased": 1}
    with pytest.raises(ValueError):
        store.rollup(through=3)
    db = sqlite3.connect(store.database)
    try:
        with db:
            db.execute("UPDATE evidence SET body=? WHERE seq=2", (stale.model_dump_json(),))
    finally:
        db.close()
    with pytest.raises(ValueError, match="integrity"):
        store.get(second)
