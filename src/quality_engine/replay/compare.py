"""Deterministic baseline-vs-candidate report comparison and release-gate checks."""

import json
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from quality_engine.replay.engine import EXIT_BLOCKED, EXIT_PASS, ReplayReport
from quality_engine.replay.loader import ReplaySuiteError, canonical_digest
from quality_engine.schemas.replay import (
    CheckResult,
    DigestToken,
    RevisionToken,
    ScopeToken,
    SuiteManifest,
    Verdict,
    reject_duplicate_keys,
)

COMPARISON_SCHEMA_V1: Final = "comparison/v1"
MAX_REPORT_BYTES: Final[int] = 4 * 1024 * 1024

DeltaStatus = Literal[
    "fixed",
    "regressed",
    "unchanged_pass",
    "still_failing",
    "inconclusive",
    "missing_in_candidate",
    "added_in_candidate",
]

_COMPARE_CONFIG = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


class CaseDelta(BaseModel):
    """Per-(case, check) diff preserving both baseline and candidate evidence and digests."""

    model_config = _COMPARE_CONFIG

    case_id: ScopeToken
    check_id: ScopeToken
    family: ScopeToken
    baseline_policy_id: ScopeToken | None = None
    candidate_policy_id: ScopeToken | None = None
    baseline_verdict: Verdict | None = None
    candidate_verdict: Verdict | None = None
    baseline_reason: ScopeToken | None = None
    candidate_reason: ScopeToken | None = None
    baseline_evidence_ids: list[ScopeToken] = Field(default_factory=list)
    candidate_evidence_ids: list[ScopeToken] = Field(default_factory=list)
    baseline_digest: DigestToken | None = None
    candidate_digest: DigestToken | None = None
    status: DeltaStatus


class ComparisonReport(BaseModel):
    """Versioned baseline-vs-candidate release gate with explicit blocking reasons."""

    model_config = _COMPARE_CONFIG

    schema_version: Literal["comparison/v1"] = COMPARISON_SCHEMA_V1
    grader_version: RevisionToken
    baseline_report_digest: DigestToken
    candidate_report_digest: DigestToken
    comparison_digest: DigestToken
    suite_manifest_id: ScopeToken | None = None
    release_policy_id: ScopeToken | None = None
    blocking_reasons: list[ScopeToken] = Field(default_factory=list)
    deltas: list[CaseDelta] = Field(min_length=1)
    fixed: int = Field(ge=0)
    regressed: int = Field(ge=0)
    still_failing: int = Field(ge=0)
    inconclusive: int = Field(ge=0)
    missing_cases: int = Field(ge=0)
    unknown_cost_cases: int = Field(ge=0)
    exit_code: Literal[0, 1]


def load_replay_report(path: Path, *, max_bytes: int = MAX_REPORT_BYTES) -> ReplayReport:
    """Load one bounded `report/v1` JSON file, raising `ReplaySuiteError` on invalid input."""
    try:
        with path.open("rb") as source:
            raw = source.read(max_bytes + 1)
    except OSError as exc:
        raise ReplaySuiteError(f"Unable to read report '{path}': {exc}") from exc
    if not raw.strip():
        raise ReplaySuiteError(f"Report '{path}' is empty.")
    if len(raw) > max_bytes:
        raise ReplaySuiteError(f"Report '{path}' exceeds {max_bytes}-byte limit.")
    try:
        report = ReplayReport.model_validate(
            json.loads(raw.decode("utf-8"), object_pairs_hook=reject_duplicate_keys)
        )
        if not _consistent(report):
            raise ValueError("Inconsistent report.")
        return report
    except (ValueError, RecursionError) as exc:
        raise ReplaySuiteError(f"Invalid report '{path}': {exc}") from exc


def _consistent(report: ReplayReport) -> bool:
    rows = report.results
    return (
        len({(r.case_id, r.check_id) for r in rows}) == len(rows)
        and report.passed == sum(r.verdict == "pass" for r in rows)
        and report.failed == sum(r.verdict == "fail" for r in rows)
        and report.inconclusive == sum(r.verdict == "inconclusive" for r in rows)
        and report.unknown_cost_cases == sum(r.cost_usd is None for r in rows)
        and report.exit_code == int(report.passed != len(rows))
        and report.report_digest
        == canonical_digest(
            {
                "grader_version": report.grader_version,
                "suite_digest": report.suite_digest,
                **(
                    {"partition_digest": report.partition_digest} if report.partition_digest else {}
                ),
                "results": [r.model_dump(mode="json") for r in rows],
            }
        )
    )


def _classify_pair(base: CheckResult, cand: CheckResult) -> DeltaStatus:
    if cand.verdict == "inconclusive":
        return "inconclusive"
    if cand.verdict == "fail":
        return "regressed" if base.verdict == "pass" else "still_failing"
    return "fixed" if base.verdict != "pass" else "unchanged_pass"


