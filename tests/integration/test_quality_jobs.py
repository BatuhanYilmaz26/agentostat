import os
import sqlite3
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from temporalio.client import Client
from temporalio.worker import Replayer

from examples.quality_jobs import Job, LocalActivities, QualityWorkflow, schedule, worker
from examples.stack_check import address
from quality_engine.replay import load_replay_suite, run_replay_suite


def store(tmp_path: Path) -> str:
    src = Path("docs/contracts/candidate.jsonl")
    digest = run_replay_suite(load_replay_suite(src)).suite_digest[7:]
    (tmp_path / (digest + ".jsonl")).write_bytes(src.read_bytes())
    return digest


def test_duplicate_jobs_and_budgets(tmp_path: Path) -> None:
    digest = store(tmp_path)
    actions = LocalActivities(tmp_path, ("legacy", "build", "fixture"))
    for job in [Job("review", digest), Job("candidate", digest, digest), Job("synthesis", digest)]:
        assert actions.execute(job) == actions.execute(job)
        assert schedule(job, "local", "job", 5).spec.intervals
    db = sqlite3.connect(tmp_path / "quality.sqlite3")
    try:
        assert db.execute("SELECT COUNT(*) FROM reports").fetchone() == (3,)
    finally:
        db.close()
    with pytest.raises(ValueError):
        actions.execute(Job("synthesis", digest, budget=2))
    with pytest.raises(ValueError):
        LocalActivities(tmp_path, ("wrong", "build", "fixture")).execute(Job("review", digest))
    p = tmp_path / (digest + ".jsonl")
    p.write_text(p.read_text().replace("corrected", "changed"))
    with pytest.raises(ValueError, match="Changed"):
        actions.execute(Job("review", digest))


@pytest.mark.skipif(os.getenv("AGENTOSTAT_LOCAL_STACK") != "1", reason="Requires Temporal")
async def test_history_replay(tmp_path: Path) -> None:
    client = await Client.connect(address(7233))
    queue = "proof-" + uuid4().hex
    actions = LocalActivities(tmp_path, ("legacy", "build", "fixture"))
    job = Job("review", store(tmp_path))
    async with worker(client, queue, actions):
        handle = await client.start_workflow(
            QualityWorkflow.run,
            job,
            id=queue,
            task_queue=queue,
            execution_timeout=timedelta(seconds=30),
        )
        result = await handle.result()
        history = await handle.fetch_history()
    assert result == actions.execute(job)
    assert "corrected" not in history.to_json()
    await Replayer(workflows=[QualityWorkflow]).replay_workflow(history)


def test_expiry_and_limits(tmp_path: Path) -> None:
    import time
    from dataclasses import replace

    from examples.quality_jobs import bounded_schedule

    job = Job("review", store(tmp_path), expires=int(time.time()) + 600)
    config = bounded_schedule(job, "q", "w", 5, 2)
    assert config.state.paused and config.state.remaining_actions == 2
    assert config.spec.end_at and config.policy.pause_on_failure
    with pytest.raises(ValueError):
        bounded_schedule(job, "q", "w", 5, 101)
    with pytest.raises(ValueError):
        LocalActivities(tmp_path, ("legacy", "build", "fixture")).execute(replace(job, expires=1))
    assert not (tmp_path / "quality.sqlite3").exists()


