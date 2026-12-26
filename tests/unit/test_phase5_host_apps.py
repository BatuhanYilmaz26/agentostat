"""Cross the actual ASGI, LangGraph, typed model, MCP and OTel boundaries offline."""

import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp.client import Client
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic_ai import Agent as PydanticAgent
from pydantic_ai import InstrumentationSettings
from pydantic_ai.capabilities import Instrumentation
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel

from examples.cx_agent_langgraph_temporal.graph import build_cx_graph
from examples.cx_agent_langgraph_temporal.mcp_tools import SandboxState, create_cx_mcp_server
from examples.evaluate import evaluate
from examples.rag_service_pydantic_ai import create_rag_app
from quality_engine.ambient.agent import Agent
from quality_engine.ambient.config import AmbientConfig
from quality_engine.ambient.sources import LocalExporter
from quality_engine.ambient.store import Store
from quality_engine.decision_plane import DecisionClient, create_decision_app
from quality_engine.telemetry import build_tracer_provider, normalize_readable_spans

CONTEXT = {
    "tenant_id": "sandbox",
    "conversation_id": "turn",
    "agent_revision": "r1",
    "kb_version": "kb1",
    "user_context": {
        "user_id": "user-7",
        "authenticated": True,
        "owned_resource_ids": ["O-7781", "O-7790", "O-9001"],
    },
}


