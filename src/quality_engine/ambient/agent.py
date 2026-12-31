"""The ambient loop: watch, detect, propose, check, act or ask, observe, keep or undo."""

import asyncio
import os
from dataclasses import dataclass, field

import httpx

from quality_engine.ambient.config import AmbientConfig, Target, check_endpoint
from quality_engine.ambient.detectors import Finding, inspect, load_detectors, rate_increase
from quality_engine.ambient.fixes import (
    fix_digest,
    matching_targets,
    read_target,
    replace_file,
    rule_candidates,
    run_command,
    unified_diff,
    validate,
)
from quality_engine.ambient.gateway import Gateway
from quality_engine.ambient.model import Severity
from quality_engine.ambient.sources import Poller
from quality_engine.ambient.store import Conflict, Fix, Incident, Store
from quality_engine.replay.loader import canonical_digest

BASELINE_SECONDS = 7 * 86_400
# Repeated looks at growing data inflate false alarms, so each look uses a strict level.
HARM_LEVEL = 0.01
BENEFIT_LEVEL = 0.05
REVISION_RUNS = 20


@dataclass
class Tick:
    """What one pass did."""

    spans: int = 0
    runs: int = 0
    opened: list[str] = field(default_factory=list)
    proposed: list[str] = field(default_factory=list)
    applied: list[str] = field(default_factory=list)
    confirmed: list[str] = field(default_factory=list)
    rolled_back: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def quiet(self) -> bool:
        return not any((self.opened, self.proposed, self.applied, self.confirmed, self.rolled_back))


