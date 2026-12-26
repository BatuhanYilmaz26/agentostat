"""Argument definitions for the ambient commands. Kept light so ``agentostat replay`` is fast."""

import argparse
from pathlib import Path

COMMANDS = {
    "init",
    "demo",
    "scan",
    "watch",
    "status",
    "show",
    "approve",
    "decline",
    "rollback",
    "ignore",
}
DEFAULT_CONFIG = Path("agentostat.toml")


def add_commands(sub: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    def command(name: str, text: str) -> argparse.ArgumentParser:
        parser = sub.add_parser(name, help=text, description=text)
        if name not in ("init", "demo"):
            parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
        return parser

    init = command("init", "Write a commented agentostat.toml.")
    init.add_argument("path", type=Path, nargs="?", default=DEFAULT_CONFIG)
    demo = command("demo", "Watch the agent find, fix and undo problems in a simulated app.")
    demo.add_argument("--output", type=Path, help="New folder for the demo project.")
    scan = command("scan", "Check an OTLP JSON export once, for CI.")
    scan.add_argument("export", type=Path)
    scan.add_argument("--fail-on", choices=["low", "medium", "high", "critical"], default="high")
    scan.add_argument("--json", action="store_true", dest="as_json")
    watch = command("watch", "Receive or poll traces, act on problems and serve the console.")
    watch.add_argument("--host", default="127.0.0.1")
    watch.add_argument("--port", type=int, default=4319)
    watch.add_argument("--interval", type=float, default=10, help="Seconds between passes.")
    watch.add_argument("--once", action="store_true", help="Run one pass and exit.")
    command("status", "List changes that need a decision and open incidents.")
    show = command("show", "Show one incident or proposed change.")
    show.add_argument("id")
    for name, text in (
        ("approve", "Apply a proposed change after reviewing its diff."),
        ("decline", "Reject a proposed change."),
        ("rollback", "Undo an applied change."),
        ("ignore", "Stop acting on an incident."),
    ):
        parser = command(name, text)
        parser.add_argument("id")
        parser.add_argument("--reviewer", default=None, help="Defaults to your login name.")
        if name == "approve":
            parser.add_argument("--digest", required=True, help="Shown by the show command.")


def run(args: argparse.Namespace) -> int:
    from quality_engine.ambient.commands import run as execute

    return execute(args)
