"""Unit tests for the parallel scheduling of read-only tool calls.

execute_tool_calls() runs independent read-only calls that the model batched
into one round concurrently, while every state-changing call keeps running
alone and in order. The result list must always mirror the input order."""

import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from pbuild_ai import tools as tools_mod
from pbuild_ai.tools import execute_tool_calls, _plan_tool_chunks
from pbuild_ai.workspace import RpmSourceManager


class TestPlanToolChunks(unittest.TestCase):
    """The pure chunk planner: consecutive read-only runs become parallel."""

    def test_empty(self):
        self.assertEqual(_plan_tool_chunks([]), [])

    def test_single_read_stays_sequential(self):
        # A lone read is not worth a thread pool.
        self.assertEqual(_plan_tool_chunks(["read_file"]), [([0], False)])

    def test_two_reads_form_one_parallel_chunk(self):
        self.assertEqual(_plan_tool_chunks(["read_file", "grep"]),
                         [([0, 1], True)])

    def test_write_breaks_parallel_runs(self):
        names = ["read_file", "list_files", "edit_file", "grep", "grep", "grep"]
        self.assertEqual(_plan_tool_chunks(names),
                         [([0, 1], True), ([2], False), ([3, 4, 5], True)])

    def test_single_read_between_writes_keeps_sequential_continuity(self):
        # The sequential chunk must span the lone read so the engine keeps
        # its cross-call state (e.g. _spec_dir after a write_file).
        names = ["edit_file", "read_file", "write_file"]
        self.assertEqual(_plan_tool_chunks(names), [([0, 1, 2], False)])

    def test_read_then_write_then_read_run(self):
        names = ["read_file", "edit_file", "read_file", "grep"]
        self.assertEqual(_plan_tool_chunks(names),
                         [([0, 1], False), ([2, 3], True)])

    def test_all_chunks_cover_indices_in_order(self):
        names = ["read_file", "read_file", "write_file", "grep", "grep",
                 "web_fetch", "edit_file", "read_file"]
        chunks = _plan_tool_chunks(names)
        flat = [i for idxs, _ in chunks for i in idxs]
        self.assertEqual(flat, list(range(len(names))))


class TestParallelExecution(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="pbuild_par_")
        self.ws = self.tmp.name
        Path(self.ws, "a.txt").write_text("content-a")
        Path(self.ws, "b.txt").write_text("content-b")
        self.manager = RpmSourceManager(str(self.ws))

    def tearDown(self):
        self.tmp.cleanup()

    def test_parallel_reads_return_own_results_in_order(self):
        calls = [("read_file", {"path": "a.txt"}),
                 ("read_file", {"path": "b.txt"})]
        results = execute_tool_calls(calls, self.manager, self.ws)
        self.assertEqual(len(results), 2)
        self.assertIn("content-a", results[0])
        self.assertIn("content-b", results[1])

    def test_reads_really_run_concurrently(self):
        # The guard barrier only passes when both calls are in flight at the
        # same time; sequential execution raises BrokenBarrierError.
        barrier = threading.Barrier(2, timeout=5)
        real = tools_mod._execute_tool_calls_seq

        def guarded(tool_calls, *a, **k):
            barrier.wait()
            return real(tool_calls, *a, **k)

        calls = [("read_file", {"path": "a.txt"}),
                 ("read_file", {"path": "b.txt"})]
        with mock.patch.object(tools_mod, "_execute_tool_calls_seq", guarded):
            results = execute_tool_calls(calls, self.manager, self.ws)
        self.assertIn("content-a", results[0])
        self.assertIn("content-b", results[1])

    def test_parallel_error_is_isolated_and_stays_aligned(self):
        real = tools_mod._execute_tool_calls_seq

        def exploding(tool_calls, *a, **k):
            for name, inp in tool_calls:
                if name == "grep" and inp.get("pattern") == "boom":
                    raise RuntimeError("kaboom")
            return real(tool_calls, *a, **k)

        calls = [("read_file", {"path": "a.txt"}),
                 ("grep", {"pattern": "boom"}),
                 ("read_file", {"path": "b.txt"})]
        with mock.patch.object(tools_mod, "_execute_tool_calls_seq", exploding):
            results = execute_tool_calls(calls, self.manager, self.ws)
        self.assertEqual(len(results), 3)
        self.assertIn("content-a", results[0])
        self.assertTrue(results[1].startswith("Error executing grep"), results[1])
        self.assertIn("content-b", results[2])

    def test_mixed_round_keeps_order_and_semantics(self):
        calls = [("read_file", {"path": "a.txt"}),
                 ("read_file", {"path": "b.txt"}),
                 ("write_file", {"path": "c.txt", "content": "written"}),
                 ("grep", {"pattern": "written", "path": "."})]
        results = execute_tool_calls(calls, self.manager, self.ws)
        self.assertEqual(len(results), 4)
        self.assertIn("content-a", results[0])
        self.assertIn("content-b", results[1])
        self.assertTrue(results[2].startswith("OK: Wrote"), results[2])
        self.assertIn("c.txt", results[3])
        self.assertEqual(Path(self.ws, "c.txt").read_text(), "written")

    def test_write_tools_never_run_in_parallel(self):
        # Two writes must be scheduled as separate sequential chunks.
        chunks = _plan_tool_chunks(["write_file", "write_file"])
        self.assertTrue(all(not parallel for _, parallel in chunks), chunks)


if __name__ == "__main__":
    unittest.main()
