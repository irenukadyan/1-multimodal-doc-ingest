import tempfile
import unittest
from datetime import date
from pathlib import Path

from src.identity_extractors import extract_parties, patient_identity
from src.identity_models import Identifier, PartyIdentity
from src.identity_normalize import name_similarity, normalize_dob, parse_name
from src.identity_profiles import HealthcareProfile, load_profiles
from src.identity_scoring import decide, score_candidate
from src.identity_service import IdentityService
from src.identity_store import IdentityStore
from src.identity_validation import confidence_cap, validate_identity

REPO_ROOT = Path(__file__).resolve().parent.parent

NOTE = "body\nRiverbend Regional Medical Center\nPATIENT\nMiranda, Madeline J\nDOB\n03/19/1956\nMRN\nRB5981233\nENCOUNTER\nE297152\n"
RAD = "Riverbend Regional Medical Center\nPATIENT\nMadeline J. Miranda\nDOB\nMar 19, 1956\nSEX\nF\nMRN\nRB5981233\nACCESSION\nRAD1\n"
LAB = "Quest Diagnostics Laboratories\nPATIENT\nMiranda, Madeline J\nDOB\n03/19/1956\nLAB PATIENT ID\nL1-764057\nACCESSION\nACC999\n"
BILL = "Guarantor\nANNE-MARIE O'BRIEN\n1 St\nPort Kevin MA 02123\nMember ID MCR613283795\nRiverbend Regional Medical Center\nITEMIZED STATEMENT\nPATIENT\nMADELINE MIRANDA\nACCOUNT #\n84127763\n"
CMS = (
    "HEALTH INSURANCE CLAIM FORM\n1a. INSURED'S I.D. NUMBER\nMCR613283795\n"
    "2. PATIENT'S NAME (Last, First)\nMIRANDA, MADELINE, J\n"
    "3. PATIENT'S BIRTH DATE\n03 19 1956 F\n"
    "4. INSURED'S NAME\nMIRANDA, MADELINE, J\n"
    "5. PATIENT'S ADDRESS\nCITY / STATE / ZIP CODE\nPORT KEVIN MA 02123\n"
    "26. PATIENT'S ACCOUNT NO.\n84127763\n"
    "32. SERVICE FACILITY LOCATION INFORMATION\nST. AURELIA COMMUNITY HOSPITAL\nCITY / STATE / ZIP CODE\nBOSTON MA 99999\n"
)


