"""Tests for the anonymous OBS API switch: without osc credentials the API
base becomes '<apiurl>/public' when the server's anonymously readable
/public/configuration reports <anonymous>on</anonymous>."""

import contextlib
import io
import os
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

# Mock yaml before any pbuild_ai import
_yaml = types.ModuleType('yaml')
_yaml.YAMLError = Exception
sys.modules.setdefault('yaml', _yaml)

from pbuild_ai import obs
from pbuild_ai import pbuild_ai as pa
from pbuild_ai import workspace as pw
from pbuild_ai.workspace import RpmSourceManager

API = "https://api.test.example"
CONFIG_ON = (b'<?xml version="1.0" encoding="UTF-8"?>\n<configuration>'
             b'<title>OBS</title><anonymous>on</anonymous></configuration>')
CONFIG_OFF = (b'<configuration><title>OBS</title>'
              b'<anonymous>off</anonymous></configuration>')
CONFIG_PLAIN = b'<configuration><title>OBS</title></configuration>'


def _make_osc(base, project, repos_lines, apiurl=None):
    osc = os.path.join(base, ".osc")
    os.makedirs(osc)
    with open(os.path.join(osc, "_project"), "w") as f:
        f.write(project)
    with open(os.path.join(osc, "_build_repositories"), "w") as f:
        f.write(repos_lines)
    if apiurl is not None:
        with open(os.path.join(osc, "_apiurl"), "w") as f:
            f.write(apiurl)


class ObsNetworkTest(unittest.TestCase):
    """Base class: empty credentials and empty anonymous cache per test."""

    def setUp(self):
        obs.reset_anonymous_cache()
        self.addCleanup(obs.reset_anonymous_cache)
        self.empty_home = tempfile.TemporaryDirectory()
        self.addCleanup(self.empty_home.cleanup)
        self.home = self.empty_home.name
        self.env = {}

    def _mock_urlopen(self, body):
        return patch.object(obs.urllib.request, "urlopen",
                            return_value=io.BytesIO(body))


