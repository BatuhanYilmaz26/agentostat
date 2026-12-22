"""Private-network access-token verifier backed by a rotating operator policy."""

import asyncio
import base64
import json
import os
import time
from pathlib import Path
from typing import Annotated, Literal

import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from fastapi import FastAPI, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from quality_engine.metrics import observe
from quality_engine.schemas.replay import ScopeToken, reject_duplicate_keys
from quality_engine.service import Principal, create_replay_app

Identifier = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[!-~]+$")]
Capability = Literal[
    "nominate",
    "approve",
    "advance",
    "inspect",
    "rollback",
    "replay",
    "submit",
    "review",
    "read",
    "erase",
    "export",
]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Grant(Record):
    subject: Identifier
    client: Identifier
    tenant: ScopeToken
    project: ScopeToken
    environment: ScopeToken
    region: ScopeToken
    capabilities: list[Capability] = Field(min_length=1)


class Policy(Record):
    issuer: Annotated[str, Field(pattern=r"^https://[^\s]+$")]
    audience: Identifier
    expires: int
    public_keys: dict[Identifier, str] = Field(min_length=1, max_length=16)
    grants: list[Grant] = Field(max_length=1000)
    revoked: list[Identifier]
    minimum_exposure: int | None = Field(default=None, ge=1, lt=2**63)


def policy(path: Path) -> Policy:
    with path.open("rb") as f:
        raw = f.read(1048577)
    if len(raw) > 1048576:
        raise ValueError("Invalid policy")
    doc = Policy.model_validate(json.loads(raw, object_pairs_hook=reject_duplicate_keys))
    if doc.expires <= time.time() or len({(g.subject, g.client) for g in doc.grants}) != len(
        doc.grants
    ):
        raise ValueError("Expired or ambiguous policy")
    return doc


def verify(
    path: Path, token: str, *, audience: str | None = None, issuer: str | None = None
) -> Principal:
    doc = policy(path)
    if (audience is not None and doc.audience != audience) or (
        issuer is not None and doc.issuer != issuer
    ):
        raise ValueError("Unexpected identity policy")
    header, payload, _ = token.split(".")
    for segment in (header, payload):
        json.loads(
            base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)),
            object_pairs_hook=reject_duplicate_keys,
        )
    meta = jwt.get_unverified_header(token)
    if (
        set(meta) != {"alg", "kid", "typ"}
        or meta["typ"] != "at+jwt"
        or meta["alg"] != "RS256"
        or not isinstance(meta["kid"], str)
    ):
        raise ValueError("Invalid token header")
    key = load_pem_public_key(doc.public_keys[meta["kid"]].encode())
    if not isinstance(key, RSAPublicKey) or key.key_size < 2048:
        raise ValueError("Invalid key")
    c = jwt.decode(
        token,
        key,
        algorithms=["RS256"],
        audience=doc.audience,
        issuer=doc.issuer,
        options={
            "require": ["exp", "nbf", "iat", "jti", "sub", "client_id", "scope", "aud", "iss"],
            "strict_aud": True,
        },
    )
    if (
        any(type(c[n]) is not int for n in ("iat", "nbf", "exp"))
        or not c["iat"] <= c["nbf"] < c["exp"] <= c["iat"] + 900
        or not isinstance(c["scope"], str)
        or not isinstance(c["jti"], str)
        or not c["jti"].isascii()
        or not c["jti"].isprintable()
        or " " in c["jti"]
        or not 1 <= len(c["jti"]) <= 256
        or c["jti"] in doc.revoked
    ):
        raise ValueError("Invalid claims")
    (grant,) = [g for g in doc.grants if (g.subject, g.client) == (c["sub"], c["client_id"])]
    allowed = frozenset(v for v in grant.capabilities if "agentostat." + v in c["scope"].split())
    return Principal(
        (grant.tenant, grant.project, grant.environment),
        grant.region,
        allowed,
        grant.subject,
        grant.client,
        c["jti"],
        c["exp"],
    )


class Access:
    def __init__(
        self, path: Path, *, audience: str | None = None, issuer: str | None = None
    ) -> None:
        self.path = path
        self.audience = audience
        self.issuer = issuer
        policy(path)

    async def __call__(self, request: Request) -> Principal | None:
        try:
            (auth,) = request.headers.getlist("authorization")
            kind, token = auth.split(" ")
            if kind.lower() != "bearer" or len(token) > 8192 or not token.isascii():
                return None
            return await asyncio.to_thread(
                verify, self.path, token, audience=self.audience, issuer=self.issuer
            )
        except (
            UnsupportedAlgorithm,
            jwt.PyJWTError,
            ValueError,
            TypeError,
            KeyError,
            OSError,
            RecursionError,
            OverflowError,
        ):
            return None


def health(server: FastAPI, access: Access, region: str, *, database: bool = False) -> None:
    if credential := os.getenv("AGENTOSTAT_METRICS_TOKEN_FILE"):
        observe(server, Path(credential))

    def valid() -> bool:
        doc = policy(access.path)
        if (access.audience is not None and doc.audience != access.audience) or (
            access.issuer is not None and doc.issuer != access.issuer
        ):
            return False
        for pem in doc.public_keys.values():
            key = load_pem_public_key(pem.encode())
            if not isinstance(key, RSAPublicKey) or key.key_size < 2048:
                return False
        return any(
            g.region == region and any((c != "replay") == database for c in g.capabilities)
            for g in doc.grants
        )

    @server.get("/livez")
    async def live() -> Response:
        return Response(status_code=204)

    @server.get("/readyz")
    async def ready() -> Response:
        try:
            async with asyncio.timeout(2):
                ok = await asyncio.to_thread(valid)
                if ok and database:
                    ok = await server.state.pool.fetchval(
                        "SELECT row_security_active('agentostat.reviews') AND "
                        "row_security_active('agentostat.changes') AND "
                        "row_security_active('agentostat.rollouts')"
                    )
        except Exception:
            ok = False
        return Response(status_code=204 if ok else 503, headers={"Cache-Control": "no-store"})


def app() -> FastAPI:
    access = Access(Path(os.environ["AGENTOSTAT_POLICY_FILE"]))
    region = os.environ["AGENTOSTAT_REGION"]
    server = create_replay_app(region=region, authenticate=access)
    health(server, access, region)
    return server
