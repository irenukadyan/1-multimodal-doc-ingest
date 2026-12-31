"""Identity resolution service: extraction -> validation -> scoring -> crosswalk.

Wires format validation, per-field OCR confidence caps, non-PHI structured logging,
and thread-safe entity creation/attachment under IdentityStore's lock.
"""
from __future__ import annotations

import logging
import threading

from src.identity_extractors import patient_identity
from src.identity_profiles import load_facilities, load_profiles
from src.identity_scoring import decide
from src.identity_store import IdentityStore
from src.identity_validation import confidence_cap, validate_identity

logger = logging.getLogger(__name__)


class IdentityService:
    def __init__(
        self,
        store: IdentityStore,
        profile: str | None = None,
        profiles_path: str = "configs/identity_profiles.json",
        facilities_path: str = "configs/facilities.json",
        quarantine_new_entity_without_strong_evidence: bool = False,
    ):
        self.store = store
        self.profiles = load_profiles(profiles_path)
        chosen = profile or "provider-clinical"
        if chosen not in self.profiles:
            raise ValueError(f"unknown profile {chosen!r}")
        self.profile = self.profiles[chosen]
        self.facilities = load_facilities(facilities_path)
        self.quarantine_weak_new = quarantine_new_entity_without_strong_evidence
        self._resolve_lock = threading.Lock()

    def resolve_document(
        self,
        text: str,
        doc_type: str,
        source: str = "ingest",
        field_confidence: dict | None = None,
    ) -> dict:
        ident = patient_identity(text, doc_type, self.facilities or None)
        if ident is None or not ident.name:
            logger.info("identity status=PENDING_HITL reason=NO_IDENTITY_EXTRACTED doc_type=%s", doc_type)
            return {
                "master_id": None,
                "candidate_master_id": None,
                "candidate_score": None,
                "resolution_status": "PENDING_HITL",
                "reason": "NO_IDENTITY_EXTRACTED",
                "identity": None,
                "evidence": {},
            }

        if field_confidence:
            ident.field_confidence.update(field_confidence)

        val_issues = validate_identity(ident)
        cap, cap_reason = confidence_cap(ident)

        # Hold suspect formats or low/medium OCR confidence on identity fields for human review.
        with self._resolve_lock:
            d = decide(ident, self.store.candidates(ident), self.profile)
            if val_issues or cap in ("UNUSABLE", "REVIEW"):
                reason = cap_reason or ",".join(val_issues)
                if d.status == "AUTO_LINK" or d.status == "NEW_ENTITY" or cap == "UNUSABLE":
                    logger.info(
                        "identity status=PENDING_HITL reason=%s doc_type=%s profile=%s",
                        reason,
                        doc_type,
                        self.profile.name,
                    )
                    return {
                        "master_id": None,
                        "candidate_master_id": d.candidate_master_id,
                        "candidate_score": d.score,
                        "resolution_status": "PENDING_HITL",
                        "reason": reason,
                        "identity": ident.to_dict(),
                        "evidence": d.evidence,
                    }

            if d.status == "AUTO_LINK":
                self.store.attach(d.master_id, ident, source)
                status, master = "CONFIRMED", d.master_id
                reason = d.reason
            elif d.status == "NEW_ENTITY":
                has_strong_or_dob = bool(ident.dob or any(
                    i.type in self.profile.strong_identifier_types for i in ident.identifiers
                ))
                if self.quarantine_weak_new and not has_strong_or_dob:
                    status, master, reason = "PENDING_HITL", None, "NEW_ENTITY_WEAK_EVIDENCE"
                else:
                    master = self.store.create_entity(ident, source)
                    status, reason = "CONFIRMED", d.reason
            else:
                status, master, reason = "PENDING_HITL", None, d.reason

        logger.info(
            "identity status=%s reason=%s doc_type=%s profile=%s score=%s",
            status,
            reason,
            doc_type,
            self.profile.name,
            d.score,
        )
        return {
            "master_id": master,
            "candidate_master_id": d.candidate_master_id,
            "candidate_score": d.score,
            "resolution_status": status,
            "reason": reason,
            "identity": ident.to_dict(),
            "evidence": d.evidence,
        }
