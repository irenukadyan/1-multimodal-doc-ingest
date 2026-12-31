"""Headless HITL review payload builder, OCR field-evidence linker, and configurable sink.

Keeps this repository backend-only (no GUI lock-in): emits structured JSON containing
source references, bounding boxes, per-field confidence scores, unique IDs (run_id,
doc_id, master_id, candidate_master_id), and candidate scoring evidence to either:
  - catalog_only (default): stored in catalog.db + sidecars/*.json, served via GET /hitl/{doc_id}
  - folder: atomically writes <output_dir>/<queue_dir>/<doc_id>.json for file-drop workers
  - webhook: POSTs JSON payload to HITL_WEBHOOK_URL with optional Bearer token and retries
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from src.sidecar import write_sidecar_atomic

logger = logging.getLogger(__name__)


def _norm_alnum(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (value or "").lower())


def _block_attr(block, name: str, default=None):
    if isinstance(block, dict):
        return block.get(name, default)
    return getattr(block, name, default)


def _dob_search_terms(iso_or_raw: str, raw_dob: str | None = None) -> list[str]:
    terms: list[str] = []
    if raw_dob:
        terms.append(raw_dob)
    if iso_or_raw:
        terms.append(iso_or_raw)
        m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", iso_or_raw.strip())
        if m:
            y, mo, d = m.groups()
            terms.extend([f"{mo}/{d}/{y}", f"{mo}/{d}/{y[2:]}", f"{mo}-{d}-{y}", f"{mo} {d} {y}"])
    return terms


def match_field_evidence(
    fields: dict,
    ocr_blocks: list | None = None,
    *,
    raw_dob: str | None = None,
    extra_identifiers: list[dict] | None = None,
) -> tuple[dict[str, dict], dict[str, float]]:
    """Link extracted field values to OCR blocks for bounding boxes & per-field confidence.

    Returns:
      - field_evidence: {field_name: {value, confidence, bbox, page, raw_match?}}
      - field_confidence: {field_name: float} for fields with numeric confidence (feeds IdentityService)
    """
    evidence: dict[str, dict] = {}
    confidences: dict[str, float] = {}
    blocks = list(ocr_blocks or [])

    targets: dict[str, list[str]] = {}
    for key, val in (fields or {}).items():
        if not val:
            continue
        sval = str(val).strip()
        if not sval:
            continue
        if key == "dob":
            targets[key] = _dob_search_terms(sval, raw_dob=raw_dob)
        else:
            targets[key] = [sval]
        evidence[key] = {
            "value": sval,
            "confidence": None,
            "bbox": None,
            "page": None,
        }

    # Include extracted typed identifiers (account_number, member_id, lab_patient_id, etc.)
    for ident in extra_identifiers or []:
        if not isinstance(ident, dict):
            continue
        itype = ident.get("type")
        ival = str(ident.get("value") or "").strip()
        if not itype or not ival or itype in evidence:
            continue
        targets[itype] = [ival]
        evidence[itype] = {
            "value": ival,
            "confidence": None,
            "bbox": None,
            "page": None,
        }

    if not blocks:
        return evidence, confidences

    indexed = [
        (
            _norm_alnum(str(_block_attr(b, "text", "") or "")),
            str(_block_attr(b, "text", "") or ""),
            _block_attr(b, "confidence"),
            _block_attr(b, "bbox"),
            _block_attr(b, "page", 1),
        )
        for b in blocks
    ]

    for key, terms in targets.items():
        norm_terms = [_norm_alnum(t) for t in terms if _norm_alnum(t)]
        if not norm_terms:
            continue
        best = None
        for bnorm, btext, bconf, bbbox, bpage in indexed:
            if not bnorm:
                continue
            matched_term = next((t for t in norm_terms if t in bnorm), None)
            if matched_term is None:
                continue
            score = (
                1 if (isinstance(bconf, (int, float)) and not isinstance(bconf, bool)) else 0,
                1 if bbbox is not None else 0,
                len(matched_term),
            )
            if best is None or score > best[0]:
                best = (score, btext, bconf, bbbox, bpage)
        if best is not None:
            _, btext, bconf, bbbox, bpage = best
            conf_val = (
                round(float(bconf), 4)
                if isinstance(bconf, (int, float)) and not isinstance(bconf, bool)
                else None
            )
            evidence[key]["confidence"] = conf_val
            evidence[key]["bbox"] = bbbox
            evidence[key]["page"] = bpage
            evidence[key]["matched_text"] = btext
            if conf_val is not None:
                confidences[key] = conf_val

    return evidence, confidences


def build_hitl_payload(sidecar: dict, confidence_threshold: float = 0.85) -> dict:
    """Build the standardized headless HITL review envelope from a sidecar dict."""
    field_ev = sidecar.get("field_evidence") or {}
    low_conf_fields = [
        k
        for k, v in field_ev.items()
        if isinstance(v, dict)
        and isinstance(v.get("confidence"), (int, float))
        and v["confidence"] < confidence_threshold
    ]
    return {
        "schema_version": sidecar.get("schema_version", "1.0"),
        "run_id": sidecar.get("run_id"),
        "doc_id": sidecar.get("doc_id"),
        "source_hash": sidecar.get("source_hash"),
        "source_uri": sidecar.get("source_uri"),
        "md_path": sidecar.get("md_path"),
        "assets": sidecar.get("assets", []),
        "page_map": sidecar.get("page_map", []),
        "doc_type": sidecar.get("doc_type"),
        "route": sidecar.get("route"),
        "status": sidecar.get("resolution_status"),
        "reason": sidecar.get("resolution_reason"),
        "rag_eligible": sidecar.get("rag_eligible", False),
        "master_id": sidecar.get("master_id"),
        "candidate_master_id": sidecar.get("candidate_master_id"),
        "identity_evidence": sidecar.get("identity_evidence", {}),
        "fields": sidecar.get("fields", {}),
        "field_evidence": field_ev,
        "low_confidence_fields": sorted(low_conf_fields),
        "confidence_threshold": confidence_threshold,
        "access_labels": sidecar.get("access_labels", {}),
        "metadata_source": sidecar.get("metadata_source", "deterministic"),
        "ocr": sidecar.get("ocr"),
        "flags": sidecar.get("flags", []),
    }


def _default_webhook_post(url: str, headers: dict[str, str], body: bytes, timeout: int) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read()
        finally:
            e.close()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(f"webhook transport error: {exc}") from exc


def emit_hitl_payload(
    sidecar: dict,
    hitl_cfg: dict | None,
    output_dir: str | Path,
    *,
    transport=None,
) -> dict:
    """Dispatch a PENDING_HITL payload according to configs/ingest.json hitl_output."""
    cfg = hitl_cfg or {}
    mode = str(cfg.get("mode", "catalog_only")).lower()
    threshold = float(cfg.get("confidence_threshold", 0.85))
    payload = build_hitl_payload(sidecar, confidence_threshold=threshold)

    if mode == "catalog_only":
        return {"mode": mode, "dispatched": False}

    if mode == "folder":
        queue_dir = Path(cfg.get("queue_dir", "hitl_queue"))
        if not queue_dir.is_absolute():
            queue_dir = Path(output_dir) / queue_dir
        dest = queue_dir / f"{sidecar['doc_id']}.json"
        write_sidecar_atomic(payload, dest)
        return {"mode": mode, "dispatched": True, "path": str(dest)}

    if mode == "webhook":
        url_env = cfg.get("webhook_url_env", "HITL_WEBHOOK_URL")
        token_env = cfg.get("webhook_token_env", "HITL_WEBHOOK_TOKEN")
        url = (os.getenv(url_env) or "").strip()
        if not url:
            logger.warning("HITL webhook mode enabled but %s is not set", url_env)
            return {"mode": mode, "dispatched": False, "error": f"missing_env:{url_env}"}
        token = (os.getenv(token_env) or "").strip()
        timeout = int(cfg.get("webhook_timeout_seconds", 10))
        max_retries = int(cfg.get("webhook_max_retries", 3))
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        body = json.dumps(payload).encode("utf-8")
        post_fn = transport or _default_webhook_post

        last_err = ""
        for attempt in range(max_retries):
            try:
                status, _ = post_fn(url, headers, body, timeout)
                if 200 <= status < 300:
                    return {"mode": mode, "dispatched": True, "status_code": status}
                last_err = f"http_{status}"
                if status not in {429, 500, 502, 503, 504}:
                    break
            except Exception as exc:
                last_err = str(exc)
            if attempt < max_retries - 1:
                time.sleep((2 ** attempt) + random.uniform(0.05, 0.25))
        logger.error("HITL webhook delivery failed for %s: %s", sidecar.get("doc_id"), last_err)
        return {"mode": mode, "dispatched": False, "error": last_err}

    return {"mode": mode, "dispatched": False, "error": f"unknown_mode:{mode}"}
