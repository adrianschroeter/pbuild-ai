"""Skill-based fixes must display their diff and update the spec file."""

import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from pbuild_ai.workspace import RpmSourceManager


class TestFixFileContent(unittest.TestCase):

    def test_changed_content_is_diffed_and_written(self):
        ws = Path(tempfile.mkdtemp(prefix="pbuild_test_fix_file_content_"))
        self.addCleanup(shutil.rmtree, ws, True)
        spec = ws / "music-assistant.spec"
        spec.write_text("Name: music-assistant\nVersion: 1.0\n")
        manager = RpmSourceManager(str(ws))
        output = io.StringIO()

        with contextlib.redirect_stdout(output):
            manager.fix_file_content(
                spec, lambda content: content.replace("1.0", "1.1"))

        self.assertEqual(spec.read_text(), "Name: music-assistant\nVersion: 1.1\n")
        self.assertIn("[SKILL] --- Diff for", output.getvalue())
        self.assertIn("-Version: 1.0", output.getvalue())
        self.assertIn("+Version: 1.1", output.getvalue())


if __name__ == "__main__":
    unittest.main()
