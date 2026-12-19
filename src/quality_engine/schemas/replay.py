"""Versioned portable replay contracts: scope, revisions, scoped events, and envelope."""

import json
from datetime import datetime
from typing import Annotated, Any, Final, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)
from pydantic.json_schema import GenerateJsonSchema, models_json_schema

UNKNOWN_REVISION: Final[str] = "unknown"

ScopeToken = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z0-9_-]+$")]
RevisionToken = Annotated[
    str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/@-]*$")
]

# Replay records cross trust boundaries: reject coercion, extra keys, and NaN/Inf.
_REPLAY_CONFIG = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


class RunScope(BaseModel):
    """Tenant/project/environment partition and run identity for one replayed execution."""

    model_config = _REPLAY_CONFIG

    tenant_id: ScopeToken
    project_id: ScopeToken
    environment: ScopeToken
    run_id: ScopeToken
    # Leave absent for non-conversational jobs; never synthesize a shared conversation ID.
    conversation_id: ScopeToken | None = None
    workflow_id: ScopeToken | None = None

    @property
    def partition_key(self) -> tuple[str, str, str]:
        """Authoritative isolation tuple shared across ingest, replay, and exports."""
        return (self.tenant_id, self.project_id, self.environment)

    def same_partition(self, other: Self) -> bool:
        """Return True only when both scopes belong to the exact same tenant partition."""
        return self.partition_key == other.partition_key


class RevisionSet(BaseModel):
    """Deployment and artifact revisions attached to a replayed run or event."""

    model_config = _REPLAY_CONFIG

    agent: RevisionToken = UNKNOWN_REVISION
    policy: RevisionToken = UNKNOWN_REVISION
    prompt: RevisionToken = UNKNOWN_REVISION
    schema_version: RevisionToken = UNKNOWN_REVISION
    corpus: RevisionToken = UNKNOWN_REVISION
    model_deployment: RevisionToken = UNKNOWN_REVISION
    adapter: RevisionToken = UNKNOWN_REVISION

    @property
    def unknown_fields(self) -> tuple[str, ...]:
        """List revision fields that remain explicitly unknown."""
        return tuple(
            name for name in type(self).model_fields if getattr(self, name) == UNKNOWN_REVISION
        )


ENVELOPE_SCHEMA_V1: Final = "replay/v1"
RESULT_SCHEMA_V1: Final = "result/v1"
SUITE_SCHEMA_V1: Final = "suite/v1"
MAX_EVENTS_PER_RUN: Final[int] = 1024
MAX_CASES_PER_SUITE: Final[int] = 1024
MAX_LINE_BYTES: Final[int] = 65_536

SchemaVersionToken = Annotated[
    str, Field(min_length=3, max_length=64, pattern=r"^[a-z][a-z0-9_-]*/v[1-9][0-9]*$")
]
DigestToken = Annotated[str, Field(min_length=71, max_length=71, pattern=r"^sha256:[0-9a-f]{64}$")]
HexToken = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-f0-9]+$")]

ContentClass = Literal["synthetic", "redacted", "restricted"]
TerminalState = Literal["completed", "failed", "cancelled", "timed_out", "incomplete"]
EventKind = Literal[
    "build_passed",
    "build_failed",
    "build_claimed",
    "tool_proposed",
    "tool_receipt",
    "retrieval",
    "citation_claim",
    "decision_gate",
    "approval_signal",
    "invoice_expected",
    "invoice_extracted",
    "delegation_granted",
    "delegation_cancelled",
    "delegation_used",
]


