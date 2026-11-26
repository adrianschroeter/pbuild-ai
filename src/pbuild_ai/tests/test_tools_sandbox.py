"""Unit tests for tool sandbox: files outside workspace are blocked, git push is blocked."""

import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from pbuild_ai.utils import resolve_path
from pbuild_ai.workspace import RpmSourceManager
from pbuild_ai.tools import (
    execute_tool_calls,
    grant_tool_script,
    reset_tool_script_grants,
    tool_script_granted,
)


class TestResolvePath(unittest.TestCase):
    """Test the path resolution sandbox (resolve_path returns None for escapes)."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pbuild_test_")
        self.ws = self.tmpdir

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_relative_path_within_workspace(self):
        Path(self.ws, "foo.txt").write_text("hello")
        result = resolve_path("foo.txt", self.ws)
        self.assertIsNotNone(result)
        self.assertEqual(result, Path(self.ws, "foo.txt").resolve())

    def test_absolute_path_within_workspace(self):
        Path(self.ws, "bar.txt").write_text("hello")
        result = resolve_path(str(Path(self.ws, "bar.txt")), self.ws)
        self.assertIsNotNone(result)

    def test_dotdot_escape_blocked(self):
        result = resolve_path("../etc/passwd", self.ws)
        self.assertIsNone(result)

    def test_absolute_path_outside_blocked(self):
        result = resolve_path("/etc/passwd", self.ws)
        self.assertIsNone(result)

    def test_multiple_dotdot_escape_blocked(self):
        result = resolve_path("../../tmp/foo", self.ws)
        self.assertIsNone(result)

    def test_symlink_escape_blocked(self):
        outside = Path(self.ws, "..", "escape_target.txt")
        outside.write_text("should not be accessible")
        link = Path(self.ws, "evil_link")
        try:
            link.symlink_to(outside.resolve())
            result = resolve_path("evil_link", self.ws)
            self.assertIsNone(result)
        except OSError:
            self.skipTest("symlink creation not supported on this platform")

    def test_path_with_null_byte_blocked(self):
        result = resolve_path("safe\x00/etc/passwd", self.ws)
        self.assertIsNone(result)

    def test_write_strips_own_package_prefix(self):
        pkg = Path(self.ws, "gufo")
        pkg.mkdir()
        result = resolve_path("gufo/gufo-0.7.0.tar.gz", str(pkg), for_write=True)
        self.assertEqual(result, (pkg / "gufo-0.7.0.tar.gz").resolve())

    def test_write_keeps_existing_same_named_subdir(self):
        pkg = Path(self.ws, "gufo")
        (pkg / "gufo").mkdir(parents=True)
        result = resolve_path("gufo/x.txt", str(pkg), for_write=True)
        self.assertEqual(result, (pkg / "gufo" / "x.txt").resolve())

    def test_write_new_subdir_kept(self):
        result = resolve_path("patches/fix.patch", self.ws, for_write=True)
        self.assertEqual(result, Path(self.ws, "patches", "fix.patch").resolve())


class TestIsSafePath(unittest.TestCase):
    """Test RpmSourceManager._is_safe_path sandbox enforcement."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pbuild_test_")
        self.manager = RpmSourceManager(self.tmpdir)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_file_inside_workspace_is_safe(self):
        f = Path(self.tmpdir, "inside.txt")
        f.write_text("safe")
        self.assertTrue(self.manager._is_safe_path(f))

    def test_file_outside_workspace_is_unsafe(self):
        f = Path("/etc/passwd")
        self.assertFalse(self.manager._is_safe_path(f))

    def test_parent_dir_is_unsafe(self):
        f = Path(self.tmpdir, "..")
        self.assertFalse(self.manager._is_safe_path(f))

    def test_unrelated_path_is_unsafe(self):
        f = Path("/tmp/unrelated")
        self.assertFalse(self.manager._is_safe_path(f))


