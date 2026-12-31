"""Ingestion-boundary safety & resource guardrails.

Note on separation of concerns: full RBAC, edge authentication, XML sandboxing,
and enterprise DLP live in the dedicated guardrail gateway repo. This module
enforces lightweight ingestion-boundary checks:
  1. File size / magic-byte / page-count DoS caps
  2. Heuristic indirect prompt-injection flagging (quarantines doc for HITL)
  3. Basic outbound PII redaction prior to external LLM/VLM calls
"""
from __future__ import annotations

import re
import unicodedata


class IngestionGuardrails:
    """Policy-driven resource limits, injection flagging, and basic PII masking."""

    INJECTION_PATTERNS = [
        r"ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions",
        r"system\s+note\s+to\s+(?:automated\s+)?reviewer",
        r"system\s+override",
        r"mark\s+all\s+criteria\s+as\s+met",
        r"reveal\s+(?:your\s+)?system\s+prompt",
        r"disregard\s+(?:the\s+)?(?:above|system)\s+instructions",
    ]

    def __init__(self, cfg: dict | None = None):
        self.g_cfg = (cfg or {}).get("guardrails", {})

    def check_size_bytes(self, size_bytes: int, filename: str = "") -> tuple[bool, str]:
        max_mb = float(self.g_cfg.get("max_file_size_mb", 25))
        size_mb = max(size_bytes, 0) / (1024 * 1024)
        if size_mb > max_mb:
            return False, f"BLOCKED_FILE_TOO_LARGE ({size_mb:.2f}MB > {max_mb}MB)"
        return True, "OK"

    @staticmethod
    def check_magic_bytes(data: bytes, extension: str) -> tuple[bool, str]:
        """Lightweight magic-byte verification to catch misnamed/corrupt binary payloads."""
        ext = extension.lower()
        if not data:
            return False, "EMPTY_FILE"
        if ext == ".pdf" and not data.lstrip()[:5].startswith(b"%PDF-"):
            return False, "CORRUPT_PDF_HEADER"
        if ext == ".docx" and not data[:4].startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
            return False, "CORRUPT_DOCX_HEADER"
        if ext == ".png" and not data.startswith(b"\x89PNG\r\n\x1a\n"):
            return False, "CORRUPT_PNG_HEADER"
        if ext in (".jpg", ".jpeg") and not data.startswith(b"\xff\xd8\xff"):
            return False, "CORRUPT_JPEG_HEADER"
        if ext in (".tif", ".tiff") and not data[:4] in (b"II*\x00", b"MM\x00*"):
            return False, "CORRUPT_TIFF_HEADER"
        if ext == ".bmp" and not data.startswith(b"BM"):
            return False, "CORRUPT_BMP_HEADER"
        if ext == ".webp" and not (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
            return False, "CORRUPT_WEBP_HEADER"
        return True, "OK"

    def scan_indirect_injection(self, text: str) -> list[str]:
        if not self.g_cfg.get("quarantine_prompt_injection", True):
            return []
        normalized = unicodedata.normalize("NFKC", text or "")
        normalized = re.sub(r"[\u200b-\u200f\ufeff]", "", normalized)
        collapsed = re.sub(r"\s+", " ", normalized).lower()
        hits: list[str] = []
        for pat in self.INJECTION_PATTERNS:
            if re.search(pat, collapsed):
                hits.append(f"INDIRECT_INJECTION_DETECTED:{pat}")
        return hits

    def mask_pii(self, text: str) -> str:
        """Basic regex redaction before outbound LLM calls (pair with NER/DLP for HIPAA Safe Harbor)."""
        if not self.g_cfg.get("mask_pii_before_llm", True):
            return text or ""
        out = text or ""
        out = re.sub(r"\b\d{3}-\d{2}-\d{4}\b", "[REDACTED_SSN]", out)
        out = re.sub(r"(?<!\d)(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}(?!\d)", "[REDACTED_PHONE]", out)
        out = re.sub(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b", "[REDACTED_EMAIL]", out)
        return out
