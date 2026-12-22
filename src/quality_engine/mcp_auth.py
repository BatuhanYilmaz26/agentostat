"""Framework-independent authenticated MCP and delegation authorization boundary."""

from dataclasses import dataclass
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from quality_engine.replay.loader import canonical_digest
from quality_engine.schemas.replay import DigestToken, ScopeToken

ResourceURI = Annotated[str, Field(min_length=8, max_length=256, pattern=r"^https://[^\s#]+$")]
Origin = Annotated[
    str, Field(min_length=8, max_length=256, pattern=r"^https?://[a-zA-Z0-9.-]+(?::\d{1,5})?$")
]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class DelegatedGrant(_Strict):
    """Scoped, expiring capability grant bound to one partition, audience, and task."""

    grant_id: ScopeToken
    parent_grant_id: ScopeToken | None = None
    ancestors: tuple[ScopeToken, ...] = Field(default=(), max_length=16)
    subject: ScopeToken
    delegate: ScopeToken
    tenant_id: ScopeToken
    project_id: ScopeToken
    environment: ScopeToken
    region: ScopeToken
    resource_uri: ResourceURI
    task_id: ScopeToken
    permissions: tuple[ScopeToken, ...] = Field(min_length=1, max_length=32)
    expires_at: int = Field(gt=0, lt=2**63)

    @model_validator(mode="after")
    def check_lineage(self) -> "DelegatedGrant":
        if (
            self.parent_grant_id != (self.ancestors[-1] if self.ancestors else None)
            or len(set(self.ancestors)) != len(self.ancestors)
            or self.grant_id in self.ancestors
        ):
            raise ValueError("Invalid grant lineage")
        return self

    @field_validator("permissions")
    @classmethod
    def unique_permissions(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(value)) != len(value):
            raise ValueError("Duplicate permission in grant")
        return tuple(sorted(value))

    @property
    def partition(self) -> tuple[str, str, str]:
        return (self.tenant_id, self.project_id, self.environment)


class McpRequestContext(_Strict):
    """Transport metadata validated on every Streamable HTTP MCP invocation."""

    audience: ResourceURI
    origin: Origin | None = None
    tenant_id: ScopeToken
    project_id: ScopeToken
    environment: ScopeToken
    region: ScopeToken
    request_id: ScopeToken
    cancelled: bool = False


class AuthorizationReceipt(_Strict):
    """Digest-bound decision receipt produced when an MCP tool call is authorized."""

    grant_id: ScopeToken
    request_id: ScopeToken
    delegate: ScopeToken
    tool_name: ScopeToken
    operation: ScopeToken
    resource_uri: ResourceURI
    digest: DigestToken


@dataclass(frozen=True)
class McpAuthorizationBoundary:
    """Enforces resource-bound audiences, origin allowlists, revocation, and scope narrowing."""

    resource_uri: str
    region: str
    allowed_origins: frozenset[str] = frozenset()
    revoked_grants: frozenset[str] = frozenset()
    require_origin: bool = False

    def narrow_grant(
        self,
        parent: DelegatedGrant,
        *,
        grant_id: str,
        delegate: str,
        permissions: tuple[str, ...],
        expires_at: int,
        now: int,
    ) -> DelegatedGrant:
        """Issue a strictly narrowed child grant. Never widens scope, resource, or lifetime."""
        if type(now) is not int or now < 0 or type(expires_at) is not int:
            raise ValueError("Invalid clock or expiry")
        if self.revoked_grants.intersection((*parent.ancestors, parent.grant_id, grant_id)):
            raise PermissionError("Parent grant is revoked")
        if parent.expires_at <= now:
            raise PermissionError("Parent grant is expired")
        if parent.resource_uri != self.resource_uri or parent.region != self.region:
            raise PermissionError("Parent grant belongs to another resource or region")
        if grant_id == parent.grant_id:
            raise ValueError("Child grant must use a distinct grant_id")
        requested = set(permissions)
        if not requested or not requested <= set(parent.permissions):
            raise PermissionError("Child grant cannot widen parent permissions")
        if not now < expires_at <= parent.expires_at:
            raise PermissionError("Child grant cannot exceed parent expiry")
        return DelegatedGrant(
            grant_id=grant_id,
            parent_grant_id=parent.grant_id,
            ancestors=(*parent.ancestors, parent.grant_id),
            subject=parent.subject,
            delegate=delegate,
            tenant_id=parent.tenant_id,
            project_id=parent.project_id,
            environment=parent.environment,
            region=parent.region,
            resource_uri=parent.resource_uri,
            task_id=parent.task_id,
            permissions=tuple(sorted(requested)),
            expires_at=expires_at,
        )

    def authorize_tool_call(
        self,
        ctx: McpRequestContext,
        grant: DelegatedGrant,
        *,
        tool_name: str,
        operation: str,
        now: int,
    ) -> AuthorizationReceipt:
        """Authorize one MCP tool call before execution. Denies token passthrough & cancellation."""
        if type(now) is not int or now < 0:
            raise ValueError("Invalid clock")
        if ctx.cancelled:
            raise PermissionError("Request cancelled prior to execution")
        if self.require_origin or ctx.origin is not None:
            if ctx.origin is None or ctx.origin not in self.allowed_origins:
                raise PermissionError("Disallowed MCP request origin")
        # Forbid token passthrough: both transport audience and grant resource must match this MCP.
        if ctx.audience != self.resource_uri or grant.resource_uri != self.resource_uri:
            raise PermissionError("Token audience does not match target MCP resource")
        if ctx.region != self.region or grant.region != self.region:
            raise PermissionError("Cross-region MCP invocation denied")
        if (ctx.tenant_id, ctx.project_id, ctx.environment) != grant.partition:
            raise PermissionError("Cross-partition MCP invocation denied")
        if self.revoked_grants.intersection((*grant.ancestors, grant.grant_id)):
            raise PermissionError("Grant or parent grant has been revoked")
        if grant.expires_at <= now:
            raise PermissionError("Grant has expired")
        if operation not in grant.permissions:
            raise PermissionError(f"Operation '{operation}' is outside delegated permissions")
        digest = canonical_digest(
            {
                "grant_id": grant.grant_id,
                "subject": grant.subject,
                "task_id": grant.task_id,
                "expires_at": grant.expires_at,
                "ancestors": list(grant.ancestors),
                "permissions": list(grant.permissions),
                "parent_grant_id": grant.parent_grant_id,
                "request_id": ctx.request_id,
                "partition": list(grant.partition),
                "region": self.region,
                "resource_uri": self.resource_uri,
                "delegate": grant.delegate,
                "tool_name": tool_name,
                "operation": operation,
            }
        )
        return AuthorizationReceipt(
            grant_id=grant.grant_id,
            request_id=ctx.request_id,
            delegate=grant.delegate,
            tool_name=tool_name,
            operation=operation,
            resource_uri=self.resource_uri,
            digest=digest,
        )
