"""Append-only release evidence. No route changes, deployments or business permissions."""

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Literal

from fastapi import HTTPException
from pydantic import Field

from quality_engine.identity import Policy, Record, policy
from quality_engine.replay import canonical_digest
from quality_engine.schemas.replay import DigestToken, ScopeToken
from quality_engine.service import Principal

OPERATIONS = {"nominate", "approve", "advance", "rollback", "inspect"}


class Target(Record):
    slot: ScopeToken
    candidate: DigestToken
    baseline: DigestToken
    report: DigestToken


class Nomination(Target):
    passed: Literal[True]
    hard_failures: int = Field(ge=0, le=0)


class Consent(Target):
    expires: int


class Stage(Target):
    expected: Literal["approved", "shadow", "canary"]
    measurement: DigestToken
    healthy: bool
    exposure: int = Field(ge=0, lt=2**63)
    hard_failures: int = Field(ge=0, lt=2**63)


def has_reviewer(doc: Policy, p: Principal, identity: str) -> bool:
    return any(
        g.region == p.region
        and (g.tenant, g.project, g.environment) == p.partition
        and "approve" in g.capabilities
        and canonical_digest([doc.issuer, g.subject, g.client]) == identity
        for g in doc.grants
    )


async def record(
    conn: Any, p: Principal, scope: str, operation: str, raw: dict[str, Any], path: Path
) -> dict[str, Any]:
    models: dict[str, type[Target]] = {"nominate": Nomination, "approve": Consent, "advance": Stage}
    model = models.get(operation, Target)
    target = model.model_validate(raw)
    if len({target.baseline, target.candidate, target.report}) != 3:
        raise HTTPException(422)
    await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1,1))", scope + target.slot)
    row = await conn.fetchval(
        """
        SELECT receipt FROM agentostat.rollouts WHERE boundary=$1 AND slot=$2
        ORDER BY version DESC LIMIT 1
    """,
        scope,
        target.slot,
    )
    doc = await asyncio.to_thread(policy, path)
    actor = canonical_digest([doc.issuer, p.subject])
    now = int(time.time())
    binding = target.model_dump(include=set(Target.model_fields))
    receipt: dict[str, Any]
    if isinstance(target, Nomination):
        if raw.get("passed") is not True:
            raise HTTPException(422)
        if row:
            raise HTTPException(409)
        receipt = dict(binding=binding, author=actor, stage="nominated", measurements=[])
    else:
        if not row:
            raise HTTPException(404)
        receipt = json.loads(row)
        if receipt["binding"] != binding:
            raise HTTPException(409)
        stage = receipt["stage"]
        active = (
            receipt.get("expires", 0) > now
            and receipt.get("token") not in {canonical_digest(v) for v in doc.revoked}
            and has_reviewer(doc, p, receipt.get("grant", ""))
        )
        if operation == "inspect":
            return dict(
                binding,
                stage=stage,
                valid=active and stage != "rolled_back",
                expires=receipt.get("expires"),
                measurements=receipt["measurements"],
            )
        if operation == "rollback":
            if stage == "rolled_back":
                return dict(binding, stage=stage)
            receipt["stage"] = "rolled_back"
        elif isinstance(target, Consent):
            if stage != "nominated" or not now < target.expires <= min(doc.expires, p.token_expiry):
                raise HTTPException(409)
            if receipt["author"] == actor:
                raise HTTPException(403)
            receipt.update(
                stage="approved",
                reviewer=actor,
                expires=target.expires,
                token=canonical_digest(p.token_id),
                grant=canonical_digest([doc.issuer, p.subject, p.client]),
            )
        elif isinstance(target, Stage):
            if actor in (receipt["author"], receipt.get("reviewer")):
                raise HTTPException(403)
            if (
                not active
                or stage != target.expected
                or not doc.minimum_exposure
                or target.exposure < doc.minimum_exposure
                or not target.healthy
                or target.hard_failures
                or target.measurement in [v["measurement"] for v in receipt["measurements"]]
                or target.measurement in binding.values()
            ):
                raise HTTPException(409)
            receipt["measurements"].append(
                dict(
                    measurement=target.measurement,
                    exposure=target.exposure,
                    minimum=doc.minimum_exposure,
                    stage=target.expected,
                )
            )
            receipt["stage"] = {"approved": "shadow", "shadow": "canary", "canary": "evaluated"}[
                stage
            ]
        else:
            raise HTTPException(403)
    await conn.execute(
        """
        INSERT INTO agentostat.rollouts(boundary,slot,actor,receipt) VALUES($1,$2,$3,$4)
    """,
        scope,
        target.slot,
        actor,
        json.dumps(receipt),
    )
    return dict(binding, stage=receipt["stage"])
