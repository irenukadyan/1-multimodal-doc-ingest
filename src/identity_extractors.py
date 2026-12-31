"""Deterministic, role-labelled identity-block extraction.

Handles clinical note/discharge/radiology/lab footer blocks, itemized bills,
and CMS-1500 claims. Separates patient vs guarantor vs insured roles and keeps
MRNs, lab patient IDs, accounts, and member IDs in distinct namespaces/scopes.
"""
from __future__ import annotations

import re

from src.identity_models import Identifier, PartyIdentity
from src.identity_normalize import name_similarity, normalize_dob, normalize_identifier

NS = {
    "mrn": "provider.mrn",
    "lab_patient_id": "lab.patient",
    "account_number": "provider.billing_account",
    "member_id": "payer.member",
    "encounter": "provider.encounter",
    "accession": "provider.accession",
}

DEFAULT_FACILITIES = [
    "Riverbend Regional Medical Center",
    "St. Aurelia Community Hospital",
    "Pinecrest University Hospital",
]


def _facility(text: str, facilities: list[str] | None = None) -> str | None:
    pool = facilities if facilities else DEFAULT_FACILITIES
    low = text.lower()
    for f in pool:
        if f.lower() in low:
            return f
    m = re.search(r"SERVICE FACILITY LOCATION INFORMATION\s*\n([A-Z][A-Z .,&'\-]+)", text)
    return m.group(1).strip().title() if m else None


def _clean_payer_name(raw: str | None) -> str | None:
    if not raw:
        return None
    s = raw.strip()
    # Drop trailing parenthetical "(Synthetic ...)" or extra columns like "KEVIN CALHOUN, MD"
    s = re.sub(r"\s*\([^)]*$", "", s)
    s = re.sub(r"\s*\([^)]*\).*$", "", s)
    s = re.sub(r"^(?:NO|YES)(?:\s+(?:NO|YES))*\s+", "", s, flags=re.I)
    s = re.split(r"\s{2,}", s)[0].strip()
    return s[:80] or None


def _payer(text: str) -> str | None:
    """Best-effort payer name extraction to scope member_id values."""
    m = re.search(
        r"(?:Primary insurance|PAYER|INSURANCE(?: PLAN)?|PLAN NAME)\s*[:\n]\s*([^\n]+)",
        text,
        re.I,
    )
    if m:
        return _clean_payer_name(m.group(1))
    return None


def _id(type_: str, value: str, scope: str | None = None) -> Identifier | None:
    v = normalize_identifier(value)
    return Identifier(type_, NS[type_], v, scope) if v else None


