"""Multi-field identity scoring (Option C) with strict scoping & safety invariants."""
from __future__ import annotations

from dataclasses import dataclass, field

from src.identity_models import PartyIdentity
from src.identity_normalize import name_similarity, normalize_facility
from src.identity_profiles import HealthcareProfile, get_profile


@dataclass
class CandidateScore:
    master_id: str
    score: float
    field_scores: dict = field(default_factory=dict)
    conflicts: list[str] = field(default_factory=list)
    agreeing_fields: int = 0
    evidence_coverage: float = 0.0
    strong_id_match: bool = False


@dataclass
class Decision:
    status: str                  # AUTO_LINK | REVIEW | NEW_ENTITY
    master_id: str | None = None  # populated ONLY on AUTO_LINK (never REVIEW)
    candidate_master_id: str | None = None
    score: float = 0.0
    reason: str = ""
    evidence: dict = field(default_factory=dict)


def _scopes_match(scope_a: str | None, scope_b: str | None) -> bool:
    """Strict scoping: both sides must carry the same non-empty scope to match."""
    if not scope_a or not scope_b:
        return False
    return scope_a.strip().upper() == scope_b.strip().upper()


def score_candidate(
    incoming: PartyIdentity,
    candidate: PartyIdentity,
    master_id: str,
    profile: HealthcareProfile,
) -> CandidateScore:
    fs: dict[str, float] = {}
    conflicts: list[str] = []
    agreeing = 0
    strong = False

    # Strong identifiers: compare ONLY within identical namespace AND non-empty scope.
    for i in incoming.identifiers:
        if i.type not in profile.strong_identifier_types:
            continue
        for j in candidate.identifiers:
            if j.type not in profile.strong_identifier_types:
                continue
            if i.namespace == j.namespace and _scopes_match(i.scope, j.scope):
                if i.value == j.value:
                    strong = True
                else:
                    conflicts.append(f"{i.type}_conflict")

    sim = name_similarity(incoming.name, candidate.name)
    if sim is not None:
        fs["name"] = sim
        if sim >= 0.85:
            agreeing += 1

    if incoming.dob and candidate.dob:
        fs["dob"] = 1.0 if incoming.dob == candidate.dob else 0.0
        if incoming.dob == candidate.dob:
            agreeing += 1
        elif "dob" in profile.conflict_block_fields:
            conflicts.append("dob_conflict")

    if incoming.facility and candidate.facility:
        fs["facility"] = (
            1.0
            if normalize_facility(incoming.facility) == normalize_facility(candidate.facility)
            else 0.0
        )
        if fs["facility"] == 1.0:
            agreeing += 1

    if incoming.postal_code and candidate.postal_code:
        pa = incoming.postal_code.strip()[:5]
        pb = candidate.postal_code.strip()[:5]
        fs["postal_code"] = 1.0 if pa == pb else 0.0
        if fs["postal_code"] == 1.0:
            agreeing += 1

    total_w = sum(profile.weights.values()) or 1.0
    comparable_w = sum(profile.weights.get(k, 0.0) for k in fs)
    weighted = sum(profile.weights.get(k, 0.0) * v for k, v in fs.items())
    score = round(weighted / comparable_w, 4) if comparable_w else 0.0

    return CandidateScore(
        master_id=master_id,
        score=score,
        field_scores=fs,
        conflicts=sorted(set(conflicts)),
        agreeing_fields=agreeing,
        evidence_coverage=round(comparable_w / total_w, 4),
        strong_id_match=strong,
    )


def decide(
    incoming: PartyIdentity,
    candidates: list[tuple[str, PartyIdentity]],
    profile: HealthcareProfile | str = "provider-clinical",
) -> Decision:
    """Resolve an incoming identity against pre-blocked candidates."""
    prof = get_profile(profile) if isinstance(profile, str) else profile.validate()
    scored = sorted(
        (score_candidate(incoming, c, mid, prof) for mid, c in candidates),
        key=lambda s: (s.score, s.strong_id_match),
        reverse=True,
    )
    ev: dict = {
        "profile": prof.name,
        "profile_version": prof.version,
        "profile_hash": prof.hash,
        "candidates": [
            {
                "master_id": s.master_id,
                "score": s.score,
                "field_scores": s.field_scores,
                "conflicts": s.conflicts,
                "agreeing_fields": s.agreeing_fields,
                "evidence_coverage": s.evidence_coverage,
                "strong_id_match": s.strong_id_match,
            }
            for s in scored
        ],
    }
    if not scored:
        return Decision("NEW_ENTITY", reason="NO_CANDIDATES", evidence=ev)

    best = scored[0]
    margin = (best.score - scored[1].score) if len(scored) > 1 else 1.0
    ev["runner_up_margin"] = round(margin, 4)

    name_ok = best.field_scores.get("name", 0.0) >= 0.80
    dob_ok = best.field_scores.get("dob") == 1.0

    if best.conflicts:
        return Decision(
            "REVIEW",
            None,
            best.master_id,
            best.score,
            "CONFLICT:" + ",".join(best.conflicts),
            ev,
        )

    if (
        best.strong_id_match
        and (name_ok or dob_ok)
        and best.score >= prof.review_threshold
        and margin >= prof.runner_up_margin
    ):
        return Decision(
            "AUTO_LINK",
            best.master_id,
            best.master_id,
            best.score,
            "STRONG_IDENTIFIER_MATCH",
            ev,
        )

    if (
        best.score >= prof.auto_link_threshold
        and best.agreeing_fields >= prof.minimum_agreeing_fields
        and best.evidence_coverage >= prof.minimum_evidence_coverage
        and margin >= prof.runner_up_margin
    ):
        return Decision(
            "AUTO_LINK",
            best.master_id,
            best.master_id,
            best.score,
            "MULTI_FIELD_MATCH",
            ev,
        )

    if best.score >= prof.review_threshold or best.strong_id_match:
        return Decision("REVIEW", None, best.master_id, best.score, "GRAY_ZONE", ev)

    return Decision("NEW_ENTITY", reason="BELOW_REVIEW_THRESHOLD", score=best.score, evidence=ev)
