"""OCR provider adapters with unified extract(data, content_type) contract.

Supports:
  - AzureReadProvider: Azure Document Intelligence 'prebuilt-read' REST API
    (real word-level confidence via spans + bounding boxes, HTTP 200/202,
    strict operation-location origin check before sending API key)
  - ByomVlmProvider (alias GroqVisionProvider): OpenAI-compatible Vision LLM
    (thread-local requests.Session, MIME auto-detect, jittered backoff)
  - FallbackOcrProvider: tries primary provider, falls back on OcrError
  - NullOcrProvider: explicit no-op when OCR is disabled
"""
from __future__ import annotations

import base64
import json
import os
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from src.config_schema import load_json_strict
from src.env_config import load_dotenv_file


class OcrError(RuntimeError):
    """Raised when an OCR provider fails or is misconfigured."""


@dataclass
class OcrBlock:
    text: str
    confidence: float | None = None
    bbox: list | None = None
    page: int = 1


@dataclass
class OcrResult:
    text: str
    blocks: list[OcrBlock] = field(default_factory=list)
    engine: str = ""
    raw: dict = field(default_factory=dict)

    def mean_confidence(self) -> float | None:
        vals = [b.confidence for b in self.blocks if b.confidence is not None]
        return round(sum(vals) / len(vals), 4) if vals else None


class OcrProvider(Protocol):
    name: str

    def extract(self, data: bytes, content_type: str = "application/pdf") -> OcrResult:
        ...


def _detect_image_mime(data: bytes, default: str = "image/png") -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return "image/tiff"
    if data.startswith(b"BM"):
        return "image/bmp"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return default


def _urllib_transport(
    method: str,
    url: str,
    headers: dict | None = None,
    body: bytes | None = None,
    timeout: int = 60,
) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise OcrError(f"OCR transport failed: {e}") from e


def _validate_operation_url(op_url: str, endpoint: str) -> None:
    """Prevent leaking Azure API key to unexpected hosts or downgraded schemes."""
    ep = urllib.parse.urlparse(endpoint)
    op = urllib.parse.urlparse(op_url)
    if op.scheme not in ("https", "http"):
        raise OcrError(f"Invalid operation-location scheme: {op.scheme!r}")
    if ep.scheme == "https" and op.scheme != "https":
        raise OcrError("Refusing insecure HTTP downgrade on operation-location")
    if op.netloc.lower() != ep.netloc.lower():
        raise OcrError(
            f"Refusing to send API key to unexpected host {op.netloc!r} (expected {ep.netloc!r})"
        )


def _line_confidence_from_spans(line: dict, words: list[dict]) -> float | None:
    """Compute exact line confidence using Azure character spans; fallback to token match."""
    line_spans = line.get("spans") or []
    if line_spans and any(w.get("span") for w in words):
        confs: list[float] = []
        for sp in line_spans:
            start = sp.get("offset", 0)
            end = start + sp.get("length", 0)
            for w in words:
                ws = w.get("span")
                if not ws or "confidence" not in w:
                    continue
                wstart = ws.get("offset", -1)
                wend = wstart + ws.get("length", 0)
                if wstart >= start and wend <= end:
                    confs.append(float(w["confidence"]))
        if confs:
            return round(sum(confs) / len(confs), 4)

    # Fallback when unit-test/synthetic payloads omit spans: exact whitespace-token match.
    tokens = set((line.get("content") or "").split())
    if not tokens:
        return None
    confs = [
        float(w["confidence"])
        for w in words
        if w.get("content") in tokens and "confidence" in w
    ]
    return round(sum(confs) / len(confs), 4) if confs else None


