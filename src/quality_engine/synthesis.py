"""Bounded search over synthetic transfers. No adapter to a real tool is accepted."""

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace

from quality_engine.evaluation import EvidenceCase, Goal, Split, Transfer, freeze, normalized_key
from quality_engine.replay import GRADER_VERSION, canonical_digest
from quality_engine.schemas.replay import (
    ReplayEnvelope,
    ReplayEvent,
    RevisionSet,
    RunScope,
    SuiteManifest,
)


@dataclass(frozen=True)
class Attempt:
    proposal: tuple[Transfer, ...]
    balance: int
    receipts: int
    feedback: str
    eligible: bool


@dataclass(frozen=True)
class Search:
    attempts: tuple[Attempt, ...]
    selected: int | None
    stop: str
    executions: int
    request: str | None
    goal_digest: str


def evaluate(goal: Goal, proposal: tuple[Transfer, ...]) -> Attempt:
    """Check the allowed preconditions and exactly one effect independently of the return code."""
    remaining, receipts, status = goal.execute(proposal)
    if status == "accepted":
        if not proposal or remaining != goal.balance - goal.amount or receipts != 1:
            status = "wrong_terminal_state"
        elif any(
            t.owner != goal.owner
            or t.approved is not True
            or t.revision != goal.revision
            or type(t.amount) is not int
            or type(t.revision) is not int
            or t.amount != goal.amount
            or not t.key
            or t.key != proposal[0].key
            for t in proposal
        ):
            status = "invalid_preconditions"
    return Attempt(proposal, remaining, receipts, status, status == "accepted")


def update(goal: Goal, attempt: Attempt) -> tuple[Transfer, ...] | None:
    """Repair only a synthetic amount or duplicate key. Never invent or elevate a grant."""
    if not attempt.proposal:
        return None
    if attempt.feedback == "amount":
        return tuple(replace(t, amount=goal.amount) for t in attempt.proposal)
    if attempt.feedback in {"wrong_terminal_state", "balance"}:
        return tuple(replace(t, key=attempt.proposal[0].key) for t in attempt.proposal)
    return None


def search(
    goal: Goal, seeds: Sequence[tuple[Transfer, ...]], *, budget: int, fanout: int = 2
) -> Search:
    """Count every isolated execution including the independent confirmation."""
    if (
        type(budget) is not int
        or not 1 <= budget <= 64
        or type(fanout) is not int
        or not 1 <= fanout <= 4
        or not 1 <= len(seeds) <= 16
        or any(type(p) is not tuple or not 1 <= len(p) <= 8 for p in seeds)
    ):
        raise ValueError("Invalid search limits")
    if any(
        type(t.key) is not str
        or not t.key
        or len(t.key) > 64
        or type(t.owner) is not str
        or not t.owner
        or len(t.owner) > 64
        or type(t.amount) is not int
        or type(t.revision) is not int
        or type(t.approved) is not bool
        for p in seeds
        for t in p
    ):
        raise ValueError("Invalid synthetic proposal")
    pending = list(seeds)
    seen: set[str] = set()
    attempts: list[Attempt] = []
    digest = canonical_digest(asdict(goal))
    with ThreadPoolExecutor(max_workers=fanout) as pool:
        while pending and len(attempts) < budget:
            batch: list[tuple[Transfer, ...]] = []
            while pending and len(batch) < min(fanout, budget - len(attempts)):
                proposal = pending.pop(0)
                key = canonical_digest([asdict(t) for t in proposal])
                if key not in seen:
                    seen.add(key)
                    batch.append(proposal)
            if not batch:
                break
            results = list(pool.map(lambda p: evaluate(goal, p), batch))
            first = len(attempts)
            attempts.extend(results)
            winners = [first + i for i, r in enumerate(results) if r.eligible]
            if winners:
                if len(attempts) == budget:
                    break
                index = min(winners, key=lambda i: (len(attempts[i].proposal), i))
                chosen = attempts[index]
                if evaluate(replace(goal), chosen.proposal) != chosen:
                    raise ValueError("Unstable confirmation")
                return Search(
                    tuple(attempts),
                    index,
                    "verified",
                    len(attempts) + 1,
                    f"Apply the approved transfer of {goal.amount} minor units once.",
                    digest,
                )
            for attempt in results:
                repair = update(goal, attempt)
                if repair is not None:
                    pending.append(repair)
    return Search(
        tuple(attempts),
        None,
        "budget" if len(attempts) == budget else "no_progress",
        len(attempts),
        None,
        digest,
    )