def _footer_block(text: str, facility: str | None) -> PartyIdentity | None:
    """Label-driven PATIENT / DOB / (optional SEX) / MRN | LAB PATIENT ID block.

    Supports both stacked vertical layout (OCR/line-by-line) and horizontal
    tabular layout produced by `pdfplumber.extract_text(layout=True)`.
    """
    # 1. Horizontal columnar header:
    #    PATIENT   DOB   [SEX]   MRN|LAB PATIENT ID   [ENCOUNTER|ACCESSION]
    #    Miranda, Madeline J 03/19/1956 [F] RB5981233 E297152
    hm = re.search(
        r"PATIENT\s+DOB\s+(?:SEX\s+)?(?P<id_lbl>MRN|LAB PATIENT ID)(?:\s+(?P<extra_lbl>ENCOUNTER|ACCESSION))?[^\n]*\n\s*(?P<row>[^\n]+)",
        text,
    )
    if hm:
        row = hm.group("row").strip()
        dm = re.search(
            r"^(?P<name>.+?)\s+(?P<dob>\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2}|[A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4})\s+(?:(?P<sex>[MFUX])\s+)?(?P<id_val>[A-Za-z0-9\-]+)(?:\s+(?P<extra_val>[A-Za-z0-9\-]+))?",
            row,
        )
        if dm:
            p = PartyIdentity(
                "patient",
                name=dm.group("name").strip(),
                dob=normalize_dob(dm.group("dob")),
                facility=facility,
                raw={"source": "columnar_identity_block", "dob_raw": dm.group("dob").strip()},
            )
            lab_org = re.search(
                r"(?:^|\n)\s*([A-Z][A-Za-z &]+(?:Laboratories|Diagnostic Services|Labs))",
                text,
            )
            scope_lab = lab_org.group(1).strip() if lab_org else facility
            id_type = "lab_patient_id" if hm.group("id_lbl") == "LAB PATIENT ID" else "mrn"
            id_scope = scope_lab if id_type == "lab_patient_id" else facility
            primary_id = _id(id_type, dm.group("id_val"), id_scope)
            if primary_id:
                p.identifiers.append(primary_id)
            if hm.group("extra_lbl") and dm.group("extra_val"):
                extra_type = hm.group("extra_lbl").lower()
                extra_id = _id(extra_type, dm.group("extra_val"), facility)
                if extra_id and extra_id.key() not in {x.key() for x in p.identifiers}:
                    p.identifiers.append(extra_id)
            return p

    # 2. Stacked vertical block (OCR / plain text, including Azure merged "DOB SEX" column)
    m = re.search(r"PATIENT\s*\n([^\n]+)\s*\nDOB(?:\s+SEX)?\s*\n([^\n]+)", text)
    if not m:
        return None
    tail = text[m.end(): m.end() + 500]
    stop = re.search(r"\n(?:ITEMIZED STATEMENT|HEALTH INSURANCE CLAIM FORM|Guarantor)\b", tail)
    if stop:
        tail = tail[: stop.start()]

    dob_raw = re.sub(r"\s+[MFUX]\s*$", "", m.group(2).strip())
    # Note: after flattening HTML tables (prebuilt-layout), MRN may appear in tail with newline value
    p = PartyIdentity(
        "patient",
        name=m.group(1).strip(),
        dob=normalize_dob(dob_raw),
        facility=facility,
        raw={"source": "footer_identity_block", "dob_raw": dob_raw},
    )
    lab_org = re.search(r"(?:^|\n)\s*([A-Z][A-Za-z &]+(?:Laboratories|Diagnostic Services|Labs))\s*(?:\n|$)", text)
    scope_lab = lab_org.group(1).strip() if lab_org else facility

    for label, id_type, scope in (
        ("MRN", "mrn", facility),
        ("LAB PATIENT ID", "lab_patient_id", scope_lab),
        ("ACCESSION", "accession", facility),
        ("ENCOUNTER", "encounter", facility),
    ):
        mm = re.search(r"(?<!\w)" + label + r"\s*[:\n]\s*([A-Za-z0-9\-]+)", tail)
        if mm:
            ident = _id(id_type, mm.group(1), scope)
            if ident and ident.key() not in {x.key() for x in p.identifiers}:
                p.identifiers.append(ident)
    return p


