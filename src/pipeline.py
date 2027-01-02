"""Unified production-structured multimodal document ingestion pipeline.

Stages:
  1. Source guardrails (size limit + magic-byte validation)
  2. SHA-256 content-hash deduplication (idempotent, race-safe via SQLite unique index)
  3. Multi-format loading (PDF triage/crop/table-stitch, DOCX, images, TXT/MD/CSV/JSON/HTML)
  4. Safety scanning (indirect prompt injection quarantine, [UNCLEAR] uncertainty tagging)
  5. Deterministic role-labelled identity resolution (+ optional PII-masked LLM metadata fallback)
  6. Output emission: canonical Markdown + visual assets + atomic v1.0 sidecar JSON + SQLite catalog
"""
from __future__ import annotations

import hashlib
import re
import uuid
from pathlib import Path

from src.catalog import Catalog
from src.config_schema import load_json_strict, validate_all
from src.connectors import SourceDocument
from src.document_loaders import MultiFormatLoader
from src.drift import null_rate_report
from src.guardrails import IngestionGuardrails
from src.hitl_sink import emit_hitl_payload, match_field_evidence
from src.identity_extractors import patient_identity
from src.identity_service import IdentityService
from src.identity_store import IdentityStore
from src.llm_client import ResilientLLMClient, parse_json_response
from src.ocr_providers import OcrProvider, get_annotation_provider, get_ocr_provider
from src.quality_gate import assess_text
from src.sidecar import build_sidecar, update_sidecar_versioning, write_sidecar_atomic
from src.versioning import compute_logical_doc_id, extract_hierarchy_metadata


def extract_fields(text: str | None) -> dict:
    """Lightweight regex extraction for inline key:value metadata (e.g. drift/testing)."""
    content = text or ""

    def grab(pat: str) -> str | None:
        m = re.search(pat, content, re.I)
        return m.group(1).strip() if m else None

    return {
        "patient_name": grab(r"Patient:\s*([A-Za-z][A-Za-z \-\']+?)(?=\s+DOB:|\s+MRN:|\s+Facility:|\n|$)"),
        "dob": grab(r"DOB:\s*([0-9/\- ]+)"),
        "mrn": grab(r"MRN:\s*(\S+)"),
        "facility": grab(r"Facility:\s*([^\n]+?)(?=\s+[A-Z][A-Za-z]+:|\n|$)"),
    }


def tag_uncertainty(text: str, blocks: list | None = None, threshold: float = 0.6) -> str:
    """Replace low-confidence OCR blocks with [UNCLEAR] without corrupting substrings."""
    if not blocks or not text:
        return text
    out = text
    for b in blocks:
        conf = b.get("confidence") if isinstance(b, dict) else getattr(b, "confidence", None)
        txt = b.get("text") if isinstance(b, dict) else getattr(b, "text", "")
        if conf is not None and conf < threshold and txt:
            out = re.sub(r"(?<!\w)" + re.escape(txt) + r"(?!\w)", "[UNCLEAR]", out)
    return out


def extract_access_metadata(text: str | None) -> dict:
    """Deterministically extract explicit department/care_team hints without an LLM."""
    content = text or ""
    department = None
    care_team: list[str] = []

    dept_m = re.search(r"\b(?:Service|Department|Dept)\s*:\s*([A-Za-z][A-Za-z0-9 &/\-]{1,48}?)(?=\s*\||\s+[A-Z][a-z]+:|\n|$)", content, re.I)
    if dept_m:
        department = dept_m.group(1).strip()

    for pat in (
        r"\bAuthor\s*:\s*([A-Za-z][A-Za-z .,'\-]{1,60}?)(?=\s*\(|\s*\||\n|$)",
        r"\bAttending\s*:\s*([A-Za-z][A-Za-z .,'\-]{1,60}?)(?=\s*\(|\s*\||\n|$)",
        r"\bOrdering Provider\s*\n\s*([A-Za-z][A-Za-z .,'\-]{1,60}?)(?=\s{2,}|\n|$)",
    ):
        for m in re.finditer(pat, content, re.I):
            name = m.group(1).strip()
            if name and name.lower() not in {"none", "n/a"} and name not in care_team:
                care_team.append(name)

    return {"department": department, "care_team": care_team}


