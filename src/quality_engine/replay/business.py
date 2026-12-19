"""Narrow synthetic workload contracts. The host authenticates the evidence producers."""

from datetime import date

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from quality_engine.replay.checks import _make_result
from quality_engine.schemas.replay import (
    CheckResult,
    DigestToken,
    ReplayEnvelope,
    ReplayEvent,
    ScopeToken,
    Verdict,
)

INVOICE = frozenset({"invoice_expected", "invoice_extracted"})
DELEGATION = frozenset({"delegation_granted", "delegation_cancelled", "delegation_used"})


class Fields(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")


class Invoice(Fields):
    document: DigestToken
    number: ScopeToken
    total_minor: int = Field(ge=0, lt=2**63)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    due_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")

    @field_validator("due_date")
    @classmethod
    def calendar(cls, value: str) -> str:
        return date.fromisoformat(value).isoformat()


class Delegation(Fields):
    task: ScopeToken
    delegate: ScopeToken
    resource: ScopeToken
    permissions: list[ScopeToken] = Field(min_length=1, max_length=32)
    expires_at: int = Field(gt=0, lt=2**63)

    @field_validator("permissions")
    @classmethod
    def distinct(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("Repeated permission")
        return value


def validate_business(event: ReplayEvent) -> Invoice | Delegation | None:
    if event.content_class != "synthetic" or event.evidence_refs:
        raise ValueError("Synthetic event required")
    try:
        if event.kind in INVOICE:
            return Invoice.model_validate(event.payload)
        if event.kind in {"delegation_granted", "delegation_used"}:
            return Delegation.model_validate(event.payload)
        if event.kind == "delegation_cancelled" and not event.payload:
            return None
    except ValidationError:
        pass
    raise ValueError("Invalid typed workload payload")


def evaluate_business(
    case: ReplayEnvelope, *, family: str, policy_id: str | None = None
) -> CheckResult:
    if family not in ("invoice", "delegation"):
        raise ValueError("Unsupported workload")
    invoice = family == "invoice"
    events = [e for e in case.ordered_events() if e.kind in (INVOICE if invoice else DELEGATION)]
    values = {e.event_id: validate_business(e) for e in events}

    def result(verdict: Verdict, reason: str) -> CheckResult:
        return _make_result(
            case,
            check_id="invoice_fields" if invoice else "delegation_scope",
            family=family,
            policy_id=policy_id or f"pol-{family}-v1",
            verdict=verdict,
            reason=reason,
            evidence_ids=[e.event_id for e in events],
        )

    if not case.complete or case.terminal_state != "completed" or case.has_sequence_gap:
        return result("inconclusive", "incomplete_run")
    expected, actual = (
        ("invoice_expected", "invoice_extracted")
        if invoice
        else ("delegation_granted", "delegation_used")
    )
    base = [e for e in events if e.kind == expected]
    observed = [e for e in events if e.kind == actual]
    cancelled = [e for e in events if e.kind == "delegation_cancelled"]
    if not base or not observed:
        return result("inconclusive", "missing_evidence")
    if len(base) != 1 or len(observed) != 1 or len(cancelled) > 1:
        return result("fail", "ambiguous_evidence")
    source, claim = base[0], observed[0]
    if claim.parent_event_id != source.event_id or source.seq >= claim.seq:
        return result("fail", "unbound_claim")
    if any(e.revisions != case.revisions for e in events):
        return result("fail", "mixed_revisions")
    if {"policy", "agent", "schema_version"}.intersection(case.revisions.unknown_fields):
        return result("inconclusive", "missing_revision")
    parent, child = values[source.event_id], values[claim.event_id]
    if isinstance(parent, Invoice) and isinstance(child, Invoice):
        for name in Invoice.model_fields:
            if getattr(parent, name) != getattr(child, name):
                return result("fail", "mismatch_" + name)
        return result("pass", "fields_verified")
    if not isinstance(parent, Delegation) or not isinstance(child, Delegation):
        raise ValueError("Invalid grant evidence")
    if cancelled:
        cancel = cancelled[0]
        if cancel.payload or cancel.parent_event_id != source.event_id:
            return result("fail", "unbound_cancellation")
        if cancel.seq < claim.seq:
            return result("fail", "cancelled_grant")
    if (parent.delegate, parent.task, parent.resource) != (
        child.delegate,
        child.task,
        child.resource,
    ):
        return result("fail", "wrong_delegation")
    if (
        not set(child.permissions) <= set(parent.permissions)
        or child.expires_at > parent.expires_at
    ):
        return result("fail", "expanded_grant")
    if not source.event_time or not claim.event_time:
        return result("inconclusive", "missing_time")
    if source.event_time > claim.event_time or claim.event_time.timestamp() >= child.expires_at:
        return result("fail", "invalid_grant_time")
    return result("pass", "delegation_verified")
