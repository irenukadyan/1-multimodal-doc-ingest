import json
import tempfile
import unittest
from pathlib import Path

from src.config_schema import ConfigError, load_json_strict, validate, validate_all
from src.env_config import llm_settings, load_dotenv_file

REPO_ROOT = Path(__file__).resolve().parent.parent


class TestConfigAndEnv(unittest.TestCase):
    def test_all_repo_configs_valid(self):
        checked = validate_all(REPO_ROOT / "configs")
        self.assertEqual(
            set(checked),
            {
                "ingest.json",
                "identity_profiles.json",
                "facilities.json",
                "ocr.json",
                "llm.json",
            },
        )

    def test_duplicate_json_keys_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "dup.json"
            p.write_text('{"a": 1, "a": 2}', encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_json_strict(p)

    def test_nan_and_unique_items_type_safety(self):
        with self.assertRaises(ConfigError):
            validate({"x": float("nan")}, {"type": "object", "properties": {"x": {"type": "number"}}})
        # [1, "1"] must be treated as distinct items
        self.assertTrue(validate([1, "1"], {"type": "array", "uniqueItems": True}))
        with self.assertRaises(ConfigError):
            validate([1, 1], {"type": "array", "uniqueItems": True})

    def test_cross_field_safety_rules(self):
        ip_schema = load_json_strict(REPO_ROOT / "configs/schemas/identity_profiles.schema.json")
        with self.assertRaises(ConfigError):
            validate(
                {"active_profile": "missing", "profiles": {"p": {"auto_link_threshold": 0.92}}},
                ip_schema,
                "identity_profiles.json",
            )
        with self.assertRaises(ConfigError):
            validate(
                {
                    "active_profile": "p",
                    "profiles": {"p": {"auto_link_threshold": 0.85, "review_threshold": 0.95}},
                },
                ip_schema,
                "identity_profiles.json",
            )
        with self.assertRaises(ConfigError):
            validate(
                {"active_profile": "p", "profiles": {"p": {"runner_up_margin": 0.0}}},
                ip_schema,
                "identity_profiles.json",
            )

        ocr_schema = load_json_strict(REPO_ROOT / "configs/schemas/ocr.schema.json")
        with self.assertRaises(ConfigError):
            validate(
                {"ocr": {"provider": "azure"}, "hitl": {"mode": "disabled_auto"}},
                ocr_schema,
                "ocr.json",
            )

    def test_dotenv_bom_and_llm_settings(self):
        import os

        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / ".env"
            env_file.write_bytes("\ufeffTEST_BOM_KEY='abc'\n".encode("utf-8"))
            os.environ.pop("TEST_BOM_KEY", None)
            self.assertTrue(load_dotenv_file(env_file, override=True))
            self.assertEqual(os.environ.get("TEST_BOM_KEY"), "abc")
            os.environ.pop("TEST_BOM_KEY", None)

            # Empty .env with no key -> enabled=False
            empty_env = Path(td) / "empty.env"
            empty_env.write_text("# comment only\n", encoding="utf-8")
            old = os.environ.pop("GROQ_API_KEY", None)
            old_llm = os.environ.pop("LLM_API_KEY", None)
            try:
                s = llm_settings(REPO_ROOT / "configs/llm.json", dotenv_path=empty_env)
                self.assertFalse(s["enabled"])
                self.assertIsNone(s["api_key"])
            finally:
                if old is not None:
                    os.environ["GROQ_API_KEY"] = old
                if old_llm is not None:
                    os.environ["LLM_API_KEY"] = old_llm

    def test_single_openai_compat_base_url_drives_all_clients(self):
        import os
        from src.llm_client import ResilientLLMClient
        from src.ocr_providers import _build_single, get_annotation_provider

        saved = {
            k: os.environ.get(k)
            for k in (
                "OPENAI_COMPAT_BASE_URL",
                "LLM_BASE_URL",
                "OCR_VLM_BASE_URL",
                "ANNOTATION_VLM_BASE_URL",
                "GROQ_API_KEY",
            )
        }
        try:
            # Set empty strings so load_dotenv_file() does not reload user's .env overrides.
            for k in ("LLM_BASE_URL", "OCR_VLM_BASE_URL", "ANNOTATION_VLM_BASE_URL"):
                os.environ[k] = ""
            os.environ["OPENAI_COMPAT_BASE_URL"] = "http://127.0.0.1:11434/v1"
            os.environ["GROQ_API_KEY"] = "test-key"

            llm = ResilientLLMClient(load_json_strict(REPO_ROOT / "configs/llm.json")["llm"])
            self.assertEqual(llm.base_url, "http://127.0.0.1:11434/v1/chat/completions")

            ocr_cfg = load_json_strict(REPO_ROOT / "configs/ocr.json")["ocr"]
            vlm_ocr = _build_single("byom_vlm", ocr_cfg)
            self.assertEqual(vlm_ocr.base_url, "http://127.0.0.1:11434/v1/chat/completions")

            ann = get_annotation_provider(REPO_ROOT / "configs/ocr.json")
            self.assertEqual(ann.base_url, "http://127.0.0.1:11434/v1/chat/completions")

            # Per-service override wins over shared URL
            os.environ["ANNOTATION_VLM_BASE_URL"] = "https://vision.example.org/v1"
            ann_override = get_annotation_provider(REPO_ROOT / "configs/ocr.json")
            self.assertEqual(ann_override.base_url, "https://vision.example.org/v1/chat/completions")

            # Ensure no hardcoded provider URLs remain in tracked LLM/OCR configs
            self.assertNotIn("base_url", load_json_strict(REPO_ROOT / "configs/llm.json")["llm"])
            self.assertNotIn("base_url", ocr_cfg)
            self.assertNotIn("base_url", load_json_strict(REPO_ROOT / "configs/ocr.json")["annotation"])
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
