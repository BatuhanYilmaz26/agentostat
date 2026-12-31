"""Decide whether a semantic judge may be relied on, by comparing it with blinded human labels.

The positive class is a defect. A judge that approves everything agrees with people most of the
time when defects are rare, so agreement alone never qualifies it. The report leads with how many
defects it catches and how often it raises a false alarm.
"""

import random
from collections.abc import Mapping, Sequence
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from quality_engine.evaluation import cohens_kappa, normalized_key, safety_upper_bound
from quality_engine.replay.loader import canonical_digest


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class Question(_Record):
    """One criterion to decide for one piece of evidence."""

    case: str = Field(min_length=1, max_length=200)
    family: str = Field(min_length=1, max_length=200, description="Related cases share a family")
    criterion: str = Field(min_length=1, max_length=80)

    @property
    def key(self) -> tuple[str, str]:
        return self.case, self.criterion


class JudgeLabel(Question):
    """The reference answer. ``constructed`` labels come from whoever wrote the case."""

    source: Literal["human", "constructed"]
    passed: bool
    second: bool | None = None
    adjudicated: bool | None = Field(default=None, description="Settles a disagreement")

    @model_validator(mode="after")
    def adjudication_needs_a_dispute(self) -> Self:
        if self.adjudicated is not None and self.second in (None, self.passed):
            raise ValueError("Only a disagreement can be adjudicated")
        return self

    @property
    def truth(self) -> bool | None:
        if self.second is None or self.second == self.passed:
            return self.passed
        return self.adjudicated


class JudgeVerdict(_Record):
    """``passed`` is None when the judge failed, timed out or contradicted itself."""

    case: str
    criterion: str
    passed: bool | None


class Requirements(_Record):
    """Fix these before reading any verdict."""

    max_missed: float = Field(default=0.10, gt=0, lt=1, description="Upper bound on missed defects")
    max_false_alarm: float = Field(default=0.10, gt=0, lt=1)
    alpha: float = Field(default=0.05, gt=0, lt=0.5)


def audit_judge(
    judge: Mapping[str, str],
    labels: Sequence[JudgeLabel],
    verdicts: Sequence[JudgeVerdict],
    requirements: Requirements | None = None,
) -> dict[str, Any]:
    """Compare verdicts with labels per criterion. ``judge`` names the model and rubric digest."""
    needs = requirements or Requirements()
    if not judge or any(not value.strip() for value in judge.values()):
        raise ValueError("Name the judge that produced these verdicts")
    keys = [label.key for label in labels]
    answers = {(v.case, v.criterion): v.passed for v in verdicts}
    if not labels or len(set(keys)) != len(keys) or len(answers) != len(verdicts):
        raise ValueError("Require unique labels and verdicts")
    if set(answers) - set(keys):
        raise ValueError("A verdict has no label")
    names = sorted({label.criterion for label in labels})
    criteria = {
        name: _criterion([x for x in labels if x.criterion == name], answers, needs)
        for name in names
    }
    return {
        "judge": dict(judge),
        "requirements": needs.model_dump(),
        "sample_digest": canonical_digest(
            [
                [x.model_dump(mode="json") for x in sorted(labels, key=lambda x: x.key)],
                [
                    x.model_dump(mode="json")
                    for x in sorted(verdicts, key=lambda x: (x.case, x.criterion))
                ],
            ]
        ),
        "criteria": criteria,
        "qualified": all(not row["reasons"] for row in criteria.values()),
    }


def _criterion(
    rows: Sequence[JudgeLabel],
    answers: Mapping[tuple[str, str], bool | None],
    needs: Requirements,
) -> dict[str, Any]:
    matrix = [[0, 0], [0, 0]]  # Rows are the truth, columns the judge. Index 1 is a defect.
    people = [[0, 0], [0, 0]]
    errors: tuple[dict[str, bool], dict[str, bool]] = ({}, {})
    disputed = missing = 0
    for row in rows:
        if row.second is not None:
            people[not row.passed][not row.second] += 1
        truth, answer = row.truth, answers.get(row.key)
        if truth is None:
            disputed += 1
            continue
        if answer is None:
            missing += 1
            continue
        matrix[not truth][not answer] += 1
        # Related cases are not independent, so one wrong answer spoils its whole family.
        family = normalized_key(row.family)
        group = errors[not truth]
        group[family] = group.get(family, False) or truth != answer
    clean, defects = errors
    caught = matrix[1][1] / sum(matrix[1]) if sum(matrix[1]) else None
    alarms = matrix[0][1] / sum(matrix[0]) if sum(matrix[0]) else None
    missed_bound = safety_upper_bound(sum(defects.values()), len(defects), alpha=needs.alpha)
    alarm_bound = safety_upper_bound(sum(clean.values()), len(clean), alpha=needs.alpha)
    checks = {
        "labels_not_from_two_people": any(r.source != "human" or r.second is None for r in rows),
        "unresolved_disagreement": disputed > 0,
        "missing_verdicts": missing > 0,
        "missed_defects": missed_bound is None or missed_bound > needs.max_missed,
        "false_alarms": alarm_bound is None or alarm_bound > needs.max_false_alarm,
    }
    return {
        "labels": len(rows),
        "disputed": disputed,
        "missing": missing,
        "matrix": matrix,
        "defects_caught": caught,
        "false_alarm_rate": alarms,
        # Youden's J. Zero means the verdict says nothing about the truth.
        "net_detection": caught - alarms if caught is not None and alarms is not None else None,
        "kappa": cohens_kappa(matrix),
        "reviewer_kappa": cohens_kappa(people),
        "defect_families": len(defects),
        "clean_families": len(clean),
        "missed_upper_bound": missed_bound,
        "false_alarm_upper_bound": alarm_bound,
        "reasons": [name for name, failed in checks.items() if failed],
    }


def _blind(question: Question, seed: int) -> str:
    return canonical_digest([seed, question.case, question.criterion])[7:23]


def label_sheet(
    questions: Sequence[Question],
    evidence: Mapping[str, Any],
    rubrics: Mapping[str, str],
    *,
    seed: int,
) -> list[dict[str, Any]]:
    """Rows for one reviewer. Case names are replaced because they often give the answer away."""
    rows = [
        {
            "id": _blind(question, seed),
            "question": rubrics[question.criterion],
            "evidence": evidence[question.case],
            "pass": None,
        }
        for question in questions
    ]
    if not rows or len({row["id"] for row in rows}) != len(rows):
        raise ValueError("Require unique questions")
    random.Random(seed).shuffle(rows)
    return rows


def read_sheets(
    questions: Sequence[Question],
    first: Sequence[Mapping[str, Any]],
    second: Sequence[Mapping[str, Any]],
    *,
    seed: int,
) -> list[JudgeLabel]:
    """Join two completed sheets. Unanswered or foreign rows are errors, never defaults."""
    expected = {_blind(question, seed): question for question in questions}
    answers = []
    for sheet in (first, second):
        found = {row.get("id"): row.get("pass") for row in sheet}
        if len(found) != len(sheet) or set(found) != set(expected):
            raise ValueError("The sheet does not match these questions and this seed")
        if any(type(value) is not bool for value in found.values()):
            raise ValueError("Answer every row with true or false")
        answers.append(found)
    return [
        JudgeLabel(
            **question.model_dump(), source="human", passed=answers[0][key], second=answers[1][key]
        )
        for key, question in expected.items()
    ]
