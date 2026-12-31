"""Deterministic identity normalization (DOB, name parsing, similarity, facility)."""
from __future__ import annotations

import re
from datetime import date
from difflib import SequenceMatcher

_MONTHS: dict[str, int] = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

_SUFFIXES = {"JR", "SR", "II", "III", "IV", "V", "MD", "DO", "DDS", "PHD", "ESQ"}


def normalize_identifier(v: object) -> str | None:
    cleaned = re.sub(r"[^A-Z0-9]", "", str(v or "").upper())
    return cleaned or None


def normalize_dob(v: object, today: date | None = None) -> str | None:
    """Normalize common US/ISO/named-month DOB formats to ISO yyyy-mm-dd.

    Rejects invalid dates, bogus month spellings, and future dates.
    For 2-digit years, pivots to 19xx if the 20xx candidate would be after `today`.
    """
    if not v:
        return None
    ref_today = today or date.today()
    s = str(v).strip()

    # Named month: e.g. "Mar 19, 1956" or "March 19 1956"
    m = re.fullmatch(r"([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})", s)
    if m:
        mo = _MONTHS.get(m.group(1).lower())
        if not mo:
            return None
        try:
            dt = date(int(m.group(3)), mo, int(m.group(2)))
        except ValueError:
            return None
        return dt.isoformat() if dt <= ref_today else None

    # ISO yyyy-mm-dd
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        y, mo, d = map(int, m.groups())
    else:
        # US numeric: MM/DD/YYYY, MM/DD/YY, MM DD YYYY, MM-DD-YYYY
        m = re.fullmatch(r"(\d{1,2})[\s/\-](\d{1,2})[\s/\-](\d{2}|\d{4})", s)
        if not m:
            return None
        mo, d, y = map(int, m.groups())
        if y < 100:
            try:
                cand_2000 = date(2000 + y, mo, d)
                y = 2000 + y if cand_2000 <= ref_today else 1900 + y
            except ValueError:
                # Leap day like 02/29/00 or invalid calendar date
                y = 1900 + y if y > (ref_today.year % 100) else 2000 + y

    try:
        dt = date(y, mo, d)
    except ValueError:
        return None
    return dt.isoformat() if dt <= ref_today else None


def parse_name(v: object) -> tuple[str | None, str | None, str | None]:
    """Return (last, first, middle_initial) uppercased; strips suffixes in all formats."""
    if not v:
        return (None, None, None)
    s = re.sub(r"[^A-Za-z,\s\-']", " ", str(v)).upper()
    s = " ".join(s.split())
    if "," in s:
        last_raw, rest = [p.strip() for p in s.split(",", 1)]
        last_parts = [p for p in last_raw.split() if p not in _SUFFIXES]
        last = " ".join(last_parts) or None
        parts = [p for p in rest.replace(",", " ").split() if p not in _SUFFIXES]
        first = parts[0] if parts else None
        mid = parts[1][0] if len(parts) > 1 else None
        return (last, first, mid)
    parts = [p for p in s.split() if p not in _SUFFIXES]
    if len(parts) >= 2:
        return (parts[-1], parts[0], parts[1][0] if len(parts) > 2 else None)
    return (parts[0] if parts else None, None, None)


def name_similarity(a: object, b: object) -> float | None:
    la, fa, ma = parse_name(a)
    lb, fb, mb = parse_name(b)
    if not la or not lb:
        return None
    last = SequenceMatcher(None, la, lb).ratio()
    if fa and fb:
        if (len(fa) == 1 or len(fb) == 1) and fa[0] == fb[0]:
            first = 0.85
        else:
            first = SequenceMatcher(None, fa, fb).ratio()
    else:
        # Missing first name is weak partial evidence; must NOT hit >=0.85 alone.
        first = 0.50
    score = 0.55 * last + 0.45 * first
    if ma and mb and ma != mb:
        score -= 0.05
    return round(max(0.0, min(1.0, score)), 4)


def normalize_facility(v: object) -> str | None:
    return " ".join(re.sub(r"[^A-Z0-9 ]", " ", str(v or "").upper()).split()) or None
