"""本地模型配置的读写测试，不发网络请求。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from harness.config import load_llm_config, save_llm_config
from harness.llm import OpenAICompatLLM


class LLMConfigTest(unittest.TestCase):
    def test_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "llm.json"
            with mock.patch.dict(os.environ, {}, clear=True):
                save_llm_config(
                    {
                        "base_url": "https://example.test/v1",
                        "model": "model-a",
                        "api_key": "sk-test",
                        "timeout": 33,
                    },
                    path,
                )
                config = load_llm_config(path)
            self.assertEqual(config["base_url"], "https://example.test/v1")
            self.assertEqual(config["model"], "model-a")
            self.assertEqual(config["api_key"], "sk-test")
            self.assertEqual(config["timeout"], 33)

    def test_blank_key_keeps_existing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "llm.json"
            with mock.patch.dict(os.environ, {}, clear=True):
                save_llm_config({"model": "m1", "api_key": "sk-keep"}, path)
                save_llm_config({"model": "m2", "api_key": ""}, path)
                config = load_llm_config(path)
            self.assertEqual(config["model"], "m2")
            self.assertEqual(config["api_key"], "sk-keep")

    def test_env_overrides_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "llm.json"
            with mock.patch.dict(os.environ, {}, clear=True):
                save_llm_config({"model": "file-model"}, path)
            with mock.patch.dict(
                os.environ, {"HARNESS_LLM_MODEL": "env-model"}, clear=True
            ):
                config = load_llm_config(path)
            self.assertEqual(config["model"], "env-model")

    def test_missing_config_raises_for_real_llm(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(RuntimeError):
                OpenAICompatLLM(base_url="", model="")

    def test_local_model_without_key_is_allowed(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            llm = OpenAICompatLLM(
                base_url="http://127.0.0.1:11434/v1",
                model="qwen2.5",
                api_key="",
            )
        self.assertEqual(llm.model, "qwen2.5")


if __name__ == "__main__":
    unittest.main()
