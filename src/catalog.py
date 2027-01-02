"""Unified SQLite document catalog (WAL mode, thread-safe, SHA-256 idempotency, audit trail)."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from src.versioning import is_within_retention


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
                    logical_doc_id TEXT,
                    version_num INTEGER NOT NULL DEFAULT 1,
                    effective_year INTEGER,
                    effective_date TEXT,
                    expiration_date TEXT,
                    source_version TEXT,
                    source_version_rank REAL NOT NULL DEFAULT 0.0,
                    source_mtime REAL,
                    lifecycle_status TEXT NOT NULL DEFAULT 'ACTIVE',
                    is_latest INTEGER NOT NULL DEFAULT 1,
                    superseded_by_doc_id TEXT,
                    hierarchy_meta TEXT,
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
                ("logical_doc_id", "ALTER TABLE documents ADD COLUMN logical_doc_id TEXT"),
                ("version_num", "ALTER TABLE documents ADD COLUMN version_num INTEGER NOT NULL DEFAULT 1"),
                ("effective_year", "ALTER TABLE documents ADD COLUMN effective_year INTEGER"),
                ("effective_date", "ALTER TABLE documents ADD COLUMN effective_date TEXT"),
                ("expiration_date", "ALTER TABLE documents ADD COLUMN expiration_date TEXT"),
                ("source_version", "ALTER TABLE documents ADD COLUMN source_version TEXT"),
                ("source_version_rank", "ALTER TABLE documents ADD COLUMN source_version_rank REAL NOT NULL DEFAULT 0.0"),
                ("source_mtime", "ALTER TABLE documents ADD COLUMN source_mtime REAL"),
                ("lifecycle_status", "ALTER TABLE documents ADD COLUMN lifecycle_status TEXT NOT NULL DEFAULT 'ACTIVE'"),
                ("is_latest", "ALTER TABLE documents ADD COLUMN is_latest INTEGER NOT NULL DEFAULT 1"),
                ("superseded_by_doc_id", "ALTER TABLE documents ADD COLUMN superseded_by_doc_id TEXT"),
                ("hierarchy_meta", "ALTER TABLE documents ADD COLUMN hierarchy_meta TEXT"),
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
            c.execute("CREATE INDEX IF NOT EXISTS idx_docs_logical ON documents(logical_doc_id, is_latest)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_docs_lifecycle ON documents(lifecycle_status, effective_year)")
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
        versioning: dict | None = None,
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
        v = dict(versioning or {})
        lifecycle_status = str(v.get("lifecycle_status") or "ACTIVE")
        eligible = 1 if (status == "CONFIRMED" and clean_mid and not blocked_hit and lifecycle_status != "ARCHIVED") else 0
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
                    unclear_count, logical_doc_id, version_num, effective_year, effective_date,
                    expiration_date, source_version, source_version_rank, source_mtime,
                    lifecycle_status, is_latest, superseded_by_doc_id,
                    hierarchy_meta, created_at, updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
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
                    v.get("logical_doc_id"),
                    int(v.get("version_num", 1)),
                    v.get("effective_year"),
                    v.get("effective_date"),
                    v.get("expiration_date"),
                    v.get("source_version"),
                    float(v.get("source_version_rank") or 0.0),
                    v.get("source_mtime"),
                    lifecycle_status,
                    1 if v.get("is_latest", True) else 0,
                    v.get("superseded_by_doc_id"),
                    json.dumps(v.get("hierarchy") or {}),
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

    def reconcile_versions(
        self,
        logical_doc_id: str,
        *,
        retention_years: int | None = 5,
        max_superseded_versions: int | None = None,
        reference_year: int | None = None,
        keep_superseded_rag_eligible: bool = True,
    ) -> list[dict]:
        """Order all CONFIRMED versions in a logical_doc_id group using multi-signal precedence:
        1. Full effective_date (YYYY-MM-DD) or effective_year ('YYYY-00-00')
        2. Explicit/filename source_version_rank (e.g., v2.1 > v2.0 > v1.0, rev3 > rev2)
        3. Source file modified timestamp (source_mtime from local/S3/SharePoint)
        4. Ingestion created_at timestamp + doc_id tie-breaker

        Marks newest ACTIVE (is_latest=1), older versions within retention_years AND
        max_superseded_versions as SUPERSEDED, and older ones ARCHIVED (rag_eligible=0).
        """
        if not logical_doc_id:
            return []
        now = time.time()
        changed: list[dict] = []
        with self._lock, self._conn() as c:
            rows = [
                dict(r)
                for r in c.execute(
                    """SELECT doc_id, doc_type, route, master_id, status, rag_eligible, sidecar_path,
                              version_num, effective_year, effective_date, source_version_rank,
                              source_mtime, lifecycle_status, is_latest, superseded_by_doc_id, created_at
                       FROM documents
                       WHERE logical_doc_id=? AND status='CONFIRMED' AND lifecycle_status!='ARCHIVED'""",
                    (logical_doc_id,),
                ).fetchall()
            ]
            if not rows:
                return []

            def _sort_key(r: dict) -> tuple:
                edate = (r.get("effective_date") or "").strip()
                eyear = r.get("effective_year")
                if not edate and eyear is not None:
                    edate = f"{int(eyear):04d}-00-00"
                return (
                    edate,
                    float(r.get("source_version_rank") or 0.0),
                    float(r.get("source_mtime") or 0.0),
                    float(r.get("created_at") or 0.0),
                    str(r.get("doc_id") or ""),
                )

            rows.sort(key=_sort_key)

            eff_years = [int(r["effective_year"]) for r in rows if r.get("effective_year") is not None]
            ref_yr = (
                int(reference_year)
                if reference_year is not None
                else (max(eff_years) if eff_years else datetime.now(timezone.utc).year)
            )
            total = len(rows)

            for idx, r in enumerate(rows):
                ver_num = idx + 1
                is_last = idx == total - 1
                if is_last:
                    new_lifecycle = "ACTIVE"
                    new_is_latest = 1
                    new_sup_by = None
                    new_eligible = 1
                else:
                    next_doc_id = rows[idx + 1]["doc_id"]
                    age_rank = (total - 1) - idx  # 1 = immediately prior version, 2 = two versions ago...
                    eff_yr = r.get("effective_year")
                    if eff_yr is None and r.get("source_mtime"):
                        try:
                            eff_yr = datetime.fromtimestamp(float(r["source_mtime"]), tz=timezone.utc).year
                        except Exception:
                            eff_yr = None
                    in_year_window = is_within_retention(
                        eff_yr,
                        retention_years=retention_years,
                        reference_year=ref_yr,
                    )
                    in_count_window = (
                        max_superseded_versions is None
                        or int(max_superseded_versions) <= 0
                        or age_rank <= int(max_superseded_versions)
                    )
                    new_is_latest = 0
                    new_sup_by = next_doc_id
                    if in_year_window and in_count_window:
                        new_lifecycle = "SUPERSEDED"
                        new_eligible = 1 if keep_superseded_rag_eligible else 0
                    else:
                        new_lifecycle = "ARCHIVED"
                        new_eligible = 0

                if (
                    int(r["version_num"] or 1) != ver_num
                    or r["lifecycle_status"] != new_lifecycle
                    or int(r["is_latest"]) != new_is_latest
                    or r["superseded_by_doc_id"] != new_sup_by
                    or int(r["rag_eligible"]) != new_eligible
                ):
                    c.execute(
                        """UPDATE documents
                           SET version_num=?, lifecycle_status=?, is_latest=?,
                               superseded_by_doc_id=?, rag_eligible=?, updated_at=?
                           WHERE doc_id=?""",
                        (ver_num, new_lifecycle, new_is_latest, new_sup_by, new_eligible, now, r["doc_id"]),
                    )
                    if new_lifecycle in ("SUPERSEDED", "ARCHIVED"):
                        ev = "document.superseded" if new_lifecycle == "SUPERSEDED" else "document.archived"
                        c.execute(
                            """INSERT INTO audit_events(event_type, doc_id, doc_type, route, master_id, status, rag_eligible, detail, created_at)
                               VALUES(?,?,?,?,?,?,?,?,?)""",
                            (
                                ev,
                                r["doc_id"],
                                r["doc_type"],
                                r["route"],
                                r["master_id"],
                                r["status"],
                                new_eligible,
                                f"superseded_by={new_sup_by};retention_years={retention_years}",
                                now,
                            ),
                        )
                    changed.append(
                        {
                            "doc_id": r["doc_id"],
                            "sidecar_path": r["sidecar_path"],
                            "version_num": ver_num,
                            "lifecycle_status": new_lifecycle,
                            "is_latest": bool(new_is_latest),
                            "superseded_by_doc_id": new_sup_by,
                            "rag_eligible": bool(new_eligible),
                        }
                    )
        return changed

    def archive_missing_sources(
        self,
        active_source_uris: set[str],
        *,
        root_prefix: str | None = None,
    ) -> list[dict]:
        """Archive documents whose source_uri under root_prefix no longer exists on disk."""
        now = time.time()
        norm_active = {str(Path(u).resolve()).lower() for u in active_source_uris if u}
        norm_prefix = str(Path(root_prefix).resolve()).lower() if root_prefix else None
        archived: list[dict] = []
        with self._lock, self._conn() as c:
            rows = [
                dict(r)
                for r in c.execute(
                    """SELECT doc_id, source_uri, doc_type, route, master_id, status, sidecar_path
                       FROM documents
                       WHERE lifecycle_status != 'ARCHIVED'"""
                ).fetchall()
            ]
            for r in rows:
                uri = r.get("source_uri") or ""
                if not uri:
                    continue
                try:
                    norm_uri = str(Path(uri).resolve()).lower()
                except Exception:
                    norm_uri = uri.lower()
                if norm_prefix and not norm_uri.startswith(norm_prefix):
                    continue
                if norm_uri not in norm_active:
                    c.execute(
                        """UPDATE documents
                           SET lifecycle_status='ARCHIVED', is_latest=0, rag_eligible=0, updated_at=?
                           WHERE doc_id=?""",
                        (now, r["doc_id"]),
                    )
                    c.execute(
                        """INSERT INTO audit_events(event_type, doc_id, doc_type, route, master_id, status, rag_eligible, detail, created_at)
                           VALUES(?,?,?,?,?,?,?,?,?)""",
                        (
                            "document.archived",
                            r["doc_id"],
                            r["doc_type"],
                            r["route"],
                            r["master_id"],
                            r["status"],
                            0,
                            "source_removed_from_folder",
                            now,
                        ),
                    )
                    archived.append(
                        {
                            "doc_id": r["doc_id"],
                            "sidecar_path": r["sidecar_path"],
                            "lifecycle_status": "ARCHIVED",
                            "is_latest": False,
                            "rag_eligible": False,
                        }
                    )
        return archived

    def manifest(self, master_id: str) -> list[dict]:
        with self._lock, self._conn() as c:
            rows = c.execute(
                """SELECT doc_id, file, doc_type, route, master_id, tenant_id, facility, sensitivity,
                          status, rag_eligible, md_path, sidecar_path,
                          logical_doc_id, version_num, effective_year, effective_date,
                          lifecycle_status, is_latest, superseded_by_doc_id
                   FROM documents WHERE master_id=? ORDER BY COALESCE(effective_year, 0), created_at""",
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
                "logical_doc_id": r["logical_doc_id"],
                "version_num": r["version_num"],
                "effective_year": r["effective_year"],
                "effective_date": r["effective_date"],
                "lifecycle_status": r["lifecycle_status"],
                "is_latest": bool(r["is_latest"]),
                "superseded_by_doc_id": r["superseded_by_doc_id"],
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
            by_lifecycle = {
                r["lifecycle_status"]: r["cnt"]
                for r in c.execute("SELECT lifecycle_status, COUNT(*) AS cnt FROM documents GROUP BY lifecycle_status")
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
            "by_lifecycle": by_lifecycle,
            "hitl_pending": hitl_pending,
        }
