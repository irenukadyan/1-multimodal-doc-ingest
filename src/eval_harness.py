"""O(n) evaluation harness against labeled ground-truth corpus."""
from __future__ import annotations

from collections import Counter, defaultdict


def evaluate(records: list[dict]) -> dict:
    """Evaluate identity resolution predictions.

    Each record: {true_patient, predicted_master, status, doc_type, scan_quality?}.
    """
    total = len(records)
    auto_count = 0
    correct_count = 0
    false_merge_count = 0
    review_count = 0
    unconfirmed_no_master = 0
    missed_link_count = 0
    by_type: dict[str, Counter] = defaultdict(Counter)
    by_quality: dict[str, Counter] = defaultdict(Counter)

    for r in records:
        status = r.get("status", "")
        dt = r.get("doc_type", "?")
        sq = r.get("scan_quality", "unknown")
        pred = r.get("predicted_master")
        truth = r.get("true_patient")

        by_type[dt]["total"] += 1
        by_quality[sq]["total"] += 1

        if status == "CONFIRMED":
            if not pred:
                unconfirmed_no_master += 1
                by_type[dt]["confirmed_missing_master"] += 1
                by_quality[sq]["confirmed_missing_master"] += 1
                continue
            auto_count += 1
            by_type[dt]["auto_linked"] += 1
            by_quality[sq]["auto_linked"] += 1
            if pred == truth:
                correct_count += 1
                by_type[dt]["correct"] += 1
                by_quality[sq]["correct"] += 1
            else:
                false_merge_count += 1
                by_type[dt]["false_merge"] += 1
                by_quality[sq]["false_merge"] += 1
        elif status == "PENDING_HITL":
            review_count += 1
            by_type[dt]["review"] += 1
            by_quality[sq]["review"] += 1
        elif status in ("NEW_ENTITY", "UNLINKED") and pred != truth:
            missed_link_count += 1
            by_type[dt]["missed_link"] += 1
            by_quality[sq]["missed_link"] += 1

    return {
        "total": total,
        "auto_linked": auto_count,
        "correct": correct_count,
        "review": review_count,
        "false_merges": false_merge_count,
        "missed_links": missed_link_count,
        "confirmed_missing_master": unconfirmed_no_master,
        "false_merge_rate": round(false_merge_count / max(total, 1), 4),
        "auto_link_precision": round(correct_count / max(auto_count, 1), 4),
        "review_rate": round(review_count / max(total, 1), 4),
        "by_doc_type": {k: dict(v) for k, v in by_type.items()},
        "by_scan_quality": {k: dict(v) for k, v in by_quality.items()},
    }
