"""Optional Temporal quality jobs. Workflow history contains only small references."""

import asyncio
import hashlib
import re
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

from temporalio import activity, workflow
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionExecutionStartWorkflow,
    ScheduleActionStartWorkflow,
    ScheduleHandle,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
    ScheduleState,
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
    expires: int | None = None

    def check(self) -> None:
        if (
            self.mode not in ("review", "candidate", "synthesis")
            or type(self.source) is not str
            or type(self.candidate) is not str
            or not re.fullmatch("[0-9a-f]{64}", self.source)
            or (self.mode == "candidate" and not re.fullmatch("[0-9a-f]{64}", self.candidate))
            or (self.mode != "candidate" and self.candidate)
            or type(self.seed) is not int
            or type(self.floor) not in (int, float)
            or not 2**-53 <= self.floor <= 1
            or any(
                type(v) is not int or v < 0 or v > 10**12
                for v in (self.balance, self.amount, self.revision)
            )
        ):
            raise ValueError("Invalid job parameters")
        if self.expires is not None and (
            type(self.expires) is not int or time.time() >= self.expires
        ):
            raise ValueError("Expired job")
        if type(self.budget) is not int or not 1 <= self.budget <= 1024:
            raise ValueError("Invalid budget")


@workflow.defn(name="agentostat.quality.v1")
class QualityWorkflow:
    @workflow.run
    async def run(self, job: Job) -> str:
        return await workflow.execute_activity_method(
            LocalActivities.run,
            job,
            start_to_close_timeout=timedelta(seconds=30),
            heartbeat_timeout=timedelta(seconds=5),
            schedule_to_close_timeout=timedelta(minutes=3),
            retry_policy=RetryPolicy(maximum_attempts=3),
        )


@dataclass(frozen=True)
class SchedulePermit:
    """Trusted local controller and worker share a durable admission record per schedule."""

    root: Path
    partition: tuple[str, str, str]
    endpoint: str
    namespace: str
    queue: str

    @property
    def scope(self) -> str:
        return canonical_digest([self.partition, self.endpoint, self.namespace, self.queue])

    def connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.root / "quality.sqlite3", timeout=3)

    def stage(self, job: Job, minutes: int, runs: int) -> str:
        bounded_schedule(job, self.queue, self.queue, minutes, runs)
        fingerprint = canonical_digest(asdict(job))
        digest = canonical_digest([self.scope, fingerprint, minutes, runs])
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS permits("
                "scope TEXT PRIMARY KEY, digest TEXT NOT NULL, job TEXT NOT NULL,"
                "expires INTEGER NOT NULL, remaining INTEGER NOT NULL, state TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS admissions(scope TEXT NOT NULL,"
                "run TEXT NOT NULL,report TEXT,PRIMARY KEY(scope,run))"
            )
            db.execute(
                "INSERT OR IGNORE INTO permits VALUES(?,?,?,?,?,'paused')",
                (self.scope, digest, fingerprint, job.expires, runs),
            )
            if db.execute(
                "SELECT digest,state FROM permits WHERE scope=?", (self.scope,)
            ).fetchone() != (digest, "paused"):
                raise ValueError("Schedule already bound")
        return digest

    def status(self) -> tuple[str, str, int, int]:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT digest,state,remaining,(SELECT count(report) FROM admissions "
                "WHERE scope=permits.scope) FROM permits WHERE scope=?",
                (self.scope,),
            ).fetchone()
            if row is None:
                raise ValueError("Unknown schedule")
            return str(row[0]), str(row[1]), int(row[2]), int(row[3])

    def approve(self, digest: str) -> None:
        with closing(self.connect()) as db, db:
            changed = db.execute(
                "UPDATE permits SET state='active' WHERE scope=? AND digest=? "
                "AND state='paused' AND expires>? AND remaining>0",
                (self.scope, digest, time.time()),
            )
            if changed.rowcount != 1:
                raise ValueError("Missing or expired schedule approval")

    def revoke(self) -> None:
        with closing(self.connect()) as db, db:
            if (
                db.execute(
                    "UPDATE permits SET state='revoked' WHERE scope=?", (self.scope,)
                ).rowcount
                != 1
            ):
                raise ValueError("Unknown schedule")

    def check(self, db: sqlite3.Connection, job: Job) -> None:
        if not db.execute(
            "SELECT 1 FROM permits WHERE scope=? AND job=? AND state='active' AND expires>?",
            (self.scope, canonical_digest(asdict(job)), time.time()),
        ).fetchone():
            raise ValueError("Missing active job approval")

    def admit(self, job: Job, run: str | None) -> None:
        if not run:
            raise ValueError("Missing workflow execution identity")
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self.check(db, job)
            inserted = db.execute(
                "INSERT OR IGNORE INTO admissions(scope,run) VALUES(?,?)", (self.scope, run)
            )
            if (
                inserted.rowcount
                and not db.execute(
                    "UPDATE permits SET remaining=remaining-1 WHERE scope=? AND remaining>0",
                    (self.scope,),
                ).rowcount
            ):
                raise ValueError("Run limit reached")