class Agent:
    def __init__(
        self,
        config: AmbientConfig,
        store: Store,
        *,
        poller: Poller | None = None,
        gateway: Gateway | None = None,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.poller = poller
        self.gateway = gateway
        self.http = http
        self.detectors = load_detectors(config)

    async def tick(self) -> Tick:
        """One pass. Each stage is isolated, so a broken source cannot stop a rollback."""
        report = Tick()
        for stage in (
            self._ingest,
            self._judge,
            self._deployments,
            self._observe,
            self._act,
            self._deliver,
        ):
            try:
                await stage(report)
            except Exception as exc:  # Keep the agent alive. The next pass retries.
                report.errors.append(f"{stage.__name__.strip('_')}: {type(exc).__name__}: {exc}")
        return report

    async def _ingest(self, report: Tick) -> None:
        if self.poller:
            report.spans = await self.poller.poll()
        self.store.prune(self.config.source.retention_days)

    async def _judge(self, report: Tick) -> None:
        pending = self.store.pending(self.config.source.settle_seconds)
        # Turns of one conversation can arrive together. Each needs the ones before it.
        for run, updated in sorted(pending, key=lambda item: item[0].started):
            findings = inspect(run, self.detectors, self.config.limits)
            if self.gateway and self.gateway.selected(run):
                findings += await self.gateway.review(run, self.store.earlier(run))
            for incident in self.store.record(run, findings, updated):
                report.opened.append(incident.id)
                self._notify("incident_opened", incident)
            report.runs += 1

    async def _deployments(self, report: Tick) -> None:
        """Compare each service's newest revision with the one before it."""
        latest: dict[tuple[str, str], list[tuple[str, int, int]]] = {}
        for row in self.store.revisions(self.store.clock() - BASELINE_SECONDS):
            latest.setdefault((row["service"], row["environment"]), []).append(
                (row["revision"], int(row["failed"]), int(row["runs"]))
            )
        for (service, environment), history in latest.items():
            if len(history) < 2:
                continue
            (old, *before), (new, *after) = history[-2:]
            if min(before[1], after[1]) < REVISION_RUNS:
                continue
            p = rate_increase((before[0], before[1]), (after[0], after[1]))
            if p >= HARM_LEVEL:
                continue
            finding = Finding(
                detector="revision_regression",
                severity=Severity.HIGH,
                subject=f"revision:{new}",
                title=f"Revision {new} fails more often than {old}",
                layer="deployment",
                evidence={
                    "before": f"{before[0]}/{before[1]}",
                    "after": f"{after[0]}/{after[1]}",
                    "p_value": round(p, 6),
                },
            )
            known = {i.subject for i in self.store.incidents()}
            incident = self.store.observe(finding, service, environment, new)
            if finding.subject not in known:
                report.opened.append(incident.id)
                self._notify("incident_opened", incident)

    # Acting

    async def _act(self, report: Tick) -> None:
        self._expire()
        policy = self.config.policy
        for incident in self.store.incidents("open"):
            needed = 1 if incident.severity == Severity.CRITICAL else policy.min_occurrences
            if (
                incident.severity.rank < policy.min_severity.rank
                or incident.occurrences < needed
                or self.store.fixes("awaiting", "applying", "applied", incident=incident.id)
            ):
                continue
            fix = await self._propose(incident)
            if fix is None:
                continue
            report.proposed.append(fix.id)
            if self._may_auto_apply(fix, incident):
                try:
                    await asyncio.to_thread(self.apply, fix, actor="agent")
                except (Conflict, OSError, ValueError) as exc:
                    report.errors.append(f"apply {fix.id}: {exc}")
                    continue
                report.applied.append(fix.id)
                self._notify("fix_applied", incident, fix)
            else:
                self._notify("approval_needed", incident, fix)

    def _target(self, identifier: str) -> Target | None:
        return next((t for t in self.config.target if t.id == identifier), None)

    def _may_auto_apply(self, fix: Fix, incident: Incident) -> bool:
        """Every condition must hold. Anything uncertain goes to a human."""
        policy, target = self.config.policy, self._target(fix.target)
        return bool(
            policy.auto_apply
            and target is not None
            and target.mode == "auto"
            and target.kind != "text"
            and fix.proposer == "rule"
            and incident.source != "model"
            and fix.validation.level in ("proven", "safe")
            and not self.store.fixes("applying", "applied")
            and self.store.auto_changes_since(self.store.clock() - 86_400)
            < policy.max_auto_changes_per_day
        )

    async def _propose(self, incident: Incident) -> Fix | None:
        """Try candidates in order and stop at the first one the host's check accepts."""
        history = [f for f in self.store.fixes(incident=incident.id) if f.status != "stale"]
        tried = {f.digest for f in history}
        for target in matching_targets(self.config, incident):
            text = read_target(self.config.root, target.file)
            options = [(*c, "rule") for c in rule_candidates(target, incident, text)]
            if target.kind == "text" and self.gateway:
                failed = [f.summary for f in history if f.target == target.id]
                if edit := await self.gateway.edit(incident, target.file, text, failed):
                    options.insert(0, (*edit, "model"))
            for after, summary, proposer in options:
                digest = fix_digest(incident.id, target.id, target.file, text, after)
                if digest in tried or after == text:
                    continue
                validation = await asyncio.to_thread(validate, self.config, target.file, after)
                now = self.store.clock()
                fix = self.store.add_fix(
                    Fix(
                        id="fix_" + canonical_digest([digest, now])[7:19],
                        incident=incident.id,
                        target=target.id,
                        file=target.file,
                        status="failed" if validation.level == "failed" else "awaiting",
                        proposer=proposer,
                        summary=summary,
                        diff=unified_diff(target.file, text, after),
                        before=text,
                        after=after,
                        digest=digest,
                        validation=validation,
                        created=now,
                    )
                )
                if fix.status == "awaiting":
                    return fix
        return None

    def apply(self, fix: Fix, *, actor: str) -> Fix:
        """Record the intent, swap the file, then record the result."""
        if fix.status != "awaiting":
            raise Conflict(f"This fix is {fix.status}")
        if read_target(self.config.root, fix.file) != fix.before:
            self.store.move_fix(fix, "stale", actor="agent", outcome="The file changed")
            raise Conflict(f"{fix.file} changed since this fix was proposed")
        fix = self.store.move_fix(fix, "applying", actor=actor)
        try:
            replace_file(self.config.root, fix.file, fix.before, fix.after)
        except BaseException:
            self.store.move_fix(fix, "stale", actor="agent", outcome="The file was not changed")
            raise
        return self._activate(fix, actor)

    def _activate(self, fix: Fix, actor: str) -> Fix:
        note = self._reload()
        return self.store.move_fix(
            fix,
            "applied",
            actor=actor,
            applied=self.store.clock(),
            outcome=note,
            incident="monitoring",
        )

    def _reload(self) -> str:
        if self.config.reload is None:
            return "Written. No reload command is configured"
        code, _ = run_command(
            self.config.reload.command, self.config.root, self.config.reload.timeout_seconds
        )
        return "Written and reloaded" if code == 0 else "Written, but the reload command failed"

    def approve(self, identifier: str, *, digest: str, reviewer: str) -> Fix:
        """A human accepts exactly the change they were shown."""
        fix = self.store.fix(identifier)
        if not reviewer.strip() or reviewer == "agent":
            raise ValueError("Name the reviewer")
        if digest != fix.digest:
            raise Conflict("The digest does not match this fix")
        if fix.created + self.config.policy.approval_hours * 3600 <= self.store.clock():
            raise Conflict("This proposal has expired")
        return self.apply(fix, actor=reviewer)

    def decline(self, identifier: str, *, reviewer: str) -> Fix:
        fix = self.store.fix(identifier)
        if fix.status != "awaiting":
            raise Conflict(f"This fix is {fix.status}")
        return self.store.move_fix(fix, "declined", actor=reviewer)

    def rollback(self, fix: Fix, *, actor: str, reason: str) -> Fix:
        """Restore the previous bytes, unless someone has edited the file since."""
        if fix.status not in ("applied", "confirmed"):
            raise Conflict(f"This fix is {fix.status}")
        if read_target(self.config.root, fix.file) != fix.before:
            replace_file(self.config.root, fix.file, fix.after, fix.before)
        self._reload()
        return self.store.move_fix(fix, "rolled_back", actor=actor, outcome=reason, incident="open")

    def _expire(self) -> None:
        cutoff = self.store.clock() - self.config.policy.approval_hours * 3600
        for fix in self.store.fixes("awaiting"):
            if fix.created <= cutoff:
                self.store.move_fix(fix, "stale", actor="agent", outcome="Approval expired")

    # Observing

    async def _observe(self, report: Tick) -> None:
        await asyncio.to_thread(self._reconcile)
        for fix in self.store.fixes("applied"):
            incident = self.store.incident(fix.incident)
            verdict, reason = self._judge_fix(fix, incident)
            if verdict == "wait":
                continue
            if verdict in ("confirm", "keep"):
                # A partial improvement stays, and the incident reopens for the next step.
                self.store.move_fix(
                    fix,
                    "confirmed",
                    actor="agent",
                    outcome=reason,
                    incident="resolved" if verdict == "confirm" else "open",
                )
                report.confirmed.append(fix.id)
                self._notify("fix_confirmed", incident, fix)
            elif self.config.policy.auto_rollback:
                try:
                    await asyncio.to_thread(self.rollback, fix, actor="agent", reason=reason)
                except Conflict:
                    self.store.move_fix(
                        fix,
                        "stale",
                        actor="agent",
                        outcome=f"{reason}. The file was edited since, so it was left alone",
                        incident="open",
                    )
                report.rolled_back.append(fix.id)
                self._notify("fix_rolled_back", incident, fix)

    def _judge_fix(self, fix: Fix, incident: Incident) -> tuple[str, str]:
        """Compare the failure rate before and after the change went live."""
        applied, now = fix.applied or 0.0, self.store.clock() + 1
        since = applied - BASELINE_SECONDS
        before = self.store.rate(incident, since, applied)
        after = self.store.rate(incident, applied, now)
        summary = f"{before[0]}/{before[1]} runs affected before, {after[0]}/{after[1]} after"
        overall = (
            self.store.failures(incident.service, incident.environment, since, applied),
            self.store.failures(incident.service, incident.environment, applied, now),
        )
        if rate_increase(before, after) < HARM_LEVEL or rate_increase(*overall) < HARM_LEVEL:
            return "undo", f"Failures increased: {summary}"
        minimum = self.config.policy.monitor_runs
        if after[1] < minimum:
            return "wait", summary
        # The same test read the other way round: did failures drop beyond chance?
        better = rate_increase(after, before) < BENEFIT_LEVEL
        if better and after[0] == 0:
            return "confirm", summary
        if after[1] < 5 * minimum:
            return "wait", summary
        if after[0] == 0:
            return "confirm", f"No recurrence, but it was too rare before to prove why: {summary}"
        if better:
            return "keep", f"The problem became rarer but did not stop: {summary}"
        return "undo", f"No measurable improvement: {summary}"

    def _reconcile(self) -> None:
        """Finish or cancel a change that a crash interrupted, based on what is on disk."""
        for fix in self.store.fixes("applying"):
            current = read_target(self.config.root, fix.file)
            if current == fix.after:
                self._activate(fix, fix.decided_by or "agent")
            else:
                self.store.move_fix(fix, "stale", actor="agent", outcome="Interrupted")

    # Telling people

    def _notify(self, event: str, incident: Incident, fix: Fix | None = None) -> None:
        """Queue identifiers and a generated title. Evidence and content stay local."""
        settings = self.config.notify
        if settings is None:
            return
        if event == "incident_opened" and incident.severity.rank < settings.min_severity.rank:
            return
        text = f"[{incident.severity.upper()}] {event.replace('_', ' ')}: {incident.title}"
        if fix:
            text += f" | {fix.summary} ({fix.id})"
        self.store.enqueue({"text": text, "event": event, "incident": incident.id})

    async def _deliver(self, _: Tick) -> None:
        url = os.environ.get(self.config.notify.webhook_env) if self.config.notify else None
        if not url or self.http is None:
            return
        check_endpoint(url)
        for identifier, body in self.store.undelivered():
            try:
                response = await self.http.post(url, json=body, timeout=10)
                ok = response.is_success
            except httpx.HTTPError:
                ok = False
            self.store.delivered(identifier, ok)
