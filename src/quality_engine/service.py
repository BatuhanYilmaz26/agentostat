"""Opt-in replay endpoint. The host supplies its trusted authentication dependency."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from quality_engine.replay.engine import run_replay_suite
from quality_engine.schemas.replay import MAX_LINE_BYTES, parse_replay_line


@dataclass(frozen=True)
class Principal:
    partition: tuple[str, str, str]
    region: str
    capabilities: frozenset[str]
    subject: str = ""
    client: str = ""
    token_id: str = ""
    token_expiry: int = 0


class Quota:
    def __init__(self, per_minute: int) -> None:
        if per_minute < 1:
            raise ValueError("Invalid request limit")
        self.limit = per_minute
        self.window = 0
        self.counts: dict[tuple[str, str], int] = {}

    def check(self, principal: Principal) -> None:
        window = int(time.monotonic() // 60)
        if self.window != window:
            self.window = window
            self.counts.clear()
        key = principal.subject, principal.client
        if self.counts.get(key, 0) >= self.limit or (
            key not in self.counts and len(self.counts) >= 10000
        ):
            raise HTTPException(429)
        self.counts[key] = self.counts.get(key, 0) + 1


def create_replay_app(
    *,
    region: str,
    authenticate: Callable[[Request], Awaitable[Principal | None]],
    concurrency: int = 4,
    per_minute: int = 60,
) -> FastAPI:
    """One bounded JSONL run per call. Serve privately with host-managed TLS and quotas."""
    if not region or concurrency < 1:
        raise ValueError("Invalid service configuration")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    quota = Quota(per_minute)
    slots = asyncio.Semaphore(concurrency)

    @app.post("/v1/replay")
    async def replay(request: Request) -> JSONResponse:
        if slots.locked():
            raise HTTPException(429)
        async with slots:
            try:
                async with asyncio.timeout(5):
                    principal = await authenticate(request)
                    if principal is None:
                        raise HTTPException(401)
                    if principal.region != region or "replay" not in principal.capabilities:
                        raise HTTPException(403)
                    quota.check(principal)
                    if (
                        request.headers.get("content-type", "").split(";")[0].strip().lower()
                        != "application/json"
                    ):
                        raise HTTPException(415)
                    body = bytearray()
                    async for chunk in request.stream():
                        if len(body) + len(chunk) > MAX_LINE_BYTES:
                            raise HTTPException(413)
                        body.extend(chunk)
                case = parse_replay_line(bytes(body))
                if case.scope.partition_key != principal.partition or any(
                    e.content_class == "restricted" or e.evidence_refs for e in case.events
                ):
                    raise HTTPException(403)
                report = run_replay_suite([case])
                async with asyncio.timeout(2):
                    if await authenticate(request) != principal:
                        raise HTTPException(403)
                request.state.check_counts = {
                    "pass": report.passed,
                    "fail": report.failed,
                    "inconclusive": report.inconclusive,
                }
                return JSONResponse(
                    report.model_dump(mode="json"),
                    headers={
                        "Cache-Control": "no-store",
                        "X-Content-Type-Options": "nosniff",
                        "Referrer-Policy": "no-referrer",
                    },
                )
            except TimeoutError:
                raise HTTPException(408) from None
            except (ValueError, RecursionError):
                raise HTTPException(422, detail="Invalid replay evidence") from None

    return app
