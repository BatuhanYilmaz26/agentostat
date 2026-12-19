"""Three-band risk-scaled decision gates, temperature calibration, and failure semantics."""

import math
import uuid
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from quality_engine.decision_plane.client import ChoiceQuestion, DecisionAnswer
from quality_engine.schemas import (
    DecisionAction,
    DecisionRecord,
    FailureSemantics,
    RiskTier,
)

# Illustrative choice thresholds. Calibrate per deployment before relying on them.
DEFAULT_RISK_THRESHOLDS: dict[RiskTier, float] = {
    RiskTier.READ_ONLY: 0.67,
    RiskTier.REVERSIBLE_WRITE: 0.85,
    RiskTier.IRREVERSIBLE_FINANCIAL: 0.93,
}

_PROB_EPSILON = 1e-12


def apply_temperature_scaling(
    probabilities: dict[str, float],
    temperature: float = 1.0,
) -> dict[str, float]:
    """Recalibrate a discrete probability distribution via single-parameter temperature scaling."""
    if not math.isfinite(temperature) or temperature <= 0.0:
        raise ValueError(f"Temperature must be > 0.0, got {temperature}.")
    if any(not 0 <= p <= 1 for p in probabilities.values()) or not math.isclose(
        sum(probabilities.values()), 1.0, abs_tol=1e-4
    ):
        raise ValueError("Expected a normalized probability distribution.")
    if math.isclose(temperature, 1.0):
        return dict(probabilities)

    scaled_logits = {
        label: math.log(max(prob, _PROB_EPSILON)) for label, prob in probabilities.items()
    }
    max_logit = max(scaled_logits.values())
    exp_scores = {
        label: math.exp((logit - max_logit) / temperature) for label, logit in scaled_logits.items()
    }
    total = sum(exp_scores.values())
    return {label: score / total for label, score in exp_scores.items()}


def require_out_of_scope_choice(question: ChoiceQuestion) -> ChoiceQuestion:
    """Routing and gating classifiers must include `out_of_scope`."""
    values = {str(option.value) for option in question.choices}
    if "out_of_scope" not in values:
        raise ValueError(
            f"ChoiceQuestion '{question.name}' must include an explicit 'out_of_scope' option."
        )
    return question


