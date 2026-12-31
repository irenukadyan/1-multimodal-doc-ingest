import json
import unittest

from src.ocr_providers import (
    AzureReadProvider,
    ByomVlmProvider,
    DEFAULT_ANNOTATION_PROMPT,
    FallbackOcrProvider,
    OcrError,
    get_annotation_provider,
)


class TestOcrProviders(unittest.TestCase):
    def test_azure_async_202_and_span_confidence(self):
        calls = []

        def fake_transport(method, url, headers, body):
            calls.append((method, url))
            if method == "POST":
                return 202, {"operation-location": "https://example.cognitiveservices.azure.com/op/1"}, b""
            payload = {
                "status": "succeeded",
                "analyzeResult": {
                    "pages": [
                        {
                            "pageNumber": 1,
                            "lines": [
                                {"content": "MRN: 1", "spans": [{"offset": 0, "length": 6}]},
                                {"content": "NOTE: 1", "spans": [{"offset": 7, "length": 7}]},
                            ],
                            "words": [
                                {"content": "MRN:", "confidence": 0.99, "span": {"offset": 0, "length": 4}},
                                {"content": "1", "confidence": 0.95, "span": {"offset": 5, "length": 1}},
                                {"content": "NOTE:", "confidence": 0.50, "span": {"offset": 7, "length": 5}},
                                {"content": "1", "confidence": 0.30, "span": {"offset": 13, "length": 1}},
                            ],
                        }
                    ]
                },
            }
            return 200, {}, json.dumps(payload).encode("utf-8")

        p = AzureReadProvider(
            endpoint="https://example.cognitiveservices.azure.com",
            key="test-key",
            transport=fake_transport,
            poll_seconds=0,
            sleep=lambda s: None,
        )
        r = p.extract(b"%PDF-1.4")
        self.assertEqual(r.blocks[0].confidence, 0.97)
        self.assertEqual(r.blocks[1].confidence, 0.40)
        self.assertEqual([c[0] for c in calls], ["POST", "GET"])

    def test_azure_retries_on_429_and_succeeds(self):
        attempts = []
        sleeps = []

        def flaky(method, url, headers, body):
            attempts.append((method, url))
            if method == "POST" and len(attempts) == 1:
                return 429, {"Retry-After": "1"}, b"rate limited"
            if method == "POST":
                return 202, {"operation-location": "https://example.azure.com/op/1"}, b""
            return 200, {}, json.dumps({"status": "succeeded", "analyzeResult": {"pages": [{"pageNumber": 1, "lines": [{"content": "OK"}], "words": []}]}}).encode()

        p = AzureReadProvider(
            endpoint="https://example.azure.com",
            key="k",
            transport=flaky,
            poll_seconds=0,
            sleep=sleeps.append,
            max_retries=3,
        )
        r = p.extract(b"%PDF")
        self.assertEqual(r.text, "OK")
        self.assertEqual([c[0] for c in attempts], ["POST", "POST", "GET"])
        self.assertEqual(sleeps, [1.0])

    def test_azure_layout_markdown_url_and_content(self):
        seen_urls = []

        def transport(method, url, headers, body):
            seen_urls.append(url)
            return 200, {}, json.dumps({
                "status": "succeeded",
                "analyzeResult": {
                    "content": "# Report\n\n<table><tr><th>A</th></tr><tr><td>1</td></tr></table>",
                    "pages": [{"pageNumber": 1, "lines": [{"content": "A"}], "words": [{"content": "A", "confidence": 0.99}]}],
                },
            }).encode()

        p = AzureReadProvider(
            endpoint="https://example.azure.com",
            key="k",
            model_id="prebuilt-layout",
            output_format="markdown",
            transport=transport,
        )
        r = p.extract(b"%PDF")
        self.assertIn("prebuilt-layout:analyze", seen_urls[0])
        self.assertIn("outputContentFormat=markdown", seen_urls[0])
        self.assertEqual(r.engine, "azure-layout")
        self.assertIn("<table>", r.text)
        self.assertEqual(r.blocks[0].confidence, 0.99)

    def test_azure_sync_200(self):
        def transport(method, url, headers, body):
            return 200, {}, json.dumps({"status": "succeeded", "analyzeResult": {"pages": [{"pageNumber": 1, "lines": [{"content": "OK"}], "words": []}]}}).encode()

        r = AzureReadProvider(endpoint="https://example.azure.com", key="k", transport=transport).extract(b"%PDF")
        self.assertEqual(r.text, "OK")

    def test_azure_rejects_foreign_operation_host(self):
        def transport(method, url, headers, body):
            return 202, {"operation-location": "https://evil.example/steal-key"}, b""

        with self.assertRaises(OcrError):
            AzureReadProvider(endpoint="https://good.azure.com", key="k", transport=transport).extract(b"%PDF")

    def test_byom_vlm_unified_extract_and_fallback(self):
        def fake_vlm(method, url, headers, body):
            req = json.loads(body)
            self.assertIn("data:image/jpeg;base64,", req["messages"][0]["content"][1]["image_url"]["url"])
            return 200, {}, json.dumps({"choices": [{"message": {"content": "hello from vlm"}}]}).encode()

        vlm = ByomVlmProvider(base_url="https://api.example/v1", api_key="k", transport=fake_vlm)
        res = vlm.extract(b"\xff\xd8\xff\xe0dummy")
        self.assertEqual(res.text, "hello from vlm")

        class FailingPrimary:
            name = "fail"
            def extract(self, data, content_type="application/pdf"):
                raise OcrError("boom")

        fb = FallbackOcrProvider(FailingPrimary(), vlm)
        self.assertEqual(fb.extract(b"\xff\xd8\xff\xe0dummy").text, "hello from vlm")

    def test_annotation_provider_defaults_to_qwen_chart_diagram_prompt(self):
        import os
        from pathlib import Path

        old_key = os.environ.get("GROQ_API_KEY")
        old_model = os.environ.pop("ANNOTATION_VLM_MODEL", None)
        os.environ["GROQ_API_KEY"] = "test-groq"
        try:
            cfg_path = Path(__file__).resolve().parent.parent / "configs/ocr.json"
            ann = get_annotation_provider(config_path=cfg_path)
            self.assertIsInstance(ann, ByomVlmProvider)
            self.assertEqual(ann.model, "qwen/qwen3.8-27b")
            self.assertIn("chart", ann.default_prompt.lower())
            self.assertIn("diagram", ann.default_prompt.lower())
            self.assertIn("chart", DEFAULT_ANNOTATION_PROMPT.lower())
        finally:
            if old_key is None:
                os.environ.pop("GROQ_API_KEY", None)
            else:
                os.environ["GROQ_API_KEY"] = old_key
            if old_model is not None:
                os.environ["ANNOTATION_VLM_MODEL"] = old_model


if __name__ == "__main__":
    unittest.main()
