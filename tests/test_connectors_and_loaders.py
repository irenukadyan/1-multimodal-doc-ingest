import io
import tempfile
import unittest
import zipfile
from pathlib import Path

from src.connectors import LocalPathConnector, SourceDocument, register_connector, resolve_connector
from src.document_loaders import MultiFormatLoader, stitch_cross_page_tables
from src.ocr_providers import OcrBlock, OcrResult

MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


def make_test_docx() -> bytes:
    buf = io.BytesIO()
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body>"
        '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Lab Report</w:t></w:r></w:p>'
        "<w:p><w:r><w:t>Riverbend Regional Medical Center</w:t></w:r></w:p>"
        "<w:tbl>"
        "<w:tr><w:tc><w:p><w:r><w:t>Test</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>Value</w:t></w:r></w:p></w:tc></w:tr>"
        "<w:tr><w:tc><w:p><w:r><w:t>K+</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>4.2</w:t></w:r></w:p></w:tc></w:tr>"
        "</w:tbl>"
        "</w:body></w:document>"
    )
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("word/document.xml", xml)
        zf.writestr("word/media/chart.png", MINIMAL_PNG)
    return buf.getvalue()


class FakeOcr:
    name = "fake-ocr"

    def extract(self, data: bytes, content_type: str = "application/pdf") -> OcrResult:
        return OcrResult(
            text="Transcribed OCR text with smudged token",
            blocks=[OcrBlock("smudged", confidence=0.3)],
            engine="fake-ocr",
        )


class TestConnectorsAndLoaders(unittest.TestCase):
    def test_local_connector_and_custom_scheme(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "a.txt").write_text("hello", encoding="utf-8")
            (root / "sub").mkdir()
            (root / "sub" / "b.csv").write_text("col1,col2\n1,2\n", encoding="utf-8")
            (root / "skip.exe").write_bytes(b"nope")

            docs = LocalPathConnector(root).list_documents(extensions=[".txt", ".csv"])
            self.assertEqual([d.filename for d in docs], ["a.txt", "b.csv"])

            class MemConnector:
                name = "mem"
                def __init__(self, uri, cfg):
                    self.uri = uri
                def list_documents(self, extensions=None, recursive=True):
                    return [SourceDocument(self.uri, "m.txt", ".txt", 2, lambda: b"hi")]

            register_connector("memtest", MemConnector)
            c = resolve_connector("memtest://bucket/m.txt")
            self.assertEqual(c.list_documents()[0].read_bytes(), b"hi")

    def test_docx_routes_embedded_visual_to_annotation_provider(self):
        class FakeAnnotator:
            name = "groq-qwen-annotator"
            def extract(self, data: bytes, content_type: str = "image/png") -> OcrResult:
                return OcrResult(text="| Metric | Value |\n| --- | --- |\n| A1c | 8.3 |", blocks=[], engine=self.name)

        class MustNotCallOcr:
            name = "azure-ocr"
            def extract(self, data: bytes, content_type: str = "image/png") -> OcrResult:
                raise AssertionError("OCR should not handle embedded chart/diagram when annotation_provider is set")

        with tempfile.TemporaryDirectory() as td:
            loader = MultiFormatLoader(
                ocr_provider=MustNotCallOcr(),
                annotation_provider=FakeAnnotator(),
                visuals_dir=Path(td) / "vis",
            )
            dx = loader.load(make_test_docx(), "chart_and_diagram.docx")
            self.assertEqual(dx.route, "DOCX_XML+VLM_ANNOTATED_IMAGE")
            self.assertEqual(dx.annotation_engine, "groq-qwen-annotator")
            self.assertEqual(dx.annotation_count, 1)
            self.assertIsNone(dx.ocr_engine)
            self.assertIn("VISUAL_ANNOTATION_START", dx.markdown)
            self.assertIn("A1c | 8.3", dx.markdown)

    def test_docx_html_csv_json_image_loaders(self):
        with tempfile.TemporaryDirectory() as td:
            loader = MultiFormatLoader(ocr_provider=FakeOcr(), visuals_dir=Path(td) / "vis")

            dx = loader.load(make_test_docx(), "report.docx")
            self.assertIn("# Lab Report", dx.markdown)
            self.assertIn("| Test | Value |", dx.markdown)
            self.assertIn("Transcribed OCR text", dx.markdown)
            self.assertEqual(len(dx.assets), 1)

            img = loader.load(MINIMAL_PNG, "scan.png")
            self.assertEqual(img.route, "OCR_IMAGE")
            self.assertEqual(img.ocr_engine, "fake-ocr")

            html = loader.load(b"<html><script>bad()</script><body><h1>Title</h1><p>Body</p></body></html>", "p.html")
            self.assertIn("Title", html.markdown)
            self.assertNotIn("bad()", html.markdown)

            csv_doc = loader.load(b"A,B\n1,2\n3,4\n", "t.csv")
            self.assertIn("| A | B |", csv_doc.markdown)

            js = loader.load(b'{"k": "v"}', "d.json")
            self.assertIn('"k": "v"', js.markdown)

            bad_js = loader.load(b"{oops", "bad.json")
            self.assertIsNotNone(bad_js.error)

    def test_table_stitching_respects_table_type(self):
        p1 = "HDR\n| A | B |\n| --- | --- |\n| 1 | 2 |"
        p2 = "| A | B |\n| --- | --- |\n| 3 | 4 |"
        merged = stitch_cross_page_tables([p1, p2])
        self.assertEqual(merged.count("| A | B |"), 1)
        self.assertNotIn("---\n\n|", merged)

        # Pipe table must not stitch with unrelated layout line
        mixed = stitch_cross_page_tables(["| A | B |", "Item      Price"])
        self.assertIn("\n\n---\n\n", mixed)


if __name__ == "__main__":
    unittest.main()