class DecisionGatePolicy(BaseModel):
    """Per-gate calibration, threshold, and outage-fallback policy."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    gate_name: str = Field(min_length=1)
    risk_tier: RiskTier = RiskTier.READ_ONLY
    failure_semantics: FailureSemantics = FailureSemantics.FAIL_CLOSED
    high_threshold: float = Field(default=0.70, ge=0.0, le=1.0)
    low_threshold: float = Field(default=0.30, ge=0.0, le=1.0)
    temperature: float = Field(default=1.0, gt=0.0)
    positive_action: DecisionAction = DecisionAction.BLOCK

    @model_validator(mode="after")
    def validate_band_ordering(self) -> Self:
        """Ensure the uncertain band (low_threshold, high_threshold) is strictly ordered."""
        if (
            self.risk_tier != RiskTier.READ_ONLY
            and self.failure_semantics == FailureSemantics.FAIL_OPEN
        ):
            raise ValueError("Write policies cannot fail open.")
        if self.low_threshold >= self.high_threshold:
            raise ValueError(
                f"low_threshold ({self.low_threshold}) must be < "
                f"high_threshold ({self.high_threshold})."
            )
        return self

    @classmethod
    def for_risk_tier(
        cls,
        gate_name: str,
        risk_tier: RiskTier,
        *,
        failure_semantics: FailureSemantics | None = None,
        temperature: float = 1.0,
    ) -> Self:
        """Build a risk-scaled gate policy using the example thresholds."""
        default_failure = (
            FailureSemantics.FAIL_OPEN
            if risk_tier == RiskTier.READ_ONLY
            else FailureSemantics.FAIL_CLOSED
        )
        return cls(
            gate_name=gate_name,
            risk_tier=risk_tier,
            failure_semantics=failure_semantics or default_failure,
            high_threshold=DEFAULT_RISK_THRESHOLDS[risk_tier],
            low_threshold=0.30,
            temperature=temperature,
        )


def evaluate_predicate_gate(
    answer: DecisionAnswer,
    policy: DecisionGatePolicy,
    *,
    model_pinned: str,
    latency_ms: float,
    cost_usd: float | None = None,
) -> DecisionRecord:
    """Apply three-band thresholding to a calibrated `predicate` / `noul` answer."""
    if answer.type != "predicate":
        raise ValueError(f"Expected predicate answer, got '{answer.type}'.")

    calibrated = apply_temperature_scaling(answer.probabilities, policy.temperature)
    if calibrated.keys() != {"true", "false"}:
        raise ValueError("Expected both predicate probabilities.")
    p_true = calibrated["true"]

    if policy.failure_semantics == FailureSemantics.LOGGING_ONLY:
        action = DecisionAction.LOG
    elif p_true >= policy.high_threshold:
        action = policy.positive_action
    elif p_true <= policy.low_threshold:
        action = DecisionAction.ALLOW
    else:
        # Uncertain middle band (low_threshold, high_threshold) never guesses silently.
        action = DecisionAction.REVIEW

    return DecisionRecord(
        decision_id=f"dec-{uuid.uuid4().hex[:12]}",
        gate_name=policy.gate_name,
        model_pinned=model_pinned,
        question_type="predicate",
        probabilities=calibrated,
        confidence=max(p_true, 1.0 - p_true),
        calibrated_threshold=policy.high_threshold,
        action_taken=action,
        failure_semantics=policy.failure_semantics,
        latency_ms=latency_ms,
        cost_usd=cost_usd,
    )


def evaluate_choice_gate(
    answer: DecisionAnswer,
    policy: DecisionGatePolicy,
    *,
    model_pinned: str,
    latency_ms: float,
    cost_usd: float | None = None,
    allow_values: tuple[str, ...] = ("run",),
    block_values: tuple[str, ...] = ("refuse",),
) -> DecisionRecord:
    """Apply risk-scaled gating and `out_of_scope` handling to a `choice` answer."""
    if answer.type != "choice":
        raise ValueError(f"Expected choice answer, got '{answer.type}'.")

    calibrated = apply_temperature_scaling(answer.probabilities, policy.temperature)
    chosen = str(answer.choice)
    p_chosen = calibrated.get(chosen, 0.0)

    if policy.failure_semantics == FailureSemantics.LOGGING_ONLY:
        action = DecisionAction.LOG
    elif chosen in block_values and p_chosen >= policy.low_threshold:
        action = DecisionAction.BLOCK
    elif chosen == "out_of_scope":
        action = DecisionAction.REVIEW
    elif chosen in allow_values and p_chosen >= policy.high_threshold:
        action = DecisionAction.ALLOW
    else:
        action = DecisionAction.REVIEW

    return DecisionRecord(
        decision_id=f"dec-{uuid.uuid4().hex[:12]}",
        gate_name=policy.gate_name,
        model_pinned=model_pinned,
        question_type="choice",
        probabilities=calibrated,
        confidence=answer.confidence if answer.confidence is not None else p_chosen,
        calibrated_threshold=policy.high_threshold,
        action_taken=action,
        failure_semantics=policy.failure_semantics,
        latency_ms=latency_ms,
        cost_usd=cost_usd,
    )


def handle_gateway_failure(
    policy: DecisionGatePolicy,
    *,
    model_pinned: str,
    question_type: Literal["predicate", "noul", "choice", "score"],
    latency_ms: float,
) -> DecisionRecord:
    """Produce a deterministic fallback `DecisionRecord` when the gateway times out or 5xxs."""
    fallback_map = {
        FailureSemantics.FAIL_CLOSED: DecisionAction.REVIEW,
        FailureSemantics.FAIL_OPEN: DecisionAction.ALLOW,
        FailureSemantics.LOGGING_ONLY: DecisionAction.LOG,
    }
    return DecisionRecord(
        decision_id=f"dec-{uuid.uuid4().hex[:12]}",
        gate_name=policy.gate_name,
        model_pinned=model_pinned,
        question_type=question_type,
        probabilities={},
        fallback=True,
        confidence=0.0,
        calibrated_threshold=policy.high_threshold,
        action_taken=fallback_map[policy.failure_semantics],
        failure_semantics=policy.failure_semantics,
        latency_ms=latency_ms,
        cost_usd=None,
    )
