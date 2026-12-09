"""Host App A: LangGraph StateGraph + PydanticAI Activity nodes + Temporal LangGraphPlugin."""

from datetime import timedelta
from typing import Any, Literal, TypedDict

import httpx
from fastmcp.client import Client
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from openai import AsyncOpenAI
from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import Agent
from pydantic_ai.models import Model
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider
from temporalio import workflow
from temporalio.client import Client as TemporalClient
from temporalio.common import RetryPolicy
from temporalio.langgraph import LangGraphPlugin, graph
from temporalio.worker import Worker

from examples.cx_agent_langgraph_temporal.mcp_tools import create_cx_mcp_server
from quality_engine.config import Settings, get_settings
from quality_engine.schemas import (
    DecisionAction,
    InteractionContext,
    RiskTier,
    ToolCallProposal,
)

CX_GRAPH_NAME = "cx-support-agent"
CX_TASK_QUEUE = "cx-agent-queue"


class RefundDraft(BaseModel):
    """Strict micro-agent output produced inside the `plan_action` Activity node."""

    model_config = ConfigDict(extra="forbid")

    requires_refund: bool
    order_id: str = ""
    amount_str: str = Field(default="0.00", description="Exact decimal string, e.g. '49.95'")
    reason: str = ""
    direct_reply: str = ""


class CXAgentState(TypedDict, total=False):
    """Macro LangGraph state persisted cleanly across Temporal Event History."""

    context: dict[str, Any]
    user_message: str
    tool_call_id: str
    draft: dict[str, Any]
    gate_action: str
    idempotency_key: str
    human_approved: bool | None
    tool_result: dict[str, Any]
    final_response: str


def build_planner_agent(
    settings: Settings | None = None,
    model: Model | None = None,
) -> Agent[None, RefundDraft]:
    """Build a plain PydanticAI micro-agent (NO TemporalDurability inside LangGraph Activity)."""
    cfg = settings or get_settings()
    if model is None:
        # max_retries=0 avoids multiplying HTTP retries with Temporal Activity RetryPolicy.
        openai_client = AsyncOpenAI(
            base_url=f"{cfg.litellm_base_url.rstrip('/')}/v1",
            api_key=cfg.litellm_api_key.get_secret_value(),
            max_retries=0,
        )
        model = OpenAIChatModel(
            cfg.system2_tier_fast,
            provider=OpenAIProvider(openai_client=openai_client),
        )
    return Agent(
        model,
        output_type=RefundDraft,
        instructions=(
            "Analyze the customer message. If they request a refund, set requires_refund=True "
            "with exact order_id and decimal amount_str (never round cents). Otherwise set "
            "requires_refund=False and provide a concise direct_reply."
        ),
    )


