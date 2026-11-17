"""Model-specific credentials must not leak into model listings or other profiles."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import llm


class ModelCredentialTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config_path = Path(self.temp.name) / "llm_config.json"
        self.secrets_path = self.config_path.with_name("llm_secrets.local.json")
        self.secrets_path.write_text(json.dumps({"modelscope": "test-local-secret"}))
        self.path_patch = patch.object(llm, "llm_config_path", return_value=self.config_path)
        self.path_patch.start(); self.addCleanup(self.path_patch.stop)
        self.profile = {"base_url":"https://mock.invalid/v1", "model":"mock-model", "api_key_env":"TEST_MODEL_KEY"}

    def test_local_key_is_specific_to_the_model(self):
        self.assertEqual(llm._build_config("modelscope", self.profile, {}, with_env_fallback=False).api_key, "test-local-secret")
        self.assertEqual(llm._build_config("other", self.profile, {}, with_env_fallback=False).api_key, "")

    def test_explicit_profile_and_environment_keys_take_precedence(self):
        with patch.dict(os.environ, TEST_MODEL_KEY="test-environment-secret"):
            self.assertEqual(llm._build_config("modelscope", self.profile, {}).api_key, "test-environment-secret")
            profile = {**self.profile,"api_key":"test-explicit-secret"}
            self.assertEqual(llm._build_config("modelscope", profile, {}).api_key, "test-explicit-secret")

    def test_invalid_local_secrets_are_ignored(self):
        for data in ('invalid json', '[]', '{"modelscope":123}'):
            self.secrets_path.write_text(data)
            self.assertEqual(llm._local_model_key("modelscope"), "")

    def test_model_listing_does_not_expose_credential(self):
        with patch.object(llm, "_read_raw_config", return_value={"models":{"modelscope":self.profile}}):
            listing = llm.list_llm_models()
        self.assertTrue(listing[0]["ready"])
        self.assertNotIn("test-local-secret", json.dumps(listing))
        self.assertNotIn("api_key", listing[0])
