"""Replay-safe workflow definition. Keep HTTP clients and model code in activities."""

from typing import Any, TypedDict

from temporalio import workflow

with workflow.unsafe.imports_passed_through():
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command
    from temporalio.langgraph import graph

CX_GRAPH_NAME = "cx-support-agent"
CX_TASK_QUEUE = "cx-agent-queue"


class CXAgentState(TypedDict, total=False):
    """Macro LangGraph state persisted cleanly across Temporal Event History."""

    context: dict[str, Any]
    user_message: str
    tool_call_id: str
    draft: dict[str, Any]
    gate_action: str
    idempotency_key: str
    human_approved: bool | None
    tool_result: dict[str, Any] | None
    final_response: str


@workflow.defn
class CXSupportWorkflow:
    """Durable Temporal Workflow wrapping Host App A with Signal-driven HITL approval."""

    def __init__(self) -> None:
        self._approval_decision: bool | None = None

        self._pending: dict[str, Any] | None = None

    @workflow.query
    def pending_approval(self) -> dict[str, Any] | None:
        return self._pending

    @workflow.signal
    def submit_approval(self, approved: bool) -> None:
        """Human reviewer Signal resuming a paused LangGraph `interrupt()`."""
        if self._pending is not None and self._approval_decision is None:
            self._approval_decision = approved is True

    @workflow.run
    async def run(self, initial_state: CXAgentState) -> CXAgentState:
        # InMemorySaver only: Temporal Event History provides durability (no Postgres checkpointer).
        compiled: Any = graph(CX_GRAPH_NAME).compile(checkpointer=InMemorySaver())
        config = {"configurable": {"thread_id": workflow.info().workflow_id}}
        result: dict[str, Any] = await compiled.ainvoke(initial_state, config=config)

        while result.get("__interrupt__"):
            self._pending = result["__interrupt__"][0].value
            self._approval_decision = None
            await workflow.wait_condition(lambda: self._approval_decision is not None)
            self._pending = None
            result = await compiled.ainvoke(Command(resume=self._approval_decision), config=config)
        return result  # type: ignore[return-value]
