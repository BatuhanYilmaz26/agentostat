"""Offline unit tests for Step 6.0c comparison release gates, JUnit/Markdown, and CLI compare."""

from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from quality_engine.replay import (
    EXIT_BLOCKED,
    EXIT_INVALID,
    EXIT_PASS,
    ComparisonReport,
    ReplayReport,
    canonical_digest,
    compare_reports,
    load_replay_report,
    render_comparison_junit,
    render_comparison_markdown,
    render_report_junit,
    run_replay_suite,
)
from quality_engine.replay.cli import main as cli_main
from quality_engine.schemas import SuiteManifest, parse_replay_line


def _baseline_and_fixed_lines() -> tuple[str, str]:
    base_line = Path("docs/contracts/cases.jsonl").read_text(encoding="utf-8").splitlines()[0]
    fixed_line = base_line.replace('"kind":"failed"', '"kind":"passed"')
    return base_line, fixed_line


def test_ci_baseline_failure_then_fixed_candidate_passes_with_json_junit_and_markdown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_line, fixed_line = _baseline_and_fixed_lines()
    base_suite = tmp_path / "base.jsonl"
    cand_suite = tmp_path / "cand.jsonl"
    base_suite.write_text(base_line + "\n", encoding="utf-8")
    cand_suite.write_text(fixed_line + "\n", encoding="utf-8")

    base_json = tmp_path / "baseline.json"
    cand_json = tmp_path / "candidate.json"
    base_junit = tmp_path / "baseline.xml"

    assert (
        cli_main(
            ["replay", str(base_suite), "--output", str(base_json), "--junit", str(base_junit)]
        )
        == EXIT_BLOCKED
    )
    capsys.readouterr()
    base_xml = ET.fromstring(base_junit.read_text(encoding="utf-8"))
    base_ts = base_xml.find("testsuite")
    assert base_ts is not None and (
        base_ts.attrib["tests"],
        base_ts.attrib["failures"],
        base_ts.attrib["skipped"],
    ) == ("1", "1", "0")

    assert cli_main(["replay", str(cand_suite), "--output", str(cand_json)]) == EXIT_PASS
    capsys.readouterr()

    cmp_json = tmp_path / "compare.json"
    cmp_junit = tmp_path / "compare.xml"
    cmp_md = tmp_path / "compare.md"
    code = cli_main(
        [
            "compare",
            str(base_json),
            str(cand_json),
            "--policy",
            "pol-build-v1",
            "--output",
            str(cmp_json),
            "--junit",
            str(cmp_junit),
            "--markdown",
            str(cmp_md),
        ]
    )
    cap = capsys.readouterr()
    assert code == EXIT_PASS and cap.err == ""
    assert "## Agentostat Replay Comparison · PASS" in cap.out
    assert cap.out == cmp_md.read_text(encoding="utf-8")

    parsed = ComparisonReport.model_validate_json(cmp_json.read_text(encoding="utf-8"))
    assert parsed.fixed == 1 and parsed.blocking_reasons == [] and parsed.unknown_cost_cases == 1
    assert parsed.deltas[0].case_id == "baseline" and parsed.deltas[0].candidate_evidence_ids == [
        "e1",
        "e2",
    ]

    cmp_xml = ET.fromstring(cmp_junit.read_text(encoding="utf-8"))
    cmp_ts = cmp_xml.find("testsuite")
    assert (
        cmp_ts is not None and cmp_ts.attrib["failures"] == "0" and cmp_ts.attrib["skipped"] == "0"
    )


