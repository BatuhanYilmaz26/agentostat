"""Opt-in native clients for synthetic, asynchronous evaluation."""

import asyncio
import json
import math
import re
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field

from quality_engine.schemas.replay import ScopeToken, reject_duplicate_keys


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    event_id: ScopeToken
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=8192)


@dataclass(frozen=True)
class Judgment:
    probability: float
    evidence: tuple[str, ...]


async def raven(
    client: httpx.AsyncClient,
    *,
    approved_us: bool,
    workspace: str,
    token: str,
    messages: list[Message],
    questions: dict[str, str],
) -> dict[str, Judgment]:
    """Strict text subset. Only pass explicitly approved synthetic trajectories."""
    if approved_us is not True or not workspace or not token:
        raise ValueError("US destination and credentials required")
    if (
        not 1 <= len(messages) <= 256
        or len({m.event_id for m in messages}) != len(messages)
        or not 1 <= len(questions) <= 10
        or any(
            not re.fullmatch("[a-z_]{1,48}", k) or not v.strip() or len(v) > 1000
            for k, v in questions.items()
        )
    ):
        raise ValueError("Invalid request")
    data = {
        "model": "raven-1",
        "state": [{"role": m.role, "content": m.content} for m in messages],
        "questions": {k: {"type": "noul", "instructions": v} for k, v in questions.items()},
    }
    if len(json.dumps(data).encode()) > 262144:
        raise ValueError("Over budget")
    async with asyncio.timeout(30):
        async with client.stream(
            "POST",
            "https://gateway.smith.langchain.com/v1/systemone",
            headers={"Authorization": "Bearer " + token, "X-Tenant-Id": workspace},
            json=data,
            follow_redirects=False,
        ) as response:
            if response.status_code != 200:
                raise ValueError("Reviewer unavailable")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > 1048576:
                    raise ValueError("Oversized review")
                body.extend(chunk)
    try:
        raw = json.loads(body, object_pairs_hook=reject_duplicate_keys)
        answers = raw["answers"]
        if (
            raw["model"] != "raven-1"
            or not isinstance(answers, dict)
            or answers.keys() != questions.keys()
        ):
            raise ValueError("Reviewer identity or questions differ")
        output = {}
        for key, answer in answers.items():
            value = answer["noul"]
            if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError("Invalid noul")
            events = []
            for passage in answer["evidence"]:
                # Accept only an exact single-source quotation. Discard its text.
                (source,) = passage["sources"]
                index, field = source["path"]
                start, end = source["start"], source["end"]
                if (
                    field != "content"
                    or any(type(n) is not int for n in (index, start, end))
                    or not 0 <= index < len(messages)
                    or not 0 <= start < end <= len(messages[index].content)
                    or messages[index].content[start:end] != passage["text"]
                ):
                    raise ValueError("Unresolved evidence")
                events.append(messages[index].event_id)
            if not events:
                raise ValueError("No evidence")
            output[key] = Judgment(float(value), tuple(events))
        return output
    except (TypeError, KeyError, IndexError, RecursionError, OverflowError, ValueError):
        raise ValueError("Invalid reviewer response") from None


class Runtime(Protocol):
    """Caller owns the regional Bedrock Runtime client, credentials and socket limits."""

    def converse(self, **kwargs: Any) -> dict[str, Any]: ...
    def converse_stream(self, **kwargs: Any) -> dict[str, Any]: ...
    def apply_guardrail(self, **kwargs: Any) -> dict[str, Any]: ...
    @property
    def meta(self) -> Any: ...


@dataclass(frozen=True)
class Generation:
    requested_model: str
    text: str
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class Bedrock:
    runtime: Runtime
    region: str
    model: str
    guardrail: str
    version: str
    approved_deployments: frozenset[tuple[str, str, str, str]]

    def _check(self, text: str) -> None:
        if (
            (self.region, self.model, self.guardrail, self.version) not in self.approved_deployments
            or self.runtime.meta.region_name != self.region
            or not self.region
            or not re.fullmatch(r"[a-z0-9-]+[.][a-zA-Z0-9.:-]+", self.model)
            or self.model.split(".")[0] not in {"amazon", "anthropic", "cohere", "meta", "mistral"}
            or "latest" in self.model
            or not self.guardrail
            or not self.version.isdecimal()
            or not 1 <= len(text) <= 16000
        ):
            raise ValueError("Unapproved configuration or input")

    def assess(self, text: str, *, source: Literal["INPUT", "OUTPUT"]) -> bool:
        """Return intervention status, never a confidence or grant."""
        self._check(text)
        result = self.runtime.apply_guardrail(
            guardrailIdentifier=self.guardrail,
            guardrailVersion=self.version,
            source=source,
            content=[{"text": {"text": text}}],
        )
        if result.get("action") not in {"NONE", "GUARDRAIL_INTERVENED"}:
            raise ValueError("Missing guardrail outcome")
        return bool(result["action"] == "GUARDRAIL_INTERVENED")

    def generate(self, prompt: str, *, stream: bool = False) -> Generation:
        """Buffer until stop and output assessment. Never expose a partial completion."""
        self._check(prompt)
        if self.assess(prompt, source="INPUT"):
            raise ValueError("Input stopped")
        args = dict(
            modelId=self.model,
            messages=[{"role": "user", "content": [{"text": prompt}]}],
            inferenceConfig={"maxTokens": 512},
        )
        if stream:
            events = self.runtime.converse_stream(**args)["stream"]
            parts = []
            stop = None
            usage = None
            try:
                for i, event in enumerate(events):
                    if i >= 4096 or len(event) != 1:
                        raise ValueError("Invalid stream")
                    kind, block = next(iter(event.items()))
                    if kind == "contentBlockDelta" and stop is None:
                        parts.append(block["delta"]["text"])
                    elif kind == "messageStop" and stop is None:
                        stop = block["stopReason"]
                    elif kind == "metadata" and stop is not None and usage is None:
                        usage = block["usage"]
                    elif kind not in {"messageStart", "contentBlockStop"}:
                        raise ValueError("Unexpected stream event")
            finally:
                events.close()
            text = "".join(parts)
        else:
            result = self.runtime.converse(**args)
            stop = result["stopReason"]
            usage = result["usage"]
            (content,) = result["output"]["message"]["content"]
            text = content["text"]
        if (
            stop != "end_turn"
            or not usage
            or not isinstance(text, str)
            or any(
                type(usage.get(k)) is not int or usage[k] < 0
                for k in ("inputTokens", "outputTokens")
            )
            or self.assess(text, source="OUTPUT")
        ):
            raise ValueError("Incomplete or blocked output")
        return Generation(self.model, text, usage["inputTokens"], usage["outputTokens"])
