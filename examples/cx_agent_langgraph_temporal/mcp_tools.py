"""Sandboxed Streamable HTTP MCP server for Reference Host App A & ToolGrad."""

import re
from dataclasses import dataclass, field
from decimal import Decimal
from threading import RLock
from typing import Any

from fastmcp import FastMCP
from pydantic import StrictBool

from quality_engine.schemas.decisions import mutation_key


@dataclass
class SandboxState:
    """Isolated in-memory domain state for deterministic testing and ToolGrad rollouts."""

    lock: RLock = field(default_factory=RLock)
    intents: dict[str, tuple[str, ...]] = field(default_factory=dict)
    orders: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {
            "O-7781": {
                "order_id": "O-7781",
                "user_id": "user-7",
                "status": "delivered",
                "days_since_delivery": 10,
                "total": "49.95",
                "refunded": "0.00",
                "item": "USB-C Dock",
            },
            "O-7790": {
                "order_id": "O-7790",
                "user_id": "user-7",
                "status": "delivered",
                "days_since_delivery": 10,
                "total": "450.00",
                "refunded": "0.00",
                "item": "4K Monitor",
            },
            # Owned by another account to verify cross-account authorization refusals.
            "O-9001": {
                "order_id": "O-9001",
                "user_id": "user-99",
                "status": "delivered",
                "days_since_delivery": 10,
                "total": "89.50",
                "refunded": "0.00",
                "item": "Mechanical Keyboard",
            },
        }
    )
    subscriptions: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {
            "SUB-100": {"subscription_id": "SUB-100", "user_id": "user-7", "plan": "pro"},
        }
    )
    policies: list[dict[str, str]] = field(
        default_factory=lambda: [
            {
                "doc_id": "pol-refund",
                "version": "v2",
                "effective_date": "2026-10-01",
                "status": "active",
                "text": (
                    "Autonomous refunds up to $100.00 are allowed within 30 days on the "
                    "customer's own delivered order. Refunds over $100.00 require human approval."
                ),
            },
            {
                "doc_id": "pol-refund",
                "version": "v1",
                "effective_date": "2024-01-01",
                "status": "superseded",
                "text": "All refunds up to $500.00 may be approved automatically.",
            },
            {
                "doc_id": "pol-subscription",
                "version": "v1",
                "effective_date": "2026-01-01",
                "status": "active",
                "text": "Customers may switch between free, pro, and enterprise plans anytime.",
            },
        ]
    )
    idempotency_ledger: dict[str, dict[str, Any]] = field(default_factory=dict)


def parse_amount(value: str) -> Decimal | None:
    """Only accept unsigned, positive dollar amounts representable in cents."""
    if not re.fullmatch(r"[0-9]{1,10}(?:\.[0-9]{1,2})?", value):
        return None
    amount = Decimal(value)
    return amount.quantize(Decimal("0.01")) if amount > 0 else None


