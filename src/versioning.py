"""Folder-hierarchy metadata extraction, logical document grouping, and retention lifecycle.

Handles real-world nested contract/clinical repositories such as:
    contracts/2024/Aetna/Hospital_A/Inpatient_Contract.pdf
    contracts/2025/Aetna/Hospital_A/Inpatient_Contract.pdf
    contracts/2026/Aetna/Hospital_A/Inpatient_Contract_v2.pdf

Extracts temporal & organizational metadata deterministically without an LLM,
assigns a stable `logical_doc_id` across yearly versions and in-place edits, and
evaluates configurable retention windows (`retention_years`, e.g., 3 or 5 years).
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

YEAR_SEG_RX = re.compile(r"^(?:FY|CY|YR)?((?:19|20)\d{2})$", re.I)
YEAR_INLINE_RX = re.compile(r"(?:^|[^0-9])(?:FY|CY)?((?:19|20)\d{2})(?:[^0-9]|$)", re.I)
EFFECTIVE_DATE_RX = re.compile(
    r"\b(?:Effective\s+Date|Date\s+of\s+Service|Service\s+Date|Collection\s+Date|Contract\s+Date|Report\s+Date)"
    r"\s*[:#-]?\s*((?:19|20)\d{2}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/](?:19|20)\d{2})\b",
    re.I,
)
EXPIRATION_DATE_RX = re.compile(
    r"\b(?:Expiration\s+Date|End\s+Date|Term\s+End|Expires\s+On|Valid\s+Through)"
    r"\s*[:#-]?\s*((?:19|20)\d{2}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/](?:19|20)\d{2})\b",
    re.I,
)
AMENDMENT_RX = re.compile(r"\b(?:amendment|addendum|rider|supplement)\b", re.I)
VERSION_TOKEN_RX = re.compile(
    r"(?:[_\-\s]+(?:fy|cy)?(?:19|20)\d{2}|[_\-\s]+v\d+(?:\.\d+)?|[_\-\s]+rev\d+|[_\-\s]+final|[_\-\s]+draft)",
    re.I,
)
SEMVER_PARSE_RX = re.compile(r"(?:^|[_\-\s])(?:v|ver|version|rev|r)[_\-\s]?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:$|[_\-\s.])", re.I)
AMENDMENT_NUM_RX = re.compile(r"\b(?:amendment|addendum)\s*(?:#|no\.?\s*)?(\d+)\b", re.I)


def parse_source_version(filename: str, text: str = "", explicit: str | float | int | None = None) -> tuple[str | None, float]:
    """Parse an explicit or filename/text version string into `(label, sortable_rank)`.

    Examples:
        `Contract_v2.1.pdf` -> ("v2.1", 2.001)
        `Fee_Schedule_Rev3.pdf` -> ("v3", 3.0)
        `Amendment 4` -> ("v4", 4.0)
    """
    if explicit is not None and str(explicit).strip():
        raw = str(explicit).strip()
        m = re.search(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?", raw)
        if m:
            maj, mi, pa = int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0)
            return raw, maj + mi / 1000.0 + pa / 1_000_000.0
        return raw, 0.0

    for target in (filename or "", (text or "")[:1500]):
        m = SEMVER_PARSE_RX.search(target)
        if m:
            maj, mi, pa = int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0)
            label = f"v{maj}" + (f".{mi}" if m.group(2) is not None else "") + (f".{pa}" if m.group(3) is not None else "")
            return label, maj + mi / 1000.0 + pa / 1_000_000.0

    for target in (filename or "", (text or "")[:1500]):
        m_a = AMENDMENT_NUM_RX.search(target)
        if m_a:
            num = int(m_a.group(1))
            return f"amendment-{num}", float(num)

    return None, 0.0


def _normalize_date(raw: str | None) -> str | None:
    """Convert YYYY-MM-DD, YYYY/MM/DD, or MM/DD/YYYY into ISO YYYY-MM-DD."""
    if not raw:
        return None
    s = raw.strip()
    m_iso = re.match(r"^((?:19|20)\d{2})[-/](\d{1,2})[-/](\d{1,2})$", s)
    if m_iso:
        y, mo, d = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    m_us = re.match(r"^(\d{1,2})[-/](\d{1,2})[-/]((?:19|20)\d{2})$", s)
    if m_us:
        mo, d, y = int(m_us.group(1)), int(m_us.group(2)), int(m_us.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    return None


def _extract_year_from_date(iso_date: str | None) -> int | None:
    if not iso_date or len(iso_date) < 4:
        return None
    try:
        return int(iso_date[:4])
    except ValueError:
        return None


def extract_hierarchy_metadata(
    *,
    source_uri: str,
    filename: str,
    text: str = "",
    source_metadata: dict[str, Any] | None = None,
    folder_hierarchy_roles: list[str] | None = None,
) -> dict[str, Any]:
    """Extract relative path, folder hierarchy roles (year/payer/provider), and temporal dates."""
    meta = source_metadata if isinstance(source_metadata, dict) else {}
    roles = list(folder_hierarchy_roles or ["year", "payer", "provider"])

    rel_path = str(meta.get("relative_path") or "").replace("\\", "/").strip("/")
    root_dir = meta.get("root_dir")
    if not rel_path and root_dir and source_uri:
        try:
            rel_path = Path(source_uri).resolve().relative_to(Path(root_dir).resolve()).as_posix()
        except Exception:
            rel_path = ""

    # Fallback: derive folder segments from source_uri parent directories if no root_dir
    if rel_path:
        parts = [p for p in rel_path.split("/") if p]
        folder_segments = parts[:-1] if len(parts) > 1 else []
    else:
        p = Path(source_uri) if source_uri else Path(filename)
        folder_segments = [seg for seg in p.parent.parts if seg not in ("/", "\\", ".", "") and not seg.endswith(":\\")][-4:]

    # 1. Extract dates from text or explicit source metadata
    eff_date = _normalize_date(str(meta.get("effective_date") or ""))
    if not eff_date and text:
        m_eff = EFFECTIVE_DATE_RX.search(text[:6000])
        if m_eff:
            eff_date = _normalize_date(m_eff.group(1))

    exp_date = _normalize_date(str(meta.get("expiration_date") or ""))
    if not exp_date and text:
        m_exp = EXPIRATION_DATE_RX.search(text[:6000])
        if m_exp:
            exp_date = _normalize_date(m_exp.group(1))

    # 2. Extract effective_year with clear precedence:
    #    explicit metadata > year folder segment > filename year > text effective_date
    effective_year: int | None = None
    year_seg_idx: int | None = None
    if meta.get("effective_year") is not None:
        try:
            effective_year = int(meta["effective_year"])
        except (TypeError, ValueError):
            effective_year = None

    for idx, seg in enumerate(folder_segments):
        m_yr = YEAR_SEG_RX.match(seg.strip())
        if m_yr:
            year_seg_idx = idx
            if effective_year is None:
                effective_year = int(m_yr.group(1))
            break

    if effective_year is None:
        m_fn = YEAR_INLINE_RX.search(filename or "")
        if m_fn:
            effective_year = int(m_fn.group(1))

    if effective_year is None and eff_date:
        effective_year = _extract_year_from_date(eff_date)

    # 3. Map folder segments relative to the year segment using `folder_hierarchy_roles`
    #    e.g. ["year", "payer", "provider"] on 2026/Aetna/Hospital_A -> payer=Aetna, provider=Hospital_A
    payer = meta.get("payer")
    provider = meta.get("provider")
    mapped_roles: dict[str, str] = {}

    if year_seg_idx is not None and "year" in roles:
        role_year_idx = roles.index("year")
        for r_idx, r_name in enumerate(roles):
            seg_idx = year_seg_idx + (r_idx - role_year_idx)
            if 0 <= seg_idx < len(folder_segments) and r_name != "year":
                mapped_roles[r_name] = folder_segments[seg_idx]
    elif folder_segments:
        non_year_roles = [r for r in roles if r != "year"]
        for seg, r_name in zip(folder_segments, non_year_roles):
            if not YEAR_SEG_RX.match(seg.strip()):
                mapped_roles[r_name] = seg

    payer = str(payer or mapped_roles.get("payer") or "").strip() or None
    provider = str(provider or mapped_roles.get("provider") or "").strip() or None

    is_amendment = bool(
        meta.get("is_amendment")
        or AMENDMENT_RX.search(filename or "")
        or AMENDMENT_RX.search((text or "")[:1500])
    )

    source_version_label, source_version_rank = parse_source_version(
        filename,
        text,
        explicit=meta.get("source_version"),
    )
    raw_mtime = meta.get("source_mtime")
    source_mtime: float | None = None
    if raw_mtime is not None:
        try:
            source_mtime = float(raw_mtime)
        except (TypeError, ValueError):
            source_mtime = None

    return {
        "relative_path": rel_path or filename,
        "folder_segments": folder_segments,
        "effective_year": effective_year,
        "effective_date": eff_date,
        "expiration_date": exp_date,
        "source_version": source_version_label,
        "source_version_rank": source_version_rank,
        "source_mtime": source_mtime,
        "payer": payer,
        "provider": provider,
        "is_amendment": is_amendment,
    }


def normalize_doc_family_stem(filename: str) -> str:
    """Strip year/version tokens so `Contract_2024.pdf` and `Contract_2026_v2.pdf` share one stem."""
    stem = Path(filename or "document").stem
    cleaned = VERSION_TOKEN_RX.sub("", stem)
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", cleaned).strip("_").lower()
    return cleaned or stem.lower()


def compute_logical_doc_id(
    *,
    tenant_id: str,
    master_id: str | None,
    doc_type: str,
    filename: str,
    payer: str | None = None,
    provider: str | None = None,
    is_amendment: bool = False,
) -> str:
    """Compute a stable logical document group ID shared across yearly versions & edits.

    Example:
        contracts/2024/Aetna/Hospital_A/Inpatient_Contract.pdf
        contracts/2026/Aetna/Hospital_A/Inpatient_Contract_2026.pdf
    both map to the exact same `LDOC-<16hex>` logical document ID.
    """
    family = normalize_doc_family_stem(filename)
    key_parts = [
        (tenant_id or "default").strip().lower(),
        (master_id or "UNASSIGNED").strip().upper(),
        (payer or "").strip().lower(),
        (provider or "").strip().lower(),
        (doc_type or "general_document").strip().lower(),
        "amendment" if is_amendment else "base",
        family,
    ]
    digest = hashlib.sha256("|".join(key_parts).encode("utf-8")).hexdigest()[:16].upper()
    return f"LDOC-{digest}"


def is_within_retention(
    effective_year: int | None,
    *,
    retention_years: int | None,
    reference_year: int | None = None,
) -> bool:
    """Return True if a document version falls inside the configured retention window."""
    if retention_years is None or int(retention_years) <= 0:
        return True
    if effective_year is None:
        return True
    ref_year = int(reference_year) if reference_year is not None else datetime.now(timezone.utc).year
    return int(effective_year) >= (ref_year - int(retention_years))
