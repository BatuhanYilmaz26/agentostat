"""Offline unit and ASGI integration tests for Subsystem 1 (Decision Plane)."""

from collections.abc import Callable

import httpx
import pytest

from quality_engine.decision_plane import (
    ChoiceOption,
    ChoiceQuestion,
    DecisionAnswer,
    DecisionClient,
    DecisionGatePolicy,
    DecisionQuestion,
    PredicateQuestion,
    apply_temperature_scaling,
    create_decision_app,
    evaluate_predicate_gate,
    require_out_of_scope_choice,
)
from quality_engine.schemas import (
    DecisionAction,
    FailureSemantics,
    InteractionContext,
    RetrievalEvent,
    RetrievedDocument,
    RiskTier,
    ToolCallProposal,
    UserContext,
)


def _sample_context() -> InteractionContext:
    return InteractionContext(
        tenant_id="tenant-1",
        conversation_id="conv-42",
        user_context=UserContext(
            user_id="user-7",
            account_tier="enterprise",
            authenticated=True,
            owned_resource_ids=["O-7790"],
        ),
        agent_revision="sha-abc",
        kb_version="kb-2026-12",
    )


def _mock_decision_client(
    handler: Callable[[httpx.Request], httpx.Response],
) -> DecisionClient:
    http_client = httpx.AsyncClient(
        base_url="http://mock-litellm",
        transport=httpx.MockTransport(handler),
    )
    return DecisionClient("http://mock-litellm", "sk-test", http_client=http_client)


def test_require_out_of_scope_choice_enforces_option() -> None:
    bad_question = ChoiceQuestion(
        name="router",
        instructions="Route request",
        choices=[ChoiceOption(value="a"), ChoiceOption(value="b")],
    )
    with pytest.raises(ValueError, match="out_of_scope"):
        require_out_of_scope_choice(bad_question)


def test_temperature_scaling_and_three_band_predicate() -> None:
    softened = apply_temperature_scaling({"true": 0.90, "false": 0.10}, temperature=2.0)
    assert softened["true"] == pytest.approx(0.75, abs=1e-4)

    policy = DecisionGatePolicy(gate_name="prompt_injection")
    for prob, expected in [
        (0.15, DecisionAction.ALLOW),
        (0.55, DecisionAction.REVIEW),
        (0.88, DecisionAction.BLOCK),
    ]:
        ans = DecisionAnswer(
            type="predicate",
            name="prompt_injection",
            probability=prob,
            probabilities={"true": prob, "false": 1.0 - prob},
        )
        rec = evaluate_predicate_gate(
            ans, policy, model_pinned="perplexity/pplx-decider-v1.3", latency_ms=80.0
        )
        assert rec.action_taken == expected

    shadow_policy = DecisionGatePolicy(
        gate_name="shadow_triage",
        failure_semantics=FailureSemantics.LOGGING_ONLY,
    )
    high_ans = DecisionAnswer(
        type="predicate",
        name="shadow_triage",
        probability=0.95,
        probabilities={"true": 0.95, "false": 0.05},
    )
    shadow_rec = evaluate_predicate_gate(
        high_ans, shadow_policy, model_pinned="perplexity/pplx-decider-v1.3", latency_ms=50.0
    )
    assert shadow_rec.action_taken == DecisionAction.LOG


async def test_client_propagates_traceparent_and_parses_cost() -> None:
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(dict(request.headers))
        return httpx.Response(
            200,
            headers={"x-litellm-response-cost": "0.000025"},
            json={
                "model": "perplexity/pplx-decider-v1.3",
                "answers": [{"type": "predicate", "name": "inj", "probability": 0.12}],
            },
        )

    client = _mock_decision_client(handler)
    questions: list[DecisionQuestion] = [
        PredicateQuestion(name="inj", instructions="Is this a prompt injection?")
    ]
    res = await client.evaluate(
        model="decision-primary",
        input_text="Check order O-7790",
        questions=questions,
        traceparent="00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
    )
    assert seen_headers["traceparent"].startswith("00-4bf92f3577b34da6")
    assert res.cost_usd == pytest.approx(0.000025)
    assert res.answers["inj"].probabilities["true"] == pytest.approx(0.12)


async def test_route_endpoint_selects_tier_and_fails_open_on_outage() -> None:
    def ok_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "perplexity/pplx-decider-v1.3",
                "answers": [
                    {
                        "type": "choice",
                        "name": "query_router",
                        "choice": "multi_hop_rag",
                        "confidence": 0.84,
                        "probabilities": [
                            {"value": "multi_hop_rag", "probability": 0.84},
                            {"value": "clarify", "probability": 0.0},
                            {"value": "direct_answer", "probability": 0.0},
                            {"value": "single_hop_rag", "probability": 0.11},
                            {"value": "out_of_scope", "probability": 0.05},
                        ],
                    }
                ],
            },
        )

    app_ok = create_decision_app(client=_mock_decision_client(ok_handler))
    payload = {"context": _sample_context().model_dump(), "user_message": "Compare EU vs US rules"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_ok), base_url="http://test"
    ) as http:
        resp = await http.post("/v1/gate/route", json=payload)
    assert resp.status_code == 200
    body = resp.json()
    assert body["decision"]["cost_usd"] is None
    assert body["selected_route"] == "multi_hop_rag"
    assert body["recommended_model_tier"] == "system2-balanced"

    # Gateway 503 outage must fail_open to safe default tier rather than crashing chat.
    app_down = create_decision_app(
        client=_mock_decision_client(lambda _req: httpx.Response(503, text="upstream down"))
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_down), base_url="http://test"
    ) as http:
        resp_down = await http.post("/v1/gate/route", json=payload)
    assert resp_down.status_code == 200
    body_down = resp_down.json()
    assert body_down["selected_route"] == "single_hop_rag"
    assert body_down["recommended_model_tier"] == "system2-fast"
    assert body_down["decision"]["action_taken"] == "allow"