@pytest.mark.skipif(os.getenv("AGENTOSTAT_LOCAL_STACK") != "1", reason="Requires Temporal")
async def test_schedule_lifecycle(tmp_path: Path) -> None:
    import asyncio
    import time

    from temporalio.client import (
        ScheduleActionExecutionStartWorkflow,
        WorkflowExecutionStatus,
        WorkflowFailureError,
    )

    from examples.quality_jobs import bounded_schedule, stop_schedule

    client = await Client.connect(address(7233))
    digest = store(tmp_path)
    actions = LocalActivities(tmp_path, ("legacy", "build", "fixture"))
    for job in (
        Job("review", digest, expires=int(time.time()) + 600),
        Job("candidate", digest, digest, expires=int(time.time()) + 600),
        Job("synthesis", digest, expires=int(time.time()) + 600),
    ):
        queue = "schedule-" + uuid4().hex
        handle = await client.create_schedule(queue, bounded_schedule(job, queue, queue, 60, 2))
        try:
            assert (await handle.describe()).schedule.state.paused
            await handle.unpause()
            await handle.pause()
            async with worker(client, queue, actions), asyncio.timeout(35):
                await handle.trigger()
                for _ in range(90):
                    description = await handle.describe()
                    if description.info.recent_actions:
                        break
                    await asyncio.sleep(0.2)
                action = description.info.recent_actions[-1].action
                assert isinstance(action, ScheduleActionExecutionStartWorkflow)
                run = client.get_workflow_handle(
                    action.workflow_id, run_id=action.first_execution_run_id
                )
                assert await run.result() == actions.execute(job)
                await Replayer(workflows=[QualityWorkflow]).replay_workflow(
                    await run.fetch_history()
                )
            if job.mode == "review":
                # Request cancellation before a replacement worker starts.
                await handle.trigger()
                for _ in range(90):
                    info = (await handle.describe()).info
                    if info.running_actions and info.num_actions >= 2:
                        break
                    await asyncio.sleep(0.2)
                active = info.running_actions[-1]
                assert isinstance(active, ScheduleActionExecutionStartWorkflow)
                target = client.get_workflow_handle(
                    active.workflow_id, run_id=active.first_execution_run_id
                )
                await stop_schedule(client, handle)
                async with worker(client, queue, actions), asyncio.timeout(35):
                    with pytest.raises(WorkflowFailureError):
                        await target.result()
                    assert (await target.describe()).status == WorkflowExecutionStatus.CANCELED
        finally:
            await handle.delete()


@pytest.mark.skipif(os.getenv("AGENTOSTAT_LOCAL_STACK") != "1", reason="Requires Temporal")
async def test_job_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json
    import sys
    import time

    from examples.job_control import main, tls_config

    name = "test-" + uuid4().hex
    monkeypatch.setenv("AGENTOSTAT_PARTITION", "legacy/build/fixture")
    monkeypatch.setenv("AGENTOSTAT_JOB_DIR", str(tmp_path))
    monkeypatch.setenv("TEMPORAL_ENDPOINT", address(7233))
    monkeypatch.setenv("TEMPORAL_NAMESPACE", "default")
    monkeypatch.delenv("TEMPORAL_CERT_FILE", raising=False)
    with pytest.raises(KeyError):
        tls_config("temporal.example:7233")
    client = await Client.connect(address(7233))
    path = tmp_path / "job.json"
    path.write_text(
        json.dumps(dict(mode="review", source=store(tmp_path), expires=int(time.time()) + 600))
    )
    monkeypatch.setattr(sys, "argv", ["control", "stage", name, "--job", str(path)])
    await main()
    try:
        staged = json.loads(capsys.readouterr().out)
        assert staged["paused"]
        for command in ["resume", "status", "stop"]:
            approve = ["--approve", staged["approval_digest"]] if command == "resume" else []
            monkeypatch.setattr(sys, "argv", ["control", command, name, *approve])
            await main()
            assert json.loads(capsys.readouterr().out)["paused"] == (command == "stop")
    finally:
        await client.get_schedule_handle("agentostat-" + name).delete()


async def test_prior_worker_history() -> None:
    import asyncio
    import base64
    import json

    from temporalio.client import WorkflowHistory

    data = json.loads(await asyncio.to_thread(Path("tests/fixtures/quality-v1.json").read_bytes))
    init = data["events"][0]["workflowExecutionStartedEventAttributes"]
    old = json.loads(base64.b64decode(init["input"]["payloads"][0]["data"]))
    assert "expires" not in old and old["mode"] == "review"
    history = WorkflowHistory.from_json("synthetic-proof", data)
    result = await Replayer(workflows=[QualityWorkflow]).replay_workflow(history)
    assert result.replay_failure is None


def test_expiry_during_compute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    import examples.quality_jobs as jobs

    times = iter([10, 12])
    monkeypatch.setattr(jobs, "time", SimpleNamespace(time=lambda: next(times)))
    job = Job("review", store(tmp_path), expires=11)
    actions = LocalActivities(tmp_path, ("legacy", "build", "fixture"))
    with pytest.raises(ValueError, match="Expired"):
        actions.execute(job)
    from contextlib import closing

    with closing(sqlite3.connect(tmp_path / "quality.sqlite3")) as db:
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='reports'").fetchall()


