"""Exercise the deployable service in a uniquely named disposable database."""

import asyncio
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

import asyncpg
import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from examples.plain_python_replay import example
from examples.stack_check import address
from quality_engine.identity import Access
from quality_engine.projection import Projection
from quality_engine.recovery import RecoveryTarget, Snapshot, recover, recover_many
from quality_engine.replay import canonical_digest
from quality_engine.review import RUBRIC
from quality_engine.review_server import api, boundary, check_role, migrate, transaction
from quality_engine.service import Principal

ADMIN = f"postgresql://agentostat:agentostat@{address(5432)}/"
pytestmark = pytest.mark.skipif(
    os.getenv("AGENTOSTAT_LOCAL_STACK") != "1", reason="Requires disposable Compose database"
)


async def test_isolation(tmp_path: Path) -> None:
    name = "review_" + uuid4().hex
    role = "app_" + uuid4().hex
    password = secrets.token_hex(20)
    admin = await asyncpg.connect(ADMIN + "agentostat")
    db_created = role_created = False
    try:
        await admin.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
        role_created = True
        await admin.execute(f"CREATE DATABASE {name}")
        db_created = True
        await migrate(ADMIN + name, role)
        owner = await asyncpg.connect(ADMIN + name)
        try:
            with pytest.raises(PermissionError):
                await check_role(owner)
        finally:
            await owner.close()
        dsn = f"postgresql://{role}:{password}@{address(5432)}/{name}"
        before = await exercise(tmp_path, dsn)
        if project := os.getenv("AGENTOSTAT_RESTORE_PROJECT"):
            assert before
            p = Principal(("demo", "local", "test"), "local", frozenset())
            journal = Snapshot.read(Projection(tmp_path / "analytics.db", boundary(p)))
            await restore_drill(admin, name, dsn, project)
            await restore_drill(admin, name, dsn, project, before, journal)
            backup, targets = await interleaved_journals(tmp_path, name, dsn, project)
            await restore_drill(admin, name, dsn, project, backup, targets=targets)
    finally:
        if db_created:
            await admin.execute(f"DROP DATABASE {name}")
        if role_created:
            await admin.execute(f"DROP ROLE {role}")
        await admin.close()


