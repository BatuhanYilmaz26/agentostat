"""Audit quality and completeness against a host-supplied frame and independent pair labels."""

import math
from collections import Counter
from collections.abc import Mapping, Sequence
from itertools import chain
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from quality_engine.replay import canonical_digest
from quality_engine.review import RUBRIC, Audit, Label, Review, review
from quality_engine.schemas.replay import (
    MAX_CASES_PER_SUITE,
    DigestToken,
    ReplayEnvelope,
    ScopeToken,
)


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", allow_inf_nan=False)


class Member(Strict):
    run_id: ScopeToken
    digest: DigestToken
    stratum: ScopeToken
    alert: bool = False


class Frame(Strict):
    seed: int
    members: dict[ScopeToken, Member] = Field(min_length=1, max_length=MAX_CASES_PER_SUITE)
    probabilities: dict[ScopeToken, float]
    partition: DigestToken

    @model_validator(mode="after")
    def check_frame(self) -> Self:
        if len({v.run_id for v in self.members.values()}) != len(self.members):
            raise ValueError("Duplicate run")
        if set(self.probabilities) != {v.stratum for v in self.members.values()} or any(
            not 2**-53 <= p <= 1 for p in self.probabilities.values()
        ):
            raise ValueError("Incomplete sampling design")
        return self


class Pair(Strict):
    left: ScopeToken
    right: ScopeToken
    same: bool


class PairAudit(Strict):
    merged_correctly: int
    false_merges: int
    separated_correctly: int
    false_splits: int
    unavailable: int


class Summary(Strict):
    frame_digest: DigestToken
    expected: int
    selected: int
    selected_by_stratum: dict[str, int]
    missing_by_stratum: dict[str, int]
    unknown_outcomes: int
    consensus: dict[str, int]
    disputed: dict[str, int]
    insufficient: dict[str, int]
    standard_error_total: float | None
    pairs: PairAudit
    audit: Audit


def compare_pairs(rows: Sequence[Review], pairs: Sequence[Pair], frame: Frame) -> PairAudit:
    by_id = {row.case_id: row for row in rows}
    keys = set()
    counts: Counter[str] = Counter()
    for pair in pairs:
        key = frozenset((pair.left, pair.right))
        if len(key) != 2 or key in keys or not key <= frame.members.keys():
            raise ValueError("Invalid pair")
        keys.add(key)
        a, b = by_id.get(pair.left), by_id.get(pair.right)
        if not a or not b or not a.clusters or not b.clusters:
            counts["unavailable"] += 1
        elif set(a.clusters).intersection(b.clusters):
            counts["merged_correctly" if pair.same else "false_merges"] += 1
        else:
            counts["false_splits" if pair.same else "separated_correctly"] += 1
    return PairAudit(**{name: counts[name] for name in PairAudit.model_fields})


def assess(
    cases: Sequence[ReplayEnvelope],
    frame: Frame,
    *,
    seed: int,
    labels: Mapping[str, Sequence[Label]] | None = None,
    pairs: Sequence[Pair] = (),
) -> Summary:
    if frame.seed != seed or len(pairs) > 10000 or not cases:
        raise ValueError("Invalid audit size")
    present = {c.case_id for c in cases}
    for case in cases:
        m = frame.members.get(case.case_id)
        if (
            not m
            or case.scope.run_id != m.run_id
            or frame.partition != canonical_digest(case.scope.partition_key)
            or m.digest != canonical_digest(case.model_dump(mode="json"))
        ):
            raise ValueError("Evidence differs from frame")
    missing = Counter(m.stratum for key, m in frame.members.items() if key not in present)
    strata = {k: frame.members[k].stratum for k in present}
    alerts = frozenset(k for k in present if frame.members[k].alert)
    audit = review(
        cases,
        seed=seed,
        floor=1.0,
        labels=labels,
        alerts=alerts,
        strata=strata,
        probabilities=frame.probabilities,
        missing=missing.total(),
    )
    selected = [r for r in audit.rows if r.selected]
    counts = Counter(r.stratum for r in selected)
    errors = [(1 - r.probability) / r.probability**2 for r in selected if r.outcome == "fail"]
    checks = Counter(chain.from_iterable(row.checks.items() for row in selected))
    return Summary(
        frame_digest=canonical_digest(frame.model_dump(mode="json")),
        expected=len(frame.members),
        selected=len(selected),
        selected_by_stratum=dict(counts),
        missing_by_stratum=dict(missing),
        unknown_outcomes=sum(r.outcome == "unknown" for r in selected),
        consensus={k: checks[k, "pass"] + checks[k, "fail"] for k in RUBRIC},
        disputed={k: checks[k, "disputed"] for k in RUBRIC},
        insufficient={k: checks[k, "unknown"] for k in RUBRIC},
        standard_error_total=math.sqrt(math.fsum(errors))
        if audit.estimated_failures is not None
        and (any(errors) or all(r.probability == 1 for r in audit.rows))
        else None,
        pairs=compare_pairs(audit.rows, pairs, frame),
        audit=audit,
    )
