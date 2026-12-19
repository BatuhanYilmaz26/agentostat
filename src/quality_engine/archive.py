"""Local scoped, content-addressed replay evidence and reconciled rollups."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from quality_engine.replay.engine import run_replay_suite
from quality_engine.replay.loader import canonical_digest
from quality_engine.schemas.replay import MAX_LINE_BYTES, ReplayEnvelope, parse_replay_line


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
                yield db
        finally:
            db.close()

    @property
    def scope(self) -> str:
        return canonical_digest(self.partition)

    def put(self, case: ReplayEnvelope, *, offset: int) -> str:
        body = case.model_dump_json()
        if (
            type(offset) is not int
            or offset < 1
            or case.scope.partition_key != self.partition
            or len(body.encode()) >= MAX_LINE_BYTES
            or any(e.content_class != "synthetic" or e.evidence_refs for e in case.events)
        ):
            raise ValueError("Invalid archive input")
        checked = parse_replay_line(body)
        run_replay_suite([checked])
        digest = canonical_digest(checked.model_dump(mode="json"))
        with self._open() as db:
            prior = db.execute(
                "SELECT digest,body,seq FROM evidence WHERE scope=? AND run=?",
                (self.scope, case.scope.run_id),
            ).fetchone()
            if prior:
                if prior[0] != digest or prior[1] is None or prior[2] != offset:
                    raise ValueError("Conflicting or erased run")
                return digest
            last = db.execute(
                "SELECT COALESCE(MAX(seq),0) FROM evidence WHERE scope=?", (self.scope,)
            ).fetchone()[0]
            if offset != last + 1:
                raise ValueError("Out-of-order archive offset")
            db.execute(
                "INSERT INTO evidence VALUES(?,?,?,?,?)",
                (self.scope, case.scope.run_id, offset, digest, body),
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
                "SELECT body FROM evidence WHERE scope=? AND digest=?", (self.scope, digest)
            ).fetchone()
            if not record or record[0] is None:
                raise LookupError("Evidence unavailable")
            return self._decode(digest, record[0])

    def erase(self, digest: str) -> None:
        """Leave the opaque run key and digest to prevent re-ingestion."""
        with self._open() as db:
            db.execute(
                "UPDATE evidence SET body=NULL WHERE scope=? AND digest=?", (self.scope, digest)
            )

    def rollup(self, *, through: int) -> dict[str, int]:
        counts = {"pass": 0, "fail": 0, "inconclusive": 0, "erased": 0}
        with self._open() as db:
            cursor = db.execute(
                "SELECT seq,digest,body FROM evidence WHERE scope=? AND seq<=? ORDER BY seq",
                (self.scope, through),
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
