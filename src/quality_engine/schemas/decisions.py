"""Canonical tool-call, tool-execution, and System 1 decision-gate schemas."""

from enum import StrEnum
from typing import Any, Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, field_validator


class RiskTier(StrEnum):
    """Blast-radius classification controlling gate thresholds and approval policy."""

    READ_ONLY = "read_only"
    REVERSIBLE_WRITE = "reversible_write"
    IRREVERSIBLE_FINANCIAL = "irreversible_financial"


class FailureSemantics(StrEnum):
    """Behavior when a System 1 decision gateway times out or returns 5xx."""

    FAIL_CLOSED = "fail_closed"
    FAIL_OPEN = "fail_open"
    LOGGING_ONLY = "logging_only"


class DecisionAction(StrEnum):
    """Final enforcement action returned by a Subsystem 1 decision gate."""

    ALLOW = "allow"
    REVIEW = "review"
    BLOCK = "block"
    ESCALATE = "escalate"
    LOG = "log"


def mutation_key(conversation_id: str, tool_call_id: str) -> str:
    """Encode separators so different ID pairs can never share a key."""
    if not conversation_id.strip() or not tool_call_id.strip():
        raise ValueError("Both mutation identifiers are required.")
    return f"{quote(conversation_id, safe='')}:{quote(tool_call_id, safe='')}"


class ToolCallProposal(BaseModel):
    """Proposed tool invocation inspected by Subsystem 1 before execution."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, str_strip_whitespace=True, allow_inf_nan=False
    )

    tool_call_id: str = Field(min_length=1)
    tool_name: str = Field(min_length=1)
    tool_type: Literal["function", "extension", "datastore", "mcp"] = "function"
    arguments: dict[str, Any] = Field(default_factory=dict)
    risk_tier: RiskTier = RiskTier.READ_ONLY

    def idempotency_key(self, conversation_id: str) -> str:
        """Deterministic key `(conversation_id, tool_call_id)` preventing duplicate mutations."""
        return mutation_key(conversation_id, self.tool_call_id)


class ToolExecutionEvent(BaseModel):
    """Completed or blocked tool-execution record mapped onto OTel `execute_tool` spans."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, str_strip_whitespace=True, allow_inf_nan=False
    )

    tool_call_id: str = Field(min_length=1)
    tool_name: str = Field(min_length=1)
    tool_type: Literal["function", "extension", "datastore", "mcp"] = "function"
    arguments: dict[str, Any] = Field(default_factory=dict)
    result: Any = None
    latency_ms: float = Field(ge=0.0)
    status: Literal["success", "error", "blocked", "pending_review"]
    risk_tier: RiskTier = RiskTier.READ_ONLY
    error_type: str | None = None

    def to_otel_attributes(self) -> dict[str, str]:
        """Export standard OpenTelemetry `gen_ai.execute_tool` span attributes."""
        attrs = {
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": self.tool_name,
            "gen_ai.tool.call.id": self.tool_call_id,
            "gen_ai.tool.type": self.tool_type,
        }
        if self.error_type is not None:
            attrs["error.type"] = self.error_type
        return attrs


class DecisionRecord(BaseModel):
    """Audit-grade record of one calibrated System 1 decision-gate evaluation."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, str_strip_whitespace=True, allow_inf_nan=False
    )

    decision_id: str = Field(min_length=1)
    gate_name: str = Field(min_length=1)
    model_pinned: str = Field(min_length=1)
    question_type: Literal["predicate", "noul", "choice", "score"]
    probabilities: dict[str, float] = Field(default_factory=dict)
    confidence: float = Field(ge=0.0, le=1.0)
    fallback: bool = False
    calibrated_threshold: float = Field(ge=0.0, le=1.0)
    action_taken: DecisionAction
    failure_semantics: FailureSemantics
    latency_ms: float = Field(ge=0.0)
    cost_usd: float | None = Field(default=None, ge=0.0)

    @field_validator("model_pinned")
    @classmethod
    def reject_mutable_model(cls, value: str) -> str:
        """Prevent mutable aliases from entering decision audit records."""
        normalized = value.strip().lower()
        if not normalized or normalized == "latest" or normalized.endswith(("-latest", ":latest")):
            raise ValueError(f"Mutable model alias '{value}' is not allowed in DecisionRecord.")
        return value.strip()

    @field_validator("probabilities")
    @classmethod
    def validate_probability_bounds(cls, value: dict[str, float]) -> dict[str, float]:
        """Ensure every reported option probability lies within [0.0, 1.0]."""
        for label, prob in value.items():
            if not 0.0 <= prob <= 1.0:
                raise ValueError(f"Probability for '{label}' must be in [0.0, 1.0], got {prob}.")
        return value
