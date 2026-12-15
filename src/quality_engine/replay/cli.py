"""Network-free CLI for validating and replaying Agentostat JSONL suites."""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from quality_engine.replay.engine import EXIT_INVALID, EXIT_PASS, ReplayReport, run_replay_suite
from quality_engine.replay.loader import ReplaySuiteError, canonical_digest, load_replay_suite


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentostat",
        description="Offline replay validation and deterministic quality checks.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    val = sub.add_parser("validate", help="Validate one bounded JSONL replay suite.")
    val.add_argument("suite", type=Path, help="Path to a JSONL replay suite.")

    rep = sub.add_parser("replay", help="Replay a JSONL suite and emit deterministic verdicts.")
    rep.add_argument("suite", type=Path, help="Path to a JSONL replay suite.")
    rep.add_argument("--policy", default=None, help="Optional policy ID override.")
    rep.add_argument("--json", action="store_true", dest="as_json", help="Emit report/v1 JSON.")
    rep.add_argument("--output", type=Path, default=None, help="Write report/v1 JSON to a file.")
    return parser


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


def main(argv: Sequence[str] | None = None) -> int:
    """Run the offline CLI and return 0 (pass), 1 (blocked), or 2 (invalid)."""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_INVALID

    try:
        envelopes = load_replay_suite(args.suite)
        if args.command == "validate":
            digest = canonical_digest([env.model_dump(mode="json") for env in envelopes])
            print(f"valid: cases={len(envelopes)} suite_digest={digest}")
            return EXIT_PASS

        report = run_replay_suite(envelopes, policy_id=args.policy)
        json_payload = report.model_dump_json(indent=2) + "\n"
        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json_payload, encoding="utf-8")
        print(json_payload, end="") if args.as_json else print(_format_table(report))
        return report.exit_code
    except (ReplaySuiteError, ValueError, OSError) as exc:
        print(f"Invalid or unreadable suite. No release decision. ({exc})", file=sys.stderr)
        return EXIT_INVALID


def entrypoint() -> None:
    """Console script entry point for `agentostat`."""
    raise SystemExit(main())


if __name__ == "__main__":
    entrypoint()