class TestOscCredentials(unittest.TestCase):
    def _check(self, rc_texts, apiurl=API):
        home = tempfile.TemporaryDirectory()
        env = {}
        base = home.name
        for rel, text in rc_texts:
            path = os.path.join(base, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(text)
        self.addCleanup(home.cleanup)
        return obs.osc_credentials_for(apiurl, home=base, env=env)

    def test_no_oscrc(self):
        self.assertFalse(self._check([]))

    def test_user_and_pass(self):
        text = ("[general]\napiurl = https://api.test.example\n\n"
                "[https://api.test.example]\nuser = me\npass = secret\n")
        self.assertTrue(self._check([(".oscrc", text)]))

    def test_user_only(self):
        text = "[https://api.test.example]\nuser = me\n"
        self.assertTrue(self._check([(".oscrc", text)]))

    def test_section_without_credentials(self):
        text = "[https://api.test.example]\nrealname = Me\nemail = me@x.y\n"
        self.assertFalse(self._check([(".oscrc", text)]))

    def test_other_server_credentials_do_not_count(self):
        text = "[https://other.example]\nuser = me\npass = secret\n"
        self.assertFalse(self._check([(".oscrc", text)]))

    def test_trailing_slash_and_case_insensitive(self):
        text = "[HTTPS://API.Test.Example/]\nuser = me\n"
        self.assertTrue(self._check([(".oscrc", text)],
                                    apiurl="https://api.test.example/"))

    def test_general_credential_handler(self):
        text = "[general]\ncredential_handler = keyring:/path\n"
        self.assertTrue(self._check([(".oscrc", text)]))

    def test_section_credential_handler(self):
        text = "[https://api.test.example]\ncredential_handler = suse:passwdagent\n"
        self.assertTrue(self._check([(".oscrc", text)]))

    def test_sslcert_counts(self):
        text = "[https://api.test.example]\nsslcert = ~/.osc/clientcert.pem\n"
        self.assertTrue(self._check([(".oscrc", text)]))

    def test_xdg_config_file(self):
        text = "[https://api.test.example]\nuser = me\n"
        self.assertTrue(self._check([(".config/osc/oscrc", text)]))


class TestAnonymousEnabled(ObsNetworkTest):
    def test_marker_found(self):
        with self._mock_urlopen(CONFIG_ON) as m:
            self.assertTrue(obs.anonymous_enabled(API))
        self.assertEqual(m.call_args[0][0].full_url, API + "/public/configuration")

    def test_marker_off(self):
        with self._mock_urlopen(CONFIG_OFF):
            self.assertFalse(obs.anonymous_enabled(API))

    def test_marker_absent(self):
        with self._mock_urlopen(CONFIG_PLAIN):
            self.assertFalse(obs.anonymous_enabled(API))

    def test_http_error_counts_as_off(self):
        with patch.object(obs.urllib.request, "urlopen",
                          side_effect=OSError("401 Unauthorized")):
            self.assertFalse(obs.anonymous_enabled(API))

    def test_blocked_host_not_probed(self):
        with self._mock_urlopen(CONFIG_ON) as m:
            self.assertFalse(obs.anonymous_enabled("http://localhost:3000"))
        m.assert_not_called()

    def test_probes_once_per_apiurl(self):
        with self._mock_urlopen(CONFIG_ON) as m:
            self.assertTrue(obs.anonymous_enabled(API))
            self.assertTrue(obs.anonymous_enabled(API + "/"))
        self.assertEqual(m.call_count, 1)


class TestPublicApiBase(ObsNetworkTest):
    def test_anonymous_on_switches_base(self):
        with self._mock_urlopen(CONFIG_ON):
            base = obs.public_api_base(API + "/", home=self.home, env=self.env)
        self.assertEqual(base, API + "/public")

    def test_anonymous_off_keeps_base(self):
        with self._mock_urlopen(CONFIG_OFF):
            base = obs.public_api_base(API, home=self.home, env=self.env)
        self.assertEqual(base, API)

    def test_credentials_skip_probe(self):
        with open(os.path.join(self.home, ".oscrc"), "w") as f:
            f.write("[https://api.test.example]\nuser = me\npass = secret\n")
        with self._mock_urlopen(CONFIG_ON) as m:
            base = obs.public_api_base(API, home=self.home, env=self.env)
        self.assertEqual(base, API)
        m.assert_not_called()

    def test_already_public_stays_and_skips_probe(self):
        with self._mock_urlopen(CONFIG_ON) as m:
            base = obs.public_api_base(API + "/public", home=self.home, env=self.env)
        self.assertEqual(base, API + "/public")
        m.assert_not_called()

    def test_probe_failure_keeps_base(self):
        with patch.object(obs.urllib.request, "urlopen", side_effect=OSError("timeout")):
            base = obs.public_api_base(API, home=self.home, env=self.env)
        self.assertEqual(base, API)

    def _with_credentials(self):
        with open(os.path.join(self.home, ".oscrc"), "w") as f:
            f.write("[https://api.test.example]\nuser = me\npass = secret\n")

    def test_credentials_note_printed(self):
        self._with_credentials()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self._mock_urlopen(CONFIG_ON):
            base = obs.public_api_base(API, home=self.home, env=self.env)
        self.assertEqual(base, API)
        note = buf.getvalue()
        self.assertIn("osc credentials configured", note)
        self.assertIn("keeping the authenticated API base", note)
        self.assertIn("downloads", note)

    def test_credentials_checked_once_per_apiurl(self):
        with patch.object(obs, "osc_credentials_for", return_value=True) as m:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(obs.public_api_base(API), API)
                self.assertEqual(obs.public_api_base(API + "/"), API)
        self.assertEqual(m.call_count, 1)

    def test_explicit_home_bypasses_credentials_cache(self):
        with patch.object(obs, "osc_credentials_for", return_value=True) as m:
            with contextlib.redirect_stdout(io.StringIO()):
                obs.public_api_base(API, home=self.home, env=self.env)
                obs.public_api_base(API, home=self.home, env=self.env)
        self.assertEqual(m.call_count, 2)


class TestPublicObsGet(ObsNetworkTest):
    def _requested_url(self, apiurl):
        with patch.object(pa.urllib.request, "urlopen",
                          return_value=io.BytesIO(b"")) as m:
            pa._public_obs_get(apiurl, "source/p/pkg")
        return m.call_args[0][0].full_url

    def test_plain_apiurl_gets_public_prefix(self):
        self.assertEqual(self._requested_url(API),
                         API + "/public/source/p/pkg")

    def test_public_base_is_not_doubled(self):
        self.assertEqual(self._requested_url(API + "/public"),
                         API + "/public/source/p/pkg")

    def test_public_base_with_trailing_slash(self):
        self.assertEqual(self._requested_url(API + "/public/"),
                         API + "/public/source/p/pkg")


class TestWorkspaceIntegration(ObsNetworkTest):
    """RpmSourceManager rewrites the OBS API URLs it hands to pbuild."""

    def _mgr(self, td, **kwargs):
        # Always use the real public_api_base in workspace, even if another
        # test module left a patch behind.
        with patch.object(pw, "public_api_base", side_effect=obs.public_api_base), \
                patch.object(obs, "osc_credentials_for", return_value=False), \
                patch.object(obs.urllib.request, "urlopen",
                             return_value=io.BytesIO(CONFIG_ON)):
            return RpmSourceManager(td, **kwargs)

    def test_osc_checkout_uses_public_base(self):
        with tempfile.TemporaryDirectory() as td:
            _make_osc(td, "system:ha:unstable\n", "standard x86_64\n", API + "\n")
            mgr = self._mgr(td)
            self.assertEqual(mgr.osc_apiurl, API + "/public")
            self.assertEqual(mgr._target_args(None, None, "tumbleweed", True),
                             ["--obs", API + "/public", "--dist",
                              "obs://system:ha:unstable/standard"])

    def test_obs_url_uses_public_base(self):
        with tempfile.TemporaryDirectory() as td:
            mgr = self._mgr(td, obs_url=API)
            self.assertEqual(mgr.obs_url, API + "/public")
            self.assertEqual(mgr._target_args("factory", None, "tumbleweed", True),
                             ["--obs", API + "/public", "--dist", "factory"])

    def test_credentials_keep_url(self):
        with tempfile.TemporaryDirectory() as td:
            _make_osc(td, "system:ha:unstable\n", "standard x86_64\n", API + "\n")
            with patch.object(pw, "public_api_base", side_effect=obs.public_api_base), \
                    patch.object(obs, "osc_credentials_for", return_value=True), \
                    patch.object(obs.urllib.request, "urlopen",
                                 return_value=io.BytesIO(CONFIG_ON)) as m:
                mgr = RpmSourceManager(td)
            self.assertEqual(mgr.osc_apiurl, API)
            m.assert_not_called()

    def test_explicit_public_obs_url_not_probed(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.object(pw, "public_api_base", side_effect=obs.public_api_base), \
                    patch.object(obs, "osc_credentials_for", return_value=False), \
                    patch.object(obs.urllib.request, "urlopen",
                                 return_value=io.BytesIO(CONFIG_ON)) as m:
                mgr = RpmSourceManager(td, obs_url=API + "/public")
            self.assertEqual(mgr.obs_url, API + "/public")
            m.assert_not_called()

    def test_local_build_without_obs_is_not_probed(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.object(obs, "osc_credentials_for", return_value=False), \
                    patch.object(obs.urllib.request, "urlopen",
                                 return_value=io.BytesIO(CONFIG_ON)) as m:
                mgr = RpmSourceManager(td)
            self.assertFalse(mgr.osc_mode)
            m.assert_not_called()


if __name__ == "__main__":
    unittest.main()
