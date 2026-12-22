"""Offline unit tests for Phase 4 OTel gen_ai.* helpers, trace stores, and prompt registries."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from quality_engine.schemas import (
    InteractionContext,
    RetrievalEvent,
    RetrievedDocument,
    ToolExecutionEvent,
    UserContext,
)
from quality_engine.telemetry import (
    GitSnapshotPromptAdapter,
    LangfusePromptAdapter,
    LangfuseTelemetryAdapter,
    PhoenixTelemetryAdapter,
    PromptRegistryError,
    build_tracer_provider,
    normalize_readable_spans,
    record_retrieval_span,
    record_tool_span,
)


def _seed_file(root: Path, relative_path: str, content: str) -> Path:
    """Create a test file inside pytest's tmp_path (kept sync for Ruff ASYNC240)."""
    target = root / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def test_otel_spans_respect_privacy_and_normalize_trajectories() -> None:
    exporter = InMemorySpanExporter()
    provider = build_tracer_provider("agentostat-test", exporter=exporter)
    tracer = provider.get_tracer(__name__)

    ctx = InteractionContext(
        tenant_id="t1",
        conversation_id="conv-77",
        user_context=UserContext(user_id="u1", authenticated=True),
        agent_revision="sha-v1",
        kb_version="kb-v3",
    )
    # Default capture_content=False must omit raw query text and document contents.
    record_retrieval_span(
        tracer,
        ctx,
        RetrievalEvent(
            query_text="secret customer query",
            top_k=3,
            data_source_id="pgvector",
            documents=[RetrievedDocument(doc_id="pol-1", chunk_id="c1", version="v3", score=0.92)],
        ),
        capture_content=False,
    )
    record_tool_span(
        tracer,
        ctx,
        ToolExecutionEvent(
            tool_call_id="call-1",
            tool_name="process_refund",
            tool_type="mcp",
            arguments={"amount": 49.95},
            latency_ms=15.0,
            status="error",
            error_type="timeout",
        ),
        capture_content=True,
    )

    trajectories = normalize_readable_spans(exporter.get_finished_spans())
    assert len(trajectories) == 1
    traj = trajectories[0]
    assert traj.conversation_id == "conv-77"
    assert traj.agent_revision == "sha-v1"
    assert traj.kb_version == "kb-v3"

    retrieval = traj.retrieval_spans()[0]
    assert "gen_ai.retrieval.query.text" not in retrieval.attributes
    assert "gen_ai.retrieval.documents" not in retrieval.attributes

    tool = traj.tool_spans()[0]
    assert tool.attributes["gen_ai.tool.call.arguments"] == '{"amount": 49.95}'
    assert len(traj.error_spans()) == 1


async def test_phoenix_adapter_normalizes_openinference_and_sorts_spans() -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "name": "execute_tool process_refund",
                        "context": {"trace_id": "t1", "span_id": "s2"},
                        "start_time": "2026-12-07T10:00:05Z",
                        "end_time": "2026-12-07T10:00:06Z",
                        "status_code": "OK",
                        "span_kind": "TOOL",
                        "attributes": {"session.id": "conv-1", "agent.revision": "sha-2"},
                    },
                    {
                        "name": "retrieval",
                        "context": {"trace_id": "t1", "span_id": "s1"},
                        "start_time": "2026-12-07T10:00:01Z",
                        "end_time": "2026-12-07T10:00:02Z",
                        "status_code": "OK",
                        "span_kind": "RETRIEVER",
                        "attributes": {"gen_ai.conversation.id": "conv-1", "kb.version": "kb-2"},
                    },
                ]
            },
        )

    client = httpx.AsyncClient(base_url="http://phoenix", transport=httpx.MockTransport(handler))
    adapter = PhoenixTelemetryAdapter("http://phoenix", http_client=client)
    now = datetime.now(UTC)
    trajectories = await adapter.fetch_trajectories(
        start_time=now - timedelta(hours=1),
        end_time=now,
    )
    assert len(trajectories) == 1
    traj = trajectories[0]
    assert [s.span_id for s in traj.spans] == ["s1", "s2"]
    assert len(traj.retrieval_spans()) == 1
    assert len(traj.tool_spans()) == 1


async def test_langfuse_adapter_queries_v2_observations_and_maps_types() -> None:
    seen_url: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_url.append(str(req.url))
        assert req.headers["authorization"].startswith("Basic ")
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "obs-1",
                        "traceId": "t9",
                        "type": "TOOL",
                        "name": "execute_tool modify_subscription",
                        "sessionId": "conv-9",
                        "startTime": "2026-12-07T10:00:00Z",
                        "endTime": "2026-12-07T10:00:02Z",
                        "level": "ERROR",
                        "promptName": "support-agent",
                        "promptVersion": 4,
                        "metadata": {"agent.revision": "sha-9", "kb.version": "kb-9"},
                    }
                ]
            },
        )

    client = httpx.AsyncClient(
        base_url="http://langfuse",
        auth=("pk-test", "sk-test"),
        transport=httpx.MockTransport(handler),
    )
    adapter = LangfuseTelemetryAdapter("http://langfuse", "pk-test", "sk-test", http_client=client)
    now = datetime.now(UTC)
    trajectories = await adapter.fetch_trajectories(
        start_time=now - timedelta(hours=1),
        end_time=now,
    )
    assert "/api/public/v2/observations" in seen_url[0]
    assert "fields=core" in seen_url[0]
    traj = trajectories[0]
    assert traj.conversation_id == "conv-9"
    assert len(traj.tool_spans()) == 1
    assert len(traj.error_spans()) == 1
    assert traj.spans[0].attributes["prompt.name"] == "support-agent"