class AzureReadProvider:
    """Azure Document Intelligence 'prebuilt-read' via REST (no SDK dependency)."""

    name = "azure-read"

    def __init__(
        self,
        endpoint: str | None = None,
        key: str | None = None,
        api_version: str = "2024-11-30",
        model_id: str = "prebuilt-read",
        output_format: str = "text",
        transport=_urllib_transport,
        poll_seconds: float = 1.0,
        max_polls: int = 60,
        sleep=time.sleep,
        timeout: int = 60,
        validate_op_host: bool = True,
        max_retries: int = 4,
    ):
        self.endpoint = (endpoint or os.getenv("AZURE_DOC_INTEL_ENDPOINT", "")).rstrip("/")
        self.key = key or os.getenv("AZURE_DOC_INTEL_KEY", "")
        if not self.endpoint or not self.key:
            raise OcrError("Set AZURE_DOC_INTEL_ENDPOINT and AZURE_DOC_INTEL_KEY in .env")
        self.api_version = api_version
        self.model_id = model_id
        self.output_format = output_format
        self.name = f"azure-{model_id.removeprefix('prebuilt-')}"
        self.transport = transport
        self.poll_seconds = poll_seconds
        self.max_polls = max_polls
        self.sleep = sleep
        self.timeout = timeout
        self.validate_op_host = validate_op_host
        self.max_retries = max(1, int(max_retries))

    def _call_with_retry(self, method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, dict, bytes]:
        last: tuple[int, dict, bytes] = (0, {}, b"")
        for attempt in range(self.max_retries):
            if self.transport is _urllib_transport:
                status, resp_headers, resp_body = self.transport(method, url, headers, body, self.timeout)
            else:
                status, resp_headers, resp_body = self.transport(method, url, headers, body)
            last = (status, resp_headers, resp_body)
            if status not in (429, 500, 502, 503, 504):
                return last
            if attempt < self.max_retries - 1:
                retry_after = resp_headers.get("Retry-After") or resp_headers.get("retry-after")
                try:
                    wait_s = float(retry_after) if retry_after else (2 ** attempt) + random.uniform(0.2, 0.8)
                except ValueError:
                    wait_s = (2 ** attempt) + random.uniform(0.2, 0.8)
                self.sleep(min(wait_s, 30.0))
        return last

    def extract(self, data: bytes, content_type: str = "application/pdf") -> OcrResult:
        qs = f"api-version={self.api_version}"
        if self.output_format == "markdown":
            qs += "&outputContentFormat=markdown"
        url = (
            f"{self.endpoint}/documentintelligence/documentModels/"
            f"{self.model_id}:analyze?{qs}"
        )
        status, headers, body = self._call_with_retry(
            "POST",
            url,
            {"Ocp-Apim-Subscription-Key": self.key, "Content-Type": content_type},
            data,
        )
        if status not in (200, 202):
            raise OcrError(f"Azure analyze failed {status}: {body[:300]!r}")

        # Handle synchronous 200 response returning analyzeResult immediately.
        if status == 200 and body:
            try:
                payload = json.loads(body)
            except json.JSONDecodeError as exc:
                raise OcrError(f"Azure analyze returned invalid JSON: {exc}") from exc
            if payload.get("status") == "succeeded" or "analyzeResult" in payload:
                return self._parse(payload)

        op = headers.get("operation-location") or headers.get("Operation-Location")
        if not op:
            raise OcrError("Azure response missing operation-location header")
        if self.validate_op_host:
            _validate_operation_url(op, self.endpoint)

        for _ in range(self.max_polls):
            if self.poll_seconds > 0:
                self.sleep(self.poll_seconds)
            status, _, body = self._call_with_retry(
                "GET", op, {"Ocp-Apim-Subscription-Key": self.key}, None
            )
            if status != 200:
                raise OcrError(f"Azure poll failed {status}: {body[:300]!r}")
            try:
                payload = json.loads(body)
            except json.JSONDecodeError as exc:
                raise OcrError(f"Azure poll returned invalid JSON: {exc}") from exc
            state = payload.get("status")
            if state == "succeeded":
                return self._parse(payload)
            if state in ("failed", "canceled"):
                raise OcrError(f"Azure OCR {state}: {payload.get('error')}")
        raise OcrError("Azure OCR polling timed out")

    def _parse(self, payload: dict) -> OcrResult:
        result = payload.get("analyzeResult", {})
        blocks: list[OcrBlock] = []
        lines: list[str] = []
        for page in result.get("pages", []):
            pno = page.get("pageNumber", 1)
            words = page.get("words", [])
            for line in page.get("lines", []):
                text = line.get("content", "")
                lines.append(text)
                conf = _line_confidence_from_spans(line, words)
                blocks.append(OcrBlock(text, conf, line.get("polygon"), pno))
        if self.output_format == "markdown" and isinstance(result.get("content"), str) and result["content"].strip():
            # Strip HTML comments Azure inserts (e.g., <!-- PageHeader="..." -->) for clean RAG text
            # while keeping native Markdown tables & headings intact.
            full_text = result["content"].strip()
        else:
            full_text = "\n".join(lines)
        engine = getattr(self, "name", "azure-read")
        return OcrResult(full_text, blocks, engine, payload)


