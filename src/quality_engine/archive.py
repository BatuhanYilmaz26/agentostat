"""Local scoped, content-addressed replay evidence and reconciled rollups."""

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from quality_engine.replay.engine import run_replay_suite
from quality_engine.replay.loader import canonical_digest
from quality_engine.schemas.replay import (
    MAX_LINE_BYTES,
    EvidenceRef,
    ReplayEnvelope,
    RevisionSet,
    parse_replay_line,
)


@dataclass(frozen=True)
class Archive:
    """One local store per trusted principal partition, with externally managed access."""

    database: Path
    partition: tuple[str, str, str]

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.database)
        try:
            with db:
                db.execute("PRAGMA secure_delete=ON")
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS evidence("
                    "scope TEXT,run TEXT,seq INTEGER,digest TEXT,body TEXT,"
                    "PRIMARY KEY(scope,run),UNIQUE(scope,seq),UNIQUE(scope,digest))"
                )
                columns = {row[1] for row in db.execute("PRAGMA table_info(evidence)")}
                if "expires_at" not in columns:
                    db.execute("ALTER TABLE evidence ADD COLUMN expires_at INTEGER")
                db.execute(
                    "CREATE INDEX IF NOT EXISTS evidence_due ON evidence(scope,expires_at) "
                    "WHERE body IS NOT NULL AND expires_at IS NOT NULL"
                )
                yield db
        finally:
            db.close()

    @property
    def scope(self) -> str:
        return canonical_digest(self.partition)

    def put(self, case: ReplayEnvelope, *, offset: int, expires_at: int | None = None) -> str:
        """A trusted caller sets an immutable Unix deadline for each new record."""
        body = case.model_dump_json()
        if (
            type(offset) is not int
            or not 1 <= offset < 2**63
            or case.scope.partition_key != self.partition
            or len(body.encode()) >= MAX_LINE_BYTES
            or any(e.content_class != "synthetic" or e.evidence_refs for e in case.events)
        ):
            raise ValueError("Invalid archive input")
        checked = parse_replay_line(body)
        run_replay_suite([checked])
        digest = canonical_digest(checked.model_dump(mode="json"))
        with self._open() as db:
            if expires_at is not None and (
                type(expires_at) is not int or not int(time.time()) < expires_at < 2**63
            ):
                raise ValueError("Invalid archive expiry")
            prior = db.execute(
                "SELECT digest,body,seq,expires_at FROM evidence WHERE scope=? AND run=?",
                (self.scope, case.scope.run_id),
            ).fetchone()
            if prior:
                if prior[0] != digest or prior[1] is None or prior[2:] != (offset, expires_at):
                    raise ValueError("Conflicting or erased run")
                self._decode(digest, prior[1])
                return digest
            last = db.execute(
                "SELECT COALESCE(MAX(seq),0) FROM evidence WHERE scope=?", (self.scope,)
            ).fetchone()[0]
            if offset != last + 1:
                raise ValueError("Out-of-order archive offset")
            db.execute(
                "INSERT INTO evidence(scope,run,seq,digest,body,expires_at) VALUES(?,?,?,?,?,?)",
                (self.scope, case.scope.run_id, offset, digest, body, expires_at),
            )
        return digest

    def _decode(self, digest: str, body: str) -> ReplayEnvelope:
        case = parse_replay_line(body)
        if (
            case.scope.partition_key != self.partition
            or canonical_digest(case.model_dump(mode="json")) != digest
        ):
            raise ValueError("Evidence integrity failure")
        return case

    def get(self, digest: str) -> ReplayEnvelope:
        with self._open() as db:
            record = db.execute(
                "SELECT body FROM evidence WHERE scope=? AND digest=? "
                "AND (expires_at IS NULL OR expires_at>?)",
                (self.scope, digest, int(time.time())),
            ).fetchone()
            if not record or record[0] is None:
                raise LookupError("Evidence unavailable")
            return self._decode(digest, record[0])

    @staticmethod
    def _reference(case: ReplayEnvelope, digest: str) -> EvidenceRef:
        if case.revisions.unknown_fields or any(
            event.revisions != case.revisions for event in case.events
        ):
            raise ValueError("Incomplete or inconsistent deployment")
        deployment = canonical_digest(case.revisions.model_dump(mode="json"))
        return EvidenceRef(
            ref_id=case.scope.run_id,
            uri=f"artifact://replay/{deployment}/{case.scope.run_id}",
            sha256=digest,
            content_class="synthetic",
        )

    def reference(self, digest: str) -> EvidenceRef:
        return self._reference(self.get(digest), digest)

    def resolve(self, ref: EvidenceRef, *, expected: RevisionSet) -> ReplayEnvelope:
        """Resolve only a canonical local reference against a trusted deployment."""
        case = self.get(ref.sha256)
        if expected != case.revisions or ref != self._reference(case, ref.sha256):
            raise LookupError("Evidence unavailable")
        return case

    def purge_expired(self, *, limit: int = 100) -> int:
        """Clear one bounded batch of due bodies. Keep the sequence and tombstones."""
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Invalid purge limit")
        with self._open() as db:
            return db.execute(
                "UPDATE evidence SET body=NULL WHERE scope=? AND seq IN "
                "(SELECT seq FROM evidence WHERE scope=? AND expires_at<=? "
                "AND body IS NOT NULL ORDER BY expires_at,seq LIMIT ?)",
                (self.scope, self.scope, int(time.time()), limit),
            ).rowcount

    def erase(self, digest: str) -> None:
        """Leave the opaque run key and digest to prevent re-ingestion."""
        with self._open() as db:
            db.execute(
                "UPDATE evidence SET body=NULL WHERE scope=? AND digest=?", (self.scope, digest)
            )

    def rollup(self, *, through: int) -> dict[str, int]:
        if type(through) is not int or not 0 <= through < 2**63:
            raise ValueError("Invalid checkpoint")
        counts = {"pass": 0, "fail": 0, "inconclusive": 0, "erased": 0}
        with self._open() as db:
            cursor = db.execute(
                "SELECT seq,digest,CASE WHEN expires_at<=? THEN NULL ELSE body END "
                "FROM evidence WHERE scope=? AND seq<=? ORDER BY seq",
                (int(time.time()), self.scope, through),
            )
            for expected, (seq, digest, body) in enumerate(cursor, 1):
                if seq != expected:
                    raise ValueError("Missing sequence")
                if body is None:
                    counts["erased"] += 1
                else:
                    report = run_replay_suite([self._decode(digest, body)])
                    counts[
                        "fail"
                        if report.failed
                        else "inconclusive"
                        if report.inconclusive
                        else "pass"
                    ] += 1
        if sum(counts.values()) != through:
            raise ValueError("Incomplete export")
        return counts
