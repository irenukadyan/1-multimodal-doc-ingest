"""Unified SQLite document catalog (WAL mode, thread-safe, SHA-256 idempotency, audit trail)."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path


class Catalog:
    """Ingest output contract consumed by downstream RAG and Studio monitoring."""

    def __init__(self, db_path: str | Path = "output/catalog.db"):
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
                """CREATE TABLE IF NOT EXISTS documents(
                    doc_id TEXT PRIMARY KEY,
                    file_sha256 TEXT UNIQUE,
                    source_uri TEXT,
                    file TEXT,
                    doc_type TEXT,
                    route TEXT,
                    master_id TEXT,
                    tenant_id TEXT NOT NULL DEFAULT 'default',
                    facility TEXT,
                    sensitivity TEXT NOT NULL DEFAULT 'restricted',
                    status TEXT,
                    rag_eligible INTEGER NOT NULL DEFAULT 0,
                    reason TEXT,
                    md_path TEXT,
                    sidecar_path TEXT,
                    fields TEXT,
                    flags TEXT,
                    unclear_count INTEGER NOT NULL DEFAULT 0,
                    created_at REAL,
                    updated_at REAL)"""
            )
            # Safe additive migration for existing catalog.db files
            existing_cols = {
                r["name"] for r in c.execute("PRAGMA table_info(documents)").fetchall()
            }
            for col_sql in (
                ("tenant_id", "ALTER TABLE documents ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'default'"),
                ("facility", "ALTER TABLE documents ADD COLUMN facility TEXT"),
                ("sensitivity", "ALTER TABLE documents ADD COLUMN sensitivity TEXT NOT NULL DEFAULT 'restricted'"),
            ):
                if col_sql[0] not in existing_cols:
                    c.execute(col_sql[1])
            c.execute(
                """CREATE TABLE IF NOT EXISTS audit_events(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    doc_id TEXT,
                    doc_type TEXT,
                    route TEXT,
                    master_id TEXT,
                    status TEXT,
                    rag_eligible INTEGER,
                    detail TEXT,
                    created_at REAL NOT NULL)"""
            )
            c.execute("CREATE INDEX IF NOT EXISTS idx_docs_master ON documents(master_id)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_docs_status ON documents(status)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_docs_access ON documents(tenant_id, sensitivity, facility)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_events(id DESC)")

    def find_by_hash(self, file_sha256: str) -> dict | None:
        if not file_sha256:
            return None
        with self._lock, self._conn() as c:
            r = c.execute("SELECT * FROM documents WHERE file_sha256=?", (file_sha256,)).fetchone()
        return dict(r) if r else None

    def get(self, doc_id: str) -> dict | None:
        with self._lock, self._conn() as c:
            r = c.execute("SELECT * FROM documents WHERE doc_id=?", (doc_id,)).fetchone()
        return dict(r) if r else None

    def record_event(
        self,
        event_type: str,
        *,
        doc_id: str | None = None,
        doc_type: str | None = None,
        route: str | None = None,
        master_id: str | None = None,
        status: str | None = None,
        rag_eligible: bool | None = None,
        detail: str | None = None,
    ) -> None:
        with self._lock, self._conn() as c:
            c.execute(
                """INSERT INTO audit_events(event_type, doc_id, doc_type, route, master_id, status, rag_eligible, detail, created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    event_type,
                    doc_id,
                    doc_type,
                    route,
                    master_id,
                    status,
                    None if rag_eligible is None else int(bool(rag_eligible)),
                    detail,
                    time.time(),
                ),
            )

    def add(
        self,
        doc_id: str,
        file: str,
        doc_type: str,
        master_id: str | None,
        status: str,
        fields: dict,
        *,
        file_sha256: str | None = None,
        source_uri: str | None = None,
        route: str = "",
        reason: str = "",
        md_path: str = "",
        sidecar_path: str = "",
        flags: list[str] | None = None,
        unclear_count: int = 0,
        access_labels: dict | None = None,
    ) -> tuple[bool, int]:
        """Atomically insert document if file_sha256 is new. Returns (inserted, rag_eligible)."""
        clean_mid = master_id.strip() if isinstance(master_id, str) else None
        if not clean_mid:
            clean_mid = None
        flag_list = flags or []
        blocked_hit = any(
            f.startswith(("INDIRECT_INJECTION_DETECTED", "LLM_IDENTITY_DISAGREEMENT"))
            for f in flag_list
        )
        if status == "CONFIRMED" and (not clean_mid or blocked_hit):
            status = "PENDING_HITL"
        eligible = 1 if (status == "CONFIRMED" and clean_mid and not blocked_hit) else 0
        labels = access_labels or {}
        tenant_id = str(labels.get("tenant_id") or "default").strip() or "default"
        facility = labels.get("facility") or (fields or {}).get("facility")
        sensitivity = str(labels.get("sensitivity") or "restricted").strip() or "restricted"
        now = time.time()

        with self._lock, self._conn() as c:
            if file_sha256:
                existing = c.execute(
                    "SELECT rag_eligible FROM documents WHERE file_sha256=?",
                    (file_sha256,),
                ).fetchone()
                if existing:
                    return False, int(existing["rag_eligible"])
            c.execute(
                """INSERT INTO documents(
                    doc_id, file_sha256, source_uri, file, doc_type, route, master_id,
                    tenant_id, facility, sensitivity,
                    status, rag_eligible, reason, md_path, sidecar_path, fields, flags,
                    unclear_count, created_at, updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    doc_id,
                    file_sha256,
                    source_uri or file,
                    file,
                    doc_type,
                    route,
                    clean_mid,
                    tenant_id,
                    facility,
                    sensitivity,
                    status,
                    eligible,
                    reason,
                    md_path,
                    sidecar_path,
                    json.dumps(fields or {}),
                    json.dumps(flag_list),
                    int(unclear_count),
                    now,
                    now,
                ),
            )
            ev_type = "document.confirmed" if eligible else "document.quarantined"
            c.execute(
                """INSERT INTO audit_events(event_type, doc_id, doc_type, route, master_id, status, rag_eligible, detail, created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (ev_type, doc_id, doc_type, route, clean_mid, status, eligible, reason, now),
            )
        return True, eligible

    def manifest(self, master_id: str) -> list[dict]:
        with self._lock, self._conn() as c:
            rows = c.execute(
                """SELECT doc_id, file, doc_type, route, master_id, tenant_id, facility, sensitivity,
                          status, rag_eligible, md_path, sidecar_path
                   FROM documents WHERE master_id=? ORDER BY created_at""",
                (master_id,),
            ).fetchall()
        return [
            {
                "doc_id": r["doc_id"],
                "file": r["file"],
                "doc_type": r["doc_type"],
                "route": r["route"],
                "master_id": r["master_id"],
                "tenant_id": r["tenant_id"],
                "facility": r["facility"],
                "sensitivity": r["sensitivity"],
                "status": r["status"],
                "rag_eligible": bool(r["rag_eligible"]),
                "md_path": r["md_path"],
                "sidecar_path": r["sidecar_path"],
            }
            for r in rows
        ]

    def hitl_queue(self) -> list[dict]:
        with self._lock, self._conn() as c:
            rows = c.execute(
                """SELECT doc_id, file, doc_type, route, master_id, status, reason, flags
                   FROM documents WHERE status='PENDING_HITL' ORDER BY created_at"""
            ).fetchall()
        return [
            {
                "doc_id": r["doc_id"],
                "file": r["file"],
                "doc_type": r["doc_type"],
                "route": r["route"],
                "master_id": r["master_id"],
                "status": r["status"],
                "reason": r["reason"],
                "flags": json.loads(r["flags"] or "[]"),
            }
            for r in rows
        ]

    def resolve_hitl(self, doc_id: str, master_id: str | None, approve: bool = True, reviewer: str = "") -> dict:
        if not isinstance(approve, bool):
            raise ValueError("approve must be boolean")
        clean_mid = master_id.strip() if isinstance(master_id, str) else ""
        if approve and not clean_mid:
            raise ValueError("approve requires non-empty master_id")
        status = "CONFIRMED" if approve else "REJECTED"
        stored_mid = clean_mid if approve else None
        eligible = 1 if (approve and clean_mid) else 0
        now = time.time()

        with self._lock, self._conn() as c:
            cur = c.execute(
                "UPDATE documents SET master_id=?, status=?, rag_eligible=?, updated_at=? WHERE doc_id=?",
                (stored_mid, status, eligible, now, doc_id),
            )
            if cur.rowcount == 0:
                raise KeyError(f"unknown doc_id {doc_id!r}")
            ev_type = "document.hitl_resolved" if approve else "document.rejected"
            c.execute(
                """INSERT INTO audit_events(event_type, doc_id, master_id, status, rag_eligible, detail, created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (ev_type, doc_id, stored_mid, status, eligible, f"reviewer={reviewer}" if reviewer else "", now),
            )
        return {"doc_id": doc_id, "master_id": stored_mid, "status": status, "rag_eligible": bool(eligible)}

    def all_fields(self) -> list[tuple[str, dict]]:
        with self._lock, self._conn() as c:
            rows = c.execute("SELECT doc_type, fields FROM documents").fetchall()
        return [(r["doc_type"], json.loads(r["fields"] or "{}")) for r in rows]

    def audit_trail(self, limit: int = 100) -> list[dict]:
        with self._lock, self._conn() as c:
            rows = c.execute(
                """SELECT event_type, doc_id, doc_type, route, master_id, status, rag_eligible, detail, created_at
                   FROM audit_events ORDER BY id DESC LIMIT ?""",
                (max(1, min(int(limit), 1000)),),
            ).fetchall()
        return [
            {
                "event_type": r["event_type"],
                "doc_id": r["doc_id"],
                "doc_type": r["doc_type"],
                "route": r["route"],
                "master_id": r["master_id"],
                "status": r["status"],
                "rag_eligible": None if r["rag_eligible"] is None else bool(r["rag_eligible"]),
                "detail": r["detail"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def summary_counts(self) -> dict:
        with self._lock, self._conn() as c:
            total = c.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            by_status = {
                r["status"]: r["cnt"]
                for r in c.execute("SELECT status, COUNT(*) AS cnt FROM documents GROUP BY status")
            }
            by_route = {
                r["route"]: r["cnt"]
                for r in c.execute("SELECT route, COUNT(*) AS cnt FROM documents GROUP BY route")
            }
            hitl_pending = c.execute(
                "SELECT COUNT(*) FROM documents WHERE status='PENDING_HITL'"
            ).fetchone()[0]
            rag_eligible = c.execute(
                "SELECT COUNT(*) FROM documents WHERE rag_eligible=1"
            ).fetchone()[0]
        return {
            "documents": total,
            "rag_eligible": rag_eligible,
            "by_status": by_status,
            "by_route": by_route,
            "hitl_pending": hitl_pending,
        }
