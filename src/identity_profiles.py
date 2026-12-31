"""Healthcare identity profiles with code-enforced safety floors (ADR-002)."""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from src.config_schema import load_json_strict


def _is_finite_number(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


@dataclass(frozen=True)
class HealthcareProfile:
    name: str
    version: int = 1
    weights: dict = field(
        default_factory=lambda: {"name": 0.35, "dob": 0.35, "facility": 0.05, "postal_code": 0.10}
    )
    auto_link_threshold: float = 0.92
    review_threshold: float = 0.70
    minimum_agreeing_fields: int = 2
    minimum_evidence_coverage: float = 0.60
    runner_up_margin: float = 0.08
    strong_identifier_types: tuple[str, ...] = (
        "mrn",
        "lab_patient_id",
        "account_number",
        "member_id",
    )
    conflict_block_fields: tuple[str, ...] = ("dob",)

    def __post_init__(self) -> None:
        # Freeze weights mapping so callers cannot mutate after validation.
        if not isinstance(self.weights, MappingProxyType):
            object.__setattr__(self, "weights", MappingProxyType(dict(self.weights)))
        object.__setattr__(self, "strong_identifier_types", tuple(self.strong_identifier_types))
        object.__setattr__(self, "conflict_block_fields", tuple(self.conflict_block_fields))

    def validate(self) -> HealthcareProfile:
        """Enforce safety floors via explicit ValueError (never assert)."""
        def bad(msg: str) -> None:
            raise ValueError(f"unsafe identity profile {self.name}: {msg}")

        if not self.name or not isinstance(self.name, str):
            bad("name must be a non-empty string")
        if not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 1:
            bad(f"version={self.version!r} must be integer >= 1")
        if not self.weights:
            bad("weights empty")
        for k, v in self.weights.items():
            if not _is_finite_number(v) or v < 0:
                bad(f"weight {k}={v!r}")
        total = sum(self.weights.values())
        if not (0.5 <= total <= 1.0):
            bad(f"weights sum {total:.4f} outside [0.5, 1.0]")
        for attr in (
            "auto_link_threshold",
            "review_threshold",
            "minimum_evidence_coverage",
            "runner_up_margin",
        ):
            val = getattr(self, attr)
            if not _is_finite_number(val) or not (0.0 <= val <= 1.0):
                bad(f"{attr}={val!r} must be finite float in [0, 1]")
        if self.auto_link_threshold < 0.85:
            bad("auto_link_threshold below safety floor (0.85)")
        if self.review_threshold > self.auto_link_threshold:
            bad("review_threshold > auto_link_threshold")
        if (
            not isinstance(self.minimum_agreeing_fields, int)
            or isinstance(self.minimum_agreeing_fields, bool)
            or self.minimum_agreeing_fields < 2
        ):
            bad("minimum_agreeing_fields must be integer >= 2 (single-field auto-link forbidden)")
        if self.runner_up_margin < 0.03:
            bad("runner_up_margin below safety floor (0.03)")
        return self

    @property
    def hash(self) -> str:
        serializable = {
            "name": self.name,
            "version": self.version,
            "weights": dict(self.weights),
            "auto_link_threshold": self.auto_link_threshold,
            "review_threshold": self.review_threshold,
            "minimum_agreeing_fields": self.minimum_agreeing_fields,
            "minimum_evidence_coverage": self.minimum_evidence_coverage,
            "runner_up_margin": self.runner_up_margin,
            "strong_identifier_types": list(self.strong_identifier_types),
            "conflict_block_fields": list(self.conflict_block_fields),
        }
        return hashlib.sha256(
            json.dumps(serializable, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]


PROFILES: dict[str, HealthcareProfile] = {
    "provider-clinical": HealthcareProfile("provider-clinical"),
    "provider-revenue-cycle": HealthcareProfile(
        "provider-revenue-cycle",
        weights={"name": 0.30, "dob": 0.25, "facility": 0.05, "postal_code": 0.15},
    ),
    "payer-claims": HealthcareProfile(
        "payer-claims",
        weights={"name": 0.30, "dob": 0.35, "facility": 0.0, "postal_code": 0.10},
    ),
}


def get_profile(name: str = "provider-clinical") -> HealthcareProfile:
    return PROFILES[name].validate()


def load_profiles(path: str | Path = "configs/identity_profiles.json") -> dict[str, HealthcareProfile]:
    """Config JSON is source of truth; fail loud on invalid config. Fallback only if absent."""
    p = Path(path)
    if not p.exists():
        return {k: v.validate() for k, v in PROFILES.items()}
    data = load_json_strict(p)
    out: dict[str, HealthcareProfile] = {}
    for name, cfg in data.get("profiles", {}).items():
        if not isinstance(cfg, dict):
            raise ValueError(f"profile {name!r} must be an object")
        kwargs = dict(cfg)
        kwargs.setdefault("name", name)
        out[name] = HealthcareProfile(**kwargs).validate()
    if not out:
        raise ValueError(f"no identity profiles defined in {path}")
    active = data.get("active_profile")
    if active and active not in out:
        raise ValueError(f"active_profile {active!r} not in profiles")
    return out


def load_facilities(path: str | Path = "configs/facilities.json") -> list[str]:
    p = Path(path)
    if not p.exists():
        return []
    data = load_json_strict(p)
    facs = data.get("facilities", [])
    if not isinstance(facs, list):
        raise ValueError(f"facilities in {path} must be a list")
    return [str(f).strip() for f in facs if str(f).strip()]
