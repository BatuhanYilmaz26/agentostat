import json
import time
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from examples.plain_python_replay import example
from quality_engine.identity import Access, app
from quality_engine.service import create_replay_app


class Issuer:
    def __init__(self, path: Path) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.path = path
        self.pem = (
            self.key.public_key()
            .public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
            )
            .decode()
        )
        self.save()

    def save(self, kid: str = "a", revoked: bool = False) -> None:
        self.path.write_text(
            json.dumps(
                dict(
                    issuer="https://issuer.example",
                    audience="agentostat",
                    expires=int(time.time()) + 600,
                    public_keys={kid: self.pem},
                    revoked=["test"] if revoked else [],
                    grants=[
                        dict(
                            subject="operator",
                            client="cli",
                            tenant="demo",
                            project="local",
                            environment="test",
                            region="local",
                            capabilities=["replay"],
                        )
                    ],
                )
            )
        )

    def sign(self, kid: str = "a", typ: str = "at+jwt", **claims: Any) -> str:
        now = int(time.time())
        payload = dict(
            iss="https://issuer.example",
            aud="agentostat",
            iat=now,
            nbf=now,
            exp=now + 120,
            jti="test",
            sub="operator",
            client_id="cli",
            scope="agentostat.replay",
        )
        return "Bearer " + jwt.encode(
            dict(payload, **claims), self.key, algorithm="RS256", headers={"kid": kid, "typ": typ}
        )


async def test_rotation_revocation_and_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    issuer = Issuer(tmp_path / "policy")
    monkeypatch.setenv("AGENTOSTAT_REGION", "local")
    monkeypatch.setenv("AGENTOSTAT_POLICY_FILE", str(issuer.path))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app()), base_url="http://test"
    ) as c:

        async def post(token: str) -> int:
            return (
                await c.post("/v1/replay", json=example(), headers={"authorization": token})
            ).status_code

        assert (await c.get("/readyz")).status_code == 204
        token = issuer.sign()
        assert await post(token) == 200
        assert await post(issuer.sign(scope="agentostat.erase")) == 403
        for kwargs in (
            dict(typ="JWT"),
            dict(kid="b"),
            dict(aud="other"),
            dict(iss="https://other"),
            dict(client_id="forged"),
            dict(exp=1),
            dict(exp=int(time.time()) + 1000),
            dict(sub="other"),
            dict(nbf=True),
            dict(aud=["agentostat", "other"]),
        ):
            assert await post(issuer.sign(**kwargs)) == 401
        assert await post(Issuer(tmp_path / "other").sign()) == 401
        assert (
            await c.post("/v1/replay", json=example(), headers=[("authorization", token)] * 2)
        ).status_code == 401
        issuer.save(revoked=True)
        assert await post(token) == 401
        issuer.save(kid="b")
        assert await post(token) == 401
        assert await post(issuer.sign(kid="b")) == 200
        issuer.path.write_text("{}")
        assert (await c.get("/readyz")).status_code == 503
        assert (await c.get("/livez")).status_code == 204
        assert await post(token) == 401
        with pytest.raises(ValueError):
            app()


async def test_quota_and_mid_body_revocation(tmp_path: Path) -> None:
    issuer = Issuer(tmp_path / "policy")
    server = create_replay_app(region="local", authenticate=Access(issuer.path), per_minute=1)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server),
        base_url="http://test",
        headers={"authorization": issuer.sign(), "content-type": "application/json"},
    ) as c:
        from collections.abc import AsyncIterator

        async def body() -> AsyncIterator[bytes]:
            issuer.save(revoked=True)
            yield json.dumps(example()).encode()

        assert (await c.post("/v1/replay", content=body())).status_code == 403
        issuer.save()
        assert (await c.post("/v1/replay", json=example())).status_code == 429


async def test_real_loopback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio
    import socket

    import uvicorn

    issuer = Issuer(tmp_path / "policy")
    monkeypatch.setenv("AGENTOSTAT_REGION", "local")
    monkeypatch.setenv("AGENTOSTAT_POLICY_FILE", str(issuer.path))
    service = uvicorn.Server(uvicorn.Config(app(), log_config=None, access_log=False, ws="none"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        task = asyncio.create_task(service.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{port}", trust_env=False
                ) as c:
                    assert (await c.post("/v1/replay", json=example())).status_code == 401
                    result = await c.post(
                        "/v1/replay", json=example(), headers={"authorization": issuer.sign()}
                    )
                    assert result.json()["passed"] == 1
        finally:
            service.should_exit = True
            await task
