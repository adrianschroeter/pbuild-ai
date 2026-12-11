"""Tests for the AI model resolution order (--model, AI_MODEL, OLLAMA_MODEL).

The bug: with AI_HOST set to a non-Ollama server and AI_MODEL unset, a stale
OLLAMA_MODEL was still sent to that server, which answered
404 model_not_found. With a new-style server configured the model must be
auto-discovered instead.
"""

import sys
import types
import unittest

# Mock yaml before any pbuild_ai import
_yaml = types.ModuleType('yaml')
_yaml.YAMLError = Exception
sys.modules.setdefault('yaml', _yaml)

from pbuild_ai.pbuild_ai import _resolve_ai_model


class TestResolveAiModel(unittest.TestCase):

    def test_cli_arg_wins(self):
        env = {"AI_MODEL": "a", "OLLAMA_MODEL": "b", "AI_HOST": "http://h:8001"}
        self.assertEqual(_resolve_ai_model("cli", env=env), "cli")

    def test_ai_model_env_beats_cli_missing(self):
        env = {"AI_MODEL": "a", "OLLAMA_MODEL": "b"}
        self.assertEqual(_resolve_ai_model(None, env=env), "a")

    def test_ai_model_beats_ai_host_autodetect(self):
        env = {"AI_MODEL": "a", "OLLAMA_MODEL": "b", "AI_HOST": "http://h:8001"}
        self.assertEqual(_resolve_ai_model(None, env=env), "a")

    def test_ai_host_set_autodetects_despite_ollama_model(self):
        # The reported case: AI_HOST=http://biene:8001, no AI_MODEL, stale
        # OLLAMA_MODEL must not leak into the request.
        env = {"AI_HOST": "http://biene:8001", "OLLAMA_MODEL": "qwen3.6:35b-a3b"}
        self.assertEqual(_resolve_ai_model(None, env=env), "default")

    def test_ai_server_arg_autodetects_despite_ollama_model(self):
        env = {"OLLAMA_MODEL": "qwen3.6:35b-a3b"}
        self.assertEqual(
            _resolve_ai_model(None, ai_server="http://biene:8001", env=env),
            "default")

    def test_legacy_ollama_model_still_honored(self):
        # Pure legacy setup (no AI_HOST, no --ai-server): OLLAMA_MODEL wins.
        env = {"OLLAMA_HOST": "http://localhost:11434", "OLLAMA_MODEL": "llama3"}
        self.assertEqual(_resolve_ai_model(None, env=env), "llama3")

    def test_nothing_set_defaults(self):
        self.assertEqual(_resolve_ai_model(None, env={}), "default")

    def test_empty_env_values_treated_as_unset(self):
        env = {"AI_MODEL": "", "AI_HOST": "http://h:8001", "OLLAMA_MODEL": ""}
        self.assertEqual(_resolve_ai_model("", env=env), "default")


if __name__ == "__main__":
    unittest.main()