class ByomVlmProvider:
    """OpenAI-compatible Vision LLM OCR adapter (thread-safe session, MIME-aware, retries)."""

    name = "byom-vlm"

    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        base_url_env: str = "OCR_VLM_BASE_URL",
        api_key_env: str = "GROQ_API_KEY",
        api_key: str | None = None,
        timeout_seconds: int = 45,
        max_retries: int = 4,
        transport=None,
        default_prompt: str = "Transcribe all text verbatim into clean Markdown. Mark unreadable text [UNCLEAR].",
    ):
        raw_base = (
            base_url
            or os.getenv(base_url_env)
            or os.getenv("OPENAI_COMPAT_BASE_URL")
            or "https://api.groq.com/openai/v1"
        ).rstrip("/")
        if not raw_base.endswith("/chat/completions"):
            raw_base += "/chat/completions"
        self.base_url = raw_base
        self.model = (
            model
            or os.getenv("OCR_VLM_MODEL")
            or "meta-llama/llama-4-scout-17b-16e-instruct"
        )
        self.key = api_key or os.getenv(api_key_env) or os.getenv("LLM_API_KEY") or ""
        if not self.key and "localhost" not in self.base_url and "127.0.0.1" not in self.base_url:
            raise OcrError(f"Set {api_key_env} (or LLM_API_KEY) in .env for BYOM VLM OCR")
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.transport = transport
        self.default_prompt = default_prompt
        self._local = threading.local()

    def _session(self):
        import requests

        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            headers = {"Content-Type": "application/json"}
            if self.key:
                headers["Authorization"] = f"Bearer {self.key}"
            sess.headers.update(headers)
            self._local.session = sess
        return sess

    def extract_image_b64(
        self,
        image_b64: str,
        mime_type: str = "image/png",
        prompt: str = "Transcribe all text verbatim into clean Markdown. Mark unreadable text [UNCLEAR].",
    ) -> OcrResult:
        payload = {
            "model": self.model,
            "temperature": 0,
            "max_tokens": 2000,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{image_b64}"}},
                    ],
                }
            ],
        }
        if self.transport is not None:
            body_bytes = json.dumps(payload).encode("utf-8")
            headers = {"Content-Type": "application/json"}
            if self.key:
                headers["Authorization"] = f"Bearer {self.key}"
            status, _, body = self.transport("POST", self.base_url, headers, body_bytes)
            if status != 200:
                raise OcrError(f"VLM OCR failed {status}: {body[:300]!r}")
            try:
                data = json.loads(body)
                text = data["choices"][0]["message"]["content"].strip()
            except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
                raise OcrError(f"Unexpected VLM OCR response: {exc}") from exc
            return OcrResult(text, [OcrBlock(text, None)], self.name, {})

        import requests

        sess = self._session()
        last_err: Exception | None = None
        for attempt in range(self.max_retries):
            try:
                resp = sess.post(self.base_url, json=payload, timeout=(5, self.timeout_seconds))
                if resp.status_code == 200:
                    data = resp.json()
                    text = data["choices"][0]["message"]["content"].strip()
                    return OcrResult(text, [OcrBlock(text, None)], self.name, {})
                if resp.status_code in {429, 500, 502, 503, 504}:
                    time.sleep((2**attempt) + random.uniform(0.1, 0.8))
                    continue
                raise OcrError(f"VLM OCR failed {resp.status_code}: {resp.text[:300]}")
            except (requests.RequestException, KeyError, IndexError, ValueError) as exc:
                last_err = exc
                if attempt == self.max_retries - 1:
                    break
                time.sleep((2**attempt) + random.uniform(0.1, 0.8))
        raise OcrError(f"VLM OCR failed after {self.max_retries} attempts: {last_err}")

    def extract(self, data: bytes, content_type: str = "image/png", prompt: str | None = None) -> OcrResult:
        mime = _detect_image_mime(data, default=content_type if content_type.startswith("image/") else "image/png")
        b64 = base64.b64encode(data).decode("ascii")
        return self.extract_image_b64(b64, mime_type=mime, prompt=prompt or self.default_prompt)


# Backwards-compatible alias
GroqVisionProvider = ByomVlmProvider


class FallbackOcrProvider:
    """Tries primary OCR provider and falls back to secondary on OcrError."""

    def __init__(self, primary: OcrProvider, fallback: OcrProvider):
        self.primary = primary
        self.fallback = fallback
        self.name = f"{primary.name}+{fallback.name}"

    def extract(self, data: bytes, content_type: str = "application/pdf") -> OcrResult:
        try:
            return self.primary.extract(data, content_type=content_type)
        except OcrError:
            return self.fallback.extract(data, content_type=content_type)


class NullOcrProvider:
    name = "none"

    def extract(self, data: bytes, content_type: str = "application/pdf") -> OcrResult:
        raise OcrError("OCR provider is disabled")


