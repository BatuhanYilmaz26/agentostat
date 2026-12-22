import json
from pathlib import Path

import httpx
import httpx2
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from test_identity import Issuer

from examples.plain_python_replay import example
from quality_engine.mcp_server import VERSION, create_mcp_app

RESOURCE = "https://tools.example/mcp"


def provision(tmp_path: Path) -> Issuer:
    issuer = Issuer(tmp_path / "policy")
    doc = json.loads(issuer.path.read_bytes())
    doc["audience"] = RESOURCE
    issuer.path.write_text(json.dumps(doc))
    return issuer


@pytest.mark.parametrize("modern", [False, True])
async def test_real_client(tmp_path: Path, modern: bool) -> None:
    issuer = provision(tmp_path)
    app = create_mcp_app(issuer.path, resource=RESOURCE, region="local")
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app),
        headers={"Authorization": issuer.sign(aud=RESOURCE)},
    ) as http:
        async with (
            streamable_http_client(RESOURCE, http_client=http) as (read, write),
            ClientSession(read, write) as session,
        ):
            if modern:
                discovery = await session.discover()
                assert "2026-07-28" in discovery.supported_versions
            else:
                init = await session.initialize()
                assert init.protocol_version == VERSION
            tools = await session.list_tools()
            assert [tool.name for tool in tools.tools] == ["agentostat_replay"]
            result = await session.call_tool("agentostat_replay", {"case": example()})
            data = result.model_dump(by_alias=True)
            assert data["structuredContent"]["passed"] == 1
            assert "reserve" not in str(data)


async def test_mcp_transport_guards(tmp_path: Path) -> None:
    issuer = provision(tmp_path)
    with pytest.raises(ValueError):
        create_mcp_app(issuer.path, resource="https://other.example/mcp", region="local")
    server = create_mcp_app(
        issuer.path, resource=RESOURCE, region="local", origins=frozenset({"https://host.example"})
    )
    headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": VERSION}
    case = example()
    body = dict(
        jsonrpc="2.0",
        id=0,
        method="tools/call",
        params=dict(name="agentostat_replay", arguments={"case": case}),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server), headers=headers
    ) as client:
        challenge = await client.post(RESOURCE, json=body)
        assert (
            challenge.status_code == 401
            and "resource_metadata" in challenge.headers["www-authenticate"]
        )
        meta = await client.get("https://tools.example/.well-known/oauth-protected-resource/mcp")
        assert meta.json()["resource"] == RESOURCE
        assert (await client.get(RESOURCE)).status_code == 405
        for token, status in [
            (issuer.sign(), 401),
            (issuer.sign(aud=RESOURCE, scope="agentostat.erase"), 403),
            (issuer.sign(aud=RESOURCE), 200),
        ]:
            client.headers["authorization"] = token
            assert (await client.post(RESOURCE, json=body)).status_code == status
        for bad, code in [
            ({"origin": "https://other.example"}, 403),
            ({"mcp-protocol-version": "unknown"}, 400),
            ({"accept": "text/plain"}, 406),
            ({"content-type": "text/plain"}, 415),
        ]:
            assert (await client.post(RESOURCE, json=body, headers=bad)).status_code == code
        assert (
            await client.post(
                RESOURCE, content=b" " * 70000, headers={"content-type": "application/json"}
            )
        ).status_code == 413
        from quality_engine.mcp_server import MODERN, PREFIX

        modern_headers = {
            "mcp-protocol-version": MODERN,
            "mcp-method": "tools/call",
            "mcp-name": "other",
        }
        modern_body = {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {
                "name": "agentostat_replay",
                "arguments": {"case": case},
                "_meta": {
                    PREFIX + "protocolVersion": MODERN,
                    PREFIX + "clientCapabilities": {},
                    PREFIX + "clientInfo": {"name": "demo", "version": "1"},
                },
            },
        }
        mismatch = await client.post(RESOURCE, json=modern_body, headers=modern_headers)
        assert mismatch.status_code == 400 and mismatch.json()["error"]["code"] == -32020
        case["scope"]["tenant_id"] = "foreign"
        assert (await client.post(RESOURCE, json=body)).status_code == 403
        case["scope"]["tenant_id"] = "demo"
        doc = json.loads(issuer.path.read_bytes())
        doc["revoked"] = ["test"]
        issuer.path.write_text(json.dumps(doc))
        assert (await client.post(RESOURCE, json=body)).status_code == 401
        issuer.save()
        client.headers["authorization"] = issuer.sign()
        assert (await client.post(RESOURCE, json=body)).status_code == 401


async def test_mcp_operations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    issuer = provision(tmp_path)
    credential = tmp_path / "metrics"
    credential.write_text("b" * 40)
    monkeypatch.setenv("AGENTOSTAT_METRICS_TOKEN_FILE", str(credential))
    app = create_mcp_app(issuer.path, resource=RESOURCE, region="local")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=RESOURCE) as http:
        assert (await http.get("https://tools.example/readyz")).status_code == 204
        headers = {
            "accept": "application/json, text/event-stream",
            "mcp-protocol-version": VERSION,
            "authorization": issuer.sign(aud=RESOURCE),
        }
        body = dict(
            jsonrpc="2.0",
            id=2,
            method="tools/call",
            params=dict(name="agentostat_replay", arguments={"case": example()}),
        )
        assert (await http.post(RESOURCE, json=body, headers=headers)).status_code == 200
        assert (await http.get("https://tools.example/metrics", headers=headers)).status_code == 401
        metrics = await http.get(
            "https://tools.example/metrics", headers={"authorization": "Bearer " + "b" * 40}
        )
        assert 'agentostat_replay_checks_total{verdict="pass"} 1' in metrics.text
        assert "operator" not in metrics.text and "reserve" not in metrics.text
        issuer.save()
        assert (await http.get("https://tools.example/readyz")).status_code == 503
        assert (await http.get("https://tools.example/livez")).status_code == 204
