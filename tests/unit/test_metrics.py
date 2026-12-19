import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi import Request
from test_identity import Issuer

from examples.plain_python_replay import example
from quality_engine.identity import app
from quality_engine.metrics import observe
from quality_engine.service import Principal, create_replay_app


async def test_scrape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    issuer = Issuer(tmp_path / "policy")
    monkeypatch.setenv("AGENTOSTAT_REGION", "local")
    monkeypatch.setenv("AGENTOSTAT_POLICY_FILE", str(issuer.path))
    monkeypatch.delenv("AGENTOSTAT_METRICS_TOKEN_FILE", raising=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app()), base_url="http://test"
    ) as c:
        assert (await c.get("/metrics")).status_code == 404
    path = tmp_path / "metrics"
    path.write_text("a" * 40)
    monkeypatch.setenv("AGENTOSTAT_METRICS_TOKEN_FILE", str(path))
    admin = {"authorization": "Bearer " + "a" * 40}
    auth = {"authorization": issuer.sign()}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app()), base_url="http://test"
    ) as c:
        assert (await c.get("/metrics", headers=auth)).status_code == 401
        assert (await c.get("/metrics", headers=list(admin.items()) * 2)).status_code == 401
        assert (await c.post("/v1/replay", headers=admin, json=example())).status_code == 401
        assert (await c.post("/v1/private-canary")).status_code == 404
        assert (await c.post("/v1/replay", headers=auth, json=example())).status_code == 200
        data = example()
        data["events"][1]["payload"]["action"] = "block"
        assert (await c.post("/v1/replay", headers=auth, json=data)).status_code == 200
        response = await c.get("/metrics", headers=admin)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        body = response.text
        assert "private-canary" not in body and "demo" not in body and "operator" not in body
        for key, value in (("denied", 1), ("invalid", 1), ("success", 2)):
            assert f'agentostat_http_requests_total{{result="{key}"}} {value}\n' in body
        assert 'agentostat_replay_checks_total{verdict="pass"} 1\n' in body
        assert 'agentostat_replay_checks_total{verdict="fail"} 1\n' in body
        assert 'agentostat_http_duration_seconds_bucket{le="+Inf"} 4\n' in body
        path.write_text("b" * 40)
        assert (await c.get("/metrics", headers=admin)).status_code == 401
        assert (
            await c.get("/metrics", headers={"authorization": "Bearer " + "b" * 40})
        ).status_code == 200
        path.unlink()
        assert (await c.get("/metrics", headers=admin)).status_code == 401


async def test_cancelled_and_saturated(tmp_path: Path) -> None:
    async def resolve(request: Request) -> Principal:
        return Principal(("demo", "local", "test"), "local", frozenset({"replay"}))

    server = create_replay_app(region="local", authenticate=resolve, concurrency=1)
    credential = tmp_path / "token"
    credential.write_text("a" * 36)
    observe(server, credential)
    started = asyncio.Event()
    blocker = asyncio.Event()

    async def body() -> AsyncIterator[bytes]:
        started.set()
        await blocker.wait()
        yield json.dumps(example()).encode()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server),
        base_url="http://test",
        headers={"Authorization": "Bearer " + "a" * 36, "Content-Type": "application/json"},
    ) as c:
        slow = asyncio.create_task(c.post("/v1/replay", content=body()))
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            assert (await c.post("/v1/replay", json=example())).status_code == 429
            assert "agentostat_http_in_flight 1" in (await c.get("/metrics")).text
        finally:
            slow.cancel()
            with pytest.raises(asyncio.CancelledError):
                await slow
        output = (await c.get("/metrics")).text
        assert 'result="cancelled"} 1' in output and 'result="limited"} 1' in output
        assert "agentostat_http_in_flight 0" in output


def test_dashboard_matches_exporter() -> None:
    import re

    from quality_engine.metrics import Totals

    panels = json.loads(Path("configs/agentostat-dashboard.json").read_text(encoding="utf-8"))[
        "panels"
    ]
    emitted = {
        line.split("{")[0].split()[0]
        for line in Totals().render().splitlines()
        if not line.startswith("#")
    }
    assert len(panels) == 6
    for panel in panels:
        query = panel["targets"][0]["expr"]
        assert set(re.findall(r"agentostat_[a-z_]+", query)) <= emitted
        assert all(field not in query for field in ("tenant", "subject", "project", "run_id"))
