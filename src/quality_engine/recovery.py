"""Check a quarantined restore against an independently retained change journal."""

import argparse
import asyncio
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import asyncpg
from pydantic import TypeAdapter

from quality_engine.projection import Change, Projection
from quality_engine.replay import canonical_digest
from quality_engine.review_server import boundary, check_role, transaction
from quality_engine.schemas.replay import ScopeToken
from quality_engine.service import Principal


@dataclass(frozen=True)
class Snapshot:
    scope: str
    history: tuple[tuple[int, str, str, str, str | None], ...]

    @property
    def digest(self) -> str:
        return canonical_digest([self.scope, self.history])

    @classmethod
    def read(cls, source: Projection) -> "Snapshot":
        uri = source.path.resolve(strict=True).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            rows = db.execute(
                """
                SELECT j.position,j.item,j.action,j.fingerprint,e.created
                FROM journal j LEFT JOIN erasure_time e USING(scope,position)
                WHERE j.scope=? ORDER BY j.position LIMIT 100001
            """,
                (source.boundary,),
            ).fetchall()
        if not rows or len(rows) > 100000:
            raise ValueError("Missing or oversized journal")
        return cls(source.boundary, tuple(rows))


@dataclass(frozen=True)
class RecoveryTarget:
    principal: Principal
    snapshot: Snapshot
    checkpoint: str


async def recover(
    pool: Any,
    p: Principal,
    snapshot: Snapshot,
    *,
    checkpoint: str,
    database: str,
    apply: bool = False,
) -> int:
    """Reject divergence, non-deletion losses or missing evidence. Never reconstruct ballots."""
    return await recover_many(
        pool, [RecoveryTarget(p, snapshot, checkpoint)], database=database, apply=apply
    )


async def _plan(conn: Any, snapshot: Snapshot) -> list[Change]:
    scope = snapshot.scope
    pending: list[Change] = []
    rows = await conn.fetch(
        """SELECT position,item,action,created FROM agentostat.changes
        WHERE boundary=$1 ORDER BY position LIMIT 100001""",
        scope,
    )
    if len(rows) > len(snapshot.history):
        raise ValueError("Projection is behind")
    for idx, r in enumerate(rows):
        event = Change(
            position=r["position"],
            item=r["item"],
            action=r["action"],
            created=r["created"].isoformat(),
        )
        if canonical_digest(event.model_dump()) != snapshot.history[idx][3]:
            raise ValueError("Divergent history")
    erased = {r["item"] for r in rows if r["action"] == "erase"}
    submitted = {r["item"] for r in rows if r["action"] == "submit"}
    stored = await conn.fetch(
        """SELECT item,state IS NULL AS gone FROM agentostat.reviews
                WHERE boundary=$1 LIMIT 100001""",
        scope,
    )
    if {r["item"] for r in stored} != submitted or {
        r["item"] for r in stored if r["gone"]
    } != erased:
        raise ValueError("Review and event history differ")
    tail = snapshot.history[len(rows) :]
    for position, item, action, fingerprint, created in tail:
        if action != "erase" or not created or item not in submitted or item in erased:
            raise ValueError("Full recovery needed")
        event = Change(position=position, item=item, action="erase", created=created)
        timestamp = datetime.fromisoformat(created)
        if canonical_digest(event.model_dump()) != fingerprint or timestamp.tzinfo is None:
            raise ValueError("Invalid deletion record")
        erased.add(item)
        pending.append(event)
    return pending


