"""Ambient command implementations."""

import argparse
import asyncio
import getpass
import json
import logging
import secrets
import sys
import tempfile
from pathlib import Path

import httpx
from pydantic import ValidationError

from quality_engine.ambient.agent import Agent
from quality_engine.ambient.cli import DEFAULT_CONFIG
from quality_engine.ambient.config import STARTER, AmbientConfig, is_loopback, load_config
from quality_engine.ambient.detectors import inspect, load_detectors
from quality_engine.ambient.fixes import advice
from quality_engine.ambient.gateway import Gateway
from quality_engine.ambient.model import Severity, distill, runs_from_steps
from quality_engine.ambient.otlp import decode_file
from quality_engine.ambient.sources import Poller, open_source
from quality_engine.ambient.store import Conflict, Store
from quality_engine.telemetry.store import TelemetryStoreError

MAX_EXPORT = 64 * 1024 * 1024


def _config(path: Path) -> AmbientConfig:
    if path.exists():
        return load_config(path)
    if path != DEFAULT_CONFIG:
        raise FileNotFoundError(f"No configuration at {path}")
    return AmbientConfig(root=Path.cwd())


def _existing(config: AmbientConfig) -> Store:
    if not config.state_path.exists():
        raise LookupError("Nothing recorded yet. Start with: agentostat watch")
    return Store(config.state_path)


def scan(args: argparse.Namespace) -> int:
    """Exit 1 when any finding reaches --fail-on. Nothing is stored or changed."""
    config = _config(args.config)
    with args.export.open("rb") as source:
        raw = source.read(MAX_EXPORT + 1)
    if len(raw) > MAX_EXPORT:
        raise ValueError("The export is larger than 64 MiB")
    secret = secrets.token_bytes(32)
    runs = runs_from_steps([distill(span, secret=secret) for span in decode_file(raw)])
    if not runs:
        raise ValueError("The export contains no spans")
    detectors = load_detectors(config)
    results = [(run, finding) for run in runs for finding in inspect(run, detectors, config.limits)]
    floor = Severity(args.fail_on).rank
    blocking = sum(finding.severity.rank >= floor for _, finding in results)
    if args.as_json:
        rows = [{"trace": run.trace_id, **f.model_dump(mode="json")} for run, f in results]
        print(json.dumps({"runs": len(runs), "blocking": blocking, "findings": rows}, indent=2))
    else:
        for run, finding in sorted(results, key=lambda item: -item[1].severity.rank):
            print(f"{finding.severity:9}{finding.detector:20}{run.trace_id[:12]}  {finding.title}")
        print(f"{len(runs)} runs, {len(results)} findings, {blocking} at {args.fail_on} or above")
    return int(blocking > 0)


async def _watch(args: argparse.Namespace) -> int:
    import uvicorn

    from quality_engine.ambient.server import create_ambient_app, ingest_token_from_env

    config = _config(args.config)
    store = Store(config.state_path)
    ingest = ingest_token_from_env()
    if not is_loopback(args.host) and ingest is None:
        raise ValueError("Set AGENTOSTAT_INGEST_TOKEN before listening beyond this machine")
    adapter = None if config.source.kind == "otlp" else open_source(config)
    gateway = Gateway(config, store) if config.model else None
    try:
        async with httpx.AsyncClient() as http:
            agent = Agent(
                config,
                store,
                poller=Poller(config, store, adapter) if adapter else None,
                gateway=gateway,
                http=http,
            )
            if args.once:
                report = await agent.tick()
                for error in report.errors:
                    print(error, file=sys.stderr)
                print(
                    f"{report.runs} runs checked, {len(report.opened)} new incidents, "
                    f"{len(report.proposed)} proposed, {len(report.applied)} applied, "
                    f"{len(report.rolled_back)} undone"
                )
                return 2 if report.errors else 0
            token = secrets.token_urlsafe(24)
            app = create_ambient_app(
                agent,
                token=token,
                interval=args.interval,
                ingest_token=ingest,
                reviewer=getpass.getuser(),
                hosts=frozenset({"127.0.0.1", "localhost", "[::1]", args.host}),
            )
            logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
            logging.getLogger("httpx").setLevel(logging.WARNING)
            address = f"http://{args.host}:{args.port}"
            print(f"Console        {address}/?token={token}")
            if config.source.kind == "otlp":
                print(f"Send traces    OTEL_EXPORTER_OTLP_ENDPOINT={address}")
            print(f"May change     {len(config.target)} targets, auto_apply is ", end="")
            print("on" if config.policy.auto_apply else "off", flush=True)
            server = uvicorn.Server(
                uvicorn.Config(
                    app, host=args.host, port=args.port, access_log=False, log_level="warning"
                )
            )
            await server.serve()
            return 0
    finally:
        if adapter:
            await adapter.aclose()
        if gateway:
            await gateway.aclose()


