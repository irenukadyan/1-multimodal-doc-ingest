"""BYOM OpenAI-compatible HTTP LLM client (thread-local sessions, jittered retries)."""
from __future__ import annotations

import json
import os
import random
import re
import threading
import time

from src.env_config import load_dotenv_file


def parse_json_response(text: str) -> dict:
    """Strip optional Markdown code fences and parse JSON object strictly."""
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.I)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("LLM JSON response must be an object")
    return data


class ResilientLLMClient:
    """Vendor-agnostic OpenAI-compatible client with per-thread Session pooling."""

    def __init__(self, llm_cfg: dict | None = None, max_retries: int | None = None):
        load_dotenv_file()
        cfg = llm_cfg or {}
        base_url_env = cfg.get("base_url_env", "LLM_BASE_URL")
        raw_base = (
            os.getenv(base_url_env)
            or os.getenv("LLM_BASE_URL")
            or os.getenv("OPENAI_COMPAT_BASE_URL")
            or cfg.get("base_url")
            or "https://api.groq.com/openai/v1"
        ).rstrip("/")
        if not raw_base.endswith("/chat/completions"):
            raw_base += "/chat/completions"
        self.base_url = raw_base
        self.model = os.getenv("LLM_MODEL") or cfg.get("model") or "llama-3.3-70b-versatile"
        self.temperature = cfg.get("temperature", 0)
        self.timeout_seconds = cfg.get("timeout_seconds", 30)
        self.max_retries = max_retries or cfg.get("max_retries", 4)
        key_env = cfg.get("api_key_env", "GROQ_API_KEY")
        self.api_key = os.getenv(key_env) or os.getenv("LLM_API_KEY") or ""
        self._local = threading.local()

    @property
    def enabled(self) -> bool:
        if self.api_key:
            return True
        return "localhost" in self.base_url or "127.0.0.1" in self.base_url

    def _session(self):
        import requests

        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            headers = {"Content-Type": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            sess.headers.update(headers)
            self._local.session = sess
        return sess

    def chat(
        self,
        messages: list[dict],
        model: str | None = None,
        json_mode: bool = False,
        max_tokens: int = 1200,
    ) -> str:
        import requests

        payload: dict = {
            "model": model or self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": max_tokens,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}

        sess = self._session()
        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                resp = sess.post(self.base_url, json=payload, timeout=(5, self.timeout_seconds))
                if resp.status_code == 200:
                    data = resp.json()
                    return data["choices"][0]["message"]["content"].strip()
                if resp.status_code in {429, 500, 502, 503, 504}:
                    time.sleep((2**attempt) + random.uniform(0.1, 0.8))
                    continue
                raise RuntimeError(f"LLM API Error {resp.status_code}: {resp.text[:300]}")
            except (requests.RequestException, KeyError, IndexError, ValueError) as exc:
                last_err = exc
                if attempt == self.max_retries - 1:
                    break
                time.sleep((2**attempt) + random.uniform(0.1, 0.8))
        raise RuntimeError(f"Exceeded max_retries on LLM API call: {last_err}")
