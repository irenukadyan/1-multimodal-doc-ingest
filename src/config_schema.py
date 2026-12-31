"""Strict JSON-Schema subset validator + cross-field safety invariants (no external deps).

Supports: type, required, properties, additionalProperties, enum, minimum/maximum,
minLength, items, uniqueItems (type-safe), minProperties, and rejects NaN/Inf.
Also enforces cross-field safety checks across identity_profiles.json and ocr.json.
"""
from __future__ import annotations

import json
import math
from pathlib import Path


class ConfigError(ValueError):
    """Raised when configuration fails schema or safety validation."""


_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
    "integer": int,
    "number": (int, float),
}


def _canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _check(value, schema: dict, path: str, errors: list[str]) -> None:
    t = schema.get("type")
    if t:
        ok = isinstance(value, _TYPES[t]) and not (
            t in ("integer", "number") and isinstance(value, bool)
        )
        if not ok:
            errors.append(f"{path}: expected {t}, got {type(value).__name__}")
            return
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} not in {schema['enum']}")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(value):
            errors.append(f"{path}: non-finite number {value!r}")
            return
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: {value} below minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: {value} above maximum {schema['maximum']}")
    if isinstance(value, str) and len(value) < schema.get("minLength", 0):
        errors.append(f"{path}: string too short (minLength={schema['minLength']})")
    if isinstance(value, dict):
        if len(value) < schema.get("minProperties", 0):
            errors.append(f"{path}: too few properties")
        for req in schema.get("required", []):
            if req not in value:
                errors.append(f"{path}: missing required {req!r}")
        props = schema.get("properties", {})
        addl = schema.get("additionalProperties", True)
        for k, v in value.items():
            if k in props:
                _check(v, props[k], f"{path}.{k}", errors)
            elif addl is False:
                errors.append(f"{path}: unknown key {k!r}")
            elif isinstance(addl, dict):
                _check(v, addl, f"{path}.{k}", errors)
    if isinstance(value, list):
        if schema.get("uniqueItems"):
            seen: set[str] = set()
            for item in value:
                key = f"{type(item).__name__}:{_canonical_json(item)}"
                if key in seen:
                    errors.append(f"{path}: duplicate items")
                    break
                seen.add(key)
        if "items" in schema:
            for i, v in enumerate(value):
                _check(v, schema["items"], f"{path}[{i}]", errors)


def _check_cross_field_rules(name: str, config: dict) -> list[str]:
    errors: list[str] = []
    if name == "identity_profiles.json":
        profiles = config.get("profiles", {})
        active = config.get("active_profile")
        if active and active not in profiles:
            errors.append(f"$.active_profile: {active!r} not in profiles")
        for pname, pcfg in profiles.items():
            auto = pcfg.get("auto_link_threshold", 0.92)
            rev = pcfg.get("review_threshold", 0.70)
            if rev > auto:
                errors.append(
                    f"$.profiles.{pname}: review_threshold ({rev}) > auto_link_threshold ({auto})"
                )
            weights = pcfg.get("weights")
            if weights is not None:
                total = sum(weights.values())
                if not (0.5 <= total <= 1.0):
                    errors.append(
                        f"$.profiles.{pname}.weights: sum {total:.4f} outside [0.5, 1.0]"
                    )
    elif name == "ocr.json":
        hitl = config.get("hitl", {})
        if hitl.get("mode") == "disabled_auto" and not hitl.get("allow_unsafe_auto_link", False):
            errors.append(
                "$.hitl: mode='disabled_auto' requires allow_unsafe_auto_link=true"
            )
    return errors


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict:
    obj: dict = {}
    for k, v in pairs:
        if k in obj:
            raise ConfigError(f"duplicate JSON key {k!r}")
        obj[k] = v
    return obj


def load_json_strict(path: str | Path) -> dict:
    """Load JSON using UTF-8-SIG and reject duplicate object keys."""
    raw = Path(path).read_text(encoding="utf-8-sig")
    try:
        return json.loads(raw, object_pairs_hook=_no_duplicate_keys)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path}: invalid JSON: {exc}") from exc


def validate(config: dict, schema: dict, config_name: str = "") -> bool:
    errors: list[str] = []
    _check(config, schema, "$", errors)
    if not errors and config_name:
        errors.extend(_check_cross_field_rules(config_name, config))
    if errors:
        raise ConfigError("; ".join(errors))
    return True


def validate_config_file(config_path: str | Path, schema_path: str | Path) -> bool:
    cfg_p = Path(config_path)
    return validate(load_json_strict(cfg_p), load_json_strict(schema_path), cfg_p.name)


def validate_all(config_dir: str | Path = "configs") -> list[str]:
    """Validate every config that has a matching schema file. Returns checked filenames."""
    base = Path(config_dir)
    checked: list[str] = []
    schemas_dir = base / "schemas"
    if not schemas_dir.exists():
        return checked
    for schema_path in sorted(schemas_dir.glob("*.schema.json")):
        name = schema_path.name.replace(".schema.json", ".json")
        cfg = base / name
        if cfg.exists():
            validate_config_file(cfg, schema_path)
            checked.append(name)
    return checked
