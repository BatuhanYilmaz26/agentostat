"""Optional GEPA grouped scoring. The host owns the optimizer and reflection budget."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from threading import Lock
from typing import Any

from quality_engine.drafts import Trial, validate_trials
from quality_engine.evaluation import normalized_key


@dataclass(frozen=True)
class Proposal:
    text: str
    pairs: int


def propose(
    optimize_anything: Callable[..., Any],
    *,
    seed: str,
    development: Sequence[Trial],
    evaluate: Callable[[str, str], str],
    config: object,
    max_pairs: int,
    forbidden: frozenset[str],
) -> Proposal:
    """Search synthetic development rows only. Preserve validation for independent search()."""
    development = tuple(development)
    groups = validate_trials(development)
    if (
        not development
        or set(groups.values()) != {"development"}
        or any(normalized_key(name) in groups for name in forbidden)
        or type(max_pairs) is not int
        or max_pairs < 1
        or config is None
        or not seed.strip()
    ):
        raise ValueError("Invalid training scope")
    permitted = frozenset(development)
    count = 0
    lock = Lock()
    scored: set[str] = set()

    def batch(pairs: list[tuple[str, Trial]]) -> list[tuple[float, dict[str, bool]]]:
        nonlocal count
        if not pairs or any(
            not isinstance(text, str)
            or not text.strip()
            or len(text) > 4096
            or row not in permitted
            for text, row in pairs
        ):
            raise ValueError("Invalid evaluation input")
        with lock:
            if count + len(pairs) > max_pairs:
                raise ValueError("Evaluation budget exceeded")
            count += len(pairs)
        output = []
        for text, row in pairs:
            ok = evaluate(text, row.query) == row.gold
            output.append((float(ok), {"matched": ok}))
            with lock:
                scored.add(text)
        return output

    result = optimize_anything(
        seed_candidate=seed, batch_evaluator=batch, dataset=list(development), config=config
    )
    best = result.best_candidate
    if not isinstance(best, str) or best not in scored:
        raise ValueError("Unscored candidate")
    return Proposal(best, count)
