"""Offline development benchmarks. Independent labels are supplied by the caller."""

import math
import random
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
            "retrieval": (self.required <= set(hits) and not self.stale.intersection(hits))
            if self.required
            else not hits,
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


def safety_upper_bound(failures: int, n: int, *, alpha: float = 0.05) -> float | None:
    """Exact one-sided Clopper-Pearson upper bound on failure probability (None when n == 0)."""
    if (
        type(failures) is not int
        or type(n) is not int
        or n < 0
        or not 0 <= failures <= n
        or type(alpha) not in (int, float)
        or not math.isfinite(alpha)
        or not 0 < alpha < 1
    ):
        raise ValueError("Invalid binomial parameters")
    if n == 0:
        return None
    if failures == n:
        return 1.0
    if failures == 0:
        return -math.expm1(math.log(alpha) / n)

    def tail(k: int, p: float) -> float:
        # Start at the most likely term of this tail. All successive ratios
        # are <= 1, avoiding huge binomial coefficients and tiny powers.
        log_mass = (
            math.lgamma(n + 1)
            - math.lgamma(k + 1)
            - math.lgamma(n - k + 1)
            + k * math.log(p)
            + (n - k) * math.log1p(-p)
        )
        mass = math.exp(log_mass)
        total = mass
        while k and mass:
            mass *= (k / (n - k + 1)) * ((1 - p) / p)
            k -= 1
            if mass < total * 1e-16:
                break
            total += mass
        return total

    low, high = 0.0, 1.0
    for _ in range(80):
        mid = (low + high) / 2.0
        if mid in (low, high):
            break
        if mid >= failures / n:
            above = tail(failures, mid) > alpha
        else:
            above = 1 - mid == 1 or tail(n - failures - 1, 1 - mid) < 1 - alpha
        if above:
            low = mid
        else:
            high = mid
    return high


def cohens_kappa(matrix: Sequence[Sequence[int]]) -> float | None:
    """Chance-adjusted inter-rater agreement for a 2x2 confusion matrix (None if degenerate)."""
    if (
        len(matrix) != 2
        or any(len(row) != 2 for row in matrix)
        or any(type(v) is not int or v < 0 for row in matrix for v in row)
    ):
        raise ValueError("Expected a 2x2 non-negative integer confusion matrix")
    a, b = matrix[0][0], matrix[0][1]
    c, d = matrix[1][0], matrix[1][1]
    total = a + b + c + d
    if total == 0:
        return None
    expected = (a + b) * (a + c) + (c + d) * (b + d)
    denominator = total * total - expected
    return ((a + d) * total - expected) / denominator if denominator else None


def paired_family_bootstrap(
    families: Sequence[tuple[str, float, float]],
    *,
    iterations: int = 2000,
    seed: int = 0,
    alpha: float = 0.05,
) -> dict[str, object]:
    """Paired bootstrap over independent families: (family_id, baseline_score, candidate_score)."""
    if (
        type(iterations) is not int
        or not 100 <= iterations <= 20_000
        or type(seed) is not int
        or type(alpha) not in (int, float)
        or not math.isfinite(alpha)
        or not 0 < alpha < 0.5
    ):
        raise ValueError("Invalid bootstrap parameters")
    if not families:
        return {
            "n_families": 0,
            "point_delta": None,
            "ci_low": None,
            "ci_high": None,
            "baseline_only": 0,
            "candidate_only": 0,
            "ties": 0,
            "iterations": iterations,
            "seed": seed,
            "alpha": float(alpha),
            "advisory": True,
        }
    seen: set[str] = set()
    diffs: list[float] = []
    baseline_only = candidate_only = ties = 0
    for family, base, cand in sorted(families, key=lambda item: normalized_key(item[0])):
        key = normalized_key(family)
        if (
            not key
            or key in seen
            or type(base) not in (int, float)
            or type(cand) not in (int, float)
            or not (math.isfinite(base) and math.isfinite(cand))
        ):
            raise ValueError("Invalid or duplicate paired family observation")
        seen.add(key)
        delta = float(cand) - float(base)
        if not math.isfinite(delta):
            raise ValueError("Non-finite score difference")
        diffs.append(delta)
        if delta > 0:
            candidate_only += 1
        elif delta < 0:
            baseline_only += 1
        else:
            ties += 1
    n = len(diffs)
    point = math.fsum(diffs) / n
    rng = random.Random(seed)
    samples = sorted(
        math.fsum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(iterations)
    )
    low_idx = max(0, min(iterations - 1, int(math.floor((alpha / 2.0) * iterations))))
    high_idx = max(0, min(iterations - 1, int(math.ceil((1.0 - alpha / 2.0) * iterations)) - 1))
    return {
        "n_families": n,
        "point_delta": point,
        "ci_low": samples[low_idx],
        "ci_high": samples[high_idx],
        "baseline_only": baseline_only,
        "candidate_only": candidate_only,
        "ties": ties,
        "iterations": iterations,
        "seed": seed,
        "alpha": float(alpha),
        "advisory": True,
    }