class TestIdentity(unittest.TestCase):
    def test_dob_normalization_edge_cases(self):
        self.assertEqual(normalize_dob("03/19/1956"), "1956-03-19")
        self.assertEqual(normalize_dob("Mar 19, 1956"), "1956-03-19")
        self.assertEqual(normalize_dob("March 19, 1956"), "1956-03-19")
        self.assertIsNone(normalize_dob("Marz 19, 1956"))
        self.assertIsNone(normalize_dob("01/01/2999"))
        # 2-digit year pivot in Jan 2026: Dec 31, '26 must be 1926, not rejected future 2026
        self.assertEqual(normalize_dob("12/31/26", today=date(2026, 1, 15)), "1926-12-31")
        self.assertEqual(normalize_dob("01/10/26", today=date(2026, 1, 15)), "2026-01-10")

    def test_name_parsing_and_similarity(self):
        self.assertEqual(parse_name("John Smith Jr"), ("SMITH", "JOHN", None))
        self.assertEqual(parse_name("Smith, John Jr"), ("SMITH", "JOHN", None))
        self.assertEqual(parse_name("Smith, John, Jr"), ("SMITH", "JOHN", None))
        self.assertGreaterEqual(name_similarity("Miranda, Madeline J", "MADELINE MIRANDA"), 0.95)
        # Single-token last-name-only must NOT reach 0.85 agreeing threshold
        self.assertLess(name_similarity("SMITH", "JOHN SMITH"), 0.85)

    def test_profile_validation_strict(self):
        for kw in [
            dict(weights={"name": -0.5}),
            dict(weights={}),
            dict(weights={"name": 0.6, "dob": 0.6}),
            dict(auto_link_threshold=0.5),
            dict(auto_link_threshold=float("nan")),
            dict(auto_link_threshold=True),
            dict(review_threshold=0.99),
            dict(minimum_agreeing_fields=1),
            dict(minimum_agreeing_fields=2.5),
            dict(minimum_agreeing_fields=True),
            dict(runner_up_margin=0.01),
        ]:
            with self.assertRaises(ValueError, msg=str(kw)):
                HealthcareProfile("x", **kw).validate()
        loaded = load_profiles(REPO_ROOT / "configs/identity_profiles.json")
        self.assertIn("provider-clinical", loaded)

    def test_extractors_lab_namespace_and_guarantor_zip_and_cms_zip(self):
        lab = patient_identity(LAB, "lab_report")
        self.assertIsNotNone(lab)
        self.assertEqual(lab.dob, "1956-03-19")
        self.assertEqual(lab.ids("lab_patient_id")[0].namespace, "lab.patient")
        self.assertEqual(lab.ids("mrn"), [])
        self.assertEqual(lab.ids("accession")[0].value, "ACC999")

        bill_parties = extract_parties(BILL, "itemized_bill")
        pat = [p for p in bill_parties if p.role == "patient"][0]
        guar = [p for p in bill_parties if p.role == "guarantor"][0]
        self.assertIsNone(pat.postal_code)  # guarantor != patient -> do not copy ZIP
        self.assertEqual(guar.name, "ANNE-MARIE O'BRIEN")

        cms = patient_identity(CMS, "cms1500_claim")
        self.assertEqual(cms.postal_code, "02123")  # not facility ZIP 99999

    def test_columnar_and_ocr_bill_and_payer_scope(self):
        col_bill = (
            "Riverbend Regional Medical CenteITrEMIZED STATEMENT - PATIENT FINANCIAL SERVICES\n"
            "PATIENT       ACCOUNT #      STATEMENT DATE\n"
            "MADELINE MIRANDA 84127763    09/16/2026\n"
            "Guarantor                Primary insurance         Attending\n"
            "MADELINE MIRANDA         Medicare Part B (Synthetic MAC) Kevin Calhoun, MD\n"
            "1029 Brian Glens         Member ID MCR613283795 Group GRP33368\n"
            "Port Kevin MA 02123\n"
        )
        p_col = patient_identity(col_bill, "itemized_bill")
        self.assertEqual(p_col.name, "MADELINE MIRANDA")
        self.assertEqual(p_col.ids("account_number")[0].value, "84127763")
        self.assertEqual(p_col.ids("member_id")[0].scope, "Medicare Part B")
        self.assertEqual(p_col.postal_code, "02123")

        scan_bill = (
            "Riverbend Regional Medical CenterEMIZED STATEMENT - PATIENT FINANCIAL SERVICES\n"
            "PATIENT\nMADELINE MIRANDA\nACCOUNT=\n84127763\n"
            "Guarantor\nMADELINE MIRANDA\n1029 Brian Glens\nPort Kevin MA 02123\n"
            "Primary insurance\nMedicare Part B (Synthetic MAC)\nMember ID MCR613283795\n"
        )
        p_scan = patient_identity(scan_bill, "itemized_bill")
        self.assertEqual(p_scan.name, "MADELINE MIRANDA")
        self.assertEqual(p_scan.ids("account_number")[0].value, "84127763")
        self.assertEqual(p_scan.ids("member_id")[0].scope, "Medicare Part B")

        col_cms = (
            "HEALTH INSURANCE CLAIM FORM\n"
            "1a. INSURED'S I.D. NUMBER\n"
            "MEDICARE [X] MEDICAID [ ] MCR613283795\n"
            "2. PATIENT'S NAME (Last) 3. PATIENT'S BIRTH DATE (MM DD YY) SEX 4. INSURED'S NAME\n"
            "MIRANDA, MADELINE, J      03 19 1956 F          MIRANDA, MADELINE, J\n"
            "10. IS PATIENT'S CONDITION RELATED TO: 11c. INSURANCE PLAN NAME OR PROGRAM NAME\n"
            "NO  NO NO                                       MEDICARE PART B (SYNTHETIC M\n"
            "25. FEDERAL TAX I.D. 26. PATIENT'S ACCOUNT NO.\n"
            "04-3318821 [X] EIN     84127763         YES\n"
        )
        p_cms = patient_identity(col_cms, "cms1500_claim")
        self.assertEqual(p_cms.ids("member_id")[0].scope, "MEDICARE PART B")

    def test_prebuilt_layout_html_tables_identity(self):
        ds_html = (
            "Riverbend Regional Medical Center\n"
            "PATIENT\nMiranda, Madeline J\nDOB\n03/19/1956\n"
            "<table><tr><th>MRN</th><th>ADMITTED</th><th>DISCHARGED</th></tr>"
            "<tr><td>RB5981233</td><td>08/02/2026</td><td>08/04/2026</td></tr></table>\n"
        )
        p = patient_identity(ds_html, "discharge_summary")
        self.assertEqual(p.name, "Miranda, Madeline J")
        self.assertEqual(p.dob, "1956-03-19")
        self.assertEqual(p.ids("mrn")[0].value, "RB5981233")

        bill_html = (
            "Riverbend Regional Medical CenterEMIZED STATEMENT\n"
            "PATIENT\nMADELINE MIRANDA\nACCOUNT=\n84127763\n"
            "<table><tr><th>Guarantor</th><th>Primary insurance</th><th rowspan=\"2\">Attending Kevin Calhoun, MD</th></tr>"
            "<tr><td>MADELINE MIRANDA</td><td>Medicare Part B (Synthetic MAC)</td></tr>"
            "<tr><td>1029 Brian Glens Port Kevin MA 02123</td><td>Member ID MCR613283795 Group GRP33368</td></tr></table>\n"
        )
        pb = patient_identity(bill_html, "itemized_bill")
        self.assertEqual(pb.name, "MADELINE MIRANDA")
        self.assertEqual(pb.ids("account_number")[0].value, "84127763")
        self.assertEqual(pb.ids("member_id")[0].value, "MCR613283795")
        self.assertEqual(pb.ids("member_id")[0].scope, "Medicare Part B")

    def test_strict_scoping_in_scoring_and_store(self):
        a = PartyIdentity("patient", name="Jane Doe", dob="1980-01-01", identifiers=[Identifier("mrn", "provider.mrn", "001", "HospA")])
        b_none = PartyIdentity("patient", name="Jane Doe", dob="1980-01-01", identifiers=[Identifier("mrn", "provider.mrn", "001", None)])
        b_other = PartyIdentity("patient", name="Jane Doe", dob="1980-01-01", identifiers=[Identifier("mrn", "provider.mrn", "001", "HospB")])
        prof = HealthcareProfile("p").validate()
        self.assertFalse(score_candidate(a, b_none, "M1", prof).strong_id_match)
        self.assertFalse(score_candidate(a, b_other, "M2", prof).strong_id_match)

        # Twin conflict blocks auto-link
        twin = PartyIdentity("patient", name="Jane Doe", dob="1980-01-02", identifiers=[Identifier("mrn", "provider.mrn", "001", "HospA")])
        d = decide(a, [("M3", twin)], prof)
        self.assertEqual(d.status, "REVIEW")
        self.assertIsNone(d.master_id)
        self.assertIn("dob_conflict", d.reason)

        with tempfile.TemporaryDirectory() as td:
            st = IdentityStore(Path(td) / "id.db")
            mid_a = st.create_entity(PartyIdentity("patient", name="Other One", dob="1970-01-01", identifiers=[Identifier("mrn", "provider.mrn", "99999", "HospA")]))
            q = PartyIdentity("patient", name="Jane Doe", dob="1990-01-01", identifiers=[Identifier("mrn", "provider.mrn", "99999", "HospB")])
            self.assertEqual(st.candidates(q), [])
            # Verify last_name updates when name arrives later
            mid_null = st.create_entity(PartyIdentity("patient", name=None, dob="1999-05-05"))
            st.attach(mid_null, PartyIdentity("patient", name="Alice Walker", dob="1999-05-05"))
            found = [m for m, _ in st.candidates(PartyIdentity("patient", name="Alice Walker"))]
            self.assertIn(mid_null, found)
            # Duplicate detection
            mid_dup = st.create_entity(PartyIdentity("patient", name="Alice Walker", dob="1999-05-05"))
            self.assertTrue(any(set(x["master_ids"]) == {mid_null, mid_dup} for x in st.possible_duplicates()))
            # Conflict logging (cannot steal HospA MRN onto mid_a -> mid_dup)
            st.attach(mid_dup, PartyIdentity("patient", name="Alice Walker", identifiers=[Identifier("mrn", "provider.mrn", "99999", "HospA")]))
            self.assertGreaterEqual(len(st.conflicts()), 1)

    def test_identity_service_validation_and_confidence_cap(self):
        p = PartyIdentity("patient", name="X", dob="1990-01-01")
        self.assertEqual(confidence_cap(p), ("AUTO", None))
        p.field_confidence = {"mrn": 0.62}
        self.assertEqual(confidence_cap(p)[0], "UNUSABLE")
        p.field_confidence = {"mrn": 0.82}
        self.assertEqual(confidence_cap(p)[0], "REVIEW")
        self.assertEqual(validate_identity(PartyIdentity("patient", "X", "2999-01-01", identifiers=[Identifier("mrn", "provider.mrn", "!!", "F")])), ["FORMAT_SUSPECT:mrn", "DOB_IMPLAUSIBLE"])

        with tempfile.TemporaryDirectory() as td:
            svc = IdentityService(
                IdentityStore(Path(td) / "cat.db"),
                profiles_path=str(REPO_ROOT / "configs/identity_profiles.json"),
                facilities_path=str(REPO_ROOT / "configs/facilities.json"),
            )
            a = svc.resolve_document(NOTE, "clinical_note")
            self.assertEqual(a["resolution_status"], "CONFIRMED")
            b = svc.resolve_document(RAD, "radiology_report")
            self.assertEqual(b["master_id"], a["master_id"])
            self.assertEqual(b["identity"]["dob"], "1956-03-19")
            low = svc.resolve_document(RAD, "radiology_report", field_confidence={"mrn": 0.55})
            self.assertEqual(low["resolution_status"], "PENDING_HITL")
            self.assertIsNone(low["master_id"])
            self.assertIn("OCR_LOW_CONFIDENCE", low["reason"])


if __name__ == "__main__":
    unittest.main()
