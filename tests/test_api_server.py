import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from src.api_server import make_handler
from src.pipeline import MultimodalIngestPipeline

REPO_ROOT = Path(__file__).resolve().parent.parent


def _req(url: str, method: str = "GET", payload: dict | None = None, headers: dict | None = None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs = dict(headers or {})
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read())
        finally:
            e.close()


class TestApiServer(unittest.TestCase):
    def test_auth_validation_ingest_hitl_and_catalog(self):
        with tempfile.TemporaryDirectory() as td:
            pipe = MultimodalIngestPipeline(config_dir=REPO_ROOT / "configs", output_dir=td)
            handler = make_handler(
                pipe,
                api_key="ingest-token",
                hitl_api_key="hitl-token",
                require_auth=True,
                max_body_bytes=4096,
                platform_path=REPO_ROOT / "platform.json",
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                # Health/ready stay open for probes
                self.assertEqual(_req(f"{base}/health")[0], 200)
                self.assertEqual(_req(f"{base}/ready")[0], 200)
                # Protected routes reject missing/bad token
                self.assertEqual(_req(f"{base}/metrics")[0], 401)
                self.assertEqual(_req(f"{base}/hitl")[0], 401)

                ingest_auth = {"Authorization": "Bearer ingest-token"}
                hitl_auth = {"Authorization": "Bearer hitl-token"}

                # Separation of duties: ingest key cannot read/approve HITL or read audit; hitl key cannot ingest
                self.assertEqual(_req(f"{base}/hitl", headers=ingest_auth)[0], 401)
                self.assertEqual(_req(f"{base}/audit", headers=ingest_auth)[0], 401)
                self.assertEqual(_req(f"{base}/metrics", headers=hitl_auth)[0], 401)
                self.assertEqual(_req(f"{base}/platform", headers=ingest_auth)[0], 200)

                # Bad payloads return 400
                self.assertEqual(_req(f"{base}/ingest", "POST", {"doc_type": "note"}, ingest_auth)[0], 400)
                self.assertEqual(_req(f"{base}/ingest", "POST", {"file": "a", "doc_type": "b", "metadata": "bad"}, ingest_auth)[0], 400)
                # Oversized body returns 413
                self.assertEqual(_req(f"{base}/ingest", "POST", {"file": "a", "doc_type": "b", "text": "x" * 5000}, ingest_auth)[0], 413)

                # Valid ingest with missing identity -> PENDING_HITL + connector access_labels
                code, res = _req(
                    f"{base}/ingest",
                    "POST",
                    {
                        "file": "u.txt",
                        "doc_type": "clinical_note",
                        "text": "no identity here",
                        "metadata": {"tenant_id": "hosp_a", "department": "cardiology", "care_team": ["Dr. Smith"]},
                    },
                    ingest_auth,
                )
                self.assertEqual(code, 200)
                self.assertEqual(res["status"], "PENDING_HITL")
                self.assertEqual(res["access_labels"]["tenant_id"], "hosp_a")
                self.assertEqual(res["access_labels"]["department"], "cardiology")
                self.assertEqual(res["access_labels"]["sensitivity"], "clinical")
                self.assertEqual(res["access_labels"]["care_team"], ["Dr. Smith"])

                # Ingest token must NOT be able to read/approve HITL detail
                self.assertEqual(_req(f"{base}/hitl/{res['doc_id']}", headers=ingest_auth)[0], 401)
                self.assertEqual(_req(f"{base}/hitl/{res['doc_id']}", "POST", {"approve": True, "master_id": "ME-1"}, ingest_auth)[0], 401)

                # GET /hitl/{doc_id} returns full headless review payload (and 404 for unknown)
                self.assertEqual(_req(f"{base}/hitl/doc_nonexistent", headers=hitl_auth)[0], 404)
                code, detail = _req(f"{base}/hitl/{res['doc_id']}", headers=hitl_auth)
                self.assertEqual(code, 200)
                self.assertEqual(detail["doc_id"], res["doc_id"])
                self.assertTrue(detail["run_id"].startswith("run_"))
                self.assertEqual(detail["status"], "PENDING_HITL")
                self.assertIn("field_evidence", detail)
                self.assertIn("low_confidence_fields", detail)
                self.assertEqual(detail["access_labels"]["tenant_id"], "hosp_a")

                # Approve must reject string "false" and empty master_id
                self.assertEqual(_req(f"{base}/hitl/{res['doc_id']}", "POST", {"approve": "false", "master_id": "ME-1"}, hitl_auth)[0], 400)
                self.assertEqual(_req(f"{base}/hitl/{res['doc_id']}", "POST", {"approve": True, "master_id": ""}, hitl_auth)[0], 400)
                code, h = _req(f"{base}/hitl/{res['doc_id']}", "POST", {"approve": True, "master_id": "ME-MANUAL", "reviewer": "qa"}, hitl_auth)
                self.assertEqual(code, 200)
                self.assertTrue(h["rag_eligible"])

                # GET /hitl/{doc_id} reflects updated catalog status after approval
                code, after = _req(f"{base}/hitl/{res['doc_id']}", headers=hitl_auth)
                self.assertEqual(code, 200)
                self.assertEqual(after["status"], "CONFIRMED")
                self.assertEqual(after["master_id"], "ME-MANUAL")
                self.assertTrue(after["rag_eligible"])

                # Query string safely ignored on /catalog/{master_id}?foo=bar
                code, cat = _req(f"{base}/catalog/ME-MANUAL?foo=bar", headers=ingest_auth)
                self.assertEqual(code, 200)
                self.assertEqual(len(cat["documents"]), 1)
                self.assertEqual(cat["documents"][0]["tenant_id"], "hosp_a")
                self.assertEqual(cat["documents"][0]["sensitivity"], "clinical")

                # Audit trail recorded both quarantine + approval
                code, aud = _req(f"{base}/audit?limit=10", headers=hitl_auth)
                self.assertEqual(code, 200)
                self.assertGreaterEqual(len(aud["trail"]), 2)
            finally:
                server.shutdown()
                server.server_close()
                t.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
