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


def test_migration_deadlines_and_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import closing
    from types import SimpleNamespace

    import quality_engine.archive as module

    now = 10
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: now))
    stale = run("a", "first")
    store = Archive(tmp_path / "data.sqlite3", stale.scope.partition_key)
    with closing(sqlite3.connect(store.database)) as db, db:
        db.execute(
            "CREATE TABLE evidence(scope TEXT,run TEXT,seq INTEGER,digest TEXT,body TEXT,"
            "PRIMARY KEY(scope,run),UNIQUE(scope,seq),UNIQUE(scope,digest))"
        )
        from quality_engine.replay.loader import canonical_digest

        key = canonical_digest(stale.model_dump(mode="json"))
        db.execute(
            "INSERT INTO evidence VALUES(?,?,?,?,?)",
            (store.scope, "a", 1, key, stale.model_dump_json()),
        )
    assert store.get(key) == stale
    first = run("b", "first")
    for invalid in [True, -1, 0, 10, 2**63]:
        with pytest.raises(ValueError):
            store.put(first, offset=2, expires_at=invalid)
    digest = store.put(first, offset=2, expires_at=11)
    assert store.put(first, offset=2, expires_at=11) == digest
    with pytest.raises(ValueError):
        store.put(first, offset=2)
    store.put(run("c", "active"), offset=3, expires_at=11)
    assert store.purge_expired() == 0
    now = 11
    with pytest.raises(LookupError):
        store.get(digest)
    assert store.rollup(through=3) == {"pass": 0, "fail": 1, "inconclusive": 0, "erased": 2}
    other = Archive(store.database, ("other", "support_eu", "ci"))
    assert other.purge_expired() == 0
    with pytest.raises(ValueError):
        store.purge_expired(limit=0)
    assert store.purge_expired(limit=1) == 1
    assert store.purge_expired() == 1
    assert store.purge_expired() == 0
    assert store.get(key) == stale
    with pytest.raises(ValueError):
        store.put(first, offset=2, expires_at=12)
    with closing(sqlite3.connect(store.database)) as db:
        assert db.execute("SELECT COUNT(body) FROM evidence").fetchone() == (1,)


def test_reference_requires_scope_digest_and_deployment(tmp_path: Path) -> None:
    first = run("a", "first")
    first = first.model_copy(
        update={"revisions": first.revisions.model_copy(update={"policy": "unknown"})}
    )
    store = Archive(tmp_path / "data.sqlite3", first.scope.partition_key)
    with pytest.raises(ValueError, match="deployment"):
        store.reference(store.put(first, offset=1))
    fixed = run("b", "active")
    rev = fixed.revisions.model_copy(
        update={"policy": "v2", "model_deployment": "m", "schema_version": "v1"}
    )
    partial = fixed.model_copy(update={"revisions": rev})
    with pytest.raises(ValueError, match="deployment"):
        store.reference(store.put(partial, offset=2))
    case = run("c", "active")
    full = case.model_copy(
        update={
            "revisions": rev,
            "events": [e.model_copy(update={"revisions": rev}) for e in case.events],
        }
    )
    ref = store.reference(store.put(full, offset=3))
    assert store.resolve(ref, expected=rev) == full
    other = Archive(store.database, ("other", "support_eu", "ci"))
    with pytest.raises(LookupError):
        other.resolve(ref, expected=rev)
    for field, value in [
        ("uri", "trace://a"),
        ("ref_id", "b"),
        ("content_class", "restricted"),
        ("sha256", "sha256:" + "0" * 64),
    ]:
        with pytest.raises(LookupError):
            store.resolve(ref.model_copy(update={field: value}), expected=rev)
    with pytest.raises(LookupError):
        store.resolve(ref, expected=rev.model_copy(update={"adapter": "first"}))
    store.erase(ref.sha256)
    with pytest.raises(LookupError):
        store.resolve(ref, expected=rev)
