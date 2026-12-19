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
    assert sink.summary() == dict(after=101, pending=101, reviewed=0, erased=0)