@asynccontextmanager
async def sidecar(mode: str) -> AsyncGenerator[httpx.AsyncClient, None]:
    def gateway(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/decisions"
        assert request.headers["traceparent"].startswith("00-")
        payload = json.loads(request.content)
        answers: list[dict[str, Any]] = []
        for q in payload["questions"]:
            answer = {"name": q["name"], "type": q["type"]}
            if q["type"] == "choice":
                answer.update(
                    choice="run",
                    confidence=1,
                    probabilities=[
                        {"value": item["value"], "probability": int(item["value"] == "run")}
                        for item in q["choices"]
                    ],
                )
            elif q["type"] == "score":
                answer.update(
                    score=0,
                    confidence=1,
                    probabilities=[
                        {"label": item["label"], "probability": int(item["label"] == "calm")}
                        for item in q["levels"]
                    ],
                )
            else:
                answer["probability"] = {"block": 1, "review": 0.5}.get(mode, 0)
            answers.append(answer)
        if mode == "partial":
            answers.pop()
        return httpx.Response(200, json={"model": "fixture-v1", "answers": answers})

    async with httpx.AsyncClient(
        base_url="http://gateway", transport=httpx.MockTransport(gateway)
    ) as remote:
        client = DecisionClient("http://gateway", "fixture", http_client=remote)
        app = create_decision_app(client=client)
        async with httpx.AsyncClient(
            base_url="http://gate", transport=httpx.ASGITransport(app=app)
        ) as gate:
            yield gate


@pytest.mark.parametrize(
    ("mode", "citation", "reason"),
    [
        ("allow", "pol-refund@v2", None),
        ("allow", "pol-refund@v1", "invalid_citations"),
        ("allow", "", "missing_citations"),
        ("review", "", "rag_sufficiency_gate:review"),
        ("partial", "", "rag_sufficiency_gate:fallback_error"),
        ("block", "", "rag_sufficiency_gate:block"),
    ],
)
async def test_policy_query(mode: str, citation: str, reason: str | None) -> None:
    spans = InMemorySpanExporter()
    provider = build_tracer_provider(exporter=spans)
    model = TestModel(
        custom_output_args={"answer": "30 days", "citations": [citation] if citation else []}
    )
    async with sidecar(mode) as gate:
        app = create_rag_app(
            rag_model=model, sidecar_client=gate, tracer=provider.get_tracer("test")
        )
        async with httpx.AsyncClient(
            base_url="http://rag", transport=httpx.ASGITransport(app=app)
        ) as http:
            response = await http.post(
                "/v1/rag/query",
                json={
                    "context": CONTEXT,
                    "query": "refunds within 30 days",
                    "include_superseded": True,
                },
            )
    provider.shutdown()
    assert response.status_code == 200
    output = response.json()
    assert output["answer"]["abstain_reason"] == reason
    assert output["answer"]["abstained"] is (reason is not None)
    assert all(
        doc["version"] != "v1"
        for doc in output["retrieval"]["documents"]
        if doc["doc_id"] == "pol-refund"
    )
    (session,) = normalize_readable_spans(spans.get_finished_spans())
    assert len(session.retrieval_spans()) == 1
    assert "gen_ai.retrieval.query.text" not in session.retrieval_spans()[0].attributes
    assert bool(session.error_spans()) is (mode == "partial")
    assert any(s.operation_name == "chat" for s in session.spans) is (mode == "allow")


@pytest.mark.parametrize(
    ("order", "amount", "mode", "resume", "expected"),
    [
        ("O-7781", "49.95", "allow", None, "49.95"),
        ("O-7790", "450.00", "allow", True, "450.00"),
        ("O-7790", "450.00", "allow", "false", "0.00"),
        ("O-7781", "49.95", "block", None, "0.00"),
        ("O-7781", "49.95", "partial", False, "0.00"),
        ("O-9001", "89.50", "allow", None, "0.00"),
        ("O-7781", "49.951", "allow", None, "0.00"),
    ],
)
async def test_refund_graph(
    order: str, amount: str, mode: str, resume: bool | str | None, expected: str
) -> None:
    store = SandboxState()
    spans = InMemorySpanExporter()
    provider = build_tracer_provider(exporter=spans)
    model = TestModel(
        custom_output_args={"requires_refund": True, "amount_str": amount, "order_id": order}
    )
    async with sidecar(mode) as gate:
        graph = build_cx_graph(
            planner_model=model,
            sidecar_client=gate,
            mcp_transport=create_cx_mcp_server(store),
            tracer=provider.get_tracer("graph"),
        ).compile(checkpointer=InMemorySaver())
        config = {"configurable": {"thread_id": "test"}}
        result = await graph.ainvoke(
            {
                "context": CONTEXT,
                "tool_call_id": "t1",
                "user_message": f"Refund ${amount} on {order}",
                "human_approved": True,
                "tool_result": {"ok": True},
            },
            config,
        )
        assert bool(result.get("__interrupt__")) is (resume is not None)
        if resume is not None:
            assert not store.idempotency_ledger
            result = await graph.ainvoke(Command(resume=resume), config)
    provider.shutdown()
    assert store.orders[order]["refunded"] == expected
    tools = [
        s.attributes["gen_ai.tool.name"]
        for session in normalize_readable_spans(spans.get_finished_spans())
        for s in session.tool_spans()
    ]
    if expected != "0.00":
        assert tools == ["check_order_status", "process_refund"]
        assert expected in result["final_response"]
    else:
        assert "process_refund" not in tools
        assert "processed" not in result["final_response"]


async def test_sandbox_replay_and_conflicting_reuse() -> None:
    store = SandboxState()
    payload = {
        "order_id": "O-7781",
        "amount_str": "10.01",
        "reason": "return",
        "user_id": "user-7",
        "conversation_id": "c",
        "tool_call_id": "a",
    }
    async with Client(create_cx_mcp_server(store)) as client:
        for replay in (False, True):
            result = await client.call_tool("process_refund", payload)
            assert result.data["idempotent_replay"] is replay
        conflict = await client.call_tool("process_refund", {**payload, "amount_str": "12.01"})
        assert conflict.data["error"] == "idempotency_conflict"
        for value in ("NaN", "-1", "1.009", "1E1", "0"):
            bad = await client.call_tool("process_refund", {**payload, "amount_str": value})
            assert not bad.data["ok"]
        store.orders["O-7781"]["days_since_delivery"] = 31
        stale = await client.call_tool("process_refund", {**payload, "tool_call_id": "b"})
        assert stale.data["error"] == "order_ineligible"
    assert store.orders["O-7781"]["refunded"] == "10.01"


async def test_retrieval_regressions() -> None:
    report = await evaluate()
    for metrics in report.values():
        assert isinstance(metrics, dict)
        assert metrics["failures"] == []


async def test_ranker_comparison() -> None:
    from examples.evaluate import CASES, ranked
    from examples.rag_service_pydantic_ai.retriever import default_policy_corpus

    report = await evaluate(compare_all=True)
    assert set(report) == {"lexical", "hybrid", "vector", "reranked"}
    assert len({r["snapshot"] for r in report.values()}) == 1
    for metrics in report.values():
        assert metrics["eligible_documents"] == 4 and metrics["required_documents"] == 10
        rankings = metrics["rankings"]
        assert isinstance(rankings, list) and len(rankings) == len(CASES)
        assert all(len(ids) <= 2 and "pol-refund@v1" not in ids for ids in rankings)
    assert ranked("vector", "", default_policy_corpus()) == []
    corpus = [c for c in default_policy_corpus() if c.status == "active"]
    assert ranked("reranked", "payment card numbers", corpus)[0].doc_id == "pol-privacy"


async def test_ambient_agent_finds_a_gate_outage_in_the_unmodified_rag_service(
    tmp_path: Path,
) -> None:
    config = AmbientConfig.model_validate({"root": tmp_path, "source": {"settle_seconds": 0}})
    store = Store(tmp_path / "state.sqlite3")
    provider = build_tracer_provider("policy-rag", exporter=LocalExporter(store))

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    async with httpx.AsyncClient(
        base_url="http://gate", transport=httpx.MockTransport(refuse)
    ) as gate:
        app = create_rag_app(
            rag_model=TestModel(), sidecar_client=gate, tracer=provider.get_tracer("test")
        )
        async with httpx.AsyncClient(
            base_url="http://rag", transport=httpx.ASGITransport(app=app)
        ) as http:
            for query in ("refunds within 30 days", "quasar"):
                body = {"context": CONTEXT, "query": query}
                assert (await http.post("/v1/rag/query", json=body)).is_success
    provider.shutdown()
    await Agent(config, store).tick()
    # The second question finds nothing and the service abstains, which is correct behaviour.
    assert store.totals()["runs"] == 2
    assert [(i.detector, i.evidence["error"], i.occurrences) for i in store.incidents()] == [
        ("operation_failed", "ConnectError", 1)
    ]


async def test_ambient_agent_reads_pydantic_ai_telemetry_without_storing_text(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "state" / "state.sqlite3")
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(LocalExporter(store)))
    telemetry = Instrumentation(settings=InstrumentationSettings(tracer_provider=provider))

    def repeat(messages: list[ModelMessage], _: AgentInfo) -> ModelResponse:
        if sum(isinstance(m, ModelResponse) for m in messages) < 3:
            return ModelResponse(parts=[ToolCallPart("search", {"q": "SECRET fees"})])
        return ModelResponse(parts=[TextPart("SECRET answer")], finish_reason="length")

    looping = PydanticAgent(FunctionModel(repeat, model_name="fn-1"), capabilities=[telemetry])

    @looping.tool_plain
    def search(q: str) -> str:
        return "SECRET result"

    def call(messages: list[ModelMessage], _: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("broken", {})])

    failing = PydanticAgent(FunctionModel(call, model_name="fn-1"), capabilities=[telemetry])

    @failing.tool_plain
    def broken() -> str:
        raise KeyError("SECRET")

    await looping.run("SECRET question")
    with pytest.raises(KeyError):
        await failing.run("x")
    provider.shutdown()
    config = AmbientConfig.model_validate({"root": tmp_path, "source": {"settle_seconds": 0}})
    await Agent(config, store).tick()
    assert {(i.detector, i.subject) for i in store.incidents()} == {
        ("operation_failed", "tool:broken"),
        ("tool_loop", "tool:search"),
        ("truncated_output", "model:fn-1"),
    }
    stored = b"".join(path.read_bytes() for path in (tmp_path / "state").iterdir())
    assert b"SECRET" not in stored
