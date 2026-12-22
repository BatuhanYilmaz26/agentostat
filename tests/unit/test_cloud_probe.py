import json
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from quality_engine import cloud_probe as cp


def config(**extra: Any) -> dict[str, Any]:
    return dict(
        dict(
            provider="aws",
            region="us-west-2",
            account="123456789012",
            profile="demo",
            model="amazon.example-v1:0",
            expected_model="amazon.example-v1:0",
            guardrail="abc123",
            version=1,
            expires=int(time.time()) + 600,
            currency="USD",
            budget_id="trial",
            max_micros=100,
            reserve_micros=90,
        ),
        **extra,
    )


@pytest.mark.parametrize(
    "changes",
    [
        dict(expires=10),
        dict(region="global"),
        dict(model="us.amazon.sample"),
        dict(guardrail=None),
        dict(profile="a&b"),
        dict(reserve_micros=101),
        dict(max_micros=True),
        dict(url="custom"),
    ],
)
def test_config(tmp_path: Path, changes: dict[str, Any]) -> None:
    path = tmp_path / "permit"
    path.write_text(json.dumps(config(**changes)))
    with pytest.raises(ValueError):
        cp.probe(path, None)


def test_one_shot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    calls = []

    def invoke(*args: str) -> str:
        calls.append(args[1])
        if args[1] == "sts":
            return '{"Account":"123456789012"}'
        assert json.loads(args[4])["inferenceConfig"]["maxTokens"] == 16
        return json.dumps(
            dict(
                output=dict(message=dict(content=[dict(text="OK")])),
                usage=dict(inputTokens=11, outputTokens=1),
                stopReason="end_turn",
            )
        )

    monkeypatch.setattr(cp, "cli", invoke)
    path = tmp_path / "permit"
    path.write_text(json.dumps(config()))
    sha = cp.probe(path, None)["preflight"]
    with pytest.raises(ValueError):
        cp.probe(path, sha + "1")
    assert not calls
    assert cp.probe(path, sha)["identity"] == "request_only"
    with pytest.raises(FileExistsError):
        cp.probe(path, sha)
    assert calls == ["sts", "bedrock-runtime"]
    path2 = tmp_path / "permit2"
    path2.write_bytes(path.read_bytes())
    with pytest.raises(FileExistsError):
        cp.probe(path2, sha)
    assert calls == ["sts", "bedrock-runtime"]
    path2 = tmp_path / "permit3"
    path2.write_text(json.dumps(config(budget_id="trial2")))
    sha = cp.probe(path2, None)["preflight"]
    monkeypatch.setattr(cp, "cli", lambda *a: '{"Account":"wrong"}')
    with pytest.raises(ValueError):
        cp.probe(path2, sha)
    with pytest.raises(FileExistsError):
        cp.probe(path2, sha)


@pytest.mark.parametrize("azure", [True, False])
def test_native_http(azure: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    target = "demo-model-001"
    p = cp.Permit(
        **config(
            provider="azure" if azure else "gcp",
            region="eastus" if azure else "us-central1",
            account="sample-res",
            profile="a" * 36 if azure else "probe-runner",
            guardrail=None,
            version=None,
            model="demo",
            expected_model=target,
        )
    )

    def respond(r: httpx.Request) -> httpx.Response:
        assert r.headers["authorization"] == "Bearer test"
        assert r.url.host == (
            "sample-res.openai.azure.com" if azure else "us-central1-aiplatform.googleapis.com"
        )
        if azure:
            assert json.loads(r.content)["max_completion_tokens"] == 16
            return httpx.Response(
                200,
                json=dict(
                    choices=[dict(message=dict(content="OK"), finish_reason="stop")],
                    model=target,
                    usage=dict(prompt_tokens=5, completion_tokens=1),
                ),
            )
        assert json.loads(r.content)["generationConfig"]["maxOutputTokens"] == 16
        return httpx.Response(
            200,
            json=dict(
                candidates=[dict(content=dict(parts=[dict(text="OK")]), finishReason="STOP")],
                modelVersion=target,
                usageMetadata=dict(promptTokenCount=5, candidatesTokenCount=1),
            ),
        )

    client = httpx.Client
    monkeypatch.setattr(cp, "cli", lambda *a: "test")
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw)
    )
    r = cp.invoke(p)
    assert cp.receipt(p, r)["identity"] == "response_match"
    r["model" if azure else "modelVersion"] = "unknown"
    with pytest.raises(ValueError):
        cp.receipt(p, r)


def test_racing_reservations_fail_closed(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    ledger = tmp_path / "ledger"
    permits = [cp.Permit(**config(profile=f"profile{n}", reserve_micros=40)) for n in range(6)]

    def reserve(p: cp.Permit) -> int:
        try:
            return cp._reserve(p, ledger)
        except ValueError:
            return -1

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert sorted(pool.map(reserve, permits)) == [-1, -1, -1, -1, 20, 60]
    for changes in (dict(currency="EUR"), dict(max_micros=101), dict(reserve_micros=21)):
        with pytest.raises(ValueError):
            cp._reserve(cp.Permit(**config(**changes)), ledger)


def test_failed_invoke_keeps_charge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_p: cp.Permit) -> dict[str, Any]:
        raise TimeoutError

    monkeypatch.setattr(cp, "invoke", fail)
    ledger = tmp_path / "ledger"
    first = tmp_path / "a"
    first.write_text(json.dumps(config()))
    sha = cp.probe(first, None, ledger=ledger)["preflight"]
    assert not ledger.exists()
    with pytest.raises(TimeoutError):
        cp.probe(first, sha, ledger=ledger)
    other = tmp_path / "b"
    other.write_text(json.dumps(config(profile="other")))
    with pytest.raises(ValueError, match="exhausted"):
        cp.probe(other, cp.probe(other, None, ledger=ledger)["preflight"], ledger=ledger)