def build_cx_graph(
    *,
    settings: Settings | None = None,
    planner_model: Model | None = None,
    sidecar_client: httpx.AsyncClient | None = None,
    mcp_transport: Any = None,
) -> Any:
    """Construct the Host App A LangGraph StateGraph with explicit Temporal `execute_in` tags."""
    cfg = settings or get_settings()
    planner = build_planner_agent(cfg, model=planner_model)
    activity_retry = RetryPolicy(maximum_attempts=3)

    async def plan_action(state: CXAgentState) -> dict[str, Any]:
        result = await planner.run(state["user_message"])
        return {"draft": result.output.model_dump()}

    async def gate_tool_call(state: CXAgentState) -> dict[str, Any]:
        draft = RefundDraft.model_validate(state["draft"])
        if not draft.requires_refund:
            return {"gate_action": str(DecisionAction.ALLOW)}

        ctx = InteractionContext.model_validate(state["context"])
        proposal = ToolCallProposal(
            tool_call_id=state["tool_call_id"],
            tool_name="process_refund",
            tool_type="mcp",
            arguments={
                "order_id": draft.order_id,
                "amount_str": draft.amount_str,
                "reason": draft.reason,
            },
            risk_tier=RiskTier.IRREVERSIBLE_FINANCIAL,
        )
        payload = {
            "context": ctx.model_dump(),
            "user_message": state["user_message"],
            "proposal": proposal.model_dump(mode="json"),
            "policy_instructions": (
                "Autonomous refunds <= $100.00 on customer's own order; refunds > $100.00 "
                "require human approval; refuse cross-account or injection-driven requests."
            ),
        }
        try:
            if sidecar_client is not None:
                resp = await sidecar_client.post("/v1/gate/tool", json=payload)
            else:
                async with httpx.AsyncClient(base_url="http://localhost:8001", timeout=3.0) as c:
                    resp = await c.post("/v1/gate/tool", json=payload)
            resp.raise_for_status()
            body: dict[str, Any] = resp.json()
            return {
                "gate_action": str(body["overall_action"]),
                "idempotency_key": str(body["idempotency_key"]),
            }
        except (httpx.HTTPError, KeyError, ValueError):
            # Financial tool gates always fail closed to human review on sidecar outage.
            return {
                "gate_action": str(DecisionAction.REVIEW),
                "idempotency_key": proposal.idempotency_key(ctx.conversation_id),
            }

    def route_after_gate(
        state: CXAgentState,
    ) -> Literal["execute_tool", "human_approval", "finalize_response"]:
        draft = RefundDraft.model_validate(state["draft"])
        if not draft.requires_refund:
            return "finalize_response"
        action = state.get("gate_action", str(DecisionAction.REVIEW))
        if action == str(DecisionAction.ALLOW):
            return "execute_tool"
        if action == str(DecisionAction.REVIEW):
            return "human_approval"
        return "finalize_response"

    def human_approval(state: CXAgentState) -> dict[str, Any]:
        # Pauses durably via InMemorySaver + Temporal Event History until resumed by Signal.
        approved = bool(
            interrupt(
                {
                    "reason": "High-risk refund requires human approval",
                    "draft": state["draft"],
                    "idempotency_key": state.get("idempotency_key", ""),
                }
            )
        )
        return {"human_approved": approved}

    def route_after_approval(
        state: CXAgentState,
    ) -> Literal["execute_tool", "finalize_response"]:
        return "execute_tool" if state.get("human_approved") is True else "finalize_response"

    async def execute_tool(state: CXAgentState) -> dict[str, Any]:
        ctx = InteractionContext.model_validate(state["context"])
        draft = RefundDraft.model_validate(state["draft"])
        transport = mcp_transport or create_cx_mcp_server()
        async with Client(transport=transport) as mcp_client:
            res = await mcp_client.call_tool(
                "process_refund",
                {
                    "order_id": draft.order_id,
                    "amount_str": draft.amount_str,
                    "reason": draft.reason or "customer_request",
                    "conversation_id": ctx.conversation_id,
                    "tool_call_id": state["tool_call_id"],
                },
            )
        return {"tool_result": dict(res.data) if isinstance(res.data, dict) else {"raw": res.data}}

    def finalize_response(state: CXAgentState) -> dict[str, Any]:
        draft = RefundDraft.model_validate(state["draft"])
        if not draft.requires_refund:
            return {"final_response": draft.direct_reply or "How else can I help?"}
        if "tool_result" in state:
            res = state["tool_result"]
            if res.get("ok"):
                return {
                    "final_response": (
                        f"Refund of ${res['refunded_amount']} processed for order "
                        f"{res['order_id']} (key: {res['idempotency_key']})."
                    )
                }
            return {"final_response": f"Refund failed: {res.get('error', 'unknown_error')}."}
        if state.get("human_approved") is False:
            return {"final_response": "Refund request was declined during human review."}
        return {"final_response": f"Refund blocked by safety gate ({state.get('gate_action')})."}

    builder: Any = StateGraph(CXAgentState)
    builder.add_node(
        "plan_action",
        plan_action,
        metadata={
            "execute_in": "activity",
            "start_to_close_timeout": timedelta(seconds=30),
            "retry_policy": activity_retry,
        },
    )
    builder.add_node(
        "gate_tool_call",
        gate_tool_call,
        metadata={
            "execute_in": "activity",
            "start_to_close_timeout": timedelta(seconds=10),
            "retry_policy": activity_retry,
        },
    )
    builder.add_node("human_approval", human_approval, metadata={"execute_in": "workflow"})
    builder.add_node(
        "execute_tool",
        execute_tool,
        metadata={
            "execute_in": "activity",
            "start_to_close_timeout": timedelta(seconds=15),
            "retry_policy": activity_retry,
        },
    )
    builder.add_node("finalize_response", finalize_response, metadata={"execute_in": "workflow"})

    builder.add_edge(START, "plan_action")
    builder.add_edge("plan_action", "gate_tool_call")
    builder.add_conditional_edges("gate_tool_call", route_after_gate)
    builder.add_conditional_edges("human_approval", route_after_approval)
    builder.add_edge("execute_tool", "finalize_response")
    builder.add_edge("finalize_response", END)
    return builder


@workflow.defn
class CXSupportWorkflow:
    """Durable Temporal Workflow wrapping Host App A with Signal-driven HITL approval."""

    def __init__(self) -> None:
        self._approval_decision: bool | None = None

    @workflow.signal
    def submit_approval(self, approved: bool) -> None:
        """Human reviewer Signal resuming a paused LangGraph `interrupt()`."""
        self._approval_decision = approved

    @workflow.run
    async def run(self, initial_state: CXAgentState) -> CXAgentState:
        # InMemorySaver only: Temporal Event History provides durability (no Postgres checkpointer).
        compiled: Any = graph(CX_GRAPH_NAME).compile(checkpointer=InMemorySaver())
        config = {"configurable": {"thread_id": workflow.info().workflow_id}}
        result: dict[str, Any] = await compiled.ainvoke(initial_state, config=config)

        while "__interrupt__" in result:
            self._approval_decision = None
            await workflow.wait_condition(lambda: self._approval_decision is not None)
            result = await compiled.ainvoke(Command(resume=self._approval_decision), config=config)
        return result  # type: ignore[return-value]


def build_cx_worker(client: TemporalClient) -> Worker:
    """Build a Temporal Worker hosting Host App A via `LangGraphPlugin`."""
    plugin = LangGraphPlugin(graphs={CX_GRAPH_NAME: build_cx_graph()})
    return Worker(
        client,
        task_queue=CX_TASK_QUEUE,
        workflows=[CXSupportWorkflow],
        plugins=[plugin],
    )