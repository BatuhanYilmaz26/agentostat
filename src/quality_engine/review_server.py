"""Transactional review API for operator-managed PostgreSQL."""

import asyncio
import json
import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import asyncpg
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from quality_engine.identity import Access, Record, health
from quality_engine.replay import canonical_digest
from quality_engine.review import RUBRIC, Criterion, Label, review
from quality_engine.rollout import OPERATIONS, record
from quality_engine.schemas.replay import (
    MAX_LINE_BYTES,
    DigestToken,
    ScopeToken,
    parse_replay_line,
    reject_duplicate_keys,
)
from quality_engine.service import Principal, Quota

SCHEMA = """
CREATE SCHEMA agentostat;
REVOKE ALL ON SCHEMA agentostat FROM PUBLIC;
CREATE TABLE agentostat.reviews(
 boundary text NOT NULL, item text NOT NULL, state jsonb,
 PRIMARY KEY (boundary,item));
CREATE TABLE agentostat.changes(
 boundary text NOT NULL, position bigint GENERATED ALWAYS AS IDENTITY,
 item text NOT NULL, action text NOT NULL, actor text NOT NULL,
 created timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(boundary,position));
"""


ROLLOUT_SCHEMA = """
CREATE TABLE agentostat.rollouts(
 boundary text NOT NULL, slot text NOT NULL, version bigint GENERATED ALWAYS AS IDENTITY,
 actor text NOT NULL, receipt jsonb NOT NULL,
 created timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(boundary,slot,version));
"""


async def migrate(dsn: str, role: str, *, upgrade: bool = False) -> None:
    """One-time, all-or-nothing bootstrap under a separate migration identity."""
    if not re.fullmatch("[a-z][a-z0-9_]{0,62}", role) or role == "public":
        raise ValueError("Invalid runtime role")
    conn = await asyncpg.connect(dsn, timeout=5, command_timeout=10)
    try:
        async with conn.transaction():
            if not upgrade:
                await conn.execute(SCHEMA)
            await conn.execute(ROLLOUT_SCHEMA)
            tables = ["rollouts"] if upgrade else ["reviews", "changes", "rollouts"]
            for table in tables:
                await conn.execute(f"""
                    ALTER TABLE agentostat.{table} ENABLE ROW LEVEL SECURITY;
                    ALTER TABLE agentostat.{table} FORCE ROW LEVEL SECURITY;
                    CREATE POLICY scoped ON agentostat.{table}
                      USING (boundary=current_setting('agentostat.boundary',true))
                      WITH CHECK (boundary=current_setting('agentostat.boundary',true));
                """)
            await conn.execute(f"""
                GRANT USAGE ON SCHEMA agentostat TO "{role}";
                GRANT SELECT, INSERT, UPDATE(state) ON agentostat.reviews TO "{role}";
                GRANT SELECT, INSERT ON agentostat.rollouts TO "{role}";
                GRANT SELECT, INSERT ON agentostat.changes TO "{role}";
            """)
    finally:
        await conn.close()


async def check_role(conn: Any) -> None:
    ok = await conn.fetchval("""
        SELECT count(*)=3 AND bool_and(
            relrowsecurity AND relforcerowsecurity AND row_security_active(c.oid)
            AND (c.relname='reviews' OR NOT has_any_column_privilege(c.oid,'UPDATE'))
            AND NOT pg_has_role(c.relowner,'MEMBER')
            AND NOT has_schema_privilege('agentostat','CREATE')
            AND NOT has_table_privilege(c.oid,'TRUNCATE,DELETE')
            AND NOT EXISTS (SELECT 1 FROM pg_roles WHERE
              (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication)
              AND pg_has_role(oid,'MEMBER')))
        FROM pg_class c WHERE c.oid IN
          ('agentostat.reviews'::regclass,'agentostat.changes'::regclass,
           'agentostat.rollouts'::regclass)
    """)
    if not ok:
        raise PermissionError("Unsafe runtime role or row policy")


def boundary(principal: Principal) -> str:
    return canonical_digest([principal.region, *principal.partition])


