"""Tests for folder-hierarchy versioning, non-year version ordering, retention, and archival."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from src.batch_runner import BatchIngestRunner
from src.pipeline import MultimodalIngestPipeline
from src.versioning import compute_logical_doc_id, extract_hierarchy_metadata, parse_source_version

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestRepo1VersioningAndRetention(unittest.TestCase):
    def test_hierarchy_and_non_year_version_parsing(self):
        meta = extract_hierarchy_metadata(
            source_uri="/data/contracts/2025/Aetna/Hospital_A/Inpatient_Contract_v2.1.pdf",
            filename="Inpatient_Contract_v2.1.pdf",
            text="Effective Date: 2025-07-01\nExpiration Date: 2026-06-30",
            source_metadata={"relative_path": "2025/Aetna/Hospital_A/Inpatient_Contract_v2.1.pdf"},
        )
        self.assertEqual(meta["effective_year"], 2025)
        self.assertEqual(meta["effective_date"], "2025-07-01")
        self.assertEqual(meta["expiration_date"], "2026-06-30")
        self.assertEqual(meta["payer"], "Aetna")
        self.assertEqual(meta["provider"], "Hospital_A")
        self.assertEqual(meta["source_version"], "v2.1")
        self.assertGreater(meta["source_version_rank"], 2.0)

        # Yearly and versioned filenames share one logical_doc_id
        id_2024 = compute_logical_doc_id(
            tenant_id="default",
            master_id="ME-1",
            doc_type="payer_contract",
            filename="Inpatient_Contract_2024.pdf",
            payer="Aetna",
            provider="Hospital_A",
        )
        id_2026 = compute_logical_doc_id(
            tenant_id="default",
            master_id="ME-1",
            doc_type="payer_contract",
            filename="Inpatient_Contract_2026_v2.pdf",
            payer="Aetna",
            provider="Hospital_A",
        )
        self.assertEqual(id_2024, id_2026)

        lbl, rank = parse_source_version("Fee_Schedule_Rev3.pdf")
        self.assertEqual(lbl, "v3")
        self.assertEqual(rank, 3.0)

    def test_yearly_folder_superseding_and_retention_window(self):
        """2019 (outside 5yr retention) -> ARCHIVED; 2023 -> SUPERSEDED; 2026 -> ACTIVE."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            contracts_root = root / "contracts"
            for yr, rate in ((2019, "$900"), (2023, "$1100"), (2026, "$1350")):
                d = contracts_root / str(yr) / "Aetna" / "MetroHospital"
                d.mkdir(parents=True, exist_ok=True)
                (d / "Inpatient_Contract.md").write_text(
                    f"Patient: Smith, John\nDOB: 03/19/1975\nMRN: AET900123\nFacility: Metro Hospital\n"
                    f"Payer Agreement Effective Date: {yr}-01-01\n"
                    f"Annual Aetna Metro Hospital Inpatient Reimbursement Contract for {yr}.\n"
                    f"Inpatient base rate: {rate} per diem across all acute inpatient medical-surgical admissions.\n",
                    encoding="utf-8",
                )

            out_dir = root / "out"
            pipe = MultimodalIngestPipeline(config_dir=REPO_ROOT / "configs", output_dir=out_dir)
            runner = BatchIngestRunner(pipe, max_workers=1)
            results = runner.run_path(contracts_root)
            self.assertEqual(len(results), 3)

            master_id = results[0]["master_id"]
            self.assertIsNotNone(master_id)
            manifest = pipe.catalog.manifest(master_id)
            by_year = {m["effective_year"]: m for m in manifest}

            # 2026 is ACTIVE and latest
            self.assertEqual(by_year[2026]["lifecycle_status"], "ACTIVE")
            self.assertTrue(by_year[2026]["is_latest"])
            self.assertTrue(by_year[2026]["rag_eligible"])

            # 2023 is within 5 years of 2026 -> SUPERSEDED, still rag_eligible for history/fallback
            self.assertEqual(by_year[2023]["lifecycle_status"], "SUPERSEDED")
            self.assertFalse(by_year[2023]["is_latest"])
            self.assertEqual(by_year[2023]["superseded_by_doc_id"], by_year[2026]["doc_id"])
            self.assertTrue(by_year[2023]["rag_eligible"])

            # 2019 is outside 5 years of 2026 -> ARCHIVED, rag_eligible=False
            self.assertEqual(by_year[2019]["lifecycle_status"], "ARCHIVED")
            self.assertFalse(by_year[2019]["is_latest"])
            self.assertFalse(by_year[2019]["rag_eligible"])

            # Sidecar JSON synced atomically with lifecycle status
            sc_2023 = json.loads(Path(by_year[2023]["sidecar_path"]).read_text(encoding="utf-8"))
            self.assertEqual(sc_2023["versioning"]["lifecycle_status"], "SUPERSEDED")
            self.assertFalse(sc_2023["versioning"]["is_latest"])

            sc_2019 = json.loads(Path(by_year[2019]["sidecar_path"]).read_text(encoding="utf-8"))
            self.assertEqual(sc_2019["versioning"]["lifecycle_status"], "ARCHIVED")
            self.assertFalse(sc_2019["rag_eligible"])

            # Deleting 2023 file from disk archives it on next batch run
            (contracts_root / "2023" / "Aetna" / "MetroHospital" / "Inpatient_Contract.md").unlink()
            runner.run_path(contracts_root)
            manifest_after = {m["effective_year"]: m for m in pipe.catalog.manifest(master_id)}
            self.assertEqual(manifest_after[2023]["lifecycle_status"], "ARCHIVED")
            self.assertFalse(manifest_after[2023]["rag_eligible"])

    def test_non_year_ordering_by_version_tag_and_mtime_and_count_cap(self):
        """When NO year exists in folders/filenames, v2 beats v1 and newer mtime beats older mtime."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            folder = root / "policies" / "Aetna" / "MetroHospital"
            folder.mkdir(parents=True, exist_ok=True)

            # Ingest v1, v2, v3 with NO year anywhere
            for v_tag, rate in (("v1", "$100"), ("v2", "$115"), ("v3", "$130")):
                (folder / f"Fee_Schedule_{v_tag}.md").write_text(
                    f"Patient: Doe, Jane\nDOB: 04/12/1982\nMRN: AET777712\nFacility: Metro Hospital\n"
                    f"Payer Agreement Fee Schedule {v_tag}: CPT 99213 reimbursement rate = {rate} per encounter.\n"
                    f"Applies to outpatient evaluation and management services rendered at contracted sites.\n",
                    encoding="utf-8",
                )

            pipe = MultimodalIngestPipeline(config_dir=REPO_ROOT / "configs", output_dir=root / "out")
            pipe.cfg["versioning"]["max_superseded_versions"] = 1  # Keep only 1 superseded + 1 active
            runner = BatchIngestRunner(pipe, max_workers=1)
            res = runner.run_path(root / "policies")
            self.assertEqual(len(res), 3)

            mid = res[0]["master_id"]
            by_file = {m["file"]: m for m in pipe.catalog.manifest(mid)}
            self.assertEqual(by_file["Fee_Schedule_v3.md"]["lifecycle_status"], "ACTIVE")
            self.assertTrue(by_file["Fee_Schedule_v3.md"]["is_latest"])
            self.assertEqual(by_file["Fee_Schedule_v2.md"]["lifecycle_status"], "SUPERSEDED")
            self.assertTrue(by_file["Fee_Schedule_v2.md"]["rag_eligible"])
            # v1 exceeds max_superseded_versions=1 -> ARCHIVED
            self.assertEqual(by_file["Fee_Schedule_v1.md"]["lifecycle_status"], "ARCHIVED")
            self.assertFalse(by_file["Fee_Schedule_v1.md"]["rag_eligible"])

            # Now test pure in-place edit (no year, no v-tag, ordered by mtime)
            inplace_dir = root / "inplace" / "Aetna" / "MetroHospital"
            inplace_dir.mkdir(parents=True)
            f = inplace_dir / "Standard_Terms.md"
            f.write_text(
                "Payer Agreement Standard Terms Revision A for acute outpatient clinic procedures and care.\n"
                "Reimbursement schedule applies to all participating outpatient facilities under contract.\n",
                encoding="utf-8",
            )
            os.utime(f, (1700000000, 1700000000))
            r1 = runner.run_path(root / "inplace")
            f.write_text(
                "Payer Agreement Standard Terms Revision B updated for acute outpatient clinic procedures.\n"
                "Reimbursement schedule applies to all participating outpatient facilities under contract.\n",
                encoding="utf-8",
            )
            os.utime(f, (1700050000, 1700050000))
            r2 = runner.run_path(root / "inplace")

            m_in = [m for m in pipe.catalog.manifest(r1[0]["master_id"]) if m["file"] == "Standard_Terms.md"]
            self.assertEqual(len(m_in), 2)
            latest = [m for m in m_in if m["is_latest"]]
            self.assertEqual(len(latest), 1)
            self.assertEqual(latest[0]["doc_id"], r2[0]["doc_id"])


if __name__ == "__main__":
    unittest.main()