def _build_single(name: str, cfg: dict) -> OcrProvider:
    n = name.lower()
    if n == "azure":
        ep_env = cfg.get("endpoint_env", "AZURE_DOC_INTEL_ENDPOINT")
        key_env = cfg.get("api_key_env", "AZURE_DOC_INTEL_KEY")
        return AzureReadProvider(
            endpoint=os.getenv(ep_env) or None,
            key=os.getenv(key_env) or None,
            api_version=cfg.get("api_version", "2024-11-30"),
            model_id=cfg.get("model_id", "prebuilt-layout"),
            output_format=cfg.get("output_format", "markdown"),
            max_retries=cfg.get("max_retries", 4),
        )
    if n in ("byom_vlm", "groq_vision"):
        base_url_env = cfg.get("base_url_env", "OCR_VLM_BASE_URL")
        key_env = cfg.get("vlm_api_key_env") or cfg.get("api_key_env", "GROQ_API_KEY")
        return ByomVlmProvider(
            base_url=cfg.get("base_url"),
            base_url_env=base_url_env,
            model=os.getenv("OCR_VLM_MODEL") or cfg.get("model"),
            api_key_env=key_env,
            timeout_seconds=cfg.get("timeout_seconds", 45),
            max_retries=cfg.get("max_retries", 4),
        )
    if n == "none":
        return NullOcrProvider()
    raise OcrError(f"Unknown OCR provider {name!r}")


def get_ocr_provider(
    name: str | None = None,
    config_path: str | Path = "configs/ocr.json",
    allow_missing_keys: bool = False,
) -> OcrProvider | None:
    """Build configured OCR provider (with optional fallback) from configs/ocr.json + .env."""
    load_dotenv_file()
    cfg: dict = {}
    p = Path(config_path)
    if p.exists():
        cfg = load_json_strict(p).get("ocr", {})

    primary_name = (name or os.getenv("OCR_PROVIDER") or cfg.get("provider", "azure")).lower()
    fallback_name = (cfg.get("fallback") or "none").lower()

    primary: OcrProvider | None = None
    try:
        primary = _build_single(primary_name, cfg)
    except OcrError:
        if not allow_missing_keys:
            raise

    fallback: OcrProvider | None = None
    if fallback_name != "none" and fallback_name != primary_name:
        try:
            fallback = _build_single(fallback_name, cfg)
        except OcrError:
            fallback = None

    if primary and fallback:
        return FallbackOcrProvider(primary, fallback)
    if primary:
        return primary
    if fallback:
        return fallback
    if allow_missing_keys:
        return None
    raise OcrError("No OCR provider configured with valid credentials")


DEFAULT_ANNOTATION_PROMPT = (
    "Transcribe this embedded chart, diagram, or visual into an exact Markdown table "
    "or structured description (axes, labels, values, trends, nodes, and arrows/relationships). "
    "Mark unclear values [UNCLEAR]."
)


def get_annotation_provider(
    config_path: str | Path = "configs/ocr.json",
    allow_missing_keys: bool = False,
) -> OcrProvider | None:
    """Build dedicated VLM provider for embedded charts, diagrams, and visuals.

    Reads the `annotation` section of configs/ocr.json (defaults to Groq qwen/qwen3.8-27b).
    """
    load_dotenv_file()
    cfg: dict = {}
    p = Path(config_path)
    if p.exists():
        cfg = load_json_strict(p).get("annotation", {})

    provider_name = (cfg.get("provider") or "byom_vlm").lower()
    if provider_name == "none":
        return None
    base_url_env = cfg.get("base_url_env", "ANNOTATION_VLM_BASE_URL")
    base_url = cfg.get("base_url")
    model = os.getenv("ANNOTATION_VLM_MODEL") or cfg.get("model") or "qwen/qwen3.8-27b"
    prompt = cfg.get("prompt") or DEFAULT_ANNOTATION_PROMPT
    try:
        if provider_name in ("byom_vlm", "groq_vision"):
            return ByomVlmProvider(
                base_url=base_url,
                base_url_env=base_url_env,
                model=model,
                api_key_env=cfg.get("api_key_env", "GROQ_API_KEY"),
                timeout_seconds=cfg.get("timeout_seconds", 45),
                max_retries=cfg.get("max_retries", 4),
                default_prompt=prompt,
            )
        if provider_name == "azure":
            ep_env = cfg.get("endpoint_env", "AZURE_DOC_INTEL_ENDPOINT")
            key_env = cfg.get("api_key_env", "AZURE_DOC_INTEL_KEY")
            return AzureReadProvider(
                endpoint=os.getenv(ep_env) or None,
                key=os.getenv(key_env) or None,
                api_version=cfg.get("api_version", "2024-11-30"),
            )
        raise OcrError(f"Unknown annotation provider {provider_name!r}")
    except OcrError:
        if allow_missing_keys:
            return None
        raise
