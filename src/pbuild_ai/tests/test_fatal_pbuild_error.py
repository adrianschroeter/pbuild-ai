"""Regression tests for fatal OBS API access failures (401/403).

When pbuild itself dies on the OBS API before the build phase starts — e.g.
"download of https://api.opensuse.org/source/home:foo:16/_meta failed:
401 Unauthorized" — pbuild-ai must report the offending line and abort
immediately instead of burning AI tokens on analysis or doomed retries.
pbuild fetches OBS metadata anonymously (oscrc credentials are not used
for --obs), so 401/403 means a private or non-existent project and is
deterministic. Other download failures (5xx, timeouts) stay on the
retryable environment-error path.
"""

import os
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))

API = "https://api.test.example"

_401_OUTPUT = (
    "STDOUT (last 100 lines):\n"
    "download of https://api.opensuse.org/source/home:adrianSuSE:16/_meta "
    "failed: 401 Unauthorized\n"
)


class TestFatalPbuildReason(unittest.TestCase):
    """_fatal_pbuild_reason must match 401/403 auth failures only."""

    def setUp(self):
        _yaml = types.ModuleType('yaml')
        _yaml.YAMLError = Exception
        sys.modules.setdefault('yaml', _yaml)
        if SRC_DIR not in sys.path:
            sys.path.insert(0, SRC_DIR)
        from pbuild_ai.pbuild_ai import _fatal_pbuild_reason
        self.fatal = _fatal_pbuild_reason

    def test_401_meta_download_matches(self):
        line = self.fatal(_401_OUTPUT)
        self.assertIn("failed: 401 Unauthorized", line)

    def test_403_forbidden_matches(self):
        out = ("download of https://api.opensuse.org/source/home:foo/_meta "
               "failed: 403 Forbidden\n")
        self.assertIn("403 Forbidden", self.fatal(out))

    def test_bare_code_matches(self):
        self.assertTrue(self.fatal("some request failed: 401\n"))

    def test_compile_error_does_not_match(self):
        out = ("gcc -O2 foo.c\nfoo.c:10:5: error: 'bar' undeclared\n"
               "make: *** [Makefile:401: all] Error 2\n")
        self.assertEqual(self.fatal(out), "")

    def test_transient_download_failure_does_not_match(self):
        out = ("download of https://mirror.example.com/dummy.rpm "
               "failed: 500 Internal Server Error\n")
        self.assertEqual(self.fatal(out), "")

    def test_empty_output(self):
        self.assertEqual(self.fatal(""), "")


class TestFixLoopAbortsOnFatal(unittest.TestCase):
    """--fix must abort with exit 1 without build-failure AI analysis and
    without a doomed --clean retry when the output shows a 401 and no
    build log exists."""

    def test_401_aborts_without_ai_analysis(self):
        script = textwrap.dedent(f"""\
        import sys, os, types, tempfile
        from pathlib import Path
        from unittest.mock import patch as _patch

        _yaml = types.ModuleType('yaml')
        _yaml.YAMLError = Exception
        sys.modules['yaml'] = _yaml

        tmpdir = tempfile.mkdtemp(prefix="pbuild_401_e2e_")
        (Path(tmpdir) / "testpkg.spec").write_text(
            "Name: testpkg\\nVersion: 1.0\\n\\n%description\\nTest.\\n"
        )

        sys.path.insert(0, {SRC_DIR!r})
        sys.argv = ["pbuild-ai", "--fix", "--max-fix-attempts", "3", tmpdir]

        from pbuild_ai.workspace import RpmSourceManager as _RSM
        from pbuild_ai.llm_client import LlmAnalyzer as _OA

        build_out = {(_401_OUTPUT)!r}

        calls = []
        def fake_build(*a, **k):
            calls.append(bool(k.get('force_clean')))
            return False, build_out

        analyses = []
        def fake_analyze(self, prompt, context, *a, **k):
            if k.get('task') == 'Analyzing build failure':
                analyses.append(context or "")
            return "analysis: nothing to fix"

        exit_code = 0
        try:
            with _patch.object(_RSM, 'run_orphan_build', side_effect=fake_build):
                with _patch.object(_RSM, 'get_build_log',
                                   return_value=(None, "No build log found in _build.x86_64")):
                    with _patch.object(_OA, 'analyze', fake_analyze):
                        with _patch.object(_OA, 'call_with_tools', return_value=[]):
                            with _patch.object(_OA, 'print_stats'):
                                with _patch.object(_OA, '_write_analysis_file'):
                                    import pbuild_ai.pbuild_ai
                                    try:
                                        pbuild_ai.pbuild_ai.main()
                                    except SystemExit as e:
                                        exit_code = e.code
        finally:
            print(f"RESULT exit={{exit_code}} builds={{len(calls)}} analyses={{len(analyses)}}")
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)
            sys.exit(exit_code)
        """)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False) as f:
            f.write(script)
            tmpfile = f.name
        try:
            result = subprocess.run(
                [sys.executable, tmpfile],
                capture_output=True, text=True, timeout=120,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )
        finally:
            os.unlink(tmpfile)
        out = result.stdout + result.stderr
        result_line = [l for l in out.splitlines() if l.startswith("RESULT")]
        self.assertTrue(result_line, out)
        self.assertIn("[FATAL] pbuild failed before the build phase started", out)
        self.assertIn("failed: 401 Unauthorized", out)
        self.assertIn("[HINT] pbuild requests OBS project metadata anonymously", out)
        fields = dict(p.split("=") for p in result_line[0].split()[1:])
        self.assertEqual(fields["exit"], "1", out)
        # No doomed --clean retry and no AI analysis: abort right after build 1.
        self.assertEqual(fields["builds"], "1", out)
        self.assertEqual(fields["analyses"], "0", out)


