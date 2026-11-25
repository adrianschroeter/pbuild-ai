"""Tests for -M/--flavor: forwarded to pbuild as --buildflavor.

pbuild only accepts --buildflavor together with --single (or --orphan), so the
whole-project build must not receive it."""

import os
import sys
import tempfile
import types
import unittest
from unittest import mock

# Mock yaml before any pbuild_ai import
_yaml = types.ModuleType('yaml')
_yaml.YAMLError = Exception
sys.modules['yaml'] = _yaml

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from pbuild_ai.workspace import RpmSourceManager


class TestFlavorForwarding(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pbuild_test_")
        self.captured = []

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run(self, manager, fn, *args, **kw):
        def fake_run(cmd, cwd, stream_output=False):
            self.captured.append(list(cmd))
            return types.SimpleNamespace(stdout="")

        with mock.patch.object(manager, "_run_captured", side_effect=fake_run):
            fn(*args, **kw)
        return self.captured[-1]

    def test_project_build_forwards_buildflavor(self):
        mgr = RpmSourceManager(self.tmpdir, flavor="llvm20")
        cmd = self._run(mgr, mgr.run_project_build, "clang")
        self.assertIn("--single", cmd)
        self.assertEqual(cmd[cmd.index("--buildflavor") + 1], "llvm20")

    def test_orphan_build_forwards_buildflavor(self):
        mgr = RpmSourceManager(self.tmpdir, flavor="llvm20")
        cmd = self._run(mgr, mgr.run_orphan_build)
        self.assertIn("--orphan", cmd)
        self.assertEqual(cmd[cmd.index("--buildflavor") + 1], "llvm20")

    def test_full_project_build_omits_buildflavor(self):
        # pbuild dies on --buildflavor without --single — do not pass it there.
        mgr = RpmSourceManager(self.tmpdir, flavor="llvm20")
        cmd = self._run(mgr, mgr.run_full_project_build)
        self.assertIn("--abort-on-fail", cmd)
        self.assertNotIn("--buildflavor", cmd)

    def test_no_flavor_flag_without_option(self):
        mgr = RpmSourceManager(self.tmpdir)
        self.assertIsNone(mgr.flavor)
        cmd = self._run(mgr, mgr.run_project_build, "clang")
        self.assertNotIn("--buildflavor", cmd)
        cmd = self._run(mgr, mgr.run_orphan_build)
        self.assertNotIn("--buildflavor", cmd)


if __name__ == "__main__":
    unittest.main()
