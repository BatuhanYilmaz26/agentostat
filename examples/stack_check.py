"""Exercise an isolated local stack on Docker-assigned loopback ports, then remove it."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from uuid import uuid4

PORTS = {
    "postgres": 5432,
    "phoenix": 6006,
    "otel-collector": 4318,
    "litellm": 4000,
    "temporal": 7233,
}


def address(port: int) -> str:
    """Only numeric ports can vary. Test credentials never target a remote host."""
    raw = os.getenv(f"AGENTOSTAT_TEST_PORT_{port}", str(port))
    if not raw.isascii() or not raw.isdigit() or not 1 <= int(raw) <= 65535:
        raise ValueError("Invalid loopback test port")
    return f"127.0.0.1:{int(raw)}"


def mappings(rows: list[dict[str, Any]]) -> dict[str, str]:
    result = {}
    for row in rows:
        service = row["Service"]
        if service not in PORTS or row["State"] != "running":
            raise ValueError("Unexpected stack service or state")
        target = PORTS[service]
        for item in row.get("Publishers") or []:
            port = item["PublishedPort"]
            if port == 0 and not item["URL"]:
                continue
            key = f"AGENTOSTAT_TEST_PORT_{target}"
            if (
                item["URL"] != "127.0.0.1"
                or item["TargetPort"] != target
                or item["Protocol"] != "tcp"
                or type(port) is not int
                or not 1 <= port <= 65535
                or key in result
            ):
                raise ValueError("Unexpected port mapping")
            result[key] = str(port)
    if len(set(result.values())) != len(PORTS):
        raise ValueError("Missing or repeated loopback port")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full", action="store_true", help="Include the entire offline suite")
    parser.add_argument(
        "--load", action="store_true", help="Also exercise the synthetic burst harness"
    )
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    name = "agentostat-check-" + uuid4().hex[:12]
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("COMPOSE_", "AGENTOSTAT_TEST_PORT_")) and not k.endswith("_API_KEY")
    }
    env.update(
        COMPOSE_DISABLE_ENV_FILE="1", AGENTOSTAT_LOCAL_STACK="1", AGENTOSTAT_RESTORE_PROJECT=name
    )
    with tempfile.TemporaryDirectory() as work:
        blank = Path(work) / "empty.env"
        blank.touch()
        compose = [
            "docker",
            "compose",
            "--env-file",
            str(blank),
            "-p",
            name,
            "-f",
            "docker-compose.yml",
            "-f",
            "compose.test.yml",
        ]

        def command(*parts: str) -> str:
            return subprocess.run(
                [*compose, *parts],
                env=env,
                cwd=root,
                check=True,
                stdout=subprocess.PIPE,
                text=True,
                timeout=180,
            ).stdout

        if command("ps", "-aq").strip():
            raise ValueError("Stack already exists")
        print(f"Starting disposable {name}", flush=True)
        try:
            command("up", "-d", "--pull", "never", "--no-build", "--wait", "--wait-timeout", "120")
            raw = command("ps", "--format", "json")
            env.update(mappings([json.loads(line) for line in raw.splitlines() if line.strip()]))
            # A directory argument can swallow an explicit non-default filename
            # nested inside that directory during pytest collection.
            suites = ["tests" if args.full else "tests/integration"]
            if args.load:
                suites.append("tests/unit/load_replay.py")
            for suite in suites:
                code = subprocess.run(
                    [sys.executable, "-m", "pytest", "-q", "--tb=short", suite],
                    env=env,
                    cwd=root,
                    timeout=900,
                ).returncode
                if code:
                    return code
            return 0
        finally:
            command("down", "--volumes")


if __name__ == "__main__":
    raise SystemExit(main())