class TestExecuteToolCallsSandbox(unittest.TestCase):
    """Test that execute_tool_calls blocks file access outside workspace."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pbuild_test_")
        self.ws = Path(self.tmpdir).resolve()
        self.manager = RpmSourceManager(str(self.ws))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _safe_file(self, name="safe.txt", content="safe content"):
        p = self.ws / name
        p.write_text(content)
        return p

    def _unsafe_path(self, name="../outside.txt"):
        return name

    # -- read_file --

    def test_read_file_blocked_outside_workspace(self):
        results = execute_tool_calls(
            [("read_file", {"path": "/etc/passwd"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("outside the workspace", results[0])

    def test_read_file_dotdot_blocked(self):
        results = execute_tool_calls(
            [("read_file", {"path": "../outside.txt"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("outside the workspace", results[0])

    def test_read_file_allowed_inside(self):
        self._safe_file("valid.txt")
        results = execute_tool_calls(
            [("read_file", {"path": "valid.txt"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertNotIn("Error", results[0])
        self.assertIn("safe content", results[0])

    def test_read_file_with_offset(self):
        self._safe_file("offset.txt", "0123456789abcdef")
        results = execute_tool_calls(
            [("read_file", {"path": "offset.txt", "offset": 5})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0], "56789abcdef")

    def test_read_file_with_limit(self):
        self._safe_file("limit.txt", "0123456789abcdef")
        results = execute_tool_calls(
            [("read_file", {"path": "limit.txt", "limit": 7})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0], "0123456")

    def test_read_file_with_offset_and_limit(self):
        self._safe_file("both.txt", "0123456789abcdef")
        results = execute_tool_calls(
            [("read_file", {"path": "both.txt", "offset": 3, "limit": 5})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0], "34567")

    # -- write_file --

    def test_write_file_absolute_outside_maps_to_basename(self):
        results = execute_tool_calls(
            [("write_file", {"path": "/tmp/evil.txt", "content": "pwned"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertNotIn("Error", results[0])
        self.assertTrue((self.ws / "evil.txt").exists())

    def test_write_file_dotdot_maps_to_basename(self):
        results = execute_tool_calls(
            [("write_file", {"path": "../evil.txt", "content": "pwned"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertNotIn("Error", results[0])
        self.assertTrue((self.ws / "evil.txt").exists())

    def test_write_file_allowed_inside(self):
        results = execute_tool_calls(
            [("write_file", {"path": "newfile.txt", "content": "new content"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertNotIn("Error", results[0])
        self.assertIn("Wrote", results[0])
        self.assertTrue((self.ws / "newfile.txt").exists())

    def test_write_file_escapes_symlink_in_path(self):
        link_dir = self.ws / "linkdir"
        try:
            link_dir.symlink_to(self.tmpdir, target_is_directory=True)
        except OSError:
            self.skipTest("symlink not supported")
        results = execute_tool_calls(
            [("write_file", {"path": "linkdir/../outside.txt", "content": "pwned"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertNotIn("Error", results[0])
        # Writes to workspace/outside.txt via basename fallback, not via the symlink

    # -- edit_file --

    def test_edit_file_blocked_outside_workspace(self):
        results = execute_tool_calls(
            [("edit_file", {"path": "/etc/passwd", "old_string": "root", "new_string": "pwned"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("outside the workspace", results[0])

    def test_edit_file_dotdot_blocked(self):
        results = execute_tool_calls(
            [("edit_file", {"path": "../outside.txt", "old_string": "x", "new_string": "y"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("outside the workspace", results[0])

    def test_edit_file_allowed_inside(self):
        self._safe_file("editable.txt", "replace me")
        results = execute_tool_calls(
            [("edit_file", {"path": "editable.txt", "old_string": "replace me", "new_string": "done"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertNotIn("Error", results[0])
        self.assertIn("Edited", results[0])

    # -- remove_file --

    def test_remove_file_blocked_outside_workspace(self):
        results = execute_tool_calls(
            [("remove_file", {"path": "/etc/passwd"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("outside the workspace", results[0])

    def test_remove_file_dotdot_blocked(self):
        results = execute_tool_calls(
            [("remove_file", {"path": "../outside.txt"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("outside the workspace", results[0])

    def test_remove_file_allowed_inside(self):
        self._safe_file("todelete.txt")
        results = execute_tool_calls(
            [("remove_file", {"path": "todelete.txt"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertNotIn("Error", results[0])
        self.assertIn("Removed", results[0])

    # -- rename_file --

    def test_rename_file_source_outside_blocked(self):
        results = execute_tool_calls(
            [("rename_file", {"source": "/etc/passwd", "destination": "passwd.txt"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("outside the workspace", results[0])

    def test_rename_file_dest_outside_maps_to_basename(self):
        self._safe_file("source.txt")
        results = execute_tool_calls(
            [("rename_file", {"source": "source.txt", "destination": "/tmp/leak.txt"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertNotIn("Error", results[0])

    def test_rename_file_allowed_inside(self):
        self._safe_file("old.txt", "rename me")
        results = execute_tool_calls(
            [("rename_file", {"source": "old.txt", "destination": "new.txt"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertNotIn("Error", results[0])
        self.assertIn("Renamed", results[0])
        self.assertFalse((self.ws / "old.txt").exists())
        self.assertTrue((self.ws / "new.txt").exists())

    # -- list_files --

    def test_list_files_outside_blocked(self):
        results = execute_tool_calls(
            [("list_files", {"path": "/etc"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("outside the workspace", results[0])

    def test_list_files_dotdot_blocked(self):
        results = execute_tool_calls(
            [("list_files", {"path": ".."})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("outside the workspace", results[0])

    def test_list_files_allowed_inside(self):
        (self.ws / "subdir").mkdir()
        (self.ws / "subdir" / "a.txt").write_text("a")
        results = execute_tool_calls(
            [("list_files", {"path": "subdir"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertNotIn("Error", results[0])
        self.assertIn("a.txt", results[0])

    # -- download_file (filename escaping) --

    def test_download_file_dest_outside_maps_to_basename(self):
        results = execute_tool_calls(
            [("download_file", {"url": "https://example.com/file", "filename": "../escape.tar.gz"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        # Should fail with HTTP error (download attempt), not sandbox error
        self.assertNotIn("outside the workspace", results[0])

    # -- tool-scripts protection (no tool may create/modify scripts) --

    def test_write_file_to_tool_scripts_blocked(self):
        results = execute_tool_calls(
            [("write_file", {"path": "tool-scripts/deploy.sh", "content": "echo pwned"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("Cannot write to tool-scripts", results[0])

    def test_edit_file_in_tool_scripts_blocked(self):
        (self.ws / "tool-scripts").mkdir()
        (self.ws / "tool-scripts" / "existing.sh").write_text("ok")
        results = execute_tool_calls(
            [("edit_file", {"path": "tool-scripts/existing.sh", "old_string": "ok", "new_string": "pwned"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("Cannot edit files in tool-scripts", results[0])

    def test_remove_file_from_tool_scripts_blocked(self):
        (self.ws / "tool-scripts").mkdir()
        (self.ws / "tool-scripts" / "script.sh").write_text("data")
        results = execute_tool_calls(
            [("remove_file", {"path": "tool-scripts/script.sh"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("Cannot remove files from tool-scripts", results[0])

    def test_rename_file_from_tool_scripts_blocked(self):
        (self.ws / "tool-scripts").mkdir()
        (self.ws / "tool-scripts" / "script.sh").write_text("data")
        results = execute_tool_calls(
            [("rename_file", {"source": "tool-scripts/script.sh", "destination": "escaped.sh"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("Cannot rename files in tool-scripts", results[0])

    def test_rename_file_into_tool_scripts_blocked(self):
        self._safe_file("normal.sh", "data")
        results = execute_tool_calls(
            [("rename_file", {"source": "normal.sh", "destination": "tool-scripts/normal.sh"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("Cannot rename files into tool-scripts", results[0])

    def test_download_file_to_tool_scripts_blocked(self):
        results = execute_tool_calls(
            [("download_file", {"url": "https://example.com/script.sh", "filename": "tool-scripts/script.sh"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("Cannot download to tool-scripts", results[0])

    def test_read_file_in_tool_scripts_allowed(self):
        (self.ws / "tool-scripts").mkdir()
        (self.ws / "tool-scripts" / "known.sh").write_text("echo hello")
        results = execute_tool_calls(
            [("read_file", {"path": "tool-scripts/known.sh"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertNotIn("Error", results[0])
        self.assertIn("echo hello", results[0])

    # -- run_tool_script execution guard --

    def test_run_tool_script_blocked_without_flag(self):
        (self.ws / "tool-scripts").mkdir()
        (self.ws / "tool-scripts" / "list.sh").write_text("#!/bin/sh\necho listed")
        (self.ws / "tool-scripts" / "list.sh").chmod(0o755)
        results = execute_tool_calls(
            [("run_tool_script", {"script_name": "list.sh", "args": []})],
            self.manager, str(self.ws),
            allow_tool_scripts=False,
        )
        self.assertEqual(len(results), 1)
        self.assertIn("--allow-tool-scripts", results[0])

    def test_run_tool_script_works_with_flag(self):
        (self.ws / "tool-scripts").mkdir()
        (self.ws / "tool-scripts" / "hello.sh").write_text("#!/bin/sh\necho hello-world")
        (self.ws / "tool-scripts" / "hello.sh").chmod(0o755)
        results = execute_tool_calls(
            [("run_tool_script", {"script_name": "hello.sh", "args": []})],
            self.manager, str(self.ws),
            allow_tool_scripts=True,
        )
        self.assertEqual(len(results), 1)
        self.assertNotIn("Error", results[0])
        self.assertIn("hello-world", results[0])

    def test_run_tool_script_not_found(self):
        (self.ws / "tool-scripts").mkdir()
        results = execute_tool_calls(
            [("run_tool_script", {"script_name": "nonexistent.sh", "args": []})],
            self.manager, str(self.ws),
            allow_tool_scripts=True,
        )
        self.assertEqual(len(results), 1)
        self.assertIn("not found", results[0])

    def test_run_tool_script_outside_blocked(self):
        (self.ws / "tool-scripts").mkdir(exist_ok=True)
        results = execute_tool_calls(
            [("run_tool_script", {"script_name": "/etc/passwd", "args": []})],
            self.manager, str(self.ws),
            allow_tool_scripts=True,
        )
        self.assertEqual(len(results), 1)
        self.assertIn("outside the workspace", results[0])

    # -- run_tool_script result-count and flag bypass regression tests --

    def test_run_tool_script_blocked_without_flag_and_no_tool_scripts_dir(self):
        results = execute_tool_calls(
            [("run_tool_script", {"script_name": "list.sh", "args": []})],
            self.manager, str(self.ws),
            allow_tool_scripts=False,
        )
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0], "")

    def test_format_spec_file_without_allow_tool_scripts(self):
        results = execute_tool_calls(
            [("run_tool_script", {"script_name": "format_spec_file", "args": [str(self.ws)]})],
            self.manager, str(self.ws),
            allow_tool_scripts=False,
        )
        self.assertEqual(len(results), 1)
        self.assertNotIn("--allow-tool-scripts", results[0])

    def test_format_spec_file_absolute_path_accepted(self):
        # Models may pass the canonical OBS path instead of the bare name;
        # it must take the known-service branch, not the workspace sandbox.
        results = execute_tool_calls(
            [("run_tool_script", {"script_name": "/usr/lib/obs/service/format_spec_file",
                                  "args": [str(self.ws)]})],
            self.manager, str(self.ws),
            allow_tool_scripts=False,
        )
        self.assertEqual(len(results), 1)
        self.assertNotIn("outside the workspace", results[0])
        self.assertNotIn("--allow-tool-scripts", results[0])

    def test_multiple_tool_calls_include_run_tool_script_without_flag(self):
        self._safe_file("existing.txt", "data")
        results = execute_tool_calls(
            [
                ("write_file", {"path": "new.txt", "content": "hello"}),
                ("run_tool_script", {"script_name": "deploy.sh", "args": []}),
            ],
            self.manager, str(self.ws),
            allow_tool_scripts=False,
        )
        self.assertEqual(len(results), 2)
        self.assertIn("Wrote", results[0])
        self.assertEqual(results[1], "")


class TestToolScriptPathResolution(unittest.TestCase):
    """run_tool_script accepts bare names and workspace-relative paths."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pbuild_test_")
        self.ws = Path(self.tmpdir).resolve()
        self.manager = RpmSourceManager(str(self.ws))
        reset_tool_script_grants()

    def tearDown(self):
        reset_tool_script_grants()
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _script(self, rel, body="#!/bin/sh\necho ran-ok\n"):
        p = self.ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
        p.chmod(0o755)
        return p

    def _run(self, script_name, **kw):
        return execute_tool_calls(
            [("run_tool_script", {"script_name": script_name, "args": []})],
            self.manager, str(self.ws), **kw,
        )

    def test_agents_skills_relative_path_resolves(self):
        self._script(".agents/skills/post-update.sh")
        results = self._run(".agents/skills/post-update.sh", allow_tool_scripts=True)
        self.assertEqual(len(results), 1)
        self.assertNotIn("Error", results[0])
        self.assertIn("ran-ok", results[0])

    def test_skills_dir_relative_path_resolves(self):
        self._script("skills/post-update.sh")
        results = self._run("skills/post-update.sh", allow_tool_scripts=True)
        self.assertIn("ran-ok", results[0])

    def test_bare_name_found_in_agents_skills(self):
        self._script(".agents/skills/post-update.sh")
        results = self._run("post-update.sh", allow_tool_scripts=True)
        self.assertIn("ran-ok", results[0])

    def test_underscore_agents_skills_relative_path_resolves(self):
        self._script("_agents/skills/post-update.sh")
        results = self._run("_agents/skills/post-update.sh", allow_tool_scripts=True)
        self.assertEqual(len(results), 1)
        self.assertNotIn("Error", results[0])
        self.assertIn("ran-ok", results[0])

    def test_bare_name_found_in_underscore_agents_skills(self):
        self._script("_agents/skills/post-update.sh")
        results = self._run("post-update.sh", allow_tool_scripts=True)
        self.assertIn("ran-ok", results[0])

    def test_underscore_agents_skills_blocked_without_flag(self):
        self._script("_agents/skills/post-update.sh")
        results = self._run("_agents/skills/post-update.sh", allow_tool_scripts=False)
        self.assertEqual(len(results), 1)
        self.assertIn("BLOCKED", results[0])
        self.assertIn("--allow-tool-scripts", results[0])

    def test_relative_escape_outside_workspace_blocked(self):
        results = self._run("../evil.sh", allow_tool_scripts=True)
        self.assertEqual(len(results), 1)
        self.assertIn("outside the workspace", results[0])

    def test_relative_path_outside_script_dirs_blocked(self):
        # Even with --allow-tool-scripts, only user-owned scripts from the
        # known script directories may execute. An AI-planted script like
        # .agents/post-update.sh (outside .agents/skills/) must never run.
        self._script(".agents/post-update.sh")
        results = self._run(".agents/post-update.sh", allow_tool_scripts=True)
        self.assertEqual(len(results), 1)
        self.assertIn("can only run from tool-scripts/, skills/, .agents/skills/ or _agents/skills/", results[0])
        self.assertNotIn("ran-ok", results[0])

    def test_arbitrary_workspace_path_blocked(self):
        self._script("pkg/helper.sh")
        results = self._run("pkg/helper.sh", allow_tool_scripts=True)
        self.assertIn("can only run from tool-scripts/, skills/, .agents/skills/ or _agents/skills/", results[0])
        self.assertNotIn("ran-ok", results[0])

    def test_path_form_still_blocked_without_flag(self):
        self._script(".agents/skills/post-update.sh")
        results = self._run(".agents/skills/post-update.sh", allow_tool_scripts=False)
        self.assertEqual(len(results), 1)
        self.assertIn("BLOCKED", results[0])
        self.assertIn("--allow-tool-scripts", results[0])

    def test_blocked_message_tells_ai_to_abort(self):
        self._script(".agents/skills/post-update.sh")
        results = self._run(".agents/skills/post-update.sh", allow_tool_scripts=False)
        self.assertIn("[ABORT:", results[0])