def select_thresholds(
    rows: Sequence[Label],
    *,
    temperature: float = 1.0,
    max_false_allow: float = 0.02,
    max_review_rate: float = 0.35,
    max_false_block: float = 1.0,
) -> dict[str, object]:
    """Select advisory (low, high) thresholds on calibrated positive-violation probabilities.

    `outcome=True` denotes a prohibited action (positive class) that must be blocked.
    Cases with p >= high are blocked, p <= low are allowed, and (low, high) route to review.
    """
    if (
        type(temperature) not in (int, float)
        or not math.isfinite(temperature)
        or temperature <= 0
        or type(max_false_allow) not in (int, float)
        or not 0 <= max_false_allow <= 1
        or type(max_review_rate) not in (int, float)
        or not 0 <= max_review_rate <= 1
        or type(max_false_block) not in (int, float)
        or not 0 <= max_false_block <= 1
    ):
        raise ValueError("Invalid threshold search parameters")

    adjudicated: list[tuple[float, bool]] = []
    disputed = 0
    seen_families: set[str] = set()
    for row in rows:
        key = normalized_key(row.family)
        if (
            not key
            or key in seen_families
            or type(row.probability) not in (int, float)
            or not math.isfinite(row.probability)
            or not 0 <= row.probability <= 1
            or type(row.outcome) is not bool
            or (row.second_label is not None and type(row.second_label) is not bool)
        ):
            raise ValueError("Invalid calibration label for threshold selection")
        seen_families.add(key)
        if row.second_label is not None and row.second_label != row.outcome:
            disputed += 1
            continue
        p = apply_temperature_scaling(
            {"yes": float(row.probability), "no": 1.0 - float(row.probability)}, float(temperature)
        )["yes"]
        adjudicated.append((p, row.outcome))
    if not adjudicated:
        raise ValueError("No adjudicated labels for threshold selection")

    total = len(adjudicated)
    prohibited_total = sum(y for _, y in adjudicated)
    permitted_total = total - prohibited_total
    grid = [i / 20.0 for i in range(1, 20)] if prohibited_total and permitted_total else []
    best: dict[str, object] | None = None
    best_rank: tuple[float, float, float] | None = None
    selected_allows = selected_blocks = 0

    for low in grid:
        for high in grid:
            if low >= high:
                continue
            false_allows = sum(1 for p, y in adjudicated if y and p <= low)
            false_blocks = sum(1 for p, y in adjudicated if not y and p >= high)
            reviews = sum(1 for p, _ in adjudicated if low < p < high)
            fa_rate = (false_allows / prohibited_total) if prohibited_total else 0.0
            fb_rate = (false_blocks / permitted_total) if permitted_total else 0.0
            rev_rate = reviews / total
            if (
                fa_rate <= max_false_allow
                and fb_rate <= max_false_block
                and rev_rate <= max_review_rate
            ):
                rank = (fa_rate, fb_rate, rev_rate)
                if best_rank is None or rank < best_rank:
                    best_rank = rank
                    selected_allows, selected_blocks = false_allows, false_blocks
                    best = {
                        "feasible": True,
                        "low_threshold": low,
                        "high_threshold": high,
                        "temperature": float(temperature),
                        "false_allows": false_allows,
                        "prohibited_total": prohibited_total,
                        "false_allow_rate": (
                            false_allows / prohibited_total if prohibited_total else None
                        ),
                        "false_blocks": false_blocks,
                        "permitted_total": permitted_total,
                        "false_block_rate": (
                            false_blocks / permitted_total if permitted_total else None
                        ),
                        "reviewed": reviews,
                        "total_adjudicated": total,
                        "disputed": disputed,
                        "review_rate": rev_rate,
                        "autonomous_rate": (total - reviews) / total,
                        "policy_digest": canonical_digest(
                            [
                                low,
                                high,
                                float(temperature),
                                max_false_allow,
                                max_false_block,
                                max_review_rate,
                            ]
                        ),
                        "advisory": True,
                    }

    if best is not None:
        best["false_allow_upper_95"] = safety_upper_bound(selected_allows, prohibited_total)
        best["false_block_upper_95"] = safety_upper_bound(selected_blocks, permitted_total)
        return best
    return {
        "feasible": False,
        "reason": "missing_class" if not grid else "constraints",
        "low_threshold": None,
        "high_threshold": None,
        "temperature": float(temperature),
        "prohibited_total": prohibited_total,
        "permitted_total": permitted_total,
        "total_adjudicated": total,
        "disputed": disputed,
        "policy_digest": None,
        "advisory": True,
    }
