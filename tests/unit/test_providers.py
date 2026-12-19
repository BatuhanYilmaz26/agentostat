import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from quality_engine.providers import Bedrock, Message, raven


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
    fake.deny = True
    with pytest.raises(ValueError, match="stopped"):
        provider.generate("test")
    with pytest.raises(ValueError, match="configuration"):
        replace(provider, region="other").generate("test")
    with pytest.raises(ValueError, match="configuration"):
        replace(provider, model="global.amazon.other").generate("test")
