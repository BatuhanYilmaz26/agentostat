"""Canonical AQuA Outer Loop schemas: findings, verified clusters, insights, and RCA."""

import re
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

_CODE_ANCHOR_RE = re.compile(r"^[^:\s]+:(\d+)-(\d+)$")
_KB_ANCHOR_RE = re.compile(r"^[A-Za-z0-9._/-]+@[A-Za-z0-9._-]+$")
_SPAN_ANCHOR_RE = re.compile(r"^span:[A-Za-z0-9._-]+$")


class InsightStatus(StrEnum):
    """Deduplicated Insight lifecycle across scheduled AQuA sweeps."""

    NEW = "NEW"
    RECURRING = "RECURRING"
    RESOLVED = "RESOLVED"


class InsightCategory(StrEnum):
    """Domain-agnostic failure taxonomy shared by Stage 2 Review and Stage 5 Insights."""

    TOOL_DEFECT = "tool_defect"
    RAG_HALLUCINATION = "rag_hallucination"
    RETRIEVAL_MISS = "retrieval_miss"
    POLICY_VIOLATION = "policy_violation"
    HANDOFF_DROP = "handoff_drop"
    PROMPT_INJECTION = "prompt_injection"


class InsightSeverity(StrEnum):
    """Operational severity used to prioritize human triage and GEPA harvesting."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class FaultLayer(StrEnum):
    """Root-cause layer isolated by Stage 6 RCA so fixes target the right artifact."""

    PROMPT_INSTRUCTION = "prompt_instruction"
    TOOL_SCHEMA = "tool_schema"
    RETRIEVER_CONFIG = "retriever_config"
    KB_CONTENT = "kb_content"
    UPSTREAM_API = "upstream_api"


class SessionFinding(BaseModel):
    """Stage 2 structured `actual` vs. `expected` defect scoped to one span or turn."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, str_strip_whitespace=True, allow_inf_nan=False
    )

    finding_id: str = Field(min_length=1)
    conversation_id: str = Field(min_length=1)
    span_id: str = Field(min_length=1)
    category: InsightCategory
    actual: str = Field(min_length=1)
    expected: str = Field(min_length=1)
    evidence_quote: str = Field(min_length=1)
    sub_agent_name: str | None = None


class VerifiedCluster(BaseModel):
    """Stage 4 cluster confirmed against 1-3 raw transcripts (anti-false-positive gate)."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, str_strip_whitespace=True, allow_inf_nan=False
    )

    cluster_id: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    category: InsightCategory
    finding_ids: list[str] = Field(min_length=1)
    # Bounds Stage 4 verification to at least 1 and at most 3 full raw transcripts.
    verified_sample_traces: list[str] = Field(min_length=1, max_length=3)
    verifier_notes: str = Field(min_length=1)


class RCARecord(BaseModel):
    """Stage 6 read-only, revision-anchored root-cause analysis record."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, str_strip_whitespace=True, allow_inf_nan=False
    )

    snapshot_revision: str = Field(min_length=1)
    kb_version: str = Field(min_length=1)
    fault_layer: FaultLayer
    anchor: str = Field(min_length=1)
    mechanism: str = Field(min_length=1)
    proposed_diff: str | None = None
    # Hard safety invariant: RCA outputs are always unverified until tested in CI.
    verified: Literal[False] = False

    @field_validator("anchor")
    @classmethod
    def validate_anchor_syntax(cls, value: str) -> str:
        """Require `<path>:<start>-<end>`, `<kb_doc_id>@<version>`, or `span:<id>`."""
        anchor = value.strip()
        code_match = _CODE_ANCHOR_RE.match(anchor)
        if code_match:
            start_line, end_line = int(code_match.group(1)), int(code_match.group(2))
            if start_line < 1 or end_line < start_line:
                raise ValueError(f"Invalid line range in code anchor '{anchor}'.")
            return anchor
        if _KB_ANCHOR_RE.match(anchor) or _SPAN_ANCHOR_RE.match(anchor):
            return anchor
        raise ValueError(
            f"Anchor '{anchor}' must match '<path>:<start>-<end>', '<doc_id>@<version>', "
            "or 'span:<span_id>'."
        )

    @model_validator(mode="after")
    def validate_layer_constraints(self) -> Self:
        """Enforce AQuA RCA rules: no fabricated code diffs for KB or upstream API faults."""
        if self.fault_layer == FaultLayer.KB_CONTENT:
            if not _KB_ANCHOR_RE.match(self.anchor):
                raise ValueError("KB content faults must cite a '<kb_doc_id>@<version>' anchor.")
            if self.proposed_diff is not None:
                raise ValueError("KB content faults must not propose a code diff.")
        elif self.fault_layer == FaultLayer.UPSTREAM_API:
            if not _SPAN_ANCHOR_RE.fullmatch(self.anchor) or self.proposed_diff is not None:
                raise ValueError("Upstream faults require a span anchor and no diff.")
        elif not _CODE_ANCHOR_RE.fullmatch(self.anchor):
            raise ValueError("Code and prompt faults require a line range.")
        return self


class QualityInsight(BaseModel):
    """Stage 5 deduplicated production quality issue tracked across deployments."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, str_strip_whitespace=True, allow_inf_nan=False
    )

    insight_id: str = Field(min_length=1)
    status: InsightStatus = InsightStatus.NEW
    category: InsightCategory
    severity: InsightSeverity
    summary: str = Field(min_length=1)
    occurrences: int = Field(default=1, ge=1)
    agent_revision: str = Field(min_length=1)
    kb_version: str = Field(min_length=1)
    verified_sample_traces: list[str] = Field(min_length=1, max_length=3)
    fault_layer: FaultLayer | None = None
    rca_record: RCARecord | None = None
    first_seen_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    last_seen_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))

    @model_validator(mode="after")
    def validate_timestamps(self) -> Self:
        """Ensure `last_seen_at` never precedes `first_seen_at`."""
        if self.rca_record and (
            self.rca_record.snapshot_revision != self.agent_revision
            or self.rca_record.kb_version != self.kb_version
            or self.fault_layer not in (None, self.rca_record.fault_layer)
        ):
            raise ValueError("RCA must match the insight revision, KB and fault layer.")
        if self.last_seen_at < self.first_seen_at:
            raise ValueError("last_seen_at cannot be earlier than first_seen_at.")
        return self

    def is_stale_for_resolution(
        self,
        now: datetime | None = None,
        resolve_after_days: int = 14,
    ) -> bool:
        """Return True once unseen for 14+ days (AQuA auto-RESOLVED rule)."""
        current = now or datetime.now(UTC)
        return (current - self.last_seen_at) >= timedelta(days=resolve_after_days)
