"""Synthetic host only. Separate SQLite stores simulate a worker and downstream service."""

import secrets
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from quality_engine.replay import canonical_digest
from quality_engine.schemas.replay import RunScope


@dataclass(frozen=True)
class Intent:
    tenant: str
    operation: str
    owner: str
    amount_minor: int
    currency: str
    revision: str
    project: str
    environment: str

    @property
    def partition(self) -> tuple[str, str, str]:
        return RunScope(
            tenant_id=self.tenant,
            project_id=self.project,
            environment=self.environment,
            run_id=self.operation,
        ).partition_key

    @property
    def digest(self) -> str:
        if (
            type(self.amount_minor) is not int
            or not 0 < self.amount_minor < 2**63
            or not all((self.tenant, self.operation, self.owner, self.revision))
            or self.currency not in {"USD", "EUR"}
        ):
            raise ValueError("Invalid synthetic intent")
        return canonical_digest(asdict(self))

    @property
    def key(self) -> str:
        return canonical_digest([self.partition, self.operation])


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

    def __init__(self, root: Path, *, partition: tuple[str, str, str]):
        self.partition = partition
        self.ledger = root / "intents.sqlite3"
        self.effects = root / "effects.sqlite3"
        if self.ledger.exists() != self.effects.exists():
            raise ValueError("Missing or legacy sandbox store")
        with transaction(self.ledger) as local, transaction(self.effects) as remote:
            fresh = [
                not db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone()
                for db in (local, remote)
            ]
            if all(fresh):
                pair = secrets.token_hex(16)
                for db in (local, remote):
                    db.execute("CREATE TABLE pairing(id TEXT PRIMARY KEY)")
                    db.execute("INSERT INTO pairing VALUES(?)", (pair,))
                    db.execute("PRAGMA user_version=2")
            else:
                for db, table in ((local, "outbox"), (remote, "effects")):
                    tables = {
                        r[0]
                        for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
                    }
                    if (
                        db.execute("PRAGMA user_version").fetchone() != (2,)
                        or not {"pairing", table} <= tables
                    ):
                        raise ValueError(
                            "Reconcile legacy sandbox data before switching partitions"
                        )
                rows = local.execute("SELECT id FROM pairing").fetchall()
                if len(rows) != 1 or rows != remote.execute("SELECT id FROM pairing").fetchall():
                    raise ValueError("Unpaired stores")
            local.execute(
                "CREATE TABLE IF NOT EXISTS outbox("
                "id TEXT PRIMARY KEY,digest TEXT,reviewer TEXT,expiry INTEGER,"
                "state TEXT,fence INTEGER,receipt TEXT)"
            )
            remote.execute(
                "CREATE TABLE IF NOT EXISTS effects("
                "id TEXT PRIMARY KEY,digest TEXT,amount INTEGER,receipt TEXT)"
            )

    def _check(self, intent: Intent) -> None:
        if intent.partition != self.partition:
            raise PermissionError("Wrong partition")

    def revoke(self, intent: Intent) -> None:
        """The host authenticates the revoker. Never reverse an existing effect."""
        self._check(intent)
        with transaction(self.ledger) as db, transaction(self.effects) as remote:
            if remote.execute("SELECT 1 FROM effects WHERE id=?", (intent.key,)).fetchone():
                raise ValueError("Reconciliation required")
            if (
                db.execute(
                    "UPDATE outbox SET state='revoked' WHERE id=? AND digest=? "
                    "AND state IN ('ready','sending','revoked')",
                    (intent.key, intent.digest),
                ).rowcount
                != 1
            ):
                raise ValueError("Reconciliation required")

    def approve(self, intent: Intent, *, reviewer: str, digest: str, expires: int) -> None:
        self._check(intent)
        if (
            not isinstance(reviewer, str)
            or not reviewer.strip()
            or reviewer != reviewer.strip()
            or reviewer == intent.owner
            or digest != intent.digest
            or type(expires) is not int
            or not 0 < expires < 2**63
        ):
            raise ValueError("Invalid approval")
        with transaction(self.ledger) as db:
            db.execute(
                "INSERT OR IGNORE INTO outbox VALUES(?,?,?,?,'ready',0,NULL)",
                (intent.key, digest, reviewer, expires),
            )
            if db.execute(
                "SELECT digest,reviewer,expiry FROM outbox WHERE id=? AND state!='revoked'",
                (intent.key,),
            ).fetchone() != (digest, reviewer, expires):
                raise ValueError("Conflict")

    def dispatch(
        self,
        intent: Intent,
        *,
        now: int,
        current_revision: str,
        authorized: bool,
        recheck: Callable[[Intent], tuple[int, str, bool]] | None = None,
        crash_after_commit: bool = False,
        crash_before_commit: bool = False,
    ) -> str:
        self._check(intent)
        if type(now) is not int or now < 0:
            raise ValueError("Invalid clock")
        with transaction(self.ledger) as db:
            row = db.execute(
                "SELECT digest,expiry,state,fence,receipt FROM outbox WHERE id=?", (intent.key,)
            ).fetchone()
            if (
                not row
                or row[2] == "revoked"
                or row[0] != intent.digest
                or row[1] <= now
                or current_revision != intent.revision
                or authorized is not True
            ):
                raise ValueError("Denied")
            if row[2] == "done":
                if row[4] != canonical_digest(["committed", intent.digest]):
                    raise ValueError("Invalid receipt")
                return str(row[4])
            if row[2] != "ready":
                raise ValueError("Reconciliation required")
            fence = row[3] + 1
            db.execute("UPDATE outbox SET state='sending',fence=? WHERE id=?", (fence, intent.key))
        if crash_before_commit:
            raise InterruptedError("Lost worker before send")
        # This synthetic sink shares the host's local fence lock. A network sink
        # would have to enforce its own fencing and idempotency contract.
        with transaction(self.ledger) as locked, transaction(self.effects) as remote:
            if locked.execute(
                "SELECT state,fence,digest FROM outbox WHERE id=?", (intent.key,)
            ).fetchone() != ("sending", fence, intent.digest):
                raise ValueError("Stale lease")
            if recheck is not None:
                current, revision, allowed = recheck(intent)
                if (
                    type(current) is not int
                    or current < now
                    or current >= row[1]
                    or revision != intent.revision
                    or allowed is not True
                ):
                    raise ValueError("Dispatch authorization changed")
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

    def requeue_absent(self, intent: Intent, *, fence: int) -> None:
        """Only for this synchronous sink where a locked negative lookup is authoritative."""
        self._check(intent)
        if type(fence) is not int or not 0 < fence < 2**63:
            raise ValueError("Invalid fence")
        with transaction(self.ledger) as db, transaction(self.effects) as remote:
            if remote.execute("SELECT 1 FROM effects WHERE id=?", (intent.key,)).fetchone():
                raise ValueError("Reconcile committed effect")
            if (
                db.execute(
                    "UPDATE outbox SET state='ready' WHERE id=? AND digest=? AND fence=? "
                    "AND state='sending'",
                    (intent.key, intent.digest, fence),
                ).rowcount
                != 1
            ):
                raise ValueError("Stale lease")

    def reconcile(self, intent: Intent, *, fence: int) -> str:
        self._check(intent)
        if type(fence) is not int or not 0 < fence < 2**63:
            raise ValueError("Invalid fence")
        with transaction(self.effects) as remote:
            row = remote.execute(
                "SELECT digest,receipt,amount FROM effects WHERE id=?", (intent.key,)
            ).fetchone()
        if row != (
            intent.digest,
            canonical_digest(["committed", intent.digest]),
            intent.amount_minor,
        ):
            raise ValueError("Unknown downstream outcome")
        with transaction(self.ledger) as db:
            updated = db.execute(
                "UPDATE outbox SET state='done',receipt=? "
                "WHERE id=? AND digest=? AND fence=? AND state='sending'",
                (row[1], intent.key, intent.digest, fence),
            )
            if updated.rowcount != 1 and db.execute(
                "SELECT state,receipt FROM outbox WHERE id=? AND digest=? AND fence=?",
                (intent.key, intent.digest, fence),
            ).fetchone() != ("done", row[1]):
                raise ValueError("Stale lease")
        return str(row[1])
