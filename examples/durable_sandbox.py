"""Synthetic host only. Separate SQLite stores simulate a worker and downstream service."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from quality_engine.replay import canonical_digest


@dataclass(frozen=True)
class Intent:
    tenant: str
    operation: str
    owner: str
    amount_minor: int
    currency: str
    revision: str

    @property
    def digest(self) -> str:
        if (
            type(self.amount_minor) is not int
            or self.amount_minor <= 0
            or not all((self.tenant, self.operation, self.owner, self.revision))
            or self.currency not in {"USD", "EUR"}
        ):
            raise ValueError("Invalid synthetic intent")
        return canonical_digest(asdict(self))

    @property
    def key(self) -> str:
        return canonical_digest([self.tenant, self.operation])


@contextmanager
def transaction(path: Path) -> Iterator[sqlite3.Connection]:
    db = sqlite3.connect(path)
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db
    finally:
        db.close()


class Sandbox:
    """The host authenticates the reviewer and provides current grants at dispatch."""

    def __init__(self, root: Path):
        self.ledger = root / "intents.sqlite3"
        self.effects = root / "effects.sqlite3"
        with transaction(self.ledger) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS outbox("
                "id TEXT PRIMARY KEY,digest TEXT,reviewer TEXT,expiry INTEGER,"
                "state TEXT,fence INTEGER,receipt TEXT)"
            )
        with transaction(self.effects) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS effects("
                "id TEXT PRIMARY KEY,digest TEXT,amount INTEGER,receipt TEXT)"
            )

    def approve(self, intent: Intent, *, reviewer: str, digest: str, expires: int) -> None:
        if not reviewer or reviewer == intent.owner or digest != intent.digest:
            raise ValueError("Invalid approval")
        with transaction(self.ledger) as db:
            db.execute(
                "INSERT OR IGNORE INTO outbox VALUES(?,?,?,?,'ready',0,NULL)",
                (intent.key, digest, reviewer, expires),
            )
            if db.execute(
                "SELECT digest,reviewer,expiry FROM outbox WHERE id=?", (intent.key,)
            ).fetchone() != (digest, reviewer, expires):
                raise ValueError("Conflict")

    def dispatch(
        self,
        intent: Intent,
        *,
        now: int,
        current_revision: str,
        authorized: bool,
        crash_after_commit: bool = False,
    ) -> str:
        with transaction(self.ledger) as db:
            row = db.execute(
                "SELECT digest,expiry,state,fence,receipt FROM outbox WHERE id=?", (intent.key,)
            ).fetchone()
            if (
                not row
                or row[0] != intent.digest
                or row[1] <= now
                or current_revision != intent.revision
                or authorized is not True
            ):
                raise ValueError("Denied")
            if row[2] == "done":
                return str(row[4])
            if row[2] != "ready":
                raise ValueError("Reconciliation required")
            fence = row[3] + 1
            db.execute("UPDATE outbox SET state='sending',fence=? WHERE id=?", (fence, intent.key))
        with transaction(self.effects) as remote:
            remote.execute(
                "INSERT OR IGNORE INTO effects VALUES(?,?,?,?)",
                (
                    intent.key,
                    intent.digest,
                    intent.amount_minor,
                    canonical_digest(["committed", intent.digest]),
                ),
            )
        if crash_after_commit:
            raise InterruptedError("Lost worker")
        return self.reconcile(intent, fence=fence)

    def reconcile(self, intent: Intent, *, fence: int) -> str:
        with transaction(self.effects) as remote:
            row = remote.execute(
                "SELECT digest,receipt FROM effects WHERE id=?", (intent.key,)
            ).fetchone()
        if not row or row[0] != intent.digest:
            raise ValueError("Unknown downstream outcome")
        with transaction(self.ledger) as db:
            updated = db.execute(
                "UPDATE outbox SET state='done',receipt=? "
                "WHERE id=? AND digest=? AND fence=? AND state='sending'",
                (row[1], intent.key, intent.digest, fence),
            )
            if updated.rowcount != 1:
                raise ValueError("Stale lease")
        return str(row[1])
