"""Run with isolated standard Python on untrusted commits. Does not import the product."""

import ast
import re
import tomllib
from pathlib import Path
from typing import Any


def locked() -> dict[str, dict[str, Any]]:
    packages = tomllib.loads(Path("uv.lock").read_text(encoding="utf-8"))["package"]
    graph = {p["name"]: p for p in packages}
    if len(graph) != len(packages):
        raise ValueError("Ambiguous dependency versions need a reviewed marker-aware check")
    for p in packages:
        if p["name"] == "agentostat":
            continue
        if p["source"] != {"registry": "https://pypi.org/simple"}:
            raise ValueError("Unexpected dependency origin")
        for f in p.get("wheels", []) + ([p["sdist"]] if p.get("sdist") else []):
            if not re.fullmatch("sha256:[a-f0-9]{64}", f["hash"]) or not f["url"].startswith(
                "https://files.pythonhosted.org/"
            ):
                raise ValueError("Review artifact origin or hash")
    return graph


def main() -> None:
    graph = locked()
    project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    notice = Path("LICENSE").read_text(encoding="utf-8")
    if (
        project["project"].get("license") != "MIT"
        or project["project"].get("license-files") != ["LICENSE"]
        or not notice.startswith("MIT License\n")
        or "Permission is hereby granted" not in notice
        or "WITHOUT WARRANTY OF ANY KIND" not in notice
    ):
        raise ValueError("Missing MIT declaration or notice")
    if set(project["project"]["optional-dependencies"]) != {"server"}:
        raise ValueError("Review public extras before distribution")
    seen = set()
    pending = [("agentostat", "server")]
    while pending:
        name, extra = pending.pop()
        if (name, extra) in seen:
            continue
        seen.add((name, extra))
        node = graph[name]
        for edge in node.get("dependencies", []) + node.get("optional-dependencies", {}).get(
            extra, []
        ):
            pending.extend((edge["name"], ex) for ex in edge.get("extra", [""]))
    server = {name for name, _ in seen}
    labs = {
        "gepa",
        "pydantic-evals",
        "langgraph",
        "pydantic-ai-slim",
        "fastmcp",
        "temporalio",
        "orjson",
    }
    if server & labs or not {"asyncpg", "pyjwt", "cryptography"} <= server:
        raise ValueError("Unexpected production dependency graph")
    forbidden = {name.replace("-", "_") for name in labs} | {"pydantic_ai", "examples", "tests"}
    for path in Path("src").rglob("*.py"):
        tree = ast.parse(path.read_bytes(), filename=str(path))
        names = [
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        ]
        names.extend(
            node.module
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module and not node.level
        )
        if forbidden.intersection(name.split(".")[0] for name in names):
            raise ValueError(f"Lab import in {path}")
    print(f"Checked {len(graph) - 1} registry packages and {len(server) - 1} runtime dependencies")


if __name__ == "__main__":
    main()
