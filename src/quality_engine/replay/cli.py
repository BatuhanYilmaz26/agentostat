"""Network-free CLI for validating, replaying, and comparing Agentostat JSONL suites."""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from pydantic import ValidationError

from quality_engine.ambient import cli as ambient
from quality_engine.replay.compare import (
    MAX_REPORT_BYTES,
    compare_reports,
    load_replay_report,
)
from quality_engine.replay.engine import EXIT_INVALID, EXIT_PASS, ReplayReport, run_replay_suite
from quality_engine.replay.loader import ReplaySuiteError, load_replay_suite
from quality_engine.replay.otel_importer import import_otel_with_report
from quality_engine.replay.reporters import (
    render_comparison_json,
    render_comparison_junit,
    render_comparison_markdown,
    render_report_json,
    render_report_junit,
)
from quality_engine.schemas.replay import SuiteManifest, reject_duplicate_keys


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentostat",
        description="Watch AI applications for problems, fix them safely, and replay evidence.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    audit = sub.add_parser("review", help="Sample a scoped suite for independent review.")
    audit.add_argument("suite", type=Path)
    audit.add_argument("--seed", type=int, required=True)
    design = audit.add_mutually_exclusive_group(required=True)
    design.add_argument("--floor", type=float)
    design.add_argument("--frame", type=Path)
    audit.add_argument("--pairs", type=Path)
    audit.add_argument("--labels", type=Path)
    audit.add_argument("--missing", type=int, default=0)
    audit.add_argument("--output", type=Path)
    otel = sub.add_parser("import-otel", help="Project approved OTLP JSON spans to JSONL.")
    otel.add_argument("export", type=Path)
    otel.add_argument("--response", type=Path, help="Paired OTLP/HTTP JSON collector response.")
    otel.add_argument("--output", type=Path, required=True)
    val = sub.add_parser("validate", help="Validate one bounded JSONL replay suite.")
    val.add_argument("suite", type=Path, help="Path to a JSONL replay suite.")

    rep = sub.add_parser("replay", help="Replay a JSONL suite and emit deterministic verdicts.")
    rep.add_argument("suite", type=Path, help="Path to a JSONL replay suite.")
    rep.add_argument("--policy", default=None, help="Optional policy ID override.")
    rep.add_argument("--json", action="store_true", dest="as_json", help="Emit report/v1 JSON.")
    rep.add_argument("--output", type=Path, default=None, help="Write report/v1 JSON to a file.")
    rep.add_argument("--junit", type=Path, default=None, help="Write JUnit XML report to a file.")

    cmp_p = sub.add_parser("compare", help="Compare baseline and candidate report/v1 JSON files.")
    cmp_p.add_argument("baseline", type=Path, help="Path to baseline report/v1 JSON.")
    cmp_p.add_argument("candidate", type=Path, help="Path to candidate report/v1 JSON.")
    cmp_p.add_argument("--policy", default=None, help="Expected release policy ID.")
    cmp_p.add_argument("--manifest", type=Path, default=None, help="Optional SuiteManifest JSON.")
    cmp_p.add_argument(
        "--allow-policy-change",
        action="store_true",
        help="Allow an explicitly approved policy change while preserving both policy IDs.",
    )
    cmp_p.add_argument("--json", action="store_true", dest="as_json", help="Emit comparison JSON.")
    cmp_p.add_argument("--output", type=Path, default=None, help="Write comparison JSON to a file.")
    cmp_p.add_argument("--junit", type=Path, default=None, help="Write JUnit XML to a file.")
    cmp_p.add_argument("--markdown", type=Path, default=None, help="Write Markdown summary.")
    ambient.add_commands(sub)
    return parser


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _load_manifest(path: Path) -> SuiteManifest:
    try:
        with path.open("rb") as source:
            raw = source.read(MAX_REPORT_BYTES + 1)
    except OSError as exc:
        raise ReplaySuiteError(f"Unable to read manifest '{path}': {exc}") from exc
    if not raw.strip():
        raise ReplaySuiteError(f"Manifest '{path}' is empty.")
    if len(raw) > MAX_REPORT_BYTES:
        raise ReplaySuiteError(f"Manifest '{path}' exceeds {MAX_REPORT_BYTES}-byte limit.")
    try:
        return SuiteManifest.model_validate(
            json.loads(raw.decode("utf-8"), object_pairs_hook=reject_duplicate_keys)
        )
    except ValueError as exc:
        raise ReplaySuiteError(f"Invalid manifest '{path}': {exc}") from exc


def _format_table(report: ReplayReport) -> str:
    lines = [
        f"{res.case_id:20} {res.check_id:16} {res.verdict:13} "
        f"{res.reason:28} {', '.join(res.evidence_ids)}"
        for res in report.results
    ]
    lines.append(
        f"summary: passed={report.passed} failed={report.failed} "
        f"inconclusive={report.inconclusive} unknown_cost={report.unknown_cost_cases}"
    )
    return "\n".join(lines)


