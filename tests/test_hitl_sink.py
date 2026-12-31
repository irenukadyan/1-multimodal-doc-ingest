import json
import os
import tempfile
import unittest
from pathlib import Path

from src.batch_runner import BatchIngestRunner
from src.connectors import SourceDocument
from src.hitl_sink import build_hitl_payload, emit_hitl_payload, match_field_evidence
from src.ocr_providers import OcrBlock
from src.pipeline import MultimodalIngestPipeline

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestHitlSinkAndEvidence(unittest.TestCase):
    def test_match_field_evidence_preserves_bbox_and_confidence(self):
        blocks = [
            OcrBlock(text="PATIENT: Miranda, Madeline J", confidence=0.96, bbox=[10, 20, 200, 35], page=1),
            OcrBlock(text="DOB: 03/19/1956", confidence=0.81, bbox=[10, 40, 150, 55], page=1),
            OcrBlock(text="MRN: RB5981233", confidence=0.62, bbox=[10, 60, 160, 75], page=2),
        ]
        ev, conf = match_field_evidence(
            {"patient_name": "Miranda, Madeline J", "dob": "1956-03-19", "mrn": "RB5981233"},
            blocks,
            raw_dob="03/19/1956",
        )
        self.assertEqual(ev["mrn"]["confidence"], 0.62)
        self.assertEqual(ev["mrn"]["bbox"], [10, 60, 160, 75])
        self.assertEqual(ev["mrn"]["page"], 2)
        self.assertEqual(ev["dob"]["confidence"], 0.81)
        self.assertEqual(conf["patient_name"], 0.96)

    def test_low_ocr_confidence_flows_into_pipeline_and_folder_sink(self):
        note = (
            "Riverbend Regional Medical Center\n"
            + ("Clinical progress details " * 12)
            + "\nPATIENT\nMiranda, Madeline J\nDOB\n03/19/1956\nMRN\nRB5981233\n"
        )
        blocks = [
            OcrBlock(text="Miranda, Madeline J", confidence=0.97, bbox=[1, 2, 3, 4], page=1),
            OcrBlock(text="03/19/1956", confidence=0.95, bbox=[5, 6, 7, 8], page=1),
            OcrBlock(text="RB5981233", confidence=0.62, bbox=[9, 10, 11, 12], page=1),
        ]
        with tempfile.TemporaryDirectory() as td:
            pipe = MultimodalIngestPipeline(config_dir=REPO_ROOT / "configs", output_dir=td)
            pipe.cfg["hitl_output"] = {
                "mode": "folder",
                "queue_dir": "hitl_queue",
                "confidence_threshold": 0.85,
            }
            res = pipe.ingest("scan.txt", "clinical_note", text=note, ocr_blocks=blocks)
            self.assertEqual(res["status"], "PENDING_HITL")
            self.assertIsNone(res["master_id"])
            self.assertFalse(res["rag_eligible"])
            self.assertTrue(res["run_id"].startswith("run_"))
            self.assertIn("OCR_LOW_CONFIDENCE", res["reason"])
            self.assertTrue(res["hitl_dispatch"]["dispatched"])

            dropped = Path(res["hitl_dispatch"]["path"])
            self.assertTrue(dropped.exists())
            payload = json.loads(dropped.read_text(encoding="utf-8"))
            self.assertEqual(payload["run_id"], res["run_id"])
            self.assertEqual(payload["field_evidence"]["mrn"]["bbox"], [9, 10, 11, 12])
            self.assertIn("mrn", payload["low_confidence_fields"])

    def test_webhook_sink_with_bearer_auth(self):
        sent = []

        def fake_post(url, headers, body, timeout):
            sent.append((url, headers, json.loads(body)))
            return 202, b"{}"

        sidecar = {
            "schema_version": "1.0",
            "run_id": "run_abc123",
            "doc_id": "doc_xyz",
            "source_hash": "h1",
            "source_uri": "file:///a.pdf",
            "resolution_status": "PENDING_HITL",
            "resolution_reason": "GRAY_ZONE",
            "field_evidence": {"dob": {"value": "1980-05-12", "confidence": 0.62, "bbox": [1, 2, 3, 4], "page": 1}},
        }
        old_url = os.environ.get("TEST_HOOK_URL")
        old_tok = os.environ.get("TEST_HOOK_TOK")
        os.environ["TEST_HOOK_URL"] = "https://hitl.example.org/hook"
        os.environ["TEST_HOOK_TOK"] = "tok-123"
        try:
            with tempfile.TemporaryDirectory() as td:
                out = emit_hitl_payload(
                    sidecar,
                    {
                        "mode": "webhook",
                        "webhook_url_env": "TEST_HOOK_URL",
                        "webhook_token_env": "TEST_HOOK_TOK",
                        "confidence_threshold": 0.85,
                    },
                    td,
                    transport=fake_post,
                )
            self.assertTrue(out["dispatched"])
            self.assertEqual(out["status_code"], 202)
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0][0], "https://hitl.example.org/hook")
            self.assertEqual(sent[0][1]["Authorization"], "Bearer tok-123")
            self.assertEqual(sent[0][2]["low_confidence_fields"], ["dob"])
            self.assertEqual(build_hitl_payload(sidecar)["run_id"], "run_abc123")
        finally:
            if old_url is None:
                os.environ.pop("TEST_HOOK_URL", None)
            else:
                os.environ["TEST_HOOK_URL"] = old_url
            if old_tok is None:
                os.environ.pop("TEST_HOOK_TOK", None)
            else:
                os.environ["TEST_HOOK_TOK"] = old_tok

    def test_batch_runner_shares_single_run_id(self):
        with tempfile.TemporaryDirectory() as td:
            pipe = MultimodalIngestPipeline(config_dir=REPO_ROOT / "configs", output_dir=td)
            runner = BatchIngestRunner(pipe, max_workers=2)
            docs = [
                SourceDocument("mem://1", "a.txt", ".txt", 10, lambda: b"hello one"),
                SourceDocument("mem://2", "b.txt", ".txt", 10, lambda: b"hello two"),
            ]
            results = runner.run_documents(docs)
            run_ids = {r["run_id"] for r in results}
            self.assertEqual(len(run_ids), 1)
            self.assertTrue(next(iter(run_ids)).startswith("run_"))


if __name__ == "__main__":
    unittest.main()
