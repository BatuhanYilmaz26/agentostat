"""Redacted JSON, JUnit XML, and short Markdown formatters for CI reports."""

from xml.etree import ElementTree as ET

from quality_engine.replay.compare import CaseDelta, ComparisonReport
from quality_engine.replay.engine import ReplayReport


def render_report_json(report: ReplayReport) -> str:
    """Serialize a redacted `report/v1` payload as deterministic indented JSON."""
    return report.model_dump_json(indent=2) + "\n"


def render_comparison_json(report: ComparisonReport) -> str:
    """Serialize a redacted `comparison/v1` payload as deterministic indented JSON."""
    return report.model_dump_json(indent=2) + "\n"


def _add_properties(parent: ET.Element, pairs: dict[str, str]) -> None:
    props = ET.SubElement(parent, "properties")
    for name, value in pairs.items():
        ET.SubElement(props, "property", {"name": name, "value": value})


def _serialize_xml(root: ET.Element) -> str:
    ET.indent(root, space="  ")
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"


def render_report_junit(report: ReplayReport) -> str:
    """Render a `ReplayReport` as JUnit XML; inconclusive checks fail rather than skip."""
    failures = report.failed + report.inconclusive
    root = ET.Element("testsuites")
    suite = ET.SubElement(
        root,
        "testsuite",
        {
            "name": "agentostat.replay",
            "tests": str(len(report.results)),
            "failures": str(failures),
            "errors": "0",
            "skipped": "0",
        },
    )
    _add_properties(
        suite,
        {
            "schema_version": report.schema_version,
            "grader_version": report.grader_version,
            "suite_digest": report.suite_digest,
            "report_digest": report.report_digest,
            "unknown_cost_cases": str(report.unknown_cost_cases),
        },
    )

    for res in report.results:
        tc = ET.SubElement(
            suite,
            "testcase",
            {"classname": f"{res.family}.{res.check_id}", "name": res.case_id},
        )
        evidence = ", ".join(res.evidence_ids)
        _add_properties(
            tc,
            {
                "family": res.family,
                "policy_id": res.policy_id,
                "verdict": res.verdict,
                "reason": res.reason,
                "evidence_ids": evidence,
                "digest": res.digest,
            },
        )
        if res.verdict != "pass":
            fail = ET.SubElement(tc, "failure", {"type": res.verdict, "message": res.reason})
            fail.text = (
                f"verdict={res.verdict} reason={res.reason} policy={res.policy_id} "
                f"evidence=[{evidence}] digest={res.digest}"
            )
    return _serialize_xml(root)


def _delta_blocks(delta: CaseDelta) -> bool:
    return delta.status not in ("fixed", "unchanged_pass")


def render_comparison_junit(report: ComparisonReport) -> str:
    """Render a `ComparisonReport` as JUnit XML, surfacing gate-level blocks explicitly."""
    delta_failures = sum(_delta_blocks(d) for d in report.deltas)
    add_gate_case = bool(report.blocking_reasons) and delta_failures == 0
    total_tests = len(report.deltas) + int(add_gate_case)
    total_failures = delta_failures + int(add_gate_case)

    root = ET.Element("testsuites")
    suite = ET.SubElement(
        root,
        "testsuite",
        {
            "name": "agentostat.compare",
            "tests": str(total_tests),
            "failures": str(total_failures),
            "errors": "0",
            "skipped": "0",
        },
    )
    _add_properties(
        suite,
        {
            "schema_version": report.schema_version,
            "grader_version": report.grader_version,
            "comparison_digest": report.comparison_digest,
            "blocking_reasons": ", ".join(report.blocking_reasons),
            "unknown_cost_cases": str(report.unknown_cost_cases),
        },
    )

    for d in report.deltas:
        tc = ET.SubElement(
            suite,
            "testcase",
            {"classname": f"{d.family}.{d.check_id}", "name": d.case_id},
        )
        evidence = ", ".join(d.candidate_evidence_ids or d.baseline_evidence_ids)
        digest = d.candidate_digest or d.baseline_digest or ""
        policy = d.candidate_policy_id or d.baseline_policy_id or ""
        reason = d.candidate_reason or d.baseline_reason or d.status
        _add_properties(
            tc,
            {
                "status": d.status,
                "family": d.family,
                "policy_id": policy,
                "verdict": d.candidate_verdict or "missing",
                "reason": reason,
                "evidence_ids": evidence,
                "digest": digest,
            },
        )
        if _delta_blocks(d):
            fail = ET.SubElement(tc, "failure", {"type": d.status, "message": reason})
            fail.text = (
                f"status={d.status} baseline={d.baseline_verdict} candidate={d.candidate_verdict} "
                f"policy={policy} evidence=[{evidence}] digest={digest}"
            )

    if add_gate_case:
        gate_tc = ET.SubElement(
            suite, "testcase", {"classname": "agentostat.gate", "name": "release_gate"}
        )
        joined = ", ".join(report.blocking_reasons)
        fail = ET.SubElement(gate_tc, "failure", {"type": "gate_blocked", "message": joined})
        fail.text = f"blocking_reasons=[{joined}] comparison_digest={report.comparison_digest}"
    return _serialize_xml(root)


def _short_digest(digest: str | None) -> str:
    return digest[:19] if digest else "-"


def render_comparison_markdown(report: ComparisonReport) -> str:
    """Render a compact, redacted Markdown comparison summary for PRs and CI logs."""
    badge = "PASS" if report.exit_code == 0 else "BLOCKED"
    lines = [
        f"## Agentostat Replay Comparison · {badge}",
        "",
        (
            f"- **Grader:** `{report.grader_version}` · **Digest:** "
            f"`{_short_digest(report.comparison_digest)}`"
        ),
        (
            f"- **Counts:** fixed={report.fixed}, regressed={report.regressed}, "
            f"still_failing={report.still_failing}, inconclusive={report.inconclusive}, "
            f"missing={report.missing_cases}, unknown_cost={report.unknown_cost_cases}"
        ),
    ]
    if report.blocking_reasons:
        reasons = ", ".join(f"`{r}`" for r in report.blocking_reasons)
        lines.append(f"- **Blocking reasons:** {reasons}")

    lines.extend(
        [
            "",
            "| Case | Check | Family | Policy | Verdict | Reason | Evidence | Digest |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for d in report.deltas:
        policy = (
            f"{d.baseline_policy_id} -> {d.candidate_policy_id}"
            if d.baseline_policy_id
            and d.candidate_policy_id
            and d.baseline_policy_id != d.candidate_policy_id
            else (d.candidate_policy_id or d.baseline_policy_id or "-")
        )
        verdict = (
            f"{d.baseline_verdict or 'none'} -> {d.candidate_verdict or 'missing'} ({d.status})"
        )
        reason = d.candidate_reason or d.baseline_reason or d.status
        evidence = ", ".join(d.candidate_evidence_ids or d.baseline_evidence_ids) or "-"
        digest = _short_digest(d.candidate_digest or d.baseline_digest)
        lines.append(
            f"| `{d.case_id}` | `{d.check_id}` | `{d.family}` | `{policy}` | "
            f"{verdict} | `{reason}` | `{evidence}` | `{digest}` |"
        )
    return "\n".join(lines) + "\n"
