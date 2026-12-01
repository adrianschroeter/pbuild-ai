"""Unit tests for --thinking-level mapping.

Ollama: the top-level 'think' field (bool or budget level string).
OpenAI-compatible servers: 'reasoning_effort'.
An explicit --ai-option think=... must always win over the level."""

import os
import sys
import unittest

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from pbuild_ai.context import PbuildContext
from pbuild_ai.llm_client import LlmAnalyzer


def make_analyzer(thinking_level=None, ollama=True, options=None,
                  thinking_capable=True):
    """Build an analyzer without touching the network (skips __init__ probing)."""
    ai = LlmAnalyzer.__new__(LlmAnalyzer)
    ai.options = dict(options or {})
    ai.thinking_level = thinking_level or "auto"
    ai._model_thinking_capable = thinking_capable
    ai._trust_tools = True
    ai._think_unsupported = False
    ai._openai_mode = not ollama
    ai.max_tokens = 32768
    ai.debug = False
    return ai


def ollama_payload(ai, tool_calling=True):
    return ai._apply_options_and_format({"model": "m", "messages": []},
                                        tool_calling=tool_calling)


class TestOllamaThink(unittest.TestCase):
    def test_auto_tool_round_enables_thinking(self):
        payload = ollama_payload(make_analyzer())
        self.assertIs(payload["think"], True)
        self.assertEqual(payload["options"]["num_predict"], 16384)

    def test_auto_plain_round_omits_think(self):
        payload = ollama_payload(make_analyzer(), tool_calling=False)
        self.assertNotIn("think", payload)
        self.assertEqual(payload["options"]["num_predict"], 32768)

    def test_off_disables_thinking(self):
        payload = ollama_payload(make_analyzer("off"))
        self.assertIs(payload["think"], False)
        self.assertEqual(payload["options"]["num_predict"], 8192)

    def test_off_budget_applies_to_plain_rounds_too(self):
        payload = ollama_payload(make_analyzer("off"), tool_calling=False)
        self.assertIs(payload["think"], False)

    def test_on_enables_thinking_in_plain_rounds(self):
        payload = ollama_payload(make_analyzer("on"), tool_calling=False)
        self.assertIs(payload["think"], True)

    def test_budget_levels_pass_string_through(self):
        for lvl in ("low", "medium", "high"):
            payload = ollama_payload(make_analyzer(lvl))
            self.assertEqual(payload["think"], lvl)

    def test_low_budget_shrinks_num_predict_medium_keeps_it(self):
        self.assertEqual(ollama_payload(make_analyzer("low"))["options"]["num_predict"], 8192)
        self.assertEqual(ollama_payload(make_analyzer("medium"))["options"]["num_predict"], 16384)

    def test_explicit_ai_option_wins_over_level(self):
        ai = make_analyzer("off", options={"think": True})
        payload = ollama_payload(ai)
        self.assertIs(payload["think"], True)
        # and the other direction
        ai = make_analyzer("high", options={"think": False})
        payload = ollama_payload(ai)
        self.assertIs(payload["think"], False)

    def test_unsupported_think_is_dropped_for_truthy_values(self):
        ai = make_analyzer("on")
        ai._think_unsupported = True
        payload = ollama_payload(ai)
        self.assertNotIn("think", payload)

    def test_unsupported_think_keeps_false(self):
        ai = make_analyzer("off")
        ai._think_unsupported = True
        payload = ollama_payload(ai)
        self.assertIs(payload["think"], False)

    def test_auto_needs_capability_but_levels_trust_model(self):
        ai = make_analyzer(thinking_capable=False)
        self.assertNotIn("think", ollama_payload(ai))
        ai = make_analyzer("low", thinking_capable=False)
        self.assertEqual(ollama_payload(ai)["think"], "low")


class TestOpenaiReasoningEffort(unittest.TestCase):
    def test_off_maps_to_none(self):
        params = make_analyzer("off", ollama=False)._to_openai_options()
        self.assertEqual(params["reasoning_effort"], "none")

    def test_levels_map_directly(self):
        for lvl in ("low", "medium", "high"):
            params = make_analyzer(lvl, ollama=False)._to_openai_options()
            self.assertEqual(params["reasoning_effort"], lvl)

    def test_auto_and_on_leave_server_default(self):
        for lvl in ("auto", "on"):
            params = make_analyzer(lvl, ollama=False)._to_openai_options()
            self.assertNotIn("reasoning_effort", params)


class TestWiring(unittest.TestCase):
    def test_context_default_is_auto(self):
        self.assertEqual(PbuildContext(workspace_dir=".").thinking_level, "auto")

    def test_analyzer_stores_level(self):
        import inspect
        params = inspect.signature(LlmAnalyzer.__init__).parameters
        self.assertIn("thinking_level", params)
        self.assertEqual(params["thinking_level"].default, "auto")


if __name__ == "__main__":
    unittest.main()
