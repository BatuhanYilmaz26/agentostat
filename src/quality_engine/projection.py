"""Pull one authorized regional review feed into an independent SQLite projection."""

import argparse
import json
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from quality_engine.replay import canonical_digest
from quality_engine.schemas.replay import DigestToken, ScopeToken, reject_duplicate_keys

Position = Annotated[int, Field(ge=0, lt=2**63)]


class Change(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    position: Position
    item: DigestToken
    action: Literal["submit", "review", "erase"]
    created: str = Field(min_length=1, max_length=64)


class Page(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    boundary: DigestToken
    after: Position
    head: Position
    changes: list[Change] = Field(max_length=100)
    digest: DigestToken


@dataclass(frozen=True)
class Projection:
    path: Path
    boundary: str

    def _open(self) -> sqlite3.Connection:
        TypeAdapter(DigestToken).validate_python(self.boundary)
        db = sqlite3.connect(self.path)
        try:
            db.execute("PRAGMA busy_timeout=5000")
            db.executescript("""
            CREATE TABLE IF NOT EXISTS watermark(
              scope TEXT PRIMARY KEY,head INTEGER,updated INTEGER);
            CREATE TABLE IF NOT EXISTS journal(
              scope TEXT,position INTEGER,item TEXT,action TEXT,fingerprint TEXT,
              PRIMARY KEY(scope,position));
            CREATE TABLE IF NOT EXISTS erasure_time(
              scope TEXT,position INTEGER,created TEXT,PRIMARY KEY(scope,position));
            CREATE TABLE IF NOT EXISTS counts(
              scope TEXT,item TEXT,votes INTEGER,PRIMARY KEY(scope,item));
            """)
        except Exception:
            db.close()
            raise
        return db

    def _current(self, db: sqlite3.Connection) -> int:
        return int(
            db.execute(
                "SELECT coalesce(max(position),0) FROM journal WHERE scope=?", (self.boundary,)
            ).fetchone()[0]
        )

    def summary(self) -> dict[str, int]:
        with closing(self._open()) as db, db:
            db.execute("BEGIN")
            row = db.execute(
                """SELECT count(*) FILTER(WHERE votes<2 AND votes>=0),
                count(*) FILTER(WHERE votes=2),count(*) FILTER(WHERE votes=-1)
                FROM counts WHERE scope=?""",
                (self.boundary,),
            ).fetchone()
            return dict(after=self._current(db), pending=row[0], reviewed=row[1], erased=row[2])

    def apply(self, raw: bytes) -> int:
        if len(raw) > 131072:
            raise ValueError("Oversized change page")
        data = json.loads(raw, object_pairs_hook=reject_duplicate_keys)
        page = Page.model_validate(data)
        if (
            page.boundary != self.boundary
            or page.head < page.after
            or page.digest != canonical_digest(page.model_dump(exclude={"digest"}))
        ):
            raise ValueError("Invalid change page")
        with closing(self._open()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = self._current(db)
            watermark = db.execute(
                "SELECT head FROM watermark WHERE scope=?", (self.boundary,)
            ).fetchone()
            if (
                page.after > current
                or page.head < current
                or (watermark and page.head < watermark[0])
            ):
                raise ValueError("Gap or stale source")
            previous = page.after
            for event in page.changes:
                point = event.position
                if not previous < point <= page.head:
                    raise ValueError("Out of order")
                previous = point
                key = self.boundary, event.item
                fingerprint = canonical_digest(event.model_dump())
                if point <= current:
                    known = db.execute(
                        "SELECT fingerprint FROM journal WHERE scope=? AND position=?",
                        (self.boundary, point),
                    ).fetchone()
                    if known != (fingerprint,):
                        raise ValueError("Conflicting redelivery")
                    continue
                if page.after != current:
                    raise ValueError("Overlapping delivery")
                if event.action == "submit":
                    db.execute("INSERT INTO counts VALUES(?,?,0)", key)
                else:
                    update = (
                        "UPDATE counts SET votes=-1 WHERE scope=? AND item=? AND votes>=0"
                        if event.action == "erase"
                        else "UPDATE counts SET votes=votes+1 WHERE scope=? "
                        "AND item=? AND votes IN(0,1)"
                    )
                    if db.execute(update, key).rowcount != 1:
                        raise ValueError("Invalid lifecycle")
                if event.action == "erase":
                    db.execute(
                        "INSERT INTO erasure_time VALUES(?,?,?)",
                        (self.boundary, point, event.created),
                    )
                db.execute(
                    "INSERT INTO journal VALUES(?,?,?,?,?)",
                    (self.boundary, point, event.item, event.action, fingerprint),
                )
            if len(page.changes) < 100 and previous != page.head:
                raise ValueError("Incomplete change page")
            if page.after == current:
                db.execute(
                    "INSERT INTO watermark VALUES(?,?,?) ON CONFLICT(scope) DO UPDATE SET "
                    "head=excluded.head,updated=excluded.updated",
                    (self.boundary, page.head, int(time.time())),
                )
            return self._current(db)

    def pull(self, client: httpx.Client, token: str) -> dict[str, int]:
        after = self.summary()["after"]
        with client.stream(
            "POST",
            "/v1/export",
            headers={"Authorization": "Bearer " + token},
            json={"after": after},
            follow_redirects=False,
        ) as response:
            if response.status_code != 200:
                raise ValueError("Feed unavailable")
            buf = bytearray()
            for chunk in response.iter_bytes():
                if len(buf) + len(chunk) > 131072:
                    raise ValueError("Oversized page")
                buf.extend(chunk)
        self.apply(bytes(buf))
        return self.summary()

    def pull_all(self, client: httpx.Client, token: str, *, max_pages: int = 100) -> dict[str, int]:
        """Drain bounded pages until the cursor stops advancing."""
        if type(max_pages) is not int or not 1 <= max_pages <= 1000:
            raise ValueError("Invalid page limit")
        before = self.summary()["after"]
        latest = self.summary()
        for _ in range(max_pages):
            latest = self.pull(client, token)
            if latest["after"] == before:
                break
            before = latest["after"]
        return latest


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("database", type=Path)
    parser.add_argument("partition", help="region/tenant/project/environment")
    args = parser.parse_args()
    parts = TypeAdapter(list[ScopeToken]).validate_python(args.partition.split("/"))
    url = httpx.URL(os.environ["AGENTOSTAT_REVIEW_ORIGIN"])
    if (
        len(parts) != 4
        or url.scheme != "https"
        or not url.host
        or url.userinfo
        or url.path != "/"
        or url.query
        or url.fragment
    ):
        parser.error("Require a private HTTPS origin and exact scope")
    store = Projection(args.database, canonical_digest(parts))
    with httpx.Client(base_url=url, timeout=12, trust_env=False) as client:
        print(json.dumps(store.pull(client, os.environ["AGENTOSTAT_EXPORT_TOKEN"])))
