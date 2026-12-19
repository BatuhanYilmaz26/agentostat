from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi import Request

from examples.durable_sandbox import Intent, Sandbox, transaction
from examples.plain_python_replay import example
from quality_engine.service import Principal, create_replay_app


async def test_authentication_and_scope() -> None:
    async def auth(request: Request) -> Principal | None:
        if request.headers.get("authorization") != "Bearer test":
            return None
        return Principal(("demo", "local", "test"), "local", frozenset({"replay"}))

    app = create_replay_app(region="local", authenticate=auth)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        path = "/v1/replay"
        case = example()
        assert (
            await client.post(path, json=case, headers={"X-Tenant-ID": "demo"})
        ).status_code == 401
        client.headers.update({"Authorization": "Bearer test"})
        result = await client.post(path, json=case)
        assert result.status_code == 200 and result.json()["passed"] == 1
        assert result.headers["cache-control"] == "no-store"
        assert (await client.post(path, json={"secret": "canary"})).status_code == 422
        assert (await client.post(path, json={"x": "x" * 65536})).status_code == 413
        case["scope"]["tenant_id"] = "other"
        assert (await client.post(path, json=case)).status_code == 403


def test_recovery_and_concurrent_delivery(tmp_path: Path) -> None:
    sandbox = Sandbox(tmp_path)
    intent = Intent("demo", "reserve", "owner", 1500, "USD", "v1")
    sandbox.approve(intent, reviewer="reviewer", digest=intent.digest, expires=10)
    with pytest.raises(ValueError):
        sandbox.dispatch(intent, now=10, current_revision="v1", authorized=True)
    with pytest.raises(ValueError):
        sandbox.dispatch(
            replace(intent, amount_minor=15000), now=1, current_revision="v1", authorized=True
        )
    with pytest.raises(ValueError):
        sandbox.dispatch(intent, now=1, current_revision="v1", authorized=False)
    with pytest.raises(InterruptedError):
        sandbox.dispatch(
            intent, now=1, current_revision="v1", authorized=True, crash_after_commit=True
        )
    restored = Sandbox(tmp_path)
    with pytest.raises(ValueError, match="Reconciliation"):
        restored.dispatch(intent, now=2, current_revision="v1", authorized=True)
    with pytest.raises(ValueError, match="Stale"):
        restored.reconcile(intent, fence=9)
    receipt = restored.reconcile(intent, fence=1)
    assert restored.dispatch(intent, now=3, current_revision="v1", authorized=True) == receipt
    second = replace(intent, operation="other")
    restored.approve(second, reviewer="reviewer", digest=second.digest, expires=10)

    def attempt(_: int) -> str:
        try:
            return restored.dispatch(second, now=3, current_revision="v1", authorized=True)
        except ValueError as exc:
            assert "Reconciliation" in str(exc)
            return ""

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = set(pool.map(attempt, range(12)))
    assert len(results - {""}) == 1
    with transaction(restored.effects) as db:
        assert db.execute("SELECT COUNT(*),SUM(amount) FROM effects").fetchone() == (2, 3000)
