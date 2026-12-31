"""Durable local state: distilled steps, incidents, fixes and an append-only audit chain."""

import json
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter

from quality_engine.ambient.detectors import Finding
from quality_engine.ambient.model import Run, Severity, Step, runs_from_steps
from quality_engine.replay.loader import canonical_digest

IncidentStatus = Literal["open", "monitoring", "resolved", "ignored"]
FixStatus = Literal[
    "awaiting",  # validated or unproven, needs a human
    "applying",  # recorded before the file is touched, so a crash can be reconciled
    "applied",  # live and being observed
    "confirmed",
    "rolled_back",
    "declined",
    "failed",  # the host's check rejected it
    "stale",  # the file changed underneath, or approval expired
]
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS steps(
    trace TEXT, span TEXT, body TEXT NOT NULL, PRIMARY KEY(trace, span)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS traces(
    trace TEXT PRIMARY KEY, updated REAL NOT NULL, evaluated REAL, started REAL,
    service TEXT, environment TEXT, revision TEXT, failed INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS traces_pending ON traces(evaluated, updated);
CREATE INDEX IF NOT EXISTS traces_started ON traces(service, environment, started);
CREATE TABLE IF NOT EXISTS exposure(
    trace TEXT, subject TEXT, PRIMARY KEY(trace, subject)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS threads(
    thread TEXT, trace TEXT, started REAL NOT NULL, PRIMARY KEY(thread, trace)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS threads_trace ON threads(trace);
CREATE TABLE IF NOT EXISTS reviews(
    trace TEXT PRIMARY KEY, digest TEXT NOT NULL, findings TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS incidents(
    id TEXT PRIMARY KEY, fingerprint TEXT UNIQUE NOT NULL, service TEXT NOT NULL,
    environment TEXT NOT NULL, detector TEXT NOT NULL, subject TEXT NOT NULL,
    severity TEXT NOT NULL, title TEXT NOT NULL, layer TEXT NOT NULL, source TEXT NOT NULL,
    status TEXT NOT NULL, first_seen REAL NOT NULL, last_seen REAL NOT NULL,
    revision TEXT, evidence TEXT NOT NULL, reopened INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS occurrences(
    incident TEXT, trace TEXT, span TEXT, PRIMARY KEY(incident, trace)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS fixes(
    id TEXT PRIMARY KEY, incident TEXT NOT NULL, target TEXT NOT NULL, file TEXT NOT NULL,
    status TEXT NOT NULL, proposer TEXT NOT NULL, summary TEXT NOT NULL, diff TEXT NOT NULL,
    before TEXT NOT NULL, after TEXT NOT NULL, digest TEXT NOT NULL, validation TEXT NOT NULL,
    created REAL NOT NULL, applied REAL, decided_by TEXT, outcome TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS one_live_fix_per_file
    ON fixes(file) WHERE status IN ('applying', 'applied');
CREATE TABLE IF NOT EXISTS audit(
    seq INTEGER PRIMARY KEY, at REAL NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL,
    subject TEXT NOT NULL, detail TEXT NOT NULL, hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbox(
    id INTEGER PRIMARY KEY, body TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    delivered INTEGER NOT NULL DEFAULT 0);
"""


class Incident(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    fingerprint: str
    service: str
    environment: str
    detector: str
    subject: str
    severity: Severity
    title: str
    layer: str
    source: str
    status: IncidentStatus
    first_seen: float
    last_seen: float
    revision: str | None
    evidence: dict[str, JsonValue]
    reopened: int
    occurrences: int = 0


class Validation(BaseModel):
    """What the host's own check established about a proposed change."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    level: Literal["proven", "safe", "unproven", "failed"]
    detail: str
    before_exit: int | None = None
    after_exit: int | None = None
    output: str = Field(default="", description="Bounded tail kept locally for the reviewer")


class Fix(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    incident: str
    target: str
    file: str
    status: FixStatus
    proposer: str
    summary: str
    diff: str
    before: str
    after: str
    digest: str
    validation: Validation
    created: float
    applied: float | None = None
    decided_by: str | None = None
    outcome: str | None = None


_FINDINGS = TypeAdapter(list[Finding])


class Conflict(RuntimeError):
    """The record moved on, so the requested action no longer applies."""


class Store:
    """One SQLite file per watched project. Safe for one watcher plus CLI and console use."""

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = path
        self.clock = clock
        if not path.parent.exists():
            path.parent.mkdir(parents=True)
            # Traces and proposed prompts are local working data, never something to commit.
            (path.parent / ".gitignore").write_text("*\n", encoding="utf-8")
        path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=10)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            with db:
                db.execute("INSERT OR IGNORE INTO meta VALUES('schema','1')")
                db.execute(
                    "INSERT OR IGNORE INTO meta VALUES('secret',?)", (secrets.token_hex(32),)
                )
            rows = dict(db.execute("SELECT key, value FROM meta"))
        if rows["schema"] != "1":
            raise ValueError("This state file was written by another version")
        self.secret = bytes.fromhex(rows["secret"])

    @contextmanager
    def transaction(self, *, durable: bool = True) -> Iterator[sqlite3.Connection]:
        """Telemetry can skip the disk flush: a power cut may lose the last spans, no more."""
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            if not durable:
                db.execute("PRAGMA synchronous=NORMAL")
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db

    def _query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with closing(sqlite3.connect(self.path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            return db.execute(sql, params).fetchall()

    # Runs

    def add_steps(self, steps: Iterable[Step]) -> int:
        """Store new spans. A redelivered span changes nothing, a late one reopens its run."""
        now, added = self.clock(), 0
        with self.transaction(durable=False) as db:
            for step in steps:
                body = step.model_dump_json(exclude_defaults=True)
                changed = db.execute(
                    "INSERT INTO steps VALUES(?,?,?) ON CONFLICT(trace,span) DO UPDATE "
                    "SET body=excluded.body WHERE body!=excluded.body",
                    (step.trace_id, step.span_id, body),
                ).rowcount
                if changed:
                    added += 1
                    db.execute(
                        "INSERT INTO traces(trace,updated) VALUES(?,?) ON CONFLICT(trace) "
                        "DO UPDATE SET updated=excluded.updated, evaluated=NULL",
                        (step.trace_id, now),
                    )
        return added

    def pending(self, settle: float, limit: int = 1000) -> list[tuple[Run, float]]:
        """Runs that have been quiet long enough to judge, oldest first."""
        rows = self._query(
            "SELECT trace, updated FROM traces WHERE evaluated IS NULL AND updated<=? "
            "ORDER BY updated LIMIT ?",
            (self.clock() - settle, limit),
        )
        result = []
        for row in rows:
            steps = [
                Step.model_validate_json(r["body"])
                for r in self._query("SELECT body FROM steps WHERE trace=?", (row["trace"],))
            ]
            result += [(run, float(row["updated"])) for run in runs_from_steps(steps)]
        return result

    def record(self, run: Run, findings: Sequence[Finding], updated: float) -> list[Incident]:
        """Commit one run's verdict. Returns incidents that are new or came back."""
        now, fresh = self.clock(), []
        failed = any(f.severity.rank >= Severity.HIGH.rank for f in findings)
        with self.transaction(durable=False) as db:
            current = db.execute(
                "UPDATE traces SET evaluated=?, started=?, service=?, environment=?, revision=?, "
                "failed=? WHERE trace=? AND updated=?",
                (
                    now,
                    run.started,
                    run.service,
                    run.environment,
                    run.revision,
                    failed,
                    run.trace_id,
                    updated,
                ),
            ).rowcount
            if not current:
                return []  # More spans arrived while judging. The next pass sees the whole run.
            db.execute("DELETE FROM threads WHERE trace=?", (run.trace_id,))
            if run.thread:
                db.execute(
                    "INSERT INTO threads VALUES(?,?,?)", (run.thread, run.trace_id, run.started)
                )
            db.execute("DELETE FROM exposure WHERE trace=?", (run.trace_id,))
            subjects = run.subjects | {f.subject for f in findings}
            db.executemany(
                "INSERT INTO exposure VALUES(?,?)", [(run.trace_id, s) for s in sorted(subjects)]
            )
            # A late span can overturn an earlier verdict, for example by showing a recovery.
            db.execute("DELETE FROM occurrences WHERE trace=?", (run.trace_id,))
            for finding in findings:
                identifier, is_fresh = self._observe(
                    db, finding, run.service, run.environment, run.revision, run.started
                )
                db.execute(
                    "INSERT OR IGNORE INTO occurrences VALUES(?,?,?)",
                    (identifier, run.trace_id, finding.span_id),
                )
                if is_fresh:
                    fresh.append(identifier)
        return [self.incident(identifier) for identifier in fresh]

    def earlier(self, run: Run, limit: int = 10) -> list[Run]:
        """The judged runs that came before this one in the same conversation, oldest first."""
        if run.thread is None:
            return []
        rows = self._query(
            "SELECT trace FROM threads WHERE thread=? AND started<? AND trace!=? "
            "ORDER BY started DESC LIMIT ?",
            (run.thread, run.started, run.trace_id, limit),
        )
        steps = [step for row in reversed(rows) for step in self.steps(row["trace"])]
        return runs_from_steps(steps)

    def reviewed(self, trace: str, digest: str) -> list[Finding] | None:
        """What the model said about exactly this content, if it was asked before."""
        rows = self._query(
            "SELECT findings FROM reviews WHERE trace=? AND digest=?", (trace, digest)
        )
        return _FINDINGS.validate_json(rows[0]["findings"]) if rows else None

    def save_review(self, trace: str, digest: str, findings: list[Finding]) -> None:
        with self.transaction(durable=False) as db:
            db.execute(
                "INSERT OR REPLACE INTO reviews VALUES(?,?,?)",
                (trace, digest, _FINDINGS.dump_json(findings).decode()),
            )

    def _observe(
        self,
        db: sqlite3.Connection,
        finding: Finding,
        service: str,
        environment: str,
        revision: str | None,
        started: float,
    ) -> tuple[str, bool]:
        fingerprint = finding.fingerprint(service, environment)
        now = self.clock()
        row = db.execute(
            "SELECT id, status, last_seen FROM incidents WHERE fingerprint=?", (fingerprint,)
        ).fetchone()
        evidence = json.dumps(finding.evidence, sort_keys=True)
        if row is None:
            identifier = "inc_" + fingerprint[7:19]
            db.execute(
                "INSERT INTO incidents VALUES(?,?,?,?,?,?,?,?,?,?,'open',?,?,?,?,0)",
                (
                    identifier,
                    fingerprint,
                    service,
                    environment,
                    finding.detector,
                    finding.subject,
                    finding.severity,
                    finding.title,
                    finding.layer,
                    finding.source,
                    now,
                    now,
                    revision,
                    evidence,
                ),
            )
            self._audit(db, "agent", "incident_opened", identifier, {"title": finding.title})
            return identifier, True
        identifier = str(row["id"])
        # Runs that began before a fix landed cannot count as a recurrence of it.
        returned = row["status"] == "resolved" and started > row["last_seen"]
        db.execute(
            "UPDATE incidents SET last_seen=?, title=?, evidence=?, severity=?, "
            "revision=coalesce(?,revision), status=CASE WHEN ? THEN 'open' ELSE status END, "
            "reopened=reopened+? WHERE id=?",
            (
                now if row["status"] != "resolved" or returned else row["last_seen"],
                finding.title,
                evidence,
                finding.severity,
                revision,
                returned,
                int(returned),
                identifier,
            ),
        )
        if returned:
            self._audit(db, "agent", "incident_reopened", identifier, {})
        return identifier, returned

    def observe(self, finding: Finding, service: str, environment: str, revision: str) -> Incident:
        """Record a finding about a group of runs, such as a bad deployment."""
        with self.transaction() as db:
            identifier, _ = self._observe(db, finding, service, environment, revision, self.clock())
        return self.incident(identifier)

    # Incidents

    def incidents(self, *statuses: IncidentStatus) -> list[Incident]:
        chosen = statuses or ("open", "monitoring", "resolved", "ignored")
        marks = ",".join("?" * len(chosen))
        rows = self._query(
            "SELECT i.*, (SELECT count(*) FROM occurrences o WHERE o.incident=i.id) occurrences "
            f"FROM incidents i WHERE status IN ({marks}) ORDER BY last_seen DESC",
            chosen,
        )
        items = [self._incident(row) for row in rows]
        return sorted(items, key=lambda i: -i.severity.rank)

    def incident(self, identifier: str) -> Incident:
        rows = self._query(
            "SELECT i.*, (SELECT count(*) FROM occurrences o WHERE o.incident=i.id) occurrences "
            "FROM incidents i WHERE id=?",
            (identifier,),
        )
        if not rows:
            raise LookupError(f"No incident {identifier}")
        return self._incident(rows[0])

    @staticmethod
    def _incident(row: sqlite3.Row) -> Incident:
        return Incident.model_validate({**dict(row), "evidence": json.loads(row["evidence"])})

    def set_incident(self, identifier: str, status: IncidentStatus, actor: str) -> None:
        with self.transaction() as db:
            if not db.execute(
                "UPDATE incidents SET status=? WHERE id=? AND status!=?",
                (status, identifier, status),
            ).rowcount:
                return
            self._audit(db, actor, f"incident_{status}", identifier, {})

    def sample_runs(self, incident: str, limit: int = 5) -> list[str]:
        return [
            str(row["trace"])
            for row in self._query(
                "SELECT o.trace FROM occurrences o JOIN traces t USING(trace) "
                "WHERE incident=? ORDER BY t.started DESC LIMIT ?",
                (incident, limit),
            )
        ]

    def steps(self, trace: str) -> list[Step]:
        rows = self._query("SELECT body FROM steps WHERE trace=?", (trace,))
        found = [Step.model_validate_json(row["body"]) for row in rows]
        return sorted(found, key=lambda s: (s.start_ns, s.span_id))

    # Rates

    def rate(self, incident: Incident, since: float, until: float) -> tuple[int, int]:
        """(runs with this incident, runs that exercised its subject) by run start time."""
        row = self._query(
            "SELECT count(o.trace) hits, count(*) runs FROM traces t "
            "JOIN exposure e ON e.trace=t.trace AND e.subject=? "
            "LEFT JOIN occurrences o ON o.trace=t.trace AND o.incident=? "
            "WHERE t.service=? AND t.environment=? AND t.evaluated IS NOT NULL "
            "AND t.started>=? AND t.started<?",
            (
                incident.subject,
                incident.id,
                incident.service,
                incident.environment,
                since,
                until,
            ),
        )[0]
        return int(row["hits"]), int(row["runs"])

    def timeline(self, incident: Incident, limit: int = 80) -> list[tuple[float, bool]]:
        """(start time, affected) for the latest runs that exercised the subject, oldest first."""
        rows = self._query(
            "SELECT t.started, o.trace IS NOT NULL hit FROM traces t "
            "JOIN exposure e ON e.trace=t.trace AND e.subject=? "
            "LEFT JOIN occurrences o ON o.trace=t.trace AND o.incident=? "
            "WHERE t.service=? AND t.environment=? AND t.evaluated IS NOT NULL "
            "ORDER BY t.started DESC LIMIT ?",
            (incident.subject, incident.id, incident.service, incident.environment, limit),
        )
        return [(float(row["started"]), bool(row["hit"])) for row in reversed(rows)]

    def failures(
        self, service: str, environment: str, since: float, until: float
    ) -> tuple[int, int]:
        """(runs with any high-severity finding, all runs) by run start time."""
        row = self._query(
            "SELECT coalesce(sum(failed),0) hits, count(*) runs FROM traces WHERE service=? AND "
            "environment=? AND evaluated IS NOT NULL AND started>=? AND started<?",
            (service, environment, since, until),
        )[0]
        return int(row["hits"]), int(row["runs"])

    def revisions(self, since: float) -> list[sqlite3.Row]:
        """Per deployment: revision, failed runs, total runs, first run. Oldest first."""
        return self._query(
            "SELECT service, environment, revision, sum(failed) failed, count(*) runs, "
            "min(started) first FROM traces WHERE revision IS NOT NULL AND evaluated IS NOT NULL "
            "AND started>=? GROUP BY service, environment, revision ORDER BY first",
            (since,),
        )

    def totals(self) -> dict[str, int]:
        row = self._query(
            "SELECT count(*) runs, coalesce(sum(failed),0) failed, "
            "coalesce(sum(evaluated IS NULL),0) pending FROM traces"
        )[0]
        return {key: int(row[key]) for key in ("runs", "failed", "pending")}

    # Fixes

    def add_fix(self, fix: Fix) -> Fix:
        with self.transaction() as db:
            values = fix.model_dump(exclude={"validation"})
            values["validation"] = fix.validation.model_dump_json()
            names = ",".join(values)
            marks = ",".join(f":{name}" for name in values)
            db.execute(f"INSERT INTO fixes({names}) VALUES({marks})", values)
            self._audit(
                db,
                "agent",
                f"fix_{fix.status}",
                fix.id,
                {"incident": fix.incident, "digest": fix.digest, "level": fix.validation.level},
            )
        return fix

    def fixes(self, *statuses: FixStatus, incident: str | None = None) -> list[Fix]:
        rows = self._query("SELECT * FROM fixes ORDER BY created DESC, id")
        return [
            self._fix(row)
            for row in rows
            if (not statuses or row["status"] in statuses)
            and (incident is None or row["incident"] == incident)
        ]

    def fix(self, identifier: str) -> Fix:
        rows = self._query("SELECT * FROM fixes WHERE id=?", (identifier,))
        if not rows:
            raise LookupError(f"No fix {identifier}")
        return self._fix(rows[0])

    @staticmethod
    def _fix(row: sqlite3.Row) -> Fix:
        return Fix.model_validate({**dict(row), "validation": json.loads(row["validation"])})

    def move_fix(
        self,
        fix: Fix,
        status: FixStatus,
        *,
        actor: str,
        applied: float | None = None,
        outcome: str | None = None,
        incident: IncidentStatus | None = None,
    ) -> Fix:
        """Compare-and-swap, so two reviewers or two processes cannot both act."""
        with self.transaction() as db:
            try:
                changed = db.execute(
                    "UPDATE fixes SET status=?, applied=coalesce(?,applied), "
                    "outcome=coalesce(?,outcome), decided_by=? "
                    "WHERE id=? AND status=? AND digest=?",
                    (status, applied, outcome, actor, fix.id, fix.status, fix.digest),
                ).rowcount
            except sqlite3.IntegrityError:
                raise Conflict("Another change to this file is still being observed") from None
            if not changed:
                raise Conflict("This fix was already decided or changed")
            if incident is not None:
                db.execute("UPDATE incidents SET status=? WHERE id=?", (incident, fix.incident))
            self._audit(
                db, actor, f"fix_{status}", fix.id, {"digest": fix.digest, "outcome": outcome}
            )
        return self.fix(fix.id)

    def auto_changes_since(self, since: float) -> int:
        """Counts applications, not outcomes, so a rolled back change still uses the budget."""
        return int(
            self._query(
                "SELECT count(*) n FROM audit WHERE action='fix_applying' AND actor='agent' "
                "AND at>=?",
                (since,),
            )[0]["n"]
        )

    # Audit, counters and notifications

    def _audit(
        self, db: sqlite3.Connection, actor: str, action: str, subject: str, detail: dict[str, Any]
    ) -> None:
        last = db.execute("SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
        previous = last[1] if last else ""
        seq = last[0] + 1 if last else 1
        body = json.dumps(detail, sort_keys=True)
        at = self.clock()
        chained = canonical_digest([previous, seq, at, actor, action, subject, body])
        db.execute(
            "INSERT INTO audit VALUES(?,?,?,?,?,?,?)",
            (seq, at, actor, action, subject, body, chained),
        )

    def audit(self, limit: int = 100) -> list[sqlite3.Row]:
        return self._query("SELECT * FROM audit ORDER BY seq DESC LIMIT ?", (limit,))

    def verify_audit(self) -> bool:
        """Detect edited, reordered or missing history rows. Truncating the tail is not visible."""
        previous = ""
        for index, row in enumerate(self._query("SELECT * FROM audit ORDER BY seq"), start=1):
            expected = canonical_digest(
                [previous, index, *(row[k] for k in ("at", "actor", "action", "subject", "detail"))]
            )
            if row["seq"] != index or row["hash"] != expected:
                return False
            previous = expected
        return True

    def get(self, key: str) -> str | None:
        rows = self._query("SELECT value FROM meta WHERE key=?", (key,))
        return str(rows[0]["value"]) if rows else None

    def put(self, key: str, value: str) -> None:
        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, value))

    def spend(self, name: str, limit: int) -> bool:
        """Take one unit from a daily budget before doing the work it pays for."""
        key = f"spend:{name}:{time.strftime('%Y-%m-%d', time.gmtime(self.clock()))}"
        with self.transaction() as db:
            row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            used = int(row[0]) if row else 0
            if used >= limit:
                return False
            db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, str(used + 1)))
        return True

    def enqueue(self, body: dict[str, str]) -> None:
        with self.transaction() as db:
            db.execute("INSERT INTO outbox(body) VALUES(?)", (json.dumps(body),))

    def undelivered(self, limit: int = 20) -> list[tuple[int, dict[str, str]]]:
        rows = self._query(
            "SELECT id, body FROM outbox WHERE delivered=0 AND attempts<5 ORDER BY id LIMIT ?",
            (limit,),
        )
        return [(int(row["id"]), json.loads(row["body"])) for row in rows]

    def delivered(self, identifier: int, ok: bool) -> None:
        with self.transaction() as db:
            db.execute(
                "UPDATE outbox SET attempts=attempts+1, delivered=? WHERE id=?", (ok, identifier)
            )

    def prune(self, days: int) -> None:
        """Drop old span facts. Incidents, fixes and the audit chain stay."""
        cutoff = self.clock() - days * 86_400
        with self.transaction() as db:
            for table in ("steps", "exposure", "occurrences", "threads", "reviews"):
                db.execute(
                    f"DELETE FROM {table} WHERE trace IN "
                    "(SELECT trace FROM traces WHERE updated<? AND evaluated IS NOT NULL)",
                    (cutoff,),
                )
            db.execute("DELETE FROM traces WHERE updated<? AND evaluated IS NOT NULL", (cutoff,))
