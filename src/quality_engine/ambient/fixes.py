"""Propose, check, apply and undo bounded edits to files the operator listed as targets."""

import difflib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from quality_engine.ambient.config import AmbientConfig, Target
from quality_engine.ambient.store import Conflict, Fix, Incident, Validation
from quality_engine.replay.loader import canonical_digest

ROOT_ENV = "AGENTOSTAT_CONFIG_ROOT"
RECEIPT_ENV = "AGENTOSTAT_CONFIG_RECEIPT"
MAX_TARGET_BYTES = 256 * 1024
_OUTPUT_TAIL = 1500

# Vetted instructions for text targets. An operator can override them per target.
GUIDANCE = {
    "empty_retrieval": "If the retrieved context is empty or does not contain the answer, say "
    "that you could not find it. Do not answer from general knowledge.",
    "tool_loop": "Do not repeat a tool call with the same arguments. If a result did not help, "
    "change the arguments, use another tool, or explain what is missing.",
    "truncated_output": "Keep answers concise. Finish the most important point first.",
    "evaluation_failed": "Support every factual statement with the provided context. Leave out "
    "anything the context does not state.",
    "operation_failed": "If a tool fails, tell the user which step did not complete. Never "
    "report an action as done without a successful result.",
}
ADVICE = {
    "unapproved_action": "Block this tool behind its approval gate now. The agent never edits "
    "authorization.",
    "revision_regression": "Roll back this deployment or compare its changes with the previous "
    "revision.",
    "telemetry_gap": "Check exporter flushing, sampling and context propagation.",
    "operation_failed": "Inspect the failing operation in the sample runs. Check its schema, "
    "credentials and upstream status.",
    "evidence_check": "The agent's claim disagrees with recorded evidence. Replay the sample run.",
}


def advice(incident: Incident) -> str:
    return ADVICE.get(
        incident.detector,
        "No editable target covers this. Add a [[target]] that lists "
        f"{incident.detector!r} in fixes, or handle it in code.",
    )


def target_path(root: Path, relative: str) -> Path:
    """Resolve a target and refuse links that lead anywhere else."""
    base = root.resolve()
    path = base / relative
    if path.resolve() != path or not path.is_relative_to(base):
        raise ValueError(f"Target {relative!r} leaves the project or is a link")
    return path


def read_target(root: Path, relative: str) -> str:
    raw = target_path(root, relative).read_bytes()
    if len(raw) > MAX_TARGET_BYTES:
        raise ValueError(f"Target {relative!r} is too large to edit")
    return raw.decode("utf-8")


def _json_parent(document: Any, pointer: str) -> tuple[Any, str | int]:
    parts = [p.replace("~1", "/").replace("~0", "~") for p in pointer[1:].split("/")]
    node = document
    for part in parts[:-1]:
        node = node[int(part)] if isinstance(node, list) else node[part]
    return node, int(parts[-1]) if isinstance(node, list) else parts[-1]


def read_value(target: Target, text: str) -> str:
    """Return the current value as text."""
    if target.pointer:
        parent, key = _json_parent(json.loads(text), target.pointer)
        value = parent[key]
        return value if isinstance(value, str) else json.dumps(value)
    matches = list(re.finditer(target.pattern or "", text))
    if len(matches) != 1:
        raise ValueError(f"Target {target.id} must match exactly once, found {len(matches)}")
    return matches[0][1]


def write_value(target: Target, text: str, value: str) -> str:
    """Replace only this value and keep the rest of the file byte for byte where possible."""
    if target.pattern:
        match = next(re.finditer(target.pattern, text))
        return text[: match.start(1)] + value + text[match.end(1) :]
    document = json.loads(text)
    parent, key = _json_parent(document, target.pointer or "")
    old = parent[key]
    parent[key] = value if isinstance(old, str) else json.loads(value)
    # A unique "key": value pair can be edited in place, which keeps the diff to one line.
    encoded = re.escape(json.dumps(key)) + r"(\s*:\s*)" + re.escape(json.dumps(old))
    matches = list(re.finditer(encoded + r"(?=\s*[,}\]])", text))
    if isinstance(key, str) and len(matches) == 1:
        found = matches[0]
        new = json.dumps(key) + found[1] + json.dumps(parent[key])
        candidate = text[: found.start()] + new + text[found.end() :]
        if json.loads(candidate) == document:
            return candidate
    newline = "\r\n" if "\r\n" in text else "\n"
    return (json.dumps(document, indent=2, ensure_ascii=False) + "\n").replace("\n", newline)


