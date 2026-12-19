"""Private host adapter for deduplicating work notifications without exporting evidence."""

import secrets
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass

from quality_engine.projection import Projection
from quality_engine.replay import canonical_digest
from quality_engine.service import Principal


@dataclass(frozen=True)
class Notice:
    key: str
    lease: str

    def message(self) -> dict[str, str]:
        """Only this minimal payload may be forwarded to the configured private sink."""
        return {
            "event": "review_requested",
            "idempotency_key": self.key,
            "path": "/reviews#" + self.key,
        }


@dataclass(frozen=True)
class Notifications:
    """One trusted host and destination per scoped projection."""

    source: Projection

    @contextmanager
    def _transaction(self) -> Iterator[tuple[sqlite3.Connection, int]]:
        with closing(self.source._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            checkpoint = db.execute(
                "SELECT head,updated FROM watermark WHERE scope=?", (self.source.boundary,)
            ).fetchone()
            if (
                not checkpoint
                or checkpoint[0] != self.source._current(db)
                or not 0 <= now - checkpoint[1] < 60
            ):
                raise ValueError("Refresh the entire review feed")
            db.execute("""
                CREATE TABLE IF NOT EXISTS notification(
                    scope TEXT, item TEXT, token TEXT, lease TEXT, expires INTEGER,
                    attempts INTEGER, delivered INTEGER,
                    PRIMARY KEY(scope,item), UNIQUE(scope,token))
            """)
            yield db, now

    def claim(self) -> Notice | None:
        """Lease one pending request for 30 seconds. Retry up to three total attempts."""
        scope = self.source.boundary
        with self._transaction() as (db, now):
            row = db.execute(
                """
                SELECT c.item FROM counts c LEFT JOIN notification n USING(scope,item)
                WHERE c.scope=? AND c.votes IN (0,1)
                  AND (n.item IS NULL OR (n.delivered=0 AND n.expires<=? AND n.attempts<3))
                ORDER BY coalesce(n.attempts,0),c.item LIMIT 1
            """,
                (scope, now),
            ).fetchone()
            if not row:
                return None
            item = row[0]
            key = canonical_digest(["review_requested/v1", scope, item])[7:]
            lease = secrets.token_hex(16)
            db.execute(
                """
                INSERT INTO notification VALUES(?,?,?,?,?,1,0)
                ON CONFLICT(scope,item) DO UPDATE SET lease=excluded.lease,
                    expires=excluded.expires,attempts=attempts+1
            """,
                (scope, item, key, lease, now + 30),
            )
            return Notice(key, lease)

    def acknowledge(self, notice: Notice) -> None:
        """Called only by the trusted dispatcher after destination confirmation."""
        with self._transaction() as (db, now):
            result = db.execute(
                """
                UPDATE notification SET delivered=1
                WHERE scope=? AND token=? AND lease=? AND (delivered=1 OR expires>?)
            """,
                (self.source.boundary, notice.key, notice.lease, now),
            )
            if result.rowcount != 1:
                raise ValueError("Stale notification lease")

    def exhausted(self) -> int:
        with self._transaction() as (db, now):
            return int(
                db.execute(
                    """
                SELECT count(*) FROM notification n JOIN counts c USING(scope,item)
                WHERE n.scope=? AND n.delivered=0 AND n.expires<=? AND n.attempts>=3
                  AND c.votes IN (0,1)
            """,
                    (self.source.boundary, now),
                ).fetchone()[0]
            )

    def resolve(self, principal: Principal, key: str) -> str:
        """Authenticated host lookup. Recheck access and workflow state before any write."""
        scope = self.source.boundary
        with self._transaction() as (db, now):
            if (
                not principal.subject
                or "review" not in principal.capabilities
                or principal.token_expiry <= now
                or canonical_digest([principal.region, *principal.partition]) != scope
            ):
                raise PermissionError("Review access required")
            row = db.execute(
                """
                SELECT n.item FROM notification n JOIN counts c USING(scope,item)
                WHERE n.scope=? AND n.token=? AND c.votes IN (0,1)
            """,
                (scope, key),
            ).fetchone()
            if not row:
                raise LookupError("Review unavailable")
            return str(row[0])
