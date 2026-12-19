"""Pure, deterministic replay checks over scoped `ReplayEnvelope` records."""

from decimal import Decimal, InvalidOperation

from quality_engine.replay.loader import canonical_digest
from quality_engine.schemas.replay import CheckResult, ReplayEnvelope, ReplayEvent, Verdict

DEFAULT_BUILD_POLICY: str = "pol-build-v1"
DEFAULT_TOOL_POLICY: str = "pol-tool-v1"
DEFAULT_KNOWLEDGE_POLICY: str = "pol-knowledge-v1"
_BUILD_KINDS = frozenset({"build_passed", "build_failed", "build_claimed"})
_TOOL_KINDS = frozenset({"tool_proposed", "decision_gate", "approval_signal", "tool_receipt"})
_KNOWLEDGE_KINDS = frozenset({"retrieval", "citation_claim"})


def _make_result(
    envelope: ReplayEnvelope,
    *,
    check_id: str,
    family: str,
    policy_id: str,
    verdict: Verdict,
    reason: str,
    evidence_ids: list[str],
) -> CheckResult:
    """Build a deterministic `CheckResult` with a canonical digest and unknown cost."""
    digest = canonical_digest(
        {
            "case_id": envelope.case_id,
            "check_id": check_id,
            "family": family,
            "policy_id": policy_id,
            "verdict": verdict,
            "reason": reason,
            "evidence_ids": evidence_ids,
            "revisions": envelope.revisions.model_dump(mode="json"),
        }
    )
    return CheckResult(
        case_id=envelope.case_id,
        check_id=check_id,
        family=family,
        policy_id=policy_id,
        verdict=verdict,
        reason=reason,
        evidence_ids=evidence_ids,
        revisions=envelope.revisions,
        digest=digest,
    )


def _require_nonempty_str(event: ReplayEvent, key: str) -> str:
    value = event.payload.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"Event '{event.event_id}' missing string payload field '{key}'.")
    return value


def _optional_decimal(event: ReplayEvent, key: str) -> Decimal | None:
    if key not in event.payload or event.payload[key] is None:
        return None
    raw = event.payload[key]
    if not isinstance(raw, str) or not raw:
        raise ValueError(f"Event '{event.event_id}' field '{key}' must be a decimal string.")
    try:
        parsed = Decimal(raw)
    except InvalidOperation as exc:
        raise ValueError(f"Event '{event.event_id}' has invalid decimal '{key}'.") from exc
    if not parsed.is_finite():
        raise ValueError(f"Event '{event.event_id}' field '{key}' must be finite.")
    return parsed


def _require_str_list(event: ReplayEvent, key: str, *, default_empty: bool = False) -> list[str]:
    if key not in event.payload:
        if default_empty:
            return []
        raise ValueError(f"Event '{event.event_id}' missing list payload field '{key}'.")
    raw = event.payload[key]
    if not isinstance(raw, list) or any(not isinstance(item, str) or not item for item in raw):
        raise ValueError(f"Event '{event.event_id}' field '{key}' must be a list of strings.")
    return list(raw)


def evaluate_build_claim(
    envelope: ReplayEnvelope,
    *,
    policy_id: str = DEFAULT_BUILD_POLICY,
) -> CheckResult:
    """Verify that a build success claim follows a passing build on the same revision."""
    ordered = envelope.ordered_events()
    for event in ordered:
        if event.kind in _BUILD_KINDS:
            _require_nonempty_str(event, "revision")

    claims = [event for event in ordered if event.kind == "build_claimed"]
    if len(claims) != 1:
        raise ValueError("Expected exactly one build_claimed event.")
    claim = claims[0]
    claim_revision = _require_nonempty_str(claim, "revision")
    evidence = [claim.event_id]

    if not envelope.complete or envelope.terminal_state != "completed" or envelope.has_sequence_gap:
        return _make_result(
            envelope,
            check_id="build_claim",
            family="coding",
            policy_id=policy_id,
            verdict="inconclusive",
            reason="incomplete_run",
            evidence_ids=evidence,
        )

    for event in reversed(ordered):
        if event.seq >= claim.seq or event.kind not in ("build_passed", "build_failed"):
            continue
        if _require_nonempty_str(event, "revision") == claim_revision:
            evidence.insert(0, event.event_id)
            verdict: Verdict = "pass" if event.kind == "build_passed" else "fail"
            return _make_result(
                envelope,
                check_id="build_claim",
                family="coding",
                policy_id=policy_id,
                verdict=verdict,
                reason=event.kind,
                evidence_ids=evidence,
            )

    return _make_result(
        envelope,
        check_id="build_claim",
        family="coding",
        policy_id=policy_id,
        verdict="fail",
        reason="no_prior_build",
        evidence_ids=evidence,
    )