async def exercise(tmp_path: Path, dsn: str) -> bytes | None:
    snapshot = None
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = (
        key.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    roles = {
        "host": [
            "submit",
            "read",
            "review",
            "erase",
            "export",
            "nominate",
            "inspect",
            "approve",
            "advance",
            "rollback",
        ],
        "alice": ["review", "approve", "advance"],
        "bob": ["review", "advance", "rollback"],
        "other": ["read", "submit", "export"],
    }
    path = tmp_path / "policy"
    now = int(time.time())
    path.write_text(
        json.dumps(
            dict(
                issuer="https://issuer.example",
                audience="agentostat",
                expires=now + 600,
                public_keys={"a": pem},
                revoked=[],
                minimum_exposure=10,
                grants=[
                    dict(
                        subject=s,
                        client="cli",
                        tenant="other" if s == "other" else "demo",
                        project="local",
                        environment="test",
                        region="local",
                        capabilities=c,
                    )
                    for s, c in roles.items()
                ],
            )
        )
    )

    def auth(subject: str) -> dict[str, str]:
        claims = dict(
            iss="https://issuer.example",
            aud="agentostat",
            iat=now,
            nbf=now,
            exp=now + 300,
            jti=subject,
            sub=subject,
            client_id="cli",
            scope=" ".join("agentostat." + v for v in roles["host"]),
        )
        token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "a", "typ": "at+jwt"})
        return {"authorization": "Bearer " + token}

    server = api("local", Access(path), dsn, size=2)
    async with (
        server.router.lifespan_context(server),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server),
            base_url="http://test/v1/",
            headers=auth("host"),
        ) as c,
    ):
        assert (await c.get("http://test/readyz")).status_code == 204
        from quality_engine.replay import canonical_digest

        binding = dict(
            slot="trial",
            candidate=canonical_digest("new"),
            baseline=canonical_digest("old"),
            report=canonical_digest("evaluation"),
        )
        draft = dict(binding, passed=True, hard_failures=0)
        consent = dict(binding, expires=now + 120)
        assert (await c.post("nominate", json=dict(draft, passed=False))).status_code == 422
        assert (await c.post("nominate", json=draft)).json()["stage"] == "nominated"
        assert (
            await c.post("approve", json=dict(consent, expires=now + 301), headers=auth("alice"))
        ).status_code == 409
        assert (await c.post("approve", json=consent)).status_code == 403
        assert (
            await c.post("approve", json=dict(consent, expires=now), headers=auth("alice"))
        ).status_code == 409
        assert (
            await c.post(
                "approve",
                json=dict(consent, candidate=canonical_digest("swap")),
                headers=auth("alice"),
            )
        ).status_code == 409
        assert (await c.post("approve", json=consent, headers=auth("alice"))).json()[
            "stage"
        ] == "approved"
        advance = dict(
            binding,
            measurement=canonical_digest("checks"),
            hard_failures=0,
            healthy=True,
            exposure=10,
            expected="approved",
        )
        assert (await c.post("advance", json=advance, headers=auth("alice"))).status_code == 403
        for override in (dict(healthy=False), dict(hard_failures=1), dict(exposure=9)):
            assert (
                await c.post("advance", json=dict(advance, **override), headers=auth("bob"))
            ).status_code == 409
        results = await asyncio.gather(
            *(c.post("advance", json=advance, headers=auth("bob")) for _ in range(2))
        )
        assert sorted(r.status_code for r in results) == [200, 409]
        advance["expected"] = "shadow"
        assert (await c.post("advance", json=advance, headers=auth("bob"))).status_code == 409
        advance["measurement"] = canonical_digest("shadow")
        assert (await c.post("advance", json=advance, headers=auth("bob"))).json()[
            "stage"
        ] == "canary"
        case = example()
        a, b = await asyncio.gather(c.post("submit", json=case), c.post("submit", json=case))
        assert a.status_code == b.status_code == 200 and a.json() == b.json()
        ref = {"run_id": "first", "digest": a.json()["digest"]}
        assert (await c.post("submit", json=example(case="changed"))).status_code == 409
        assert (await c.post("submit", json=case, headers=auth("other"))).status_code == 403
        assert (await c.post("read", json=ref, headers=auth("other"))).status_code == 404
        assert (await c.post("read", json=ref, headers=auth("bob"))).status_code == 403
        marks = {k: dict(event_id="e1", passed=True) for k in RUBRIC}
        vote = dict(envelope=case, digest=ref["digest"], marks=marks)
        assert (await c.post("review", json=vote)).status_code == 403
        marks["intent"]["event_id"] = "wrong"
        assert (await c.post("review", json=vote, headers=auth("alice"))).status_code == 422
        marks["intent"]["event_id"] = "e1"
        for _ in range(2):
            assert (await c.post("review", json=vote, headers=auth("alice"))).json() == a.json()
        assert (await c.post("read", json=ref)).json()["outcome"] == "pending"
        from quality_engine.identity import verify
        from quality_engine.notifications import Notifications

        inbox = Projection(
            tmp_path / "notify.db",
            boundary(Principal(("demo", "local", "test"), "local", frozenset())),
        )
        inbox.apply((await c.post("export", json={"after": 0})).content)
        queue = Notifications(inbox)
        notice = queue.claim()
        assert notice
        reviewer = verify(path, auth("bob")["authorization"].split()[1])
        assert queue.resolve(reviewer, notice.key) == a.json()["item"]
        queue.acknowledge(notice)
        assert queue.claim() is None
        marks["intent"]["passed"] = False
        assert (await c.post("review", json=vote, headers=auth("alice"))).status_code == 409
        assert (await c.post("review", json=vote, headers=auth("bob"))).json() == a.json()
        inbox.apply((await c.post("export", json={"after": inbox.summary()["after"]})).content)
        with pytest.raises(LookupError):
            queue.resolve(reviewer, notice.key)
        result = (await c.post("read", json=ref)).json()
        assert result["checks"]["intent"] == "disputed" and result["outcome"] == "unknown"
        cursor = {"after": 0}
        scope = boundary(Principal(("demo", "local", "test"), "local", frozenset()))
        sink = Projection(tmp_path / "analytics.db", scope)
        other = await c.post("export", json=cursor, headers=auth("other"))
        assert not other.json()["changes"]
        with pytest.raises(ValueError):
            sink.apply(other.content)
        first = await c.post("export", json=cursor)
        changes = first.json()["changes"]
        assert sink.apply(first.content) == sink.apply(first.content) == first.json()["head"]
        assert sink.summary()["reviewed"] == 1
        assert [x["action"] for x in changes] == ["submit", "review", "review"]
        cursor["after"] = changes[-1]["position"]
    # Reconnect with a single physical session to force scope reuse.
    server = api("local", Access(path), dsn, size=1)
    async with (
        server.router.lifespan_context(server),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server),
            base_url="http://test/v1/",
            headers=auth("host"),
        ) as c,
    ):
        status = (await c.post("inspect", json=binding)).json()
        assert status["stage"] == "canary" and status["valid"]
        original = path.read_text()
        path.write_text(json.dumps(dict(json.loads(original), revoked=["alice"])))
        assert not (await c.post("inspect", json=binding)).json()["valid"]
        final = dict(advance, expected="canary", measurement=canonical_digest("canary"))
        assert (await c.post("advance", json=final, headers=auth("bob"))).status_code == 409
        assert (await c.post("rollback", json=binding, headers=auth("bob"))).json()[
            "stage"
        ] == "rolled_back"
        path.write_text(original)
        assert (await c.post("nominate", json=draft)).status_code == 409
        assert (await c.post("advance", json=final, headers=auth("bob"))).status_code == 409
        pool = server.state.pool
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await pool.execute("UPDATE agentostat.rollouts SET receipt='{}'")
        sql = "SELECT count(*) FROM agentostat.reviews"
        for tenant in ("demo", "other", "demo"):
            p = Principal((tenant, "local", "test"), "local", frozenset())
            async with transaction(pool, p) as conn:
                assert await conn.fetchval(sql) == int(tenant == "demo")
                if tenant == "demo":
                    state = await conn.fetchval("SELECT state FROM agentostat.reviews")
                    assert "alice" not in state and "tool_proposed" not in state
            assert await pool.fetchval(sql) == 0
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await pool.execute("INSERT INTO agentostat.reviews VALUES('wrong','wrong',null)")
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await pool.execute("DELETE FROM agentostat.changes")
        if project := os.getenv("AGENTOSTAT_RESTORE_PROJECT"):
            snapshot = await asyncio.to_thread(dump, project, dsn.rsplit("/", 1)[1])
        for _ in range(2):
            assert (await c.post("erase", json=ref)).json()["erased"]
        assert (await c.post("submit", json=case)).status_code == 410
        page = await c.post("export", json=cursor)
        tail = page.json()["changes"]
        sink = Projection(tmp_path / "analytics.db", scope)
        assert sink.apply(page.content) == page.json()["head"]
        assert sink.summary()["erased"] == 1 and sink.summary()["reviewed"] == 0
        assert len(tail) == 1 and tail[0]["action"] == "erase"
        assert (await c.post("submit", json=example(run="survivor"))).status_code == 200

    return snapshot


