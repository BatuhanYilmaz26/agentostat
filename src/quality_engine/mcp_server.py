"""Private, stateless Streamable HTTP MCP resource exposing only bounded offline replay."""

import asyncio
import base64
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from quality_engine.identity import Access, health, policy
from quality_engine.mcp_auth import DelegatedGrant, McpAuthorizationBoundary, McpRequestContext
from quality_engine.replay.engine import run_replay_suite
from quality_engine.schemas.replay import MAX_LINE_BYTES, parse_replay_line, reject_duplicate_keys
from quality_engine.service import Principal, Quota

VERSION = "2025-11-25"
MODERN = "2026-07-28"
PREFIX = "io.modelcontextprotocol/"
INFO = {"name": "agentostat", "version": "0.1.0"}
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}
TOOL = {
    "name": "agentostat_replay",
    "description": "Evaluate one scoped replay envelope offline and return aggregate counts.",
    "inputSchema": {
        "type": "object",
        "properties": {"case": {"type": "object"}},
        "required": ["case"],
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True, "openWorldHint": False},
}


def _metadata_error(
    request: Request, rpc: dict[str, Any], versions: list[str]
) -> JSONResponse | None:
    method, params = rpc["method"], rpc.get("params", {})
    meta = params.get("_meta", {})

    def invalid(code: int = -32020, message: str = "Header mismatch") -> JSONResponse:
        error: dict[str, Any] = {"code": code, "message": message}
        if code == -32022:
            error["data"] = {"supported": [MODERN, VERSION], "requested": versions[0]}
        return JSONResponse(
            {"jsonrpc": "2.0", "id": rpc.get("id"), "error": error},
            status_code=400,
            headers=HEADERS,
        )

    if not isinstance(meta, dict):
        return invalid()
    stamped = meta.get(PREFIX + "protocolVersion")
    if len(versions) > 1 or (stamped is not None and versions != [stamped]):
        return invalid()
    if versions == [VERSION] or (method == "initialize" and not versions):
        return None
    if not versions:
        return invalid()
    if versions != [MODERN]:
        return invalid(-32022, "Unsupported protocol version")
    if stamped != MODERN or request.headers.getlist("mcp-method") != [method]:
        return invalid()
    if not isinstance(meta.get(PREFIX + "clientInfo"), dict) or not isinstance(
        meta.get(PREFIX + "clientCapabilities"), dict
    ):
        return invalid(-32602, "Missing client metadata")
    if method in ("tools/call", "resources/read", "prompts/get"):
        names = request.headers.getlist("mcp-name")
        if len(names) != 1:
            return invalid()
        name = names[0]
        if name.startswith("=?base64?"):
            if not name.endswith("?="):
                return invalid()
            try:
                name = base64.b64decode(name[9:-2], validate=True).decode()
            except ValueError:
                return invalid()
        if name != params.get("uri" if method == "resources/read" else "name"):
            return invalid()
    return None


def _token(value: object) -> str:
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def _evaluate(
    params: dict[str, Any],
    request_id: str | int,
    principal: Principal,
    origin: str | None,
    boundary: McpAuthorizationBoundary,
) -> dict[str, Any]:
    arguments = params.get("arguments")
    if (
        params.get("name") != TOOL["name"]
        or not isinstance(arguments, dict)
        or set(arguments) != {"case"}
        or not isinstance(arguments["case"], dict)
    ):
        raise ValueError("Invalid tool arguments")
    case = parse_replay_line(json.dumps(arguments["case"], allow_nan=False, ensure_ascii=False))
    if any(e.content_class == "restricted" or e.evidence_refs for e in case.events):
        raise PermissionError
    tenant, project, environment = principal.partition
    grant = DelegatedGrant(
        grant_id=_token(principal.token_id),
        subject=_token(principal.subject),
        delegate=_token(principal.client),
        tenant_id=tenant,
        project_id=project,
        environment=environment,
        region=principal.region,
        resource_uri=boundary.resource_uri,
        task_id=case.scope.run_id,
        permissions=("replay",),
        expires_at=principal.token_expiry,
    )
    ctx = McpRequestContext(
        audience=boundary.resource_uri,
        origin=origin,
        tenant_id=case.scope.tenant_id,
        project_id=case.scope.project_id,
        environment=case.scope.environment,
        region=boundary.region,
        request_id=_token(request_id),
    )
    receipt = boundary.authorize_tool_call(
        ctx, grant, tool_name="agentostat_replay", operation="replay", now=int(time.time())
    )
    report = run_replay_suite([case])
    summary = dict(
        passed=report.passed,
        failed=report.failed,
        inconclusive=report.inconclusive,
        suite_digest=report.suite_digest,
        authorization_digest=receipt.digest,
    )
    return {
        "content": [{"type": "text", "text": json.dumps(summary, sort_keys=True)}],
        "structuredContent": summary,
        "isError": False,
    }