def _bill(text: str, facility: str | None) -> list[PartyIdentity]:
    parties: list[PartyIdentity] = []
    name_pat = r"([A-Za-z][A-Za-z '\-\.]+?)"

    # 1. Try columnar pdfplumber(layout=True) bill header first
    #    Account number MUST contain at least one digit so surnames aren't split into acct.
    c_pat = re.search(
        r"PATIENT\s+ACCOUNT\s*[#:=]+[^\n]*\n\s*(?P<name>[A-Za-z][A-Za-z '\-\.,]+?)\s+(?P<acct>(?=[A-Za-z0-9\-]*\d)[A-Za-z0-9\-]+)\b",
        text,
    )
    c_guar = re.search(
        r"Guarantor\s+Primary insurance[^\n]*\n\s*(?P<gline>[^\n]+)\n\s*(?P<addr>[^\n]+)\n\s*(?P<csz>[^\n]+)",
        text,
        re.I,
    )
    if c_pat:
        pat_name = c_pat.group("name").strip()
        g_name = None
        g_zip = None
        payer_scope = _payer(text)
        if c_guar:
            g_cols = re.split(r"\s{2,}", c_guar.group("gline").strip())
            if g_cols:
                g_name = g_cols[0].strip()
            if len(g_cols) >= 2 and not payer_scope:
                payer_scope = _clean_payer_name(g_cols[1])
            zm = re.search(r"\b(\d{5}(?:-\d{4})?)\b", c_guar.group("csz"))
            if zm:
                g_zip = zm.group(1)[:5]
        mem = re.search(r"Member ID\s+([A-Za-z0-9\-]+)", text)
        same_as_guarantor = bool(
            g_name and (name_similarity(g_name, pat_name) or 0.0) >= 0.90
        )
        p = PartyIdentity(
            "patient",
            name=pat_name,
            facility=facility,
            postal_code=g_zip if same_as_guarantor else None,
            raw={"source": "bill_columnar_patient_block"},
        )
        for ident in (
            _id("account_number", c_pat.group("acct"), facility),
            _id("member_id", mem.group(1), payer_scope) if mem else None,
        ):
            if ident:
                p.identifiers.append(ident)
        parties.append(p)
        if g_name and not same_as_guarantor:
            parties.append(
                PartyIdentity(
                    "guarantor",
                    name=g_name,
                    postal_code=g_zip,
                    raw={"source": "bill_columnar_guarantor_block"},
                )
            )
        return parties

    # 2. Stacked vertical bill block (OCR / plain text — tolerates OCR `#` -> `=` / `:`)
    g = re.search(
        rf"Guarantor\s*\n{name_pat}\s*\n[^\n]+\n[^\n]*?(\d{{5}}(?:-\d{{4}})?)",
        text,
    )
    pat = re.search(
        rf"PATIENT\s*\n{name_pat}\s*\nACCOUNT\s*[#:=]+\s*\n([A-Za-z0-9\-]+)",
        text,
        re.S,
    )
    mem = re.search(r"Member ID\s+([A-Za-z0-9\-]+)", text)
    payer_scope = _payer(text)

    if pat:
        pat_name = pat.group(1).strip()
        same_as_guarantor = bool(
            g and (name_similarity(g.group(1).strip(), pat_name) or 0.0) >= 0.90
        )
        postal = g.group(2)[:5] if (g and same_as_guarantor) else None
        p = PartyIdentity(
            "patient",
            name=pat_name,
            facility=facility,
            postal_code=postal,
            raw={"source": "bill_patient_block"},
        )
        for ident in (
            _id("account_number", pat.group(2), facility),
            _id("member_id", mem.group(1), payer_scope) if mem else None,
        ):
            if ident:
                p.identifiers.append(ident)
        parties.append(p)

    if g:
        g_name = g.group(1).strip()
        if not pat or (name_similarity(g_name, pat.group(1).strip()) or 0.0) < 0.90:
            parties.append(
                PartyIdentity(
                    "guarantor",
                    name=g_name,
                    postal_code=g.group(2)[:5],
                    raw={"source": "bill_guarantor_block"},
                )
            )
    return parties


