import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from quality_engine.providers import AzureFoundry, Bedrock, Message, VertexAI, raven


async def test_raven() -> None:
    calls = []
    source = {"path": [0, "content"], "start": 1, "end": 3}

    def send(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        assert json.loads(request.content)["questions"]["found"]["type"] == "noul"
        return httpx.Response(
            200,
            json={
                "model": "raven-1",
                "answers": {
                    "found": {"noul": 0.92, "evidence": [{"text": "ok", "sources": [source]}]}
                },
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:

        async def run(approved: bool) -> tuple[str, ...]:
            result = await raven(
                client,
                approved_us=approved,
                token="fixture",
                workspace="fixture",
                messages=[Message(event_id="one", role="user", content="🙂ok")],
                questions={"found": "Was the result found?"},
            )
            return result["found"].evidence

        with pytest.raises(ValueError):
            await run(False)
        assert not calls
        assert await run(True) == ("one",)
        source["start"] = 2
        with pytest.raises(ValueError):
            await run(True)
        assert calls == ["https://gateway.smith.langchain.com/v1/systemone"] * 2


class Events(list[dict[str, Any]]):
    closed = False

    def close(self) -> None:
        self.closed = True


class Fake:
    meta = SimpleNamespace(region_name="eu-west-1")
    usage = {"inputTokens": 3, "outputTokens": 2}
    deny = False

    def __init__(self) -> None:
        self.events = Events(
            [
                {"contentBlockDelta": {"delta": {"text": "ok"}}},
                {"messageStop": {"stopReason": "end_turn"}},
                {"metadata": {"usage": self.usage}},
            ]
        )

    def converse_stream(self, **kwargs: Any) -> dict[str, Any]:
        return {"stream": self.events}

    def converse(self, **kwargs: Any) -> dict[str, Any]:
        assert kwargs["modelId"] == "amazon.demo-v1:0"
        return {
            "output": {"message": {"content": [{"text": "ok"}]}},
            "stopReason": "end_turn",
            "usage": self.usage,
        }

    def apply_guardrail(self, **kwargs: Any) -> dict[str, Any]:
        return {"action": "GUARDRAIL_INTERVENED" if self.deny else "NONE"}


def test_native_runtime() -> None:
    fake = Fake()
    deployment = ("eu-west-1", "amazon.demo-v1:0", "policy", "1")
    provider = Bedrock(fake, *deployment, frozenset({deployment}))
    assert provider.generate("test") == provider.generate("test", stream=True)
    assert fake.events.closed
    fake.events = Events([{"internalServerException": {}}])
    with pytest.raises(ValueError):
        provider.generate("test", stream=True)
    assert fake.events.closed
    with pytest.raises(ValueError, match="Incomplete"):
        provider.generate("test", max_tokens=1)
    fake.events = Events([{"contentBlockDelta": {"delta": {"text": "x" * 16001}}}])
    with pytest.raises(ValueError, match="oversized"):
        provider.generate("test", stream=True)
    assert fake.events.closed
    fake.deny = True
    with pytest.raises(ValueError, match="stopped"):
        provider.generate("test")
    with pytest.raises(ValueError, match="configuration"):
        replace(provider, region="other").generate("test")
    with pytest.raises(ValueError, match="configuration"):
        replace(provider, model="global.amazon.other").generate("test")


async def test_native_azure_foundry_and_vertex_ai() -> None:
    async def good_token() -> str:
        return "tok-123"

    azure_state: dict[str, Any] = {
        "status": 200,
        "body": {
            "model": "gpt-4o-mini-2026-07-18",
            "choices": [{"finish_reason": "stop", "message": {"content": "verified"}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2},
        },
    }

    def azure_send(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://acct-eu.openai.azure.com/openai/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer tok-123"
        return httpx.Response(azure_state["status"], json=azure_state["body"])

    async with httpx.AsyncClient(transport=httpx.MockTransport(azure_send)) as client:
        dep = ("acct-eu", "westeurope", "fast-deploy", "gpt-4o-mini-2026-07-18")
        azure = AzureFoundry(
            client=client,
            resource=dep[0],
            region=dep[1],
            deployment=dep[2],
            expected_model=dep[3],
            approved_deployments=frozenset({dep}),
            token_provider=good_token,
        )
        gen = await azure.generate("hello")
        assert gen.text == "verified"
        assert gen.observed_model == "gpt-4o-mini-2026-07-18"
        assert (gen.input_tokens, gen.output_tokens) == (5, 2)

        with pytest.raises(ValueError, match="Incomplete"):
            await azure.generate("hello", max_tokens=1)
        # Content filter or model-version mismatch must fail closed.
        azure_state["body"] = {
            **azure_state["body"],
            "choices": [{"finish_reason": "content_filter", "message": {"content": "x"}}],
        }
        with pytest.raises(ValueError, match="filtered"):
            await azure.generate("hello")
        azure_state["body"] = {
            "model": "other-model",
            "choices": [{"finish_reason": "stop", "message": {"content": "x"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        with pytest.raises(ValueError, match="mismatched"):
            await azure.generate("hello")
        with pytest.raises(ValueError, match="Unapproved"):
            await replace(azure, region="global").generate("hello")

    vertex_state: dict[str, Any] = {
        "status": 200,
        "body": {
            "modelVersion": "gemini-2.5-flash-001",
            "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "ok"}]}}],
            "usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 1},
        },
    }

    def vertex_send(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == (
            "https://europe-west4-aiplatform.googleapis.com/v1/projects/proj-eu-01"
            "/locations/europe-west4/publishers/google/models/gemini-2.5-flash-001:generateContent"
        )
        return httpx.Response(vertex_state["status"], json=vertex_state["body"])

    async with httpx.AsyncClient(transport=httpx.MockTransport(vertex_send)) as client:
        vdep = ("proj-eu-01", "europe-west4", "gemini-2.5-flash-001", "gemini-2.5-flash-001")
        vertex = VertexAI(
            client=client,
            project=vdep[0],
            region=vdep[1],
            model=vdep[2],
            expected_model=vdep[3],
            approved_deployments=frozenset({vdep}),
            token_provider=good_token,
        )
        vgen = await vertex.generate("hello")
        assert vgen.text == "ok" and vgen.observed_model == "gemini-2.5-flash-001"
        vertex_state["body"]["usageMetadata"]["thoughtsTokenCount"] = 4
        assert (await vertex.generate("hello", max_tokens=5)).additional_thought_tokens == 4
        with pytest.raises(ValueError, match="Incomplete"):
            await vertex.generate("hello", max_tokens=4)
        vertex_state["body"] = {
            **vertex_state["body"],
            "candidates": [{"finishReason": "SAFETY", "content": {"parts": [{"text": "x"}]}}],
        }
        with pytest.raises(ValueError, match="filtered"):
            await vertex.generate("hello")
        vertex_state["status"] = 403
        with pytest.raises(ValueError, match="rejected"):
            await vertex.generate("hello")
        with pytest.raises(ValueError, match="Unapproved"):
            await replace(vertex, model="gemini-latest").generate("hello")
