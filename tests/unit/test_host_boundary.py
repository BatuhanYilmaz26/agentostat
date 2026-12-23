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
    sandbox = Sandbox(tmp_path, partition=("demo", "billing", "test"))
    intent = Intent("demo", "reserve", "owner", 1500, "USD", "v1", "billing", "test")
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
    restored = Sandbox(tmp_path, partition=("demo", "billing", "test"))
    with pytest.raises(ValueError, match="Reconciliation"):
        restored.dispatch(intent, now=2, current_revision="v1", authorized=True)
    with pytest.raises(ValueError, match="Stale"):
        restored.reconcile(intent, fence=9)
    with pytest.raises(ValueError, match="committed"):
        restored.requeue_absent(intent, fence=1)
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


def test_partition_revocation_and_interrupted_dispatch(tmp_path: Path) -> None:
    first = Intent("demo", "reserve", "owner", 1500, "USD", "v1", "billing", "test")
    other = replace(first, environment="qa")
    a = Sandbox(tmp_path, partition=first.partition)
    b = Sandbox(tmp_path, partition=other.partition)
    for store, intent in [(a, first), (b, other)]:
        store.approve(intent, reviewer="human", digest=intent.digest, expires=20)
    assert other.key != first.key
    with pytest.raises(PermissionError):
        b.dispatch(first, now=1, current_revision="v1", authorized=True)
    with pytest.raises(PermissionError):
        a.revoke(other)
    a.revoke(first)
    a.revoke(first)
    with pytest.raises(ValueError):
        a.approve(first, reviewer="human", digest=first.digest, expires=20)
    with pytest.raises(ValueError):
        a.dispatch(first, now=1, current_revision="v1", authorized=True)
    with pytest.raises(InterruptedError):
        b.dispatch(other, now=1, current_revision="v1", authorized=True, crash_before_commit=True)
    b = Sandbox(tmp_path, partition=other.partition)
    with pytest.raises(ValueError):
        b.requeue_absent(other, fence=42)
    b.requeue_absent(other, fence=1)
    with pytest.raises(ValueError):
        b.dispatch(other, now=1, current_revision="v2", authorized=True)
    with pytest.raises(InterruptedError):
        b.dispatch(other, now=2, current_revision="v1", authorized=True, crash_after_commit=True)
    with pytest.raises(ValueError, match="Stale"):
        b.reconcile(other, fence=1)
    with transaction(b.effects) as db:
        assert db.execute("SELECT COUNT(*) FROM effects").fetchone() == (1,)
        db.execute("UPDATE effects SET amount=9999")
    with pytest.raises(ValueError, match="Unknown"):
        b.reconcile(other, fence=2)


def test_refuse_unscoped_legacy_store(tmp_path: Path) -> None:
    with transaction(tmp_path / "intents.sqlite3") as db:
        db.execute("CREATE TABLE outbox(id TEXT)")
    with pytest.raises(ValueError, match="legacy"):
        Sandbox(tmp_path, partition=("demo", "billing", "test"))


def test_mismatched_store_pair(tmp_path: Path) -> None:
    scope = ("demo", "billing", "test")
    sandbox = Sandbox(tmp_path, partition=scope)
    with transaction(sandbox.effects) as db:
        db.execute("UPDATE pairing SET id='other'")
    with pytest.raises(ValueError, match="Unpaired"):
        Sandbox(tmp_path, partition=scope)


def _exit_at_receipt(root: Path, intent: Intent) -> None:
    import os

    class Interrupted(Sandbox):
        def reconcile(self, intent: Intent, *, fence: int) -> str:
            os._exit(73)

    Interrupted(root, partition=intent.partition).dispatch(
        intent, now=1, current_revision="v1", authorized=True
    )


def test_process_exit_after_effect(tmp_path: Path) -> None:
    import multiprocessing

    intent = Intent("demo", "reserve", "owner", 1500, "USD", "v1", "billing", "test")
    host = Sandbox(tmp_path, partition=intent.partition)
    host.approve(intent, reviewer="reviewer", digest=intent.digest, expires=20)
    child = multiprocessing.get_context("spawn").Process(
        target=_exit_at_receipt, args=(tmp_path, intent)
    )
    child.start()
    try:
        child.join(timeout=20)
        assert child.exitcode == 73
    finally:
        if child.is_alive():
            child.terminate()
            child.join()
        child.close()
    restored = Sandbox(tmp_path, partition=intent.partition)
    with pytest.raises(ValueError, match="Reconciliation"):
        restored.revoke(intent)
    with ThreadPoolExecutor(max_workers=4) as pool:
        receipts = set(pool.map(lambda _: restored.reconcile(intent, fence=1), range(8)))
    assert receipts == {restored.dispatch(intent, now=2, current_revision="v1", authorized=True)}
    with transaction(restored.effects) as db:
        assert db.execute("SELECT count(*),sum(amount) FROM effects").fetchone() == (1, 1500)


@pytest.mark.parametrize(
    "fresh", [(2, "v2", True), (2, "v1", False), (10, "v1", True), (0, "v1", True)]
)
def test_revocation_before_sink_commit(tmp_path: Path, fresh: tuple[int, str, bool]) -> None:
    intent = Intent("demo", "reserve", "owner", 1500, "USD", "v1", "billing", "test")
    host = Sandbox(tmp_path, partition=intent.partition)
    host.approve(intent, reviewer="human", digest=intent.digest, expires=10)
    with pytest.raises(ValueError, match="changed"):
        host.dispatch(
            intent, now=1, current_revision="v1", authorized=True, recheck=lambda _: fresh
        )
    host.revoke(intent)
    with pytest.raises(ValueError, match="Denied"):
        host.dispatch(intent, now=2, current_revision="v1", authorized=True)
    with transaction(host.effects) as db:
        assert db.execute("SELECT count(*) FROM effects").fetchone() == (0,)
