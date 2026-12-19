"""Emit an offline synthetic tool case, directly or as a projected OTLP export."""

import json
import sys
from typing import Any


def example(run: str = "first", case: str = "receipt") -> dict[str, Any]:
    scope = dict(
        tenant_id="demo",
        project_id="local",
        environment="test",
        run_id=run,
        conversation_id="shared",
    )
    intent = dict(tool_name="reserve", idempotency_key="intent")
    events = [
        dict(scope=scope, event_id=f"e{i}", seq=i, kind=k, payload=p, attempt_id=a)
        for i, (k, p, a) in enumerate(
            [
                ("tool_proposed", intent, "one"),
                ("decision_gate", dict(action="allow", idempotency_key="intent"), "one"),
                ("tool_receipt", dict(**intent, status="committed"), "two"),
            ],
            1,
        )
    ]
    return dict(
        envelope_version="replay/v1",
        payload_version="tool/v1",
        case_id=case,
        scope=scope,
        revisions={},
        complete=True,
        terminal_state="completed",
        events=events,
    )


def spans(case: dict[str, Any], trace: int = 1) -> list[dict[str, Any]]:
    return [
        dict(
            traceId=f"{trace:032x}",
            spanId=f"{e['seq']:016x}",
            name="evidence",
            attributes=[
                dict(
                    key="agentostat.event",
                    value=dict(
                        stringValue=json.dumps(
                            dict(
                                case_id=case["case_id"],
                                payload_version=case["payload_version"],
                                revisions=case["revisions"],
                                terminal_state=case["terminal_state"],
                                expected_events=len(case["events"]),
                                event=e,
                            )
                        )
                    ),
                )
            ],
        )
        for e in case["events"]
    ]


def otlp(records: list[dict[str, Any]]) -> str:
    return json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": records}]}]})


if __name__ == "__main__":
    print(otlp(spans(example())) if "--otel" in sys.argv else json.dumps(example()))
