"""Unit tests for the run_in_buildroot tool: schema, dispatch and runner.

The tool exposes a shell in the failed RPM build environment during deep
analysis. execute_tool_calls forwards the call to a BuildrootRunner (or a
compatible object); BuildrootRunner lazily starts a BuildrootSession and
classifies start failures."""

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

# mock yaml before any pbuild_ai import (see test_anti_oscillation.py)
_yaml = types.ModuleType('yaml')
_yaml.YAMLError = Exception
sys.modules.setdefault('yaml', _yaml)

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from pbuild_ai.tools import (RUN_IN_BUILDROOT_TOOL, build_tools_list,
                             execute_tool_calls, format_tool_display)
from pbuild_ai.utils import tool_result_limit
from pbuild_ai.workspace import BuildrootRunner, RpmSourceManager


class TestSchema(unittest.TestCase):
    def test_not_in_default_tools_list(self):
        names = [t["function"]["name"] for t in build_tools_list()]
        self.assertNotIn("run_in_buildroot", names)

    def test_schema_shape(self):
        fn = RUN_IN_BUILDROOT_TOOL["function"]
        self.assertEqual(fn["name"], "run_in_buildroot")
        self.assertIn("commands", fn["parameters"]["properties"])
        self.assertEqual(fn["parameters"]["required"], ["commands"])


class RecordingRunner:
    def __init__(self):
        self.batches = []
        self.closed = False

    def run(self, commands):
        self.batches.append(list(commands))
        return "$ ok\n" + "; ".join(commands)

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, status=True, out="shell-out"):
        self.status = status
        self.out = out
        self.commands = []
        self.closed = False
        self.starts = 0

    def start(self, timeout=600):
        self.starts += 1
        return self.status

    def run(self, command, timeout=15):
        self.commands.append(command)
        return self.out

    def close(self):
        self.closed = True


class TestDispatch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="pbuild_br_")
        self.ws = self.tmp.name
        self.manager = RpmSourceManager(str(self.ws))

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, tool_input, runner=None):
        results = execute_tool_calls([("run_in_buildroot", tool_input)],
                                     self.manager, self.ws,
                                     buildroot_runner=runner)
        self.assertEqual(len(results), 1)
        return results[0]

    def test_unavailable_without_runner(self):
        r = self._run({"commands": ["ls"]})
        self.assertTrue(r.startswith("Error: run_in_buildroot is not available"), r)

    def test_forwards_commands(self):
        runner = RecordingRunner()
        r = self._run({"commands": ["pwd", "ls -la"]}, runner)
        self.assertEqual(runner.batches, [["pwd", "ls -la"]])
        self.assertIn("pwd", r)

    def test_single_string_command_normalized(self):
        runner = RecordingRunner()
        self._run({"commands": "pwd"}, runner)
        self.assertEqual(runner.batches, [["pwd"]])

    def test_command_alias_key(self):
        runner = RecordingRunner()
        self._run({"command": "whoami"}, runner)
        self.assertEqual(runner.batches, [["whoami"]])

    def test_commands_capped_at_eight(self):
        runner = RecordingRunner()
        cmds = [f"cmd{i}" for i in range(12)]
        self._run({"commands": cmds}, runner)
        self.assertEqual(runner.batches, [cmds[:8]])

    def test_missing_commands_rejected(self):
        r = self._run({}, RecordingRunner())
        self.assertTrue(r.startswith("Error: run_in_buildroot: 'commands'"), r)

    def test_runner_exception_becomes_error_result(self):
        class Boom:
            def run(self, commands):
                raise RuntimeError("pty died")
        r = self._run({"commands": ["ls"]}, Boom())
        self.assertTrue(r.startswith("Error: run_in_buildroot:"), r)
        self.assertIn("pty died", r)


