"""Offline GEPA versus exhaustive and manual retrieval rules on synthetic version histories."""

import argparse
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from gepa.optimize_anything import EngineConfig, GEPAConfig, ReflectionConfig, optimize_anything

from quality_engine.drafts import Trial, validate_trials
from quality_engine.optimizer import propose
from quality_engine.replay import canonical_digest

RULES = ("first", "last", "newest", "effective")


@dataclass(frozen=True)
class Document:
    revision: int
    enabled: bool


def select(rule: str, query: str) -> str:
    if rule not in RULES:
        raise ValueError("Unapproved strategy")
    cutoff, records = query.split(":")
    docs = [Document(abs(int(v)), int(v) > 0) for v in records.split(",")]
    if rule == "effective":
        docs = [d for d in docs if d.enabled and d.revision <= int(cutoff)]
    if not docs:
        return "abstain"
    if rule in ("newest", "effective"):
        return str(max(d.revision for d in docs))
    return str(docs[0 if rule == "first" else -1].revision)


def feedback(
    candidate: dict[str, str],
    reflective_dataset: Mapping[str, Sequence[Mapping[str, Any]]],
    components_to_update: list[str],
) -> dict[str, str]:
    """Only choose reviewed rules. Send no data to an external reflector."""
    (key,) = components_to_update
    rows = reflective_dataset[key]
    if not rows or candidate[key] not in RULES:
        raise ValueError("Missing or invalid feedback")
    return {key: "effective" if any(r["matched"] is False for r in rows) else candidate[key]}


def fixture() -> list[Trial]:
    return [
        Trial("policy", "development", "3:1,3,4", "3"),
        Trial("rates", "development", "2:-2,1,3", "1"),
        Trial("hours", "validation", "5:2,5,-6", "5"),
        Trial("orders", "validation", "1:-1,2", "abstain"),
        Trial("travel", "test", "7:9,-7,4,6", "6"),
        Trial("shipping", "test", "5:-5,8", "abstain"),
        Trial("returns", "test", "4:4,1,3", "4"),
    ]


def benchmark(root: Path, rows: Sequence[Trial]) -> dict[str, Any]:
    if len({r.family for r in rows}) != len(rows) or len({r.query for r in rows}) != len(rows):
        raise ValueError("Repeated family or query")
    dev, val, test = (
        [r for r in rows if r.split == s] for s in ("development", "validation", "test")
    )
    if not dev or not val or not test:
        raise ValueError("Missing independent split")
    validate_trials(rows)
    root.mkdir(exist_ok=False, parents=True)
    budget = len(dev) * len(RULES)
    config = GEPAConfig(
        engine=EngineConfig(
            seed=0,
            max_metric_calls=budget,
            max_candidate_proposals=1,
            use_cloudpickle=False,
            parallel=False,
        ),
        reflection=ReflectionConfig(
            custom_candidate_proposer=feedback,
            reflection_lm=None,
            reflection_minibatch_size=len(dev),
        ),
    )
    winner = propose(
        optimize_anything,
        seed="first",
        development=dev,
        evaluate=select,
        config=config,
        max_pairs=budget,
        forbidden=frozenset(r.family for r in val + test),
    )
    if winner.pairs != budget or winner.text not in RULES:
        raise ValueError("Unmatched budget or invalid rule")

    def grade(rule: str, cases: Sequence[Trial]) -> int:
        return sum(select(rule, c.query) == c.gold for c in cases)

    candidates = {
        "manual": "newest",
        "simple": max(RULES, key=lambda r: grade(r, dev)),
        "gepa": winner.text,
    }
    validation = {arm: grade(rule, val) for arm, rule in candidates.items()}
    selected = max(validation, key=lambda arm: validation[arm])
    manifest = dict(
        suite=canonical_digest([asdict(r) for r in rows]),
        rules=candidates,
        development_pairs=dict(manual=0, simple=budget, gepa=winner.pairs),
        validation=validation,
        validation_size=len(val),
        selected=selected,
    )
    with (root / "selection.json").open("x", encoding="utf-8") as f:
        json.dump(manifest, f, sort_keys=True)
    # No test row is scored before the selection manifest has been written.
    scores = {arm: grade(rule, test) for arm, rule in candidates.items()}
    result = dict(
        selection_digest=canonical_digest(manifest),
        scores=scores,
        test_size=len(test),
        state="draft"
        if validation[selected] == len(val) and scores[selected] == len(test)
        else "blocked",
    )
    with (root / "report.json").open("x", encoding="utf-8") as f:
        json.dump(result, f, sort_keys=True)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    result = benchmark(parser.parse_args().output, fixture())
    print(json.dumps(result))
    raise SystemExit(0 if result["state"] == "draft" else 1)