async def recover_many(
    pool: Any, targets: list[RecoveryTarget], *, database: str, apply: bool = False
) -> int:
    """Preflight every authorized journal before replaying interleaved erasures."""
    if not 1 <= len(targets) <= 64 or sum(len(t.snapshot.history) for t in targets) > 100000:
        raise ValueError("Invalid recovery batch size")
    by_scope: dict[str, RecoveryTarget] = {}
    positions: set[int] = set()
    for target in targets:
        scope = boundary(target.principal)
        journal = target.snapshot
        if (
            scope in by_scope
            or scope != journal.scope
            or not journal.history
            or journal.digest != target.checkpoint
        ):
            raise ValueError("Untrusted journal")
        last = 0
        for position, *_ in journal.history:
            if position <= last or position in positions:
                raise ValueError("Conflicting journal positions")
            positions.add(position)
            last = position
        by_scope[scope] = target
    pending: dict[int, tuple[str, Change]] = {}
    async with transaction(pool, targets[0].principal) as conn:
        if await conn.fetchval("SELECT current_database()") != database:
            raise ValueError("Wrong restore target")
        # A stable lock order keeps overlapping recovery jobs from deadlocking.
        for scope in sorted(by_scope):
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,0))", scope)
        for scope, target in by_scope.items():
            await conn.execute("SELECT set_config('agentostat.boundary',$1,true)", scope)
            for event in await _plan(conn, target.snapshot):
                pending[event.position] = (scope, event)
        if pending:
            first = min(pending)
            if max(positions - pending.keys(), default=0) >= first or max(
                pending
            ) - first + 1 != len(pending):
                raise ValueError("Sequence gap. Restore a fresh copy from recovery logs")
        if not apply:
            return len(pending)
        for position, (scope, event) in sorted(pending.items()):
            await conn.execute("SELECT set_config('agentostat.boundary',$1,true)", scope)
            timestamp = datetime.fromisoformat(event.created)
            item = event.item
            checkpoint = by_scope[scope].checkpoint
            changed = await conn.execute(
                """UPDATE agentostat.reviews SET state=NULL
                WHERE boundary=$1 AND item=$2 AND state IS NOT NULL""",
                scope,
                item,
            )
            if changed != "UPDATE 1":
                raise ValueError("Unknown record")
            replayed = await conn.fetchval(
                """INSERT INTO agentostat.changes
                (boundary,item,action,created,actor) VALUES($1,$2,'erase',$3,$4)
                RETURNING position""",
                scope,
                item,
                timestamp,
                canonical_digest(["recovery", checkpoint]),
            )
            if position != replayed:
                raise ValueError("Sequence gap. Restore a fresh copy from recovery logs")
        return len(pending)


def _principal(partition: str) -> Principal:
    region, tenant, project, env = TypeAdapter(list[ScopeToken]).validate_python(
        partition.split("/")
    )
    return Principal((tenant, project, env), region, frozenset())


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("journal", type=Path)
    parser.add_argument("partition", help="region/tenant/project/environment")
    parser.add_argument("--checkpoint")
    parser.add_argument("--database")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--include",
        nargs=3,
        action="append",
        default=[],
        metavar=("JOURNAL", "PARTITION", "CHECKPOINT"),
    )
    args = parser.parse_args()
    if args.include and (len(args.include) > 63 or not args.database or not args.checkpoint):
        parser.error("Provide up to 63 extra targets with a database and primary checkpoint")
    p = _principal(args.partition)
    source = Projection(args.journal, boundary(p))
    snapshot = await asyncio.to_thread(Snapshot.read, source)
    if not args.checkpoint and not args.database and not args.apply:
        print(json.dumps(dict(checkpoint=snapshot.digest, through=snapshot.history[-1][0])))
        return
    if not args.database or not args.checkpoint:
        parser.error("Provide the quarantined database name and trusted checkpoint")
    targets = [RecoveryTarget(p, snapshot, args.checkpoint)]
    total = len(snapshot.history)
    for path, partition, checkpoint in args.include:
        other = _principal(partition)
        extra = await asyncio.to_thread(Snapshot.read, Projection(Path(path), boundary(other)))
        total += len(extra.history)
        if total > 100000:
            parser.error("Invalid recovery batch size")
        targets.append(RecoveryTarget(other, extra, checkpoint))
    async with asyncpg.create_pool(
        os.environ["AGENTOSTAT_RESTORE_URL"],
        min_size=1,
        max_size=1,
        init=check_role,
        timeout=10,
        command_timeout=60,
    ) as pool:
        count = await recover_many(pool, targets, database=args.database, apply=args.apply)
        print(json.dumps(dict(erasures=count, applied=args.apply)))


if __name__ == "__main__":
    asyncio.run(main())
