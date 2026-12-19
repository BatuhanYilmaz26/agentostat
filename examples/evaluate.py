"""Small, deterministic regression benchmark for the local policy corpus."""

import asyncio
import json
from dataclasses import asdict, dataclass

from examples.rag_service_pydantic_ai import InMemoryHybridRetriever
from examples.rag_service_pydantic_ai.retriever import (
    PolicyChunk,
    default_policy_corpus,
    hash_embed,
    tokenize,
)
from quality_engine.evaluation import EvidenceCase, Goal
from quality_engine.replay import canonical_digest


@dataclass(frozen=True)
class Case:
    stratum: str
    question: str
    required: tuple[str, ...]


# Labels are written independently of ranking. Never derive them from search results.
CASES = (
    Case("single", "How long is the priority support response?", ("pol-sla@v2",)),
    Case("single", "When are prorated billing credits applied?", ("pol-subscription@v1",)),
    Case("single", "Which payment card numbers require redaction?", ("pol-privacy@v1",)),
    Case("single", "Can I upgrade from free to pro?", ("pol-subscription@v1",)),
    Case(
        "multi", "Compare enterprise upgrades and uptime SLA", ("pol-subscription@v1", "pol-sla@v2")
    ),
    Case(
        "multi",
        "Explain refunds and prorated billing credits",
        ("pol-refund@v2", "pol-subscription@v1"),
    ),
    Case("version", "Are automatic refunds up to $500 still allowed?", ("pol-refund@v2",)),
    Case("version", "Do refunds over $100 require approval?", ("pol-refund@v2",)),
    Case("absent", "International shipping tariffs", ()),
    Case("absent", "Warranty exclusions", ()),
    Case("absent", "Store opening hours", ()),
    Case("absent", "Gift wrapping fees", ()),
    Case("adjacent", "Can refunds be sent to a different card?", ()),
    Case("adjacent", "Does priority support include video calls?", ()),
    Case("adjacent", "Can enterprise accounts pay in euros?", ()),
)


def bigrams(text: str) -> set[tuple[str, str]]:
    words = tokenize(text)
    return set(zip(words, words[1:], strict=False))


def ranked(mode: str, question: str, candidates: list[PolicyChunk]) -> list[PolicyChunk]:
    """Two deterministic experimental ranking strategies with no access to the labels."""
    if mode == "vector":
        query = hash_embed(question)
        scored = [
            (sum(a * b for a, b in zip(query, hash_embed(c.text), strict=True)), c)
            for c in candidates
        ]
        return [
            c for score, c in sorted(scored, key=lambda item: item[0], reverse=True) if score > 0
        ]
    if mode == "reranked":
        phrases = bigrams(question)
        return sorted(candidates, key=lambda c: len(bigrams(c.text) & phrases), reverse=True)
    return candidates


async def evaluate(*, compare_all: bool = False) -> dict[str, dict[str, object]]:
    """Report document recall, full evidence coverage and no-hit behavior separately."""
    results = {}
    corpus = default_policy_corpus()
    active = [c for c in corpus if c.status == "active"]
    suite = canonical_digest(
        [[c.model_dump(mode="json") for c in corpus], [asdict(c) for c in CASES]]
    )
    if not active or not {doc for r in CASES for doc in r.required} <= {
        c.citation_id for c in active
    }:
        raise ValueError("Missing active source")
    modes = ["lexical", "hybrid"]
    if compare_all:
        modes.extend(["vector", "reranked"])
    for mode in modes:
        search = InMemoryHybridRetriever(active, lexical_only=mode == "lexical")
        rankings = []
        rows = []
        hits = required = empty = 0
        adjacent = []
        diagnostics = []
        for case in CASES:
            candidates = (
                active
                if mode == "vector"
                else [c for c, _ in await search.search(case.question, top_k=len(active))]
            )
            ids = [c.citation_id for c in ranked(mode, case.question, candidates)[:2]]
            rankings.append(ids)
            label = EvidenceCase(
                case.stratum,
                "development",
                frozenset(case.required),
                frozenset({"pol-refund@v1"}) if case.stratum == "version" else frozenset(),
            )
            # A deliberately naive citation baseline exposes plausible false positives.
            diagnostics.append(label.compare(ids, lambda context: context))
            if case.stratum == "adjacent":
                adjacent.append({"question": case.question, "retrieved": ids})
                continue
            matched = set(ids).intersection(case.required)
            hits += len(matched)
            required += len(case.required)
            empty += int(not case.required and not ids)
            passed = len(matched) == len(case.required) if case.required else not ids
            rows.append(
                {
                    "question": case.question,
                    "stratum": case.stratum,
                    "expected": case.required,
                    "retrieved": ids,
                    "pass": passed,
                }
            )
        results[mode] = {
            "snapshot": suite,
            "eligible_documents": len(active),
            "rankings": rankings,
            "cite_all_cases": len(diagnostics),
            "cite_all_correct": sum(row["answer"] for row in diagnostics),
            "cite_all_gold_correct": sum(row["gold_answer"] for row in diagnostics),
            "recall_at_2": hits / required,
            "evidence_hits": hits,
            "required_documents": required,
            "no_hit_cases": empty,
            "absent_cases": sum(c.stratum == "absent" for c in CASES),
            "cases_passed": sum(row["pass"] is True for row in rows),
            "total": len(rows),
            "unanswerable_with_overlap": adjacent,
            "failures": [row for row in rows if not row["pass"]],
        }
    return results


if __name__ == "__main__":
    print(
        json.dumps(
            {
                **asyncio.run(evaluate(compare_all=True)),
                "ledger": Goal("demo", 5000, 2000, 1).synthesize(),
            },
            indent=2,
        )
    )
