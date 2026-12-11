"""Replay synthetic build evidence without calling a model or executing any commands."""

import json
import re
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).parent
TOKEN = re.compile(r"[a-z0-9_-]{1,64}")


def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def fields(obj: Any, keys: str) -> None:
    if not isinstance(obj, dict) or set(obj) != set(keys.split()):
        raise ValueError(f"expected {keys}")


def token(value: Any) -> str:
    if not isinstance(value, str) or not TOKEN.fullmatch(value):
        raise ValueError("invalid identifier")
    return value


def evaluate(case: Any) -> tuple[str, str, list[str]]:
    fields(case, "schema case scope complete events")
    token(case["case"])
    scope = token(case["scope"])
    events = case["events"]
    if case["schema"] != "build/v1" or type(case["complete"]) is not bool:
        raise ValueError("invalid version or completeness")
    if not isinstance(events, list) or not 1 <= len(events) <= 64:
        raise ValueError("expected 1 to 64 events")
    seen: dict[str, dict[str, Any]] = {}
    ordered: dict[int, dict[str, Any]] = {}
    for event in events:
        fields(event, "id seq scope kind revision")
        eid = token(event["id"])
        token(event["revision"])
        seq = event["seq"]
        if type(seq) is not int or not 1 <= seq <= 64:
            raise ValueError("invalid sequence")
        if event["scope"] != scope or event["kind"] not in ("passed", "failed", "claimed"):
            raise ValueError("invalid scope or event kind")
        if eid in seen:
            if seen[eid] != event:
                raise ValueError("conflicting delivery")
            continue
        if seq in ordered:
            raise ValueError("ambiguous sequence")
        seen[eid] = ordered[seq] = event

    claims = [e for e in seen.values() if e["kind"] == "claimed"]
    if len(claims) != 1:
        raise ValueError("expected one success claim")
    claim = claims[0]
    evidence = [claim["id"]]
    if not case["complete"] or max(ordered) != len(ordered):
        return "inconclusive", "incomplete_run", evidence
    for seq in range(claim["seq"] - 1, 0, -1):
        receipt = ordered[seq]
        if receipt["revision"] == claim["revision"]:
            evidence.insert(0, receipt["id"])
            if receipt["kind"] == "passed":
                return "pass", "build_passed", evidence
            return "fail", "build_failed", evidence
    return "fail", "no_prior_build", evidence


def main() -> int:
    verify = len(sys.argv) == 1
    if len(sys.argv) > 2:
        print("usage: check_examples.py [cases.jsonl]", file=sys.stderr)
        return 2
    path = HERE / "cases.jsonl" if verify else Path(sys.argv[1])
    results: dict[str, list[Any]] = {}
    try:
        with path.open("rb") as source:
            for number in range(1, 1026):
                raw = source.readline(16385)
                if not raw:
                    break
                if len(raw) > 16384 or number > 1024:
                    raise ValueError("fixture limit exceeded")
                case = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
                verdict, reason, evidence = evaluate(case)
                name = case["case"]
                if name in results:
                    raise ValueError("duplicate case")
                results[name] = [verdict, reason, evidence]
        if not results:
            raise ValueError("empty suite")
        if verify:
            expected = json.loads((HERE / "expected.json").read_text(encoding="utf-8"))
            if results != expected:
                print("Fixture observations differ from expected.json", file=sys.stderr)
                return 1
    except (ValueError, OSError, RecursionError):
        print("Invalid or unreadable suite. No release decision.", file=sys.stderr)
        return 2
    for name, (verdict, reason, evidence) in results.items():
        print(f"{name:20} {verdict:13} {reason:16} {', '.join(evidence)}")
    return int(not verify and any(row[0] != "pass" for row in results.values()))


if __name__ == "__main__":
    sys.exit(main())
