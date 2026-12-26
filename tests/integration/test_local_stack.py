"""Opt-in local stack checks. Use only a disposable Compose database."""

import asyncio
import multiprocessing
import os
import socket
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest
import uvicorn
from pydantic_ai.models.test import TestModel
from temporalio.client import Client

from examples.cx_agent_langgraph_temporal.graph import build_cx_graph, build_cx_worker
from examples.cx_agent_langgraph_temporal.mcp_tools import create_cx_mcp_server
from examples.cx_agent_langgraph_temporal.workflow import (
    CX_TASK_QUEUE,
    CXAgentState,
    CXSupportWorkflow,
)
from examples.rag_service_pydantic_ai import PgVectorHybridRetriever, default_policy_corpus
from examples.stack_check import address
from quality_engine.ambient.agent import Agent
from quality_engine.ambient.config import AmbientConfig
from quality_engine.ambient.sources import Poller
from quality_engine.ambient.store import Store
from quality_engine.config import Settings
from quality_engine.sdk import Observer
from quality_engine.telemetry import (
    PhoenixTelemetryAdapter,
    TelemetryStoreError,
    build_tracer_provider,
)

pytestmark = pytest.mark.skipif(
    os.getenv("AGENTOSTAT_LOCAL_STACK") != "1", reason="Requires isolated local Compose stack"
)


async def test_postgres_bootstrap_and_versioned_search() -> None:
    db = PgVectorHybridRetriever(f"postgresql://agentostat:agentostat@{address(5432)}/agentostat")
    try:
        await asyncio.gather(db.initialize(), db.initialize())
        for _ in range(2):
            await db.upsert_chunks(default_policy_corpus())
        active = await db.search("refunds")
        assert [c.citation_id for c, _ in active] == ["pol-refund@v2"]
        audit = await db.search("refunds", include_superseded=True)
        assert {c.citation_id for c, _ in audit} == {"pol-refund@v1", "pol-refund@v2"}
        assert await db.search("quasar") == []
    finally:
        await db.aclose()


async def test_redacted_collector_round_trip() -> None:
    async with httpx.AsyncClient(trust_env=False, timeout=2) as client, asyncio.timeout(90):
        while True:
            try:
                response = await client.get(f"http://{address(4000)}/health/liveliness")
            except httpx.TransportError:
                await asyncio.sleep(1)
                continue
            if response.status_code not in (502, 503, 504):
                response.raise_for_status()
                break
            await asyncio.sleep(1)
    cfg = Settings(otel_exporter_otlp_endpoint=f"http://{address(4318)}")
    conversation = str(uuid4())
    provider = build_tracer_provider(settings=cfg)
    with provider.get_tracer("test").start_as_current_span("retrieval") as span:
        span.set_attributes(
            {
                "tenant.id": "sandbox",
                "gen_ai.conversation.id": conversation,
                "gen_ai.operation.name": "retrieval",
                "password": "synthetic-secret",
                "gen_ai.retrieval.query.text": "test@example.com",
            }
        )
    await asyncio.to_thread(provider.shutdown)
    adapter = PhoenixTelemetryAdapter(f"http://{address(6006)}")
    try:
        for _ in range(20):
            now = datetime.now(UTC)
            try:
                sessions = await adapter.fetch_trajectories(
                    start_time=now - timedelta(minutes=2), end_time=now
                )
            except TelemetryStoreError as exc:
                # A fresh Phoenix project appears only after the collector's first batch.
                cause = exc.__cause__
                if (
                    not isinstance(cause, httpx.HTTPStatusError)
                    or cause.response.status_code != 404
                ):
                    raise
                await asyncio.sleep(0.5)
                continue
            for session in sessions:
                if session.conversation_id == conversation:
                    assert session.tenant_id == "sandbox"
                    attrs = session.retrieval_spans()[0].attributes
                    assert attrs["password"] == "****"
                    assert attrs["gen_ai.retrieval.query.text"] == "****"
                    return
            await asyncio.sleep(0.5)
        pytest.fail("No matching Phoenix span")
    finally:
        await adapter.aclose()