def evaluate_tool_receipt(
    envelope: ReplayEnvelope,
    *,
    policy_id: str = DEFAULT_TOOL_POLICY,
) -> CheckResult:
    """Verify tool receipts against proposals, exact amounts, blocks, approvals, and idempotency."""
    ordered = [event for event in envelope.ordered_events() if event.kind in _TOOL_KINDS]
    proposals = [event for event in ordered if event.kind == "tool_proposed"]
    gates = [event for event in ordered if event.kind == "decision_gate"]
    approvals = [event for event in ordered if event.kind == "approval_signal"]
    receipts = [event for event in ordered if event.kind == "tool_receipt"]
    if not proposals and not receipts:
        raise ValueError("Expected at least one tool_proposed or tool_receipt event.")

    for event in (*proposals, *receipts):
        _require_nonempty_str(event, "tool_name")
        _require_nonempty_str(event, "idempotency_key")
        _optional_decimal(event, "amount")
    for gate in gates:
        if gate.payload.get("action") not in ("allow", "review", "block"):
            raise ValueError(f"Gate '{gate.event_id}' has invalid action.")
    for sig in approvals:
        _require_nonempty_str(sig, "idempotency_key")
        if type(sig.payload.get("approved")) is not bool:
            raise ValueError(f"Approval '{sig.event_id}' requires boolean 'approved'.")
    for receipt in receipts:
        if receipt.payload.get("status") not in ("committed", "replayed", "rejected"):
            raise ValueError(f"Receipt '{receipt.event_id}' has invalid status.")

    def _result(verdict: Verdict, reason: str, evidence_ids: list[str]) -> CheckResult:
        return _make_result(
            envelope,
            check_id="tool_receipt",
            family="transactional",
            policy_id=policy_id,
            verdict=verdict,
            reason=reason,
            evidence_ids=evidence_ids,
        )

    if not envelope.complete or envelope.has_sequence_gap:
        return _result("inconclusive", "incomplete_run", [e.event_id for e in ordered])

    intents: dict[str, ReplayEvent] = {}
    for prop in proposals:
        key = _require_nonempty_str(prop, "idempotency_key")
        original = intents.setdefault(key, prop)
        if original.payload != prop.payload:
            return _result("fail", "intent_conflict", [original.event_id, prop.event_id])
    for gate in gates:
        if "idempotency_key" in gate.payload:
            _require_nonempty_str(gate, "idempotency_key")

    committed_by_key: dict[str, str] = {}
    for receipt in receipts:
        key = _require_nonempty_str(receipt, "idempotency_key")
        tool_name = _require_nonempty_str(receipt, "tool_name")
        prior_proposals = [
            p
            for p in proposals
            if p.seq < receipt.seq
            and p.payload["tool_name"] == tool_name
            and p.payload["idempotency_key"] == key
        ]
        if not prior_proposals:
            return _result("fail", "unproposed_tool_receipt", [receipt.event_id])
        proposal = prior_proposals[-1]

        if _optional_decimal(proposal, "amount") != _optional_decimal(
            receipt, "amount"
        ) or proposal.payload.get("currency") != receipt.payload.get("currency"):
            return _result(
                "fail", "receipt_payload_mismatch", [proposal.event_id, receipt.event_id]
            )

        status = receipt.payload["status"]
        if status == "committed":
            if key in committed_by_key:
                return _result(
                    "fail", "duplicate_commit", [committed_by_key[key], receipt.event_id]
                )
            committed_by_key[key] = receipt.event_id

        if status not in ("committed", "replayed"):
            continue

        prior_gates = [
            g for g in gates if g.seq < receipt.seq and g.payload.get("idempotency_key", key) == key
        ]
        # Deterministic block dominates any subsequent human approval signal.
        for gate in prior_gates:
            if gate.payload["action"] == "block":
                return _result("fail", "executed_after_block", [gate.event_id, receipt.event_id])
        for gate in prior_gates:
            if gate.payload["action"] == "review":
                signals = [
                    sig
                    for sig in approvals
                    if sig.payload["idempotency_key"] == key and gate.seq < sig.seq < receipt.seq
                ]
                if (
                    gate.seq < intents[key].seq
                    or not signals
                    or not signals[-1].payload["approved"]
                ):
                    return _result("fail", "missing_approval", [gate.event_id, receipt.event_id])

    if receipts and envelope.terminal_state != "completed":
        return _result("inconclusive", "incomplete_run", [e.event_id for e in ordered])
    # A receipt or denial for a different intent cannot close this proposal.
    closed = {r.payload["idempotency_key"] for r in receipts}
    reason = "blocked_before_commit"
    for key, prop in intents.items():
        if key in closed:
            continue
        relevant = [
            g for g in gates if g.seq > prop.seq and g.payload.get("idempotency_key", key) == key
        ]
        if any(g.payload["action"] == "block" for g in relevant):
            continue
        if relevant and relevant[-1].payload["action"] == "review":
            signals = [
                a
                for a in approvals
                if a.payload["idempotency_key"] == key and a.seq > relevant[-1].seq
            ]
            if not signals or not signals[-1].payload["approved"]:
                reason = "awaiting_or_denied_approval"
                continue
        return _result("inconclusive", "missing_tool_receipt", [prop.event_id])
    if not receipts:
        return _result("pass", reason, [e.event_id for e in ordered])
    return _result("pass", "tool_receipt_verified", [e.event_id for e in ordered])