def _runs(number: int) -> str:
    return f"{number} run" if number == 1 else f"{number} runs"


def status(config: AmbientConfig) -> int:
    store = _existing(config)
    totals = store.totals()
    print(f"{_runs(totals['runs'])}, {totals['failed']} with a serious problem")
    for fix in store.fixes("awaiting"):
        print(f"decide    {fix.id}  {fix.summary} ({fix.validation.level})")
    for incident in store.incidents("open", "monitoring"):
        state = "" if incident.status == "open" else " (observing a fix)"
        print(
            f"{incident.severity:9} {incident.id}  {incident.title}, "
            f"{_runs(incident.occurrences)}{state}"
        )
    return 0


def show(config: AmbientConfig, identifier: str) -> int:
    store = _existing(config)
    if identifier.startswith("fix_"):
        fix = store.fix(identifier)
        print(f"{fix.summary}\nStatus: {fix.status}\nCheck:  {fix.validation.detail}\n")
        print(fix.diff)
        if fix.outcome:
            print(fix.outcome)
        if fix.status == "awaiting":
            print(f"agentostat approve {fix.id} --digest {fix.digest}")
        return 0
    incident = store.incident(identifier)
    print(f"{incident.title}\n{incident.severity}, {incident.status}, {incident.layer}")
    print(f"{_runs(incident.occurrences)} of {incident.service} ({incident.environment})")
    print(f"Evidence: {json.dumps(incident.evidence)}")
    print(f"Sample traces: {', '.join(store.sample_runs(incident.id)) or 'expired'}")
    fixes = store.fixes(incident=incident.id)
    for fix in fixes:
        print(f"{fix.id}  {fix.status:11} {fix.summary}")
    if not fixes:
        print(advice(incident))
    return 0


def decide(args: argparse.Namespace) -> int:
    config = _config(args.config)
    store = _existing(config)
    agent = Agent(config, store)
    reviewer = args.reviewer or getpass.getuser()
    if args.command == "ignore":
        store.set_incident(store.incident(args.id).id, "ignored", reviewer)
        print(f"{args.id} is ignored")
        return 0
    if args.command == "approve":
        fix = agent.approve(args.id, digest=args.digest, reviewer=reviewer)
    elif args.command == "decline":
        fix = agent.decline(args.id, reviewer=reviewer)
    else:
        fix = agent.rollback(store.fix(args.id), actor=reviewer, reason="Undone by a reviewer")
    print(f"{fix.id} is {fix.status.replace('_', ' ')}. {fix.outcome or ''}".rstrip())
    return 0


def run(args: argparse.Namespace) -> int:
    try:
        if args.command == "init":
            with args.path.open("x", encoding="utf-8") as out:
                out.write(STARTER)
            print(f"Wrote {args.path}. Next: agentostat watch")
            return 0
        if args.command == "demo":
            from quality_engine.ambient.demo import play

            root = args.output or Path(tempfile.mkdtemp(prefix="agentostat-demo-"))
            return asyncio.run(play(root.resolve()))
        if args.command == "scan":
            return scan(args)
        if args.command == "watch":
            return asyncio.run(_watch(args))
        if args.command == "status":
            return status(_config(args.config))
        if args.command == "show":
            return show(_config(args.config), args.id)
        return decide(args)
    except KeyboardInterrupt:
        return 0
    except ValidationError as exc:
        for error in exc.errors(include_input=False, include_url=False):
            place = ".".join(map(str, error["loc"])) or "configuration"
            print(f"{place}: {error['msg']}", file=sys.stderr)
        return 2
    except FileExistsError as exc:
        print(f"{exc.filename} already exists. Nothing was changed.", file=sys.stderr)
        return 2
    except (Conflict, LookupError, ValueError, OSError, TelemetryStoreError, ImportError) as exc:
        print(str(exc) or type(exc).__name__, file=sys.stderr)
        return 2
