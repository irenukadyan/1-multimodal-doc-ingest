"""Upstream null-rate drift report per document type with min-sample gating."""
from __future__ import annotations

DEFAULT_FIELDS = ("dob", "facility", "patient_name", "mrn")


def _normalize_fields_row(fields_dict: dict) -> dict:
    """Support both pipeline field dicts and PartyIdentity.to_dict() structures."""
    if not isinstance(fields_dict, dict):
        return {}
    out = dict(fields_dict)
    if not out.get("patient_name") and out.get("name"):
        out["patient_name"] = out["name"]
    if not out.get("mrn") and isinstance(out.get("identifiers"), list):
        for ident in out["identifiers"]:
            if isinstance(ident, dict) and ident.get("type") in ("mrn", "lab_patient_id") and ident.get("value"):
                out["mrn"] = ident["value"]
                break
    return out


def null_rate_report(
    rows: list[tuple[str, dict]],
    fields: tuple[str, ...] = DEFAULT_FIELDS,
    threshold: float = 0.2,
    min_samples: int = 5,
) -> dict:
    by_type: dict[str, list[dict]] = {}
    for doc_type, fields_dict in rows:
        by_type.setdefault(doc_type or "unknown", []).append(_normalize_fields_row(fields_dict))

    report: dict[str, dict] = {}
    for doc_type, items in by_type.items():
        count = len(items)
        rates = {
            f: round(sum(1 for item in items if not item.get(f)) / count, 3)
            for f in fields
        }
        sufficient = count >= min_samples
        alerts = [f for f, r in rates.items() if r > threshold] if sufficient else []
        report[doc_type] = {
            "count": count,
            "sufficient_samples": sufficient,
            "null_rates": rates,
            "alerts": alerts,
        }
    return {
        "threshold": threshold,
        "min_samples": min_samples,
        "by_doc_type": report,
        "alert": any(v["alerts"] for v in report.values()),
    }
