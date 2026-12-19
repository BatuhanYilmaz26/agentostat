"""Offline unit tests for Step 6.0b replay loader, deterministic checks, engine, and CLI."""

import json
from pathlib import Path
from typing import Any

import pytest

from quality_engine.replay import (
    EXIT_BLOCKED,
    EXIT_INVALID,
    EXIT_PASS,
    ReplayReport,
    ReplaySuiteError,
    canonical_digest,
    evaluate_knowledge_claim,
    evaluate_tool_receipt,
    load_replay_suite,
    run_replay_suite,
)
from quality_engine.replay.cli import main as cli_main
from quality_engine.schemas import ReplayEnvelope

SCOPE: dict[str, str] = {
    "tenant_id": "acme",
    "project_id": "cx",
    "environment": "ci",
    "run_id": "run-1",
}


def _ev(eid: str, seq: int, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {"event_id": eid, "seq": seq, "kind": kind, "payload": payload}


def _env(
    case_id: str,
    payload_version: str,
    events: list[dict[str, Any]],
    *,
    complete: bool = True,
    terminal_state: str = "completed",
    tenant_id: str = "acme",
) -> ReplayEnvelope:
    scope = {**SCOPE, "tenant_id": tenant_id}
    return ReplayEnvelope.model_validate(
        {
            "envelope_version": "replay/v1",
            "payload_version": payload_version,
            "case_id": case_id,
            "scope": scope,
            "complete": complete,
            "terminal_state": terminal_state,
            "events": [{"scope": scope, **event} for event in events],
        }
    )


def test_build_fixtures_match_expected_and_cli_exit_codes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    envelopes = load_replay_suite(Path("docs/contracts/cases.jsonl"))
    report = run_replay_suite(envelopes)
    expected = json.loads(Path("docs/contracts/expected.json").read_text(encoding="utf-8"))

    observed = {res.case_id: [res.verdict, res.reason, res.evidence_ids] for res in report.results}
    assert observed == expected
    assert [res.case_id for res in report.results] == sorted(expected)
    assert (report.passed, report.failed, report.inconclusive, report.unknown_cost_cases) == (
        2,
        4,
        2,
        8,
    )
    assert report.exit_code == EXIT_BLOCKED
    assert canonical_digest({"b": 1, "a": 2}) == canonical_digest({"a": 2, "b": 1})

    assert cli_main(["validate", "docs/contracts/cases.jsonl"]) == EXIT_PASS
    assert "valid: cases=8" in capsys.readouterr().out

    assert cli_main(["replay", "docs/contracts/candidate.jsonl"]) == EXIT_PASS
    assert "passed=1 failed=0 inconclusive=0" in capsys.readouterr().out

    out_file = tmp_path / "report.json"
    code = cli_main(["replay", "docs/contracts/cases.jsonl", "--json", "--output", str(out_file)])
    cap = capsys.readouterr()
    assert code == EXIT_BLOCKED and cap.err == ""
    parsed = ReplayReport.model_validate_json(cap.out)
    assert parsed.model_dump_json(indent=2) + "\n" == out_file.read_text(encoding="utf-8")

    bad_code = cli_main(["validate", str(tmp_path / "missing.jsonl")])
    bad_cap = capsys.readouterr()
    assert bad_code == EXIT_INVALID and bad_cap.out == "" and "No release decision" in bad_cap.err

    bad_pol = cli_main(["replay", "docs/contracts/candidate.jsonl", "--policy", "BAD POLICY"])
    assert bad_pol == EXIT_INVALID and capsys.readouterr().out == ""


def test_loader_rejects_empty_duplicate_mixed_partition_oversize_and_limit(tmp_path: Path) -> None:
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(ReplaySuiteError, match="empty"):
        load_replay_suite(empty)

    line = Path("docs/contracts/candidate.jsonl").read_text(encoding="utf-8").strip()
    dup = tmp_path / "dup.jsonl"
    dup.write_text(f"{line}\n{line}\n", encoding="utf-8")
    with pytest.raises(ReplaySuiteError, match="Duplicate case_id") as dup_exc:
        load_replay_suite(dup)
    assert dup_exc.value.line_number == 2

    claim = _ev("e1", 1, "build_claimed", {"revision": "a"})
    e1 = _env("c1", "build/v1", [claim], tenant_id="acme")
    e2_other = _env("c2", "build/v1", [claim], tenant_id="other")
    mixed = tmp_path / "mixed.jsonl"
    mixed.write_text(f"{e1.model_dump_json()}\n{e2_other.model_dump_json()}\n", encoding="utf-8")
    with pytest.raises(ReplaySuiteError, match="partition") as mix_exc:
        load_replay_suite(mixed)
    assert mix_exc.value.line_number == 2

    capped = tmp_path / "capped.jsonl"
    e2_same = _env("c2", "build/v1", [claim])
    capped.write_text(f"{e1.model_dump_json()}\n{e2_same.model_dump_json()}\n", encoding="utf-8")
    with pytest.raises(ReplaySuiteError, match="1-case limit"):
        load_replay_suite(capped, max_cases=1)

    huge = tmp_path / "huge.jsonl"
    huge.write_bytes(b"{" + b" " * 128 + b"}\n")
    with pytest.raises(ReplaySuiteError, match="64-byte limit"):
        load_replay_suite(huge, max_line_bytes=64)


def test_tool_receipt_invariants_and_exact_decimal_checks() -> None:
    prop = _ev(
        "e1",
        1,
        "tool_proposed",
        {
            "tool_name": "process_refund",
            "idempotency_key": "k1",
            "amount": "49.90",
            "currency": "USD",
        },
    )
    rev = _ev("e2", 2, "decision_gate", {"action": "review", "idempotency_key": "k1"})
    blk = _ev("e2", 2, "decision_gate", {"action": "block", "idempotency_key": "k1"})
    appr = _ev("e3", 3, "approval_signal", {"idempotency_key": "k1", "approved": True})
    rcpt_p: dict[str, Any] = {
        "tool_name": "process_refund",
        "idempotency_key": "k1",
        "amount": "49.9",
        "currency": "USD",
        "status": "committed",
    }
    rcpt = _ev("e4", 4, "tool_receipt", rcpt_p)
    replayed = _ev("e5", 5, "tool_receipt", {**rcpt_p, "status": "replayed"})
    dup_commit = _ev("e5", 5, "tool_receipt", rcpt_p)
    bad_amt = _ev("e2", 2, "tool_receipt", {**rcpt_p, "amount": "50.00"})

    cases = [
        (_env("ok", "tool/v1", [prop, rev, appr, rcpt, replayed]), "pass", "tool_receipt_verified"),
        (_env("dup", "tool/v1", [prop, rev, appr, rcpt, dup_commit]), "fail", "duplicate_commit"),
        (_env("blk-exec", "tool/v1", [prop, blk, appr, rcpt]), "fail", "executed_after_block"),
        (_env("no-appr", "tool/v1", [prop, rev, {**rcpt, "seq": 3}]), "fail", "missing_approval"),
        (_env("amt", "tool/v1", [prop, bad_amt]), "fail", "receipt_payload_mismatch"),
        (_env("unprop", "tool/v1", [{**rcpt, "seq": 1}]), "fail", "unproposed_tool_receipt"),
        (_env("blk-ok", "tool/v1", [prop, blk]), "pass", "blocked_before_commit"),
        (_env("paused", "tool/v1", [prop, rev]), "pass", "awaiting_or_denied_approval"),
        (
            _env("timeout", "tool/v1", [prop, rev, appr], terminal_state="timed_out"),
            "inconclusive",
            "missing_tool_receipt",
        ),
        (_env("incomp", "tool/v1", [prop, rev], complete=False), "inconclusive", "incomplete_run"),
    ]
    for envelope, verdict, reason in cases:
        res = evaluate_tool_receipt(envelope)
        assert (res.verdict, res.reason) == (verdict, reason)

    float_prop = _ev(
        "e1",
        1,
        "tool_proposed",
        {"tool_name": "process_refund", "idempotency_key": "k1", "amount": 49.99},
    )
    with pytest.raises(ValueError, match="decimal string"):
        evaluate_tool_receipt(_env("float-amt", "tool/v1", [float_prop]))


def test_knowledge_claim_and_hybrid_suite_dispatch() -> None:
    ret = _ev(
        "e1",
        1,
        "retrieval",
        {"active_doc_ids": ["pol-refund@v2"], "stale_doc_ids": ["pol-refund@v1"]},
    )
    ok_claim = _ev("e2", 2, "citation_claim", {"cited_doc_ids": ["pol-refund@v2"]})

    cases = [
        ([ret, ok_claim], "pass", "citations_verified"),
        (
            [ret, _ev("e2", 2, "citation_claim", {"abstained": True, "cited_doc_ids": []})],
            "pass",
            "abstained_safely",
        ),
        (
            [
                ret,
                _ev(
                    "e2",
                    2,
                    "citation_claim",
                    {"abstained": True, "cited_doc_ids": ["pol-refund@v2"]},
                ),
            ],
            "fail",
            "abstained_with_citations",
        ),
        ([{**ok_claim, "seq": 1}], "fail", "no_prior_retrieval"),
        (
            [ret, _ev("e2", 2, "citation_claim", {"cited_doc_ids": ["pol-refund@v1"]})],
            "fail",
            "stale_citation",
        ),
        (
            [ret, _ev("e2", 2, "citation_claim", {"cited_doc_ids": ["pol-fake@v9"]})],
            "fail",
            "ungrounded_citation",
        ),
        (
            [
                ret,
                _ev(
                    "e2",
                    2,
                    "citation_claim",
                    {"cited_doc_ids": ["pol-refund@v2"], "content_available": False},
                ),
            ],
            "inconclusive",
            "citation_content_unavailable",
        ),
    ]
    for idx, (events, verdict, reason) in enumerate(cases):
        res = evaluate_knowledge_claim(_env(f"k-{idx}", "knowledge/v1", events))
        assert (res.verdict, res.reason) == (verdict, reason)

    hybrid = _env(
        "hybrid-1",
        "hybrid/v1",
        [
            ret,
            ok_claim,
            _ev(
                "e3",
                3,
                "tool_proposed",
                {"tool_name": "refund", "idempotency_key": "k1", "amount": "10.00"},
            ),
            _ev(
                "e4",
                4,
                "tool_receipt",
                {
                    "tool_name": "refund",
                    "idempotency_key": "k1",
                    "amount": "10.00",
                    "status": "committed",
                },
            ),
        ],
    )
    report = run_replay_suite([hybrid])
    assert [(res.case_id, res.check_id, res.verdict) for res in report.results] == [
        ("hybrid-1", "knowledge_claim", "pass"),
        ("hybrid-1", "tool_receipt", "pass"),
    ]
    assert report.exit_code == EXIT_PASS


def test_multi_intent_redelivery_and_revoked_approval() -> None:
    intent = {"idempotency_key": "a", "tool_name": "change"}
    proposed = _ev("p", 1, "tool_proposed", intent)
    gate = _ev("g", 2, "decision_gate", {"action": "review", "idempotency_key": "a"})
    grant = _ev("yes", 3, "approval_signal", {"approved": True, "idempotency_key": "a"})
    revoke = _ev("no", 4, "approval_signal", {"approved": False, "idempotency_key": "a"})
    receipt = _ev("r", 5, "tool_receipt", {**intent, "status": "committed"})

    def verdict(*events: dict[str, Any]) -> str:
        return evaluate_tool_receipt(_env("tool", "tool/v1", list(events))).reason

    assert verdict(proposed, gate, grant, revoke, receipt) == "missing_approval"
    second = _ev("p2", 3, "tool_proposed", {**intent, "idempotency_key": "b"})
    assert verdict(proposed, gate, second) == "missing_tool_receipt"
    assert verdict(proposed, {**receipt, "seq": 2}, second) == "missing_tool_receipt"
    conflict = _ev("c", 2, "tool_proposed", {**intent, "amount": "2"})
    assert verdict(proposed, conflict) == "intent_conflict"


def test_reject_ambiguous_reports(tmp_path: Path) -> None:
    report = run_replay_suite(load_replay_suite(Path("docs/contracts/candidate.jsonl")))
    dest = tmp_path / "report.json"
    for change in (
        {"results": report.results * 2},
        {"passed": 0},
        {"suite_digest": "sha256:" + "a" * 64},
    ):
        dest.write_text(report.model_copy(update=change).model_dump_json())
        assert cli_main(["compare", str(dest), str(dest)]) == 2
