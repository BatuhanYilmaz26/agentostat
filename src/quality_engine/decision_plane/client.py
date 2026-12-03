"""Async HTTP client for LiteLLM's provider-agnostic `/v1/decisions` route."""

import time
from types import TracebackType
from typing import Any, Literal, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field


class DecisionClientError(RuntimeError):
    """Raised on gateway timeout, HTTP 4xx/5xx, or invalid `/v1/decisions` responses."""


class ChoiceOption(BaseModel):
    """Single discrete choice option with optional rubric description."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    value: str | bool
    description: str | None = None


class ScoreLevel(BaseModel):
    """Single ordered rating level (lowest first) for a `score` question."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str = Field(min_length=1)
    description: str | None = None


class PredicateQuestion(BaseModel):
    """Boolean yes/no question returning calibrated probability P in [0.0, 1.0]."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["predicate"] = "predicate"
    name: str = Field(min_length=1)
    instructions: str = Field(min_length=1)


class ChoiceQuestion(BaseModel):
    """Discrete classification across 2-255 labeled options."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["choice"] = "choice"
    name: str = Field(min_length=1)
    instructions: str = Field(min_length=1)
    choices: list[ChoiceOption] = Field(min_length=2, max_length=255)


class ScoreQuestion(BaseModel):
    """Ordered categorical rating across 2-10 levels."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["score"] = "score"
    name: str = Field(min_length=1)
    instructions: str = Field(min_length=1)
    levels: list[ScoreLevel] = Field(min_length=2, max_length=10)


DecisionQuestion = PredicateQuestion | ChoiceQuestion | ScoreQuestion


class DecisionAnswer(BaseModel):
    """Normalized answer parsed from one entry in LiteLLM's `answers` array."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    type: Literal["predicate", "choice", "score"]
    name: str
    probability: float | None = Field(default=None, ge=0.0, le=1.0)
    choice: str | bool | None = None
    score: float | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    probabilities: dict[str, float] = Field(default_factory=dict)


class DecisionBatchResponse(BaseModel):
    """Normalized response for a parallel batch of System 1 questions."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str
    answers: dict[str, DecisionAnswer]
    latency_ms: float = Field(ge=0.0)
    cost_usd: float = Field(default=0.0, ge=0.0)


def _normalize_answer(raw: dict[str, Any]) -> DecisionAnswer:
    """Flatten LiteLLM's wire `probabilities` list into a label -> probability mapping."""
    q_type = raw["type"]
    probs: dict[str, float] = {}
    if q_type == "predicate":
        yes_prob = float(raw["probability"])
        probs = {"true": yes_prob, "false": max(0.0, round(1.0 - yes_prob, 6))}
    else:
        for item in raw.get("probabilities", []):
            key = str(item["label"]) if "label" in item else str(item["value"])
            probs[key] = float(item["probability"])

    return DecisionAnswer(
        type=q_type,
        name=str(raw["name"]),
        probability=float(raw["probability"]) if "probability" in raw else None,
        choice=raw.get("choice"),
        score=float(raw["score"]) if "score" in raw else None,
        confidence=float(raw["confidence"]) if "confidence" in raw else None,
        probabilities=probs,
    )


class DecisionClient:
    """Async client calling LiteLLM's unified `POST /v1/decisions` endpoint."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        timeout_seconds: float = 2.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=httpx.Timeout(timeout_seconds),
            headers={"Authorization": f"Bearer {api_key}"},
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying HTTP pool only if created by this client."""
        if self._owns_client:
            await self._client.aclose()

    async def evaluate(
        self,
        *,
        model: str,
        input_text: str,
        questions: list[DecisionQuestion],
        traceparent: str | None = None,
    ) -> DecisionBatchResponse:
        """Evaluate 1-128 typed System 1 questions in a single parallel pass."""
        normalized_model = model.strip()
        if normalized_model.lower() == "latest" or normalized_model.lower().endswith(
            ("-latest", ":latest")
        ):
            raise ValueError(f"Mutable model alias '{model}' is forbidden for System 1 gates.")
        if not 1 <= len(questions) <= 128:
            raise ValueError("LiteLLM /v1/decisions requires between 1 and 128 questions.")

        payload: dict[str, Any] = {
            "model": normalized_model,
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": input_text}],
                }
            ],
            "questions": [q.model_dump(exclude_none=True) for q in questions],
        }
        headers = {"traceparent": traceparent} if traceparent else None

        start = time.perf_counter()
        try:
            response = await self._client.post("/v1/decisions", json=payload, headers=headers)
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise DecisionClientError(f"Decision gateway call failed: {exc}") from exc
        latency_ms = (time.perf_counter() - start) * 1000.0

        try:
            cost_header = response.headers.get("x-litellm-response-cost", "0.0")
            cost_usd = max(0.0, float(cost_header))
            answers = {
                ans.name: ans for ans in (_normalize_answer(item) for item in data["answers"])
            }
            return DecisionBatchResponse(
                model=str(data.get("model", normalized_model)),
                answers=answers,
                latency_ms=latency_ms,
                cost_usd=cost_usd,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise DecisionClientError(f"Malformed /v1/decisions response: {exc}") from exc