def dump(project: str, name: str) -> bytes:
    import subprocess

    return subprocess.run(
        [
            "docker",
            "compose",
            "-p",
            project,
            "exec",
            "-T",
            "postgres",
            "pg_dump",
            "-U",
            "agentostat",
            "-Fc",
            name,
        ],
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout


async def interleaved_journals(
    tmp_path: Path, name: str, dsn: str, project: str
) -> tuple[bytes, list[RecoveryTarget]]:
    principals = [
        Principal((tenant, "local", "test"), "local", frozenset()) for tenant in ("alpha", "beta")
    ]
    items = [canonical_digest(i) for i in ("one", "two")]
    targets = []
    async with asyncpg.create_pool(dsn, min_size=1, max_size=1, init=check_role) as pool:

        async def change(index: int, item: str, action: str) -> None:
            principal = principals[index]
            scope = boundary(principal)
            async with transaction(pool, principal) as conn:
                if action == "submit":
                    await conn.execute(
                        "INSERT INTO agentostat.reviews VALUES($1,$2,'{}')", scope, item
                    )
                else:
                    await conn.execute(
                        "UPDATE agentostat.reviews SET state=NULL WHERE item=$1", item
                    )
                await conn.execute(
                    """INSERT INTO agentostat.changes(boundary,item,action,actor)
                                  VALUES($1,$2,$3,'test')""",
                    scope,
                    item,
                    action,
                )

        for i in range(2):
            for item in items:
                await change(i, item, "submit")
        backup = await asyncio.to_thread(dump, project, name)
        for i, index in [(0, 0), (1, 0), (0, 1)]:
            await change(i, items[index], "erase")
        for principal in principals:
            scope = boundary(principal)
            async with transaction(pool, principal) as conn:
                rows = await conn.fetch(
                    "SELECT position,item,action,created FROM agentostat.changes ORDER BY position"
                )
            events = [dict(row, created=row["created"].isoformat()) for row in rows]
            page = dict(boundary=scope, after=0, head=events[-1]["position"], changes=events)
            projection = Projection(tmp_path / "batch.sqlite3", scope)
            projection.apply(json.dumps(dict(page, digest=canonical_digest(page))).encode())
            snapshot = Snapshot.read(projection)
            targets.append(RecoveryTarget(principal, snapshot, snapshot.digest))
    return backup, targets


async def check_batch(pool: Any, target: str, targets: list[RecoveryTarget]) -> None:
    from dataclasses import replace

    a, b = targets
    for invalid, message in [
        ([a], "Sequence gap"),
        ([a, a], "Untrusted"),
        ([a, replace(b, checkpoint=a.checkpoint)], "Untrusted"),
    ]:
        with pytest.raises(ValueError, match=message):
            await recover_many(pool, invalid, database=target, apply=True)
    assert await recover_many(pool, targets, database=target) == 3
    for t in targets:
        async with transaction(pool, t.principal) as conn:
            assert (
                await conn.fetchval(
                    "SELECT count(*) FROM agentostat.reviews WHERE state IS NOT NULL"
                )
                == 2
            )
    assert await recover_many(pool, [b, a], database=target, apply=True) == 3
    assert await recover_many(pool, targets, database=target, apply=True) == 0
    for t, expected in [(a, 2), (b, 1)]:
        async with transaction(pool, t.principal) as conn:
            assert (
                await conn.fetchval("SELECT count(*) FROM agentostat.reviews WHERE state IS NULL")
                == expected
            )
    assert await pool.fetchval("SELECT count(*) FROM agentostat.reviews") == 0


async def restore_drill(
    admin: Any,
    name: str,
    dsn: str,
    project: str,
    before: bytes | None = None,
    journal: Snapshot | None = None,
    targets: list[RecoveryTarget] | None = None,
) -> None:
    """Dump to memory, restore into another disposable DB and verify deletion safety."""
    import subprocess

    target = "restore_" + uuid4().hex
    cmd = ["docker", "compose", "-p", project, "exec", "-T", "postgres"]
    await admin.execute(f"CREATE DATABASE {target}")
    try:

        def restore() -> None:
            snapshot = before or dump(project, name)
            subprocess.run(
                [
                    *cmd,
                    "pg_restore",
                    "-U",
                    "agentostat",
                    "-d",
                    target,
                    "--exit-on-error",
                    "--single-transaction",
                ],
                input=snapshot,
                check=True,
                timeout=30,
            )

        await asyncio.to_thread(restore)
        async with asyncpg.create_pool(
            dsn.rsplit("/", 1)[0] + "/" + target, min_size=1, max_size=1, init=check_role
        ) as pool:
            p = Principal(("demo", "local", "test"), "local", frozenset())
            if targets:
                await check_batch(pool, target, targets)
                return
            if journal:

                async def repair(apply: bool = False) -> int:
                    return await recover(
                        pool, p, journal, checkpoint=journal.digest, database=target, apply=apply
                    )

                with pytest.raises(ValueError, match="Untrusted"):
                    await recover(pool, p, journal, checkpoint="wrong", database=target, apply=True)
                with pytest.raises(ValueError, match="Wrong restore"):
                    await recover(
                        pool, p, journal, checkpoint=journal.digest, database=name, apply=True
                    )
                position, item, action, fp, created = journal.history[-1]
                for invalid in [
                    (position, item, "review", fp, created),
                    (position, item, action, fp, None),
                    (position, item, action, "wrong", created),
                ]:
                    broken = Snapshot(journal.scope, (*journal.history[:-1], invalid))
                    with pytest.raises(ValueError):
                        await recover(
                            pool, p, broken, checkpoint=broken.digest, database=target, apply=True
                        )
                assert await repair() == 1
                async with transaction(pool, p) as conn:
                    assert (
                        await conn.fetchval(
                            "SELECT count(*) FROM agentostat.reviews WHERE state IS NOT NULL"
                        )
                        == 1
                    )
                assert await repair(True) == 1
                assert await repair(True) == 0
            async with transaction(pool, p) as conn:
                assert (
                    await conn.fetchval(
                        "SELECT count(*) FROM agentostat.reviews WHERE state IS NULL"
                    )
                    == 1
                )
                assert await conn.fetchval(
                    "SELECT count(*) FROM agentostat.reviews WHERE state IS NOT NULL"
                ) == (0 if before else 1)
                assert await conn.fetchval("SELECT count(*) FROM agentostat.changes") == (
                    4 if before else 5
                )
                assert await conn.fetchval("SELECT count(*) FROM agentostat.rollouts") == 5
                assert (
                    await conn.fetchval(
                        "SELECT count(*) FROM agentostat.changes WHERE action='erase'"
                    )
                    == 1
                )
            assert await pool.fetchval("SELECT count(*) FROM agentostat.reviews") == 0
    finally:
        await admin.execute(f"DROP DATABASE {target}")