def rule_candidates(target: Target, incident: Incident, text: str) -> Iterator[tuple[str, str]]:
    """Yield (new file text, summary), smallest change first."""
    if target.kind == "text":
        instruction = target.guidance or GUIDANCE.get(incident.detector)
        if instruction and instruction not in text:
            gap = "\n" if text.endswith("\n") else "\n\n"
            yield text + gap + instruction + "\n", f"Add an instruction to {target.file}"
        return
    current = read_value(target, text)
    if target.kind == "choice":
        for choice in target.choices:
            if choice != current:
                yield (
                    write_value(target, text, choice),
                    f"Change {target.id} from {current} to {choice}",
                )
        return
    if target.minimum is None or target.maximum is None or target.factor is None:
        raise ValueError("Incomplete number target")
    number = json.loads(current)
    if isinstance(number, bool) or not isinstance(number, (int, float)):
        raise ValueError(f"Target {target.id} is not a number")
    seen = {number}
    for power in (1, 2, 3):
        value = min(max(number * target.factor**power, target.minimum), target.maximum)
        value = round(value) if isinstance(number, int) else round(value, 6)
        if value not in seen:
            seen.add(value)
            yield (
                write_value(target, text, json.dumps(value)),
                f"Change {target.id} from {number} to {value}",
            )


def matching_targets(config: AmbientConfig, incident: Incident) -> list[Target]:
    return [
        t
        for t in config.target
        if incident.detector in t.fixes and t.subject in (None, incident.subject)
    ]


def fix_digest(incident: str, target: str, file: str, before: str, after: str) -> str:
    """Approval binds to this exact change, not to a fix id."""
    return canonical_digest(
        {"incident": incident, "target": target, "file": file, "before": before, "after": after}
    )


def unified_diff(file: str, before: str, after: str) -> str:
    return "".join(
        line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
        for line in difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            f"a/{file}",
            f"b/{file}",
        )
    )


def run_command(
    command: Sequence[str], cwd: Path, timeout: float, env: Mapping[str, str] | None = None
) -> tuple[int | None, str]:
    """Run an operator command without a shell. ``None`` means it did not finish."""
    program = sys.executable if command[0] == "python" else shutil.which(command[0]) or command[0]
    try:
        done = subprocess.run(
            [program, *command[1:]],
            cwd=cwd,
            env={**os.environ, **(env or {})},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return None, f"Timed out after {timeout:g} s"
    except OSError as exc:
        return None, f"Could not start: {type(exc).__name__}"
    return done.returncode, done.stdout.decode("utf-8", "replace")[-_OUTPUT_TAIL:]


def validate(config: AmbientConfig, file: str, after: str) -> Validation:
    """Run the host's check against copies of the current and proposed files.

    The live files are never touched. The receipt proves the check really loaded the proposed
    file. Without it, a passing check says nothing about the change.
    """
    if config.verify is None:
        return Validation(level="unproven", detail="No verify command is configured")
    codes: list[int | None] = []
    output, loaded = "", False
    for candidate in (False, True):
        with tempfile.TemporaryDirectory(prefix="agentostat-") as work:
            staged, receipt = Path(work) / "root", Path(work) / "receipt"
            for relative in sorted({t.file for t in config.target}):
                destination = staged / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                text = after if candidate and relative == file else None
                raw = (
                    text.encode()
                    if text is not None
                    else target_path(config.root, relative).read_bytes()
                )
                destination.write_bytes(raw)
            code, output = run_command(
                config.verify.command,
                config.root,
                config.verify.timeout_seconds,
                {ROOT_ENV: str(staged), RECEIPT_ENV: str(receipt)},
            )
            codes.append(code)
            if receipt.exists():
                loaded = file in receipt.read_text(encoding="utf-8").splitlines()
            else:
                loaded = False
    before_exit, after_exit = codes
    level, detail = "unproven", "The check passed but never loaded the proposed file"
    if after_exit != 0:
        level, detail = "failed", "The check does not pass with this change"
    elif loaded and before_exit is None:
        detail = "The check did not finish on the current files, so there is no comparison"
    elif loaded and before_exit == 0:
        level, detail = "safe", "The check passes before and after, so it shows no regression"
    elif loaded:
        level, detail = "proven", "The check fails without this change and passes with it"
    return Validation.model_validate(
        dict(
            level=level,
            detail=detail,
            before_exit=before_exit,
            after_exit=after_exit,
            output=output,
        )
    )


def replace_file(root: Path, relative: str, expected: str, content: str) -> None:
    """Swap the file atomically, only if it still holds the text the decision was based on."""
    path = target_path(root, relative)
    if read_target(root, relative) != expected:
        raise Conflict(f"{relative} changed since this fix was proposed")
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=".agentostat-")
    temporary = Path(name)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(content.encode())
            out.flush()
            os.fsync(out.fileno())
        shutil.copymode(path, temporary)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def describe(fix: Fix) -> str:
    return f"{fix.summary} ({fix.validation.level})"