def _cms1500(text: str, facility: str | None) -> list[PartyIdentity]:
    parties: list[PartyIdentity] = []
    patient_section = text.split("32. SERVICE FACILITY")[0]
    zipm = re.search(r"CITY / STATE / ZIP CODE[^\n]*\n[^\n]*?(\d{5}(?:-\d{4})?)", patient_section)
    payer_scope = _payer(text)
    if not payer_scope:
        pm = re.search(r"11c\. INSURANCE PLAN NAME[^\n]*\n([^\n]+)", text)
        if pm:
            # Take the right-most column on the 11c line (after "NO  NO NO   ")
            payer_scope = _clean_payer_name(re.split(r"\s{2,}", pm.group(1).strip())[-1])

    # 1. Columnar CMS-1500 (pdfplumber layout=True)
    row_234 = re.search(
        r"2\. PATIENT'S NAME[^\n]*3\. PATIENT'S BIRTH DATE[^\n]*\n\s*(?P<row>[^\n]+)",
        text,
    )
    if row_234:
        rm = re.search(
            r"^(?P<pname>.+?)\s{2,}(?P<dob>\d{2}\s+\d{2}\s+\d{2,4})(?:\s+[MFUX])?(?:\s{2,}(?P<iname>.+))?$",
            row_234.group("row").strip(),
        )
        if rm:
            mem_c = re.search(r"1a\. INSURED'S I\.D\. NUMBER[^\n]*\n\s*[^\n]*?\b([A-Z0-9]{6,16})\s*$", text, re.M)
            acct_c = re.search(
                r"26\. PATIENT'S ACCOUNT NO\.[^\n]*\n\s*[^\n]*?\b(?:EIN|SSN)\s+([A-Za-z0-9\-]+)",
                text,
            )
            p = PartyIdentity(
                "patient",
                name=rm.group("pname").strip(),
                dob=normalize_dob(rm.group("dob")),
                facility=facility,
                postal_code=zipm.group(1)[:5] if zipm else None,
                raw={"source": "cms1500_columnar"},
            )
            for ident in (
                _id("member_id", mem_c.group(1), payer_scope) if mem_c else None,
                _id("account_number", acct_c.group(1), facility) if acct_c else None,
            ):
                if ident:
                    p.identifiers.append(ident)
            parties.append(p)
            if rm.group("iname"):
                ins_name = rm.group("iname").strip()
                if (name_similarity(ins_name, p.name) or 0.0) < 0.90:
                    parties.append(PartyIdentity("insured", name=ins_name, raw={"source": "cms1500_columnar"}))
            return parties

    # 2. Stacked vertical CMS-1500 (OCR / plain text)
    name = re.search(r"2\. PATIENT'S NAME[^\n]*\n([^\n]+)", text)
    dob = re.search(r"3\. PATIENT'S BIRTH DATE[^\n]*\n(\d{2}\s+\d{2}\s+\d{2,4})", text)
    mem = re.search(r"1a\. INSURED'S I\.D\. NUMBER\s*\n([A-Za-z0-9\-]+)", text)
    acct = re.search(r"26\. PATIENT'S ACCOUNT NO\.\s*\n([A-Za-z0-9\-]+)", text)

    if name:
        p = PartyIdentity(
            "patient",
            name=name.group(1).strip(),
            dob=normalize_dob(dob.group(1)) if dob else None,
            facility=facility,
            postal_code=zipm.group(1)[:5] if zipm else None,
            raw={"source": "cms1500"},
        )
        for ident in (
            _id("member_id", mem.group(1), payer_scope) if mem else None,
            _id("account_number", acct.group(1), facility) if acct else None,
        ):
            if ident:
                p.identifiers.append(ident)
        parties.append(p)

    ins = re.search(r"4\. INSURED'S NAME[^\n]*\n([^\n]+)", text)
    if ins and name:
        ins_name = ins.group(1).strip()
        if (name_similarity(ins_name, name.group(1).strip()) or 0.0) < 0.90:
            parties.append(PartyIdentity("insured", name=ins_name, raw={"source": "cms1500"}))
    return parties


def _merge_patient_parties(parties: list[PartyIdentity]) -> list[PartyIdentity]:
    """Merge multiple extracted patient blocks from the same document without losing IDs."""
    patient_blocks = [p for p in parties if p.role == "patient"]
    others = [p for p in parties if p.role != "patient"]
    if len(patient_blocks) <= 1:
        return parties

    primary = patient_blocks[0]
    seen_keys = {i.key() for i in primary.identifiers}
    for extra in patient_blocks[1:]:
        if not primary.name and extra.name:
            primary.name = extra.name
        if not primary.dob and extra.dob:
            primary.dob = extra.dob
        if not primary.facility and extra.facility:
            primary.facility = extra.facility
        if not primary.postal_code and extra.postal_code:
            primary.postal_code = extra.postal_code
        for ident in extra.identifiers:
            if ident.key() not in seen_keys:
                primary.identifiers.append(ident)
                seen_keys.add(ident.key())
    return [primary] + others


