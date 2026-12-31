"""Typed-identifier storage, crosswalk, conflict log, and candidate blocking (SQLite WAL)."""
from __future__ import annotations

import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from src.identity_models import Identifier, PartyIdentity
from src.identity_normalize import parse_name


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class IdentityStore:
    """Thread-safe SQLite store with WAL mode, strict scope blocking, and conflict auditing."""

    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init()

    @contextmanager
    def _conn(self):
        c = sqlite3.connect(self.db_path, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA foreign_keys=ON")
        try:
            with c:
                yield c
        finally:
            c.close()

    def _init(self) -> None:
        with self._lock, self._conn() as c:
            c.execute(
                """CREATE TABLE IF NOT EXISTS master_identity(
                    master_id TEXT PRIMARY KEY, name TEXT, last_name TEXT, dob TEXT,
                    facility TEXT, postal_code TEXT, created_at TEXT, updated_at TEXT)"""
            )
            c.execute(
                """CREATE TABLE IF NOT EXISTS master_identifiers(
                    master_id TEXT NOT NULL, type TEXT NOT NULL, namespace TEXT NOT NULL,
                    scope TEXT NOT NULL DEFAULT '', value TEXT NOT NULL,
                    source TEXT, confidence REAL DEFAULT 1.0, created_at TEXT,
                    PRIMARY KEY(namespace, scope, value))"""
            )
            c.execute(
                """CREATE TABLE IF NOT EXISTS identity_conflicts(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    namespace TEXT NOT NULL, scope TEXT NOT NULL, value TEXT NOT NULL,
                    existing_master_id TEXT NOT NULL, attempted_master_id TEXT NOT NULL,
                    source TEXT, created_at TEXT)"""
            )
            c.execute("CREATE INDEX IF NOT EXISTS idx_mi_master ON master_identifiers(master_id)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_mident_block ON master_identity(last_name, dob)")

    def create_entity(self, ident: PartyIdentity, source: str = "ingest") -> str:
        mid = f"ME-{uuid.uuid4().hex[:16].upper()}"
        with self._lock, self._conn() as c:
            self._upsert_identity(c, mid, ident)
            self._attach(c, mid, ident, source, 1.0)
        return mid

    def _upsert_identity(self, c: sqlite3.Connection, mid: str, ident: PartyIdentity) -> None:
        last, _, _ = parse_name(ident.name)
        now = _now()
        c.execute(
            """INSERT INTO master_identity VALUES(?,?,?,?,?,?,?,?)
               ON CONFLICT(master_id) DO UPDATE SET
                 name=COALESCE(master_identity.name, excluded.name),
                 last_name=COALESCE(master_identity.last_name, excluded.last_name),
                 dob=COALESCE(master_identity.dob, excluded.dob),
                 facility=COALESCE(master_identity.facility, excluded.facility),
                 postal_code=COALESCE(master_identity.postal_code, excluded.postal_code),
                 updated_at=excluded.updated_at""",
            (mid, ident.name, last, ident.dob, ident.facility, ident.postal_code, now, now),
        )

    def _attach(
        self,
        c: sqlite3.Connection,
        mid: str,
        ident: PartyIdentity,
        source: str,
        confidence: float,
    ) -> None:
        now = _now()
        for i in ident.identifiers:
            scope = (i.scope or "").strip().upper()
            row = c.execute(
                "SELECT master_id FROM master_identifiers WHERE namespace=? AND scope=? AND value=?",
                (i.namespace, scope, i.value),
            ).fetchone()
            if row and row["master_id"] != mid:
                c.execute(
                    "INSERT INTO identity_conflicts(namespace, scope, value, existing_master_id, attempted_master_id, source, created_at) VALUES(?,?,?,?,?,?,?)",
                    (i.namespace, scope, i.value, row["master_id"], mid, source, now),
                )
                continue
            c.execute(
                "INSERT OR IGNORE INTO master_identifiers VALUES(?,?,?,?,?,?,?,?)",
                (mid, i.type, i.namespace, scope, i.value, source, confidence, now),
            )

    def attach(
        self,
        mid: str,
        ident: PartyIdentity,
        source: str = "ingest",
        confidence: float = 1.0,
    ) -> None:
        with self._lock, self._conn() as c:
            self._upsert_identity(c, mid, ident)
            self._attach(c, mid, ident, source, confidence)

    def get(self, mid: str) -> PartyIdentity | None:
        with self._lock, self._conn() as c:
            r = c.execute("SELECT * FROM master_identity WHERE master_id=?", (mid,)).fetchone()
            if not r:
                return None
            ids = [
                Identifier(x["type"], x["namespace"], x["value"], x["scope"] or None)
                for x in c.execute("SELECT * FROM master_identifiers WHERE master_id=?", (mid,))
            ]
        return PartyIdentity("patient", r["name"], r["dob"], r["facility"], r["postal_code"], ids)

    def candidates(self, ident: PartyIdentity, limit: int = 25) -> list[tuple[str, PartyIdentity]]:
        """Strict-scope blocking: scoped strong IDs OR DOB OR last name."""
        last, _, _ = parse_name(ident.name)
        mids: list[str] = []
        with self._lock, self._conn() as c:
            for i in ident.identifiers:
                scope = (i.scope or "").strip().upper()
                if not scope:
                    continue
                for r in c.execute(
                    "SELECT master_id FROM master_identifiers WHERE namespace=? AND scope=? AND value=?",
                    (i.namespace, scope, i.value),
                ):
                    mids.append(r["master_id"])
            if ident.dob:
                mids.extend(
                    r["master_id"]
                    for r in c.execute("SELECT master_id FROM master_identity WHERE dob=?", (ident.dob,))
                )
            if last:
                mids.extend(
                    r["master_id"]
                    for r in c.execute(
                        "SELECT master_id FROM master_identity WHERE last_name=?", (last,)
                    )
                )
        seen: list[str] = []
        for m in mids:
            if m not in seen:
                seen.append(m)
        out: list[tuple[str, PartyIdentity]] = []
        for m in seen[:limit]:
            g = self.get(m)
            if g:
                out.append((m, g))
        return out

    def possible_duplicates(self) -> list[dict]:
        """Detect separate master_id records sharing the same (last_name, dob)."""
        with self._lock, self._conn() as c:
            rows = c.execute(
                """SELECT last_name, dob, GROUP_CONCAT(master_id) AS ids, COUNT(*) AS cnt
                   FROM master_identity
                   WHERE last_name IS NOT NULL AND dob IS NOT NULL
                   GROUP BY last_name, dob
                   HAVING COUNT(*) > 1"""
            ).fetchall()
        return [
            {"last_name": r["last_name"], "dob": r["dob"], "master_ids": r["ids"].split(","), "count": r["cnt"]}
            for r in rows
        ]

    def conflicts(self, limit: int = 100) -> list[dict]:
        with self._lock, self._conn() as c:
            rows = c.execute(
                "SELECT namespace, scope, value, existing_master_id, attempted_master_id, source, created_at FROM identity_conflicts ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]
