"""Hardened HTTP API server (ThreadingHTTPServer, optional auth, body caps, query-safe routing)."""
from __future__ import annotations

import hmac
import json
import logging
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from src.batch_runner import BatchIngestRunner
from src.hitl_sink import build_hitl_payload
from src.pipeline import MultimodalIngestPipeline

logger = logging.getLogger(__name__)
REPO_ROOT = Path(__file__).resolve().parent.parent


def _extract_token(headers) -> str:
    api_key = headers.get("X-API-Key", "")
    if api_key:
        return api_key.strip()
    auth = headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def make_handler(
    pipeline: MultimodalIngestPipeline,
    *,
    api_key: str | None = None,
    hitl_api_key: str | None = None,
    require_auth: bool = False,
    max_body_bytes: int = 10 * 1024 * 1024,
    platform_path: Path | None = None,
):
    manifest_file = platform_path or (REPO_ROOT / "platform.json")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            logger.info("%s - %s", self.client_address[0], fmt % args)

        def _send(self, code: int, obj: dict) -> None:
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self, scope: str = "ingest") -> bool:
            """Two-scope service auth: 'ingest' (INGEST_API_KEY) vs 'hitl' (HITL_API_KEY)."""
            expected = hitl_api_key if scope == "hitl" else api_key
            any_key_configured = bool(api_key or hitl_api_key)
            if not require_auth and not any_key_configured:
                return True
            if not expected:
                self._send(503, {"error": f"{scope}_auth_not_configured"})
                return False
            provided = _extract_token(self.headers)
            if not provided or not hmac.compare_digest(provided, expected):
                self._send(401, {"error": "unauthorized", "scope": scope})
                return False
            return True

        def _read_json(self) -> dict | None:
            raw_len = self.headers.get("Content-Length", "0")
            try:
                length = int(raw_len)
            except ValueError:
                self._send(400, {"error": "invalid Content-Length"})
                return None
            if length < 0:
                self._send(400, {"error": "negative Content-Length"})
                return None
            if length > max_body_bytes:
                self._send(413, {"error": f"request body exceeds {max_body_bytes} bytes"})
                return None
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                self._send(400, {"error": "invalid JSON body"})
                return None
            if not isinstance(data, dict):
                self._send(400, {"error": "JSON body must be an object"})
                return None
            return data

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            route = parsed.path.rstrip("/") or "/"
            qs = parse_qs(parsed.query)

            if route == "/health":
                return self._send(200, {"status": "ok"})
            if route == "/ready":
                try:
                    pipeline.catalog.summary_counts()
                    return self._send(200, {"status": "ready"})
                except Exception as exc:
                    return self._send(503, {"status": "not_ready", "error": str(exc)})

            scope = "hitl" if (route in ("/hitl", "/audit") or route.startswith("/hitl/")) else "ingest"
            if not self._authorized(scope=scope):
                return

            try:
                if route == "/metrics":
                    return self._send(200, pipeline.metrics())
                if route == "/drift":
                    return self._send(200, pipeline.drift())
                if route == "/audit":
                    limit = int(qs.get("limit", ["100"])[0])
                    return self._send(200, {"trail": pipeline.catalog.audit_trail(limit=limit)})
                if route == "/hitl":
                    return self._send(200, {"pending": pipeline.catalog.hitl_queue()})
                if route.startswith("/hitl/"):
                    parts = [p for p in route.split("/") if p]
                    if len(parts) != 2:
                        return self._send(400, {"error": "expected /hitl/{doc_id}"})
                    doc_id = unquote(parts[1])
                    row = pipeline.catalog.get(doc_id)
                    if not row:
                        return self._send(404, {"error": f"unknown doc_id {doc_id!r}"})
                    threshold = float(pipeline.cfg.get("hitl_output", {}).get("confidence_threshold", 0.85))
                    sc_path = row.get("sidecar_path") or ""
                    if sc_path and Path(sc_path).exists():
                        sidecar = json.loads(Path(sc_path).read_text(encoding="utf-8-sig"))
                        payload = build_hitl_payload(sidecar, confidence_threshold=threshold)
                        # Overlay authoritative resolution state from catalog (after HITL approval/rejection).
                        payload["status"] = row["status"]
                        payload["master_id"] = row["master_id"]
                        payload["rag_eligible"] = bool(row["rag_eligible"])
                        return self._send(200, payload)
                    return self._send(
                        200,
                        {
                            "doc_id": row["doc_id"],
                            "source_hash": row["file_sha256"],
                            "source_uri": row["source_uri"],
                            "doc_type": row["doc_type"],
                            "route": row["route"],
                            "status": row["status"],
                            "reason": row["reason"],
                            "rag_eligible": bool(row["rag_eligible"]),
                            "master_id": row["master_id"],
                            "fields": json.loads(row["fields"] or "{}"),
                            "flags": json.loads(row["flags"] or "[]"),
                            "field_evidence": {},
                            "low_confidence_fields": [],
                            "confidence_threshold": threshold,
                            "assets": [],
                        },
                    )
                if route == "/platform":
                    if not manifest_file.exists():
                        return self._send(404, {"error": "platform.json not found"})
                    return self._send(200, json.loads(manifest_file.read_text(encoding="utf-8-sig")))
                if route.startswith("/catalog/"):
                    parts = [p for p in route.split("/") if p]
                    if len(parts) != 2:
                        return self._send(400, {"error": "expected /catalog/{master_id}"})
                    master_id = unquote(parts[1])
                    return self._send(200, {"documents": pipeline.catalog.manifest(master_id)})
                return self._send(404, {"error": "not_found"})
            except ValueError as exc:
                return self._send(400, {"error": str(exc)})
            except Exception:
                logger.exception("GET %s failed", route)
                return self._send(500, {"error": "internal_error"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            route = parsed.path.rstrip("/") or "/"
            scope = "hitl" if route.startswith("/hitl/") else "ingest"
            if not self._authorized(scope=scope):
                return
            body = self._read_json()
            if body is None:
                return

            try:
                if route == "/ingest":
                    file_name = body.get("file")
                    doc_type = body.get("doc_type")
                    if not isinstance(file_name, str) or not file_name.strip():
                        return self._send(400, {"error": "missing or invalid 'file'"})
                    if not isinstance(doc_type, str) or not doc_type.strip():
                        return self._send(400, {"error": "missing or invalid 'doc_type'"})
                    pages = body.get("pages", 1)
                    if not isinstance(pages, int) or isinstance(pages, bool) or pages < 1:
                        return self._send(400, {"error": "'pages' must be integer >= 1"})
                    metadata = body.get("metadata")
                    if metadata is not None and not isinstance(metadata, dict):
                        return self._send(400, {"error": "'metadata' must be an object"})
                    result = pipeline.ingest(
                        file_name.strip(),
                        doc_type.strip(),
                        text=str(body.get("text", "")),
                        pages=pages,
                        metadata=metadata,
                    )
                    return self._send(200, result)

                if route == "/ingest/path":
                    target = body.get("path")
                    if not isinstance(target, str) or not target.strip():
                        return self._send(400, {"error": "missing or invalid 'path'"})
                    runner = BatchIngestRunner(pipeline)
                    results = runner.run_path(target.strip())
                    return self._send(200, {"count": len(results), "results": results})

                if route.startswith("/hitl/"):
                    parts = [p for p in route.split("/") if p]
                    if len(parts) != 2:
                        return self._send(400, {"error": "expected /hitl/{doc_id}"})
                    doc_id = unquote(parts[1])
                    approve = body.get("approve", True)
                    if not isinstance(approve, bool):
                        return self._send(400, {"error": "'approve' must be boolean"})
                    res = pipeline.catalog.resolve_hitl(
                        doc_id,
                        body.get("master_id"),
                        approve=approve,
                        reviewer=str(body.get("reviewer", "")),
                    )
                    return self._send(200, res)

                return self._send(404, {"error": "not_found"})
            except FileNotFoundError as exc:
                return self._send(404, {"error": str(exc)})
            except KeyError as exc:
                return self._send(404, {"error": str(exc)})
            except NotImplementedError as exc:
                return self._send(400, {"error": str(exc)})
            except ValueError as exc:
                return self._send(400, {"error": str(exc)})
            except Exception:
                logger.exception("POST %s failed", route)
                return self._send(500, {"error": "internal_error"})

    return Handler


def create_server(
    pipeline: MultimodalIngestPipeline,
    host: str | None = None,
    port: int | None = None,
) -> ThreadingHTTPServer:
    api_cfg = pipeline.cfg.get("api", {})
    bind_host = host or api_cfg.get("host", "127.0.0.1")
    bind_port = int(port if port is not None else api_cfg.get("port", 8080))
    key_env = api_cfg.get("api_key_env", "INGEST_API_KEY")
    hitl_key_env = api_cfg.get("hitl_api_key_env", "HITL_API_KEY")
    api_key = os.getenv(key_env) or None
    hitl_api_key = os.getenv(hitl_key_env) or None
    require_auth = bool(api_cfg.get("require_auth", False))
    max_body = int(api_cfg.get("max_body_bytes", 10 * 1024 * 1024))
    handler = make_handler(
        pipeline,
        api_key=api_key,
        hitl_api_key=hitl_api_key,
        require_auth=require_auth,
        max_body_bytes=max_body,
    )
    return ThreadingHTTPServer((bind_host, bind_port), handler)


def serve(pipeline: MultimodalIngestPipeline, host: str | None = None, port: int | None = None) -> None:
    server = create_server(pipeline, host=host, port=port)
    bind_host, bind_port = server.server_address
    logger.info("Listening on http://%s:%s", bind_host, bind_port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