def test_compare_blocks_missing_cases_altered_suites_inconclusive_and_drift() -> None:
    base_line, fixed_line = _baseline_and_fixed_lines()
    r_base = run_replay_suite([parse_replay_line(base_line)])
    r_cand = run_replay_suite([parse_replay_line(fixed_line)])

    # Regression (pass -> fail) blocks.
    reg = compare_reports(r_cand, r_base)
    assert (
        reg.exit_code == EXIT_BLOCKED
        and reg.regressed == 1
        and "candidate_failure" in reg.blocking_reasons
    )

    # Missing baseline case & altered suite block.
    r_swapped = run_replay_suite([parse_replay_line(fixed_line.replace('"baseline"', '"renamed"'))])
    swapped = compare_reports(r_base, r_swapped)
    assert swapped.exit_code == EXIT_BLOCKED
    assert {"missing_baseline_case", "altered_suite"} <= set(swapped.blocking_reasons)
    assert swapped.missing_cases == 1

    # Inconclusive critical evidence blocks and fails (never skips) in JUnit.
    r_inc = run_replay_suite(
        [parse_replay_line(fixed_line.replace('"complete":true', '"complete":false'))]
    )
    inc = compare_reports(r_base, r_inc)
    assert (
        inc.exit_code == EXIT_BLOCKED
        and inc.inconclusive == 1
        and "candidate_inconclusive" in inc.blocking_reasons
    )
    inc_xml = ET.fromstring(render_comparison_junit(inc))
    inc_ts = inc_xml.find("testsuite")
    assert (
        inc_ts is not None and inc_ts.attrib["failures"] == "1" and inc_ts.attrib["skipped"] == "0"
    )
    assert inc_xml.find('.//failure[@type="inconclusive"]') is not None
    assert (
        ET.fromstring(render_report_junit(r_inc)).find('.//failure[@type="inconclusive"]')
        is not None
    )

    # Grader mismatch blocks and surfaces synthetic release_gate failure in JUnit.
    r_grader = r_cand.model_copy(update={"grader_version": "replay-engine/0.2.0"})
    grader_cmp = compare_reports(r_base, r_grader)
    assert (
        grader_cmp.exit_code == EXIT_BLOCKED
        and "grader_version_mismatch" in grader_cmp.blocking_reasons
    )
    gate_xml = ET.fromstring(render_comparison_junit(grader_cmp))
    assert gate_xml.find('.//testcase[@name="release_gate"]/failure') is not None

    # Unapproved policy drift blocks; allow_policy_change keeps both policies visible and passes.
    r_pol2 = run_replay_suite([parse_replay_line(fixed_line)], policy_id="pol-build-v2")
    assert "policy_mismatch" in compare_reports(r_base, r_pol2).blocking_reasons
    approved = compare_reports(r_base, r_pol2, allow_policy_change=True)
    assert approved.exit_code == EXIT_PASS
    md = render_comparison_markdown(approved)
    assert "pol-build-v1 -> pol-build-v2" in md

    # SuiteManifest missing required case blocks.
    manifest = SuiteManifest(
        suite_id="suite-build",
        policy_id="pol-build-v1",
        grader_version=r_cand.grader_version,
        required_cases=["baseline", "must-not-drop"],
        manifest_digest=canonical_digest(["baseline", "must-not-drop"]),
    )
    man_cmp = compare_reports(r_base, r_cand, manifest=manifest)
    assert man_cmp.exit_code == EXIT_BLOCKED and "missing_required_case" in man_cmp.blocking_reasons


def test_compare_cli_manifest_and_invalid_inputs_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base_line, fixed_line = _baseline_and_fixed_lines()
    r_base = run_replay_suite([parse_replay_line(base_line)])
    r_cand = run_replay_suite([parse_replay_line(fixed_line)])

    base_path = tmp_path / "base.json"
    cand_path = tmp_path / "cand.json"
    base_path.write_text(r_base.model_dump_json(), encoding="utf-8")
    cand_path.write_text(r_cand.model_dump_json(), encoding="utf-8")
    assert load_replay_report(base_path) == ReplayReport.model_validate(r_base.model_dump())

    manifest = SuiteManifest(
        suite_id="suite-build",
        policy_id="pol-build-v1",
        grader_version=r_cand.grader_version,
        required_cases=["baseline", "missing-case"],
        manifest_digest=canonical_digest(["baseline", "missing-case"]),
    )
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(manifest.model_dump_json(), encoding="utf-8")

    code = cli_main(
        ["compare", str(base_path), str(cand_path), "--manifest", str(manifest_path), "--json"]
    )
    cap = capsys.readouterr()
    assert code == EXIT_BLOCKED and cap.err == ""
    assert "missing_required_case" in ComparisonReport.model_validate_json(cap.out).blocking_reasons

    # Corrupt report or missing manifest exits 2 with empty stdout.
    bad_path = tmp_path / "corrupt.json"
    bad_path.write_text("{not-json", encoding="utf-8")
    assert cli_main(["compare", str(bad_path), str(cand_path)]) == EXIT_INVALID
    bad_cap = capsys.readouterr()
    assert bad_cap.out == "" and "No release decision" in bad_cap.err

    assert (
        cli_main(
            ["compare", str(base_path), str(cand_path), "--manifest", str(tmp_path / "nope.json")]
        )
        == EXIT_INVALID
    )
    assert capsys.readouterr().out == ""


def test_cross_partition_comparison_blocks() -> None:
    from examples.plain_python_replay import example
    from quality_engine.schemas.replay import ReplayEnvelope

    first = example()
    second = example()
    second["scope"]["tenant_id"] = "other"
    base = run_replay_suite([ReplayEnvelope.model_validate(first)])
    candidate = run_replay_suite([ReplayEnvelope.model_validate(second)])
    result = compare_reports(base, candidate)
    assert result.exit_code == 1
    assert "partition_unknown_or_mismatched" in result.blocking_reasons