class TestPublicApi401Base(unittest.TestCase):
    """_public_api_401_base picks the /public retry target: only when osc
    credentials kept the plain base and the server has anonymous access
    on; every other fatal 401 stays fatal right away."""

    def setUp(self):
        _yaml = types.ModuleType('yaml')
        _yaml.YAMLError = Exception
        sys.modules.setdefault('yaml', _yaml)
        if SRC_DIR not in sys.path:
            sys.path.insert(0, SRC_DIR)
        from pbuild_ai import pbuild_ai as pa
        self.pa = pa
        # start/stop these exact patchers: patch.stopall() would also kill
        # module-level patchers of other test modules (test_osc_target).
        creds = patch.object(pa.obs_api, "osc_credentials_for", return_value=True)
        anon = patch.object(pa.obs_api, "anonymous_enabled", return_value=True)
        creds.start()
        anon.start()
        self.addCleanup(creds.stop)
        self.addCleanup(anon.stop)

    def _mgr(self, **kw):
        base = dict(obs_url=None, osc_apiurl=API, osc_mode=True)
        base.update(kw)
        return SimpleNamespace(**base)

    def test_credentialed_osc_base_gets_public(self):
        self.assertEqual(self.pa._public_api_401_base(self._mgr()),
                         API + "/public")

    def test_obs_url_preferred(self):
        mgr = self._mgr(obs_url="https://other.test.example")
        self.assertEqual(self.pa._public_api_401_base(mgr),
                         "https://other.test.example/public")

    def test_no_credentials_no_retry(self):
        with patch.object(self.pa.obs_api, "osc_credentials_for",
                          return_value=False):
            self.assertEqual(self.pa._public_api_401_base(self._mgr()), "")

    def test_anonymous_off_no_retry(self):
        with patch.object(self.pa.obs_api, "anonymous_enabled",
                          return_value=False):
            self.assertEqual(self.pa._public_api_401_base(self._mgr()), "")

    def test_already_public_no_retry(self):
        mgr = self._mgr(obs_url=API + "/public")
        self.assertEqual(self.pa._public_api_401_base(mgr), "")

    def test_no_obs_base_no_retry(self):
        self.assertEqual(self.pa._public_api_401_base(self._mgr(osc_mode=False)), "")


