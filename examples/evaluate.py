"""Small, deterministic regression benchmark for the local policy corpus."""

import asyncio
import json
from dataclasses import dataclass

from examples.rag_service_pydantic_ai import InMemoryHybridRetriever
from quality_engine.evaluation import EvidenceCase, Goal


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


async def evaluate() -> dict[str, dict[str, object]]:
    """Report document recall, full evidence coverage and no-hit behavior separately."""
    results = {}
    for mode in ("lexical", "hybrid"):
        search = InMemoryHybridRetriever(lexical_only=mode == "lexical")
        rows = []
        hits = required = empty = 0
        adjacent = []
        diagnostics = []
        for case in CASES:
            docs = await search.search(case.question, top_k=2)
            ids = [chunk.citation_id for chunk, _ in docs]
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
            {**asyncio.run(evaluate()), "ledger": Goal("demo", 5000, 2000, 1).synthesize()},
            indent=2,
        )
    )
