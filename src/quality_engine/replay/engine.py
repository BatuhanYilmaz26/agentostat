"""Deterministic replay suite runner, versioned report model, and CI exit codes."""

from collections.abc import Sequence
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from quality_engine.replay.business import DELEGATION, INVOICE, evaluate_business
from quality_engine.replay.checks import (
    DEFAULT_BUILD_POLICY,
    DEFAULT_KNOWLEDGE_POLICY,
    DEFAULT_TOOL_POLICY,
    evaluate_build_claim,
    evaluate_knowledge_claim,
    evaluate_tool_receipt,
)
from quality_engine.replay.loader import ReplaySuiteError, canonical_digest
from quality_engine.schemas.replay import CheckResult, DigestToken, ReplayEnvelope, RevisionToken

REPORT_SCHEMA_V1: Final = "report/v1"
GRADER_VERSION: Final[str] = "replay-engine/0.1.3"
EXIT_PASS: Final = 0
EXIT_BLOCKED: Final = 1
EXIT_INVALID: Final = 2

_BUILD_EVENTS = frozenset({"build_passed", "build_failed", "build_claimed"})
_TOOL_EVENTS = frozenset({"tool_proposed", "tool_receipt"})
_KNOWLEDGE_EVENTS = frozenset({"retrieval", "citation_claim"})


class ReplayReport(BaseModel):
    """Versioned, deterministic replay summary with explicit counts for missing evidence/cost."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)

    schema_version: Literal["report/v1"] = REPORT_SCHEMA_V1
    grader_version: RevisionToken = GRADER_VERSION
    suite_digest: DigestToken
    partition_digest: DigestToken | None = None
    report_digest: DigestToken
    results: list[CheckResult] = Field(min_length=1)
    passed: int = Field(ge=0)
    failed: int = Field(ge=0)
    inconclusive: int = Field(ge=0)
    unknown_cost_cases: int = Field(ge=0)
    exit_code: Literal[0, 1]


def evaluate_envelope(
    envelope: ReplayEnvelope,
    *,
    policy_id: str | None = None,
) -> list[CheckResult]:
    """Dispatch all applicable deterministic checks for one `ReplayEnvelope`."""
    kinds = {event.kind for event in envelope.events}
    prefix = envelope.payload_version.split("/", 1)[0]
    results: list[CheckResult] = []

    if prefix == "build" or bool(kinds & _BUILD_EVENTS):
        results.append(evaluate_build_claim(envelope, policy_id=policy_id or DEFAULT_BUILD_POLICY))
    if prefix == "tool" or bool(kinds & _TOOL_EVENTS):
        results.append(evaluate_tool_receipt(envelope, policy_id=policy_id or DEFAULT_TOOL_POLICY))
    if prefix == "knowledge" or bool(kinds & _KNOWLEDGE_EVENTS):
        results.append(
            evaluate_knowledge_claim(envelope, policy_id=policy_id or DEFAULT_KNOWLEDGE_POLICY)
        )

    for family, events in (("invoice", INVOICE), ("delegation", DELEGATION)):
        if prefix == family or kinds & events:
            results.append(evaluate_business(envelope, family=family, policy_id=policy_id))
    if not results:
        raise ValueError(f"No applicable replay check for case '{envelope.case_id}'.")
    return sorted(results, key=lambda res: (res.case_id, res.check_id))


def run_replay_suite(
    envelopes: Sequence[ReplayEnvelope],
    *,
    policy_id: str | None = None,
) -> ReplayReport:
    """Evaluate a suite of envelopes into a sorted, digest-bound `ReplayReport`."""
    if not envelopes:
        raise ReplaySuiteError("Replay suite is empty.")

    ordered = sorted(envelopes, key=lambda env: env.case_id)
    seen_cases: set[str] = set()
    first_scope = ordered[0].scope
    results: list[CheckResult] = []

    for envelope in ordered:
        if envelope.case_id in seen_cases:
            raise ReplaySuiteError(f"Duplicate case_id '{envelope.case_id}'.")
        if not first_scope.same_partition(envelope.scope):
            raise ReplaySuiteError(
                f"Case '{envelope.case_id}' crosses tenant/project/environment partition."
            )
        seen_cases.add(envelope.case_id)
        try:
            results.extend(evaluate_envelope(envelope, policy_id=policy_id))
        except ValueError as exc:
            raise ReplaySuiteError(f"Case '{envelope.case_id}': {exc}") from exc

    sorted_results = sorted(results, key=lambda res: (res.case_id, res.check_id))
    passed = sum(res.verdict == "pass" for res in sorted_results)
    failed = sum(res.verdict == "fail" for res in sorted_results)
    inconclusive = sum(res.verdict == "inconclusive" for res in sorted_results)
    unknown_cost = sum(res.cost_usd is None for res in sorted_results)
    exit_code: Literal[0, 1] = EXIT_PASS if failed == 0 and inconclusive == 0 else EXIT_BLOCKED

    suite_digest = canonical_digest([env.model_dump(mode="json") for env in ordered])
    partition_digest = canonical_digest(first_scope.partition_key)
    report_digest = canonical_digest(
        {
            "grader_version": GRADER_VERSION,
            "suite_digest": suite_digest,
            "partition_digest": partition_digest,
            "results": [res.model_dump(mode="json") for res in sorted_results],
        }
    )
    return ReplayReport(
        suite_digest=suite_digest,
        report_digest=report_digest,
        partition_digest=partition_digest,
        results=sorted_results,
        passed=passed,
        failed=failed,
        inconclusive=inconclusive,
        unknown_cost_cases=unknown_cost,
        exit_code=exit_code,
    )