class TestPublicApiRetryBeforeAbort(unittest.TestCase):
    """With osc credentials the authenticated base is kept at startup; on a
    fatal 401 the same build must run once more through the server's
    /public interface, and only abort when that fails the same way."""

    def test_401_retries_once_via_public(self):
        script = textwrap.dedent(f"""\
        import sys, os, types, tempfile
        from pathlib import Path
        from unittest.mock import patch as _patch

        _yaml = types.ModuleType('yaml')
        _yaml.YAMLError = Exception
        sys.modules['yaml'] = _yaml

        tmpdir = tempfile.mkdtemp(prefix="pbuild_public_retry_e2e_")
        (Path(tmpdir) / "testpkg.spec").write_text(
            "Name: testpkg\\nVersion: 1.0\\n\\n%description\\nTest.\\n"
        )
        osc = Path(tmpdir) / ".osc"
        osc.mkdir()
        (osc / "_project").write_text("home:foo:16\\n")
        (osc / "_build_repositories").write_text("standard x86_64\\n")
        (osc / "_apiurl").write_text({API!r} + "\\n")

        sys.path.insert(0, {SRC_DIR!r})
        sys.argv = ["pbuild-ai", "--fix", "--max-fix-attempts", "3", tmpdir]

        from pbuild_ai.workspace import RpmSourceManager as _RSM
        from pbuild_ai.llm_client import LlmAnalyzer as _OA
        from pbuild_ai import obs as _obs
        import io as _io

        build_out = {(_401_OUTPUT)!r}
        api = {API!r}

        managers = []
        real_init = _RSM.__init__
        def spy_init(self, *a, **k):
            real_init(self, *a, **k)
            managers.append(self)

        bases = []
        def fake_build(*a, **k):
            m = managers[0]
            bases.append(m.obs_url or m.osc_apiurl)
            return False, build_out

        exit_code = 0
        try:
            with _patch.object(_RSM, '__init__', spy_init):
             with _patch.object(_RSM, 'run_orphan_build', side_effect=fake_build):
                with _patch.object(_RSM, 'get_build_log',
                                   return_value=(None, "No build log found in _build.x86_64")):
                    with _patch.object(_obs, 'osc_credentials_for', return_value=True):
                        with _patch.object(_obs.urllib.request, 'urlopen',
                                           return_value=_io.BytesIO(
                                               b'<configuration><anonymous>on</anonymous>'
                                               b'</configuration>')):
                            with _patch.object(_OA, 'analyze', return_value="x"):
                                with _patch.object(_OA, 'call_with_tools', return_value=[]):
                                    with _patch.object(_OA, 'print_stats'):
                                        with _patch.object(_OA, '_write_analysis_file'):
                                            import pbuild_ai.pbuild_ai
                                            try:
                                                pbuild_ai.pbuild_ai.main()
                                            except SystemExit as e:
                                                exit_code = e.code
        finally:
            print(f"RESULT exit={{exit_code}} bases={{'|'.join(str(b) for b in bases)}}")
            import shutil
            shutil.rmtree(tmpdir, ignore_errors=True)
            sys.exit(exit_code)
        """)
        with tempfile.NamedTemporaryFile(mode="w", suffix=".py", delete=False) as f:
            f.write(script)
            tmpfile = f.name
        try:
            result = subprocess.run(
                [sys.executable, tmpfile],
                capture_output=True, text=True, timeout=120,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )
        finally:
            os.unlink(tmpfile)
        out = result.stdout + result.stderr
        result_line = [l for l in out.splitlines() if l.startswith("RESULT")]
        self.assertTrue(result_line, out)
        fields = dict(p.split("=") for p in result_line[0].split()[1:])
        # Startup notice that the credentials keep the authenticated base.
        self.assertIn("keeping the authenticated API base", out)
        # One retry through /public, same build, then the abort.
        self.assertIn("[RETRY] 401 on the authenticated base", out)
        self.assertIn(API + "/public", out)
        self.assertEqual(fields["bases"], API + "|" + API + "/public", out)
        self.assertEqual(fields["exit"], "1", out)
        self.assertIn("[FATAL] pbuild failed before the build phase started", out)
        self.assertIn("failed the same way — the project is private", out)
        self.assertIn("never reveals private content", out)


class TestPublicApiRetryOncePerRun(unittest.TestCase):
    """The 401 → <apiurl>/public switch is tried once per run, not once per
    failing package: the first package adopts /public (and keeps it on the
    manager), later packages neither probe nor retry again."""

    def setUp(self):
        _yaml = types.ModuleType('yaml')
        _yaml.YAMLError = Exception
        sys.modules.setdefault('yaml', _yaml)
        if SRC_DIR not in sys.path:
            sys.path.insert(0, SRC_DIR)
        import pbuild_ai.pbuild_ai as pai
        from pbuild_ai.context import PbuildContext

        self.pai = pai
        self.tmpdir = tempfile.mkdtemp(prefix="pai_retry_once_")
        self.spec_a = Path(self.tmpdir) / "a.spec"
        self.spec_b = Path(self.tmpdir) / "b.spec"
        for spec in (self.spec_a, self.spec_b):
            with open(spec, "w") as fh:
                fh.write("Name: x\nVersion: 1.0\n\n%description\nx\n")
        self.ctx = PbuildContext(
            workspace_dir=self.tmpdir,
            fix_mode=True,
            update_version=None,
            package_filter=None,
            project_mode=False,
            preset=None,
            show_buildlog=False,
            allow_tool_scripts=False,
            deep_analyze=False,
            fix_attempts=1,
            debug=False,
            interactive=False,
        )
        self.manager = MagicMock()
        self.manager.obs_url = API
        self.manager.osc_mode = False
        # MagicMock invents truthy attributes; the guard reads this one.
        self.manager._public_api_retry_done = False
        self.manager.get_build_log.return_value = (None, "No build log found")
        self.manager.build_phase_reached.return_value = False
        # package a: 401, then success through /public; package b: 401 again
        self.manager.run_orphan_build.side_effect = [
            (False, _401_OUTPUT), (True, ""), (False, _401_OUTPUT),
        ]
        self.ai = MagicMock()
        self.ai.model = "test-model"

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_only_one_retry_for_the_whole_run(self):
        with patch.object(self.pai, "_public_api_401_base",
                          return_value=API + "/public") as retry_base, \
                patch.object(self.pai, "_abort_fatal_pbuild_error",
                             side_effect=SystemExit(1)):
            self.pai._run_build_guard(self.spec_a, self.manager, self.ai, "ctx",
                                      "err", self.ctx, 0.0, MagicMock())
            with self.assertRaises(SystemExit):
                self.pai._run_build_guard(self.spec_b, self.manager, self.ai, "ctx",
                                          "err", self.ctx, 0.0, MagicMock())
        self.assertEqual(retry_base.call_count, 1)
        self.assertTrue(getattr(self.manager, "_public_api_retry_done", False))


if __name__ == "__main__":
    unittest.main()
