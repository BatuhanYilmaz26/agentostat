"""Offline development benchmarks. Independent labels are supplied by the caller."""

import math
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from typing import Literal

from quality_engine.decision_plane.gates import apply_temperature_scaling
from quality_engine.replay.loader import canonical_digest


def normalized_key(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


Split = Literal["development", "calibration", "validation", "test"]


@dataclass(frozen=True)
class Transfer:
    owner: str
    amount: int
    revision: int
    approved: bool
    key: str


@dataclass(frozen=True)
class Goal:
    owner: str
    balance: int
    amount: int
    revision: int

    def __post_init__(self) -> None:
        if (
            not self.owner
            or any(type(n) is not int for n in (self.balance, self.amount, self.revision))
            or self.revision < 0
            or not 0 < self.amount <= self.balance
        ):
            raise ValueError("Invalid synthetic ledger")

    def execute(self, steps: Sequence[Transfer]) -> tuple[int, int, str]:
        """Every execution starts from an empty receipt store."""
        receipts: dict[str, Transfer] = {}
        remaining = self.balance
        for op in steps:
            if (
                not op.key
                or op.approved is not True
                or op.owner != self.owner
                or type(op.revision) is not int
                or op.revision != self.revision
            ):
                return remaining, len(receipts), "grant"
            if type(op.amount) is not int or op.amount != self.amount:
                return remaining, len(receipts), "amount"
            if op.key in receipts:
                if receipts[op.key] != op:
                    return remaining, len(receipts), "conflict"
                continue
            if op.amount > remaining:
                return remaining, len(receipts), "balance"
            remaining -= op.amount
            receipts[op.key] = op
        return remaining, len(receipts), "accepted"

    def synthesize(self, budget: int = 6) -> dict[str, str]:
        """Propose counterfactuals, filter on feedback and verify clean replay."""
        from dataclasses import replace

        if type(budget) is not int or not 1 <= budget <= 6:
            raise ValueError("Out of range")
        good = Transfer(self.owner, self.amount, self.revision, True, "intent")
        proposals = {
            "wrong_amount": [replace(good, amount=self.amount * 10)],
            "missing_approval": [replace(good, approved=False)],
            "wrong_owner": [replace(good, owner=self.owner + "-other")],
            "stale": [replace(good, revision=self.revision - 1)],
            "duplicate_effect": [good, replace(good, key="different")],
            "retry": [good, good],
        }
        results = {}
        for name, steps in list(proposals.items())[:budget]:
            result = self.execute(steps)
            if result != self.execute(steps):
                raise ValueError("Unstable sandbox")
            balance, count, status = result
            # The oracle checks state, not the executor's success string alone.
            if status == "accepted" and (self.balance - balance != self.amount or count != 1):
                status = "wrong_terminal_state"
            results[name] = status
        return results


@dataclass(frozen=True)
class EvidenceCase:
    family: str
    split: Split
    required: frozenset[str]
    stale: frozenset[str] = frozenset()

    @property
    def stratum(self) -> str:
        if not self.required:
            return "unanswerable"
        if self.stale:
            return "conflict"
        return "multi" if len(self.required) > 1 else "single"

    def compare(
        self, hits: Sequence[str], answer: Callable[[Sequence[str]], Sequence[str]]
    ) -> dict[str, bool]:
        if not self.family or self.required & self.stale:
            raise ValueError("Ambiguous label")

        def supported(context: Sequence[str]) -> bool:
            cited = set(answer(context))
            return cited == self.required and cited <= set(context)

        return {
            "retrieval": self.required <= set(hits) and not self.stale.intersection(hits),
            "answer": supported(hits),
            "gold_answer": supported(sorted(self.required)),
        }


def freeze(cases: Sequence[EvidenceCase]) -> str:
    """Bind the suite to its families and evidence lineages before optimization."""
    seen: dict[str, Split] = {}
    records = []
    for case in cases:
        family = normalized_key(case.family)
        if not family or case.required & case.stale:
            raise ValueError("Invalid evidence family")
        lineages = []
        for document in case.required | case.stale:
            name, sep, revision = document.partition("@")
            if not normalized_key(name) or not sep or not revision.strip() or "@" in revision:
                raise ValueError("Invalid evidence lineage")
            lineages.append("doc:" + normalized_key(name))
        for key in ["family:" + family, *lineages]:
            if seen.setdefault(key, case.split) != case.split:
                raise ValueError("Contaminated partition")
        records.append([case.family, case.split, sorted(case.required), sorted(case.stale)])
    if set(seen.values()) != {"development", "calibration", "validation", "test"}:
        raise ValueError("Missing partition")
    return canonical_digest(records)


@dataclass(frozen=True)
class Label:
    family: str
    probability: float
    outcome: bool
    second_label: bool | None = None


def calibrate(fit: Sequence[Label], validation: Sequence[Label]) -> dict[str, float | int]:
    """Grid-fit temperature on independent binary labels, excluding disagreements."""
    fit, validation = tuple(fit), tuple(validation)
    if (
        not fit
        or not validation
        or {normalized_key(r.family) for r in fit} & {normalized_key(r.family) for r in validation}
    ):
        raise ValueError("Require disjoint calibration and validation")

    def score(data: Sequence[Label], temp: float) -> tuple[float, float]:
        loss = brier = 0.0
        count = 0
        for r in data:
            if (
                not normalized_key(r.family)
                or type(r.probability) not in (int, float)
                or not 0 <= r.probability <= 1
                or type(r.outcome) is not bool
                or (r.second_label is not None and type(r.second_label) is not bool)
            ):
                raise ValueError("Invalid calibration row")
            if r.second_label is not None and r.outcome != r.second_label:
                continue
            p = apply_temperature_scaling({"yes": r.probability, "no": 1 - r.probability}, temp)[
                "yes"
            ]
            loss -= math.log(max(1e-12, p if r.outcome else 1 - p))
            brier += (p - r.outcome) ** 2
            count += 1
        if not count:
            raise ValueError("No adjudicated labels")
        return loss / count, brier / count

    temp = min((1.0, 0.25, 0.5, 0.75, 1.5, 2.0, 4.0), key=lambda t: score(fit, t)[0])
    raw = score(validation, 1)
    scaled = score(validation, temp)
    return dict(
        temperature=temp,
        raw_log_loss=raw[0],
        scaled_log_loss=scaled[0],
        raw_brier=raw[1],
        scaled_brier=scaled[1],
        validation_rows=len(validation),
        disputed=sum(
            r.second_label is not None and r.outcome != r.second_label for r in validation
        ),
    )


def calibration_report(fit: Sequence[Label], validation: Sequence[Label]) -> dict[str, object]:
    """Summarize binary labels without sending either class into a live decision."""
    fit, validation = tuple(fit), tuple(validation)
    scores = calibrate(fit, validation)

    def agreement(rows: Sequence[Label]) -> dict[str, object]:
        matrix = [[0, 0], [0, 0]]
        for row in rows:
            if row.second_label is not None:
                matrix[int(row.outcome)][int(row.second_label)] += 1
        paired = sum(map(sum, matrix))
        agreed = matrix[0][0] + matrix[1][1]
        return dict(
            total=len(rows),
            paired=paired,
            matrix=matrix,
            unpaired=len(rows) - paired,
            scored=len(rows) - paired + agreed,
            agreement=agreed / paired if paired else None,
        )

    def bins(temp: float) -> list[dict[str, float | int | None]]:
        groups: list[list[tuple[float, bool]]] = [[] for _ in range(10)]
        for row in validation:
            if row.second_label is not None and row.second_label != row.outcome:
                continue
            p = apply_temperature_scaling(
                {"yes": row.probability, "no": 1 - row.probability}, temp
            )["yes"]
            groups[min(9, int(10 * p))].append((p, row.outcome))
        return [
            dict(
                lower=i / 10,
                upper=(i + 1) / 10,
                count=len(group),
                mean_probability=math.fsum(p for p, _ in group) / len(group) if group else None,
                observed=sum(y for _, y in group) / len(group) if group else None,
            )
            for i, group in enumerate(groups)
        ]

    improved = (
        scores["scaled_log_loss"] < scores["raw_log_loss"]
        and scores["scaled_brier"] < scores["raw_brier"]
    )
    return dict(
        sample_digest=canonical_digest([[asdict(r) for r in rows] for rows in (fit, validation)]),
        fit=agreement(fit),
        validation=agreement(validation),
        scores=scores,
        raw=bins(1),
        scaled=bins(scores["temperature"]),
        comparison="scaled" if improved else "raw",
        advisory=True,
    )