class LocalActivities:
    """One trusted directory and queue per partition. Synthetic evidence only."""

    def __init__(
        self,
        root: Path,
        partition: tuple[str, str, str],
        *,
        require_expiry: bool = False,
        permit: SchedulePermit | None = None,
    ):
        self.require_expiry = require_expiry
        self.root = root.resolve(strict=True)
        self.partition = partition
        self.permit = permit
        if permit and (
            self.root != permit.root.resolve(strict=True) or partition != permit.partition
        ):
            raise ValueError("Unrelated job permit")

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
        if run_replay_suite(cases).suite_digest[7:] != digest:
            raise ValueError("Changed evidence")
        return cases

    def execute(self, job: Job, cancelled: threading.Event | None = None) -> str:
        job.check()
        if self.require_expiry and job.expires is None:
            raise ValueError("Missing job expiry")
        run_id = None
        if self.permit:
            run_id = activity.info().workflow_run_id
            self.permit.admit(job, run_id)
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
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS reports("
                    "digest TEXT PRIMARY KEY, body TEXT NOT NULL)"
                )
                job.check()
                if cancelled and cancelled.is_set():
                    raise ValueError("Cancelled")
                if self.permit:
                    self.permit.check(db, job)
                    if (
                        db.execute(
                            "UPDATE admissions SET report=? WHERE scope=? AND run=? "
                            "AND (report IS NULL OR report=?)",
                            (result, self.permit.scope, run_id, result),
                        ).rowcount
                        != 1
                    ):
                        raise ValueError("Missing or conflicting result binding")
                db.execute("INSERT OR IGNORE INTO reports VALUES(?,?)", (result, body))
                if db.execute("SELECT body FROM reports WHERE digest=?", (result,)).fetchone() != (
                    body,
                ):
                    raise ValueError("Conflicting result")
                job.check()
                if cancelled and cancelled.is_set():
                    raise ValueError("Cancelled")
        finally:
            db.close()
        return result

    @activity.defn(name="agentostat.compute.v1")
    async def run(self, job: Job) -> str:
        cancelled = threading.Event()
        task = asyncio.create_task(asyncio.to_thread(self.execute, job, cancelled))
        try:
            while not task.done():
                activity.heartbeat()
                await asyncio.wait({task}, timeout=1)
            return task.result()
        except asyncio.CancelledError:
            cancelled.set()
            await asyncio.gather(task, return_exceptions=True)
            raise
        except (ValueError, OSError):
            raise ApplicationError("Invalid or unavailable input", non_retryable=True) from None


def worker(client: Client, queue: str, actions: LocalActivities) -> Worker:
    if actions.permit and (
        actions.permit.queue != queue or actions.permit.namespace != client.namespace
    ):
        raise ValueError("Unrelated worker scope")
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


def bounded_schedule(
    job: Job, queue: str, workflow_id: str, minutes: int, actions: int
) -> Schedule:
    """Stage paused. An explicit operator unpause starts a bounded interval schedule."""
    if (
        type(actions) is not int
        or type(minutes) is not int
        or not 1 <= actions <= 100
        or not 1 <= minutes <= 1440
        or not job.expires
        or job.expires <= time.time() + 30
    ):
        raise ValueError("Invalid schedule limits")
    job.check()
    end = datetime.fromtimestamp(job.expires, tz=UTC)
    return Schedule(
        action=ScheduleActionStartWorkflow(
            QualityWorkflow.run,
            job,
            id=workflow_id,
            task_queue=queue,
            execution_timeout=timedelta(minutes=4),
        ),
        spec=ScheduleSpec(
            intervals=[ScheduleIntervalSpec(every=timedelta(minutes=minutes))],
            start_at=datetime.now(UTC) + timedelta(seconds=30),
            end_at=end,
        ),
        state=ScheduleState(paused=True, limited_actions=True, remaining_actions=actions),
        policy=SchedulePolicy(
            overlap=ScheduleOverlapPolicy.SKIP,
            catchup_window=timedelta(minutes=1),
            pause_on_failure=True,
        ),
    )


async def stop_schedule(client: Client, handle: ScheduleHandle) -> None:
    """Pause future starts and request cancellation of the reported active runs."""
    await handle.pause(note="Operator stop")
    for action in (await handle.describe()).info.running_actions:
        if not isinstance(action, ScheduleActionExecutionStartWorkflow):
            raise ValueError("Unexpected action")
        wf = client.get_workflow_handle(
            action.workflow_id, first_execution_run_id=action.first_execution_run_id
        )
        await wf.cancel()
