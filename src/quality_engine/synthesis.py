"""Bounded search over synthetic transfers. No adapter to a real tool is accepted."""

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace

from quality_engine.evaluation import Goal, Transfer
from quality_engine.replay import canonical_digest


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