class TestBuildrootRunner(unittest.TestCase):
    def _runner(self, status=True):
        sessions = []

        def factory():
            s = FakeSession(status=status)
            sessions.append(s)
            return s
        return BuildrootRunner(factory), sessions

    def test_lazy_start_and_reuse(self):
        runner, sessions = self._runner()
        self.assertEqual(sessions, [])  # nothing started before first run
        out = runner.run(["pwd"])
        self.assertEqual(len(sessions), 1)
        self.assertIn("$ pwd", out)
        self.assertIn("shell-out", out)
        runner.run(["ls"])
        self.assertEqual(len(sessions), 1)  # session reused
        self.assertEqual(sessions[0].commands, ["pwd", "ls"])

    def test_batch_formats_each_command(self):
        runner, _ = self._runner()
        out = runner.run(["a", "b"])
        self.assertIn("$ a\nshell-out", out)
        self.assertIn("$ b\nshell-out", out)

    def test_env_failure_sets_flag_and_permanently_unavailable(self):
        runner, sessions = self._runner(status="ENV_FAILURE")
        out = runner.run(["pwd"])
        self.assertTrue(out.startswith("Error: run_in_buildroot unavailable"), out)
        self.assertIn("--clean", out)
        self.assertTrue(runner.env_failure)
        self.assertTrue(sessions[0].closed)
        out2 = runner.run(["pwd"])
        self.assertTrue(out2.startswith("Error: run_in_buildroot unavailable"), out2)

    def test_unresolvable_does_not_trigger_clean_retry_flag(self):
        runner, sessions = self._runner(status="UNRESOLVABLE")
        out = runner.run(["pwd"])
        self.assertIn("unresolvable", out.lower())
        self.assertFalse(runner.env_failure)

    def test_shell_not_opened_is_unavailable_and_closed(self):
        runner, sessions = self._runner(status=False)
        out = runner.run(["pwd"])
        self.assertTrue(out.startswith("Error: run_in_buildroot unavailable"), out)
        self.assertTrue(sessions[0].closed)

    def test_close_without_session_is_noop(self):
        runner, _ = self._runner()
        runner.close()
        self.assertFalse(runner.env_failure)

    def test_close_terminates_session(self):
        runner, sessions = self._runner()
        runner.run(["pwd"])
        runner.close()
        self.assertTrue(sessions[0].closed)


class TestDisplay(unittest.TestCase):
    def test_result_limit_is_generous(self):
        self.assertGreater(tool_result_limit("run_in_buildroot"),
                           tool_result_limit("web_fetch"))

    def test_format_display_shows_command_summary(self):
        inp = {"commands": ["ls /usr/include | grep pcre", "pwd"]}
        disp = format_tool_display("run_in_buildroot", inp, "$ ls ...\n$ pwd", False)
        self.assertIn("2 command(s)", disp)
        self.assertIn("ls /usr/include", disp)

    def test_primary_arg_shows_first_command_and_count(self):
        from pbuild_ai.llm_client import _primary_arg
        arg = _primary_arg("run_in_buildroot", {"commands": ["free -m", "ls", "ldd x"]})
        self.assertTrue(arg.startswith("free -m"), arg)
        self.assertIn("(+2)", arg)


class TestLegacyProtocolRemoved(unittest.TestCase):
    """The bespoke NEXT:/DONE: pre-loop shell is gone: the [DEEP_ANALYZE]
    marker now just offers the run_in_buildroot tool in the fix loop."""

    def setUp(self):
        import pbuild_ai.workspace as ws_mod
        import pbuild_ai.pbuild_ai as pai_mod
        self.ws_src = Path(ws_mod.__file__).read_text()
        self.pai_src = Path(pai_mod.__file__).read_text()

    def test_session_and_shell_function_deleted(self):
        from pbuild_ai.workspace import RpmSourceManager
        self.assertFalse(hasattr(RpmSourceManager, "run_deep_analyze_shell"))
        self.assertNotIn("_extract_shell_command", self.ws_src)

    def test_no_legacy_call_or_reanalysis_left(self):
        self.assertNotIn("run_deep_analyze_shell", self.pai_src)
        self.assertNotIn("deep_exploration", self.pai_src)

    def test_marker_feeds_the_tool_loop(self):
        # The marker sets the per-attempt flag and the runner setup honours it.
        self.assertIn("_offer_buildroot = True", self.pai_src)
        self.assertIn("(_offer_buildroot or DEEP_ANALYZE)", self.pai_src)


if __name__ == "__main__":
    unittest.main()