def explain(exc: BaseException) -> str:
    """Locate an input problem by line and field without echoing the rejected value."""
    line = getattr(exc, "line_number", None)
    where = f"Line {line}: " if line is not None else ""
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, ValidationError):
            fields = [
                f"{'.'.join(str(part)[:40] for part in error['loc']) or 'record'} ({error['type']})"
                for error in cause.errors(include_input=False, include_context=False)
            ]
            extra = f" and {len(fields) - 5} more" if len(fields) > 5 else ""
            return f"{where}{', '.join(fields[:5])}{extra}."
        if isinstance(cause, json.JSONDecodeError):
            return f"{where}malformed JSON at line {cause.lineno}, column {cause.colno}."
        if isinstance(cause, OSError):
            return f"{where}{cause.strerror or type(cause).__name__}: {cause.filename}."
        cause = cause.__cause__
    return f"{where}{type(exc).__name__}." if where else ""


def main(argv: Sequence[str] | None = None) -> int:
    """Run the offline CLI and return 0 (pass), 1 (blocked), or 2 (invalid)."""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_INVALID
    if args.command in ambient.COMMANDS:
        return ambient.run(args)

    try:
        if args.command == "review":
            from pydantic import TypeAdapter

            from quality_engine.review import Label, review

            def read_json(path: Path) -> object:
                with path.open("rb") as source:
                    raw = source.read(MAX_REPORT_BYTES + 1)
                if len(raw) > MAX_REPORT_BYTES:
                    raise ValueError("Oversized audit file")
                return json.loads(raw.decode("utf-8"), object_pairs_hook=reject_duplicate_keys)

            labels = None
            if args.labels:
                labels = TypeAdapter(dict[str, list[Label]]).validate_python(read_json(args.labels))
            cases = load_replay_suite(args.suite)
            if args.frame:
                from quality_engine.field import Frame, Pair, assess

                if args.missing:
                    raise ValueError("Frame supplies the population")
                pairs = (
                    TypeAdapter(list[Pair]).validate_python(read_json(args.pairs))
                    if args.pairs
                    else []
                )
                body = (
                    assess(
                        cases,
                        Frame.model_validate(read_json(args.frame)),
                        seed=args.seed,
                        labels=labels,
                        pairs=pairs,
                    ).model_dump_json(indent=2)
                    + "\n"
                )
            else:
                if args.pairs:
                    raise ValueError("Pairs require a frame")
                result = review(
                    cases, seed=args.seed, floor=args.floor, labels=labels, missing=args.missing
                )
                body = result.model_dump_json(indent=2) + "\n"
            if args.output:
                _write_text(args.output, body)
            else:
                print(body, end="")
            return EXIT_PASS
        if args.command == "import-otel":
            projection = import_otel_with_report(args.export, response=args.response)
            print(
                json.dumps(
                    {
                        "cases": projection.cases,
                        "incomplete_cases": projection.incomplete_cases,
                        "total_spans": projection.total_spans,
                        "projected_spans": projection.projected_spans,
                        "skipped_spans": projection.skipped_spans,
                        "rejected_spans": projection.rejected_spans,
                        "warning": projection.warning,
                        "response_present": projection.response_present,
                    },
                    sort_keys=True,
                )
            )
            if projection.partial_success:
                print("Collector rejected spans. Import withheld.", file=sys.stderr)
                return EXIT_INVALID
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf-8", newline="\n") as dest:
                dest.write(projection.jsonl)
            return EXIT_PASS
        if args.command == "validate":
            envelopes = load_replay_suite(args.suite)
            digest = run_replay_suite(envelopes).suite_digest
            print(f"valid: cases={len(envelopes)} suite_digest={digest}")
            return EXIT_PASS

        if args.command == "replay":
            envelopes = load_replay_suite(args.suite)
            report = run_replay_suite(envelopes, policy_id=args.policy)
            json_payload = render_report_json(report)
            if args.output is not None:
                _write_text(args.output, json_payload)
            if args.junit is not None:
                _write_text(args.junit, render_report_junit(report))
            print(json_payload, end="") if args.as_json else print(_format_table(report))
            return report.exit_code

        baseline = load_replay_report(args.baseline)
        candidate = load_replay_report(args.candidate)
        manifest = _load_manifest(args.manifest) if args.manifest is not None else None
        comparison = compare_reports(
            baseline,
            candidate,
            manifest=manifest,
            release_policy_id=args.policy,
            allow_policy_change=args.allow_policy_change,
        )
        json_payload = render_comparison_json(comparison)
        markdown_payload = render_comparison_markdown(comparison)
        if args.output is not None:
            _write_text(args.output, json_payload)
        if args.junit is not None:
            _write_text(args.junit, render_comparison_junit(comparison))
        if args.markdown is not None:
            _write_text(args.markdown, markdown_payload)
        print(json_payload, end="") if args.as_json else print(markdown_payload, end="")
        return comparison.exit_code
    except (ReplaySuiteError, ValueError, OSError, RecursionError, OverflowError) as exc:
        detail = explain(exc)
        print("Invalid or unreadable input. No release decision.", file=sys.stderr)
        if detail:
            print(detail, file=sys.stderr)
        return EXIT_INVALID


def entrypoint() -> None:
    """Console script entry point for `agentostat`."""
    raise SystemExit(main())


if __name__ == "__main__":
    entrypoint()
