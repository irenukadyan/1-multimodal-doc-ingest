"""Versioned ingest -> downstream RAG sidecar contract.

Markdown is content; sidecar JSON is trust, identity evidence, and provenance.
Downstream RAG must reject unknown major versions and skip rag_eligible=false.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

SCHEMA_VERSION = "1.0"


def build_sidecar(
    *,
    doc_id: str,
    doc_type: str,
    source_uri: str,
    md_path: str,
    source_hash: str,
    resolution: dict,
    run_id: str | None = None,
    route: str = "",
    quality: dict | None = None,
    ocr: dict | None = None,
    annotation: dict | None = None,
    assets: list | None = None,
    page_map: list | None = None,
    flags: list[str] | None = None,
    fields: dict | None = None,
    field_evidence: dict | None = None,
    access_labels: dict | None = None,
    metadata_source: str = "deterministic",
) -> dict:
    master_id = (resolution.get("master_id") or "").strip() if isinstance(resolution.get("master_id"), str) else None
    status = resolution.get("resolution_status") or "PENDING_HITL"
    blocked_flags = (
        "INDIRECT_INJECTION_DETECTED",
        "LLM_IDENTITY_DISAGREEMENT",
    )
    rag_eligible = status == "CONFIRMED" and bool(master_id) and not any(
        f.startswith(blocked_flags) for f in (flags or [])
    )
    labels = dict(access_labels or {})
    labels.setdefault("tenant_id", "default")
    labels.setdefault("facility", (fields or {}).get("facility"))
    labels.setdefault("department", None)
    labels.setdefault("sensitivity", "restricted")
    labels.setdefault("care_team", [])
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "doc_id": doc_id,
        "doc_type": doc_type,
        "source_uri": source_uri,
        "md_path": md_path,
        "source_hash": source_hash,
        "route": route,
        "master_id": master_id or None,
        "candidate_master_id": resolution.get("candidate_master_id"),
        "resolution_status": status,
        "resolution_reason": resolution.get("reason"),
        "identity_evidence": resolution.get("evidence", {}),
        "fields": fields or {},
        "field_evidence": field_evidence or {},
        "access_labels": labels,
        "metadata_source": metadata_source,
        "quality": quality,
        "ocr": ocr,
        "annotation": annotation,
        "assets": assets or [],
        "page_map": page_map or [],
        "flags": flags or [],
        "rag_eligible": rag_eligible,
    }


def write_sidecar_atomic(sidecar: dict, path: str | Path) -> Path:
    """Atomically write sidecar JSON (temp file + replace) to avoid partial reads."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(sidecar, fh, indent=2, sort_keys=True)
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return target