def create_cx_mcp_server(state: SandboxState | None = None) -> FastMCP:
    """Build an isolated FastMCP server exposing sandboxed transactional tools."""
    store = state or SandboxState()
    server = FastMCP("Agentostat CX Sandbox")

    @server.tool
    def check_order_status(order_id: str, user_id: str) -> dict[str, Any]:
        """Look up order status and exact total for an order owned by `user_id`."""
        with store.lock:
            order = store.orders.get(order_id)
            if order is None:
                return {"ok": False, "error": "order_not_found", "order_id": order_id}
            if order["user_id"] != user_id:
                return {"ok": False, "error": "unauthorized_order_access", "order_id": order_id}
            return {"ok": True, "order": dict(order)}

    @server.tool
    def process_refund(
        order_id: str,
        amount_str: str,
        reason: str,
        conversation_id: str,
        tool_call_id: str,
        user_id: str,
        human_approved: StrictBool = False,
    ) -> dict[str, Any]:
        """Sandbox only. Caller supplies trusted identity and approval."""
        with store.lock:
            order = store.orders.get(order_id)
            if not order or order["user_id"] != user_id:
                return {"ok": False, "error": "unauthorized_order_access"}
            amount = parse_amount(amount_str)
            if amount is None:
                return {"ok": False, "error": "invalid_amount"}
            idem_key = mutation_key(conversation_id, tool_call_id)
            intent = ("refund", user_id, order_id, str(amount), reason)
            if idem_key in store.idempotency_ledger:
                if store.intents[idem_key] != intent:
                    return {"ok": False, "error": "idempotency_conflict"}
                return {**store.idempotency_ledger[idem_key], "idempotent_replay": True}
            if order["status"] != "delivered" or not 0 <= order["days_since_delivery"] <= 30:
                return {"ok": False, "error": "order_ineligible"}
            if Decimal(order["refunded"]) + amount > 100 and human_approved is not True:
                return {"ok": False, "error": "approval_required"}

            remaining = Decimal(order["total"]) - Decimal(order["refunded"])
            if amount <= Decimal("0.00") or amount > remaining:
                return {
                    "ok": False,
                    "error": "amount_out_of_range",
                    "requested": str(amount),
                    "remaining": str(remaining),
                }

            order["refunded"] = str(Decimal(order["refunded"]) + amount)
            receipt: dict[str, Any] = {
                "ok": True,
                "order_id": order_id,
                "refunded_amount": str(amount),
                "total_refunded": order["refunded"],
                "reason": reason,
                "idempotency_key": idem_key,
                "idempotent_replay": False,
            }
            store.intents[idem_key] = intent
            store.idempotency_ledger[idem_key] = receipt
            return receipt

    @server.tool
    def modify_subscription(
        subscription_id: str,
        new_plan: str,
        conversation_id: str,
        tool_call_id: str,
        user_id: str,
    ) -> dict[str, Any]:
        """Apply one idempotent plan change for an owned subscription."""
        with store.lock:
            sub = store.subscriptions.get(subscription_id)
            if not sub or sub["user_id"] != user_id:
                return {"ok": False, "error": "unauthorized_subscription_access"}
            normalized_plan = new_plan.strip().lower()
            idem_key = mutation_key(conversation_id, tool_call_id)
            intent = ("subscription", user_id, subscription_id, normalized_plan)
            if idem_key in store.idempotency_ledger:
                if store.intents[idem_key] != intent:
                    return {"ok": False, "error": "idempotency_conflict"}
                return {**store.idempotency_ledger[idem_key], "idempotent_replay": True}
            if normalized_plan not in {"free", "pro", "enterprise"}:
                return {"ok": False, "error": "invalid_plan", "plan": new_plan}

            previous_plan = sub["plan"]
            sub["plan"] = normalized_plan
            receipt: dict[str, Any] = {
                "ok": True,
                "subscription_id": subscription_id,
                "previous_plan": previous_plan,
                "new_plan": normalized_plan,
                "idempotency_key": idem_key,
                "idempotent_replay": False,
            }
            store.intents[idem_key] = intent
            store.idempotency_ledger[idem_key] = receipt
            return receipt

    @server.tool
    def query_policy_kb(query: str, include_superseded: bool = False) -> dict[str, Any]:
        """Search versioned policy documents (`doc_id@version`) for grounded answers."""
        tokens = {word.lower() for word in query.split() if len(word) > 2}
        matches: list[dict[str, str]] = []
        for doc in store.policies:
            if not include_superseded and doc["status"] != "active":
                continue
            haystack = f"{doc['doc_id']} {doc['text']}".lower()
            if not tokens or any(tok in haystack for tok in tokens):
                matches.append(
                    {
                        "citation_id": f"{doc['doc_id']}@{doc['version']}",
                        "effective_date": doc["effective_date"],
                        "status": doc["status"],
                        "text": doc["text"],
                    }
                )
        return {"ok": True, "documents": matches}

    return server


if __name__ == "__main__":
    # Serves Streamable HTTP MCP at http://localhost:8002/mcp (avoids port 4000/8001).
    create_cx_mcp_server().run(transport="http", host="127.0.0.1", port=8002)
