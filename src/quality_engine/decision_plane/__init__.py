"""Subsystem 1: Real-time System 1 Decision & Guardrail Plane."""

from quality_engine.decision_plane.app import create_decision_app
from quality_engine.decision_plane.client import (
    ChoiceOption,
    ChoiceQuestion,
    DecisionAnswer,
    DecisionBatchResponse,
    DecisionClient,
    DecisionClientError,
    DecisionQuestion,
    PredicateQuestion,
    ScoreLevel,
    ScoreQuestion,
)
from quality_engine.decision_plane.gates import (
    DEFAULT_RISK_THRESHOLDS,
    DecisionGatePolicy,
    apply_temperature_scaling,
    evaluate_choice_gate,
    evaluate_predicate_gate,
    handle_gateway_failure,
    require_out_of_scope_choice,
)

__all__ = [
    "ChoiceOption",
    "ChoiceQuestion",
    "DEFAULT_RISK_THRESHOLDS",
    "DecisionAnswer",
    "DecisionBatchResponse",
    "DecisionClient",
    "DecisionClientError",
    "DecisionGatePolicy",
    "DecisionQuestion",
    "PredicateQuestion",
    "ScoreLevel",
    "ScoreQuestion",
    "apply_temperature_scaling",
    "create_decision_app",
    "evaluate_choice_gate",
    "evaluate_predicate_gate",
    "handle_gateway_failure",
    "require_out_of_scope_choice",
]
