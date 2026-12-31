"""Text-quality gate: digital PDF != usable text. Route by measurement, not file type."""
from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass
class QualityAssessment:
    route: str  # TEXT | OCR
    reasons: list[str] = field(default_factory=list)
    metrics: dict = field(default_factory=dict)


def assess_text(
    text: str | None,
    pages: int = 1,
    min_chars_per_page: int = 200,
    max_garbled_ratio: float = 0.05,
    min_words: int = 20,
) -> QualityAssessment:
    """Measure text density, control/replacement chars (CRLF-safe), and word count."""
    content = text or ""
    stripped = content.strip()
    chars = len(stripped)
    safe_pages = max(int(pages or 1), 1)
    cpp = chars / safe_pages
    garbled = sum(1 for ch in content if ord(ch) < 32 and ch not in "\n\t\r") + content.count("\ufffd")
    garbled_ratio = garbled / max(chars, 1)
    words = re.findall(r"[A-Za-z]{2,}", content)
    metrics = {
        "chars": chars,
        "chars_per_page": round(cpp, 1),
        "garbled_ratio": round(garbled_ratio, 4),
        "word_count": len(words),
    }
    reasons: list[str] = []
    if cpp < min_chars_per_page:
        reasons.append("LOW_TEXT_DENSITY")
    if garbled_ratio > max_garbled_ratio:
        reasons.append("GARBLED_TEXT_LAYER")
    if chars > 0 and len(words) < min_words:
        reasons.append("FEW_WORDS")
    return QualityAssessment("OCR" if reasons else "TEXT", reasons, metrics)