async def test_ambient_agent_finds_a_problem_through_collector_and_phoenix(tmp_path: Path) -> None:
    service = "ambient-" + uuid4().hex[:8]
    with Observer(
        service, revision="r1", environment="test", endpoint=f"http://{address(4318)}"
    ) as observer:
        for _ in range(2):
            with observer.run("assistant"):
                with observer.retrieval("kb") as search:
                    search.documents([])
                with observer.model("fixture-1") as call:
                    call.usage(10, 5)
                    call.finish("stop")
    config = AmbientConfig.model_validate(
        {
            "root": tmp_path,
            "source": {"kind": "phoenix", "project": "agentostat", "settle_seconds": 1},
        }
    )
    store = Store(tmp_path / "state.sqlite3")
    adapter = PhoenixTelemetryAdapter(f"http://{address(6006)}", config.source.project)
    agent = Agent(config, store, poller=Poller(config, store, adapter))
    try:
        for _ in range(60):
            await agent.tick()
            found = [i for i in store.incidents("open") if i.service == service]
            if found and found[0].occurrences == 2:
                break
            await asyncio.sleep(0.5)
        else:
            pytest.fail("The incident never appeared")
    finally:
        await adapter.aclose()
    assert [(i.detector, i.subject, i.revision) for i in found] == [
        ("empty_retrieval", "retrieval:kb", "r1")
    ]


@pytest.fixture
async def mcp_url() -> AsyncIterator[str]:
    app = create_cx_mcp_server().http_app(path="/mcp")
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", ws="none"))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            for _ in range(100):
                if server.started:
                    break
                await asyncio.sleep(0.05)
            assert server.started
            yield f"http://127.0.0.1:{port}/mcp"
        finally:
            server.should_exit = True
            await task


def _start_fixture_worker(url: str, queue: str) -> None:
    async def serve() -> None:
        client = await Client.connect(address(7233))
        async with _fixture_gate() as gate:
            worker = build_cx_worker(client, builder=_builder(url, gate), task_queue=queue)
            await worker.run()

    asyncio.run(serve())


def _fixture_gate() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url="http://test", transport=httpx.MockTransport(lambda r: httpx.Response(503))
    )


def _builder(mcp_url: str, gate: httpx.AsyncClient) -> Any:
    model = TestModel(
        custom_output_args={
            "requires_refund": True,
            "order_id": "O-7790",
            "amount_str": "450.00",
        }
    )
    return build_cx_graph(planner_model=model, sidecar_client=gate, mcp_transport=mcp_url)


async def test_temporal_worker_handoff(mcp_url: str) -> None:
    client = await Client.connect(address(7233))
    initial: CXAgentState = {
        "context": {
            "tenant_id": "sandbox",
            "conversation_id": str(uuid4()),
            "agent_revision": "test",
            "kb_version": "v1",
            "user_context": {
                "user_id": "user-7",
                "authenticated": True,
                "owned_resource_ids": ["O-7790"],
            },
        },
        "tool_call_id": "refund",
        "user_message": "Refund $450 on O-7790",
    }
    queue = f"{CX_TASK_QUEUE}-{uuid4()}"
    worker = multiprocessing.get_context("spawn").Process(
        target=_start_fixture_worker, args=(mcp_url, queue)
    )
    worker.start()
    try:
        handle = await client.start_workflow(
            CXSupportWorkflow.run,
            initial,
            id=str(uuid4()),
            task_queue=queue,
            execution_timeout=timedelta(minutes=2),
        )
        async with asyncio.timeout(45):
            for _ in range(100):
                pending = await handle.query(CXSupportWorkflow.pending_approval)
                if pending:
                    break
                await asyncio.sleep(0.2)
            assert pending is not None
            assert pending["draft"]["amount_str"] == "450.00"

        assert worker.is_alive()
    finally:
        if worker.is_alive():
            worker.kill()
        await asyncio.to_thread(worker.join, 10)
        assert not worker.is_alive()
        worker.close()

    async with _fixture_gate() as gate:
        async with build_cx_worker(client, builder=_builder(mcp_url, gate), task_queue=queue):
            await handle.signal(CXSupportWorkflow.submit_approval, True)
            async with asyncio.timeout(25):
                result = await handle.result()
            assert result["human_approved"] is True
            assert result["tool_result"] is not None
            assert result["tool_result"]["refunded_amount"] == "450.00"
