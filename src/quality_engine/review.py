"""Partition-scoped review of replay outcomes and independent evidence labels."""

import random
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field

from quality_engine.replay import canonical_digest, run_replay_suite
from quality_engine.schemas.insights import FaultLayer, RCARecord
from quality_engine.schemas.replay import DigestToken, ReplayEnvelope, RevisionSet, ScopeToken

Criterion = Literal[
    "intent",
    "constraints",
    "permissions",
    "preconditions",
    "arguments",
    "state",
    "support",
    "handoff",
    "fallback",
]
RUBRIC: tuple[Criterion, ...] = (
    "intent",
    "constraints",
    "permissions",
    "preconditions",
    "arguments",
    "state",
    "support",
    "handoff",
    "fallback",
)


class Label(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    reviewer: ScopeToken
    event_id: ScopeToken
    criterion: Criterion
    passed: bool


class Review(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    case_id: ScopeToken
    run_id: ScopeToken
    stratum: ScopeToken
    probability: float = Field(gt=0, le=1)
    triggered: bool
    selected: bool
    outcome: Literal["fail", "unknown", "pass", "unsampled"]
    checks: dict[Criterion, Literal["fail", "unknown", "pass", "disputed"]]
    clusters: list[DigestToken]
    evidence_ids: list[ScopeToken]
    source_digest: DigestToken


class Audit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    seed: int
    rows: list[Review]
    frame_sizes: dict[str, int]
    estimated_failures: float | None
    missing: int
    policy: str = "review/v1"


def review(
    cases: Sequence[ReplayEnvelope],
    *,
    seed: int,
    floor: float,
    labels: Mapping[str, Sequence[Label]] | None = None,
    alerts: frozenset[str] = frozenset(),
    strata: Mapping[str, str] | None = None,
    missing: int = 0,
    probabilities: Mapping[str, float] | None = None,
) -> Audit:
    """Bernoulli audit within strata. Supply independent blinded labels by case."""
    if (
        type(floor) not in (int, float)
        or not 2**-53 <= floor <= 1
        or type(missing) is not int
        or missing < 0
        or type(seed) is not int
        or any(
            type(p) not in (int, float) or not 2**-53 <= p <= 1
            for p in (probabilities or {}).values()
        )
    ):
        raise ValueError("Invalid sampling design")
    report = run_replay_suite(cases)
    ids = {c.case_id for c in cases}
    if len({c.scope.run_id for c in cases}) != len(cases):
        raise ValueError("Run IDs must be unique in the review frame")
    if (alerts | set(labels or {}) | set(strata or {})) - ids:
        raise ValueError("Unknown sampling input")
    rows = []
    sizes: dict[str, int] = defaultdict(int)
    estimate = 0.0
    known = missing == 0
    for case in sorted(cases, key=lambda c: c.case_id):
        key = case.case_id
        stratum = (strata or {}).get(key, case.payload_version.split("/")[0])
        sizes[stratum] += 1
        results = [r for r in report.results if r.case_id == key]
        forced = key in alerts or any(r.verdict != "pass" for r in results)
        p = 1.0 if forced else (probabilities or {}).get(stratum, floor)
        # Derive a stable draw independent of file order and partition size.
        rng = random.Random(
            canonical_digest([seed, case.scope.partition_key, stratum, case.scope.run_id])
        )
        selected = rng.random() < p
        votes: dict[Criterion, dict[str, bool]] = defaultdict(dict)
        events = {e.event_id for e in case.events}
        evidence = {eid for r in results for eid in r.evidence_ids}
        for vote in (labels or {}).get(key, []):
            if vote.event_id not in events or vote.reviewer in votes[vote.criterion]:
                raise ValueError("Invalid reviewer or evidence")
            votes[vote.criterion][vote.reviewer] = vote.passed
            evidence.add(vote.event_id)
        checks: dict[Criterion, Literal["fail", "unknown", "pass", "disputed"]] = {}
        reasons = {r.reason for r in results if r.verdict == "fail"}
        for criterion in RUBRIC:
            ballot = votes[criterion]
            if not selected or len(ballot) < 2:
                checks[criterion] = "unknown"
            elif len(set(ballot.values())) > 1:
                checks[criterion] = "disputed"
            elif all(ballot.values()):
                checks[criterion] = "pass"
            else:
                checks[criterion] = "fail"
                reasons.add(criterion)
        clusters = [
            canonical_digest(
                [
                    case.scope.partition_key,
                    case.revisions.model_dump(),
                    case.payload_version,
                    reason,
                ]
            )
            for reason in sorted(reasons)
        ]
        outcome: Literal["fail", "unknown", "pass", "unsampled"]
        if not selected:
            outcome = "unsampled"
        elif reasons:
            outcome = "fail"
            estimate += 1 / p
        elif any(r.verdict != "pass" for r in results) or set(checks.values()) != {"pass"}:
            outcome = "unknown"
            known = False
        else:
            outcome = "pass"
        rows.append(
            Review(
                case_id=key,
                run_id=case.scope.run_id,
                stratum=stratum,
                probability=p,
                triggered=forced,
                selected=selected,
                outcome=outcome,
                checks=checks,
                clusters=clusters,
                evidence_ids=sorted(evidence),
                source_digest=canonical_digest(case.model_dump(mode="json")),
            )
        )
    return Audit(
        seed=seed,
        rows=rows,
        frame_sizes=dict(sizes),
        estimated_failures=estimate if known else None,
        missing=missing,
    )


@dataclass(frozen=True)
class Snapshot:
    revisions: RevisionSet
    files: Mapping[FaultLayer, Mapping[str, str]]
    documents: frozenset[str]
    spans: frozenset[str]

    def validate(self, case: ReplayEnvelope, record: RCARecord) -> str:
        if (
            case.revisions != self.revisions
            or record.snapshot_revision != self.revisions.agent
            or record.kb_version != self.revisions.corpus
            or "unknown" in (record.snapshot_revision, record.kb_version)
        ):
            raise ValueError("Wrong deployment")
        anchor = record.anchor
        if record.fault_layer == FaultLayer.KB_CONTENT:
            if anchor not in self.documents or not any(
                anchor in e.payload.get("active_doc_ids", []) + e.payload.get("stale_doc_ids", [])
                for e in case.events
                if e.kind == "retrieval"
            ):
                raise ValueError("Unknown document")
            source = anchor
        elif record.fault_layer == FaultLayer.UPSTREAM_API:
            span = anchor.removeprefix("span:")
            if span not in self.spans or not any(e.span_id == span for e in case.events):
                raise ValueError("Unknown span")
            source = span
        else:
            path, lines = anchor.rsplit(":", 1)
            start, end = map(int, lines.split("-"))
            source = self.files.get(record.fault_layer, {}).get(path, "")
            if end > len(source.splitlines()) or path.startswith("/") or ".." in path.split("/"):
                raise ValueError("Unknown source range")
        return canonical_digest(
            [case.model_dump(mode="json"), record.model_dump(mode="json"), source]
        )


class Incident(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    cluster: DigestToken
    runs: tuple[ScopeToken, ...] = ()
    closures: tuple[ScopeToken, ...] = ()
    resolved: bool = False

    def observe(self, row: Review) -> Self:
        if self.cluster not in row.clusters:
            raise ValueError("Unrelated failure")
        if row.run_id in self.runs:
            return self
        return self.model_copy(update={"runs": (*self.runs, row.run_id), "resolved": False})

    def close(
        self,
        *,
        fix: ScopeToken,
        healthy: bool,
        exposure: int,
        minimum: int,
        regression_passed: bool,
    ) -> Self:
        if (
            self.resolved
            or not self.runs
            or not healthy
            or minimum <= 0
            or exposure < minimum
            or not regression_passed
            or fix in self.closures
            or fix == "unknown"
        ):
            raise ValueError("Insufficient independent recovery evidence")
        return type(self)(
            cluster=self.cluster, runs=self.runs, closures=(*self.closures, fix), resolved=True
        )