def compare_reports(
    baseline: ReplayReport,
    candidate: ReplayReport,
    *,
    manifest: SuiteManifest | None = None,
    release_policy_id: str | None = None,
    allow_policy_change: bool = False,
) -> ComparisonReport:
    """Compare baseline and candidate reports, blocking regressions, skips, and suite drift."""
    reasons: set[str] = set()
    if not _consistent(baseline) or not _consistent(candidate):
        reasons.add("inconsistent_report")
    if not baseline.partition_digest or baseline.partition_digest != candidate.partition_digest:
        reasons.add("partition_unknown_or_mismatched")
    if baseline.grader_version != candidate.grader_version:
        reasons.add("grader_version_mismatch")

    base_map = {(res.case_id, res.check_id): res for res in baseline.results}
    cand_map = {(res.case_id, res.check_id): res for res in candidate.results}
    all_keys = sorted(set(base_map) | set(cand_map))

    deltas: list[CaseDelta] = []
    for key in all_keys:
        base = base_map.get(key)
        cand = cand_map.get(key)
        if base is not None and cand is None:
            reasons.add("missing_baseline_case")
            deltas.append(
                CaseDelta(
                    case_id=base.case_id,
                    check_id=base.check_id,
                    family=base.family,
                    baseline_policy_id=base.policy_id,
                    baseline_verdict=base.verdict,
                    baseline_reason=base.reason,
                    baseline_evidence_ids=list(base.evidence_ids),
                    baseline_digest=base.digest,
                    status="missing_in_candidate",
                )
            )
        elif base is None and cand is not None:
            reasons.add("altered_suite")
            deltas.append(
                CaseDelta(
                    case_id=cand.case_id,
                    check_id=cand.check_id,
                    family=cand.family,
                    candidate_policy_id=cand.policy_id,
                    candidate_verdict=cand.verdict,
                    candidate_reason=cand.reason,
                    candidate_evidence_ids=list(cand.evidence_ids),
                    candidate_digest=cand.digest,
                    status="added_in_candidate",
                )
            )
        elif base is not None and cand is not None:
            if base.policy_id != cand.policy_id and not allow_policy_change:
                reasons.add("policy_mismatch")
            if (
                release_policy_id
                and cand.policy_id != release_policy_id
                and not allow_policy_change
            ):
                reasons.add("policy_mismatch")
            status = _classify_pair(base, cand)
            if status in ("regressed", "still_failing"):
                reasons.add("candidate_failure")
            elif status == "inconclusive":
                reasons.add("candidate_inconclusive")
            deltas.append(
                CaseDelta(
                    case_id=cand.case_id,
                    check_id=cand.check_id,
                    family=cand.family,
                    baseline_policy_id=base.policy_id,
                    candidate_policy_id=cand.policy_id,
                    baseline_verdict=base.verdict,
                    candidate_verdict=cand.verdict,
                    baseline_reason=base.reason,
                    candidate_reason=cand.reason,
                    baseline_evidence_ids=list(base.evidence_ids),
                    candidate_evidence_ids=list(cand.evidence_ids),
                    baseline_digest=base.digest,
                    candidate_digest=cand.digest,
                    status=status,
                )
            )

    if manifest is not None:
        if canonical_digest(manifest.required_cases) != manifest.manifest_digest:
            reasons.add("manifest_digest_mismatch")
        if manifest.grader_version != candidate.grader_version:
            reasons.add("grader_version_mismatch")
        cand_cases = {res.case_id for res in candidate.results}
        required = set(manifest.required_cases)
        if not required <= cand_cases:
            reasons.add("missing_required_case")
        if cand_cases != required:
            reasons.add("altered_suite")
        if not allow_policy_change and any(
            res.policy_id != manifest.policy_id for res in candidate.results
        ):
            reasons.add("policy_mismatch")

    blocking_reasons = sorted(reasons)
    exit_code: Literal[0, 1] = EXIT_PASS if not blocking_reasons else EXIT_BLOCKED
    comparison_digest = canonical_digest(
        {
            "grader_version": candidate.grader_version,
            "baseline_report_digest": baseline.report_digest,
            "candidate_report_digest": candidate.report_digest,
            "blocking_reasons": blocking_reasons,
            "deltas": [delta.model_dump(mode="json") for delta in deltas],
        }
    )
    return ComparisonReport(
        grader_version=candidate.grader_version,
        baseline_report_digest=baseline.report_digest,
        candidate_report_digest=candidate.report_digest,
        comparison_digest=comparison_digest,
        suite_manifest_id=manifest.suite_id if manifest is not None else None,
        release_policy_id=release_policy_id,
        blocking_reasons=blocking_reasons,
        deltas=deltas,
        fixed=sum(d.status == "fixed" for d in deltas),
        regressed=sum(d.status == "regressed" for d in deltas),
        still_failing=sum(d.status == "still_failing" for d in deltas),
        inconclusive=sum(d.status == "inconclusive" for d in deltas),
        missing_cases=sum(d.status == "missing_in_candidate" for d in deltas),
        unknown_cost_cases=candidate.unknown_cost_cases,
        exit_code=exit_code,
    )
