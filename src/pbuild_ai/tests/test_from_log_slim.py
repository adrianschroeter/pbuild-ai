"""Tests for keeping --from-log failures inside the model context: oversized
logs are reduced to an excerpt while the full log is staged in the workspace
for the AI's grep/read_file tools."""

import os
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

# Mock yaml before any pbuild_ai import (headless test host has no yaml)
if 'yaml' not in sys.modules:
    _yaml = types.ModuleType('yaml')
    _yaml.YAMLError = Exception
    sys.modules['yaml'] = _yaml

from pbuild_ai import pbuild_ai as pai


def _big_log(size=300_000):
    head = "[    0s] LOG opening lines of the build\n"
    middle = "noise line about compiling stuff\n"
    error = "[   42s] gcc: error: missing header Foo.h: No such file or directory\n"
    tail = "build aborting with status 1 at the very end\n"
    log = head
    while len(log) < size:
        log += middle
    return log + error + tail


class TestPrepareExternalLogContext(unittest.TestCase):
    def setUp(self):
        self.ws = Path(tempfile.mkdtemp(prefix="pai_from_log_"))

    def tearDown(self):
        shutil.rmtree(self.ws, ignore_errors=True)

    def test_small_log_returned_verbatim_and_not_staged(self):
        log = "small failure: error: nope\n"
        ctx, staged = pai._prepare_external_log_context(log, workspace_dir=self.ws)
        self.assertEqual(ctx, log)
        self.assertIsNone(staged)
        self.assertFalse((self.ws / pai._STAGED_LOG_NAME).exists())

    def test_staged_copy_is_removed_at_exit(self):
        log = _big_log()
        ctx, staged = pai._prepare_external_log_context(log, workspace_dir=self.ws,
                                                        max_chars=20000)
        self.assertEqual(staged, pai._STAGED_LOG_NAME)
        self.assertTrue((self.ws / staged).is_file())
        # atexit runs _cleanup_staged_logs(): the copy may hold credentials
        # from the log and must not stay in the workspace.
        pai._cleanup_staged_logs()
        self.assertFalse((self.ws / staged).exists())

    def test_large_log_is_excerpted(self):
        log = _big_log()
        max_chars = 20000
        ctx, staged = pai._prepare_external_log_context(log, workspace_dir=self.ws,
                                                        max_chars=max_chars)
        self.assertEqual(staged, pai._STAGED_LOG_NAME)
        self.assertLess(len(ctx), max_chars)
        # The full log itself is staged so tools can still reach every byte.
        self.assertEqual((self.ws / staged).read_text(encoding="utf-8"), log)
        # Excerpt keeps error lines, head and tail.
        self.assertIn("missing header Foo.h", ctx)
        self.assertIn("LOG opening lines of the build", ctx)
        self.assertIn("build aborting with status 1 at the very end", ctx)
        self.assertIn("bytes omitted", ctx)

    def test_pointer_is_first_and_names_the_staged_file(self):
        # The fix round embeds error_context[:6000]; the pointer to the full
        # copy must be inside that prefix, before any log content.
        ctx, staged = pai._prepare_external_log_context(_big_log(), workspace_dir=self.ws,
                                                        max_chars=20000)
        self.assertTrue(ctx.startswith("--- FULL LOG ---"))
        prefix = ctx[:6000]
        self.assertIn(pai._STAGED_LOG_NAME, prefix)
        self.assertIn("grep", prefix)
        self.assertIn("read_file", prefix)

    def test_staging_failure_still_returns_bounded_excerpt(self):
        missing = self.ws / "no-such-dir"
        log = _big_log()
        ctx, staged = pai._prepare_external_log_context(log, workspace_dir=missing,
                                                        max_chars=20000)
        self.assertIsNone(staged)
        self.assertLess(len(ctx), 21000)
        self.assertIn("could not be staged", ctx)
        self.assertIn("missing header Foo.h", ctx)

    def test_staged_name_is_not_a_source_file_for_diffs(self):
        # llm_client filters .log paths out of the change diff; the staged
        # name relies on that convention.
        self.assertTrue(pai._STAGED_LOG_NAME.endswith(".log"))
        self.assertTrue(pai._STAGED_LOG_NAME.startswith("."))


class TestFixLoopWiring(unittest.TestCase):
    """Static guards: the --from-log diagnosis pass must go through the
    prompt-sizing helper, never embed the raw log again."""

    def test_external_log_pass_uses_the_helper(self):
        src = (Path(SRC_DIR) / "pbuild_ai" / "pbuild_ai.py").read_text(encoding="utf-8")
        self.assertIn("error_context, _staged_log = _prepare_external_log_context("
                      "current_build_out)", src)
        self.assertNotIn("error_context = current_build_out\n",
                         src.split("if _external_log:")[1].split("elif")[0])


if __name__ == "__main__":
    unittest.main()