@asynccontextmanager
async def transaction(pool: Any, principal: Principal) -> AsyncIterator[Any]:
    async with pool.acquire(timeout=3) as conn, conn.transaction():
        await conn.execute("SELECT set_config('agentostat.boundary',$1,true)", boundary(principal))
        yield conn


class Reference(Record):
    run_id: ScopeToken
    digest: DigestToken


class Mark(Record):
    event_id: ScopeToken
    passed: bool


class Ballot(Record):
    envelope: dict[str, Any]
    digest: DigestToken
    marks: dict[Criterion, Mark]


class Cursor(Record):
    after: int = Field(ge=0, lt=2**63)


def unpack(raw: bytes) -> dict[str, Any]:
    parsed = json.loads(raw, object_pairs_hook=reject_duplicate_keys)
    if not isinstance(parsed, dict):
        raise ValueError("Object required")
    return parsed


async def perform(conn: Any, p: Principal, operation: str, raw: bytes) -> dict[str, Any]:
    scope = boundary(p)
    actor = canonical_digest([scope, p.subject])[7:]
    if operation == "export":
        after = Cursor.model_validate(unpack(raw)).after
        # Read the page and high-water position from the same statement snapshot.
        rows = await conn.fetch(
            """
          SELECT page.*,h.head FROM (
            SELECT coalesce(max(position),0) AS head FROM agentostat.changes
            WHERE boundary=$1
          ) h LEFT JOIN LATERAL (
            SELECT position,item,action,created FROM agentostat.changes
            WHERE boundary=$1 AND position>$2 ORDER BY position LIMIT 100
          ) page ON true ORDER BY page.position
        """,
            scope,
            after,
        )
        head = rows[0]["head"]
        if after > head:
            raise HTTPException(409)
        changes = [
            dict(
                position=r["position"],
                item=r["item"],
                action=r["action"],
                created=r["created"].isoformat(),
            )
            for r in rows
            if r["position"] is not None
        ]
        page = dict(boundary=scope, after=after, head=head, changes=changes)
        return dict(page, digest=canonical_digest(page))
    ballot = None
    case = None
    if operation in ("submit", "review"):
        if operation == "review":
            ballot = Ballot.model_validate(unpack(raw))
            if set(ballot.marks) != set(RUBRIC):
                raise ValueError("Missing rubric")
        case = parse_replay_line(raw if not ballot else json.dumps(ballot.envelope).encode())
        if case.scope.partition_key != p.partition or any(
            e.content_class == "restricted" or e.evidence_refs for e in case.events
        ):
            raise HTTPException(403)
        run_id = case.scope.run_id
        digest = canonical_digest(case.model_dump(mode="json"))
        if ballot and ballot.digest != digest:
            raise HTTPException(409)
    else:
        ref = Reference.model_validate(unpack(raw))
        run_id, digest = ref.run_id, ref.digest
    item = canonical_digest([scope, run_id])
    # Serialize writers per partition so a committed export cursor cannot skip a late commit.
    if operation != "read":
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,0))", scope)
    row = await conn.fetchrow(
        "SELECT state FROM agentostat.reviews WHERE boundary=$1 AND item=$2", scope, item
    )
    accepted = {"item": item, "digest": digest}
    state: dict[str, Any]
    if row is None:
        if operation != "submit" or case is None:
            raise HTTPException(404)
        state = dict(digest=digest, owner=actor, ballots={}, outcome="pending")
        await conn.execute(
            "INSERT INTO agentostat.reviews VALUES($1,$2,$3)", scope, item, json.dumps(state)
        )
    elif row["state"] is None:
        if operation == "erase":
            return {"item": item, "erased": True}
        raise HTTPException(410)
    else:
        state = json.loads(row["state"])
        if state["digest"] != digest:
            raise HTTPException(409)
        if operation == "read":
            return dict(accepted, outcome=state["outcome"], checks=state.get("checks", {}))
        if operation == "submit":
            return accepted
        update = None
        if ballot and case:
            if actor == state["owner"]:
                raise HTTPException(403)
            votes = state["ballots"]
            value = [
                Label(
                    reviewer=actor, criterion=k, event_id=m.event_id, passed=m.passed
                ).model_dump()
                for k, m in sorted(ballot.marks.items())
            ]
            if actor in votes:
                if votes[actor] != value:
                    raise HTTPException(409)
                return accepted
            if len(votes) >= 2:
                raise HTTPException(409)
            votes[actor] = value
            labels = [Label.model_validate(v) for group in votes.values() for v in group]
            result = review([case], seed=0, floor=1.0, labels={case.case_id: labels}).rows[0]
            if len(votes) == 2:
                state.update(outcome=result.outcome, checks=result.checks)
            update = json.dumps(state)
        elif operation != "erase":
            raise ValueError("Unsupported operation")
        await conn.execute(
            "UPDATE agentostat.reviews SET state=$3 WHERE boundary=$1 AND item=$2",
            scope,
            item,
            update,
        )
    await conn.execute(
        """
        INSERT INTO agentostat.changes(boundary,item,action,actor) VALUES($1,$2,$3,$4)
    """,
        scope,
        item,
        operation,
        actor,
    )
    return {"item": item, "erased": True} if operation == "erase" else accepted