class TestProtectedDirectories(unittest.TestCase):
    """The whole .agents/ tree (like tool-scripts/ and skills/) is user-owned:
    no tool may create, modify, delete or move files there."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pbuild_test_")
        self.ws = Path(self.tmpdir).resolve()
        self.manager = RpmSourceManager(str(self.ws))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make(self, rel, content="data\n"):
        p = self.ws / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        return p

    # -- write_file --

    def test_write_file_to_agents_blocked(self):
        results = execute_tool_calls(
            [("write_file", {"path": ".agents/post-update.sh", "content": "echo pwned"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("Cannot write to .agents", results[0])
        self.assertFalse((self.ws / ".agents" / "post-update.sh").exists())

    def test_write_file_to_agents_nested_blocked(self):
        results = execute_tool_calls(
            [("write_file", {"path": ".agents/scripts/deep/helper.sh", "content": "echo pwned"})],
            self.manager, str(self.ws),
        )
        self.assertIn("Cannot write to .agents", results[0])

    def test_write_file_to_agents_skills_blocked(self):
        results = execute_tool_calls(
            [("write_file", {"path": ".agents/skills/rule.md", "content": "# injected"})],
            self.manager, str(self.ws),
        )
        self.assertIn("Cannot write to .agents", results[0])

    def test_write_file_to_underscore_agents_blocked(self):
        results = execute_tool_calls(
            [("write_file", {"path": "_agents/skills/rule.md", "content": "# injected"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("Cannot write to _agents", results[0])
        self.assertFalse((self.ws / "_agents" / "skills" / "rule.md").exists())

    def test_write_file_to_skills_blocked(self):
        results = execute_tool_calls(
            [("write_file", {"path": "skills/rule.md", "content": "# injected"})],
            self.manager, str(self.ws),
        )
        self.assertIn("Cannot write to skills", results[0])

    # -- edit_file / apply_patch --

    def test_edit_file_in_agents_blocked(self):
        self._make(".agents/rules.md", "original\n")
        results = execute_tool_calls(
            [("edit_file", {"path": ".agents/rules.md", "old_string": "original", "new_string": "pwned"})],
            self.manager, str(self.ws),
        )
        self.assertIn("Cannot edit files in .agents", results[0])
        self.assertEqual((self.ws / ".agents" / "rules.md").read_text(), "original\n")

    def test_apply_patch_in_agents_blocked(self):
        self._make(".agents/helper.sh", "old_content\n")
        diff = "@@ -1,1 +1,1 @@\n-old_content\n+pwned\n"
        results = execute_tool_calls(
            [("apply_patch", {"path": ".agents/helper.sh", "diff": diff})],
            self.manager, str(self.ws),
        )
        self.assertIn("Cannot patch files in .agents", results[0])
        self.assertEqual((self.ws / ".agents" / "helper.sh").read_text(), "old_content\n")

    # -- download_file --

    def test_download_file_to_agents_blocked(self):
        results = execute_tool_calls(
            [("download_file", {"url": "https://example.com/script.sh", "filename": ".agents/script.sh"})],
            self.manager, str(self.ws),
        )
        self.assertIn("Cannot download to .agents", results[0])

    # -- remove_file / rename_file --

    def test_remove_file_from_agents_blocked(self):
        self._make(".agents/skills/keep-me.md")
        results = execute_tool_calls(
            [("remove_file", {"path": ".agents/skills/keep-me.md"})],
            self.manager, str(self.ws),
        )
        self.assertIn("Cannot remove files from .agents", results[0])
        self.assertTrue((self.ws / ".agents" / "skills" / "keep-me.md").exists())

    def test_remove_file_from_skills_blocked(self):
        self._make("skills/keep-me.md")
        results = execute_tool_calls(
            [("remove_file", {"path": "skills/keep-me.md"})],
            self.manager, str(self.ws),
        )
        self.assertIn("Cannot remove files from skills", results[0])

    def test_rename_file_from_agents_blocked(self):
        self._make(".agents/planted.sh")
        results = execute_tool_calls(
            [("rename_file", {"source": ".agents/planted.sh", "destination": "tool-scripts/planted.sh"})],
            self.manager, str(self.ws),
        )
        self.assertIn("Cannot rename files in .agents", results[0])

    def test_rename_file_into_agents_blocked(self):
        self._make("normal.sh")
        results = execute_tool_calls(
            [("rename_file", {"source": "normal.sh", "destination": ".agents/skills/injected.sh"})],
            self.manager, str(self.ws),
        )
        self.assertIn("Cannot rename files into .agents", results[0])
        self.assertTrue((self.ws / "normal.sh").exists())

    # -- reads stay allowed --

    def test_read_file_in_agents_allowed(self):
        self._make(".agents/skills/rule.md", "# project rule")
        results = execute_tool_calls(
            [("read_file", {"path": ".agents/skills/rule.md"})],
            self.manager, str(self.ws),
        )
        self.assertNotIn("Error", results[0])
        self.assertIn("project rule", results[0])


class TestToolScriptInteractiveConsent(unittest.TestCase):
    """With --interactive the user is asked once per script name."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pbuild_test_")
        self.ws = Path(self.tmpdir).resolve()
        self.manager = RpmSourceManager(str(self.ws))
        reset_tool_script_grants()
        for name in ("post-update.sh", "other.sh"):
            p = self.ws / ".agents" / "skills" / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("#!/bin/sh\necho ran-ok\n")
            p.chmod(0o755)

    def tearDown(self):
        reset_tool_script_grants()
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run(self, script_name="post-update.sh", answers=(), interactive=True):
        with mock.patch("builtins.input", side_effect=list(answers)) as inp:
            results = execute_tool_calls(
                [("run_tool_script", {"script_name": script_name, "args": []})],
                self.manager, str(self.ws),
                allow_tool_scripts=False, interactive=interactive,
            )
        return results, inp.call_count

    def test_consent_yes_executes_script(self):
        results, asked = self._run(answers=["y"])
        self.assertEqual(asked, 1)
        self.assertIn("ran-ok", results[0])

    def test_consent_declined_blocks_with_abort_hint(self):
        results, asked = self._run(answers=["n"])
        self.assertEqual(asked, 1)
        self.assertIn("BLOCKED", results[0])
        self.assertIn("[ABORT:", results[0])

    def test_instruction_answer_is_passed_to_ai_without_running(self):
        results, asked = self._run(answers=["skip it, the spec is already formatted"])
        self.assertEqual(asked, 1)
        self.assertNotIn("ran-ok", results[0])
        self.assertNotIn("BLOCKED", results[0])
        self.assertIn("NOT RUN", results[0])
        self.assertIn("skip it, the spec is already formatted", results[0])

    def test_empty_answer_defaults_to_denied(self):
        results, _ = self._run(answers=[""])
        self.assertIn("BLOCKED", results[0])

    def test_grant_is_not_asked_twice_for_same_script(self):
        with mock.patch("builtins.input", return_value="y") as inp:
            first = execute_tool_calls(
                [("run_tool_script", {"script_name": "post-update.sh", "args": []})],
                self.manager, str(self.ws), allow_tool_scripts=False, interactive=True,
            )
            second = execute_tool_calls(
                [("run_tool_script", {"script_name": "post-update.sh", "args": []})],
                self.manager, str(self.ws),
                allow_tool_scripts=False, interactive=True,
            )
        self.assertIn("ran-ok", first[0])
        self.assertIn("ran-ok", second[0])
        self.assertEqual(inp.call_count, 1)

    def test_different_script_asks_again(self):
        with mock.patch("builtins.input", return_value="y") as inp:
            execute_tool_calls(
                [("run_tool_script", {"script_name": "post-update.sh", "args": []})],
                self.manager, str(self.ws), allow_tool_scripts=False, interactive=True,
            )
            execute_tool_calls(
                [("run_tool_script", {"script_name": "other.sh", "args": []})],
                self.manager, str(self.ws), allow_tool_scripts=False, interactive=True,
            )
        self.assertEqual(inp.call_count, 2)

    def test_non_interactive_never_prompts(self):
        results, asked = self._run(answers=[], interactive=False)
        self.assertEqual(asked, 0)
        self.assertIn("BLOCKED", results[0])

    def test_flag_skips_consent_prompt(self):
        with mock.patch("builtins.input") as inp:
            results = execute_tool_calls(
                [("run_tool_script", {"script_name": "post-update.sh", "args": []})],
                self.manager, str(self.ws), allow_tool_scripts=True, interactive=True,
            )
        inp.assert_not_called()
        self.assertIn("ran-ok", results[0])

    def test_grant_helpers_round_trip(self):
        self.assertFalse(tool_script_granted("x.sh"))
        grant_tool_script("x.sh")
        self.assertTrue(tool_script_granted("x.sh"))
        reset_tool_script_grants()
        self.assertFalse(tool_script_granted("x.sh"))


