"""Measure synthetic replay under a real loopback Uvicorn server."""

import asyncio
import json
import socket
import time
from collections import Counter
from pathlib import Path

import httpx
import pytest
import uvicorn
from test_identity import Issuer

from examples.plain_python_replay import example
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
