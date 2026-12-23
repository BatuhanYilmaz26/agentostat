import json
from pathlib import Path

import httpx
import pytest

from quality_engine.projection import Projection
from quality_engine.replay import canonical_digest

SCOPE = canonical_digest(["local", "demo", "local", "test"])
ITEM = canonical_digest("item")


def page(after: int, head: int, *actions: tuple[int, str]) -> bytes:
    changes = [
        dict(position=i, action=op, item=ITEM, created="2026-01-01T00:00:00Z") for i, op in actions
    ]
    obj = dict(boundary=SCOPE, after=after, head=head, changes=changes)
    return json.dumps(dict(obj, digest=canonical_digest(obj))).encode()


def test_projection(tmp_path: Path) -> None:
    sink = Projection(tmp_path / "report.db", SCOPE)
    start = page(0, 4, (1, "submit"), (4, "review"))
    assert sink.apply(start) == 4
    before = sink.summary()
    for raw in (
        page(5, 6, (6, "erase")),
        page(4, 7, (5, "review"), (7, "review")),
        page(4, 6, (5, "erase")),
        page(0, 4, (1, "submit"), (4, "erase")),
        page(1, 1),
        start.replace(b"submit", b"review"),
    ):
        with pytest.raises(ValueError):
            sink.apply(raw)
        assert before == sink.summary()

    def feed(req: httpx.Request) -> httpx.Response:
        assert json.loads(req.content) == {"after": 4}
        assert req.headers["authorization"] == "Bearer synthetic"
        return httpx.Response(200, content=page(4, 9, (9, "erase")))

    with httpx.Client(
        base_url="https://example.invalid", transport=httpx.MockTransport(feed)
    ) as client:
        assert sink.pull(client, "synthetic") == dict(after=9, pending=0, reviewed=0, erased=1)
    with pytest.raises(ValueError):
        sink.apply(page(9, 10, (10, "review")))
    assert sink.apply(page(9, 9)) == 9


def test_paginated_delivery(tmp_path: Path) -> None:
    sink = Projection(tmp_path / "report.db", SCOPE)
    for start, length in [(0, 100), (100, 1)]:
        events = [
            dict(position=i, item=canonical_digest(i), action="submit", created="test")
            for i in range(start + 1, start + length + 1)
        ]
        data = dict(after=start, boundary=SCOPE, head=101, changes=events)
        payload = json.dumps(dict(data, digest=canonical_digest(data))).encode()
        assert sink.apply(payload) == start + length
        if start == 0:
            from quality_engine.notifications import Notifications

            with pytest.raises(ValueError, match="stale"):
                sink.apply(page(100, 100))
            with pytest.raises(ValueError, match="entire"):
                Notifications(sink).claim()
    assert sink.summary() == dict(after=101, pending=101, reviewed=0, erased=0)


def test_private_notifications(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    from types import SimpleNamespace

    import quality_engine.notifications as module
    import quality_engine.projection as feeds
    from quality_engine.notifications import Notifications
    from quality_engine.service import Principal

    now = 10
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(feeds, "time", clock)
    feed = Projection(tmp_path / "events.sqlite3", SCOPE)
    queue = Notifications(feed)
    with pytest.raises(ValueError):
        queue.claim()
    start = page(0, 1, (1, "submit"))
    feed.apply(start)
    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = list(pool.map(lambda _: queue.claim(), range(4)))
    (first,) = [n for n in claims if n is not None]
    msg = first.message()
    assert msg == {
        "event": "review_requested",
        "path": "/reviews#" + first.key,
        "idempotency_key": first.key,
    }
    assert all(v not in json.dumps(msg) for v in (ITEM, SCOPE, first.lease))
    reviewer = Principal(
        ("demo", "local", "test"), "local", frozenset({"review"}), subject="human", token_expiry=200
    )
    assert queue.resolve(reviewer, first.key) == ITEM
    for invalid in [
        replace(reviewer, region="other"),
        replace(reviewer, token_expiry=10),
        replace(reviewer, capabilities=frozenset({"read"})),
        replace(reviewer, partition=("other", "local", "test")),
    ]:
        with pytest.raises(PermissionError):
            queue.resolve(invalid, first.key)
    now = 40
    second = Notifications(feed).claim()
    assert second and second.message() == msg and second.lease != first.lease
    with pytest.raises(ValueError):
        queue.acknowledge(first)
    queue.acknowledge(second)
    queue.acknowledge(second)
    feed.apply(start)
    assert queue.claim() is None
    now = 70
    with pytest.raises(ValueError):
        queue.resolve(reviewer, first.key)
    feed.apply(page(1, 3, (2, "review"), (3, "review")))
    with pytest.raises(LookupError):
        queue.resolve(reviewer, first.key)
    assert queue.claim() is None


def test_notification_exhaustion_and_erasure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    import quality_engine.notifications as module
    import quality_engine.projection as feeds
    from quality_engine.notifications import Notifications
    from quality_engine.service import Principal

    now = 0
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(feeds, "time", clock)
    feed = Projection(tmp_path / "events.sqlite3", SCOPE)
    queue = Notifications(feed)
    feed.apply(page(0, 1, (1, "submit")))
    for _ in range(3):
        notice = queue.claim()
        assert notice
        now += 30
        feed.apply(page(1, 1))
    assert notice is not None
    assert queue.claim() is None and queue.exhausted() == 1
    feed.apply(page(1, 2, (2, "erase")))
    assert queue.claim() is None and queue.exhausted() == 0
    reviewer = Principal(
        ("demo", "local", "test"), "local", frozenset({"review"}), subject="human", token_expiry=200
    )
    with pytest.raises(LookupError):
        queue.resolve(reviewer, notice.key)


async def test_batch_restore_refuses_untrusted_inputs_before_connecting() -> None:
    from quality_engine.recovery import RecoveryTarget, Snapshot, recover_many
    from quality_engine.review_server import boundary
    from quality_engine.service import Principal

    def target(tenant: str, position: int) -> RecoveryTarget:
        p = Principal((tenant, "example", "test"), "local", frozenset())
        journal = Snapshot(boundary(p), ((position, "item", "submit", "fingerprint", None),))
        return RecoveryTarget(p, journal, journal.digest)

    a = target("alpha", 1)
    b = target("beta", 1)
    for targets, message in [
        ([], "batch size"),
        ([a] * 65, "batch size"),
        ([a, a], "Untrusted"),
        ([a, b], "Conflicting"),
        ([RecoveryTarget(b.principal, a.snapshot, a.checkpoint)], "Untrusted"),
    ]:
        with pytest.raises(ValueError, match=message):
            await recover_many(None, targets, database="quarantine", apply=True)