def _parse_iso_timestamp(value: Any) -> Any:
    """Accept only timezone-aware datetimes or ISO-8601 strings (reject numeric epochs)."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return datetime.fromisoformat(value)
    raise ValueError("Timestamp must be an ISO-8601 string or timezone-aware datetime.")


StrictAwareDatetime = Annotated[AwareDatetime, BeforeValidator(_parse_iso_timestamp)]


class EvidenceRef(BaseModel):
    """Digest-bound internal reference; never permits arbitrary external fetch URLs."""

    model_config = _REPLAY_CONFIG

    ref_id: ScopeToken
    uri: Annotated[
        str, Field(min_length=1, max_length=256, pattern=r"^(artifact|kb|trace)://[^\s]+$")
    ]
    sha256: DigestToken
    content_class: ContentClass = "redacted"

    @field_validator("uri")
    @classmethod
    def reject_parent_traversal(cls, value: str) -> str:
        """Block path-traversal segments inside artifact or knowledge references."""
        if ".." in value.split("/"):
            raise ValueError("Evidence URI must not contain parent path traversal.")
        return value


class ReplayEvent(BaseModel):
    """Single immutable, scope-bound observation inside a replayed run."""

    model_config = _REPLAY_CONFIG

    event_id: ScopeToken
    seq: int = Field(ge=1, le=MAX_EVENTS_PER_RUN)
    scope: RunScope
    kind: EventKind
    event_time: StrictAwareDatetime | None = None
    ingested_time: StrictAwareDatetime | None = None
    attempt_id: ScopeToken | None = None
    parent_event_id: ScopeToken | None = None
    trace_id: HexToken | None = None
    span_id: HexToken | None = None
    revisions: RevisionSet = Field(default_factory=RevisionSet)
    content_class: ContentClass = "synthetic"
    evidence_refs: list[EvidenceRef] = Field(default_factory=list, max_length=32)
    payload: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def reject_self_parent(self) -> Self:
        """Prevent trivial causal cycles where an event names itself as its parent."""
        if self.parent_event_id == self.event_id:
            raise ValueError(f"Event '{self.event_id}' cannot reference itself as parent.")
        return self


class ReplayEnvelope(BaseModel):
    """Versioned replay container enforcing scope, dedup, and sequence integrity."""

    model_config = _REPLAY_CONFIG

    envelope_version: Literal["replay/v1"] = ENVELOPE_SCHEMA_V1
    payload_version: Literal[
        "build/v1", "tool/v1", "knowledge/v1", "hybrid/v1", "invoice/v1", "delegation/v1"
    ]
    case_id: ScopeToken
    scope: RunScope
    complete: bool
    terminal_state: TerminalState = "completed"
    revisions: RevisionSet = Field(default_factory=RevisionSet)
    events: list[ReplayEvent] = Field(min_length=1, max_length=MAX_EVENTS_PER_RUN)

    @model_validator(mode="after")
    def validate_event_invariants(self) -> Self:
        """Enforce single scope, idempotent redelivery, and unambiguous sequence order."""
        seen_by_id: dict[str, ReplayEvent] = {}
        seen_seq: set[int] = set()
        for event in self.events:
            if event.scope != self.scope:
                raise ValueError(f"Event '{event.event_id}' scope differs from envelope scope.")
            prior = seen_by_id.get(event.event_id)
            if prior is not None:
                if prior != event or json.dumps(prior.payload, sort_keys=True) != json.dumps(
                    event.payload, sort_keys=True
                ):
                    raise ValueError(f"Conflicting redelivery for event_id '{event.event_id}'.")
                continue
            if event.seq in seen_seq:
                raise ValueError(
                    f"Duplicate sequence position {event.seq} in run '{self.case_id}'."
                )
            seen_by_id[event.event_id] = event
            seen_seq.add(event.seq)
        for event in seen_by_id.values():
            if event.parent_event_id:
                parent = seen_by_id.get(event.parent_event_id)
                if parent is None and self.complete:
                    raise ValueError("Missing causal parent in complete run.")
                if parent is not None and parent.seq >= event.seq:
                    raise ValueError("Causal parent must precede child.")
        return self

    def ordered_events(self) -> list[ReplayEvent]:
        """Return deduplicated events sorted by authoritative sequence position."""
        deduped = {event.event_id: event for event in self.events}
        return sorted(deduped.values(), key=lambda event: event.seq)

    @property
    def has_sequence_gap(self) -> bool:
        """True when deduplicated events skip any position in 1..max(seq)."""
        ordered = self.ordered_events()
        return max(event.seq for event in ordered) != len(ordered)


Verdict = Literal["pass", "fail", "inconclusive"]

_LEGACY_BUILD_KINDS: Final[dict[str, EventKind]] = {
    "passed": "build_passed",
    "failed": "build_failed",
    "claimed": "build_claimed",
}


class CheckResult(BaseModel):
    """Deterministic per-case evaluation output with explicit unknown cost."""

    model_config = _REPLAY_CONFIG

    schema_version: Literal["result/v1"] = RESULT_SCHEMA_V1
    case_id: ScopeToken
    check_id: ScopeToken
    family: ScopeToken
    policy_id: ScopeToken
    verdict: Verdict
    reason: ScopeToken
    evidence_ids: list[ScopeToken] = Field(default_factory=list)
    revisions: RevisionSet = Field(default_factory=RevisionSet)
    digest: DigestToken
    # Leave None when cost is unknown; never substitute 0.0 for missing telemetry.
    cost_usd: float | None = Field(default=None, ge=0.0)


class SuiteManifest(BaseModel):
    """Locked suite definition preventing silent case drops or policy drift in CI."""

    model_config = _REPLAY_CONFIG

    schema_version: Literal["suite/v1"] = SUITE_SCHEMA_V1
    suite_id: ScopeToken
    policy_id: ScopeToken
    grader_version: RevisionToken
    required_cases: list[ScopeToken] = Field(min_length=1, max_length=MAX_CASES_PER_SUITE)
    manifest_digest: DigestToken

    @model_validator(mode="after")
    def reject_duplicate_cases(self) -> Self:
        if len(set(self.required_cases)) != len(self.required_cases):
            raise ValueError("SuiteManifest required_cases must be unique.")
        return self


def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key '{key}'.")
        obj[key] = value
    return obj


def _reject_non_finite(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant '{token}' is not allowed.")


def _upgrade_legacy_build_v1(raw: dict[str, Any]) -> ReplayEnvelope:
    """Backward reader mapping legacy `build/v1` fixture records to `replay/v1`."""
    expected_keys = {"schema", "case", "scope", "complete", "events"}
    if set(raw) != expected_keys:
        raise ValueError("Legacy build/v1 record has unexpected or missing fields.")
    scope_id = raw["scope"]
    events_raw = raw["events"]
    if not isinstance(scope_id, str) or not isinstance(events_raw, list):
        raise ValueError("Invalid legacy build/v1 scope or events.")
    if not 1 <= len(events_raw) <= 64:
        raise ValueError("Legacy build/v1 requires 1 to 64 events.")

    scope = RunScope(
        tenant_id="legacy",
        project_id="build",
        environment="fixture",
        run_id=scope_id,
    )
    upgraded_events: list[ReplayEvent] = []
    event_keys = {"id", "seq", "scope", "kind", "revision"}
    for item in events_raw:
        if not isinstance(item, dict) or set(item) != event_keys:
            raise ValueError("Legacy build/v1 event has unexpected or missing fields.")
        if item["scope"] != scope_id:
            raise ValueError("Legacy build/v1 event scope differs from record scope.")
        raw_kind = item["kind"]
        kind = _LEGACY_BUILD_KINDS.get(raw_kind) if isinstance(raw_kind, str) else None
        if kind is None:
            raise ValueError(f"Unsupported legacy build/v1 event kind: {raw_kind!r}.")
        rev = item["revision"]
        if not isinstance(rev, str):
            raise ValueError("Legacy build/v1 revision must be a string.")
        upgraded_events.append(
            ReplayEvent(
                event_id=item["id"],
                seq=item["seq"],
                scope=scope,
                kind=kind,
                revisions=RevisionSet(agent=rev),
                payload={"revision": rev},
            )
        )
    return ReplayEnvelope(
        envelope_version=ENVELOPE_SCHEMA_V1,
        payload_version="build/v1",
        case_id=raw["case"],
        scope=scope,
        complete=raw["complete"],
        terminal_state="completed" if raw["complete"] is True else "incomplete",
        revisions=RevisionSet(),
        events=upgraded_events,
    )


def parse_replay_line(raw_line: bytes | str, *, max_bytes: int = MAX_LINE_BYTES) -> ReplayEnvelope:
    """Parse one bounded JSONL record into `ReplayEnvelope`, supporting `build/v1`."""
    data_bytes = raw_line.encode("utf-8") if isinstance(raw_line, str) else raw_line
    if not data_bytes.strip():
        raise ValueError("Empty replay record.")
    if len(data_bytes) > max_bytes:
        raise ValueError(f"Replay record exceeds {max_bytes}-byte limit.")
    try:
        parsed = json.loads(
            data_bytes.decode("utf-8"),
            object_pairs_hook=reject_duplicate_keys,
            parse_constant=_reject_non_finite,
        )
    except (UnicodeDecodeError, RecursionError) as exc:
        raise ValueError("Unreadable or overly nested JSON record.") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Replay record must be a JSON object.")

    try:
        # Reject numeric overflow (1e999) and unpaired Unicode surrogates in open payloads.
        json.dumps(parsed, allow_nan=False, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError) as exc:
        raise ValueError("Invalid JSON data.") from exc
    if "envelope_version" in parsed:
        version = parsed["envelope_version"]
        if version != ENVELOPE_SCHEMA_V1:
            raise ValueError(f"Unsupported envelope_version: {version!r}.")
        return ReplayEnvelope.model_validate(parsed)
    if parsed.get("schema") == "build/v1":
        return _upgrade_legacy_build_v1(parsed)
    raise ValueError("Unsupported or missing replay schema version.")


def export_replay_json_schema() -> dict[str, Any]:
    """Export a Draft 2020-12 JSON Schema covering replay v1 contracts."""
    _, schema = models_json_schema(
        [
            (ReplayEnvelope, "validation"),
            (CheckResult, "validation"),
            (SuiteManifest, "validation"),
        ],
        title="Agentostat Replay Contracts v1",
    )
    return {"$schema": GenerateJsonSchema.schema_dialect, **schema}
