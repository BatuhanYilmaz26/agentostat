"""Optional Temporal quality jobs. Workflow history contains only small references."""

import asyncio
import hashlib
import re
import sqlite3
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Literal

from temporalio import activity, workflow
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleIntervalSpec,
    ScheduleSpec,
)
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError
from temporalio.worker import Worker

with workflow.unsafe.imports_passed_through():
    from quality_engine.evaluation import Goal
    from quality_engine.replay import compare_reports, load_replay_suite, run_replay_suite
    from quality_engine.replay.loader import canonical_digest
    from quality_engine.review import review
    from quality_engine.schemas.replay import ReplayEnvelope


@dataclass(frozen=True)
class Job:
    mode: Literal["review", "candidate", "synthesis"]
    source: str
    candidate: str = ""
    seed: int = 0
    floor: float = 1.0
    budget: int = 128
    balance: int = 5000
    amount: int = 2000
    revision: int = 1


@workflow.defn(name="agentostat.quality.v1")
class QualityWorkflow:
    @workflow.run
    async def run(self, job: Job) -> str:
        return await workflow.execute_activity_method(
            LocalActivities.run,
            job,
            start_to_close_timeout=timedelta(seconds=30),
            schedule_to_close_timeout=timedelta(minutes=3),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )


class LocalActivities:
    """One trusted directory and queue per partition. Synthetic evidence only."""

    def __init__(self, root: Path, partition: tuple[str, str, str]):
        self.root = root.resolve(strict=True)
        self.partition = partition

    def _read(self, digest: str, budget: int) -> list[ReplayEnvelope]:
        if not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("Invalid reference")
        path = (self.root / (digest + ".jsonl")).resolve(strict=True)
        if path.parent != self.root:
            raise ValueError("Reference escaped scope")
        cases = load_replay_suite(path, max_cases=budget)
        if cases[0].scope.partition_key != self.partition or any(
            e.content_class != "synthetic" for c in cases for e in c.events
        ):
            raise ValueError("Invalid partition or content class")
        if canonical_digest([c.model_dump(mode="json") for c in cases])[7:] != digest:
            raise ValueError("Changed evidence")
        return cases

    def execute(self, job: Job) -> str:
        if not 1 <= job.budget <= 1024:
            raise ValueError("Invalid budget")
        cases = self._read(job.source, job.budget)
        if job.mode == "review":
            body = review(cases, seed=job.seed, floor=job.floor).model_dump_json()
        elif job.mode == "candidate":
            candidate = self._read(job.candidate, job.budget - len(cases))
            body = compare_reports(
                run_replay_suite(cases), run_replay_suite(candidate)
            ).model_dump_json()
        elif job.mode == "synthesis":
            import json

            if len(cases) != 1 or job.budget < 6:
                raise ValueError("Synthesis budget exceeded")
            body = json.dumps(
                {
                    c.case_id: Goal("demo", job.balance, job.amount, job.revision).synthesize()
                    for c in cases
                },
                sort_keys=True,
            )
        else:
            raise ValueError("Unknown job")
        # A duplicate delivery commits the same local result once.
        result = hashlib.sha256(body.encode()).hexdigest()
        db = sqlite3.connect(self.root / "quality.sqlite3")
        try:
            with db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS reports("
                    "digest TEXT PRIMARY KEY, body TEXT NOT NULL)"
                )
                db.execute("INSERT OR IGNORE INTO reports VALUES(?,?)", (result, body))
        finally:
            db.close()
        return result

    @activity.defn(name="agentostat.compute.v1")
    async def run(self, job: Job) -> str:
        try:
            return await asyncio.to_thread(self.execute, job)
        except (ValueError, OSError):
            raise ApplicationError("Invalid or unavailable input", non_retryable=True) from None


def worker(client: Client, queue: str, actions: LocalActivities) -> Worker:
    return Worker(
        client,
        task_queue=queue,
        workflows=[QualityWorkflow],
        activities=[actions.run],
        max_concurrent_activities=2,
    )


def schedule(job: Job, queue: str, workflow_id: str, minutes: int) -> Schedule:
    if minutes < 1:
        raise ValueError("Invalid interval")
    return Schedule(
        action=ScheduleActionStartWorkflow(
            QualityWorkflow.run, job, id=workflow_id, task_queue=queue
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(minutes=minutes))]),
    )
