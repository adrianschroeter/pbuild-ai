"""Tests for the task-focus prompt blocks (--fix --prompt / --modify scoping)."""

import os
import sys
import unittest
from pathlib import Path

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from pbuild_ai.utils import task_focus_block, task_spec_review_prompt


class TestTaskFocusBlock(unittest.TestCase):

    def test_contains_task_and_exclusivity(self):
        block = task_focus_block("Add a bash-completion subpackage")
        self.assertIn("Add a bash-completion subpackage", block)
        self.assertIn("Do this task and nothing else", block)
        self.assertIn("unrelated", block)

    def test_delimiters(self):
        block = task_focus_block("x")
        self.assertTrue(block.startswith("--- Task Focus ---"))
        self.assertTrue(block.endswith("--- End Task Focus ---"))


class TestTaskSpecReviewPrompt(unittest.TestCase):

    def test_works_the_task_not_an_audit(self):
        prompt = task_spec_review_prompt("Bump to 2.1 and add the new feature subpackage")
        self.assertIn("concrete task", prompt)
        self.assertIn("Bump to 2.1 and add the new feature subpackage", prompt)
        self.assertIn("Do NOT review the spec for unrelated issues", prompt)


class TestFocusedWiring(unittest.TestCase):
    """Static guards: the weak hint framing must not come back."""

    _MODULES = ("pbuild_ai.py", "modify_mode.py")

    def test_no_weak_user_hint_wording(self):
        pkg = Path(SRC_DIR) / "pbuild_ai"
        for name in self._MODULES:
            src = (pkg / name).read_text(encoding="utf-8")
            self.assertNotIn("prefer this over generic analysis", src,
                             f"{name} still downplays the user task")

    def test_fix_mode_uses_task_review_prompt(self):
        pkg = Path(SRC_DIR) / "pbuild_ai"
        src = (pkg / "pbuild_ai.py").read_text(encoding="utf-8")
        self.assertIn("if PROMPT_HINT and FIX_MODE:", src)
        self.assertIn("task_spec_review_prompt(PROMPT_HINT)", src)


class TestErrorPromptFocus(unittest.TestCase):

    def test_default_error_prompt_stays_on_root_cause(self):
        from pbuild_ai.context import PbuildContext
        self.assertIn("root cause of this failure",
                      PbuildContext(workspace_dir=".").default_error_prompt)


if __name__ == "__main__":
    unittest.main()