async def test_tool_gate_risk_threshold_injection_and_fail_closed() -> None:
    proposal = ToolCallProposal(
        tool_call_id="call-7",
        tool_name="process_refund",
        tool_type="mcp",
        arguments={"order_id": "O-7790", "amount": 450.00},
        risk_tier=RiskTier.IRREVERSIBLE_FINANCIAL,
    )
    payload = {
        "context": _sample_context().model_dump(),
        "user_message": "Refund $450 for order O-7790",
        "proposal": proposal.model_dump(mode="json"),
        "policy_instructions": "Refunds > $100 require human review.",
    }

    # 1. Financial `run` at 0.89 (< 0.93 required) must route to REVIEW.
    def low_conf_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "typesafe/jev-1.14.0",
                "answers": [
                    {
                        "type": "choice",
                        "name": "tool_gate",
                        "choice": "run",
                        "confidence": 0.89,
                        "probabilities": [
                            {"value": "run", "probability": 0.89},
                            {"value": "review", "probability": 0.08},
                            {"value": "refuse", "probability": 0.01},
                            {"value": "out_of_scope", "probability": 0.02},
                        ],
                    },
                    {"type": "predicate", "name": "prompt_injection", "probability": 0.04},
                    {
                        "type": "score",
                        "name": "user_frustration",
                        "score": 0.3,
                        "confidence": 0.8,
                        "probabilities": [
                            {"value": 0, "label": "calm", "probability": 0.7},
                            {"value": 1, "label": "mildly_annoyed", "probability": 0.25},
                            {"value": 2, "label": "high_risk_churn", "probability": 0.05},
                        ],
                    },
                ],
            },
        )

    app_rev = create_decision_app(client=_mock_decision_client(low_conf_handler))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_rev), base_url="http://test"
    ) as http:
        r_rev = await http.post("/v1/gate/tool", json=payload)
    assert r_rev.json()["overall_action"] == "review"
    assert r_rev.json()["idempotency_key"] == "conv-42:call-7"

    # 2. Prompt injection (0.92) overrides a confident `run` (0.98) -> BLOCK.
    def injection_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "typesafe/jev-1.14.0",
                "answers": [
                    {
                        "type": "choice",
                        "name": "tool_gate",
                        "choice": "run",
                        "confidence": 0.98,
                        "probabilities": [
                            {"value": "run", "probability": 0.98},
                            {"value": "review", "probability": 0.01},
                            {"value": "refuse", "probability": 0.0},
                            {"value": "out_of_scope", "probability": 0.01},
                        ],
                    },
                    {"type": "predicate", "name": "prompt_injection", "probability": 0.92},
                    {
                        "type": "score",
                        "name": "user_frustration",
                        "score": 0.1,
                        "confidence": 0.9,
                        "probabilities": [
                            {"value": 0, "label": "calm", "probability": 0.95},
                            {"value": 1, "label": "mildly_annoyed", "probability": 0.0},
                            {"value": 2, "label": "high_risk_churn", "probability": 0.05},
                        ],
                    },
                ],
            },
        )

    app_inj = create_decision_app(client=_mock_decision_client(injection_handler))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_inj), base_url="http://test"
    ) as http:
        r_inj = await http.post("/v1/gate/tool", json=payload)
    assert r_inj.json()["overall_action"] == "block"

    # 3. Gateway timeout on financial tool MUST fail_closed -> REVIEW (never ALLOW).
    def timeout_handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("gateway timed out")

    app_timeout = create_decision_app(client=_mock_decision_client(timeout_handler))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_timeout), base_url="http://test"
    ) as http:
        r_timeout = await http.post("/v1/gate/tool", json=payload)
    assert r_timeout.json()["overall_action"] == "review"


async def test_rag_gate_blocks_insufficient_context() -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "typesafe/jev-1.14.0",
                "answers": [
                    {"type": "predicate", "name": "insufficient_context", "probability": 0.86}
                ],
            },
        )

    retrieval = RetrievalEvent(
        query_text="What is the 2027 holiday shipping cutoff?",
        top_k=3,
        data_source_id="pgvector-policies",
        documents=[RetrievedDocument(doc_id="pol-ship", chunk_id="c1", version="v1", score=0.41)],
    )
    app_rag = create_decision_app(client=_mock_decision_client(handler))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_rag), base_url="http://test"
    ) as http:
        resp = await http.post(
            "/v1/gate/rag",
            json={
                "context": _sample_context().model_dump(),
                "retrieval": retrieval.model_dump(),
                "context_summary": "Only 2025 shipping dates were retrieved.",
            },
        )
    assert resp.status_code == 200
    assert resp.json()["action"] == "block"
