"""Faults at interfaces must not masquerade as normal model decisions."""

import asyncio
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from quality_engine.decision_plane import DecisionClient, create_decision_app
from quality_engine.schemas.decisions import mutation_key
from quality_engine.telemetry import (
    GitSnapshotPromptAdapter,
    PhoenixTelemetryAdapter,
    PromptRegistryError,
    TelemetryStoreError,
)


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        {},
        {"answers": []},
        {"answers": [None]},
        {"answers": [{"name": "insufficient_context", "type": "choice"}]},
        {"answers": [{"name": "insufficient_context", "type": "predicate", "probability": False}]},
        {"answers": [{"name": "insufficient_context", "type": "predicate", "probability": 0}] * 2},
        {
            "model": "x-latest",
            "answers": [{"name": "insufficient_context", "type": "predicate", "probability": 0}],
        },
    ],
)
async def test_malformed_gateway_fails_closed(bad: Any) -> None:
    async with httpx.AsyncClient(
        base_url="http://gateway",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=bad)),
    ) as gateway:
        app = create_decision_app(
            client=DecisionClient("http://gateway", "test", http_client=gateway)
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as api:
            response = await api.post(
                "/v1/gate/rag",
                json={
                    "context": {
                        "tenant_id": "t",
                        "conversation_id": "c",
                        "agent_revision": "r",
                        "kb_version": "kb",
                        "user_context": {"user_id": "u"},
                    },
                    "retrieval": {
                        "query_text": "refund",
                        "data_source_id": "fixture",
                        "top_k": 1,
                        "documents": [
                            {"doc_id": "policy", "version": "v1", "score": 1, "chunk_id": "a"}
                        ],
                    },
                    "context_summary": "policy",
                },
            )
    assert response.status_code == 200
    assert response.json()["action"] == "review"
    assert response.json()["decision"]["fallback"] is True


def test_separators_in_ids_do_not_collide() -> None:
    assert mutation_key("a:b", "c") != mutation_key("a", "b:c")


async def test_staging_is_content_addressed_and_confined(tmp_path: Path) -> None:
    adapter = GitSnapshotPromptAdapter(tmp_path)
    for name in ("../live.md", "nested/../../live.md", "..\\live.md", ".env"):
        with pytest.raises(PromptRegistryError):
            await adapter.publish_staging(name, "candidate")
    a = await adapter.publish_staging("live.md", "first")
    b = await adapter.publish_staging("live.md", "second")
    assert a.version != b.version
    assert a.source_path and (tmp_path / a.source_path).read_text() == "first"
    with pytest.raises(PromptRegistryError):
        await adapter.get_prompt("live.md", version=123)


def test_pinned_git_revision_reads_committed_blob() -> None:
    root = Path(__file__).resolve().parents[2]
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    adapter = GitSnapshotPromptAdapter(root, revision=revision)
    original = subprocess.check_output(
        ["git", "show", "HEAD:README.md"], cwd=root, encoding="utf-8"
    )
    assert adapter.read_anchor("README.md:1-3") == "\n".join(original.splitlines()[:3])


async def test_paginated_sessions_split_by_tenant_and_preserve_mixed_revisions() -> None:
    def row(tenant: str, revision: str) -> dict[str, Any]:
        return {
            "context": {"trace_id": "tr", "span_id": tenant + revision},
            "name": "chat",
            "attributes": {
                "tenant.id": tenant,
                "gen_ai.conversation.id": "shared",
                "agent.revision": revision,
            },
        }

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.params.get("cursor") == "next":
            return httpx.Response(200, json={"data": [row("a", "2"), row("b", "3")]})
        return httpx.Response(200, json={"data": [row("a", "1")], "next_cursor": "next"})

    now = datetime.now(UTC)
    async with httpx.AsyncClient(
        base_url="http://test", transport=httpx.MockTransport(handler)
    ) as client:
        adapter = PhoenixTelemetryAdapter("http://test", http_client=client)
        a, b = await adapter.fetch_trajectories(start_time=now - timedelta(hours=1), end_time=now)
    assert a.tenant_id == "a" and len(a.spans) == 2 and a.agent_revision is None
    assert b.tenant_id == "b" and b.agent_revision == "3"


async def test_invalid_span_page_is_not_an_empty_sweep() -> None:
    async with httpx.AsyncClient(
        base_url="http://test",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[])),
    ) as client:
        adapter = PhoenixTelemetryAdapter("http://test", http_client=client)
        now = datetime.now(UTC)
        with pytest.raises(TelemetryStoreError):
            await adapter.fetch_trajectories(start_time=now - timedelta(hours=1), end_time=now)


async def test_wall_deadline_on_slow_gateway() -> None:
    async def stalled(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(1)
        raise AssertionError("Gateway should have been cancelled")

    async with httpx.AsyncClient(
        base_url="http://gateway", transport=httpx.MockTransport(stalled)
    ) as gateway:
        client = DecisionClient("http://gateway", "test", http_client=gateway, timeout_seconds=0.01)
        app = create_decision_app(client=client)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as api:
            response = await api.post(
                "/v1/gate/route",
                json={
                    "context": {
                        "tenant_id": "t",
                        "conversation_id": "c",
                        "agent_revision": "r",
                        "kb_version": "kb",
                        "user_context": {"user_id": "u"},
                    },
                    "user_message": "status",
                },
            )
    assert response.json()["selected_route"] == "single_hop_rag"
    assert response.json()["decision"]["fallback"] is True


async def test_gateway_explicit_manifest() -> None:
    from quality_engine.decision_plane.client import DecisionClientError, PredicateQuestion

    received = []

    def handler(req: httpx.Request) -> httpx.Response:
        received.append(req.url.path)
        return httpx.Response(
            200,
            json={
                "model": "other",
                "answers": [{"type": "predicate", "name": "ok", "probability": 0.9}],
            },
        )

    async with httpx.AsyncClient(
        base_url="http://gateway", transport=httpx.MockTransport(handler)
    ) as gateway:
        client = DecisionClient(
            "http://gateway",
            "fixture",
            http_client=gateway,
            approved_models={"allowed": frozenset({"expected"})},
        )
        for alias in ("allowed", "unknown"):
            with pytest.raises(DecisionClientError):
                await client.evaluate(
                    model=alias,
                    input_text="fixture",
                    questions=[PredicateQuestion(name="ok", instructions="test")],
                )
        assert received == ["/v1/decisions"]
