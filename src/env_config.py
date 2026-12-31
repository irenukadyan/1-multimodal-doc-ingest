"""Environment & optional LLM configuration loader (BOM-safe, repo-root aware)."""
from __future__ import annotations

import os
from pathlib import Path

from src.config_schema import load_json_strict

REPO_ROOT = Path(__file__).resolve().parent.parent


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    return value


def load_dotenv_file(path: str | Path | None = None, override: bool = False) -> bool:
    """Load key=value pairs from a .env file without corrupting UTF-8 BOMs."""
    candidates = [Path(path)] if path is not None else [Path(".env"), REPO_ROOT / ".env"]
    target = next((p for p in candidates if p.exists() and p.is_file()), None)
    if target is None:
        return False
    raw = target.read_bytes()
    text: str | None = None
    for enc in ("utf-8-sig", "utf-16", "cp1252"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw.decode("utf-8", errors="ignore")

    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, val = line.split("=", 1)
        k = key.strip()
        if not k:
            continue
        v = _unquote(val)
        if override or k not in os.environ:
            os.environ[k] = v
    return True


def llm_settings(config_path: str | Path | None = None, dotenv_path: str | Path | None = None) -> dict:
    """Return resolved LLM settings; deterministic ingest runs cleanly without a key."""
    if dotenv_path is not None:
        load_dotenv_file(dotenv_path)
    elif config_path is None:
        load_dotenv_file()

    cfg: dict = {}
    p = Path(config_path) if config_path is not None else REPO_ROOT / "configs" / "llm.json"
    if p.exists():
        cfg = load_json_strict(p).get("llm", {})

    key_env = cfg.get("api_key_env", "GROQ_API_KEY")
    base_url_env = cfg.get("base_url_env", "LLM_BASE_URL")
    api_key = os.getenv(key_env) or os.getenv("LLM_API_KEY") or None
    base_url = (
        os.getenv(base_url_env)
        or os.getenv("LLM_BASE_URL")
        or os.getenv("OPENAI_COMPAT_BASE_URL")
        or cfg.get("base_url")
        or "https://api.groq.com/openai/v1"
    )
    return {
        "provider": cfg.get("provider", "groq"),
        "base_url_env": base_url_env,
        "base_url": base_url,
        "model": os.getenv("LLM_MODEL") or cfg.get("model", "llama-3.3-70b-versatile"),
        "temperature": cfg.get("temperature", 0),
        "timeout_seconds": cfg.get("timeout_seconds", 30),
        "max_retries": cfg.get("max_retries", 4),
        "api_key_env": key_env,
        "api_key": api_key,
        "enabled": bool(api_key),
    }
