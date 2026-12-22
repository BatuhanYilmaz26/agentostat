"""Local draft-only improvement. No deployment client or production credentials."""

import re
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from quality_engine.evaluation import normalized_key
from quality_engine.replay import canonical_digest, run_replay_suite
from quality_engine.review import Review
from quality_engine.schemas.replay import ReplayEnvelope


@dataclass(frozen=True)
class Reproduction:
    source_digest: str
    replay_digest: str
    family: str
    diagnosis_digest: str
    reviewer: str


@dataclass(frozen=True)
class HarvestLedger:
    """One trusted synthetic ledger per partition. No evidence or evaluator text stored."""

    database: Path
    partition: tuple[str, str, str]

    def record(self, case: ReplayEnvelope, rerun: ReplayEnvelope, receipt: Reproduction) -> bool:
        if (
            case.scope.partition_key != self.partition
            or not case.scope.same_partition(rerun.scope)
            or receipt.source_digest != canonical_digest(case.model_dump(mode="json"))
            or receipt.replay_digest != run_replay_suite([rerun]).suite_digest
        ):
            raise ValueError("Mismatched lineage")
        scope = canonical_digest(self.partition)
        source = canonical_digest([scope, case.scope.run_id])
        replay = canonical_digest([scope, rerun.scope.run_id])
        fingerprint = canonical_digest(asdict(receipt))
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS harvest("
                "run TEXT PRIMARY KEY, receipt TEXT NOT NULL, role TEXT NOT NULL)"
            )
            previous = dict(
                db.execute("SELECT run,receipt FROM harvest WHERE run IN (?,?)", (source, replay))
            )
            if previous:
                if previous != {source: fingerprint, replay: fingerprint}:
                    raise ValueError("Conflicting harvest")
                return False
            db.executemany(
                "INSERT INTO harvest VALUES (?,?,?)",
                [(source, fingerprint, "source"), (replay, fingerprint, "replay")],
            )
            return True


def reproduction_digest(case: ReplayEnvelope, rerun: ReplayEnvelope) -> str:
    """Require the same fully specified synthetic failure under a fresh run identity."""
    if (
        not case.scope.same_partition(rerun.scope)
        or case.scope.run_id == rerun.scope.run_id
        or case.case_id != rerun.case_id
        or case.revisions != rerun.revisions
        or case.payload_version != rerun.payload_version
        or any(
            e.content_class != "synthetic" or e.evidence_refs for e in [*case.events, *rerun.events]
        )
        or case.revisions.unknown_fields
        or any(e.revisions != case.revisions for e in [*case.events, *rerun.events])
    ):
        raise ValueError("Ineligible reproduction")
    before = run_replay_suite([case])
    after = run_replay_suite([rerun])
    if not before.failed or before.inconclusive or before.results != after.results:
        raise ValueError("Failure did not reproduce")
    return after.suite_digest


def harvest(
    case: ReplayEnvelope,
    observed: Review,
    rerun: ReplayEnvelope,
    *,
    family: str,
    held_out: frozenset[str],
    reviewer: str,
    authorized: bool,
    diagnosis_digest: str,
    ledger: HarvestLedger | None = None,
) -> Reproduction:
    """The host supplies an independently executed synthetic case and trusted grant."""
    if (
        authorized is not True
        or not reviewer.strip()
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", diagnosis_digest)
        or not normalized_key(family)
        or normalized_key(family) in {normalized_key(f) for f in held_out}
        or not observed.selected
        or observed.run_id != case.scope.run_id
        or observed.outcome != "fail"
        or observed.case_id != case.case_id
        or observed.source_digest != canonical_digest(case.model_dump(mode="json"))
    ):
        raise ValueError("Ineligible reproduction")
    replay_digest = reproduction_digest(case, rerun)
    receipt = Reproduction(
        observed.source_digest, replay_digest, family, diagnosis_digest, reviewer
    )
    if ledger is not None:
        ledger.record(case, rerun, receipt)
    return receipt