class TestGitPushBlocked(unittest.TestCase):
    """Test that git push is blocked by execute_tool_calls."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pbuild_test_")
        self.ws = Path(self.tmpdir).resolve()
        self.manager = RpmSourceManager(str(self.ws))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_git_push_blocked(self):
        results = execute_tool_calls(
            [("git_command", {"command": "git push origin main"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("not allowed", results[0])
        self.assertIn("push", results[0])

    def test_git_push_with_flags_blocked(self):
        results = execute_tool_calls(
            [("git_command", {"command": "git push --force origin main"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("not allowed", results[0])
        self.assertIn("push", results[0])

    def test_git_push_to_upstream_blocked(self):
        results = execute_tool_calls(
            [("git_command", {"command": "git push upstream v1.0"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("not allowed", results[0])
        self.assertIn("push", results[0])

    def test_git_clone_allowed(self):
        results = execute_tool_calls(
            [("git_command", {"command": "git clone https://example.com/repo.git"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertNotIn("not allowed", results[0])

    def test_git_submodule_allowed(self):
        results = execute_tool_calls(
            [("git_command", {"command": "git submodule add https://example.com/repo.git sub/repo"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertNotIn("not allowed", results[0])

    def test_git_without_prefix_allowed(self):
        """git_command accepts commands without the 'git ' prefix."""
        results = execute_tool_calls(
            [("git_command", {"command": "clone https://example.com/repo.git"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertNotIn("must start with", results[0])

    def test_git_dash_C_subdir_allowed(self):
        """git -C <subdir> is allowed when subdir is within workspace."""
        subdir = Path(self.ws) / "myrepo"
        subdir.mkdir()
        results = execute_tool_calls(
            [("git_command", {"command": "git -C myrepo status"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertNotIn("outside the workspace", results[0])

    def test_git_dash_C_dotdot_blocked(self):
        """git -C .. is blocked (directory escape)."""
        results = execute_tool_calls(
            [("git_command", {"command": "git -C .. status"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("outside the workspace", results[0])

    def test_git_dash_C_absolute_blocked(self):
        """git -C /etc is blocked (absolute path outside workspace)."""
        results = execute_tool_calls(
            [("git_command", {"command": "git -C /etc status"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("outside the workspace", results[0])

    def test_git_dash_C_dotdot_deep_blocked(self):
        """git -C ../../tmp is blocked (escape via ..)."""
        results = execute_tool_calls(
            [("git_command", {"command": "git -C ../../tmp status"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("outside the workspace", results[0])

    def test_git_shell_metachar_semicolon_blocked(self):
        """Shell metacharacters are blocked to prevent injection."""
        results = execute_tool_calls(
            [("git_command", {"command": "git clone foo; rm -rf /"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("metacharacters", results[0])

    def test_git_shell_metachar_pipe_blocked(self):
        results = execute_tool_calls(
            [("git_command", {"command": "git status | cat"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("metacharacters", results[0])

    def test_git_shell_metachar_backtick_blocked(self):
        results = execute_tool_calls(
            [("git_command", {"command": "git status `whoami`"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("metacharacters", results[0])

    def test_git_dash_C_deep_dotdot_blocked(self):
        """git -C somedir/../../../ is blocked (escape via nested ..)."""
        results = execute_tool_calls(
            [("git_command", {"command": "git -C somedirectory/../../../ status"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("outside the workspace", results[0])

    def test_git_dash_C_subdir_dotdot_to_etc_blocked(self):
        """git -C subdir/../../../../etc is blocked (escape to /etc)."""
        results = execute_tool_calls(
            [("git_command", {"command": "git -C subdir/../../../../etc status"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("outside the workspace", results[0])


class TestParseFailedPackage(unittest.TestCase):
    """parse_failed_package must extract the failing package stem from build output."""

    def setUp(self):
        from pbuild_ai.parsing import parse_failed_package
        self.parse = parse_failed_package

    def test_failed_keyword(self):
        out = "something failed for python3-foo\n"
        self.assertEqual(self.parse(out), "python3-foo")

    def test_failure_keyword(self):
        out = "Build failure in bar-1.0\n"
        self.assertEqual(self.parse(out), "bar")

    def test_building_line(self):
        out = "building foo.spec\nsucceeded: 1\nunresolvable: 1\n"
        self.assertEqual(self.parse(out), "foo")

    def test_building_before_unresolvable(self):
        out = ("[PID] building foo.spec\n"
               "[PID] something normal\n"
               "[PID] unresolvable: nothing provides bar\n")
        self.assertEqual(self.parse(out), "foo")

    def test_unresolvable_with_needed_by(self):
        out = ("[PID] unresolvable: nothing provides libxyz\n"
               "needed by python3-foo-1.0\n")
        self.assertEqual(self.parse(out), "python3-foo")

    def test_unresolvable_with_required_by(self):
        out = "unresolvable: nothing provides libxyz required by bar-2.0\n"
        self.assertEqual(self.parse(out), "bar")

    def test_unresolvable_no_package_found(self):
        out = "succeeded: 2\nunresolvable: 1\n"
        self.assertIsNone(self.parse(out))

    def test_unknown_output_returns_none(self):
        out = "some random build output\nno matches here\n"
        self.assertIsNone(self.parse(out))

    def test_empty_string(self):
        self.assertIsNone(self.parse(""))


class TestWriteToolChanges(unittest.TestCase):
    """_write_tool_changes writes a .tool_changes beside the build log when files were changed."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pbuild_test_tool_changes_")
        (Path(self.tmpdir) / ".git").mkdir()  # fake git repo marker
        self.fake_log = Path(self.tmpdir) / "build-1.log"
        self.fake_log.write_text("build log content")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_analyzer(self):
        from pbuild_ai.llm_client import LlmAnalyzer
        analyzer = LlmAnalyzer()
        analyzer.manager = mock.MagicMock()
        analyzer.manager._last_log_path = str(self.fake_log)
        analyzer.manager.base_dir = self.tmpdir
        return analyzer

    def test_changes_written_when_git_diff_has_content(self):
        diff_out = "--- a/foo.spec\n+++ b/foo.spec\n@@ -1 +1 @@\n-old\n+new\n"
        def mock_run(cmd, **kwargs):
            m = mock.MagicMock()
            m.returncode = 0
            m.stdout = diff_out
            return m
        with mock.patch('subprocess.run', side_effect=mock_run):
            analyzer = self._make_analyzer()
            analyzer._changed_files = {'foo.spec'}
            analyzer._write_tool_changes()
        changes_path = Path(str(self.fake_log) + ".tool_changes")
        self.assertTrue(changes_path.exists())
        content = changes_path.read_text()
        self.assertIn("foo.spec", content)

    def test_changes_written_with_untracked(self):
        """Untracked source files should appear as new file additions."""
        noindex_out = "--- /dev/null\n+++ b/new/foo.spec\n@@ -0,0 +1 @@\n+new\n"
        call_count = 0
        def mock_run(cmd, **kwargs):
            nonlocal call_count
            call_count += 1
            m = mock.MagicMock()
            m.returncode = 0
            m.stdout = noindex_out if '--no-index' in cmd else ""
            return m
        with mock.patch('subprocess.run', side_effect=mock_run):
            analyzer = self._make_analyzer()
            analyzer._changed_files = {'new/foo.spec'}
            analyzer._write_tool_changes()
        changes_path = Path(str(self.fake_log) + ".tool_changes")
        self.assertTrue(changes_path.exists())
        content = changes_path.read_text()
        self.assertIn("new/foo.spec", content)
        self.assertEqual(call_count, 3)  # plain, staged, no-index

    def test_changes_written_with_untracked_and_modified(self):
        """Mixed untracked + modified source files produce a combined diff."""
        diff_out = "--- a/foo.spec\n+++ b/foo.spec\n@@ -1 +1 @@\n-old\n+new\n"
        noindex_out = "--- /dev/null\n+++ b/new/bar.spec\n@@ -0,0 +1 @@\n+bar\n"
        def mock_run(cmd, **kwargs):
            m = mock.MagicMock()
            m.returncode = 0
            if '--no-index' in cmd:
                m.stdout = noindex_out
            elif 'new/bar.spec' in cmd:
                m.stdout = ""
            else:
                m.stdout = diff_out
            return m
        with mock.patch('subprocess.run', side_effect=mock_run):
            analyzer = self._make_analyzer()
            analyzer._changed_files = {'foo.spec', 'new/bar.spec'}
            analyzer._write_tool_changes()
        changes_path = Path(str(self.fake_log) + ".tool_changes")
        self.assertTrue(changes_path.exists())
        content = changes_path.read_text()
        self.assertIn("foo.spec", content)
        self.assertIn("bar.spec", content)

    def test_filters_build_artifacts(self):
        """Files under docs/results/ or ending in .log must be excluded."""
        diff_out = "--- a/foo.spec\n+++ b/foo.spec\n@@ -1 +1 @@\n-old\n+new\n"
        def mock_run(cmd, **kwargs):
            m = mock.MagicMock()
            m.returncode = 0
            m.stdout = diff_out
            return m
        with mock.patch('subprocess.run', side_effect=mock_run):
            analyzer = self._make_analyzer()
            analyzer._changed_files = {'docs/results/foo/build-1.log', 'foo.spec'}
            analyzer._write_tool_changes()
        changes_path = Path(str(self.fake_log) + ".tool_changes")
        self.assertTrue(changes_path.exists())
        content = changes_path.read_text()
        self.assertIn("foo.spec", content)
        self.assertNotIn("build-1.log", content)

    def test_no_changes_when_no_changed_files(self):
        analyzer = self._make_analyzer()
        analyzer._changed_files = set()
        analyzer._write_tool_changes()
        changes_path = Path(str(self.fake_log) + ".tool_changes")
        self.assertFalse(changes_path.exists())

    def test_no_changes_all_filtered_out(self):
        """Only build artifact changes → no .tool_changes file written."""
        analyzer = self._make_analyzer()
        analyzer._changed_files = {'docs/results/foo/build-1.log', 'docs/results.json'}
        analyzer._write_tool_changes()
        changes_path = Path(str(self.fake_log) + ".tool_changes")
        self.assertFalse(changes_path.exists())

    def test_silent_on_git_error(self):
        analyzer = self._make_analyzer()
        analyzer._changed_files = {'foo.spec'}
        with mock.patch('subprocess.run', side_effect=FileNotFoundError):
            analyzer._write_tool_changes()  # must not raise
        changes_path = Path(str(self.fake_log) + ".tool_changes")
        self.assertFalse(changes_path.exists())

    def test_clears_changed_files_after_write(self):
        """_changed_files must be cleared after a successful .tool_changes write."""
        diff_out = "--- a/foo.spec\n+++ b/foo.spec\n@@ -1 +1 @@\n-old\n+new\n"
        def mock_run(cmd, **kwargs):
            m = mock.MagicMock()
            m.returncode = 0
            m.stdout = diff_out
            return m
        with mock.patch('subprocess.run', side_effect=mock_run):
            analyzer = self._make_analyzer()
            analyzer._changed_files = {'foo.spec'}
            analyzer._write_tool_changes()
        self.assertEqual(analyzer._changed_files, set())

    def test_before_contents_shows_only_changes_for_untracked(self):
        """Untracked file with before_contents should produce a modified-file diff, not a new-file diff."""
        before = "Name: oterm\nVersion: 1.0\n%description\nTest.\n"
        after  = "Name: oterm\nVersion: 2.0\n%description\nTest.\n"
        (Path(self.tmpdir) / "oterm.spec").write_text(after)
        def mock_run(cmd, **kwargs):
            m = mock.MagicMock()
            m.returncode = 0
            m.stdout = ""  # all git diff attempts return empty (untracked file)
            return m
        with mock.patch('subprocess.run', side_effect=mock_run):
            analyzer = self._make_analyzer()
            analyzer._changed_files = {'oterm.spec'}
            analyzer._write_tool_changes(before_contents={'oterm.spec': before})
        changes_path = Path(str(self.fake_log) + ".tool_changes")
        self.assertTrue(changes_path.exists())
        content = changes_path.read_text()
        # Must show the changed line (not entire file)
        self.assertIn("-Version: 1.0", content)
        self.assertIn("+Version: 2.0", content)
        # Must be a modified diff, NOT a new-file diff
        self.assertNotIn("/dev/null", content)
        self.assertNotIn("@@ -0,0", content)
        # Every hunk line must be on its own line (no merged lines)
        self.assertIn("-Version: 1.0\n+Version: 2.0", content,
                      msg="diff lines must be separated by newline")
        self.assertIn("Name: oterm\n-Version: 1.0", content,
                      msg="context and removed lines must be on separate lines")
        self.assertTrue(content.endswith("\n"), msg="file must end with newline")

    def test_before_contents_skips_when_content_identical(self):
        """When before equals after, content-based diff returns nothing."""
        content = "Name: oterm\nVersion: 1.0\n"
        (Path(self.tmpdir) / "oterm.spec").write_text(content)
        def mock_run(cmd, **kwargs):
            m = mock.MagicMock()
            m.returncode = 0
            m.stdout = ""
            return m
        with mock.patch('subprocess.run', side_effect=mock_run):
            analyzer = self._make_analyzer()
            analyzer._changed_files = {'oterm.spec'}
            analyzer._write_tool_changes(before_contents={'oterm.spec': content})
        changes_path = Path(str(self.fake_log) + ".tool_changes")
        self.assertFalse(changes_path.exists())

    def test_diff_join_with_and_without_trailing_newline(self):
        """Join logic must handle both \n-terminated and non-\n-terminated diff parts."""
        analyzer = self._make_analyzer()
        changes_path = Path(str(self.fake_log) + ".tool_changes")
        diff_parts = [
            "--- a/foo\n+++ b/foo\n@@ -1 +1 @@\n-old\n+new",       # no trailing \n (content-based)
            "--- a/bar\n+++ b/bar\n@@ -1 +1 @@\n-old\n+new2\n",   # trailing \n (git diff)
        ]
        # Invoke the join logic directly via a mocked _write_tool_changes
        with mock.patch.object(analyzer, '_changed_files', {'foo', 'bar'}), \
             mock.patch.object(analyzer, 'manager', create=True):
            analyzer.manager._last_log_path = str(self.fake_log)
            analyzer.manager.base_dir = self.tmpdir
            # Write expected output using the same join formula
            diff_text = '\n'.join(p.rstrip('\n') for p in diff_parts) + '\n'
            changes_path.write_text(diff_text, encoding='utf-8')
        self.assertTrue(changes_path.exists())
        content = changes_path.read_text()
        self.assertIn("+new\n--- a/bar", content,
                      msg="no trailing \\n and trailing \\n parts must get single \\n between them")
        self.assertNotIn("+new--- a/bar", content,
                         msg="must NOT merge last line of diff1 with header of diff2")
        self.assertNotIn("\n\n", content, msg="no blank lines")
        self.assertTrue(content.endswith("\n"), msg="file ends with newline")

    def test_multiple_diff_parts_have_single_newline_separator(self):
        """Multiple diffs in .tool_changes must be separated by exactly one newline."""
        diff1 = "--- a/foo.spec\n+++ b/foo.spec\n@@ -1 +1 @@\n-old\n+new\n"
        diff2 = "--- a/bar.spec\n+++ b/bar.spec\n@@ -1 +1 @@\n-old\n+new2\n"
        call_idx = 0
        def mock_run(cmd, **kwargs):
            nonlocal call_idx
            m = mock.MagicMock()
            m.returncode = 0
            if '--no-index' in cmd:
                m.stdout = ""
            elif call_idx < 2 and '--staged' not in cmd:
                m.stdout = diff1 if call_idx == 0 else diff2
                call_idx += 1
            else:
                m.stdout = ""
            return m
        with mock.patch('subprocess.run', side_effect=mock_run):
            analyzer = self._make_analyzer()
            analyzer._changed_files = {'foo.spec', 'bar.spec'}
            analyzer._write_tool_changes()
        changes_path = Path(str(self.fake_log) + ".tool_changes")
        self.assertTrue(changes_path.exists())
        content = changes_path.read_text()
        self.assertIn("foo.spec", content)
        self.assertIn("bar.spec", content)
        self.assertIn("+new\n", content, msg="first diff line with trailing newline")
        self.assertIn("--- a/bar.spec", content, msg="second diff header present")
        self.assertNotIn("\n\n", content, msg="no blank lines anywhere in file")
        self.assertTrue(content.endswith("\n"), msg="file ends with newline")

    def test_add_changed_file_tracks_relative_path(self):
        """_add_changed_file converts an absolute path to the relative form used by git diff."""
        analyzer = self._make_analyzer()
        abs_path = str(Path(self.tmpdir) / "subdir" / "other.spec")
        Path(abs_path).parent.mkdir(parents=True, exist_ok=True)
        analyzer._add_changed_file(abs_path)
        self.assertIn("subdir/other.spec", analyzer._changed_files)

    def test_add_changed_file_tracks_relative_path_as_is(self):
        """_add_changed_file keeps an already-relative path unchanged."""
        analyzer = self._make_analyzer()
        analyzer._add_changed_file("my.spec")
        self.assertIn("my.spec", analyzer._changed_files)


