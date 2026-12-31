"""Operator-owned configuration for the ambient agent, read from ``agentostat.toml``."""

import ipaddress
import re
import tomllib
from pathlib import Path
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from quality_engine.ambient.model import Severity


class _Config(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


def is_loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def check_endpoint(value: str) -> str:
    """Credentials and traces only travel over TLS unless the peer is this machine."""
    url = urlsplit(value)
    if url.scheme != "https" and not (url.scheme == "http" and is_loopback(url.hostname)):
        raise ValueError("Use an https URL, or http on loopback")
    if url.username or url.password or not url.hostname:
        raise ValueError("Keep credentials out of URLs")
    return value


class Source(_Config):
    """Where runs come from. ``otlp`` needs no other service."""

    kind: Literal["otlp", "phoenix", "langfuse"] = "otlp"
    project: str = "default"
    lookback_minutes: int = Field(default=10, ge=1, le=1440)
    settle_seconds: float = Field(default=5, ge=0, le=3600)
    capture_content: bool = False
    retention_days: int = Field(default=7, ge=1, le=90)


class Limits(_Config):
    """Budgets that turn a normal run into a finding. Defaults suit an interactive agent."""

    identical_tool_calls: int = Field(default=3, ge=2)
    same_tool_calls: int = Field(default=15, ge=2)
    run_seconds: float = Field(default=120, gt=0)
    model_seconds: float = Field(default=60, gt=0)
    tool_seconds: float = Field(default=30, gt=0)
    retrieval_seconds: float = Field(default=10, gt=0)
    run_tokens: int = Field(default=200_000, ge=1)
    evaluations: dict[str, float] = Field(
        default_factory=dict, description="Minimum acceptable score per evaluator name"
    )
    evaluation_maximums: dict[str, float] = Field(
        default_factory=dict, description="Maximum acceptable score, for example for toxicity"
    )

    @model_validator(mode="after")
    def check_ranges(self) -> Self:
        for name, maximum in self.evaluation_maximums.items():
            if self.evaluations.get(name, maximum) > maximum:
                raise ValueError(f"No score can satisfy both limits for {name}")
        return self


class Policy(_Config):
    """When the agent may act, and when it must stop and ask."""

    auto_apply: bool = False
    min_severity: Severity = Severity.MEDIUM
    min_occurrences: int = Field(default=2, ge=1)
    max_auto_changes_per_day: int = Field(default=3, ge=0, le=100)
    approval_hours: int = Field(default=72, ge=1, le=720)
    monitor_runs: int = Field(default=20, ge=1, le=10_000)
    auto_rollback: bool = True


class Verify(_Config):
    """The host's own check. It runs against the current and the proposed files."""

    command: tuple[str, ...] = Field(min_length=1)
    timeout_seconds: float = Field(default=300, gt=0, le=3600)


class Reload(_Config):
    """Optional command that makes the running application pick up changed files."""

    command: tuple[str, ...] = Field(min_length=1)
    timeout_seconds: float = Field(default=60, gt=0, le=600)


class Notify(_Config):
    webhook_env: str = Field(pattern=r"^[A-Z][A-Z0-9_]{0,63}$")
    min_severity: Severity = Severity.HIGH


class Model(_Config):
    """Optional OpenAI-compatible gateway used for semantic review and prompt edits."""

    base_url: str
    name: str = Field(min_length=1)
    api_key_env: str = Field(default="LITELLM_API_KEY", pattern=r"^[A-Z][A-Z0-9_]{0,63}$")
    review_rate: float = Field(default=0.0, ge=0, le=1)
    propose: bool = False
    max_calls_per_day: int = Field(default=50, ge=0, le=100_000)
    timeout_seconds: float = Field(default=60, gt=0, le=600)

    @field_validator("base_url")
    @classmethod
    def check_url(cls, value: str) -> str:
        return check_endpoint(value).rstrip("/")

    @field_validator("name")
    @classmethod
    def pinned(cls, value: str) -> str:
        if value.lower().endswith("latest"):
            raise ValueError("Pin a model version")
        return value


class Target(_Config):
    """One value or prompt the agent is allowed to change. Nothing else is editable."""

    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    file: str
    kind: Literal["number", "choice", "text"]
    fixes: tuple[str, ...] = Field(min_length=1, description="Detector names this can address")
    subject: str | None = Field(default=None, description="Only for this incident subject")
    mode: Literal["review", "auto"] = "review"
    pointer: str | None = Field(default=None, description="JSON pointer to the value")
    pattern: str | None = Field(default=None, description="Regex with one group around the value")
    minimum: float | None = None
    maximum: float | None = None
    factor: float | None = Field(default=None, gt=0)
    choices: tuple[str, ...] = ()
    guidance: str | None = Field(default=None, min_length=1, max_length=2000)

    @field_validator("file")
    @classmethod
    def relative(cls, value: str) -> str:
        parts = value.replace("\\", "/").split("/")
        if any(not p or p.startswith(".") or ":" in p for p in parts):
            raise ValueError("Use a relative path without hidden or parent segments")
        return "/".join(parts)

    @model_validator(mode="after")
    def coherent(self) -> Self:
        if self.kind == "text":
            if self.pointer or self.pattern:
                raise ValueError("A text target is the whole file")
            if self.mode == "auto":
                raise ValueError("Text changes always need a human. Use mode = 'review'")
            return self
        if bool(self.pointer) == bool(self.pattern):
            raise ValueError("Set exactly one of pointer or pattern")
        if self.pointer and not self.pointer.startswith("/"):
            raise ValueError("A JSON pointer starts with /")
        if self.pattern and re.compile(self.pattern).groups != 1:
            raise ValueError("The pattern needs exactly one group")
        if self.kind == "number":
            if self.minimum is None or self.maximum is None or not self.minimum < self.maximum:
                raise ValueError("A number needs minimum below maximum")
            if self.factor is None or self.factor == 1:
                raise ValueError("A number needs a factor above or below 1")
        elif len(set(self.choices)) < 2:
            raise ValueError("A choice needs at least two distinct choices")
        return self


class AmbientConfig(_Config):
    root: Path = Field(default=Path("."), exclude=True)
    file: Path | None = Field(default=None, exclude=True)
    state: str = ".agentostat/state.sqlite3"
    detectors: tuple[str, ...] = Field(default=(), description="Extra module:function detectors")
    disabled: tuple[str, ...] = ()
    source: Source = Source()
    limits: Limits = Limits()
    policy: Policy = Policy()
    verify: Verify | None = None
    reload: Reload | None = None
    notify: Notify | None = None
    model: Model | None = None
    target: tuple[Target, ...] = ()

    @model_validator(mode="after")
    def check(self) -> Self:
        if len({t.id for t in self.target}) != len(self.target):
            raise ValueError("Target ids must be unique")
        if self.model and self.model.review_rate and not self.source.capture_content:
            raise ValueError("Model review needs source.capture_content = true")
        if self.file and any(
            (self.root / t.file).resolve() == self.file.resolve() for t in self.target
        ):
            raise ValueError("The agent cannot edit its own policy")
        return self

    @property
    def state_path(self) -> Path:
        return self.root / self.state


def load_config(path: Path) -> AmbientConfig:
    """Read the operator's file. Paths inside it are relative to its folder."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return AmbientConfig.model_validate(
        {**data, "root": path.resolve().parent, "file": path.resolve()}
    )


STARTER = """\
# Agentostat ambient agent. Every section is optional.
# Point any OpenTelemetry app at it: OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4319

[source]
kind = "otlp"            # or "phoenix" / "langfuse" to poll an existing trace store
settle_seconds = 5       # wait this long after the last span before judging a run

[limits]
run_seconds = 120
run_tokens = 200000
# evaluations = { faithfulness = 0.7 }          # lowest acceptable score
# evaluation_maximums = { toxicity = 0.2 }      # highest acceptable score

[policy]
auto_apply = false       # true lets targets with mode = "auto" change without a human
min_occurrences = 2      # repeated evidence before proposing a fix
monitor_runs = 20        # runs to observe before calling a fix confirmed

# The check a proposed change must pass. It runs twice, on the current and proposed files.
# Your app must read its files through AGENTOSTAT_CONFIG_ROOT (see docs/ambient.md).
# [verify]
# command = ["python", "-m", "pytest", "-q", "tests/evals"]

# Only what you list here can ever be edited.
# [[target]]
# id = "max-output-tokens"
# file = "config/agent.json"
# pointer = "/max_output_tokens"
# kind = "number"
# minimum = 256
# maximum = 8192
# factor = 2
# fixes = ["truncated_output"]
# mode = "auto"
#
# [[target]]
# id = "system-prompt"
# file = "prompts/system.md"
# kind = "text"
# fixes = ["empty_retrieval", "evaluation_failed"]
"""