async def test_git_snapshot_adapter_anchors_staging_and_traversal_guard(tmp_path: Path) -> None:
    live_file = _seed_file(tmp_path, "prompts/refund.md", "Line 1\nLine 2\nLine 3\n")
    adapter = GitSnapshotPromptAdapter(tmp_path, revision="sha-123")

    prompt = await adapter.get_prompt("prompts/refund.md")
    assert prompt.to_otel_attributes()["prompt.version"] == "sha-123"
    assert adapter.read_anchor("prompts/refund.md:1-2") == "Line 1\nLine 2"

    # Staging writes to .staging/ and never mutates the live prompt file.
    staged = await adapter.publish_staging("prompts/refund.md", "Improved prompt")
    assert staged.label == "staging"
    assert live_file.read_text(encoding="utf-8") == "Line 1\nLine 2\nLine 3\n"

    with pytest.raises(PromptRegistryError, match="out of bounds"):
        adapter.read_anchor("prompts/refund.md:1-10")

    with pytest.raises(PromptRegistryError, match="escapes snapshot root"):
        adapter.read_anchor("../outside.txt:1-1")


async def test_langfuse_prompt_adapter_ttl_cache_fallback_and_staging(tmp_path: Path) -> None:
    _seed_file(tmp_path, "fallback.md", "Local fallback instructions")
    fallback = GitSnapshotPromptAdapter(tmp_path, revision="sha-fallback")
    calls = 0
    staged_payloads: list[dict[str, object]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if req.method == "POST":
            staged_payloads.append(json.loads(req.content.decode("utf-8")))
            return httpx.Response(200, json={"name": "refund-agent", "version": 5})
        if req.url.path.endswith("/fallback.md"):
            return httpx.Response(503, text="langfuse outage")
        return httpx.Response(
            200,
            json={"name": "refund-agent", "version": 4, "prompt": "Preserve exact cents."},
        )

    client = httpx.AsyncClient(
        base_url="http://langfuse",
        auth=("pk", "sk"),
        transport=httpx.MockTransport(handler),
    )
    adapter = LangfusePromptAdapter(
        "http://langfuse",
        "pk",
        "sk",
        cache_ttl_seconds=60.0,
        fallback=fallback,
        http_client=client,
    )

    p1 = await adapter.get_prompt("refund-agent")
    p2 = await adapter.get_prompt("refund-agent")
    assert p1.version == "4"
    assert p2.content == "Preserve exact cents."
    assert calls == 1  # Second read served cleanly from client-side TTL cache.

    # Outage on uncached prompt must degrade gracefully to local Git snapshot.
    fb = await adapter.get_prompt("fallback.md")
    assert fb.content == "Local fallback instructions"

    # GEPA publishing must label strictly as `staging` (never `production`).
    staged = await adapter.publish_staging("refund-agent", "Preserve exact cents always.")
    assert staged.version == "5"
    assert staged_payloads[0]["labels"] == ["staging"]


def test_grouping_separates_runs_and_unknown_revisions() -> None:
    from quality_engine.telemetry.otel import NormalizedSpan, group_spans

    def span(run: str, project: str, rev: str) -> NormalizedSpan:
        return NormalizedSpan(
            trace_id="t",
            span_id=run + rev,
            name="event",
            start_time_ns=1,
            end_time_ns=2,
            attributes={
                "tenant.id": "a",
                "agentostat.run.id": run,
                "agentostat.project.id": project,
                "agent.revision": rev,
            },
        )

    groups = group_spans(
        [
            ("c", s)
            for s in [
                span("one", "p", "v1"),
                span("one", "p", ""),
                span("two", "p", "v2"),
                span("one", "q", "v1"),
            ]
        ]
    )
    assert [(g.run_id, g.project_id, g.agent_revision) for g in groups] == [
        ("one", "p", None),
        ("two", "p", "v2"),
        ("one", "q", "v1"),
    ]


def test_session_trajectory_completeness_and_orphan_detection() -> None:
    from quality_engine.telemetry.otel import NormalizedSpan, SessionTrajectory

    root = NormalizedSpan(
        trace_id="t1",
        span_id="s1",
        parent_span_id=None,
        name="root",
        start_time_ns=1,
        end_time_ns=5,
    )
    child = NormalizedSpan(
        trace_id="t1",
        span_id="s2",
        parent_span_id="s1",
        name="child",
        start_time_ns=2,
        end_time_ns=4,
    )
    orphan = NormalizedSpan(
        trace_id="t1",
        span_id="s3",
        parent_span_id="missing_parent",
        name="orphan",
        start_time_ns=3,
        end_time_ns=4,
    )
    complete = SessionTrajectory(conversation_id="c1", spans=[root, child])
    assert complete.is_trace_complete is True and complete.orphan_span_ids() == []

    incomplete = SessionTrajectory(conversation_id="c1", spans=[root, child, orphan])
    assert incomplete.is_trace_complete is False and incomplete.orphan_span_ids() == ["s3"]

    no_root = SessionTrajectory(conversation_id="c1", spans=[child])
    assert no_root.is_trace_complete is False and no_root.orphan_span_ids() == ["s2"]

    foreign = child.model_copy(update={"trace_id": "t2"})
    assert SessionTrajectory(conversation_id="c", spans=[root, foreign]).orphan_span_ids() == ["s2"]
    for broken in [
        [root, root],
        [root, foreign],
        [root, child.model_copy(update={"parent_span_id": None})],
        [
            root,
            child.model_copy(update={"parent_span_id": "s3"}),
            orphan.model_copy(update={"parent_span_id": "s2"}),
        ],
    ]:
        assert not SessionTrajectory(conversation_id="c", spans=broken).is_trace_complete
    assert SessionTrajectory(
        conversation_id="c",
        spans=[root, child, foreign, root.model_copy(update={"trace_id": "t2"})],
    ).is_trace_complete