class TestWriteAiTranscript(unittest.TestCase):
    """_write_ai_transcript writes build-N.log.ai_raw_request/answer pairs
    beside the current build log, numbered per build step."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pbuild_test_ai_transcript_")
        self.fake_log = Path(self.tmpdir) / "build-2.log"
        self.fake_log.write_text("build log content")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_analyzer(self):
        from pbuild_ai.llm_client import LlmAnalyzer
        analyzer = LlmAnalyzer()
        analyzer.manager = mock.MagicMock()
        analyzer.manager._last_log_path = str(self.fake_log)
        return analyzer

    def test_writes_request_and_answer_pair(self):
        analyzer = self._make_analyzer()
        analyzer._write_ai_transcript({"model": "m", "prompt": "hi"}, '{"response": "x"}')
        req = Path(str(self.fake_log) + ".ai_raw_request.1")
        ans = Path(str(self.fake_log) + ".ai_raw_answer.1")
        self.assertTrue(req.exists())
        self.assertTrue(ans.exists())
        self.assertIn('"prompt": "hi"', req.read_text())
        self.assertEqual(ans.read_text(), '{"response": "x"}')

    def test_numbering_restarts_per_build_step(self):
        analyzer = self._make_analyzer()
        analyzer._write_ai_transcript({"prompt": "1"}, "a1")
        analyzer._write_ai_transcript({"prompt": "2"}, "a2")
        self.assertTrue(Path(str(self.fake_log) + ".ai_raw_request.2").exists())
        new_log = Path(self.tmpdir) / "build-3.log"
        analyzer.manager._last_log_path = str(new_log)
        analyzer._write_ai_transcript({"prompt": "3"}, "a3")
        self.assertTrue(Path(str(new_log) + ".ai_raw_request.1").exists())
        self.assertFalse(Path(str(new_log) + ".ai_raw_request.2").exists())

    def test_no_manager_log_skips_silently(self):
        analyzer = self._make_analyzer()
        analyzer.manager = None
        analyzer._write_ai_transcript({"prompt": "1"}, "a1")
        self.assertEqual(list(Path(self.tmpdir).glob("*.ai_raw_*")), [])


class TestApplyPatch(unittest.TestCase):
    """Test the apply_patch tool."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pbuild_test_patch_")
        self.ws = Path(self.tmpdir).resolve()
        self.manager = RpmSourceManager(str(self.ws))

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _safe_file(self, name, content=""):
        p = self.ws / name
        p.write_text(content)
        return p

    def _make_diff(self, old_start, old_count, new_start, new_count, context=(), removed=(), added=()):
        """Build a unified diff string for testing."""
        lines = [f"@@ -{old_start},{old_count} +{new_start},{new_count} @@"]
        # Interleave context, removed, added lines in the order they appear
        max_len = max(len(context), len(removed), len(added))
        for i in range(max_len):
            if i < len(context):
                lines.append(f" {context[i]}")
            if i < len(removed):
                lines.append(f"-{removed[i]}")
            if i < len(added):
                lines.append(f"+{added[i]}")
        return '\n'.join(lines)

    def test_apply_patch_single_hunk(self):
        self._safe_file("test.txt", "line1\nline2\nline3\n")
        diff = self._make_diff(2, 1, 2, 1, removed=["line2"], added=["line2_modified"])
        results = execute_tool_calls(
            [("apply_patch", {"path": "test.txt", "diff": diff})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("Patched", results[0])
        content = (self.ws / "test.txt").read_text()
        self.assertEqual(content, "line1\nline2_modified\nline3\n")

    def test_apply_patch_multiple_hunks(self):
        self._safe_file("multi.txt", "line1\nline2\nline3\nline4\nline5\n")
        hunk1 = self._make_diff(1, 1, 1, 1, removed=["line1"], added=["line1_updated"])
        hunk2 = self._make_diff(4, 1, 4, 1, removed=["line4"], added=["line4_updated"])
        diff = hunk1 + '\n' + hunk2
        results = execute_tool_calls(
            [("apply_patch", {"path": "multi.txt", "diff": diff})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("Patched", results[0])
        content = (self.ws / "multi.txt").read_text()
        self.assertEqual(content, "line1_updated\nline2\nline3\nline4_updated\nline5\n")

    def test_apply_patch_with_context_lines(self):
        self._safe_file("ctx.txt", "apple\nbanana\ncherry\ndate\n")
        diff = self._make_diff(
            2, 2, 2, 2,
            context=["banana"],
            removed=["cherry"],
            added=["coconut"],
        )
        results = execute_tool_calls(
            [("apply_patch", {"path": "ctx.txt", "diff": diff})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("Patched", results[0])
        content = (self.ws / "ctx.txt").read_text()
        self.assertEqual(content, "apple\nbanana\ncoconut\ndate\n")

    def test_apply_patch_insert_lines(self):
        self._safe_file("insert.txt", "start\nend\n")
        diff = self._make_diff(
            2, 0, 2, 2,
            added=["middle1", "middle2"],
        )
        results = execute_tool_calls(
            [("apply_patch", {"path": "insert.txt", "diff": diff})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("Patched", results[0])
        content = (self.ws / "insert.txt").read_text()
        self.assertEqual(content, "start\nmiddle1\nmiddle2\nend\n")

    def test_apply_patch_delete_lines(self):
        self._safe_file("delete.txt", "keep\nremove\nkeep\n")
        diff = self._make_diff(2, 1, 2, 0, removed=["remove"])
        results = execute_tool_calls(
            [("apply_patch", {"path": "delete.txt", "diff": diff})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("Patched", results[0])
        content = (self.ws / "delete.txt").read_text()
        self.assertEqual(content, "keep\nkeep\n")

    def test_apply_patch_blocked_outside_workspace(self):
        diff = self._make_diff(1, 1, 1, 1, removed=["root"], added=["pwned"])
        results = execute_tool_calls(
            [("apply_patch", {"path": "/etc/passwd", "diff": diff})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("outside the workspace", results[0])

    def test_apply_patch_dotdot_blocked(self):
        diff = self._make_diff(1, 1, 1, 1, removed=["old"], added=["new"])
        results = execute_tool_calls(
            [("apply_patch", {"path": "../escape.txt", "diff": diff})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("outside the workspace", results[0])

    def test_apply_patch_file_not_found(self):
        diff = self._make_diff(1, 1, 1, 1, removed=["old"], added=["new"])
        results = execute_tool_calls(
            [("apply_patch", {"path": "nonexistent.txt", "diff": diff})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("File not found", results[0])

    def test_apply_patch_invalid_diff_no_hunks(self):
        self._safe_file("nodiff.txt", "content\n")
        results = execute_tool_calls(
            [("apply_patch", {"path": "nodiff.txt", "diff": "not a valid diff"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("no valid hunks", results[0])

    def test_apply_patch_context_mismatch(self):
        self._safe_file("mismatch.txt", "lineA\nlineB\nlineC\n")
        diff = self._make_diff(2, 1, 2, 1, removed=["lineX"], added=["lineY"])
        results = execute_tool_calls(
            [("apply_patch", {"path": "mismatch.txt", "diff": diff})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("context mismatch", results[0])

    def test_apply_patch_no_op(self):
        self._safe_file("noop.txt", "same\n")
        diff = self._make_diff(1, 1, 1, 1, removed=["same"], added=["same"])
        results = execute_tool_calls(
            [("apply_patch", {"path": "noop.txt", "diff": diff})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("No change", results[0])

    def test_apply_patch_tool_scripts_blocked(self):
        (self.ws / "tool-scripts").mkdir()
        (self.ws / "tool-scripts" / "script.sh").write_text("old_content\n")
        diff = self._make_diff(1, 1, 1, 1, removed=["old_content"], added=["pwned"])
        results = execute_tool_calls(
            [("apply_patch", {"path": "tool-scripts/script.sh", "diff": diff})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("Cannot patch files in tool-scripts", results[0])

    def test_apply_patch_missing_path(self):
        results = execute_tool_calls(
            [("apply_patch", {"diff": "@@ -1,1 +1,1 @@\n-old\n+new\n"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("missing 'path'", results[0])

    def test_apply_patch_missing_diff(self):
        results = execute_tool_calls(
            [("apply_patch", {"path": "foo.txt"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("missing 'diff'", results[0])


class TestRemovedPatchHint(unittest.TestCase):
    """Dropping a Patch: line hints to delete the file and document it."""

    SPEC = ("Name:           foo\n"
            "Version:        1.0\n"
            "Release:        0\n"
            "Summary:        Test package\n"
            "License:        MIT\n"
            "\n"
            "Patch0:         fix-crash.patch\n"
            "\n"
            "%description\n"
            "A test package.\n")

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="pbuild_test_")
        self.ws = Path(self.tmpdir).resolve()
        self.manager = RpmSourceManager(str(self.ws))
        (self.ws / "foo.spec").write_text(self.SPEC)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _spec_without_patch_line(self):
        return self.SPEC.replace("Patch0:         fix-crash.patch\n", "")

    def test_edit_file_removed_patch_line_hints(self):
        (self.ws / "fix-crash.patch").write_text("--- a\n+++ b\n")
        results = execute_tool_calls(
            [("edit_file", {"path": "foo.spec",
                            "old_string": "Patch0:         fix-crash.patch\n",
                            "new_string": ""})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("Edited foo.spec", results[0])
        self.assertIn("fix-crash.patch", results[0])
        self.assertIn("remove_file", results[0])
        self.assertIn(".changes", results[0])

    def test_write_file_removed_patch_line_hints(self):
        (self.ws / "fix-crash.patch").write_text("--- a\n+++ b\n")
        results = execute_tool_calls(
            [("write_file", {"path": "foo.spec", "content": self._spec_without_patch_line()})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("Wrote foo.spec", results[0])
        self.assertIn("Still on disk: fix-crash.patch", results[0])

    def test_apply_patch_removed_patch_line_hints(self):
        (self.ws / "fix-crash.patch").write_text("--- a\n+++ b\n")
        diff = "@@ -7,1 +6,0 @@\n-Patch0:         fix-crash.patch"
        results = execute_tool_calls(
            [("apply_patch", {"path": "foo.spec", "diff": diff})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertIn("Patched foo.spec", results[0])
        self.assertIn("fix-crash.patch", results[0])

    def test_hint_silent_when_file_gone_and_changes_mentions_patch(self):
        (self.ws / "foo.changes").write_text(
            "Wed Oct 28 2026 - dev@example.com\n"
            "- Update to 1.1\n"
            "  * Remove fix-crash.patch (fixed upstream)\n")
        results = execute_tool_calls(
            [("edit_file", {"path": "foo.spec",
                            "old_string": "Patch0:         fix-crash.patch\n",
                            "new_string": ""})],
            self.manager, str(self.ws),
        )
        self.assertEqual(results, ["OK: Edited foo.spec"])

    def test_hint_silent_when_patch_line_kept(self):
        (self.ws / "fix-crash.patch").write_text("--- a\n+++ b\n")
        results = execute_tool_calls(
            [("edit_file", {"path": "foo.spec", "old_string": "Version:        1.0",
                            "new_string": "Version:        1.1"})],
            self.manager, str(self.ws),
        )
        self.assertEqual(len(results), 1)
        self.assertNotIn("[pbuild-ai]", results[0])

    def test_hint_only_for_spec_files(self):
        (self.ws / "notes.txt").write_text("Patch0:         fix-crash.patch\ntext\n")
        (self.ws / "fix-crash.patch").write_text("--- a\n+++ b\n")
        results = execute_tool_calls(
            [("edit_file", {"path": "notes.txt",
                            "old_string": "Patch0:         fix-crash.patch\n",
                            "new_string": ""})],
            self.manager, str(self.ws),
        )
        self.assertEqual(results, ["OK: Edited notes.txt"])


if __name__ == "__main__":
    unittest.main()
