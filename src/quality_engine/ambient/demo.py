"""A complete detect, fix, verify, observe and undo cycle on a simulated support assistant.

Nothing here calls a model or the network. The assistant is simulated, but every span, check,
file edit, approval and rollback goes through the same code a real application uses.
"""

import json
from pathlib import Path

from quality_engine.ambient.agent import Agent, Tick
from quality_engine.ambient.config import load_config
from quality_engine.ambient.sources import LocalExporter
from quality_engine.ambient.store import Store
from quality_engine.sdk import Observer

CONFIG = """\
[source]
settle_seconds = 0

[policy]
auto_apply = true
monitor_runs = 20

[verify]
command = ["python", "check.py"]

[[target]]
id = "max-output-tokens"
file = "config/agent.json"
pointer = "/max_output_tokens"
kind = "number"
minimum = 256
maximum = 4096
factor = 2
fixes = ["truncated_output"]
mode = "auto"

[[target]]
id = "tool-retries"
file = "config/agent.json"
pointer = "/tool_retries"
kind = "number"
minimum = 0
maximum = 4
factor = 2
fixes = ["operation_failed"]
subject = "tool:order_lookup"
mode = "auto"

[[target]]
id = "system-prompt"
file = "prompts/system.md"
kind = "text"
fixes = ["empty_retrieval"]
"""
SETTINGS = {"model": "demo-model-2026-01", "max_output_tokens": 256, "tool_retries": 1}
CHECK = '''\
"""The application's own regression check. Exit 0 means the files are acceptable."""

import json
import sys

from agentostat import config_path

settings = json.loads(config_path("config/agent.json").read_text(encoding="utf-8"))
prompt = config_path("prompts/system.md").read_text(encoding="utf-8")
problems = []
if "support assistant" not in prompt:
    problems.append("the assistant lost its role")
if not 256 <= settings["max_output_tokens"] <= 2048:
    problems.append("the output limit is outside the cost budget")
print("; ".join(problems) or "The settings and prompt are acceptable")
sys.exit(bool(problems))
'''
PROMPT = "You are a support assistant. Answer using the retrieved policy.\n"


def answer(observer: Observer, turn: int, scenario: str, root: Path) -> None:
    """One simulated turn whose behaviour really depends on the files being tuned."""
    settings = json.loads((root / "config/agent.json").read_text(encoding="utf-8"))
    prompt = (root / "prompts/system.md").read_text(encoding="utf-8")
    missing = scenario == "gap" and turn % 2 == 0
    with observer.run("support", conversation=f"{scenario}-{turn}"):
        if scenario == "orders":
            # The order service is overloaded, so more retries make it fail more often.
            broken = turn % 4 == 0 if settings["tool_retries"] <= 1 else turn % 8 != 0
            try:
                with observer.tool("order_lookup", {"order": turn}):
                    if broken:
                        raise TimeoutError
            except TimeoutError:
                return
        with observer.retrieval("policies") as search:
            search.documents([] if missing else ["refunds@v2"])
        if missing and "could not find it" in prompt:
            return  # The prompt now makes the assistant decline instead of guessing.
        with observer.model(settings["model"], provider="demo") as call:
            needed = 700 if scenario == "long" and turn % 3 == 0 else 120
            used = min(needed, settings["max_output_tokens"])
            call.usage(900, used)
            call.finish("length" if used < needed else "stop")


async def play(root: Path) -> int:
    """Print the story of three incidents. Returns 0 when each one ended as designed."""
    for name, text in (
        ("agentostat.toml", CONFIG),
        ("config/agent.json", json.dumps(SETTINGS, indent=2) + "\n"),
        ("prompts/system.md", PROMPT),
        ("check.py", CHECK),
    ):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline="") as out:
            out.write(text)
    config = load_config(root / "agentostat.toml")
    store = Store(config.state_path)
    agent = Agent(config, store)
    observer = Observer("support-demo", revision="r1", exporter=LocalExporter(store))

    async def live(scenario: str, turns: int) -> Tick:
        for turn in range(turns):
            answer(observer, turn, scenario, root)
        return await agent.tick()

    def tell(text: str) -> None:
        print(f"  {text}")

    print("\n1. Answers are cut off. A bounded setting may be changed without asking.")
    tick = await live("long", 30)
    fix = store.fix(tick.applied[0])
    tell(f"Found     {store.incident(fix.incident).title}")
    tell(f"Applied   {fix.summary}")
    tell(f"Because   {fix.validation.detail}")
    tick = await live("long", 30)
    while not tick.confirmed and store.fixes("awaiting", "applied"):
        tick = await live("long", 30)
    for past in reversed(store.fixes(incident=fix.incident)):
        if past.id != fix.id:
            tell(f"Applied   {past.summary}")
        tell(f"{'Undone   ' if past.status == 'rolled_back' else 'Confirmed'} {past.outcome}")
    first = store.incident(fix.incident).status == "resolved"

    print("\n2. The assistant guesses when nothing was found. Prompt edits always need a person.")
    tick = await live("gap", 30)
    fix = store.fix(tick.proposed[0])
    tell(f"Found     {store.incident(fix.incident).title}")
    tell(f"Proposed  {fix.summary}, status {fix.status}")
    for line in fix.diff.splitlines()[3:]:
        tell(f"          {line}")
    agent.approve(fix.id, digest=fix.digest, reviewer="demo-reviewer")
    tell("Approved  by demo-reviewer (simulated)")
    await live("gap", 60)
    fix = store.fix(fix.id)
    tell(f"Observed  {fix.outcome}")
    second = fix.status == "confirmed"

    print("\n3. A plausible fix makes things worse. The agent takes it back.")
    before = (root / "config/agent.json").read_bytes()
    tick = await live("orders", 40)
    fix = store.fix(tick.applied[0])
    tell(f"Found     {store.incident(fix.incident).title}")
    tell(f"Applied   {fix.summary}")
    await live("orders", 40)
    fix = store.fix(fix.id)
    tell(f"Undone    {fix.outcome}")
    third = fix.status == "rolled_back" and (root / "config/agent.json").read_bytes() == before
    observer.close()

    intact = store.verify_audit()
    print(f"\n{len(store.audit(1000))} audit entries, chain {'intact' if intact else 'BROKEN'}.")
    print(f"Look around: agentostat watch --config {root / 'agentostat.toml'}")
    return 0 if first and second and third and intact else 1
