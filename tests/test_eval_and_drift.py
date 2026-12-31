import unittest

from src.drift import null_rate_report
from src.eval_harness import evaluate


class TestEvalAndDrift(unittest.TestCase):
    def test_drift_min_samples_and_party_identity_keys(self):
        r_small = null_rate_report([("note", {"name": "Jane"})], threshold=0.2, min_samples=5)
        self.assertFalse(r_small["alert"])
        rows = [("note", {"name": "Jane", "identifiers": [{"type": "mrn", "value": "RB123456"}]}) for _ in range(5)]
        r = null_rate_report(rows, threshold=0.2, min_samples=5)
        self.assertTrue(r["alert"])
        self.assertIn("dob", r["by_doc_type"]["note"]["alerts"])
        self.assertEqual(r["by_doc_type"]["note"]["null_rates"]["patient_name"], 0.0)
        self.assertEqual(r["by_doc_type"]["note"]["null_rates"]["mrn"], 0.0)

    def test_eval_harness_metrics_and_scan_quality(self):
        records = [
            {"true_patient": "P1", "predicted_master": "P1", "status": "CONFIRMED", "doc_type": "lab", "scan_quality": "digital"},
            {"true_patient": "P2", "predicted_master": "P1", "status": "CONFIRMED", "doc_type": "bill", "scan_quality": "scan"},
            {"true_patient": "P2", "predicted_master": None, "status": "PENDING_HITL", "doc_type": "bill", "scan_quality": "scan"},
            {"true_patient": "P3", "predicted_master": None, "status": "CONFIRMED", "doc_type": "note", "scan_quality": "digital"},
        ]
        m = evaluate(records)
        self.assertEqual(m["false_merges"], 1)
        self.assertEqual(m["confirmed_missing_master"], 1)
        self.assertEqual(m["auto_linked"], 2)
        self.assertEqual(m["auto_link_precision"], 0.5)
        self.assertIn("scan", m["by_scan_quality"])


if __name__ == "__main__":
    unittest.main()
