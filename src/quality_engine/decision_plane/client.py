"""Async HTTP client for LiteLLM's provider-agnostic `/v1/decisions` route."""

import asyncio
import math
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
    cost_usd: float | None = Field(default=None, ge=0.0)


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Expected a JSON number.")
    if not math.isfinite(value):
        raise ValueError("Non-finite decision value.")
    return float(value)


def _normalize_answer(raw: dict[str, Any], question: DecisionQuestion) -> DecisionAnswer:
    """Bind each answer to its requested schema before any policy is evaluated."""
    if raw["type"] != question.type:
        raise ValueError("Mismatched answer type.")
    if isinstance(question, PredicateQuestion):
        p = _number(raw["probability"])
        return DecisionAnswer(
            type="predicate",
            name=question.name,
            probability=p,
            probabilities={"true": p, "false": 1.0 - p},
        )

    choices = isinstance(question, ChoiceQuestion)
    expected = (
        [str(option.value) for option in question.choices]
        if isinstance(question, ChoiceQuestion)
        else [level.label for level in question.levels]
    )
    probs: dict[str, float] = {}
    if not isinstance(raw["probabilities"], list):
        raise ValueError("Expected a probability list.")
    for item in raw["probabilities"]:
        label = str(item["value"] if choices else item["label"])
        p = _number(item["probability"])
        if label in probs or not 0 <= p <= 1:
            raise ValueError("Duplicate or invalid probability.")
        probs[label] = p
    if set(expected) != probs.keys() or not math.isclose(sum(probs.values()), 1, abs_tol=1e-4):
        raise ValueError("Incomplete probability distribution.")
    if choices and (
        type(raw["choice"]) not in (str, bool) or probs[str(raw["choice"])] != max(probs.values())
    ):
        raise ValueError("Choice contradicts distribution.")
    return DecisionAnswer(
        type=question.type,
        name=question.name,
        choice=raw["choice"] if choices else None,
        score=None if choices else _number(raw["score"]),
        confidence=_number(raw["confidence"]),
        probabilities=probs,
    )


class DecisionClient:
    """Async client calling LiteLLM's unified `POST /v1/decisions` endpoint."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        timeout_seconds: float = 0.4,
        http_client: httpx.AsyncClient | None = None,
        *,
        approved_models: dict[str, frozenset[str]] | None = None,
    ) -> None:
        self._approved_models = None if approved_models is None else dict(approved_models)
        self._timeout_seconds = timeout_seconds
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
        if (
            not normalized_model
            or normalized_model.lower() == "latest"
            or normalized_model.lower().endswith(("-latest", ":latest"))
        ):
            raise ValueError(f"Mutable model alias '{model}' is forbidden for System 1 gates.")
        if self._approved_models is not None and not self._approved_models.get(normalized_model):
            raise DecisionClientError("Unapproved decision route.")
        if not 1 <= len(questions) <= 128:
            raise ValueError("LiteLLM /v1/decisions requires between 1 and 128 questions.")

        if len({q.name for q in questions}) != len(questions):
            raise ValueError("Question names must be unique.")

        payload: dict[str, Any] = {
            "model": normalized_model,
            "input": [
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": input_text}],
                }
            ],
            "questions": [q.model_dump(mode="json", exclude_none=True) for q in questions],
        }
        headers = {"traceparent": traceparent} if traceparent else None

        start = time.perf_counter()
        try:
            # HTTPX timeouts are per operation. Bound total wall time across network phases.
            async with asyncio.timeout(self._timeout_seconds):
                response = await self._client.post("/v1/decisions", json=payload, headers=headers)
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError, TimeoutError) as exc:
            raise DecisionClientError(f"Decision gateway call failed: {exc}") from exc
        latency_ms = (time.perf_counter() - start) * 1000.0

        try:
            if not isinstance(data, dict) or not isinstance(data["answers"], list):
                raise ValueError("Expected a decision batch.")
            returned_model = data["model"]
            if (
                not isinstance(returned_model, str)
                or not returned_model.strip()
                or (
                    returned_model.strip().lower().endswith(("-latest", ":latest", "/latest"))
                    or returned_model.strip().lower() == "latest"
                )
            ):
                raise ValueError("Invalid gateway model.")
            if (
                self._approved_models is not None
                and returned_model.strip() not in self._approved_models[normalized_model]
            ):
                raise ValueError("Unexpected deployment.")
            raw_cost = response.headers.get("x-litellm-response-cost")
            cost_usd = None if raw_cost is None else float(raw_cost)
            if cost_usd is not None and (not math.isfinite(cost_usd) or cost_usd < 0):
                raise ValueError("Invalid cost.")
            answers = {}
            pending = {q.name: q for q in questions}
            for item in data["answers"]:
                question = pending.pop(item["name"])
                answers[question.name] = _normalize_answer(item, question)
            if pending:
                raise ValueError("Missing decision answers.")
            return DecisionBatchResponse(
                model=returned_model.strip(),
                answers=answers,
                latency_ms=latency_ms,
                cost_usd=cost_usd,
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            raise DecisionClientError("Malformed decision response.") from None