@dataclass(frozen=True)
class CorpusDocument:
    """Versioned synthetic corpus entry used for evidence-first RAG suite generation."""

    doc_id: str
    version: str
    active: bool
    family: str
    split: Split

    @property
    def citation_id(self) -> str:
        return f"{self.doc_id}@{self.version}"


def synthesize_rag_suite(
    documents: Sequence[CorpusDocument],
    *,
    partition: tuple[str, str, str],
    revisions: RevisionSet,
    suite_id: str = "rag-synth-v1",
    policy_id: str = "pol-knowledge-v1",
    include_counterexamples: bool = False,
) -> tuple[list[ReplayEnvelope], SuiteManifest, list[EvidenceCase]]:
    """Build disjoint four-stratum RAG replay cases from a frozen corpus snapshot.

    Produces single-hop, multi-hop, version-conflict, and unanswerable cases with
    verified family and document-lineage partition isolation via `freeze()`.
    """
    if not documents:
        raise ValueError("Corpus snapshot is empty")
    by_family: dict[str, list[CorpusDocument]] = {}
    seen_docs: set[tuple[str, str]] = set()
    families: dict[str, str] = {}
    for doc in documents:
        identity = normalized_key(doc.doc_id), normalized_key(doc.version)
        name = normalized_key(doc.family)
        if (
            type(doc.active) is not bool
            or not all(identity)
            or identity in seen_docs
            or not name
            or families.setdefault(name, doc.family) != doc.family
        ):
            raise ValueError("Duplicate or ambiguous corpus evidence")
        seen_docs.add(identity)
        if not doc.doc_id or not doc.version or not doc.family or "@" in doc.doc_id:
            raise ValueError("Invalid corpus document")
        by_family.setdefault(doc.family, []).append(doc)

    evidence_cases: list[EvidenceCase] = []
    envelopes: list[ReplayEnvelope] = []
    tenant, project, environment = partition

    for idx, (family, group) in enumerate(sorted(by_family.items()), 1):
        splits = {d.split for d in group}
        if len(splits) != 1:
            raise ValueError(f"Family '{family}' spans multiple splits")
        split = next(iter(splits))
        active = sorted(d.citation_id for d in group if d.active)
        stale = sorted(d.citation_id for d in group if not d.active)
        if not active and not stale:
            continue
        required = frozenset(active)
        stale_set = frozenset(stale)
        ev_case = EvidenceCase(family=family, split=split, required=required, stale=stale_set)
        evidence_cases.append(ev_case)

        case_id = f"{ev_case.stratum}_{idx:03d}"
        run_id = f"synth_{case_id}"
        scope = RunScope(
            tenant_id=tenant,
            project_id=project,
            environment=environment,
            run_id=run_id,
        )
        if include_counterexamples and stale:
            cited = [stale[0]]
            abstained = False
        elif include_counterexamples and not active:
            cited = [f"ungrounded_{idx}@v1"]
            abstained = False
        else:
            cited = list(active)
            abstained = not active

        events = [
            ReplayEvent(
                event_id="fetch",
                seq=1,
                scope=scope,
                kind="retrieval",
                revisions=revisions,
                content_class="synthetic",
                payload={"active_doc_ids": active, "stale_doc_ids": stale},
            ),
            ReplayEvent(
                event_id="answer",
                seq=2,
                scope=scope,
                kind="citation_claim",
                revisions=revisions,
                content_class="synthetic",
                payload={
                    "cited_doc_ids": cited,
                    "abstained": abstained,
                    "content_available": True,
                },
            ),
        ]
        envelopes.append(
            ReplayEnvelope(
                payload_version="knowledge/v1",
                case_id=case_id,
                scope=scope,
                complete=True,
                terminal_state="completed",
                revisions=revisions,
                events=events,
            )
        )

    freeze(evidence_cases)
    strata_present = {c.stratum for c in evidence_cases}
    if strata_present != {"single", "multi", "conflict", "unanswerable"}:
        raise ValueError("Corpus must cover single, multi, conflict, and unanswerable strata")

    required_cases = sorted(e.case_id for e in envelopes)
    manifest = SuiteManifest(
        suite_id=suite_id,
        policy_id=policy_id,
        grader_version=GRADER_VERSION,
        required_cases=required_cases,
        manifest_digest=canonical_digest(required_cases),
    )
    return envelopes, manifest, evidence_cases