def _flatten_html_tables(text: str) -> str:
    """Convert Azure prebuilt-layout HTML <table> blocks into simple label/value lines for regex parsing.

    Leaves the saved Markdown untouched; used only inside extract_parties().
    """
    if "<table" not in text.lower():
        return text

    def _convert_table(match: re.Match[str]) -> str:
        tbl = match.group(0)
        raw_rows = re.findall(r"<tr[^>]*>(.*?)</tr>", tbl, flags=re.I | re.S)
        if not raw_rows:
            return ""
        # Respect rowspan so header cells align with their real column values.
        pending: dict[int, tuple[int, str]] = {}  # col_idx -> (remaining_rows, text)
        grid: list[list[str]] = []
        for tr in raw_rows:
            cell_matches = re.findall(r"<(t[hd])([^>]*)>(.*?)</\1>", tr, flags=re.I | re.S)
            row_cells: dict[int, str] = {}
            col = 0
            for _, attrs, inner in cell_matches:
                while col in pending:
                    rem, ptxt = pending[col]
                    row_cells[col] = ptxt
                    if rem <= 1:
                        del pending[col]
                    else:
                        pending[col] = (rem - 1, ptxt)
                    col += 1
                clean = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", inner)).strip()
                row_cells[col] = clean
                rs_m = re.search(r'rowspan\s*=\s*["\']?(\d+)', attrs, flags=re.I)
                if rs_m and int(rs_m.group(1)) > 1:
                    pending[col] = (int(rs_m.group(1)) - 1, clean)
                col += 1
            for pcol in list(pending.keys()):
                if pcol not in row_cells:
                    rem, ptxt = pending[pcol]
                    row_cells[pcol] = ptxt
                    if rem <= 1:
                        del pending[pcol]
                    else:
                        pending[pcol] = (rem - 1, ptxt)
            if row_cells:
                width = max(row_cells.keys()) + 1
                grid.append([row_cells.get(i, "") for i in range(width)])

        out_lines: list[str] = []
        if len(grid) >= 2 and len(grid[0]) == len(grid[1]):
            for col_idx in range(len(grid[0])):
                for row in grid:
                    val = row[col_idx] if col_idx < len(row) else ""
                    if val and (not out_lines or out_lines[-1] != val):
                        out_lines.append(val)
        else:
            for r in grid:
                out_lines.extend(c for c in r if c)
        return "\n" + "\n".join(out_lines) + "\n"

    return re.sub(r"<table[^>]*>.*?</table>", _convert_table, text, flags=re.I | re.S)


def extract_parties(
    text: str | None,
    doc_type: str | None = None,
    facilities: list[str] | None = None,
) -> list[PartyIdentity]:
    content = _flatten_html_tables(text or "")
    facility = _facility(content, facilities)
    parties: list[PartyIdentity] = []
    fb = _footer_block(content, facility)
    if fb:
        parties.append(fb)
    if doc_type == "itemized_bill" or re.search(r"(?:ITEMIZED|EMIZED)\s+STATEMENT|PATIENT\s+ACCOUNT\s*[#:=]+|ACCOUNT\s*[#:=]+\s*\n\s*\d+", content, re.I):
        parties.extend(_bill(content, facility))
    if doc_type == "cms1500_claim" or re.search(r"HEALTH\s+INSURANCE\s+CLAIM\s+FORM", content, re.I):
        parties.extend(_cms1500(content, facility))
    return _merge_patient_parties(parties)


def patient_identity(
    text: str | None,
    doc_type: str | None = None,
    facilities: list[str] | None = None,
) -> PartyIdentity | None:
    for p in extract_parties(text, doc_type, facilities):
        if p.role == "patient":
            return p
    return None
