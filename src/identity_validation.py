"""Identifier format validation and per-field OCR confidence capping."""
from __future__ import annotations

import math
import re
from datetime import date

from src.identity_models import PartyIdentity

PATTERNS: dict[str, re.Pattern[str]] = {
    "provider.mrn": re.compile(r"^(?:[A-Z]{1,4}\d{4,12}|\d{3,12})$"),
    "provider.billing_account": re.compile(r"^[A-Z0-9]{5,14}$"),
    "payer.member": re.compile(r"^[A-Z0-9]{6,16}$"),
    "lab.patient": re.compile(r"^[A-Z0-9]{5,14}$"),
    "provider.accession": re.compile(r"^[A-Z0-9]{3,16}$"),
}

_CONFIDENCE_FIELDS = {
    "name",
    "dob",
    "mrn",
    "account_number",
    "member_id",
    "lab_patient_id",
}


def validate_identity(ident: PartyIdentity, today: date | None = None) -> list[str]:
    """Return issue codes for suspect identifier formats or implausible DOB."""
    issues: list[str] = []
    ref_year = (today or date.today()).year
    for i in ident.identifiers:
        pat = PATTERNS.get(i.namespace)
        if pat and not pat.match(i.value):
            issues.append(f"FORMAT_SUSPECT:{i.type}")
    if ident.dob:
        try:
            y = int(ident.dob[:4])
            if y < 1900 or y > ref_year:
                issues.append("DOB_IMPLAUSIBLE")
        except ValueError:
            issues.append("DOB_IMPLAUSIBLE")
    return issues


def confidence_cap(
    ident: PartyIdentity,
    auto_min: float = 0.90,
    review_min: float = 0.75,
) -> tuple[str, str | None]:
    """Return (cap, reason): AUTO | REVIEW | UNUSABLE based on worst identity field."""
    conf = getattr(ident, "field_confidence", None) or {}
    relevant = {
        k: float(v)
        for k, v in conf.items()
        if k in _CONFIDENCE_FIELDS
        and isinstance(v, (int, float))
        and not isinstance(v, bool)
        and math.isfinite(v)
    }
    if not relevant:
        return ("AUTO", None)
    worst = min(relevant.values())
    if worst < review_min:
        return ("UNUSABLE", f"OCR_LOW_CONFIDENCE:{worst:.2f}")
    if worst < auto_min:
        return ("REVIEW", f"OCR_MEDIUM_CONFIDENCE:{worst:.2f}")
    return ("AUTO", None)