def infer_doc_type(filename: str, text: str) -> str:
    low_name = filename.lower()
    low_text = (text or "")[:3000].lower()
    if "amendment" in low_name or "addendum" in low_name or "contract amendment" in low_text:
        return "contract_amendment"
    if "contract" in low_name or "fee schedule" in low_text or "payer agreement" in low_text or "reimbursement agreement" in low_text:
        return "payer_contract"
    if "cms" in low_name or "health insurance claim form" in low_text:
        return "cms1500_claim"
    if "bill" in low_name or "itemized statement" in low_text:
        return "itemized_bill"
    if "lab" in low_name or "lab patient id" in low_text or "laboratory" in low_text:
        return "lab_report"
    if "rad" in low_name or "radiology" in low_text:
        return "radiology_report"
    if "ds" in low_name or "discharge summary" in low_text:
        return "discharge_summary"
    if "note" in low_name or "clinical note" in low_text or "progress note" in low_text:
        return "clinical_note"
    return "general_document"


class MultimodalIngestPipeline:
    """Config-driven, thread-safe ingestion pipeline emitting Markdown, visuals, sidecars, and catalog rows."""

    def __init__(
        self,
        config_dir: str | Path = "configs",
        output_dir: str | Path | None = None,
        catalog: Catalog | None = None,
        identity_service: IdentityService | None = None,
        ocr_provider: OcrProvider | None = None,
        annotation_provider: OcrProvider | None = None,
        llm_client: ResilientLLMClient | None = None,
        validate_configs: bool = True,
        auto_ocr_from_env: bool = False,
        hitl_transport=None,
    ):
        self.hitl_transport = hitl_transport
        self.config_dir = Path(config_dir)
        if validate_configs and (self.config_dir / "schemas").exists():
            validate_all(self.config_dir)

        ingest_cfg_path = self.config_dir / "ingest.json"
        self.cfg = load_json_strict(ingest_cfg_path) if ingest_cfg_path.exists() else {}

        self.out_dir = Path(output_dir or self.cfg.get("output_dir", "output"))
        (self.out_dir / "markdown").mkdir(parents=True, exist_ok=True)
        (self.out_dir / "sidecars").mkdir(parents=True, exist_ok=True)
        (self.out_dir / "visuals").mkdir(parents=True, exist_ok=True)

        self.catalog = catalog or Catalog(self.out_dir / "catalog.db")
        self.guardrails = IngestionGuardrails(self.cfg)

        if ocr_provider is not None:
            self.ocr_provider: OcrProvider | None = ocr_provider
        elif auto_ocr_from_env:
            self.ocr_provider = get_ocr_provider(
                config_path=self.config_dir / "ocr.json",
                allow_missing_keys=True,
            )
        else:
            self.ocr_provider = None

        if annotation_provider is not None:
            self.annotation_provider: OcrProvider | None = annotation_provider
        elif auto_ocr_from_env:
            self.annotation_provider = get_annotation_provider(
                config_path=self.config_dir / "ocr.json",
                allow_missing_keys=True,
            )
        else:
            self.annotation_provider = None

        self.loader = MultiFormatLoader(
            self.cfg,
            ocr_provider=self.ocr_provider,
            annotation_provider=self.annotation_provider,
            visuals_dir=self.out_dir / "visuals",
        )

        if identity_service is not None:
            self.identity_service: IdentityService | None = identity_service
        else:
            id_cfg = self.cfg.get("identity", {})
            self.identity_service = IdentityService(
                IdentityStore(self.out_dir / "identity.db"),
                profile=id_cfg.get("active_profile", "provider-clinical"),
                profiles_path=str(self.config_dir / "identity_profiles.json"),
                facilities_path=str(self.config_dir / "facilities.json"),
                quarantine_new_entity_without_strong_evidence=bool(
                    id_cfg.get("quarantine_new_entity_without_strong_evidence", False)
                ),
            )

        self.llm_client = llm_client
        self._enable_llm_fallback = bool(
            self.cfg.get("identity", {}).get("enable_llm_metadata_fallback", False)
        )

    def _safe_stem(self, filename: str) -> str:
        return re.sub(r"[^A-Za-z0-9._\-]", "_", Path(filename).stem)[:64] or "doc"

    def _build_fields(self, text: str, resolution: dict, llm_meta: dict | None = None) -> dict:
        ident = resolution.get("identity") or {}
        regex_fields = extract_fields(text)
        mrn = regex_fields.get("mrn")
        if not mrn and isinstance(ident.get("identifiers"), list):
            for i in ident["identifiers"]:
                if isinstance(i, dict) and i.get("type") in ("mrn", "lab_patient_id") and i.get("value"):
                    mrn = i["value"]
                    break
        fields = {
            "patient_name": ident.get("name") or regex_fields.get("patient_name"),
            "dob": ident.get("dob") or regex_fields.get("dob"),
            "mrn": mrn,
            "facility": ident.get("facility") or regex_fields.get("facility"),
        }
        if llm_meta:
            for k in ("patient_name", "dob", "mrn", "facility"):
                if not fields.get(k) and llm_meta.get(k):
                    fields[k] = llm_meta[k]
        return fields

    def _build_access_labels(
        self,
        doc_type: str,
        fields: dict,
        text: str,
        source_metadata: dict | None = None,
    ) -> dict:
        """Build fail-closed access_labels (data, not RBAC policy) with deterministic precedence:
        1. Source connector metadata
        2. configs/ingest.json sensitivity_by_doc_type (fallback: 'restricted')
        3. Deterministic extraction from document text
        """
        lbl_cfg = self.cfg.get("access_labels", {})
        by_type = lbl_cfg.get("sensitivity_by_doc_type", {})
        default_tenant = str(lbl_cfg.get("default_tenant_id") or "default").strip() or "default"
        default_sens = str(lbl_cfg.get("default_sensitivity") or "restricted").strip() or "restricted"

        src_meta = source_metadata if isinstance(source_metadata, dict) else {}
        extracted = extract_access_metadata(text)

        tenant_id = str(src_meta.get("tenant_id") or default_tenant).strip() or default_tenant
        facility = src_meta.get("facility") or fields.get("facility")
        department = src_meta.get("department") or extracted["department"]
        sensitivity = str(
            src_meta.get("sensitivity") or by_type.get(doc_type) or default_sens
        ).strip() or default_sens

        raw_team = src_meta.get("care_team")
        if isinstance(raw_team, (list, tuple)):
            care_team = [str(x).strip() for x in raw_team if str(x).strip()]
        elif isinstance(raw_team, str) and raw_team.strip():
            care_team = [raw_team.strip()]
        else:
            care_team = list(extracted["care_team"])

        return {
            "tenant_id": tenant_id,
            "facility": facility,
            "department": department,
            "sensitivity": sensitivity,
            "care_team": care_team,
        }

    def _needs_llm_fallback(self, doc_type: str, resolution: dict, fields: dict) -> bool:
        """Only call the small BYOM LLM when deterministic extraction left gaps."""
        if doc_type == "general_document":
            return True
        if resolution.get("identity") is None:
            return True
        if not fields.get("facility") or not fields.get("patient_name"):
            return True
        return False

    def _maybe_llm_enrich(self, text: str, doc_type: str, resolution: dict, fields: dict) -> tuple[dict | None, str]:
        if not (self._enable_llm_fallback and self.llm_client and self.llm_client.enabled):
            return None, "deterministic"
        if not self._needs_llm_fallback(doc_type, resolution, fields):
            return None, "deterministic"
        safe_head = self.guardrails.mask_pii(text[:2500])
        safe_tail = self.guardrails.mask_pii(text[-2500:]) if len(text) > 2500 else ""
        excerpt = f"{safe_head}\n...\n{safe_tail}" if safe_tail else safe_head
        doc_types = self.cfg.get("doc_types", ["general_document"])
        extract_keys = self.cfg.get("extract_fields", ["doc_type", "patient_name", "dob", "mrn", "facility"])
        prompt = (
            f"Extract JSON object with keys {extract_keys}. "
            f"Choose 'doc_type' from {doc_types}. Use null if missing.\n\nText:\n{excerpt}"
        )
        try:
            raw = self.llm_client.chat([{"role": "user", "content": prompt}], json_mode=True)
            return parse_json_response(raw), "llm_fallback"
        except Exception:
            return None, "deterministic"

    def _check_llm_disagreement(self, det_fields: dict, llm_meta: dict | None) -> list[str]:
        """Never let LLM overwrite deterministic MRN/DOB; flag disagreement for HITL."""
        if not llm_meta:
            return []
        issues: list[str] = []
        det_mrn = re.sub(r"[^A-Z0-9]", "", str(det_fields.get("mrn") or "").upper())
        llm_mrn = re.sub(r"[^A-Z0-9]", "", str(llm_meta.get("mrn") or "").upper())
        if det_mrn and llm_mrn and det_mrn != llm_mrn:
            issues.append("LLM_IDENTITY_DISAGREEMENT:mrn")

        det_dob = str(det_fields.get("dob") or "").strip()
        llm_dob = str(llm_meta.get("dob") or "").strip()
        if det_dob and llm_dob:
            from src.identity_normalize import normalize_dob
            norm_det = normalize_dob(det_dob) or det_dob
            norm_llm = normalize_dob(llm_dob) or llm_dob
            if norm_det != norm_llm:
                issues.append("LLM_IDENTITY_DISAGREEMENT:dob")
        return issues

    def _quarantine_early(
        self,
        *,
        doc_id: str,
        run_id: str,
        filename: str,
        source_uri: str,
        doc_type: str,
        route: str,
        reason: str,
        file_hash: str | None = None,
        flags: list[str] | None = None,
        source_metadata: dict | None = None,
    ) -> dict:
        all_flags = list(flags or []) + [reason]
        resolution = {
            "master_id": None,
            "candidate_master_id": None,
            "resolution_status": "PENDING_HITL",
            "reason": reason,
            "evidence": {},
        }
        access_labels = self._build_access_labels(doc_type, {}, "", source_metadata)
        sc_path = self.out_dir / "sidecars" / f"{doc_id}.json"
        sidecar = build_sidecar(
            doc_id=doc_id,
            run_id=run_id,
            doc_type=doc_type,
            source_uri=source_uri,
            md_path="",
            source_hash=file_hash or "",
            resolution=resolution,
            route=route,
            flags=all_flags,
            access_labels=access_labels,
            metadata_source="deterministic",
        )
        write_sidecar_atomic(sidecar, sc_path)
        dispatch = emit_hitl_payload(
            sidecar,
            self.cfg.get("hitl_output"),
            self.out_dir,
            transport=self.hitl_transport,
        )
        if dispatch.get("error"):
            all_flags.append(f"HITL_DISPATCH_FAILED:{dispatch['error']}")
        self.catalog.add(
            doc_id,
            filename,
            doc_type,
            None,
            "PENDING_HITL",
            {},
            file_sha256=file_hash,
            source_uri=source_uri,
            route=route,
            reason=reason,
            sidecar_path=str(sc_path),
            flags=all_flags,
            access_labels=access_labels,
        )
        return {
            "doc_id": doc_id,
            "run_id": run_id,
            "file": filename,
            "source_uri": source_uri,
            "doc_type": doc_type,
            "route": route,
            "master_id": None,
            "status": "PENDING_HITL",
            "reason": reason,
            "rag_eligible": False,
            "access_labels": access_labels,
            "hitl_dispatch": dispatch,
            "sidecar_path": str(sc_path),
            "unclear_count": 0,
            "duplicate": False,
        }

    def ingest_source(
        self,
        source_doc: SourceDocument,
        doc_type: str | None = None,
        run_id: str | None = None,
    ) -> dict:
        """Ingest a document from any SourceConnector."""
        doc_id = f"doc_{uuid.uuid4().hex[:12]}"
        eff_run_id = run_id or f"run_{uuid.uuid4().hex[:12]}"
        dtype = doc_type or infer_doc_type(source_doc.filename, "")

        # Stage 1a: size guardrail before loading bytes into memory
        ok_size, size_msg = self.guardrails.check_size_bytes(source_doc.size_bytes, source_doc.filename)
        if not ok_size:
            return self._quarantine_early(
                doc_id=doc_id,
                run_id=eff_run_id,
                filename=source_doc.filename,
                source_uri=source_doc.uri,
                doc_type=dtype,
                route="GUARDRAIL_REJECTED",
                reason=size_msg,
                source_metadata=source_doc.metadata,
            )

        data = source_doc.read_bytes()
        # Re-check actual payload size (in case connector metadata was approximate/zero).
        ok_real, real_msg = self.guardrails.check_size_bytes(len(data), source_doc.filename)
        if not ok_real:
            return self._quarantine_early(
                doc_id=doc_id,
                run_id=eff_run_id,
                filename=source_doc.filename,
                source_uri=source_doc.uri,
                doc_type=dtype,
                route="GUARDRAIL_REJECTED",
                reason=real_msg,
                source_metadata=source_doc.metadata,
            )

        file_hash = hashlib.sha256(data).hexdigest()

        # Stage 2: idempotency check before paying OCR/LLM cost
        existing = self.catalog.find_by_hash(file_hash)
        if existing:
            self.catalog.record_event(
                "document.duplicate",
                doc_id=existing["doc_id"],
                doc_type=existing["doc_type"],
                route="CACHE_DEDUP",
                master_id=existing["master_id"],
                status=existing["status"],
                rag_eligible=bool(existing["rag_eligible"]),
            )
            return {
                "doc_id": existing["doc_id"],
                "run_id": eff_run_id,
                "file": existing["file"],
                "source_uri": source_doc.uri,
                "doc_type": existing["doc_type"],
                "route": "CACHE_DEDUP",
                "master_id": existing["master_id"],
                "status": existing["status"],
                "rag_eligible": bool(existing["rag_eligible"]),
                "sidecar_path": existing["sidecar_path"],
                "md_path": existing["md_path"],
                "unclear_count": existing["unclear_count"],
                "duplicate": True,
            }

        # Stage 1b: magic-byte integrity check
        ok_magic, magic_msg = self.guardrails.check_magic_bytes(data, source_doc.extension)
        if not ok_magic:
            return self._quarantine_early(
                doc_id=doc_id,
                run_id=eff_run_id,
                filename=source_doc.filename,
                source_uri=source_doc.uri,
                doc_type=dtype,
                route="CORRUPT_HEADER",
                reason=magic_msg,
                file_hash=file_hash,
                source_metadata=source_doc.metadata,
            )

        # Stage 3: multi-format loading + OCR fallback
        loaded = self.loader.load(data, source_doc.filename, source_doc.extension)
        if loaded.error:
            return self._quarantine_early(
                doc_id=doc_id,
                run_id=eff_run_id,
                filename=source_doc.filename,
                source_uri=source_doc.uri,
                doc_type=dtype,
                route=loaded.route,
                reason=loaded.error,
                file_hash=file_hash,
                flags=loaded.warnings,
                source_metadata=source_doc.metadata,
            )

        text = tag_uncertainty(loaded.markdown, loaded.ocr_blocks)
        dtype = doc_type or infer_doc_type(source_doc.filename, text)
        return self._finalize(
            doc_id=doc_id,
            run_id=eff_run_id,
            filename=source_doc.filename,
            source_uri=source_doc.uri,
            doc_type=dtype,
            text=text,
            file_hash=file_hash,
            route=loaded.route,
            quality=loaded.quality,
            ocr_meta=(
                {
                    "engine": loaded.ocr_engine,
                    "mean_confidence": loaded.ocr_mean_confidence,
                    "block_count": len(loaded.ocr_blocks),
                }
                if loaded.ocr_engine
                else None
            ),
            annotation_meta=(
                {
                    "engine": loaded.annotation_engine,
                    "visual_count": loaded.annotation_count,
                }
                if loaded.annotation_engine
                else None
            ),
            ocr_blocks=loaded.ocr_blocks,
            assets=loaded.assets,
            page_map=loaded.page_map,
            extra_flags=loaded.warnings,
            source_metadata=source_doc.metadata,
        )

    def ingest_file(self, path: str | Path, doc_type: str | None = None) -> dict:
        p = Path(path)
        if not p.exists() or not p.is_file():
            raise FileNotFoundError(f"File not found: {p}")
        sdoc = SourceDocument(
            uri=str(p.resolve()),
            filename=p.name,
            extension=p.suffix.lower(),
            size_bytes=p.stat().st_size,
            reader=p.read_bytes,
            metadata={"connector": "local"},
        )
        return self.ingest_source(sdoc, doc_type=doc_type)

    def ingest(
        self,
        file: str,
        doc_type: str,
        text: str = "",
        pages: int = 1,
        metadata: dict | None = None,
        run_id: str | None = None,
        ocr_blocks: list | None = None,
    ) -> dict:
        """Ingest raw text directly (used by HTTP /ingest and unit tests)."""
        doc_id = f"doc_{uuid.uuid4().hex[:12]}"
        eff_run_id = run_id or f"run_{uuid.uuid4().hex[:12]}"
        raw = text or ""
        qa = assess_text(raw, pages=pages)
        route = qa.route
        ocr_meta = None
        if ocr_blocks:
            vals = [
                float(b["confidence"] if isinstance(b, dict) else b.confidence)
                for b in ocr_blocks
                if (b.get("confidence") if isinstance(b, dict) else getattr(b, "confidence", None)) is not None
            ]
            ocr_meta = {
                "engine": "provided",
                "mean_confidence": round(sum(vals) / len(vals), 4) if vals else None,
                "block_count": len(ocr_blocks),
            }
        if route == "OCR" and not ocr_blocks:
            route = "OCR_UNAVAILABLE"

        file_hash = hashlib.sha256(f"{file}\n{doc_type}\n{raw}".encode("utf-8")).hexdigest()
        existing = self.catalog.find_by_hash(file_hash)
        if existing:
            return {
                "doc_id": existing["doc_id"],
                "run_id": eff_run_id,
                "file": existing["file"],
                "source_uri": existing["source_uri"],
                "doc_type": existing["doc_type"],
                "route": "CACHE_DEDUP",
                "master_id": existing["master_id"],
                "status": existing["status"],
                "rag_eligible": bool(existing["rag_eligible"]),
                "sidecar_path": existing["sidecar_path"],
                "md_path": existing["md_path"],
                "unclear_count": existing["unclear_count"],
                "duplicate": True,
            }

        return self._finalize(
            doc_id=doc_id,
            run_id=eff_run_id,
            filename=file,
            source_uri=file,
            doc_type=doc_type,
            text=tag_uncertainty(raw, ocr_blocks),
            file_hash=file_hash,
            route=route,
            quality=qa,
            ocr_meta=ocr_meta,
            ocr_blocks=ocr_blocks,
            assets=[],
            page_map=[{"page": 1, "route": route, "chars": len(raw.strip())}],
            extra_flags=[],
            source_metadata=metadata,
        )

    def _finalize(
        self,
        *,
        doc_id: str,
        run_id: str,
        filename: str,
        source_uri: str,
        doc_type: str,
        text: str,
        file_hash: str,
        route: str,
        quality,
        ocr_meta: dict | None,
        assets: list[str],
        page_map: list[dict],
        extra_flags: list[str],
        annotation_meta: dict | None = None,
        ocr_blocks: list | None = None,
        source_metadata: dict | None = None,
    ) -> dict:
        flags = list(extra_flags)
        injection_hits = self.guardrails.scan_indirect_injection(text)
        flags.extend(injection_hits)
        if "[UNCLEAR]" in text:
            flags.append("OCR_UNCLEAR_TEXT_PRESENT")

        md_path = self.out_dir / "markdown" / f"{doc_id}_{self._safe_stem(filename)}.md"
        md_path.write_text(text, encoding="utf-8")

        # Pre-compute OCR field-level confidence & bboxes so IdentityService can enforce OCR caps.
        pre_field_conf: dict[str, float] = {}
        raw_dob_hint: str | None = None
        if ocr_blocks and not injection_hits and self.identity_service is not None:
            pre_ident = patient_identity(text, doc_type, self.identity_service.facilities or None)
            if pre_ident is not None:
                raw_dob_hint = pre_ident.raw.get("dob_raw")
                pre_fields = {
                    "patient_name": pre_ident.name,
                    "dob": pre_ident.dob,
                    "facility": pre_ident.facility,
                }
                pre_ids = [i.to_dict() if hasattr(i, "to_dict") else {"type": i.type, "value": i.value} for i in pre_ident.identifiers]
                _, pre_field_conf = match_field_evidence(
                    pre_fields, ocr_blocks, raw_dob=raw_dob_hint, extra_identifiers=pre_ids
                )
                # Map extractor key -> IdentityService confidence_cap key
                if "patient_name" in pre_field_conf and "name" not in pre_field_conf:
                    pre_field_conf["name"] = pre_field_conf["patient_name"]

        if injection_hits:
            resolution = {
                "master_id": None,
                "candidate_master_id": None,
                "resolution_status": "PENDING_HITL",
                "reason": "INDIRECT_INJECTION_QUARANTINE",
                "identity": None,
                "evidence": {},
            }
        elif self.identity_service is not None:
            resolution = self.identity_service.resolve_document(
                text,
                doc_type,
                source=doc_id,
                field_confidence=pre_field_conf or None,
            )
            # Payer/provider contracts are keyed by (payer, provider) rather than patient MRN/DOB
            if (
                not resolution.get("master_id")
                and doc_type in ("payer_contract", "contract_amendment")
            ):
                v_cfg_pre = self.cfg.get("versioning", {})
                h_pre = extract_hierarchy_metadata(
                    source_uri=source_uri,
                    filename=filename,
                    text=text,
                    source_metadata=source_metadata,
                    folder_hierarchy_roles=v_cfg_pre.get("folder_hierarchy_roles"),
                )
                payer_v = h_pre.get("payer")
                prov_v = h_pre.get("provider")
                if payer_v or prov_v:
                    ctr_key = f"{(payer_v or '').lower()}|{(prov_v or '').lower()}"
                    ctr_mid = "ME-CTR-" + hashlib.sha256(ctr_key.encode("utf-8")).hexdigest()[:12].upper()
                    resolution = {
                        **resolution,
                        "master_id": ctr_mid,
                        "resolution_status": "CONFIRMED",
                        "reason": "CONTRACT_PARTY_IDENTITY",
                        "identity": {"name": f"{payer_v or ''} / {prov_v or ''}".strip(" /"), "facility": prov_v},
                        "evidence": {"payer": payer_v, "provider": prov_v},
                    }
        else:
            resolution = {
                "master_id": None,
                "candidate_master_id": None,
                "resolution_status": "PENDING_HITL",
                "reason": "NO_IDENTITY_SERVICE",
                "identity": None,
                "evidence": {},
            }

        det_doc_type = doc_type
        det_fields = self._build_fields(text, resolution, None)
        llm_meta: dict | None = None
        metadata_source = "deterministic"
        if not injection_hits:
            llm_meta, metadata_source = self._maybe_llm_enrich(text, doc_type, resolution, det_fields)
            disagreements = self._check_llm_disagreement(det_fields, llm_meta)
            flags.extend(disagreements)
            if llm_meta and doc_type == "general_document" and llm_meta.get("doc_type"):
                doc_type = str(llm_meta["doc_type"])
            if disagreements:
                resolution = {
                    **resolution,
                    "master_id": None,
                    "resolution_status": "PENDING_HITL",
                    "reason": ",".join(disagreements),
                }

        master_id = resolution.get("master_id")
        status = resolution.get("resolution_status") or "PENDING_HITL"
        if status == "CONFIRMED" and not master_id:
            status = "PENDING_HITL"
        reason = resolution.get("reason") or ""
        fields = self._build_fields(text, resolution, llm_meta)
        ident_dict = resolution.get("identity") or {}
        if not raw_dob_hint and isinstance(ident_dict.get("raw"), dict):
            raw_dob_hint = ident_dict["raw"].get("dob_raw")
        field_evidence, _ = match_field_evidence(
            fields,
            ocr_blocks,
            raw_dob=raw_dob_hint,
            extra_identifiers=ident_dict.get("identifiers") if isinstance(ident_dict.get("identifiers"), list) else None,
        )
        # Never let LLM-guessed doc_type downgrade sensitivity away from fail-closed default.
        access_labels = self._build_access_labels(det_doc_type, fields, text, source_metadata)
        unclear_count = text.count("[UNCLEAR]")

        v_cfg = self.cfg.get("versioning", {})
        versioning_enabled = bool(v_cfg.get("enabled", True))
        hierarchy = extract_hierarchy_metadata(
            source_uri=source_uri,
            filename=filename,
            text=text,
            source_metadata=source_metadata,
            folder_hierarchy_roles=v_cfg.get("folder_hierarchy_roles"),
        )
        logical_doc_id = (
            compute_logical_doc_id(
                tenant_id=access_labels["tenant_id"],
                master_id=master_id,
                doc_type=doc_type,
                filename=filename,
                payer=hierarchy.get("payer"),
                provider=hierarchy.get("provider"),
                is_amendment=bool(hierarchy.get("is_amendment")),
            )
            if versioning_enabled
            else None
        )
        versioning_info = {
            "logical_doc_id": logical_doc_id,
            "version_num": 1,
            "effective_year": hierarchy.get("effective_year"),
            "effective_date": hierarchy.get("effective_date"),
            "expiration_date": hierarchy.get("expiration_date"),
            "source_version": hierarchy.get("source_version"),
            "source_version_rank": hierarchy.get("source_version_rank", 0.0),
            "source_mtime": hierarchy.get("source_mtime"),
            "lifecycle_status": "ACTIVE",
            "is_latest": True,
            "superseded_by_doc_id": None,
            "hierarchy": hierarchy,
        }

        sc_path = self.out_dir / "sidecars" / f"{doc_id}.json"
        sidecar = build_sidecar(
            doc_id=doc_id,
            run_id=run_id,
            doc_type=doc_type,
            source_uri=source_uri,
            md_path=str(md_path),
            source_hash=file_hash,
            resolution={**resolution, "resolution_status": status, "master_id": master_id},
            route=route,
            quality={"route": quality.route, "reasons": quality.reasons, "metrics": quality.metrics}
            if quality
            else None,
            ocr=ocr_meta,
            annotation=annotation_meta,
            assets=assets,
            page_map=page_map,
            flags=flags,
            fields=fields,
            field_evidence=field_evidence,
            access_labels=access_labels,
            metadata_source=metadata_source,
            versioning=versioning_info,
        )
        write_sidecar_atomic(sidecar, sc_path)

        dispatch: dict | None = None
        if status == "PENDING_HITL":
            dispatch = emit_hitl_payload(
                sidecar,
                self.cfg.get("hitl_output"),
                self.out_dir,
                transport=self.hitl_transport,
            )
            if dispatch.get("error"):
                flags.append(f"HITL_DISPATCH_FAILED:{dispatch['error']}")

        inserted, eligible = self.catalog.add(
            doc_id,
            filename,
            doc_type,
            master_id,
            status,
            fields,
            file_sha256=file_hash,
            source_uri=source_uri,
            route=route,
            reason=reason,
            md_path=str(md_path),
            sidecar_path=str(sc_path),
            flags=flags,
            unclear_count=unclear_count,
            access_labels=access_labels,
            versioning=versioning_info,
        )
        if not inserted:
            # Another thread beat us inserting the same file_sha256; clean up orphan outputs.
            for p in (md_path, sc_path):
                if p.exists():
                    p.unlink(missing_ok=True)
            dup = self.catalog.find_by_hash(file_hash) or {}
            return {
                "doc_id": dup.get("doc_id", doc_id),
                "run_id": run_id,
                "file": dup.get("file", filename),
                "source_uri": source_uri,
                "doc_type": dup.get("doc_type", doc_type),
                "route": "CACHE_DEDUP",
                "master_id": dup.get("master_id"),
                "status": dup.get("status", status),
                "rag_eligible": bool(eligible),
                "sidecar_path": dup.get("sidecar_path", ""),
                "md_path": dup.get("md_path", ""),
                "unclear_count": dup.get("unclear_count", 0),
                "duplicate": True,
            }

        # Reconcile version chain (ACTIVE / SUPERSEDED / ARCHIVED) and sync sidecars
        if versioning_enabled and logical_doc_id and status == "CONFIRMED" and v_cfg.get("supersede_on_newer_version", True):
            changed_versions = self.catalog.reconcile_versions(
                logical_doc_id,
                retention_years=v_cfg.get("retention_years", 5),
                max_superseded_versions=v_cfg.get("max_superseded_versions"),
                keep_superseded_rag_eligible=bool(v_cfg.get("keep_superseded_rag_eligible", True)),
            )
            for ch in changed_versions:
                if ch.get("sidecar_path"):
                    update_sidecar_versioning(
                        ch["sidecar_path"],
                        version_num=ch["version_num"],
                        lifecycle_status=ch["lifecycle_status"],
                        is_latest=ch["is_latest"],
                        superseded_by_doc_id=ch["superseded_by_doc_id"],
                        rag_eligible=ch["rag_eligible"],
                    )
                if ch["doc_id"] == doc_id:
                    versioning_info["version_num"] = ch["version_num"]
                    versioning_info["lifecycle_status"] = ch["lifecycle_status"]
                    versioning_info["is_latest"] = ch["is_latest"]
                    versioning_info["superseded_by_doc_id"] = ch["superseded_by_doc_id"]
                    eligible = 1 if ch["rag_eligible"] else 0

        return {
            "doc_id": doc_id,
            "run_id": run_id,
            "file": filename,
            "source_uri": source_uri,
            "doc_type": doc_type,
            "route": route,
            "master_id": master_id,
            "status": status,
            "reason": reason,
            "rag_eligible": bool(eligible),
            "access_labels": access_labels,
            "versioning": versioning_info,
            "field_evidence": field_evidence,
            "hitl_dispatch": dispatch,
            "metadata_source": metadata_source,
            "md_path": str(md_path),
            "sidecar_path": str(sc_path),
            "flags": flags,
            "unclear_count": unclear_count,
            "duplicate": False,
        }

    def drift(self) -> dict:
        d_cfg = self.cfg.get("drift", {})
        return null_rate_report(
            self.catalog.all_fields(),
            threshold=float(d_cfg.get("null_rate_threshold", 0.2)),
            min_samples=int(d_cfg.get("min_samples", 5)),
        )

    def metrics(self) -> dict:
        counts = self.catalog.summary_counts()
        counts["drift"] = self.drift()
        return counts
