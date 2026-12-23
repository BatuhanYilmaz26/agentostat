"""Measure synthetic replay under a real loopback Uvicorn server."""

import asyncio
import json
import os
import shutil
import socket
import time
from collections import Counter
from pathlib import Path

import httpx
import pytest
import uvicorn
from test_identity import Issuer

from examples.plain_python_replay import example
from examples.stack_check import address
from quality_engine.identity import Access
from quality_engine.service import create_replay_app


async def run(policy: Path, token: str, region: str, parallel: int, count: int) -> None:
    server = uvicorn.Server(
        uvicorn.Config(
            create_replay_app(region=region, authenticate=Access(policy)),
            log_config=None,
            access_log=False,
            ws="none",
        )
    )
    async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                url = f"http://127.0.0.1:{sock.getsockname()[1]}/v1/replay"

                async def call() -> tuple[int, float]:
                    start = time.perf_counter()
                    response = await client.post(
                        url, json=example(), headers={"authorization": token}
                    )
                    if response.status_code == 200 and response.json()["passed"] != 1:
                        raise ValueError("Bad report")
                    return response.status_code, (time.perf_counter() - start) * 1000

                entries = []
                start = time.perf_counter()
                for i in range(0, count, parallel):
                    entries.extend(
                        await asyncio.gather(*(call() for _ in range(min(parallel, count - i))))
                    )
                elapsed = time.perf_counter() - start
                ok = sorted(ms for code, ms in entries if code == 200)
                codes = Counter(code for code, _ in entries)
                print(
                    json.dumps(
                        dict(
                            parallel=parallel,
                            codes=codes,
                            seconds=round(elapsed, 3),
                            success_p95_ms=round(ok[(95 * len(ok) - 1) // 100], 1),
                        )
                    )
                )
                if set(codes) != {200, 429}:
                    raise RuntimeError("Unexpected capacity or quota outcome")
            finally:
                server.should_exit = True
                await task


@pytest.mark.parametrize("concurrency", [2, 12])
async def test_loopback_load(tmp_path: Path, concurrency: int) -> None:
    issuer = Issuer(tmp_path / "policy")
    await run(issuer.path, issuer.sign(), "local", concurrency, 144)


@pytest.mark.skipif(os.getenv("AGENTOSTAT_LOCAL_STACK") != "1", reason="Requires Temporal")
async def test_loopback_during_audit_backlog(tmp_path: Path) -> None:
    import threading
    from datetime import timedelta
    from uuid import uuid4

    from temporalio.client import Client

    from examples.quality_jobs import Job, LocalActivities, QualityWorkflow, worker
    from quality_engine.replay import load_replay_suite, run_replay_suite

    issuer = Issuer(tmp_path / "policy")
    src = Path("docs/contracts/candidate.jsonl")
    digest = run_replay_suite(load_replay_suite(src)).suite_digest[7:]
    await asyncio.to_thread(shutil.copyfile, src, tmp_path / (digest + ".jsonl"))
    client = await Client.connect(address(7233))
    queue = "burst-" + uuid4().hex
    full = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    started: list[int] = []

    class Blocked(LocalActivities):
        def execute(self, job: Job, cancelled: threading.Event | None = None) -> str:
            with lock:
                started.append(job.seed)
                if len(started) == 2:
                    full.set()
            if not release.wait(20):
                raise ValueError("Saturation test timed out")
            return super().execute(job, cancelled)

    actions = Blocked(tmp_path, ("legacy", "build", "fixture"))
    async with worker(client, queue, actions), asyncio.timeout(40):
        try:
            handles = await asyncio.gather(
                *(
                    client.start_workflow(
                        QualityWorkflow.run,
                        Job("review", digest, seed=i),
                        task_queue=queue,
                        id=queue + str(i),
                        execution_timeout=timedelta(seconds=35),
                    )
                    for i in range(4)
                )
            )
            assert await asyncio.to_thread(full.wait, 8)
            for _ in range(40):
                descriptions = await asyncio.gather(*(h.describe() for h in handles))
                if all(len(d.raw_description.pending_activities) == 1 for d in descriptions):
                    break
                await asyncio.sleep(0.1)
            else:
                pytest.fail("No audit backlog observed")
            await run(issuer.path, issuer.sign(), "local", 12, 144)
            assert len(started) == 2
        finally:
            release.set()
        results = await asyncio.gather(*(h.result() for h in handles))
        assert len(set(results)) == 4 and sorted(started) == list(range(4))
