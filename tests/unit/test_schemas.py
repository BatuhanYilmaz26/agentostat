"""Unit tests locking down Phase 1 config and Phase 2 canonical schema invariants."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr, ValidationError

from quality_engine.config import Settings
from quality_engine.schemas import (
    DecisionAction,
    DecisionRecord,
    FailureSemantics,
    FaultLayer,
    InsightCategory,
    InsightSeverity,
    InteractionContext,
    QualityInsight,
    RCARecord,
    RetrievalEvent,
    RetrievedDocument,
    RiskTier,
    ToolCallProposal,
    ToolExecutionEvent,
    UserContext,
)


@pytest.mark.parametrize("bad_model", ["latest", "typesafe/jev-latest", "perplexity/pplx:latest"])
def test_settings_rejects_mutable_decision_aliases(bad_model: str) -> None:
    with pytest.raises(ValidationError, match="Mutable model alias"):
        Settings(decision_gate_primary=bad_model)


def test_settings_requires_non_empty_langfuse_credentials() -> None:
    with pytest.raises(ValidationError, match="must all be non-empty"):
        Settings(
            telemetry_backend="langfuse",
            langfuse_base_url="https://cloud.langfuse.com",
            langfuse_public_key="pk-lf-123",
            langfuse_secret_key=SecretStr(""),
        )


def test_context_defaults_otel_export_and_immutability() -> None:
    user = UserContext(user_id="user-1")
    assert user.authenticated is False
    assert user.account_tier == "standard"

    ctx = InteractionContext(
        tenant_id="tenant-a",
        conversation_id="conv-42",
        user_context=user,
        agent_revision="sha-abc123",
        kb_version="kb-2026-12",
    )
    assert ctx.to_otel_attributes()["gen_ai.conversation.id"] == "conv-42"
    assert ctx.to_otel_attributes()["service.version"] == "sha-abc123"

    # Frozen models prevent accidental mutation across Temporal replay or OTel export.
    field_name = "tenant_id"
    with pytest.raises(ValidationError):
        setattr(ctx, field_name, "tenant-b")

    event = RetrievalEvent(
        query_text="refund window",
        top_k=3,
        data_source_id="pgvector-policies",
        documents=[RetrievedDocument(doc_id="pol-1", chunk_id="c1", version="v2", score=0.91)],
    )
    assert event.to_otel_documents() == [{"id": "pol-1@v2", "score": 0.91}]


def test_tool_idempotency_and_decision_record_guards() -> None:
    proposal = ToolCallProposal(
        tool_call_id="call-9",
        tool_name="process_refund",
        tool_type="mcp",
        risk_tier=RiskTier.IRREVERSIBLE_FINANCIAL,
    )
    assert proposal.idempotency_key("conv-42") == "conv-42:call-9"

    exec_event = ToolExecutionEvent(
        tool_call_id="call-9",
        tool_name="process_refund",
        tool_type="mcp",
        latency_ms=42.0,
        status="error",
        error_type="timeout",
    )
    assert exec_event.to_otel_attributes()["error.type"] == "timeout"

    with pytest.raises(ValidationError, match="must be in"):
        DecisionRecord(
            decision_id="dec-1",
            gate_name="refund_gate",
            model_pinned="typesafe/jev-1.14.0",
            question_type="predicate",
            probabilities={"yes": 1.2},
            confidence=0.9,
            calibrated_threshold=0.93,
            action_taken=DecisionAction.REVIEW,
            failure_semantics=FailureSemantics.FAIL_CLOSED,
            latency_ms=110.0,
        )


@pytest.mark.parametrize("bad_anchor", ["src/prompts.py:20-10", "src/prompts.py:0-5", "no-line"])
def test_rca_rejects_invalid_anchors(bad_anchor: str) -> None:
    with pytest.raises(ValidationError):
        RCARecord(
            snapshot_revision="sha-abc",
            kb_version="kb-v1",
            fault_layer=FaultLayer.PROMPT_INSTRUCTION,
            anchor=bad_anchor,
            mechanism="Missing instruction",
        )


def test_rca_enforces_read_only_and_layer_safety() -> None:
    # Simulate an LLM trying to mark its own RCA fix as verified.
    with pytest.raises(ValidationError):
        RCARecord.model_validate(
            {
                "snapshot_revision": "sha-abc",
                "kb_version": "kb-v1",
                "fault_layer": "prompt_instruction",
                "anchor": "src/prompts.py:10-20",
                "mechanism": "Missing rule",
                "verified": True,
            }
        )

    # KB content faults cannot propose a code diff.
    with pytest.raises(ValidationError, match="must not propose a code diff"):
        RCARecord(
            snapshot_revision="sha-abc",
            kb_version="kb-v1",
            fault_layer=FaultLayer.KB_CONTENT,
            anchor="pol-refund@v1",
            mechanism="Outdated refund window in policy doc",
            proposed_diff="+ hack prompt",
        )


def test_quality_insight_evidence_bounds_and_14_day_staleness() -> None:
    with pytest.raises(ValidationError):
        QualityInsight(
            insight_id="ins-empty",
            category=InsightCategory.TOOL_DEFECT,
            severity=InsightSeverity.HIGH,
            summary="No verified traces",
            agent_revision="sha-abc",
            kb_version="kb-v1",
            verified_sample_traces=[],
        )

    seen_at = datetime(2026, 12, 1, tzinfo=UTC)
    insight = QualityInsight(
        insight_id="ins-1",
        category=InsightCategory.RAG_HALLUCINATION,
        severity=InsightSeverity.MEDIUM,
        summary="Ungrounded shipping promise",
        agent_revision="sha-abc",
        kb_version="kb-v1",
        verified_sample_traces=["trace-1", "trace-2"],
        first_seen_at=seen_at,
        last_seen_at=seen_at,
    )
    assert insight.is_stale_for_resolution(now=seen_at + timedelta(days=13)) is False
    assert insight.is_stale_for_resolution(now=seen_at + timedelta(days=14)) is True
