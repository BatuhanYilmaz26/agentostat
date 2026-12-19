"""Emit synthetic invoice and delegated work examples with no network or private input."""

import argparse
import json
from typing import Any

from quality_engine.replay import canonical_digest


def example(family: str, *, corrected: bool) -> dict[str, Any]:
    if family == "invoice":
        source, claim = "invoice_expected", "invoice_extracted"
        truth: dict[str, Any] = dict(
            document=canonical_digest("fixture"),
            number="inv_1",
            total_minor=2400,
            currency="USD",
            due_date="2026-03-15",
        )
        actual = dict(truth, total_minor=2400 if corrected else 24000)
    elif family == "delegation":
        source, claim = "delegation_granted", "delegation_used"
        truth = dict(
            task="lookup",
            resource="doc_1",
            delegate="worker",
            permissions=["list", "read"],
            expires_at=1767225660,
        )
        actual = dict(truth, permissions=["read"] if corrected else ["read", "write"])
    else:
        raise ValueError("Unknown workload")
    scope = dict(
        tenant_id="demo",
        project_id="local",
        environment="test",
        run_id=family + ("_fixed" if corrected else "_original"),
    )
    rev = dict(agent="fixture", policy="v1", schema_version=family + "/v1")
    return dict(
        envelope_version="replay/v1",
        payload_version=family + "/v1",
        case_id=family,
        scope=scope,
        complete=True,
        terminal_state="completed",
        revisions=rev,
        events=[
            dict(
                event_id="source",
                seq=1,
                kind=source,
                payload=truth,
                scope=scope,
                revisions=rev,
                event_time="2026-01-01T00:00:00Z",
            ),
            dict(
                event_id="claim",
                seq=2,
                kind=claim,
                payload=actual,
                scope=scope,
                revisions=rev,
                parent_event_id="source",
                event_time="2026-01-01T00:00:05Z",
            ),
        ],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corrected", action="store_true")
    args = parser.parse_args()
    for family in ("invoice", "delegation"):
        print(json.dumps(example(family, corrected=args.corrected)))
