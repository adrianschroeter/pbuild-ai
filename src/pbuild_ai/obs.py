# Copyright (C) 2026 SUSE Linux Products GmbH / Adrian Schröter <adrian@suse.de>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""OBS API base selection: anonymous access through the /public prefix.

pbuild fetches project metadata and binaries from an OBS server without
authentication, so a server that denies anonymous reads answers 401 for
every download. Such servers still serve the read-only interface below a
``/public`` URL prefix — the server itself declares this in its
configuration file. When no osc credentials are configured, the
anonymously readable form of that file is probed at
``<apiurl>/public/configuration`` and ``<apiurl>/public`` becomes the API
base if it reports ``<anonymous>on</anonymous>``."""

import configparser
import os
import re
import urllib.parse
import urllib.request
from pathlib import Path

from pbuild_ai.network import is_safe_url

# apiurl -> anonymous access on/off, so one run probes a server at most once.
_anonymous_cache = {}

# apiurl -> osc credentials configured, same rationale; only used when
# public_api_base() is called with the default home/env (production path).
_credentials_cache = {}

_ANONYMOUS_ON_RE = re.compile(r"<anonymous>\s*on\s*</anonymous>", re.IGNORECASE)


def _norm_apiurl(url):
    """Scheme, host and path of *url* with scheme and host lowercased and no
    trailing slash — oscrc sections name servers case-insensitively."""
    try:
        parts = urllib.parse.urlsplit(str(url).strip().rstrip("/"))
    except ValueError:
        return str(url).strip().rstrip("/")
    return urllib.parse.urlunsplit((parts.scheme.lower(), parts.netloc.lower(),
                                    parts.path, "", ""))


def osc_credentials_for(apiurl, home=None, env=None):
    """True when the osc configuration (``~/.oscrc`` and the XDG oscrc) has
    credentials usable for *apiurl*: the section naming that server sets a
    non-empty ``user``, ``pass``, ``credential_handler`` or ``sslcert``, or
    ``[general]`` defines a ``credential_handler`` for all servers."""
    env = os.environ if env is None else env
    home = Path(home) if home else Path.home()
    xdg = env.get("XDG_CONFIG_HOME") or str(home / ".config")
    cp = configparser.ConfigParser(interpolation=None, strict=False)
    for rc in (home / ".oscrc", Path(xdg) / "osc" / "oscrc"):
        if rc.is_file():
            try:
                cp.read(rc, encoding="utf-8")
            except (configparser.Error, OSError):
                continue
    if not cp.sections():
        return False
    if (cp.has_section("general")
            and cp.get("general", "credential_handler", fallback="").strip()):
        return True
    want = _norm_apiurl(apiurl)
    for section in cp.sections():
        if _norm_apiurl(section) != want:
            continue
        for key in ("user", "pass", "credential_handler", "sslcert"):
            if cp.get(section, key, fallback="").strip():
                return True
    return False


def anonymous_enabled(apiurl):
    """True when the server's anonymously readable configuration at
    ``<apiurl>/public/configuration`` contains ``<anonymous>on</anonymous>``.
    Cached per apiurl; any failure (401, timeout, blocked host) counts as
    off."""
    apiurl = str(apiurl).rstrip("/")
    if apiurl in _anonymous_cache:
        return _anonymous_cache[apiurl]
    on = False
    url = f"{apiurl}/public/configuration"
    safe, _ = is_safe_url(url)
    if safe:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "pbuild-ai/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                body = resp.read(65536).decode("utf-8", errors="replace")
            on = bool(_ANONYMOUS_ON_RE.search(body))
        except Exception:
            on = False
    _anonymous_cache[apiurl] = on
    return on


def reset_anonymous_cache():
    """Forget cached probe and credential results (used by tests)."""
    _anonymous_cache.clear()
    _credentials_cache.clear()


def public_api_base(apiurl, home=None, env=None):
    """The OBS API base to use for *apiurl*: unchanged when osc credentials
    exist for it, when it already is a ``/public`` URL, or when the server
    does not report anonymous access on; else ``<apiurl>/public``, the
    anonymous read-only interface.  With credentials kept in place the
    caller is notified: pbuild downloads anonymously either way, so the
    authenticated base gains it nothing for public content and private
    projects stay invisible on every interface."""
    apiurl = str(apiurl).rstrip("/")
    if not apiurl or apiurl.lower().endswith("/public"):
        return apiurl
    cacheable = home is None and env is None
    if cacheable and apiurl in _credentials_cache:
        has_credentials = _credentials_cache[apiurl]
    else:
        has_credentials = osc_credentials_for(apiurl, home=home, env=env)
        if cacheable:
            _credentials_cache[apiurl] = has_credentials
    if has_credentials:
        print(f"[OBS] osc credentials configured for {apiurl} — keeping the "
              f"authenticated API base. Note that pbuild itself downloads "
              f"anonymously, so private projects stay invisible to it.")
        return apiurl
    if not anonymous_enabled(apiurl):
        return apiurl
    print(f"[OBS] No credentials for {apiurl} and its /configuration reports "
          f"<anonymous>on</anonymous> — using {apiurl}/public as OBS API base.")
    return apiurl + "/public"
