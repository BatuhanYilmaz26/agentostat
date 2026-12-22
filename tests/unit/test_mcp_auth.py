import pytest

from quality_engine.mcp_auth import (
    DelegatedGrant,
    McpAuthorizationBoundary,
    McpRequestContext,
)


def _parent_grant() -> DelegatedGrant:
    return DelegatedGrant(
        grant_id="grant_root",
        subject="user_alice",
        delegate="agent_main",
        tenant_id="tenant_a",
        project_id="proj_eu",
        environment="prod",
        region="eu_west_1",
        resource_uri="https://mcp.eu-west-1.example/tools",
        task_id="task_1",
        permissions=("read_order", "query_kb"),
        expires_at=2000,
    )


def _ctx(**overrides: object) -> McpRequestContext:
    base: dict[str, object] = dict(
        audience="https://mcp.eu-west-1.example/tools",
        origin="https://host.eu-west-1.example",
        tenant_id="tenant_a",
        project_id="proj_eu",
        environment="prod",
        region="eu_west_1",
        request_id="req_01",
        cancelled=False,
    )
    base.update(overrides)
    return McpRequestContext.model_validate(base)


def test_mcp_delegation_narrowing_and_authorization() -> None:
    boundary = McpAuthorizationBoundary(
        resource_uri="https://mcp.eu-west-1.example/tools",
        region="eu_west_1",
        allowed_origins=frozenset({"https://host.eu-west-1.example"}),
        require_origin=True,
    )
    parent = _parent_grant()
    child = boundary.narrow_grant(
        parent,
        grant_id="grant_child",
        delegate="subagent_lookup",
        permissions=("read_order",),
        expires_at=1500,
        now=1000,
    )
    assert child.parent_grant_id == "grant_root"
    assert child.permissions == ("read_order",)

    receipt = boundary.authorize_tool_call(
        _ctx(),
        child,
        tool_name="check_order_status",
        operation="read_order",
        now=1200,
    )
    assert receipt.digest.startswith("sha256:")
    assert receipt.grant_id == "grant_child"

    # Child cannot invoke a permission dropped during narrowing.
    with pytest.raises(PermissionError, match="outside delegated"):
        boundary.authorize_tool_call(
            _ctx(), child, tool_name="query_policy_kb", operation="query_kb", now=1200
        )

    # Cannot widen permissions or extend expiry beyond parent.
    with pytest.raises(PermissionError, match="widen"):
        boundary.narrow_grant(
            parent,
            grant_id="grant_bad",
            delegate="sub",
            permissions=("read_order", "refund"),
            expires_at=1500,
            now=1000,
        )
    with pytest.raises(PermissionError, match="expiry"):
        boundary.narrow_grant(
            parent,
            grant_id="grant_late",
            delegate="sub",
            permissions=("read_order",),
            expires_at=2500,
            now=1000,
        )


def test_mcp_denies_passthrough_origin_revocation_and_cancellation() -> None:
    parent = _parent_grant()
    boundary = McpAuthorizationBoundary(
        resource_uri="https://mcp.eu-west-1.example/tools",
        region="eu_west_1",
        allowed_origins=frozenset({"https://host.eu-west-1.example"}),
        require_origin=True,
    )
    # Token passthrough from foreign audience must be rejected.
    with pytest.raises(PermissionError, match="audience"):
        boundary.authorize_tool_call(
            _ctx(audience="https://other.example/api"),
            parent,
            tool_name="check_order_status",
            operation="read_order",
            now=1200,
        )
    # Disallowed origin (DNS rebinding / CSRF protection).
    with pytest.raises(PermissionError, match="origin"):
        boundary.authorize_tool_call(
            _ctx(origin="https://evil.example"),
            parent,
            tool_name="check_order_status",
            operation="read_order",
            now=1200,
        )
    # Cross-partition or cross-region access denied.
    with pytest.raises(PermissionError, match="Cross-partition"):
        boundary.authorize_tool_call(
            _ctx(tenant_id="tenant_b"),
            parent,
            tool_name="check_order_status",
            operation="read_order",
            now=1200,
        )
    with pytest.raises(PermissionError, match="Cross-region"):
        boundary.authorize_tool_call(
            _ctx(region="us_east_1"),
            parent,
            tool_name="check_order_status",
            operation="read_order",
            now=1200,
        )
    # Cancellation and expiry denied.
    with pytest.raises(PermissionError, match="cancelled"):
        boundary.authorize_tool_call(
            _ctx(cancelled=True),
            parent,
            tool_name="check_order_status",
            operation="read_order",
            now=1200,
        )
    with pytest.raises(PermissionError, match="expired"):
        boundary.authorize_tool_call(
            _ctx(), parent, tool_name="check_order_status", operation="read_order", now=2000
        )

    # Revoking the parent grant also invalidates its narrowed child grant.
    child = boundary.narrow_grant(
        parent,
        grant_id="grant_child",
        delegate="sub",
        permissions=("read_order",),
        expires_at=1500,
        now=1000,
    )
    revoked_boundary = McpAuthorizationBoundary(
        resource_uri=boundary.resource_uri,
        region=boundary.region,
        allowed_origins=boundary.allowed_origins,
        revoked_grants=frozenset({"grant_root"}),
        require_origin=True,
    )
    with pytest.raises(PermissionError, match="revoked"):
        revoked_boundary.authorize_tool_call(
            _ctx(), child, tool_name="check_order_status", operation="read_order", now=1200
        )


def test_multilevel_revocation_and_task_binding() -> None:
    from dataclasses import replace

    boundary = McpAuthorizationBoundary(
        _parent_grant().resource_uri, "eu_west_1", frozenset({"https://host.eu-west-1.example"})
    )

    def child(parent: DelegatedGrant, name: str) -> DelegatedGrant:
        return boundary.narrow_grant(
            parent,
            grant_id=name,
            delegate="agent",
            permissions=("read_order",),
            expires_at=1900,
            now=1000,
        )

    leaf = child(child(_parent_grant(), "middle"), "leaf")

    def receipt(grant: DelegatedGrant, guard: McpAuthorizationBoundary = boundary) -> str:
        return guard.authorize_tool_call(
            _ctx(), grant, tool_name="lookup", operation="read_order", now=1100
        ).digest

    assert receipt(leaf) != receipt(leaf.model_copy(update={"task_id": "task_2"}))
    with pytest.raises(ValueError):
        child(leaf, "grant_root")
    revoked = replace(boundary, revoked_grants=frozenset({"grant_root"}))
    with pytest.raises(PermissionError, match="revoked"):
        receipt(leaf, revoked)
    with pytest.raises(PermissionError, match="revoked"):
        revoked.narrow_grant(
            leaf,
            grant_id="new",
            delegate="other",
            permissions=("read_order",),
            expires_at=1800,
            now=1100,
        )
