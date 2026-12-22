"""Bounded process-level HTTP metrics. No request-derived label values."""

import asyncio
import re
import secrets
import time
from collections import Counter
from pathlib import Path

from fastapi import FastAPI, Request, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

LIMITS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
STATUSES = ("success", "denied", "limited", "invalid", "timeout", "unavailable", "cancelled")
VERDICTS = ("pass", "fail", "inconclusive")


class Totals:
    def __init__(self) -> None:
        self.active = 0
        self.requests: Counter[str] = Counter()
        self.verdicts: Counter[str] = Counter()
        self.buckets: Counter[float] = Counter()
        self.duration = 0.0

    def render(self) -> str:
        lines = [
            "# TYPE agentostat_http_in_flight gauge",
            f"agentostat_http_in_flight {self.active}",
            "# TYPE agentostat_http_requests_total counter",
        ]
        for status in STATUSES:
            lines.append(
                f'agentostat_http_requests_total{{result="{status}"}} {self.requests[status]}'
            )
        lines.append("# TYPE agentostat_replay_checks_total counter")
        for verdict in VERDICTS:
            lines.append(
                f'agentostat_replay_checks_total{{verdict="{verdict}"}} {self.verdicts[verdict]}'
            )
        metric = "agentostat_http_duration_seconds"
        lines.append(f"# TYPE {metric} histogram")
        for bound in LIMITS:
            lines.append(f'{metric}_bucket{{le="{bound}"}} {self.buckets[bound]}')
        count = self.requests.total()
        lines.extend(
            [
                f'{metric}_bucket{{le="+Inf"}} {count}',
                f"{metric}_sum {self.duration}",
                f"{metric}_count {count}",
            ]
        )
        return "\n".join(lines) + "\n"


def classify(code: int) -> str:
    if code in (401, 403):
        return "denied"
    if code == 429:
        return "limited"
    if code in (408, 504):
        return "timeout"
    if code >= 500:
        return "unavailable"
    if not 200 <= code < 300:
        return "invalid"
    return "success"


class Capture:
    def __init__(self, app: ASGIApp, totals: Totals):
        self.app = app
        self.totals = totals

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or (
            not scope["path"].startswith("/v1/") and scope["path"] != "/mcp"
        ):
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        status = "unavailable"
        metrics = self.totals
        metrics.active += 1

        async def watch(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = classify(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, watch)
            if status == "success":
                counts = scope.get("state", {}).get("check_counts")
                if counts:
                    metrics.verdicts.update(counts)
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except Exception:
            status = "unavailable"
            raise
        finally:
            elapsed = time.perf_counter() - started
            metrics.active -= 1
            metrics.requests[status] += 1
            metrics.duration += elapsed
            for bound in LIMITS:
                if elapsed <= bound:
                    metrics.buckets[bound] += 1


def observe(server: FastAPI, credential: Path) -> None:
    totals = Totals()
    server.add_middleware(Capture, totals=totals)

    def authorized(header: str) -> bool:
        with credential.open("rb") as f:
            value = f.read(259)
        token = value.rstrip(b"\r\n")
        return (
            len(value) <= 258
            and re.fullmatch(rb"[A-Za-z0-9_-]{32,256}", token) is not None
            and secrets.compare_digest(header.encode(), b"Bearer " + token)
        )

    @server.get("/metrics")
    async def metrics(request: Request) -> Response:
        try:
            (authorization,) = request.headers.getlist("authorization")
            async with asyncio.timeout(1):
                allowed = await asyncio.to_thread(authorized, authorization)
        except (ValueError, OSError, TimeoutError):
            allowed = False
        if not allowed:
            return Response(status_code=401)
        return Response(
            totals.render(),
            headers={
                "Content-Type": "text/plain; version=0.0.4; charset=utf-8",
                "Cache-Control": "no-store",
            },
        )