def api(region: str, access: Access, dsn: str, *, size: int = 4) -> FastAPI:
    slots = asyncio.Semaphore(size)
    quota = Quota(60)

    @asynccontextmanager
    async def lifespan(server: FastAPI) -> AsyncIterator[None]:
        async with asyncpg.create_pool(
            dsn, min_size=1, max_size=size, timeout=5, command_timeout=4, init=check_role
        ) as pool:
            server.state.pool = pool
            yield

    server = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    health(server, access, region, database=True)

    @server.post("/v1/{operation}")
    async def execute(request: Request, operation: str) -> JSONResponse:
        if operation not in OPERATIONS | {"submit", "review", "read", "erase", "export"}:
            raise HTTPException(404)
        if slots.locked():
            raise HTTPException(429)
        try:
            async with slots, asyncio.timeout(10):
                p = await access(request)
                if p is None:
                    raise HTTPException(401)
                if not p.subject or p.region != region or operation not in p.capabilities:
                    raise HTTPException(403)
                quota.check(p)
                if (
                    request.headers.get("content-type", "").split(";")[0].strip().lower()
                    != "application/json"
                ):
                    raise HTTPException(415)
                data = bytearray()
                async for chunk in request.stream():
                    if len(chunk) + len(data) > MAX_LINE_BYTES * 2:
                        raise HTTPException(413)
                    data.extend(chunk)
                async with transaction(server.state.pool, p) as conn:
                    if operation in OPERATIONS:
                        result = await record(
                            conn, p, boundary(p), operation, unpack(bytes(data)), access.path
                        )
                    else:
                        result = await perform(conn, p, operation, bytes(data))
                    if await access(request) != p:
                        raise HTTPException(403)
                return JSONResponse(
                    result,
                    headers={
                        "Cache-Control": "no-store",
                        "X-Content-Type-Options": "nosniff",
                        "Referrer-Policy": "no-referrer",
                    },
                )
        except (ValueError, RecursionError, OverflowError):
            raise HTTPException(422, detail="Invalid review input") from None
        except (
            asyncpg.PostgresError,
            asyncpg.InterfaceError,
            OSError,
            TimeoutError,
            PermissionError,
        ):
            raise HTTPException(503, detail="Review unavailable") from None

    return server


def app() -> FastAPI:
    return api(
        os.environ["AGENTOSTAT_REGION"],
        Access(Path(os.environ["AGENTOSTAT_POLICY_FILE"])),
        os.environ["AGENTOSTAT_DATABASE_URL"],
    )


if __name__ == "__main__":
    asyncio.run(
        migrate(
            os.environ["AGENTOSTAT_MIGRATOR_URL"],
            os.environ["AGENTOSTAT_RUNTIME_ROLE"],
            upgrade=os.getenv("AGENTOSTAT_UPGRADE_ROLLOUTS") == "1",
        )
    )