@dataclass(frozen=True)
class Trial:
    family: str
    split: Literal["development", "validation", "test"]
    query: str
    gold: str


def validate_trials(trials: Sequence[Trial]) -> dict[str, str]:
    groups: dict[str, str] = {}
    queries: set[str] = set()
    for trial in trials:
        family, query = normalized_key(trial.family), normalized_key(trial.query)
        if (
            not family
            or not query
            or not trial.gold.strip()
            or trial.split not in ("development", "validation", "test")
            or groups.setdefault(family, trial.split) != trial.split
            or query in queries
        ):
            raise ValueError("Contaminated or invalid evaluation data")
        queries.add(query)
    return groups


@dataclass(frozen=True)
class Draft:
    text: str
    author: str
    rollback: str
    source: Reproduction
    validation_correct: int
    test_correct: int
    test_size: int
    evaluated_pairs: int
    suite_digest: str
    gate_passed: bool

    @property
    def digest(self) -> str:
        return canonical_digest(asdict(self))


def search(
    *,
    source: Reproduction,
    manual: str,
    alternatives: Sequence[str],
    trials: Sequence[Trial],
    evaluate: Callable[[str, str], str],
    budget: int,
    author: str,
    rollback: str,
) -> Draft:
    """Score each supplied candidate on the same development and validation cases."""
    candidates = [manual, *alternatives]
    if not author or not rollback or not alternatives or len(set(candidates)) != len(candidates):
        raise ValueError("Require baseline, alternatives and rollback")
    trials = tuple(trials)
    groups = validate_trials(trials)
    dev = [t for t in trials if t.split == "development"]
    val = [t for t in trials if t.split == "validation"]
    test = [t for t in trials if t.split == "test"]
    pairs = len(candidates) * (len(dev) + len(val)) + 2 * len(test)
    if (
        not val
        or not test
        or groups.get(normalized_key(source.family)) != "development"
        or type(budget) is not int
        or pairs > budget
    ):
        raise ValueError("Invalid split or evaluation budget")

    def score(candidate: str, rows: Sequence[Trial]) -> int:
        return sum(evaluate(candidate, t.query) == t.gold for t in rows)

    # Lock on validation. A tie favors the manual candidate.
    scores = [(score(c, dev), score(c, val)) for c in candidates]
    winner = max(range(len(candidates)), key=lambda i: (scores[i][1], scores[i][0]))
    frozen = candidates[winner]
    final = score(frozen, test)
    baseline = score(manual, test)
    return Draft(
        frozen,
        author,
        rollback,
        source,
        scores[winner][1],
        final,
        len(test),
        pairs,
        canonical_digest([[t.family, t.split, t.query, t.gold] for t in trials]),
        winner != 0
        and scores[winner][0] == len(dev)
        and scores[winner][1] == len(val)
        and final == len(test)
        and final >= baseline,
    )


@dataclass(frozen=True)
class Approval:
    digest: str
    reviewer: str
    expires: int


@dataclass(frozen=True)
class Simulation:
    """Pure state transitions only. The caller authenticates all approval evidence."""

    draft: Draft
    stage: Literal["draft", "shadow", "canary"] = "draft"

    def advance(
        self, approval: Approval, now: int, *, healthy: bool, exposure: int, minimum: int
    ) -> "Simulation":
        if (
            not self.draft.gate_passed
            or not approval.reviewer
            or approval.reviewer == self.draft.author
            or approval.digest != self.draft.digest
            or approval.expires <= now
            or not healthy
            or minimum < 1
            or exposure < minimum
            or self.stage not in {"draft", "shadow"}
        ):
            raise ValueError("Promotion blocked")
        return Simulation(self.draft, "shadow" if self.stage == "draft" else "canary")

    def rollback(self) -> str:
        if self.stage not in {"shadow", "canary"}:
            raise ValueError("No rollout")
        return self.draft.rollback
