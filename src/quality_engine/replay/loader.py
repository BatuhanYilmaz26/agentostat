"""Network-free bounded JSONL suite loader and canonical SHA-256 digests."""

import hashlib
import json
from pathlib import Path
from typing import Any

from quality_engine.schemas.replay import (
    MAX_CASES_PER_SUITE,
    MAX_LINE_BYTES,
    ReplayEnvelope,
    parse_replay_line,
)


class ReplaySuiteError(ValueError):
    """Raised when a replay suite file is unreadable, oversized, or invalid."""

    def __init__(self, message: str, *, line_number: int | None = None) -> None:
        self.line_number = line_number
        prefix = f"Line {line_number}: " if line_number is not None else ""
        super().__init__(f"{prefix}{message}")


def canonical_digest(payload: Any) -> str:
    """Return a deterministic ``sha256:<hex>`` digest over canonical JSON."""
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(encoded).hexdigest()}"


def load_replay_suite(
    path: Path,
    *,
    max_cases: int = MAX_CASES_PER_SUITE,
    max_line_bytes: int = MAX_LINE_BYTES,
) -> list[ReplayEnvelope]:
    """Load, validate, and deterministically sort one bounded JSONL replay suite."""
    envelopes: list[ReplayEnvelope] = []
    seen_cases: set[str] = set()

    try:
        with path.open("rb") as source:
            for line_number in range(1, max_cases + 2):
                # Bound each read before decoding so a single malformed line cannot exhaust RAM.
                raw = source.readline(max_line_bytes + 1)
                if not raw:
                    break
                if line_number > max_cases:
                    raise ReplaySuiteError(
                        f"Suite exceeds {max_cases}-case limit.", line_number=line_number
                    )
                try:
                    envelope = parse_replay_line(raw, max_bytes=max_line_bytes)
                except ValueError as exc:
                    raise ReplaySuiteError(str(exc), line_number=line_number) from exc
                if envelope.case_id in seen_cases:
                    raise ReplaySuiteError(
                        f"Duplicate case_id '{envelope.case_id}'.", line_number=line_number
                    )
                if envelopes and not envelopes[0].scope.same_partition(envelope.scope):
                    raise ReplaySuiteError(
                        f"Case '{envelope.case_id}' crosses tenant/project/environment partition.",
                        line_number=line_number,
                    )
                seen_cases.add(envelope.case_id)
                envelopes.append(envelope)
    except OSError as exc:
        raise ReplaySuiteError(f"Unable to read replay suite '{path}': {exc}") from exc

    if not envelopes:
        raise ReplaySuiteError("Replay suite is empty.")
    return sorted(envelopes, key=lambda env: env.case_id)
