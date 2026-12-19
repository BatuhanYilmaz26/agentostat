import os
import sqlite3
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from temporalio.client import Client
from temporalio.worker import Replayer

from examples.quality_jobs import Job, LocalActivities, QualityWorkflow, schedule, worker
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
    client = await Client.connect("127.0.0.1:7233")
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
