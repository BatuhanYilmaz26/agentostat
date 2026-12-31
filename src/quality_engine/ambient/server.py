"""One local process: OTLP receiver, watch loop and approval console."""

import asyncio
import hashlib
import hmac
import logging
import os
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from urllib.parse import parse_qs

from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceResponse

from quality_engine.ambient import pages
from quality_engine.ambient.agent import Agent
from quality_engine.ambient.model import distill
from quality_engine.ambient.otlp import decode, decode_logs
from quality_engine.ambient.store import Conflict

MAX_BODY = 8 * 1024 * 1024
MAX_DECODED = 32 * 1024 * 1024
COOKIE = "agentostat_session"
HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
    "form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
log = logging.getLogger("agentostat")


async def _body(request: Request, limit: int) -> bytes | None:
    data = bytearray()
    async for part in request.stream():
        data.extend(part)
        if len(data) > limit:
            return None
    return bytes(data)


def _inflate(raw: bytes) -> bytes:
    """Bounded, so a small compressed upload cannot expand without limit."""
    decoder = zlib.decompressobj(wbits=31)
    data = decoder.decompress(raw, MAX_DECODED)
    if decoder.unconsumed_tail or not decoder.eof:
        raise ValueError("Compressed export is too large or incomplete")
    return data


def create_ambient_app(
    agent: Agent,
    *,
    token: str,
    interval: float = 10,
    hosts: frozenset[str] = frozenset({"127.0.0.1", "localhost", "[::1]"}),
    ingest_token: str | None = None,
    reviewer: str = "console",
) -> FastAPI:
    """``token`` opens the console. ``ingest_token`` is separate, so apps cannot approve fixes."""
    if len(token) < 16:
        raise ValueError("Use a longer console token")
    store = agent.store
    csrf = hmac.new(token.encode(), b"csrf", hashlib.sha256).hexdigest()
    session = hmac.new(token.encode(), b"session", hashlib.sha256).hexdigest()

    async def watch() -> None:
        while True:
            report = await agent.tick()
            for error in report.errors:
                log.warning("%s", error)
            for name in ("opened", "proposed", "applied", "confirmed", "rolled_back"):
                for item in getattr(report, name):
                    log.info("%s %s", name.replace("_", " "), item)
            await asyncio.sleep(interval)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(watch()) if interval > 0 else None
        try:
            yield
        finally:
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    server = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @server.middleware("http")
    async def guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        # A fixed host list stops a web page from reaching this port through DNS rebinding.
        host = request.headers.get("host", "")
        name = host if host.endswith("]") else host.rsplit(":", 1)[0]
        if name not in hosts:
            return Response(status_code=421)
        response = await call_next(request)
        response.headers.update(HEADERS)
        return response

    def signed_in(request: Request) -> bool:
        return hmac.compare_digest(request.cookies.get(COOKIE, "").encode(), session.encode())

    @server.get("/healthz")
    async def healthz() -> Response:
        return Response(status_code=204)

    async def receive(request: Request, *, logs: bool) -> Response:
        if ingest_token is not None and not hmac.compare_digest(
            request.headers.get("authorization", "").encode(), f"Bearer {ingest_token}".encode()
        ):
            return Response(status_code=401)
        kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if kind not in ("application/x-protobuf", "application/json"):
            return Response(status_code=415)
        raw = await _body(request, MAX_BODY)
        if raw is None:
            return Response(status_code=413)
        try:
            if request.headers.get("content-encoding", "").lower() == "gzip":
                raw = await asyncio.to_thread(_inflate, raw)
            binary, rejected = kind != "application/json", 0
            if logs:
                spans, rejected = await asyncio.to_thread(decode_logs, raw, protobuf=binary)
            else:
                spans = await asyncio.to_thread(decode, raw, protobuf=binary)
            capture = agent.config.source.capture_content
            steps = [distill(s, secret=store.secret, capture_content=capture) for s in spans]
        except (ValueError, zlib.error):
            return Response(status_code=400)
        await asyncio.to_thread(store.add_steps, steps)
        reason = "An evaluation event needs a name, a trace ID and a time"
        if not binary:
            partial = {"rejectedLogRecords": str(rejected), "errorMessage": reason}
            return JSONResponse({"partialSuccess": partial} if rejected else {})
        answer = ExportLogsServiceResponse()
        if rejected:
            answer.partial_success.rejected_log_records = rejected
            answer.partial_success.error_message = reason
        return Response(answer.SerializeToString(), media_type="application/x-protobuf")

    @server.post("/v1/traces")
    async def traces(request: Request) -> Response:
        return await receive(request, logs=False)

    @server.post("/v1/logs")
    async def logs(request: Request) -> Response:
        """Evaluators may report after the run has ended. Every other log line is discarded."""
        return await receive(request, logs=True)

    @server.get("/")
    async def home(request: Request) -> Response:
        offered = request.query_params.get("token")
        if offered is not None and hmac.compare_digest(offered.encode(), token.encode()):
            response: Response = RedirectResponse("/", status_code=303)
            response.set_cookie(COOKIE, session, httponly=True, samesite="strict")
            return response
        if not signed_in(request):
            return HTMLResponse(
                pages.message("Sign in", "Open the console link that agentostat watch printed."),
                status_code=401,
            )
        source = agent.config.source.kind
        watching = (
            "Receiving OpenTelemetry traces." if source == "otlp" else f"Reading from {source}."
        )
        return HTMLResponse(await asyncio.to_thread(pages.home, store, csrf, watching))

    @server.get("/incidents/{identifier}")
    async def incident(request: Request, identifier: str) -> Response:
        if not signed_in(request):
            return RedirectResponse("/", status_code=303)

        def render() -> str:
            item = store.incident(identifier)
            traces = store.sample_runs(item.id, 1)
            return pages.detail(store, item, csrf, store.steps(traces[0]) if traces else [])

        try:
            return HTMLResponse(await asyncio.to_thread(render))
        except LookupError:
            return HTMLResponse(pages.message("Not found", "No such incident."), status_code=404)

    @server.post("/{group}/{identifier}/{action}")
    async def act(request: Request, group: str, identifier: str, action: str) -> Response:
        raw = await _body(request, 4096)
        form = parse_qs((raw or b"").decode("utf-8", "replace"))
        offered = form.get("csrf", [""])[0]
        if not signed_in(request) or not hmac.compare_digest(offered.encode(), csrf.encode()):
            return HTMLResponse(
                pages.message("Not signed in", "Open the console link again."), status_code=403
            )
        digest = form.get("digest", [""])[0]

        def perform() -> str:
            if group == "incidents" and action in ("ignore", "open"):
                item = store.incident(identifier)
                if item.status not in ("open", "ignored"):
                    raise Conflict(f"This incident is {item.status}")
                store.set_incident(
                    item.id, "ignored" if action == "ignore" else "open", actor=reviewer
                )
                return f"/incidents/{item.id}"
            if group != "fixes" or action not in ("approve", "decline", "rollback"):
                raise LookupError("Unknown action")
            fix = store.fix(identifier)
            if action == "approve":
                agent.approve(fix.id, digest=digest, reviewer=reviewer)
            elif action == "decline":
                agent.decline(fix.id, reviewer=reviewer)
            else:
                agent.rollback(fix, actor=reviewer, reason="Undone by a reviewer")
            return f"/incidents/{fix.incident}"

        try:
            return RedirectResponse(await asyncio.to_thread(perform), status_code=303)
        except LookupError:
            return HTMLResponse(pages.message("Not found", "Nothing to act on."), status_code=404)
        except (Conflict, ValueError, OSError) as exc:
            return HTMLResponse(pages.message("Nothing was changed", str(exc)), status_code=409)

    return server


def ingest_token_from_env() -> str | None:
    return os.environ.get("AGENTOSTAT_INGEST_TOKEN") or None