def create_mcp_app(
    path: Path,
    *,
    resource: str,
    region: str,
    origins: frozenset[str] = frozenset(),
    per_minute: int = 60,
    concurrency: int = 4,
) -> FastAPI:
    """Bind the audience and issuer to this endpoint across policy and key rotations."""
    doc = policy(path)
    url = urlsplit(resource)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or resource != f"https://{url.netloc}/mcp"
        or doc.audience != resource
        or not region
        or concurrency < 1
        or any(c in resource for c in '"\\<>')
    ):
        raise ValueError("Expected this resource's canonical HTTPS /mcp audience")
    discovery = "/.well-known/oauth-protected-resource/mcp"
    challenge = (
        f'Bearer resource_metadata="https://{url.netloc}{discovery}", scope="agentostat.replay"'
    )
    auth = Access(path, audience=resource, issuer=doc.issuer)
    boundary = McpAuthorizationBoundary(resource, region, allowed_origins=origins)
    quota = Quota(per_minute)
    slots = asyncio.Semaphore(concurrency)
    server = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    @server.get(discovery)
    async def metadata() -> JSONResponse:
        return JSONResponse(
            {
                "resource": resource,
                "authorization_servers": [doc.issuer],
                "scopes_supported": ["agentostat.replay"],
                "bearer_methods_supported": ["header"],
            },
            headers=HEADERS,
        )

    @server.api_route("/mcp", methods=["POST", "GET", "DELETE"])
    async def endpoint(request: Request) -> Response:
        origin = request.headers.get("origin")
        if len(request.headers.getlist("origin")) > 1 or (
            origin is not None and origin not in origins
        ):
            return Response(status_code=403, headers=HEADERS)
        if request.method != "POST":
            return Response(status_code=405, headers={**HEADERS, "Allow": "POST"})
        if slots.locked():
            return Response(status_code=429, headers=HEADERS)
        async with slots:
            try:
                async with asyncio.timeout(5):
                    principal = await auth(request)
                    if principal is None:
                        return Response(
                            status_code=401, headers={**HEADERS, "WWW-Authenticate": challenge}
                        )
                    if "replay" not in principal.capabilities or principal.region != region:
                        raise PermissionError
                    quota.check(principal)
                    if (
                        len(request.headers.getlist("content-type")) != 1
                        or request.headers["content-type"].split(";")[0].strip().lower()
                        != "application/json"
                    ):
                        raise HTTPException(415)
                    accepted = {
                        item.split(";")[0].strip().lower()
                        for h in request.headers.getlist("accept")
                        for item in h.split(",")
                    }
                    if not {"application/json", "text/event-stream"} <= accepted:
                        raise HTTPException(406)
                    versions = request.headers.getlist("mcp-protocol-version")
                    body = bytearray()
                    async for part in request.stream():
                        if len(body) + len(part) > MAX_LINE_BYTES + 4096:
                            raise HTTPException(413)
                        body.extend(part)
                    rpc = json.loads(body.decode("utf-8"), object_pairs_hook=reject_duplicate_keys)
                    if (
                        not isinstance(rpc, dict)
                        or rpc.get("jsonrpc") != "2.0"
                        or rpc.keys() - {"id", "jsonrpc", "method", "params"}
                    ):
                        raise HTTPException(400)
                    method, params = rpc.get("method"), rpc.get("params", {})
                    if not isinstance(method, str) or not isinstance(params, dict):
                        raise HTTPException(400)
                    if "id" in rpc and (
                        type(rpc["id"]) not in (int, str) or len(str(rpc["id"])) > 128
                    ):
                        raise HTTPException(400)
                    if error := _metadata_error(request, rpc, versions):
                        return error
                    modern = versions == [MODERN]
                    if "id" not in rpc and method.startswith("notifications/"):
                        return Response(status_code=202, headers=HEADERS)
                    rid = rpc.get("id")
                    if (
                        not isinstance(rid, (int, str))
                        or isinstance(rid, bool)
                        or len(str(rid)) > 128
                    ):
                        raise HTTPException(400)
                    answer: dict[str, Any] = {"jsonrpc": "2.0", "id": rid}
                    status = 200
                    if modern and method == "server/discover":
                        answer["result"] = {
                            "supportedVersions": [MODERN, VERSION],
                            "capabilities": {"tools": {}},
                        }
                    elif not modern and method == "initialize":
                        if (
                            not isinstance(params.get("protocolVersion"), str)
                            or not isinstance(params.get("capabilities"), dict)
                            or not isinstance(params.get("clientInfo"), dict)
                        ):
                            answer["error"] = {"code": -32602, "message": "Invalid initialization"}
                        else:
                            answer["result"] = {
                                "protocolVersion": VERSION,
                                "capabilities": {"tools": {}},
                                "serverInfo": {"name": "agentostat", "version": "0.1.0"},
                            }
                    elif method == "ping":
                        answer["result"] = {}
                    elif method == "tools/list":
                        answer["result"] = {"tools": [TOOL]}
                    elif method == "tools/call":
                        try:
                            answer["result"] = _evaluate(params, rid, principal, origin, boundary)
                        except (ValueError, RecursionError, OverflowError):
                            answer["error"] = {
                                "code": -32602,
                                "message": "Invalid replay arguments",
                            }
                    else:
                        status = 404 if modern else 200
                        answer["error"] = {"code": -32601, "message": "Method not found"}
                    if await request.is_disconnected() or await auth(request) != principal:
                        raise PermissionError
                    if (
                        modern
                        and method in ("server/discover", "tools/list")
                        and "result" in answer
                    ):
                        answer["result"].update({"cacheScope": "private", "ttlMs": 0})
                    if method == "tools/call" and "result" in answer:
                        totals = answer["result"]["structuredContent"]
                        request.state.check_counts = {
                            "pass": totals["passed"],
                            "fail": totals["failed"],
                            "inconclusive": totals["inconclusive"],
                        }
                    if modern and "result" in answer:
                        answer["result"].update(
                            {"resultType": "complete", "_meta": {PREFIX + "serverInfo": INFO}}
                        )
                    return JSONResponse(answer, status_code=status, headers=HEADERS)
            except PermissionError:
                return Response(status_code=403, headers=HEADERS)
            except HTTPException as exc:
                return Response(status_code=exc.status_code, headers=HEADERS)
            except (ValueError, RecursionError, OverflowError):
                return Response(status_code=400, headers=HEADERS)
            except TimeoutError:
                return Response(status_code=408, headers=HEADERS)

    health(server, auth, region)
    return server


def app() -> FastAPI:
    return create_mcp_app(
        Path(os.environ["AGENTOSTAT_POLICY_FILE"]),
        resource=os.environ["AGENTOSTAT_MCP_RESOURCE"],
        region=os.environ["AGENTOSTAT_REGION"],
        origins=frozenset(os.getenv("AGENTOSTAT_MCP_ORIGINS", "").split()),
    )
