"""Partition-scoped review of replay outcomes and independent evidence labels."""

import random
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Self

from pydantic import BaseModel, ConfigDict, Field

from quality_engine.replay import canonical_digest, run_replay_suite
from quality_engine.schemas.insights import FaultLayer, RCARecord
from quality_engine.schemas.replay import DigestToken, ReplayEnvelope, RevisionSet, ScopeToken

if TYPE_CHECKING:
    from quality_engine.drafts import Reproduction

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
    spans: frozenset[tuple[str, str]]
    partition: tuple[str, str, str]

    def validate(self, case: ReplayEnvelope, record: RCARecord) -> str:
        if (
            case.scope.partition_key != self.partition
            or any(e.scope != case.scope or e.revisions != self.revisions for e in case.events)
            or case.revisions != self.revisions
            or record.snapshot_revision != self.revisions.agent
            or record.kb_version != self.revisions.corpus
            or "unknown" in (record.snapshot_revision, record.kb_version)
        ):
            raise ValueError("Wrong deployment")
        # Revalidate even a Pydantic model copied with unchecked updates.
        record = RCARecord.model_validate(record.model_dump())
        anchor = record.anchor
        if record.fault_layer == FaultLayer.KB_CONTENT:
            found = False
            for event in case.events:
                if event.kind != "retrieval":
                    continue
                for field in ("active_doc_ids", "stale_doc_ids"):
                    values = event.payload.get(field, [])
                    if not isinstance(values, list) or any(
                        not isinstance(value, str) for value in values
                    ):
                        raise ValueError("Malformed document evidence")
                    if anchor in values:
                        found = True
            if anchor not in self.documents or not found:
                raise ValueError("Unknown document")
            source = anchor
        elif record.fault_layer == FaultLayer.UPSTREAM_API:
            span = anchor.removeprefix("span:")
            traces = {e.trace_id for e in case.events if e.span_id == span}
            if len(traces) != 1:
                raise ValueError("Unknown or ambiguous span")
            trace = next(iter(traces))
            if not trace or (trace, span) not in self.spans:
                raise ValueError("Unknown span")
            source = trace + ":" + span
        else:
            path, lines = anchor.rsplit(":", 1)
            start, end = map(int, lines.split("-"))
            source = self.files.get(record.fault_layer, {}).get(path, "")
            if (
                start < 1
                or end < start
                or end > len(source.splitlines())
                or path.startswith("/")
                or "\\" in path
                or ":" in path
                or any(part in {"", ".", ".."} for part in path.split("/"))
            ):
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
            or healthy is not True
            or type(exposure) is not int
            or type(minimum) is not int
            or minimum <= 0
            or exposure < minimum
            or regression_passed is not True
            or fix in self.closures
            or fix == "unknown"
        ):
            raise ValueError("Insufficient independent recovery evidence")
        return type(self)(
            cluster=self.cluster, runs=self.runs, closures=(*self.closures, fix), resolved=True
        )