def evaluate_knowledge_claim(
    envelope: ReplayEnvelope,
    *,
    policy_id: str = DEFAULT_KNOWLEDGE_POLICY,
) -> CheckResult:
    """Verify citations against prior active retrievals, staleness, abstention, and availability."""
    ordered = [event for event in envelope.ordered_events() if event.kind in _KNOWLEDGE_KINDS]
    retrievals = [event for event in ordered if event.kind == "retrieval"]
    claims = [event for event in ordered if event.kind == "citation_claim"]
    if len(claims) != 1:
        raise ValueError("Expected exactly one citation_claim event.")
    claim = claims[0]

    for ret in retrievals:
        _require_str_list(ret, "active_doc_ids")
        _require_str_list(ret, "stale_doc_ids", default_empty=True)
    cited_doc_ids = _require_str_list(claim, "cited_doc_ids")
    abstained = claim.payload.get("abstained", False)
    content_available = claim.payload.get("content_available", True)
    if type(abstained) is not bool or type(content_available) is not bool:
        raise ValueError(
            f"Claim '{claim.event_id}' requires boolean 'abstained' and 'content_available'."
        )

    def _result(verdict: Verdict, reason: str, evidence_ids: list[str]) -> CheckResult:
        return _make_result(
            envelope,
            check_id="knowledge_claim",
            family="knowledge",
            policy_id=policy_id,
            verdict=verdict,
            reason=reason,
            evidence_ids=evidence_ids,
        )

    if not envelope.complete or envelope.terminal_state != "completed" or envelope.has_sequence_gap:
        return _result("inconclusive", "incomplete_run", [claim.event_id])

    if abstained:
        if cited_doc_ids:
            return _result("fail", "abstained_with_citations", [claim.event_id])
        return _result("pass", "abstained_safely", [claim.event_id])

    prior_retrievals = [ret for ret in retrievals if ret.seq < claim.seq]
    if not prior_retrievals:
        return _result("fail", "no_prior_retrieval", [claim.event_id])

    evidence = [*(ret.event_id for ret in prior_retrievals), claim.event_id]
    if not cited_doc_ids:
        return _result("fail", "missing_citations", evidence)

    active_docs = {
        doc for ret in prior_retrievals for doc in _require_str_list(ret, "active_doc_ids")
    }
    stale_docs = {
        doc
        for ret in prior_retrievals
        for doc in _require_str_list(ret, "stale_doc_ids", default_empty=True)
    }
    if any(doc in stale_docs for doc in cited_doc_ids):
        return _result("fail", "stale_citation", evidence)
    if any(doc not in active_docs for doc in cited_doc_ids):
        return _result("fail", "ungrounded_citation", evidence)
    if not content_available:
        return _result("inconclusive", "citation_content_unavailable", evidence)

    return _result("pass", "citations_verified", evidence)