@pytest.mark.skipif(os.getenv("AGENTOSTAT_LOCAL_STACK") != "1", reason="Requires Temporal")
async def test_in_flight_cancellation(tmp_path: Path) -> None:
    import asyncio
    import threading

    from temporalio.client import WorkflowExecutionStatus, WorkflowFailureError

    started = threading.Event()
    saw_cancel = threading.Event()

    class Delayed(LocalActivities):
        def execute(self, job: Job, cancelled: threading.Event | None = None) -> str:
            assert cancelled
            started.set()
            if cancelled.wait(18):
                saw_cancel.set()
            return super().execute(job, cancelled)

    client = await Client.connect(address(7233))
    queue = "cancel-" + uuid4().hex
    job = Job("review", store(tmp_path))
    actions = Delayed(tmp_path, ("legacy", "build", "fixture"))
    async with worker(client, queue, actions), asyncio.timeout(35):
        handle = await client.start_workflow(
            QualityWorkflow.run,
            job,
            id=queue,
            task_queue=queue,
            execution_timeout=timedelta(seconds=30),
        )
        assert await asyncio.to_thread(started.wait, 10)
        await handle.cancel()
        with pytest.raises(WorkflowFailureError):
            await handle.result()
        assert await asyncio.to_thread(saw_cancel.wait, 12)
        assert (await handle.describe()).status == WorkflowExecutionStatus.CANCELED
    from contextlib import closing

    with closing(sqlite3.connect(tmp_path / "quality.sqlite3")) as db:
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='reports'").fetchall()


def test_operator_permit_persistence(tmp_path: Path) -> None:
    import time
    from dataclasses import replace

    from examples.quality_jobs import SchedulePermit

    partition = ("legacy", "build", "fixture")
    permit = SchedulePermit(tmp_path, partition, address(7233), "default", "queue")
    job = Job("review", store(tmp_path), expires=int(time.time()) + 600)
    digest = permit.stage(job, 2, 1)
    assert permit.stage(job, 2, 1) == digest
    with pytest.raises(ValueError):
        permit.admit(job, "first")
    with pytest.raises(ValueError):
        permit.approve("wrong")
    permit.approve(digest)
    with pytest.raises(ValueError):
        permit.admit(replace(job, budget=2), "first")
    with pytest.raises(ValueError):
        replace(permit, queue="other").admit(job, "first")
    permit.admit(job, "first")
    restored = replace(permit)
    restored.admit(job, "first")
    with pytest.raises(ValueError, match="limit"):
        restored.admit(job, "other")
    assert permit.status() == (digest, "active", 0, 0)
    permit.revoke()
    with pytest.raises(ValueError, match="active"):
        restored.admit(job, "first")
    with pytest.raises(ValueError):
        restored.approve(digest)


@pytest.mark.skipif(os.getenv("AGENTOSTAT_LOCAL_STACK") != "1", reason="Requires Temporal")
async def test_worker_admission(tmp_path: Path) -> None:
    import time

    from temporalio.client import WorkflowFailureError

    from examples.quality_jobs import SchedulePermit

    queue = "permit-" + uuid4().hex
    client = await Client.connect(address(7233))
    grant = SchedulePermit(
        tmp_path, ("legacy", "build", "fixture"), address(7233), client.namespace, queue
    )
    job = Job("review", store(tmp_path), expires=int(time.time()) + 600)
    digest = grant.stage(job, 2, 1)
    grant.approve(digest)
    actions = LocalActivities(tmp_path, grant.partition, permit=grant)
    async with worker(client, queue, actions):

        async def submit() -> str:
            return await client.execute_workflow(
                QualityWorkflow.run,
                job,
                id=uuid4().hex,
                task_queue=queue,
                execution_timeout=timedelta(seconds=30),
            )

        assert len(await submit()) == 64
        assert grant.status() == (digest, "active", 0, 1)
        with pytest.raises(WorkflowFailureError):
            await submit()