class IncidentDiagnosis(BaseModel):
    """Validated five-layer diagnosis linked to one incident cluster; verified separately."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    cluster: DigestToken
    source_digest: DigestToken
    diagnosis_digest: DigestToken
    record: RCARecord
    reproduction_digest: DigestToken | None = None

    @property
    def verified(self) -> bool:
        return self.reproduction_digest is not None


class IncidentTracker:
    """Multi-run incident clustering, recurrence tracking, and diagnosis coordinator."""

    def __init__(self) -> None:
        self._incidents: dict[str, Incident] = {}
        self._operations: dict[str, set[str]] = defaultdict(set)
        self._reopened: dict[str, int] = defaultdict(int)
        self._diagnoses: dict[str, IncidentDiagnosis] = {}
        self._sources: dict[tuple[str, str], tuple[str, str]] = {}
        self._gaps: set[str] = set()

    def ingest(
        self,
        audit: Audit,
        *,
        operation_ids: Mapping[str, str] | None = None,
    ) -> dict[str, list[str]]:
        """Ingest one `Audit` and return lists of new, recurring, and reopened cluster IDs."""
        new_clusters: list[str] = []
        recurring: list[str] = []
        reopened: list[str] = []
        # Validate a complete batch before changing any incident.
        pending: dict[tuple[str, str], tuple[str, str]] = {}
        for row in audit.rows:
            if row.outcome != "fail":
                continue
            operation = (operation_ids or {}).get(row.case_id, row.run_id)
            if not isinstance(operation, str) or not operation.strip() or not row.selected:
                raise ValueError("Invalid reviewed operation")
            for cluster in row.clusters:
                key = cluster, row.run_id
                binding = row.source_digest, operation
                if (
                    self._sources.get(key, binding) != binding
                    or pending.setdefault(key, binding) != binding
                ):
                    raise ValueError("Conflicting incident redelivery")
        self._sources.update(pending)
        if audit.missing:
            self._gaps.update(cluster for cluster, _ in pending)
            self._gaps.update(self._incidents)
        for row in audit.rows:
            if row.outcome != "fail":
                continue
            op_id = (operation_ids or {}).get(row.case_id, row.run_id)
            for cluster in row.clusters:
                self._operations[cluster].add(op_id)
                existing = self._incidents.get(cluster)
                if existing is None:
                    self._incidents[cluster] = Incident(cluster=cluster).observe(row)
                    new_clusters.append(cluster)
                else:
                    was_resolved = existing.resolved
                    updated = existing.observe(row)
                    self._incidents[cluster] = updated
                    if updated is not existing:
                        if was_resolved:
                            self._reopened[cluster] += 1
                            reopened.append(cluster)
                        else:
                            recurring.append(cluster)
        return {
            "new": sorted(set(new_clusters)),
            "recurring": sorted(set(recurring)),
            "reopened": sorted(set(reopened)),
        }

    def attach_diagnosis(
        self,
        cluster: str,
        case: ReplayEnvelope,
        snapshot: Snapshot,
        record: RCARecord,
    ) -> IncidentDiagnosis:
        """Validate a read-only 5-layer RCA record against its snapshot (stays unverified)."""
        if cluster not in self._incidents:
            raise ValueError("Unknown incident cluster")
        if record.verified:
            raise ValueError("Diagnosis must start unverified until independent reproduction")
        source = canonical_digest(case.model_dump(mode="json"))
        if self._sources.get((cluster, case.scope.run_id), ("", ""))[0] != source:
            raise ValueError("Diagnosis is not bound to an observed failure")
        digest = snapshot.validate(case, record)
        diag = IncidentDiagnosis(
            cluster=cluster, source_digest=source, diagnosis_digest=digest, record=record
        )
        self._diagnoses[cluster] = diag
        return diag

    def verify_diagnosis(
        self, cluster: str, case: ReplayEnvelope, rerun: ReplayEnvelope, *, receipt: "Reproduction"
    ) -> IncidentDiagnosis:
        """Bind a host-authorized harvest receipt to the exact failure and fresh replay."""
        from quality_engine.drafts import Reproduction, reproduction_digest

        existing = self._diagnoses.get(cluster)
        if existing is None:
            raise ValueError("No diagnosis attached to cluster")
        if (
            not isinstance(receipt, Reproduction)
            or not receipt.reviewer.strip()
            or receipt.diagnosis_digest != existing.diagnosis_digest
            or receipt.source_digest != existing.source_digest
            or existing.source_digest != canonical_digest(case.model_dump(mode="json"))
            or cluster not in review([case], seed=0, floor=1.0).rows[0].clusters
        ):
            raise ValueError("Unrelated reproduction evidence")
        digest = reproduction_digest(case, rerun)
        if digest != receipt.replay_digest:
            raise ValueError("Failure did not reproduce")
        updated = IncidentDiagnosis(
            cluster=cluster,
            source_digest=existing.source_digest,
            diagnosis_digest=existing.diagnosis_digest,
            record=existing.record,
            reproduction_digest=digest,
        )
        self._diagnoses[cluster] = updated
        return updated

    def reconcile_ingestion(self, cluster: str, audit: Audit) -> None:
        """Clear a recorded gap only on a complete replacement frame covering known failures."""
        incident = self._incidents.get(cluster)
        if not incident or audit.missing != 0:
            raise ValueError("Incomplete reconciliation")
        observed = {
            (row.run_id, row.source_digest)
            for row in audit.rows
            if row.selected and row.outcome == "fail" and cluster in row.clusters
        }
        if observed != {(run, self._sources[cluster, run][0]) for run in incident.runs}:
            raise ValueError("Incomplete reconciliation")
        self._gaps.discard(cluster)

    def resolve(
        self,
        cluster: str,
        *,
        fix: ScopeToken,
        healthy: bool,
        missing_ingested: int,
        exposure: int,
        minimum: int,
        regression_passed: bool,
    ) -> Incident:
        """Close an incident only with healthy ingestion (missing==0), exposure, and regression."""
        incident = self._incidents.get(cluster)
        if incident is None:
            raise ValueError("Unknown incident cluster")
        if type(missing_ingested) is not int or missing_ingested != 0 or cluster in self._gaps:
            raise ValueError("Ingestion gap prevents incident resolution")
        if cluster in self._diagnoses and not self._diagnoses[cluster].verified:
            raise ValueError("Reproduction evidence required for attached diagnosis")
        closed = incident.close(
            fix=fix,
            healthy=healthy,
            exposure=exposure,
            minimum=minimum,
            regression_passed=regression_passed,
        )
        self._incidents[cluster] = closed
        return closed

    def summary(self) -> dict[str, dict[str, object]]:
        """Report unique runs, unique operations, reopen counts, and verification status."""
        return {
            cid: {
                "unique_runs": len(inc.runs),
                "unique_operations": len(self._operations[cid]),
                "resolved": inc.resolved,
                "closures": list(inc.closures),
                "reopened_count": self._reopened[cid],
                "ingestion_gap": cid in self._gaps,
                "diagnosed": cid in self._diagnoses,
                "diagnosis_verified": (
                    self._diagnoses[cid].verified if cid in self._diagnoses else False
                ),
            }
            for cid, inc in sorted(self._incidents.items())
        }
