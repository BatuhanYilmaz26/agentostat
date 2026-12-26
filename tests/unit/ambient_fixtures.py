"""Builders shared by the ambient tests. All data is synthetic."""

import json
from pathlib import Path
from typing import Any

from quality_engine.ambient.config import AmbientConfig
from quality_engine.ambient.model import Evaluation, Kind, Run, Step

SECOND = 1_000_000_000
NUMBER = dict(
    id="limit",
    file="agent.json",
    kind="number",
    pointer="/max_tokens",
    minimum=100,
    maximum=800,
    factor=2,
    fixes=["truncated_output"],
    mode="auto",
)
# The check reads its files the way a host does, and rejects limits above 400.
CHECK = """
import json, os, pathlib, sys
root = pathlib.Path(os.environ["AGENTOSTAT_CONFIG_ROOT"])
with open(os.environ["AGENTOSTAT_CONFIG_RECEIPT"], "a") as out:
    out.write("agent.json\\n")
sys.exit(json.loads((root / "agent.json").read_text())["max_tokens"] > 400)
"""


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def step(name: str, kind: Kind, start: float = 0, seconds: float = 1, **extra: Any) -> Step:
    values: dict[str, Any] = dict(
        trace_id="t1",
        span_id=f"{name}-{start}",
        kind=kind,
        name=name,
        start_ns=int(start * SECOND),
        end_ns=int((start + seconds) * SECOND),
        service="app",
        environment="test",
    )
    return Step(**{**values, **extra})


def run_of(*steps: Step) -> Run:
    return Run(trace_id=steps[0].trace_id, steps=steps)


def project(root: Path, *, check: str | None = CHECK, **changes: Any) -> AmbientConfig:
    (root / "agent.json").write_text('{\n  "max_tokens": 100,\n  "other": 1\n}\n', newline="")
    (root / "prompt.md").write_text("Be helpful.\n", newline="")
    values: dict[str, Any] = {
        "root": root,
        "source": {"settle_seconds": 0},
        "policy": {"auto_apply": True, "monitor_runs": 10},
        "target": [NUMBER],
    }
    if check is not None:
        (root / "check.py").write_text(check)
        values["verify"] = {"command": ["python", "check.py"]}
    return AmbientConfig.model_validate({**values, **changes})


def truncated(trace: str, at: float, *, hit: bool = True, **extra: Any) -> Step:
    return step(
        "model-a",
        Kind.MODEL,
        at,
        trace_id=trace,
        finish=("length",) if hit else ("stop",),
        **extra,
    )


def scored(name: str, *, score: float | None = None, label: str | None = None) -> Step:
    return step("chat", Kind.MODEL, evaluations=(Evaluation(name=name, score=score, label=label),))


def limit(root: Path) -> int:
    return int(json.loads((root / "agent.json").read_text())["max_tokens"])
