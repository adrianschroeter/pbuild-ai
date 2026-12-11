# Copyright (C) 2027 SUSE Linux Products GmbH / Adrian Schröter <adrian@suse.de>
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

import os
import sys
import subprocess
import json
import urllib.request
import re
import argparse
import atexit
import threading
import time
import shutil
import difflib
import datetime
import signal
from pathlib import Path
from pbuild_ai import obs as obs_api
from pbuild_ai.spinner import _color, AI_COLOR

if __name__ == "__main__" and not __package__:
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if __name__ == "__main__" and "--version" in sys.argv:
    import importlib.metadata
    _ver = "undefined (not installed)"
    _local = False
    try:
        _dist = importlib.metadata.distribution("pbuild-ai")
        if _dist:
            _installed_ver = _dist.version
            # Check if the dist-info is in the same site-packages tree as __file__
            _dist_info = Path(_dist.locate_file("")).resolve()
            _running = Path(__file__).resolve()
            _in_site_packages = _dist_info.parent in _running.parents
            if _in_site_packages:
                _ver = _installed_ver
            else:
                _local = True
    except Exception:
        pass
    if _local:
        _pyproject = Path(__file__).resolve().parent.parent.parent / "pyproject.toml"
        _v = re.search(r'^version\s*=\s*"([^"]+)"', _pyproject.read_text(), re.M) if _pyproject.exists() else None
        _ver = _v.group(1) if _v else _ver
    print(f"pbuild-ai version {_ver}")
    sys.exit(0)

from pbuild_ai.manifest import list_packages, find_spec_files
from pbuild_ai.diff_utils import show_diff, write_with_diff
from pbuild_ai.tools import execute_tool_calls, build_tools_list, RUN_IN_BUILDROOT_TOOL
from pbuild_ai.skill_manager import SkillManager
from pbuild_ai.llm_client import LlmAnalyzer
from pbuild_ai.workspace import RpmSourceManager, BuildrootRunner
from pbuild_ai.parsing import parse_agents_md_scripts, parse_post_update_scripts, parse_failed_package, extract_spec, find_rpm_tags, apply_spec_insertions, fix_remote_asset_formatting, parse_buildroot_install_failures, spec_binary_packages
from pbuild_ai.context import PbuildContext
from pbuild_ai.identity import resolve_changelog_author
from pbuild_ai.network import is_safe_url
from pbuild_ai.service_file import sync_service_version
from pbuild_ai.release_notes import archive_release_notes
from pbuild_ai.source_fetch import add_archive_name, expand_spec_macros, fetch_missing_source
from pbuild_ai.utils import ABORT_RE, task_focus_block, task_spec_review_prompt
from pbuild_ai.skills.changelog_skill import (
    CHANGELOG_PROMPT, has_changelog_version, write_changelog_entry,
    NEW_PACKAGE_DESCRIPTION_PROMPT,
    is_new_package_changes, sanitize_package_description, spec_description,
    last_changelog_version, changelog_versions, CHANGELOG_BODY_PROMPT,
    changelog_body_from_answer, changelog_entry_header,
    add_release_url_bullet, clean_release_notes_body,
    strip_release_notes_bullets,
)
from pbuild_ai.skills.version_research_skill import VERSION_RESEARCH_SYSTEM_PROMPT, VERSION_RESEARCH_TASK_PROMPT, VERSION_UPDATE_SYSTEM_PROMPT, VERSION_UPDATE_TASK_PROMPT, POST_UPDATE_CHECK_PROMPT
from pbuild_ai.generate_mode import run_generate_mode
from pbuild_ai.modify_mode import run_modify_mode

import importlib.metadata as _ilm
_ver = "undefined (not installed)"
try:
    _dist = _ilm.distribution("pbuild-ai")
    if _dist:
        _installed_ver = _dist.version
        _dist_info = Path(_dist.locate_file("")).resolve()
        _running = Path(__file__).resolve()
        _in_site_packages = _dist_info.parent in _running.parents
        if _in_site_packages:
            _ver = _installed_ver
        else:
            _pyproject = Path(__file__).resolve().parent.parent.parent / "pyproject.toml"
            _v = re.search(r'^version\s*=\s*"([^"]+)"', _pyproject.read_text(), re.M) if _pyproject.exists() else None
            _ver = _v.group(1) if _v else _installed_ver
except Exception:
    pass
__version__ = _ver


def _is_source_or_build_path(name: str) -> bool:
    """Return True if name looks like a build source path, not an RPM package file."""
    if re.search(r'\.(spec|patch|changes|tar\.(gz|xz|bz2)|tar|zip)$', name):
        return True
    if re.search(r'[\\/]\.build\.[\\/]', name) or '/BUILD/' in name or '/SOURCES/' in name:
        return True
    if name.startswith('/'):
        return True
    return False


def _cleanup_stale_build_processes():
    """Kill any orphaned pbuild or qemu processes that may hold the build root lock.
    Uses -x (exact match) for pbuild to avoid killing pbuild-ai itself."""
    for name, opts in (("pbuild", ["-x"]), ("qemu-system-", [])):
        for sig in ("", "-9"):
            try:
                cmd = ["pkill"] + opts + ([sig] if sig else []) + ["-e", name]
                subprocess.run(cmd, capture_output=True, timeout=10 if not sig else 5)
            except subprocess.TimeoutExpired:
                continue
            except FileNotFoundError:
                break  # pkill not available — skip all remaining attempts


_ENVIRONMENT_ERROR_PATTERNS = [
    "incomplete setup of /",
    "init_buildsystem",
    "sysrq: Power Off",
    ".mount.img",
    ".mount.swap",
    "kernel panic",
    "cannot mount",
    "corrupted",
    "stale",
    "VFS: Unable to mount root",
    # VM / build root setup failures
    "no buildstatus set",
    "failed to get",
    "is another process using the image",
    # Download / mirror failures
    "download failed",
    "read timeout",
    "connection timed out",
    "connection refused",
    "resolve failed",
    "retrying https://",
    "STDERR:",
]

def _is_environment_error(build_out: str) -> bool:
    """Return True if build output indicates an environment/VM/infrastructure issue
    rather than a spec/packaging issue."""
    if not build_out:
        return False
    _lower = build_out.lower()
    # Check direct patterns
    for _pat in _ENVIRONMENT_ERROR_PATTERNS:
        if _pat in _lower:
            return True
    # Check for pbuild-level errors before any RPM phase
    _first_lines = build_out.split('\n')[:8]
    for _line in _first_lines:
        if "riopp" in _line.lower() and ("error" in _line.lower() or "fail" in _line.lower()):
            return True
        if "pbuild" in _line.lower() and ("error" in _line.lower() or "fail" in _line.lower()):
            return True
    return False

def _fatal_pbuild_reason(build_out: str) -> str:
    """Return the offending line if build output shows an OBS API access failure
    (401/403), else an empty string. pbuild fetches project metadata anonymously,
    so these mean a private or non-existent project: the build phase never starts
    and no retry or AI fix can resolve them."""
    if not build_out:
        return ""
    for _line in build_out.splitlines():
        _low = _line.lower()
        if re.search(r"failed:\s*40[13]\b", _low) or "401 unauthorized" in _low or "403 forbidden" in _low:
            return _line.strip()
    return ""

def _public_api_401_base(manager) -> str:
    """Return the anonymous /public API base to retry a fatal pbuild auth
    failure on, or an empty string when no retry applies.

    public_api_base() keeps the plain API URL when osc credentials exist
    for the server — but pbuild downloads anonymously either way, so that
    401 can still succeed on the /public interface of a server with
    anonymous access on. Without credentials the base was already switched
    at startup, so a retry there never applies. Private or non-existent
    projects fail on /public the same way; the caller aborts then. The
    caller performs this retry at most once per run (a successful switch
    keeps ``manager.obs_url`` on /public)."""
    base = manager.obs_url or (manager.osc_apiurl
                               if getattr(manager, "osc_mode", False) else "")
    base = str(base).rstrip("/")
    if not base or base.lower().endswith("/public"):
        return ""
    if not obs_api.osc_credentials_for(base):
        return ""
    if not obs_api.anonymous_enabled(base):
        return ""
    return base + "/public"


def _abort_fatal_pbuild_error(reason_line: str, ai=None, manager=None,
                              program_start=None, skill_manager=None,
                              extra_note: str = ""):
    """Report a pbuild-level auth failure that prevented the build phase and abort."""
    print("\n[FATAL] pbuild failed before the build phase started (no build log):", flush=True)
    print(f"  {reason_line}", flush=True)
    print("[HINT] pbuild requests OBS project metadata anonymously — oscrc credentials are NOT "
          "used for --obs downloads. When no osc credentials are configured for the server, "
          "pbuild-ai switches to the anonymous interface '<apiurl>/public' if its "
          "/public/configuration reports <anonymous>on</anonymous>; with credentials "
          "configured the authenticated base is kept on purpose, but the download stays "
          "anonymous either way. The project is private or does not exist (OBS answers 401 "
          "for both) — /public never reveals private content. Check the project name "
          "(osc meta prj <project> on an authenticated machine), make it public, or use a "
          "public --obs instance. Aborting without AI analysis.", flush=True)
    if extra_note:
        print(f"[HINT] {extra_note}", flush=True)
    if ai is not None and program_start is not None:
        try:
            ai.print_stats(manager, program_start, skill_manager)
        except Exception:
            pass
    sys.exit(1)

def _is_comment_only_change(original: str, modified: str) -> bool:
    """Return True if the only differences between original and modified
    are comment lines (starting with #) or blank/whitespace-only lines."""
    orig_lines = original.splitlines(keepends=True)
    mod_lines = modified.splitlines(keepends=True)
    diff = list(difflib.unified_diff(orig_lines, mod_lines, n=0))
    for line in diff:
        if line.startswith('---') or line.startswith('+++') or line.startswith('@@'):
            continue
        if line.startswith('-') or line.startswith('+'):
            content = line[1:].strip()
            if content and not content.startswith('#'):
                return False
    return True


def _extract_source_tarball_hint(spec_content: str, spec_path, workspace_dir: str = "") -> str:
    """Extract the local source tarball filename from the spec's Source: line
    and return a hint for the LLM to use read_file_from_archive."""
    if not spec_content:
        return ""
    for line in spec_content.split('\n'):
        m = re.match(r'^Source\d*:\s*(\S+)', line, re.I)
        if m:
            url = m.group(1).strip()
            _expanded = expand_spec_macros(url, spec_content)
            from urllib.parse import urlparse
            fname = Path(urlparse(_expanded).path).name if '://' in _expanded else Path(_expanded).name
            if not fname or fname == '.':
                fname = _expanded
            if fname.endswith(('.tar.gz', '.tar.bz2', '.tar.xz', '.tar', '.zip')):
                rel = ""
                if workspace_dir:
                    try:
                        rel = str(Path(spec_path).relative_to(Path(workspace_dir)))
                    except Exception:
                        rel = str(spec_path)
                tarball_path = str(Path(rel).parent / fname) if rel and Path(rel).parent != Path('.') else fname
                return (f"Local source tarball: {tarball_path} — use read_file_from_archive"
                        f"(archive_path=\"{tarball_path}\", file_path=\"...\") to inspect its contents.\n\n")
            break
    return ""


def _extract_unpackaged_files(build_output: str) -> str:
    """Extract the list of 'Installed (but unpackaged) file(s) found:' from RPM build output.

    Returns a formatted block with the complete file list, a per-directory summary,
    and a mapping of common paths to their RPM macros. Returns empty string if no
    unpackaged files are found.
    """
    if not build_output:
        return ""
    # Match the unpackaged files section header
    _m = re.search(
        r'Installed\s*\(but\s+unpackaged\)\s+file\(s\)\s+found:\s*\n',
        build_output, re.I
    )
    if not _m:
        return ""
    # Collect all absolute paths from lines following the header, stopping at blank line
    _body = build_output[_m.end():]
    _files = []
    for _line in _body.split('\n'):
        # Strip timestamp prefix like "[   56s]   " then whitespace
        _stripped = re.sub(r'^\[.*?\]\s*', '', _line).strip()
        if not _stripped:
            break  # blank line ends the section
        if _stripped.startswith('/') and not _stripped.startswith('/usr/src'):
            _files.append(_stripped)
        elif not _stripped.startswith('/') and _files:
            # If we've been collecting files and this line doesn't start with /, stop
            # (but only if we've already found at least one file)
            break
    if not _files:
        return ""
    _dirs = {}
    for _f in _files:
        _d = str(Path(_f).parent)
        _dirs.setdefault(_d, []).append(_f)
    _macros = {
        '/usr/bin':        '%{_bindir}/*',
        '/usr/sbin':       '%{_sbindir}/*',
        '/usr/lib':        '%{_libdir}/*',
        '/usr/lib64':      '%{_libdir}/*',
        '/usr/share':      '%{_datadir}/*',
        '/usr/share/man':  '%{_mandir}/*',
        '/usr/share/info': '%{_infodir}/*',
        '/usr/share/doc':  '%{_docdir}/*',
        '/etc':            '%{_sysconfdir}/*',
    }
    def _best_macro(path: str) -> str:
        """Find the best macro for a path by checking parent dirs."""
        _norm = path.rstrip('/')
        while _norm:
            if _norm in _macros:
                return _macros[_norm]
            _parent = str(Path(_norm).parent)
            if _parent == _norm:
                break
            _norm = _parent
        return ""
    _result = ["UNPACKAGED FILES (every file below MUST be added to %%files):"]
    for _f in _files:
        _result.append(f"  {_f}")
    _result.append("")
    _result.append(f"Total: {len(_files)} file(s) across {len(_dirs)} director{'y' if len(_dirs) == 1 else 'ies'}:")
    for _d in sorted(_dirs):
        _macro = _best_macro(_d.rstrip('/'))
        _count = len(_dirs[_d])
        _macro_hint = f"  \u2192 use {_macro}" if _macro else ""
        _result.append(f"  {_d}/ \u2014 {_count} file(s){_macro_hint}")
    _result.append("")
    _result.append("IMPORTANT: Paths like /usr/share/info and /usr/share/man are NOT automatically handled.")
    _result.append("You MUST add them to %%files explicitly. Prefer the RPM macro form above where available.")
    _result.append("--- END UNPACKAGED FILES ---")
    return "\n".join(_result)


def _extract_error_context(text, context_lines=3, max_errors=30):
    """Extract lines containing 'error:' plus surrounding context from build output.
    Prepend these before the full log so they survive MAX_PROMPT_CHARS truncation.
    Returns empty string if no error lines found.
    """
    if not text:
        return ''
    lines = text.split('\n')
    error_indices = set()
    for i, line in enumerate(lines):
        if 'error:' in line.lower():
            for j in range(max(0, i - context_lines), min(len(lines), i + 1)):
                error_indices.add(j)
    if not error_indices:
        return ''
    sorted_idx = sorted(error_indices)[:max_errors * (context_lines + 1)]
    result = ['--- Build errors (with context) ---']
    prev = -999
    for idx in sorted_idx:
        if idx > prev + 1:
            result.append('...')
        result.append(lines[idx])
        prev = idx
    result.append('--- End ---')
    return '\n'.join(result)


_TOOL_CALL_RE = re.compile(r'^\s*\{\s*"[a-zA-Z]+"\s*:\s*"[^"]*"\s*\}\s*$')

# Largest build-log text embedded verbatim into an AI prompt; bigger logs are
# reduced to an excerpt (see _prepare_external_log_context).
_MAX_EMBED_LOG_CHARS = 60000

# Copy of a --from-log file staged inside the workspace so the AI can reach the
# full log with read_file/grep. Dot-prefixed with a .log suffix: the change
# diff filters .log files and project-mode migration leaves dot-files alone.
# Only created for logs too big to embed and deleted when the run ends (the
# log may contain credentials); kill -9 leaves it behind.
_STAGED_LOG_NAME = ".pai.from-log.log"
_staged_log_paths = set()


def _cleanup_staged_logs():
    """Remove the temporary workspace copies staged for --from-log."""
    for path in list(_staged_log_paths):
        try:
            Path(path).unlink()
        except OSError:
            pass
        _staged_log_paths.discard(path)


def _stage_log_copy(workspace_dir, log):
    """Write the full log into the workspace for the AI's file tools and
    return its name, or None when staging failed."""
    dest = Path(workspace_dir) / _STAGED_LOG_NAME
    try:
        dest.write_text(log, encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"[DIAG] Could not stage a copy of the full log ({exc}); "
              "it will not be searchable with the file tools.")
        return None
    if dest not in _staged_log_paths:
        _staged_log_paths.add(dest)
        atexit.register(_cleanup_staged_logs)
    return _STAGED_LOG_NAME


def _prepare_external_log_context(log, workspace_dir=None, max_chars=_MAX_EMBED_LOG_CHARS):
    """Make an externally provided build log (--from-log) prompt-safe.

    OBS build logs can be many megabytes; embedding one whole makes the API
    reject the request ("prompt exceeds the ... context"). A log larger than
    max_chars is reduced to an excerpt and the full log is staged in the
    workspace (removed again when the run ends) so the AI can search it with
    grep and read any part with read_file (offset/limit): the pointer to the
    staged copy comes first (so it survives the fix round's
    error_context[:6000] trim), followed by the extracted error lines plus
    the log head and tail. A log small enough to embed is returned verbatim
    and not staged.
    Returns (context_text, staged_file_name_or_None)."""
    workspace_dir = Path(workspace_dir or WORKSPACE_DIR)
    if len(log) <= max_chars:
        return log, None
    staged = _stage_log_copy(workspace_dir, log)
    if staged:
        pointer = (f"--- FULL LOG --- The failure log ({len(log)} bytes) was truncated to this "
                   f"excerpt for the prompt. The complete log is the workspace file {staged}: "
                   f"search it with grep (path '{staged}', e.g. pattern \"error\") and read any "
                   f"part with read_file (offset/limit in characters). --- END FULL LOG POINTER ---")
    else:
        pointer = (f"--- FULL LOG --- The failure log ({len(log)} bytes) was truncated to this "
                   f"excerpt for the prompt and could not be staged; only this excerpt is "
                   f"available. --- END FULL LOG POINTER ---")
    err_ctx = _extract_error_context(log)
    budget = max(max_chars - len(pointer) - len(err_ctx) - 200, 8000)
    head = log[:budget // 3]
    tail = log[-(budget - len(head)):]
    omitted = len(log) - len(head) - len(tail)
    parts = [pointer]
    if err_ctx:
        parts.append(err_ctx)
    parts.append("--- Log head ---")
    parts.append(head)
    parts.append(f"... ({omitted} bytes omitted"
                 + (f" — see {staged}" if staged else "") + ") ...")
    parts.append("--- Log tail ---")
    parts.append(tail)
    return "\n".join(parts), staged


def _sanitize_analysis_context(text: str) -> str:
    """Remove tool-call artifacts from build output before feeding to analysis,
    preventing the model from echoing them instead of analyzing."""
    lines = text.split('\n')
    cleaned = []
    for line in lines:
        s = line.strip()
        if not s:
            cleaned.append(line)
            continue
        if _TOOL_CALL_RE.match(s):
            continue
        if s.startswith(('[TOOL]', '[FIX]', '[GENERATE]', '[MODIFY]', 'READ SKIP:')):
            continue
        cleaned.append(line)
    return '\n'.join(cleaned)


def _inject_gitexplorer_results(error_prompt: str, build_out: str) -> str:
    """Enrich error_prompt with package lookup results from gitexplorer API.
    Extracts missing filenames, unresolvable package names, and unowned
    directories from build_out, queries the API, and appends results to
    the prompt. Skips source/build paths (spec, patch, tar, etc.).
    """
    try:
        from pbuild_ai.query_gitexplorer import query_package_by_file, query_package_by_name, format_results
        from pbuild_ai.skills.unresolvable_skill import (
            parse_missing_filename_from_log,
            parse_unresolved_package_from_log,
            parse_unowned_directory_from_log,
        )

        if not any([
            parse_missing_filename_from_log(build_out),
            parse_unresolved_package_from_log(build_out),
            parse_unowned_directory_from_log(build_out),
        ]):
            return error_prompt

        lines = []

        filename = parse_missing_filename_from_log(build_out)
        if filename and not _is_source_or_build_path(filename):
            # Skip filenames from cd: errors in %prep — these are directory
            # names from tarball extraction, not missing files/packages
            if re.search(rf"cd:\s*{re.escape(filename)}:\s*No such file or directory", build_out):
                print(f"[GITEXPLORER] Skipping '{filename}' — cd: error (directory from tarball extraction, not a missing file)")
            else:
                print(f"[GITEXPLORER] Querying files endpoint for: {filename}")
                results = query_package_by_file(filename)
                if results:
                    lines.append(f"Packages providing '{filename}':")
                    lines.append(format_results(results))

        pkg = parse_unresolved_package_from_log(build_out)
        if pkg:
            if pkg.startswith('/'):
                # The spec requires a file path ("nothing provides /usr/bin/protoc")
                # — the packages endpoint cannot match a path, so look up which
                # packages provide that file and tell the AI to use their names.
                print(f"[GITEXPLORER] Querying files endpoint for file-path dependency: {pkg}")
                results = query_package_by_file(pkg)
                if results:
                    lines.append(f"Packages providing '{pkg}' — the spec must require the PACKAGE NAME, "
                                 f"never the file path '{pkg}':")
                    lines.append(format_results(results))
            else:
                print(f"[GITEXPLORER] Querying packages endpoint for: {pkg}")
                results = query_package_by_name(pkg)
                if results:
                    lines.append(f"Packages matching '{pkg}':")
                    lines.append(format_results(results))

        directory = parse_unowned_directory_from_log(build_out)
        if directory:
            print(f"[GITEXPLORER] Querying files endpoint for unowned directory: {directory}")
            results = query_package_by_file(directory)
            if results:
                lines.append(f"Packages providing directory '{directory}':")
                lines.append(format_results(results))

        if lines:
            enriched = error_prompt + "\n\n" + "\n".join(lines)
            return enriched
    except Exception:
        pass
    return error_prompt


def _check_package_exists(pkg_name: str) -> bool | None:
    """Check if a binary package exists in any openSUSE repo via gitexplorer.
    Returns True if found, False if not found, None on error.
    """
    try:
        from pbuild_ai.query_gitexplorer import query_package_by_name
        results = query_package_by_name(pkg_name, limit=5)
        return len(results) > 0
    except Exception:
        return None


def _migrate_to_project_mode(workspace_dir: str, pkg_name: str) -> Path | None:
    """Restructure flat workspace into project mode with _manifest.
    Moves all files (except metadata/context) into ./{pkg_name}/.
    Returns new spec path, or None on failure.
    """
    ws = Path(workspace_dir)
    subdir = ws / pkg_name
    if subdir.exists():
        print(f"[AUTO-DEPS] Subdirectory {subdir} already exists — cannot migrate.")
        return None
    _leave_at_root = {'_manifest', '.pai.context', '.pai.context.bak', 'AGENTS.md', 'tool-scripts', '.git', '.osc', '.github'}
    to_move = []
    for entry in ws.iterdir():
        if entry.name in _leave_at_root or entry.name.startswith('.'):
            continue
        to_move.append(entry)
    if not to_move:
        print(f"[AUTO-DEPS] No files to move from {ws}")
        return None
    subdir.mkdir(parents=True, exist_ok=True)
    for entry in to_move:
        dest = subdir / entry.name
        shutil.move(str(entry), str(dest))
        print(f"[AUTO-DEPS] Moved {entry.name} -> {pkg_name}/{entry.name}")
    manifest_path = ws / '_manifest'
    manifest_path.write_text("subdirectories:\n  - .\n")
    print(f"[AUTO-DEPS] Created _manifest at {manifest_path}")
    print(f"[AUTO-DEPS] _manifest uses subdirectories: [.] — packages in subdirs are auto-discovered")
    new_spec = subdir / f"{pkg_name}.spec"
    if new_spec.exists():
        return new_spec
    specs = list(subdir.glob("*.spec"))
    return specs[0] if specs else None


def _parse_version(v: str):
    """Parse a version string into a comparable tuple of integers."""
    parts = []
    for seg in v.replace('~', '.').replace('_', '.').replace('+', '.').split('.'):
        try:
            parts.append(int(seg))
        except ValueError:
            m = re.match(r'(\d+)', seg)
            parts.append(int(m.group(1)) if m else 0)
    return tuple(parts)


_PRERELEASE_RE = re.compile(r'(?i)(?:^|[0-9-_.~])(alpha|beta|rc|pre|preview|dev|snapshot|milestone)(?:[0-9]*)(?:$|[0-9-_.~])')


def _is_prerelease(v) -> bool:
    """True when the version string carries a prerelease marker (alpha/beta/rc/pre/...).

    Used to avoid picking alpha/beta/rc versions as the default update target.
    Bare-letter suffixes (e.g. OpenSSL ``1.1.1b``) are stable and NOT flagged.
    """
    if not v:
        return False
    return bool(_PRERELEASE_RE.search(str(v)))


def _is_downgrade(candidate: str, current_version: str | None) -> bool:
    """True when *candidate* is strictly older than the spec's current version.

    Registry APIs (crates.io, PyPI, npm) can lag behind the release the spec
    tracks, or resolve to a same-named project from a different ecosystem —
    a version found automatically must never turn the update into a downgrade.
    Plain equality is the "already at latest" case handled by the callers.
    """
    if not candidate or not current_version:
        return False
    return _parse_version(candidate) < _parse_version(current_version)


def _version_satisfies(version: str, op: str | None, constraint_ver: str | None) -> bool:
    """Check if version satisfies operator + constraint_version. No constraint = satisfied."""
    if not op or not constraint_ver:
        return True
    v = _parse_version(version)
    c = _parse_version(constraint_ver)
    if op == '>=':
        return v >= c
    elif op == '<=':
        return v <= c
    elif op == '=':
        return v == c
    elif op == '>':
        return v > c
    elif op == '<':
        return v < c
    return True


def _version_from_research_data(data):
    """Extract a version string from JSON fetched during AI version research.

    Understands GitHub/GitLab release objects and lists, PyPI (``info.version``)
    and crates.io (``crate.max_stable_version``). Prereleases and drafts are
    skipped where a stable alternative exists; the result may still be a
    prerelease (callers check with ``_is_prerelease``) or None.
    """
    v = None
    if isinstance(data, dict):
        if data.get('prerelease') or data.get('draft'):
            return None
        for key in ("tag_name", "version"):
            val = data.get(key)
            if val and isinstance(val, str):
                v = val
                break
        if not v or _is_prerelease(v):
            info = data.get("info")
            if isinstance(info, dict) and isinstance(info.get("version"), str) \
                    and not _is_prerelease(info["version"]):
                v = info["version"]
        if not v or _is_prerelease(v):
            crate = data.get("crate")
            if isinstance(crate, dict) and isinstance(crate.get("max_stable_version"), str):
                v = crate["max_stable_version"]
    elif isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            if item.get('prerelease') or item.get('draft'):
                continue
            # tag_name is the version; 'name' is a human title that may be
            # prose (e.g. 'PyTorch 2.15.0 Release') — only a fallback.
            for key in ("tag_name", "name"):
                val = item.get(key)
                if val and isinstance(val, str) and not _is_prerelease(val):
                    return val
    return v


def _notes_from_releases(releases, current_version, body_key, max_version=None):
    """Build ``## <version>``-labelled release-note sections for a version bump.

    ``releases`` is a list of upstream release dicts (as returned by the
    GitHub/GitLab releases API), each carrying a ``tag_name`` and a body field
    (``body`` for GitHub, ``description`` for GitLab).  Release notes for every
    release strictly newer than ``current_version`` are kept, oldest first, so
    the changelog can cover formerly-shipped intermediate releases.

    Returns ``(latest_version, notes)`` where ``latest_version`` is the newest
    stable tag (prereleases and drafts are skipped) in the list and ``notes``
    is ``## <version>``-labelled blocks (or ''). Releases newer than
    ``max_version`` are left out of the notes. Bodies are flattened with
    :func:`clean_release_notes_body` *before* the budget cut so a huge body
    with a leading table of contents still contributes its highlights.
    """
    latest = ''
    parts = []
    for rel in releases or []:
        if not isinstance(rel, dict):
            continue
        if rel.get('draft'):
            continue
        tag = (rel.get('tag_name') or '').lstrip('v')
        if not tag:
            continue
        if _is_prerelease(tag):
            continue
        if not latest:
            latest = tag
        if current_version and _parse_version(tag) <= _parse_version(current_version):
            continue
        if max_version and _parse_version(tag) > _parse_version(max_version):
            continue
        parts.append((tag, clean_release_notes_body(rel.get(body_key) or "")))
    # Every release gets its share of the budget; cutting the joined text
    # would drop the notes of the target release, which come last.
    share = 10000 // max(len(parts), 1)
    notes = "\n\n".join(
        f"## {tag}\n\n{body if len(body) <= share else body[:share] + ' ...'}".rstrip()
        for tag, body in reversed(parts))
    return latest, notes


def _upstream_release_notes(spec_text, old_version, new_version, spec_dir=None,
                            extra_urls=None):
    """Release notes of every upstream release in (old_version, new_version].

    The project is taken from the main Source URL, the URL: tag or the
    *extra_urls* the version research discovered, whichever is on GitHub or
    gitlab.com, then from the osc service files in *spec_dir*. Without
    notes there, the changelog file in the new source archive next to the
    spec (*spec_dir*) is used. Returns ``(notes, release_url)``;
    *release_url* is the upstream release page for *new_version* ('' when
    unknown), so a .changes entry can always link to the full notes even
    when no note text was found."""
    notes, url = _api_release_notes(spec_text, old_version, new_version, spec_dir,
                                    extra_urls)
    if not notes and spec_dir:
        notes = archive_release_notes(spec_dir, old_version, new_version)
    if not notes:
        print(f"[CHANGELOG] No upstream release notes found for {old_version} -> {new_version}.")
    return notes, url


def _forge_urls_from_service_xml(text):
    """GitHub/GitLab URLs from the url parameters of osc service XML."""
    urls = []
    for m in re.finditer(r'<param[^>]*\bname=["\']url["\'][^>]*>([^<]+)<', text or ''):
        u = m.group(1).strip()
        if ('github.com' in u or 'gitlab' in u) and u not in urls:
            urls.append(u)
    return urls


def _forge_urls_from_service_files(spec_dir):
    """GitHub/GitLab URLs referenced by osc service files in *spec_dir*.

    Packages whose Source is a plain archive generated by `tar_scm` (e.g.
    python-torch) name the upstream project only in `_service`/`.service`,
    never in the spec."""
    urls = []
    if not spec_dir:
        return urls
    for name in ('_service', '.service'):
        try:
            text = (Path(spec_dir) / name).read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        for u in _forge_urls_from_service_xml(text):
            if u not in urls:
                urls.append(u)
    return urls


def _public_obs_get(apiurl, path):
    """GET a path below the public OBS API ('' on any failure). An apiurl
    already pointing at /public (anonymous mode) is used as-is."""
    base = str(apiurl).rstrip('/')
    if not base.lower().endswith('/public'):
        base += '/public'
    url = f'{base}/{path.lstrip("/")}'
    safe, _ = is_safe_url(url)
    if not safe:
        return ''
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "pbuild-ai/1.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.read().decode('utf-8', errors='replace')
    except Exception:
        return ''


def _forge_urls_from_obs_origin(apiurl, project, package):
    """Forge URLs from the OBS origin packages link to (`_link` branches).

    Home-project checkouts often branch a project that carries the
    `_service` file naming the upstream forge while neither the local spec
    nor the local files reveal it — follow the <linkinfo> chain (bounded)
    and parse the service XML found on each origin package."""
    urls = []
    seen = set()
    for _hop in range(5):
        key = (project, package)
        if key in seen:
            break
        seen.add(key)
        listing = _public_obs_get(apiurl, f'source/{project}/{package}')
        m = re.search(r'<linkinfo\b[^>]*>', listing)
        if not m:
            break
        pm = re.search(r'\bproject="([^"]+)"', m.group(0))
        gm = re.search(r'\bpackage="([^"]+)"', m.group(0))
        if not (pm and gm):
            break
        project, package = pm.group(1), gm.group(1)
        for u in _forge_urls_from_service_xml(
                _public_obs_get(apiurl, f'source/{project}/{package}/_service')):
            if u not in urls:
                urls.append(u)
        if urls:
            break
    return urls


def _obs_origin_urls(manager):
    """Forge URLs discovered through the OBS link chain of an osc checkout."""
    if not manager or not getattr(manager, 'osc_mode', False) or not manager.osc_project:
        return []
    package = getattr(manager, 'osc_package', None) or Path(manager.base_dir).name
    urls = _forge_urls_from_obs_origin(manager.osc_apiurl, manager.osc_project, package)
    for u in urls:
        print(f"[CHANGELOG] Found upstream project {u} via the OBS origin of "
              f"{manager.osc_project}/{package}.")
    return urls


def _fetched_url(header_line):
    """The URL of a web_fetch result header '[Fetched N bytes from <url>]'.
    ('' in results written before the URL was recorded.)"""
    m = re.search(r'\[Fetched \d+ bytes from (\S+)\]', header_line or '')
    return m.group(1) if m else ''


def _forge_hint_from_url(url):
    """The forge project URL implied by a URL that the version research
    fetched — GitHub/GitLab API URLs as well as project or release pages."""
    url = url or ''
    m = re.search(r'api\.github\.com/repos/([^/?#]+/[^/?#]+?)(?:\.git)?(?:[/?#]|$)', url)
    if m:
        return f'https://github.com/{m.group(1)}'
    m = re.search(r'/api/v4/projects/([^/?#]+)', url)
    if m:
        proj = urllib.parse.unquote(m.group(1))
        return f'https://gitlab.com/{proj}' if '/' in proj else ''
    if '/api/' in url:
        return ''
    m = re.search(r'github\.com[/:]([^/]+/[^/#?]+?)(?:\.git|/|#|$)', url)
    if m:
        return f'https://github.com/{m.group(1)}'
    m = re.search(r'gitlab\.com[/:]([^/]+/[^/#?]+?)(?:\.git|/|#|$)', url)
    if m:
        return f'https://gitlab.com/{m.group(1)}'
    return ''


def _forge_hint_from_payload(data):
    """Forge project URL contained anywhere in API JSON the version research
    fetched. Release payloads carry html_url/web_url fields; ecosystem
    registries (PyPI project_urls, npm repository, ...) hide the forge in
    values of arbitrary keys, so every URL-looking string is tried —
    well-known keys first."""
    preferred, other = [], []

    def _walk(obj, depth=0):
        if depth > 5:
            return
        if isinstance(obj, dict):
            for key, val in obj.items():
                if isinstance(val, str):
                    if val.startswith(('http://', 'https://', 'git+http')):
                        if key in ('html_url', 'web_url', 'url', 'repository_url',
                                   'home_page', 'repository', 'homepage'):
                            preferred.append(val)
                        elif len(other) < 64:
                            other.append(val)
                else:
                    _walk(val, depth + 1)
        elif isinstance(obj, list):
            for item in obj[:16]:
                _walk(item, depth + 1)

    _walk(data)
    for val in preferred + other:
        hint = _forge_hint_from_url(val)
        if hint:
            return hint
    return ''


def _notes_url_from_research_data(data, current_version, new_version, fetched_url=""):
    """Release notes and release page from JSON the AI version research
    fetched: a GitHub/GitLab releases list or a single release object.
    Returns ``(notes, release_url)``, either '' when absent."""
    body_key = "description" if "gitlab" in (fetched_url or "") else "body"
    if isinstance(data, list):
        if body_key == "body" and any(isinstance(d, dict) and d.get("description")
                                      and not d.get("body") for d in data):
            body_key = "description"
        notes = _notes_from_releases(data, current_version, body_key,
                                     max_version=new_version)[1]
        return notes, _release_html_url(data, new_version)
    if isinstance(data, dict):
        body = data.get(body_key) or data.get("body") or data.get("description") or ""
        notes = clean_release_notes_body(body)[:10000] if body else ""
        return notes, str(data.get("html_url") or data.get("web_url") or "")
    return "", ""


def _release_html_url(releases, version):
    """The release page URL of *version* in a GitHub/GitLab releases list
    ('' when the list has no entry for it). Tags match with or without a
    leading 'v'."""
    clean = str(version or '').lstrip('v')
    if not clean:
        return ''
    for rel in releases or []:
        if not isinstance(rel, dict):
            continue
        tag = str(rel.get('tag_name') or rel.get('name') or '').lstrip('v')
        if tag == clean and rel.get('html_url'):
            return str(rel['html_url'])
    return ''


def _api_release_notes(spec_text, old_version, new_version, spec_dir=None,
                       extra_urls=None):
    urls = []
    for tag in ('Source0?', 'URL'):
        m = re.search(rf'^{tag}:\s*(\S+)', spec_text or '', re.M | re.I)
        if m:
            urls.append(expand_spec_macros(m.group(1), spec_text))
    # URLs the version research discovered but the spec does not name.
    urls.extend(u for u in (extra_urls or []) if u)
    # tar_scm packages name their forge project only in _service/.service.
    urls.extend(_forge_urls_from_service_files(spec_dir))
    gh = gl = None
    for url in urls:
        gh = re.search(r'github\.com[/:]([^/]+/[^/#?]+?)(?:\.git|/|#|$)', url)
        gl = re.search(r'gitlab\.com[/:]([^/]+/[^/#?]+?)(?:\.git|/|#|$)', url)
        if gh or gl:
            break
    if gh:
        api = f'https://api.github.com/repos/{gh.group(1)}/releases?per_page=100'
        headers = {"User-Agent": "pbuild-ai/1.0", "Accept": "application/vnd.github.v3+json"}
        body_key = "body"
    elif gl:
        api = (f'https://gitlab.com/api/v4/projects/'
               f'{urllib.parse.quote(gl.group(1), safe="")}/releases?per_page=100')
        headers = {"User-Agent": "pbuild-ai/1.0"}
        body_key = "description"
    else:
        print("[CHANGELOG] No GitHub/GitLab project URL in the spec or _service files.")
        return '', ''
    try:
        with urllib.request.urlopen(urllib.request.Request(api, headers=headers), timeout=10) as resp:
            data = json.loads(resp.read())
    except Exception as e:
        status = getattr(e, 'code', None) or getattr(e, 'status', None) or type(e).__name__
        print(f"[CHANGELOG] Fetching release notes ({api}) failed: {status}.")
        return '', ''
    releases = data if isinstance(data, list) else []
    notes = _notes_from_releases(releases, old_version, body_key, max_version=new_version)[1]
    url = _release_html_url(releases, new_version)
    if not url:
        # No release entry for that version (yanked, unreleased or beyond the
        # fetched page): at least link the project's releases page.
        url = (f'https://github.com/{gh.group(1)}/releases' if gh
               else f'https://gitlab.com/{gl.group(1)}/-/releases')
    return notes, url


def _extract_spec_version(spec_path: Path) -> str | None:
    """Extract Version tag value from a spec file."""
    try:
        content = spec_path.read_text(encoding='utf-8')
        m = re.search(r'^Version:\s*(\S+)', content, re.M)
        return m.group(1) if m else None
    except Exception:
        return None


def _search_git_log_for_version(repo_dir: str, dep_name: str, op: str, constraint_ver: str) -> bool:
    """Walk git log backwards to find a commit whose Version satisfies the constraint."""
    import subprocess
    _orig = os.getcwd()
    os.chdir(repo_dir)
    try:
        _cur = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True)
        _cur_hash = _cur.stdout.strip()
        _log = subprocess.run(["git", "log", "--oneline", "--format=%H", "-500"],
                              capture_output=True, text=True)
        _hashes = [l.strip() for l in _log.stdout.strip().split('\n') if l.strip()]
        for _h in _hashes:
            subprocess.run(["git", "checkout", _h, "--force"], capture_output=True, text=True)
            _sp = Path(repo_dir) / f"{dep_name}.spec"
            if not _sp.exists():
                _sps = list(Path(repo_dir).glob("*.spec"))
                _sp = _sps[0] if _sps else None
            if _sp:
                _v = _extract_spec_version(_sp)
                if _v and _version_satisfies(_v, op, constraint_ver):
                    print(f"[AUTO-DEPS] Found version {_v} at commit {_h[:8]}")
                    os.chdir(_orig)
                    return True
        # Not found — restore HEAD
        subprocess.run(["git", "checkout", _cur_hash, "--force"], capture_output=True, text=True)
        return False
    finally:
        os.chdir(_orig)


def _bump_spec_version(spec_path: Path, new_version: str) -> bool:
    """Directly rewrite the Version tag in a spec file."""
    try:
        content = spec_path.read_text(encoding='utf-8')
        new_content = re.sub(r'^(Version:\s*).+', rf'\g<1>{new_version}', content, count=1, flags=re.M)
        if new_content != content:
            write_with_diff(spec_path, new_content, prefix="[AUTO-DEPS]")
            print(f"[AUTO-DEPS] Bumped Version to {new_version}")
            return True
    except Exception as e:
        print(f"[AUTO-DEPS] Error bumping version: {e}")
    return False


def _try_clone_dependency(dep_name: str, target_dir: str,
                           constraint_op: str | None = None,
                           constraint_ver: str | None = None) -> bool:
    """Clone a package source from src.opensuse.org/pool/{dep_name}.
    After cloning, align version if constraint is given:
      - too new → search git log for older commit
      - too old → bump Version tag to constraint minimum
    Returns True if clone (or version alignment) succeeded, False otherwise.
    """
    import subprocess as _sp
    url = f"https://src.opensuse.org/pool/{dep_name}.git"
    print(f"[AUTO-DEPS] Trying to clone {url} -> {target_dir}")
    try:
        _r = _sp.run(["git", "clone", url, target_dir], capture_output=True, text=True, timeout=60)
        if _r.returncode != 0:
            print(f"[AUTO-DEPS] Clone failed: {_r.stderr.strip() or _r.stdout.strip()}")
            return False
        print(f"[AUTO-DEPS] Successfully cloned {dep_name} from pool")
    except _sp.TimeoutExpired:
        print(f"[AUTO-DEPS] Clone timed out for {dep_name}")
        return False
    except Exception as e:
        print(f"[AUTO-DEPS] Clone error: {e}")
        return False

    if not constraint_op or not constraint_ver:
        return True  # No version constraint, use as-is

    _sp = Path(target_dir) / f"{dep_name}.spec"
    if not _sp.exists():
        _sps = list(Path(target_dir).glob("*.spec"))
        _sp = _sps[0] if _sps else None
    if not _sp:
        return True  # No spec found, can't align

    _v = _extract_spec_version(_sp)
    if not _v:
        return True  # Can't read version

    if _version_satisfies(_v, constraint_op, constraint_ver):
        return True  # Already satisfied

    _ver_parts = _parse_version(_v)
    _con_parts = _parse_version(constraint_ver) if constraint_ver else (0,)

    if _ver_parts > _con_parts:
        print(f"[AUTO-DEPS] {dep_name} version {_v} is too new (needs {constraint_op} {constraint_ver})")
        print(f"[AUTO-DEPS] Searching git history for matching version...")
        if _search_git_log_for_version(target_dir, dep_name, constraint_op, constraint_ver):
            print(f"[AUTO-DEPS] Found version matching {constraint_op} {constraint_ver}")
        else:
            print(f"[AUTO-DEPS] No matching version found — staying on latest commit")
    else:
        print(f"[AUTO-DEPS] {dep_name} version {_v} is too old (needs {constraint_op} {constraint_ver})")
        _bump_spec_version(_sp, constraint_ver)

    return True


def _create_dependency_package(dep_name: str, dep_dir: str, ctx) -> bool:
    """Generate a dependency package spec using AI (fallback when clone fails)."""
    from pbuild_ai.generate_mode import run_generate_mode
    ecosystem = "generic"
    prompt_extra = ""
    if dep_name.startswith("python-") or dep_name.startswith("python3-"):
        ecosystem = "PyPI"
        prompt_extra = f"Use py2pack generate {dep_name} to create the initial spec."
    elif dep_name.startswith("nodejs-"):
        ecosystem = "npm"
    elif dep_name.startswith("rust-"):
        ecosystem = "crates.io"
    elif dep_name.startswith("rubygem-"):
        ecosystem = "RubyGems"
    elif dep_name.startswith("perl-"):
        ecosystem = "MetaCPAN"
    print(f"[AUTO-DEPS] Generating {dep_name} from {ecosystem}...")
    original_ws = ctx.workspace_dir
    ctx.workspace_dir = dep_dir
    try:
        prompt = f"Create an openSUSE RPM package for the {ecosystem} package '{dep_name}'. {prompt_extra}"
        if ctx.auto_deps_hint:
            prompt += f"\nInstructions from the user: {ctx.auto_deps_hint}"
        old_generate = ctx.generate_prompt
        ctx.generate_prompt = prompt
        try:
            run_generate_mode(ctx)
        finally:
            ctx.generate_prompt = old_generate
    finally:
        ctx.workspace_dir = original_ws
    dep_spec = Path(dep_dir) / f"{dep_name}.spec"
    if dep_spec.exists():
        print(f"[AUTO-DEPS] Generated spec: {dep_spec}")
        return True
    specs = list(Path(dep_dir).glob("*.spec"))
    if specs:
        print(f"[AUTO-DEPS] Generated spec: {specs[0]}")
        return True
    print(f"[AUTO-DEPS] Failed to generate spec for {dep_name}")
    return False


def _handle_auto_deps(build_out: str, workspace_dir: str, pkg_name: str,
                      ctx, remaining_depth: int = 10) -> str | None:
    """Check build output for unresolvable missing deps that don't exist in any repo.

    Handles migration → gitexplorer check → clone (if exists) or AI-generation → build.
    Recurses into sub-dependencies up to remaining_depth.
    Returns the top-level created dependency package name, or None.
    """
    from pbuild_ai.skills.unresolvable_skill import (
        parse_unresolved_package_with_constraint,
        parse_unresolved_package_from_log,
    )
    _parsed = parse_unresolved_package_with_constraint(build_out)
    if not _parsed:
        return None
    dep_name, _constraint_op, _constraint_ver = _parsed
    if dep_name.startswith('/'):
        print(f"[AUTO-DEPS] '{dep_name}' is a file path, not a package name — "
              f"the spec must require the providing package instead (gitexplorer "
              f"files lookup), auto-creating a package for a path makes no sense.")
        return None
    print(f"[AUTO-DEPS] Detected missing dependency: {dep_name}")
    if _constraint_op:
        print(f"[AUTO-DEPS]   Constraint: {_constraint_op} {_constraint_ver}")

    is_project = (Path(workspace_dir) / "_manifest").is_file()
    if not is_project:
        print(f"[AUTO-DEPS] Migrating to project mode first...")
        new_spec = _migrate_to_project_mode(workspace_dir, pkg_name)
        if not new_spec:
            print(f"[AUTO-DEPS] Migration failed")
            return None
        ctx.project_mode = True
        print(f"[AUTO-DEPS] Now in project mode. New spec: {new_spec}")

    exists = _check_package_exists(dep_name)
    dep_dir = str(Path(workspace_dir) / dep_name)
    if exists is True:
        print(f"[AUTO-DEPS] {dep_name} exists in gitexplorer — cloning from pool")
        if not _try_clone_dependency(dep_name, dep_dir,
                                     constraint_op=_constraint_op,
                                     constraint_ver=_constraint_ver):
            print(f"[AUTO-DEPS] Clone failed for {dep_name}")
            return None
    else:
        if exists is None:
            print(f"[AUTO-DEPS] gitexplorer check failed — assuming need to generate")
        else:
            print(f"[AUTO-DEPS] {dep_name} not found in any repo — generating from scratch")
        if not _create_dependency_package(dep_name, dep_dir, ctx):
            print(f"[AUTO-DEPS] AI generation failed for {dep_name}")
            return None

    print(f"[AUTO-DEPS] Building {dep_name}...")
    _build_ok = False
    _build_out = ""
    try:
        _build_ok, _build_out = ctx.manager.run_project_build(
            dep_name, preset=ctx.preset, dist=ctx.dist,
            force_clean=True, stream_output=ctx.show_buildlog)
        if _build_ok:
            print(f"[AUTO-DEPS] {dep_name} built successfully")
        else:
            print(f"[AUTO-DEPS] {dep_name} build failed")
    except Exception as e:
        print(f"[AUTO-DEPS] Error building {dep_name}: {e}")

    # Recursive sub-dependency resolution
    if remaining_depth > 1 and not _build_ok and _build_out:
        _sub = parse_unresolved_package_from_log(_build_out)
        if _sub:
            print(f"[AUTO-DEPS] {dep_name} has unresolved dep '{_sub}' — recursing (depth left: {remaining_depth-1})")
            _created = _handle_auto_deps(_build_out, workspace_dir, dep_name,
                                          ctx, remaining_depth=remaining_depth - 1)
            if _created:
                print(f"[AUTO-DEPS] Sub-dep '{_created}' resolved. Rebuilding {dep_name}...")
                try:
                    _build_ok, _build_out = ctx.manager.run_project_build(
                        dep_name, preset=ctx.preset, dist=ctx.dist,
                        force_clean=True, stream_output=ctx.show_buildlog)
                    if _build_ok:
                        print(f"[AUTO-DEPS] {dep_name} rebuilt successfully after sub-dep")
                except Exception:
                    pass

    return dep_name


def _apply_analysis_fix_patterns(spec: Path, spec_content: str, error_analysis: str) -> str | None:
    """Apply well-known fix patterns directly from the analysis text without a model call.
    
    Returns the new spec content if a pattern was applied, or None if no pattern matched.
    """
    lines = spec_content.split("\n")
    analysis_lower = error_analysis.lower()
    modified = False

    # Pattern: %setup → %autosetup in %prep section
    if "%autosetup" in analysis_lower and not any("%autosetup" in l for l in lines):
        for i, line in enumerate(lines):
            stripped = line.strip()
            if re.match(r'^%setup(?:$|[-\s])', stripped):
                lines[i] = line.replace(stripped, "%autosetup")
                modified = True
                break

    if modified:
        new_content = "\n".join(lines)
        show_diff(spec_content, new_content, spec)
        return new_content
    return None


def _run_build_guard(spec, manager, ai, full_context, error_prompt, ctx, program_start,
                     run_fix_loop_func):
    """Execute pbuild for a spec if fix_mode or update_version is set, otherwise skip.

    With ctx.from_log set, the initial build is skipped and that log file
    provides the build failure for the fix loop (verification builds still
    run).

    Returns enriched error_prompt (or original if gitexplorer wasn't triggered).
    """
    if ctx.fix_mode or ctx.update_version is not None:
        PACKAGE_FILTER = ctx.package_filter
        PROJECT_MODE = ctx.project_mode
        PRESET = ctx.preset
        _DIST = ctx.dist
        SHOW_BUILDLOG = ctx.show_buildlog

        if ctx.from_log:
            # --fix --from-log: the failure is described by an existing log
            # file (saved --build-log, a log from another machine, an OBS
            # build log). Skip the initial build and start the fix loop from
            # it; only the verification builds below run pbuild.
            package_name = spec.stem
            try:
                build_out = Path(ctx.from_log).read_text(encoding='utf-8', errors='replace')
            except OSError as exc:
                print(f"[ERROR] --from-log: cannot read {ctx.from_log}: {exc}")
                sys.exit(1)
            if not build_out.strip():
                print(f"[ERROR] --from-log: {ctx.from_log} is empty.")
                sys.exit(1)
            build_success = False
            print(f"[INFO] Taking the build failure from {ctx.from_log} "
                  f"({len(build_out)} bytes); skipping the initial build.")
        elif PACKAGE_FILTER:
            package_name = spec.stem
            print(f"[INFO] Building single package: {package_name}...")
            build_success, build_out = manager.run_project_build(package_name, preset=PRESET, dist=_DIST, stream_output=SHOW_BUILDLOG)
        elif PROJECT_MODE:
            package_name = spec.stem
            print(f"[INFO] Building {package_name} from project directory...")
            build_success, build_out = manager.run_project_build(package_name, preset=PRESET, dist=_DIST, stream_output=SHOW_BUILDLOG)
        else:
            print("[INFO] Single package mode (no _manifest found). Running orphan build...")
            build_success, build_out = manager.run_orphan_build(preset=PRESET, dist=_DIST, stream_output=SHOW_BUILDLOG)

        if not ctx.from_log:
            # The checks below retry or abort local builds — a log read from
            # disk must never trigger one.
            if not build_success and build_out:
                _fatal_reason = _fatal_pbuild_reason(build_out)
                if _fatal_reason and not manager.get_build_log(package_name=spec.stem)[0]:
                    # Credentials in oscrc keep the authenticated API base,
                    # but pbuild downloads anonymously anyway — give the
                    # server's /public interface one try per run before
                    # aborting. Once the switch succeeded, later packages
                    # build through it directly, so this never repeats.
                    _public_base = ("" if getattr(manager, "_public_api_retry_done", False)
                                    else _public_api_401_base(manager))
                    if not _public_base:
                        _abort_fatal_pbuild_error(_fatal_reason, ai=ai, manager=manager,
                                                  program_start=program_start)
                    setattr(manager, "_public_api_retry_done", True)
                    print(f"[RETRY] 401 on the authenticated base — retrying once via "
                          f"the anonymous interface {_public_base}.")
                    manager.obs_url = _public_base
                    if PACKAGE_FILTER or PROJECT_MODE:
                        build_success, build_out = manager.run_project_build(package_name, preset=PRESET, dist=_DIST, stream_output=SHOW_BUILDLOG)
                    else:
                        build_success, build_out = manager.run_orphan_build(preset=PRESET, dist=_DIST, stream_output=SHOW_BUILDLOG)
                    if build_success:
                        print(f"\n[OK] Build for {spec.name} succeeded via {_public_base}.")
                    elif _fatal_pbuild_reason(build_out) and not manager.get_build_log(package_name=spec.stem)[0]:
                        _abort_fatal_pbuild_error(_fatal_pbuild_reason(build_out), ai=ai,
                                                  manager=manager, program_start=program_start,
                                                  extra_note=f"The anonymous retry via {_public_base} "
                                                             "failed the same way — the project is "
                                                             "private or does not exist.")

            INCOMPLETE_SETUP_MSG = "It seems that there was an incomplete setup of /"
            if not build_success and INCOMPLETE_SETUP_MSG in build_out:
                print(f"[RETRY] Incomplete setup detected. Retrying with --clean...")
                if PACKAGE_FILTER or PROJECT_MODE:
                    build_success, build_out = manager.run_project_build(package_name, preset=PRESET, dist=_DIST, stream_output=SHOW_BUILDLOG, force_clean=True)
                else:
                    build_success, build_out = manager.run_orphan_build(preset=PRESET, dist=_DIST, stream_output=SHOW_BUILDLOG, force_clean=True)

            if not build_success:
                if not manager.build_phase_reached(package_name=spec.stem):
                    print(f"[RETRY] Build did not reach build phase. Retrying with --clean...")
                    if PACKAGE_FILTER or PROJECT_MODE:
                        build_success, build_out = manager.run_project_build(package_name, preset=PRESET, dist=_DIST, stream_output=SHOW_BUILDLOG, force_clean=True)
                    else:
                        build_success, build_out = manager.run_orphan_build(preset=PRESET, dist=_DIST, stream_output=SHOW_BUILDLOG, force_clean=True)
                    if build_success:
                        print(f"\n[OK] Build for {spec.name} succeeded after --clean retry.")
                    else:
                        print(f"[RETRY] Clean build also failed. Proceeding with fix mode.")

        if not build_success and build_out:
            error_prompt = _inject_gitexplorer_results(error_prompt, build_out)

        if build_success:
            print(f"\n[OK] Build for {spec.name} succeeded.")
        else:
            if ctx.from_log:
                print(f"\n[ERROR] {spec.name} failed according to {ctx.from_log}. Consulting {ai.model}...")
            else:
                print(f"\n[ERROR] Build for {spec.name} failed. Consulting {ai.model}...")
            if not ctx.fix_mode:
                _err_ctx = _extract_error_context(build_out)
                error_analysis = ai.analyze(error_prompt, f"{_err_ctx}\n\n{_sanitize_analysis_context(build_out)}" if _err_ctx else _sanitize_analysis_context(build_out), full_context, format_json=True, task="Analyzing build failure")
                print(f"\n{_color(AI_COLOR, '--- AI ERROR ANALYSIS ---')}\n{error_analysis}\n{_color(AI_COLOR, '-----------------------------')}\n")
                ai._write_analysis_file(error_analysis)

        if ctx.fix_mode and not build_success:
            pkg_name = package_name if 'package_name' in dir() else spec.stem

            # --auto-deps: auto-create missing dependency packages
            if build_out and ("unresolvable" in build_out.lower() or "nothing provides" in build_out.lower()):
                _depth = ctx.auto_deps if ctx.auto_deps > 0 else 999999
                _should_auto_dep = ctx.auto_deps > 0
                if ctx.interactive and ctx.auto_deps == 0:
                    from pbuild_ai.skills.unresolvable_skill import parse_unresolved_package_from_log
                    _missing = parse_unresolved_package_from_log(build_out)
                    if _missing and _missing.startswith('/'):
                        print(f"[AUTO-DEPS] '{_missing}' is a file path — the spec must "
                              f"require the providing package's NAME instead; not asking "
                              f"to create a package for a path.")
                        _missing = None
                    if _missing:
                        from pbuild_ai.tools import ask_yes_no_or_instruction
                        _ans, _hint = ask_yes_no_or_instruction(
                            f"[AUTO-DEPS] Package '{_missing}' does not appear to exist. "
                            f"Create it? [y/N or instructions for creating it] ")
                        # Free text means "yes, and here is how".
                        _should_auto_dep = _ans is not False
                        ctx.auto_deps_hint = _hint
                if _should_auto_dep:
                    _dep = _handle_auto_deps(build_out, WORKSPACE_DIR, pkg_name, ctx, remaining_depth=_depth)
                    if _dep:
                        print(f"[AUTO-DEPS] Dependency '{_dep}' created. Restarting build in project mode...")
                        if ctx.project_mode and not PROJECT_MODE:
                            _new_spec = Path(WORKSPACE_DIR) / pkg_name / f"{pkg_name}.spec"
                            if _new_spec.exists():
                                spec = _new_spec
                                print(f"[AUTO-DEPS] Updated spec path to {spec}")
                        if ctx.project_mode:
                            build_success, build_out = manager.run_project_build(pkg_name, preset=PRESET, dist=_DIST, stream_output=SHOW_BUILDLOG, force_clean=True)
                            if build_success:
                                print(f"\n[OK] Build for {spec.name} succeeded after creating dependency '{_dep}'.")

            if ctx.fix_mode and not build_success:
                if PROJECT_MODE or ctx.project_mode:
                    rebuild_func = lambda p, force_clean=False: manager.run_project_build(p, preset=PRESET, dist=_DIST, stream_output=SHOW_BUILDLOG, force_clean=force_clean)
                else:
                    rebuild_func = lambda p, force_clean=False: manager.run_orphan_build(preset=PRESET, dist=_DIST, stream_output=SHOW_BUILDLOG, force_clean=force_clean)
                run_fix_loop_func(spec, pkg_name, build_out, error_prompt, rebuild_func,
                                  exit_on_no_changes=True, initial_from_log=bool(ctx.from_log))

    return error_prompt


_SUBCOMMANDS = {
    "analyze": "--analyze", "fix": "--fix", "update": "--update",
    "generate": "--generate", "create": "--create", "modify": "--modify",
    "changelog": "--changelog",
}
_PROMPT_SUBCOMMANDS = ("generate", "create", "modify")


# Extra system-prompt section for fix rounds where the run_in_buildroot tool
# is offered — every attempt under --deep-analyze, or a single attempt when
# the AI asked for it with the [DEEP_ANALYZE] marker. The session itself is
# lazily started and wired per attempt by the fix loop.
BUILDROOT_GUIDE = """
You also have the run_in_buildroot tool: a shell inside the build environment
where this build just failed (source tree under ~/rpmbuild/BUILD/, spec and
patches under ~/rpmbuild/SOURCES/, all BuildRequires installed). The FIRST
call re-creates the environment and can take several minutes — use it when
the build log alone is not enough. Batch several probe commands into one
call. Quick re-test after %build ran: rpmbuild -bi --short-circuit
~/rpmbuild/SOURCES/<pkg>.spec (runs only %install and %files checking).
Check the environment with rpm -q, pkg-config --list-all, ldd, find. Files
you change in that shell are NOT part of the package — apply real fixes with
edit_file/write_file in the workspace."""


def _fix_system_prompt(fix_context, buildroot_guide=""):
    """System prompt for the fix-loop tool rounds — the single source for the
    first attempt and the per-attempt refresh (they used to be two copies)."""
    return f"""You are an RPM packager assistant. Fix build failures by using tools.

Use the available tools to make changes. Use read_file with the given path to read it locally. Do NOT use web_fetch to fetch spec files from any remote git hosting site (src.opensuse.org, src.fedoraproject.org, github.com, etc.).
When you need to inspect source files, use read_file_from_archive with the local source tarball. Do NOT use web_fetch to fetch source files from upstream websites.
Prefer edit_file for targeted changes — it replaces only the matching text and preserves all other lines. IMPORTANT: include enough surrounding lines so old_string matches ONLY ONE location.
IMPORTANT: write_file writes the ENTIRE file. You must include ALL lines.
PRESERVE EVERY LINE YOU ARE NOT CHANGING VERBATIM — do not add, remove, or modify anything beyond the specific fix.
Keep in mind that your changes need to be reviewed. So keep changes minimal unless stated otherwise: change only what the user's task (when given) or the concrete build failure requires — never unrelated potential issues.
Make all necessary changes now, then stop.
Make only ONE edit to each file. Do NOT rewrite or re-edit a file you have already modified in this session. Plan your change carefully, apply it once, then stop.
You may batch independent READ-ONLY calls (read_file, grep, read_file_from_archive, search_package, web_fetch) into ONE reply to save round trips; only wait for a result when the next call genuinely depends on it. The one-edit-per-file rule above still applies.
During tool rounds keep your text reply empty or one short sentence — the tool calls are the answer, not prose.
Note: only the last 2 tool-calling rounds are kept in context — older messages are pruned each round. Do not rely on history beyond the most recent exchange. If you need information you provided earlier, include it again in your current output.{buildroot_guide}

AGENTS.md instructions (follow these):
{fix_context}"""


def _apply_subcommand(argv, isdir=os.path.isdir):
    """Translate the command form ``pbuild-ai generate --prompt "..." [DIR]``
    into the option form ``pbuild-ai --generate "..." [DIR]``.

    Only the first argument is considered, and only when no directory of that
    name exists, so ``pbuild-ai fix`` still works for a workspace named
    'fix'. For generate/create/modify the prompt is taken from --prompt, or
    from the next positional argument. Returns ``(argv, command or None)``."""
    if not argv or argv[0] not in _SUBCOMMANDS or isdir(argv[0]):
        return argv, None
    cmd, rest = argv[0], list(argv[1:])
    flag = _SUBCOMMANDS[cmd]
    if any(a == flag or a.startswith(flag + "=") for a in rest):
        return rest, cmd
    if cmd not in _PROMPT_SUBCOMMANDS:
        return [flag] + rest, cmd
    for i, a in enumerate(rest):
        if a in ("--prompt", "-p") and i + 1 < len(rest):
            return rest[:i] + [flag, rest[i + 1]] + rest[i + 2:], cmd
        if a.startswith("--prompt="):
            return rest[:i] + [flag + "=" + a.split("=", 1)[1]] + rest[i + 1:], cmd
    if rest and not rest[0].startswith("-"):
        return [flag, rest[0]] + rest[1:], cmd
    # No prompt at all: argparse reports "--generate: expected one argument".
    return [flag] + rest, cmd


def _check_arg_conflicts(parser, args):
    """Validate argument conflicts and call parser.error() on violation."""
    if args.fix:
        _fix_conflicts = []
        if args.analyze:
            _fix_conflicts.append('--analyze')
        if args.changelog:
            _fix_conflicts.append('--changelog')
        if _fix_conflicts:
            parser.error(f"--fix cannot be used with: {', '.join(_fix_conflicts)}")
    _from_log = getattr(args, 'from_log', None)
    if _from_log:
        if not args.fix:
            parser.error("--from-log requires --fix")
        if args.update or args.update_only:
            parser.error("--from-log cannot be used with --update/--update-only")
        if not Path(_from_log).is_file():
            parser.error(f"--from-log: file not found: {_from_log}")
    if args.analyze:
        _analyze_conflicts = []
        if args.update or args.update_only:
            _analyze_conflicts.append('--update')
        if args.generate:
            _analyze_conflicts.append('--generate')
        if args.create:
            _analyze_conflicts.append('--create')
        if args.changelog:
            _analyze_conflicts.append('--changelog')
        if args.modify:
            _analyze_conflicts.append('--modify')
        if _analyze_conflicts:
            parser.error(f"--analyze cannot be used with: {', '.join(_analyze_conflicts)}")


def _ai_requested_abort(messages):
    """Return the reason the AI asked to abort, or None if it did not."""
    if not messages:
        return None
    text = " ".join(m.get("content", "") or "" for m in messages if m.get("role") == "assistant")
    match = ABORT_RE.search(text)
    if not match:
        return None
    return match.group(1).strip() or "aborted by AI"


def _check_update_hints(results, messages, spec_files, spec_originals, updated_packages, manager):
    """After an AI phase, check for [REBUILD: pkg] hints and cross-package spec edits.

    Returns True if the AI requested an abort via [ABORT: reason].
    """
    abort_reason = _ai_requested_abort(messages)
    if abort_reason:
        print(f"[ABORT] {abort_reason}")
        return True
    if messages:
        assistant_text = " ".join(m.get("content", "") or "" for m in messages if m.get("role") == "assistant")
        for m in re.finditer(r'\[REBUILD:\s*(\S+?)(?:\.spec)?\]', assistant_text):
            pkg = m.group(1)
            for spec in spec_files:
                if spec.stem == pkg:
                    if spec not in updated_packages:
                        updated_packages.add(spec)
                        print(f"[UPDATE] AI hinted rebuild for {spec.name}")
                    break
    for spec in spec_files:
        current = manager.read_file_safe(spec)
        original = spec_originals.get(spec)
        if original is not None and current != original and spec not in updated_packages:
            updated_packages.add(spec)
            print(f"[UPDATE] AI modified {spec.name} ({len(current)}b vs {len(original)}b original)")
    return False


def _norm_ws(text):
    """Collapse whitespace for a lossy containment comparison."""
    return re.sub(r'\s+', ' ', text or '').strip()


_PREFETCH_KEEP_KEYS = frozenset({
    "tag_name", "html_url", "name", "released_at",
    "target_commitish", "prerelease", "draft", "version", "info",
    "project_urls", "home_page", "releases_url", "url",
})


def _prefetch_summary(data):
    """Reduce a version-API JSON payload to the fields relevant for a version
    upgrade, dropping huge blobs (release assets, author metadata, archive
    bodies/descriptions, the giant PyPI ``releases`` map). Kept values are
    recursed so long strings are truncated and lists are capped."""
    if isinstance(data, dict):
        out = {}
        for _k, _v in data.items():
            if _k in _PREFETCH_KEEP_KEYS:
                out[_k] = _prefetch_summary(_v)
            elif isinstance(_v, dict) and ("version" in _v or "tag_name" in _v):
                out[_k] = _prefetch_summary(_v)
        return out
    if isinstance(data, list):
        return [_prefetch_summary(_x) for _x in data[:20]]
    if isinstance(data, str) and len(data) > 1200:
        return data[:1200] + "…"
    return data


def _agent_skill_blocks(agent_skills):
    """Render workspace agent-skill documents (.agents/skills/*.md and
    _agents/skills/*.md) as named
    context blocks, so the AI sees the same project skills a human would."""
    return "\n\n".join(
        f"--- Skill: {name} ---\n{content}"
        for name, content in agent_skills
    )


def _resolve_interactive(args, isatty=None):
    """--interactive / --non-interactive win; otherwise interactive when both
    stdin and stdout are a terminal (so piped or scheduled runs never block)."""
    if getattr(args, "non_interactive", False):
        return False
    if getattr(args, "interactive", None):
        return True
    if isatty is None:
        isatty = lambda: sys.stdin.isatty() and sys.stdout.isatty()
    try:
        return bool(isatty())
    except (AttributeError, ValueError):
        return False


def _resolve_ai_model(ai_model_arg=None, ai_server=None, env=None):
    """Pick the model name: --model, then AI_MODEL, then legacy OLLAMA_MODEL,
    else 'default' so the server auto-discovers the model it serves.

    A configured new-style server (--ai-server or AI_HOST) means the legacy
    OLLAMA_MODEL is not assumed to belong to it: a stale Ollama name would be
    rejected by that server (404 model_not_found), so auto-discovery wins."""
    if env is None:
        env = os.environ
    if ai_model_arg:
        return ai_model_arg
    if env.get("AI_MODEL"):
        return env["AI_MODEL"]
    if ai_server or env.get("AI_HOST"):
        return "default"
    return env.get("OLLAMA_MODEL") or "default"


def _pending_update(spec_text, committed_text, requested_version):
    """Detect a version update that was started but not committed yet.

    Returns ``(old_version, new_version)`` when the working-tree spec already
    carries a different Version than the committed spec and no other target
    version was requested, so a re-run can finish the remaining steps
    (changelog check, post-update scripts) instead of reporting "already at
    latest version". Returns None otherwise."""
    if not spec_text or not committed_text:
        return None
    new = re.search(r'^Version:\s*(\S+)', spec_text, re.M)
    old = re.search(r'^Version:\s*(\S+)', committed_text, re.M)
    if not new or not old or new.group(1) == old.group(1):
        return None
    if requested_version and requested_version != new.group(1):
        return None
    return old.group(1), new.group(1)


def _unique_script_refs(refs):
    """De-duplicate post-update script references by basename, preferring the
    explicit workspace-relative form (e.g. .agents/skills/foo.sh) over a bare
    name that is resolved via the search directories. Keeps first-seen order."""
    out = []
    idx = {}
    for ref in refs:
        base = Path(ref).name
        if base not in idx:
            idx[base] = len(out)
            out.append(ref)
        elif "/" in ref and "/" not in out[idx[base]]:
            out[idx[base]] = ref
    return out


_TOOL_SCRIPT_FAILURE_MARKERS = (
    "BLOCKED:",
    "Error: Script failed",
    "Error executing script",
    "requires a script_name",
    "is outside the workspace directory",
    "not found",
)


def _tool_script_failed_result(content):
    """Return True when a run_tool_script tool result signals failure."""
    content = str(content or "")
    return any(marker in content for marker in _TOOL_SCRIPT_FAILURE_MARKERS)


def _mandated_script_failed(results, post_scripts, messages=None):
    """Return the basename of a mandated post-update script whose execution
    failed, or None.

    AGENTS.md may require a post-version-change script (e.g. any ``*.sh``
    referenced by the workspace skill markdown under a "post-update" rule). If
    that script was actually invoked and its run returned an error, the update
    is incomplete and must ABORT regardless of what the model answered
    afterwards.

    Attribution is per tool call: only a ``run_tool_script`` call that named
    the mandated script (via ``script_name``) and then errored counts.  This
    avoids false aborts when the model first gasps a malformed call
    ("requires a script_name") and then succeeds on a correctly formed retry.
    """
    mandated = {Path(s).name for s in post_scripts}
    mandated.discard("")
    if not mandated:
        return None
    if messages:
        for _i, _m in enumerate(messages):
            if _m.get("role") != "assistant":
                continue
            for _tcs in _m.get("tool_calls") or []:
                _fn = _tcs.get("function") or {}
                if _fn.get("name") != "run_tool_script":
                    continue
                _args = _fn.get("arguments") or {}
                if isinstance(_args, str):
                    try:
                        _args = json.loads(_args) if _args else {}
                    except (json.JSONDecodeError, TypeError):
                        _args = {}
                _base = Path(_args.get("script_name", "") or "").name
                if _base not in mandated:
                    continue
                for _j in range(_i + 1, len(messages)):
                    _next = messages[_j]
                    if _next.get("role") == "tool" and _next.get("name") == "run_tool_script":
                        if _tool_script_failed_result(_next.get("content")):
                            return _base
                        break
    else:
        for _r in results or []:
            _r = str(_r)
            if _r.startswith("run_tool_script:") and ("Error:" in _r or "BLOCKED:" in _r):
                for _base in mandated:
                    if _base in _r:
                        return _base
    return None


def _new_package_description(ai, spec_text, context=None):
    """Short description of a new package for its first .changes entry,
    written by the AI; the spec %description when the AI gives nothing."""
    answer = ai.analyze(NEW_PACKAGE_DESCRIPTION_PROMPT, spec_text[:12000], context,
                        task="Describing new package")
    if sanitize_package_description(answer or ""):
        return answer
    print("[CHANGELOG] AI gave no description; using the spec %description.")
    return spec_description(spec_text)


def _changelog_prompt_for(author):
    """CHANGELOG_PROMPT plus the author line new entries must use."""
    if not author:
        return CHANGELOG_PROMPT
    return (CHANGELOG_PROMPT
            + f"- The header line of the new entry must name exactly this author: {author}\n")


def _extract_changelog_author(changes_text):
    """Return the author of the newest .changes entry (e.g. 'Name <email>')
    or None when the file has (no top entry yet or is) unparseable."""
    for line in (changes_text or '').splitlines():
        line = line.strip()
        if not line or line.startswith('---'):
            continue
        m = re.match(r'^Unknown:', line)
        if m:
            return None
        m = re.search(r'\s-\s+(.+?)\s*$', line)
        if m:
            return m.group(1).strip()
        return None
    return None


def _changelog_ai_round(ai, changes_path, old_version, new_version,
                        release_notes, email_author, manager, skill_manager=None,
                        release_url=None):
    """Let the AI write the text of the .changes entry for a version bump.

    The AI gets a short, single-purpose prompt (release notes + the current
    .changes head for style) and answers with the entry body only.
    pbuild-ai adds the separator, the real date and the author line and
    prepends the entry, so the AI can never alter or drop older entries in
    this step.  (Older entries can still be fixed with edit_file in the
    other modes.)  A non-existent .changes file skips the AI entirely — the
    deterministic path creates it.  An answer without any highlights while
    *release_notes* carry content is rejected so the caller falls back to
    the deterministic enriched entry instead of writing a bare version line.
    *release_url* guarantees a 'Release notes:' link in the entry.

    Returns True when the entry was added; False when the AI gave no usable
    body.  Never raises — on any failure the caller falls back to the
    deterministic enriched entry.
    """
    if not changes_path or not manager:
        return False
    if not changes_path.exists():
        return False
    _before = manager.read_file_safe(changes_path) or ""
    if has_changelog_version(_before, new_version):
        return False
    _notes = (release_notes or "").strip() or "(no upstream release notes available)"
    if len(_notes) > 8000:
        _notes = _notes[:8000] + "\n... (truncated) ..."
    # The .changes skill from skills/changelog_skill.py is authoritative for
    # the entry format and rules; always include it so the round follows the
    # same policy as the big update prompt.
    _system = (
        "You are pbuild-ai, an openSUSE package updater.\n"
        + CHANGELOG_BODY_PROMPT
        + f"\nThe entry is for version {new_version} (old version: {old_version}); "
        f"its first line must be '- Updated to version {new_version}'.\n"
        + CHANGELOG_PROMPT
    )
    _context = (
        f"Target version: {new_version} (old: {old_version})\n"
        "If the release notes below have sections for former releases between "
        "the old version and the target, give each of them its own "
        "'- Updated to version X' line with its highlights as '  * ' "
        "sub-bullets, newest first, per the skill rules above. Never add a "
        "version line without highlights from the notes, and never invent "
        "highlights. Never prefix sub-bullets with a version ('  * 1.2.3: ...').\n\n"
        + (f"Always include the sub-bullet '  * Release notes: {release_url}' "
           f"as the last sub-bullet of the '- Updated to version {new_version}' "
           "group; keep the URL on a single line.\n\n" if release_url else "")
        + "Upstream release notes (sections are labeled with the release "
        f"version):\n\n{_notes}\n\n"
        f"Current {changes_path.name} (head, for style only — do not repeat "
        f"it):\n\n{_before[:2500]}\n"
    )
    if skill_manager is not None:
        skill_manager.note_skill_used("changelog")
    try:
        _answer = ai.analyze(_system, _context, task="Writing changelog entry")
    except SystemExit:
        # This round is best-effort; an AI failure must not kill the run.
        _answer = ""
    _body = changelog_body_from_answer(_answer)
    if release_url:
        # The canonical single-line URL bullet is placed below; an
        # AI-written copy — possibly wrapped, which no exact-URL check can
        # recognize — must not remain as a duplicate.
        _body = strip_release_notes_bullets(_body)
    if not has_changelog_version("\n".join(_body), new_version):
        print(f"[CHANGELOG] AI gave no usable entry for {new_version}.")
        return False
    if set(changelog_versions("\n".join(_body))) & set(changelog_versions(_before)):
        print("[CHANGELOG] AI entry repeats versions of older entries; not used.")
        return False
    if (release_notes or "").strip() and not any(
            line.lstrip().startswith('*') for line in _body):
        print("[CHANGELOG] AI entry has no highlights despite release notes; "
              "using the deterministic entry instead.")
        return False
    _body = add_release_url_bullet(_body, release_url)
    _body.append("- Update generated using pbuild-ai")
    _entry = changelog_entry_header(email_author) + "\n" + "\n".join(_body) + "\n\n"
    show_diff(_before, _entry + _before, changes_path, prefix="[CHANGELOG]")
    changes_path.write_text(_entry + _before)
    return True


_SPEC_SECTIONS = ("%description", "%prep", "%build", "%install", "%files")


def _normalize_spec_style(text):
    """Spec text with purely stylistic differences removed: %{macro} vs
    %macro, whitespace, blank lines and an empty trailing %changelog."""
    text = re.sub(r'%\{(\w+)\}', r'%\1', text or '')
    lines = [re.sub(r'\s+', ' ', l).strip() for l in text.splitlines()]
    lines = [l for l in lines if l]
    while lines and lines[-1] == '%changelog':
        lines.pop()
    return lines


def _is_cosmetic_spec_change(old, new):
    """True when *new* differs from *old* only in style — such a rewrite
    cannot fix a build failure and must not count as a fix attempt."""
    return old != new and _normalize_spec_style(old) == _normalize_spec_style(new)


def _extract_rewritten_spec(text, current_spec):
    """Extract a full spec body the AI dumped as plain TEXT instead of tool calls.

    Last-resort recovery, used only when a phase produced zero tool calls but
    the assistant still returned prose.  Returns the validated candidate spec
    text (with the current spec's copyright header restored), or None when no
    reliable full spec could be derived.

    Validation guarantees: same Name:, a Version: tag, and every one of
    %description / %prep / %build / %install / %files is present.  A spec that
    swaps openSUSE macros for %{?dist} (a Fedora/RHEL restyle) is rejected, as
    is one that drops #!RemoteAsset lines the current spec relies on.
    """
    if not text or not current_spec:
        return None
    candidate = None
    # 1) Prefer the last fenced spec block (```spec / ```rpm / ```suse / bare ```).
    _fence_re = re.compile(r"^```(?:spec|rpm|rpm-spec|suse|suse-spec)?\s*$", re.M)
    for _m in _fence_re.finditer(text):
        _start = _m.end()
        _end = text.find("\n```", _start)
        if _end == -1:
            _end = len(text)
        _block = text[_start:_end].strip("\n")
        if "Name:" in _block and "%files" in _block:
            candidate = _block
    # 2) Bare 'Name:' block fallback (first Name: line through end of text).
    if candidate is None:
        _m = re.search(r"^Name:\s*\S+", text, re.M)
        if _m:
            candidate = text[_m.start():].strip("\n")
    if candidate is None:
        return None
    _lines = candidate.split("\n")
    while _lines and (not _lines[-1].strip() or _lines[-1].strip().startswith("```")):
        _lines.pop()
    candidate = "\n".join(_lines).rstrip("\n") + "\n"
    if candidate == current_spec:
        return None
    # The last non-empty line must look like a spec line, not prose commentary
    # ("This updates the version...") that would corrupt the spec if written.
    for _l in reversed(_lines):
        if _l.strip():
            _end = _l.strip()
            if not (_end.startswith("%") or _end.startswith("#")
                    or "/" in _end or ":" in _end):
                return None
            break
    _cur_name = re.search(r"^Name:\s*(\S+)", current_spec, re.M)
    _new_name = re.search(r"^Name:\s*(\S+)", candidate, re.M)
    if not _cur_name or not _new_name or _cur_name.group(1) != _new_name.group(1):
        return None
    if not re.search(r"^Version:\s*\S+", candidate, re.M):
        return None
    for _section in _SPEC_SECTIONS:
        if not re.search(r"^%s\b" % re.escape(_section), candidate, re.M):
            return None
    # Distro-restyle guard: %{?dist} is Fedora/RHEL style, not openSUSE.
    if re.search(r"%\{?\?dist\}", candidate):
        return None
    # Never drop #!RemoteAsset asset hints the current spec relies on.
    if "#!RemoteAsset:" in current_spec and "#!RemoteAsset:" not in candidate:
        return None
    # Restore the copyright header if the dump dropped it.
    if not candidate.lstrip().startswith("#"):
        _header = []
        for _line in current_spec.split("\n"):
            if _line.startswith("#"):
                _header.append(_line)
            elif not _line.strip() and _header:
                break
            elif _header:
                break
        if _header:
            candidate = "\n".join(_header) + "\n\n" + candidate
    return candidate if candidate != current_spec else None


# ==========================================
# Main Application Logic
# ==========================================
if __name__ == "__main__":
    import builtins as _builtins
    _original_print = _builtins.print
    def _flush_print(*args, **kwargs):
        kwargs.setdefault("flush", True)
        _original_print(*args, **kwargs)
    _builtins.print = _flush_print

    _orig_sys_exit = sys.exit
    def _exit(code=0):
        print(f"[EXIT] Exiting with code {code}.")
        _orig_sys_exit(code)
    sys.exit = _exit

    parser = argparse.ArgumentParser(
        description="RPM packager helper with AI-powered build-fix and version-update.\n"
                    "Main commands: --analyze, --fix, --update, --generate, --create, --modify\n"
                    "(also as first word: pbuild-ai generate --prompt \"...\" [WORKSPACE_DIR])",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("workspace_dir", nargs="?", default=None, help="Path to the workspace directory (optional with the command form, default: current directory)")
    parser.add_argument("package_name", nargs="?", default=None, help="Package name to focus on (only in project mode)")
    parser.add_argument("--analyze", "-a", action="store_true", help="Main command: analyze spec files and exit (default). Conflicts with --fix, --update, --generate, --changelog, --modify.")
    parser.add_argument("--version", action="store_true", help="Show version and exit")
    parser.add_argument("--fix", "-f", action="store_true", help="Main command: apply AI-suggested fixes to build failures and run test builds to verify")
    parser.add_argument("--update", "-u", action="store_true", help="Main command: update to latest upstream version (also enables --fix). Use --update=VERSION for a specific version.")
    parser.add_argument("--generate", "-g", default=None, help="Main command: generate a new package from scratch based on the given prompt (no test build)")
    parser.add_argument("--create", "-c", default=None, help="Main command: generate a new package from scratch with test build and AI fix loop")
    parser.add_argument("--modify", "-m", default=None, help="Main command: send a modification prompt + sources to AI, apply changes locally, then exit (no build)")
    parser.add_argument("--root", default=None, help="Root directory for pbuild (passed as --root to pbuild)")
    parser.add_argument("--show-buildlog", "-L", action="store_true", help="Show the pbuild build log output")
    parser.add_argument("--build-log", default=None, help="Write the full pbuild build log to this file")
    parser.add_argument("--from-log", default=None, metavar="FILE", help="With --fix: skip the initial build and take the build failure from this existing log file (e.g. a saved --build-log or an OBS build log); the fix loop's verification builds still run. Oversized logs are excerpted for the AI (errors + head + tail) and the full log is staged in the workspace as .pai.from-log.log for its grep/read_file tools")
    parser.add_argument("--shell-after-build", action="store_true", help="Open a shell in the build environment on failure for debugging")
    parser.add_argument("--vm-type", default=None, help="VM type for pbuild (e.g., kvm, qemu)")
    parser.add_argument("--vm-memory", default=None, help="VM memory for pbuild (e.g., 4096)")
    # Pre-process --update=VERSION and --update-only=VERSION into flag + --update-version=VERSION
    # to disallow the ambiguous space-separated --update VERSION syntax
    update_version_value = None
    for i, arg in enumerate(sys.argv[1:], 1):
        if arg.startswith("--update=") or arg.startswith("-u="):
            prefix = arg.split("=", 1)[0]
            update_version_value = arg.split("=", 1)[1]
            sys.argv[i] = f"{prefix}"
            sys.argv.insert(i + 1, f"--update-version={update_version_value}")
            break
    for i, arg in enumerate(sys.argv[1:], 1):
        if arg.startswith("--update-only="):
            update_version_value = arg.split("=", 1)[1]
            sys.argv[i] = "--update-only"
            sys.argv.insert(i + 1, f"--update-version={update_version_value}")
            break

    parser.add_argument("--update-only", action="store_true", help="Update sources to the latest upstream version, then exit (no test build). Use --update-only=VERSION for a specific version.")
    parser.add_argument("--update-version", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--preset", default=None, help="Preset name to pass to pbuild (e.g. tumbleweed)")
    parser.add_argument("--dist", default=None, help="Distribution to build for (passed as --dist to pbuild, alternative to --preset)")
    parser.add_argument("--obs", default=None, help="Obs API URL to build against (passed as --obs to pbuild, overrides the .osc checkout URL)")
    parser.add_argument("-M", "--flavor", default=None, metavar="FLAVOR", help="Build only the given flavor of the package source (passed as --buildflavor to pbuild)")
    parser.add_argument("--allow-tool-scripts", action="store_true", help="Allow execution of scripts from <workspace>/tool-scripts/")
    parser.add_argument("--debug", "-D", action="store_true", help="Print raw JSON responses from AI")
    parser.add_argument("--max-fix-attempts", type=int, default=10, help="Max fix retry attempts per package (default: 10, 0 = unlimited)")
    parser.add_argument("--max-ai-rounds", type=int, default=30, help="Max AI tool-call rounds per fix attempt (default: 30, 0 = unlimited). Controls how many times the AI can call tools within a single fix cycle.")
    parser.add_argument("--max-generate-rounds", type=int, default=200, help="Max AI tool-call rounds for --generate/--create (default: 200, 0 = unlimited). From half of them on, the AI is told to stop researching and write the spec file.")
    parser.add_argument("--auto-deps", nargs='?', const=10, type=int, default=0, help="Auto-create missing dependency packages (depth: %(const)d, 0=unlimited, default: disabled)")
    parser.add_argument("--try-build-first", action="store_true", help="Skip initial AI spec analysis; build first and only use AI if build fails")
    parser.add_argument("--deep-analyze", "-d", action="store_true", help="On build failure, give the AI the run_in_buildroot tool: an interactive shell in the failed build environment (VM/chroot) it can probe with batched commands while fixing")
    parser.add_argument("--prompt", "-p", default=None, help="Additional hint to include in all analysis prompts sent to AI")
    parser.add_argument("--fresh", action="store_true", help="Discard saved .pai.context and start fresh")
    _interactive_group = parser.add_mutually_exclusive_group()
    _interactive_group.add_argument("-i", "--interactive", action="store_true", default=None, help="Ask the user to select which changes to apply when AI proposes multiple tool calls, and for permission to run tool scripts (default when stdin and stdout are a terminal)")
    _interactive_group.add_argument("--non-interactive", action="store_true", help="Never ask the user anything, even when running in a terminal")
    parser.add_argument("--ai-server", default=None, help="AI server URL, OpenAI-compatible (overrides AI_HOST env var; legacy OLLAMA_HOST is also honored, default http://localhost:11434). The name stays primary; only when the server rejects a Host header that is a name is it replaced by the resolved IP (ipv4 first). AI_KEEP_HOST=1 disables that fallback")
    parser.add_argument("--model", "--ai-model", default=None, help="AI model name (overrides AI_MODEL env var; legacy OLLAMA_MODEL is also honored when no new-style server is configured via --ai-server or AI_HOST — with one set, the model is auto-discovered from that server). The default 'default' auto-discovers the model the server offers")
    parser.add_argument("--ai-timeout", type=int, default=None, help="Timeout in seconds for AI API requests (default: 900, overrides AI_TIMEOUT env var; legacy OLLAMA_TIMEOUT is also honored)")
    parser.add_argument("--ai-option", action="append", default=[], help="Pass a model parameter to AI (repeatable, e.g. --ai-option temperature=0.1 --ai-option num_ctx=8192). Thinking-capable models (e.g. qwen3.6) auto-default to thinking=true for tool-calling rounds so they emit tool calls; an explicit value here overrides that default. By default trust_tools=true is set so Ollama models that advertise only 'completion' (e.g. qwen3.8:27b-q4) can still receive tool-calling rounds; --ai-option trust_tools=false restores the strict advertised-capability gate. force_tools=true (default) requires a tool call in tool-calling rounds (finish tool, tool_choice=required, schema-constrained retry); force_tools=false falls back to a text nudge.")
    parser.add_argument("--show-thinking", action="store_true", help="Stream the AI's thinking live to the terminal while the response is generated, instead of waiting on a spinner. Works with thinking-capable models (e.g. qwen3.6); with other models the plain response is streamed as it is generated.")
    parser.add_argument("--thinking-level", choices=["auto", "off", "on", "low", "medium", "high"], default="auto", help="Control the model's reasoning/thinking output. auto (default): thinking on for tool-calling rounds of thinking-capable models. off: thinking disabled (faster rounds, less output; OpenAI servers get reasoning_effort=none). on: thinking enabled. low/medium/high: request that thinking budget where the server supports it (Ollama 'think' level, OpenAI reasoning_effort). An explicit --ai-option think=... always wins.")
    parser.add_argument("--email", default=None, help="Author for PACKAGE.changes entries ('Name <email>' or just the email). Defaults to the name/email stored in ~/.config/pbuild-ai/config; when unset, interactive runs ask (proposing values from osc, git and $EMAIL) and store the answer.")
    parser.add_argument("--changelog", action="store_true", help="Prepend a changelog entry for the current version, then exit")
    parser.add_argument("--skills-dir", action="append", default=[], help="Extra directory to load skill .py files from (repeatable). Combined with the built-in skills dir and ~/.config/pbuild-ai/skills/ if it exists.")
    clean_group = parser.add_mutually_exclusive_group()
    clean_group.add_argument("--clean", dest="do_clean", action="store_true",
                             default=False, help="Clean build artifacts before building")
    clean_group.add_argument("--no-clean", dest="do_clean", action="store_false",
                             help="Do not clean build artifacts (default)")
    _argv, _subcommand = _apply_subcommand(sys.argv[1:])
    args = parser.parse_args(_argv)
    if args.workspace_dir is None:
        if not _subcommand and not args.version:
            parser.error("the following arguments are required: workspace_dir")
        args.workspace_dir = "."
        # A new package must not be generated into e.g. the home directory.
        if (args.generate or args.create) and any(
                not e.startswith(".") for e in os.listdir(".")):
            parser.error("the current directory is not empty; give a (new) directory "
                         "for the package, e.g. pbuild-ai generate --prompt \"...\" mypkg")

    # --create is syntactic sugar for --generate --fix
    if args.create:
        args.generate = args.create
        args.fix = True

    if args.version:
        print(f"pbuild-ai version {__version__}")
        sys.exit(0)

    print(f"[PBUILD-AI] Version {__version__}")

    _check_arg_conflicts(parser, args)

    if not os.path.isdir(args.workspace_dir):
        if args.generate:
            os.makedirs(args.workspace_dir)
            print(f"[INFO] Created workspace directory {args.workspace_dir}")
        else:
            parser.error(f"workspace directory '{args.workspace_dir}' does not exist "
                         f"(to create a new package use: --generate \"PROMPT\" {args.workspace_dir})")

    ai_options = {}
    for opt in args.ai_option:
        if "=" not in opt:
            print(f"[WARN] Ignoring malformed --ai-option: {opt!r} (expected KEY=VALUE)")
            continue
        k, v = opt.split("=", 1)
        # Coerce common numeric / boolean values
        try:
            if '.' in v:
                v = float(v)
            else:
                v = int(v)
        except ValueError:
            vl = v.lower()
            if vl in ("true", "yes", "1"):
                v = True
            elif vl in ("false", "no", "0"):
                v = False
        ai_options[k] = v

    ctx = PbuildContext(
        workspace_dir=args.workspace_dir,
        root_dir=args.root,
        package_filter=args.package_name,
        fix_mode=args.fix or args.update,
        show_buildlog=args.show_buildlog,
        do_clean=args.do_clean,
        vm_type=args.vm_type,
        vm_memory=args.vm_memory,
        preset=args.preset,
        dist=args.dist,
        obs_url=args.obs,
        flavor=args.flavor,
        allow_tool_scripts=args.allow_tool_scripts,
        debug=args.debug,
        deep_analyze=args.deep_analyze,
        fix_attempts=args.max_fix_attempts,
        prompt_hint=args.prompt,
        update_version=args.update_version or "" if (args.update or args.update_only) else None,
        update_only=args.update_only,
        try_build_first=args.try_build_first,
        auto_deps=args.auto_deps if args.auto_deps else 0,
        modify_prompt=args.modify,
        generate_prompt=args.generate,
        ai_server=args.ai_server,
        ai_model_arg=args.model,
        ai_timeout=args.ai_timeout or int(os.environ.get("AI_TIMEOUT", os.environ.get("OLLAMA_TIMEOUT", "900"))),
        ai_options=ai_options,
        show_thinking=args.show_thinking,
        thinking_level=args.thinking_level,
        shell_after_build=args.shell_after_build,
        interactive=_resolve_interactive(args),
        email=args.email or "",
        analyze_mode=args.analyze,
        max_rounds=args.max_ai_rounds,
        max_generate_rounds=args.max_generate_rounds,
        build_log=args.build_log,
        from_log=args.from_log,
        program_start=time.time(),
    )

    # Local aliases for backward compatibility with remaining inline code
    WORKSPACE_DIR = ctx.workspace_dir
    PACKAGE_FILTER = ctx.package_filter
    PROJECT_MODE = (Path(WORKSPACE_DIR) / "_manifest").is_file()
    FIX_MODE = ctx.fix_mode
    SHOW_BUILDLOG = ctx.show_buildlog
    PRESET = ctx.preset
    DIST = ctx.dist
    OBS_URL = ctx.obs_url
    if PRESET and DIST:
        print(f"[INFO] Both --preset={PRESET} and --dist={DIST} given. Using --preset.")
        DIST = None
    DO_CLEAN = ctx.do_clean
    ALLOW_TOOL_SCRIPTS = ctx.allow_tool_scripts
    DEBUG = ctx.debug
    EMAIL = ctx.email
    DEEP_ANALYZE = ctx.deep_analyze
    ANALYZE_MODE = ctx.analyze_mode
    if ANALYZE_MODE:
        print("[INFO] Analyze mode (--analyze). Use --fix or --update to build.")
    FIX_ATTEMPTS = ctx.fix_attempts
    PROMPT_HINT = ctx.prompt_hint
    UPDATE_VERSION = ctx.update_version
    INTERACTIVE = ctx.interactive
    MODIFY_PROMPT = ctx.modify_prompt
    GENERATE_PROMPT = ctx.generate_prompt
    AI_SERVER = ctx.ai_server
    AI_MODEL_ARG = ctx.ai_model_arg
    ROOT_DIR = ctx.root_dir
    SKILLS_DIR = Path(__file__).parent / "skills"
    user_skills_dir = Path.home() / ".config" / "pbuild-ai" / "skills"
    skills_extra_dirs = list(args.skills_dir) if args.skills_dir else []
    if user_skills_dir.is_dir():
        skills_extra_dirs = [str(user_skills_dir)] + skills_extra_dirs

    Path(WORKSPACE_DIR).mkdir(exist_ok=True)
    ctx.project_mode = PROJECT_MODE

    context_file_path = Path(WORKSPACE_DIR) / ".pai.context"
    if args.fresh and context_file_path.exists():
        context_file_path.unlink()
        print("[INFO] Discarded saved .pai.context (--fresh).")

    manager = RpmSourceManager(WORKSPACE_DIR, do_clean=DO_CLEAN, vm_type=ctx.vm_type, vm_memory=ctx.vm_memory, shell_after_build=ctx.shell_after_build, preset=PRESET, root_dir=ROOT_DIR, build_log_path=ctx.build_log, obs_url=ctx.obs_url, flavor=ctx.flavor)
    skill_manager = SkillManager(SKILLS_DIR, extra_dirs=skills_extra_dirs)
    ctx.manager = manager
    ctx.skill_manager = skill_manager
    
    agents_md_content = manager.read_agents_md() or ""
    if agents_md_content:
        print(f"[INFO] AGENTS.md found. Using for AI context.")
    
    # Always include base skill content in the prompt
    base_skill_content = skill_manager.base_skill_content or ""
    if base_skill_content:
        full_context = f"{agents_md_content}\n\n--- Base Skill (OPENSUSE.md) ---\n{base_skill_content}"
    else:
        full_context = agents_md_content

    # Workspace agent skills (.agents/skills/*.md) are project rules, not
    # pbuild-ai skills. They are part of the "Additional context" every AI
    # round receives, so the model actually acts on them; the system prompts
    # still keep the mechanical update round from running their scripts.
    agent_skills = manager.read_agent_skills()
    for _skill_name, _skill_content in agent_skills:
        print(f"[SKILL LOADED] {_skill_name}.md (agent skill)")
        skill_manager.note_skill_used(_skill_name)
    agent_skills_text = _agent_skill_blocks(agent_skills)
    if agent_skills_text:
        full_context = f"{full_context}\n\n{agent_skills_text}"

    ai = LlmAnalyzer(host=AI_SERVER, model=_resolve_ai_model(AI_MODEL_ARG, AI_SERVER), debug=DEBUG, timeout=ctx.ai_timeout, options=ai_options, show_thinking=ctx.show_thinking, thinking_level=ctx.thinking_level)
    ai.manager = manager
    ctx.ai = ai
    ctx.full_context = full_context

    # Default prompts as fallback
    DEFAULT_SPEC_PROMPT = ctx.default_spec_prompt
    DEFAULT_ERROR_PROMPT = ctx.default_error_prompt
    
    def default_fix(content):
        return content # Does nothing if no skill matches

    # Define allowed tools (file operations within workspace + remote web fetching)
    TOOLS = build_tools_list(interactive=INTERACTIVE)
    ctx.tools = TOOLS

    def apply_build_order(spec_files):
        """Always parse AGENTS.md for build order hints, reorder spec_files, and skip unwanted packages."""
        agents = manager.read_agents_md()
        if not agents and not PACKAGE_FILTER:
            return
        scripts_dir = Path(WORKSPACE_DIR) / "tool-scripts"
        if not scripts_dir.is_dir():
            scripts_dir = Path(WORKSPACE_DIR)  # fallback: just need an existing dir for parsing

        # When a specific package is requested on CLI, prioritize it over AGENTS.md build order
        if PACKAGE_FILTER:
            for i, s in enumerate(spec_files):
                if s.stem == PACKAGE_FILTER:
                    spec_files.insert(0, spec_files.pop(i))
                    break
            # Still apply skip_pkgs (AGENTS.md skip rules) — the requested package is excluded anyway
            _, _, skip_pkgs = parse_agents_md_scripts(agents or "", scripts_dir)
            if skip_pkgs:
                effective_skip = [p for p in skip_pkgs if p != PACKAGE_FILTER]
                if effective_skip != skip_pkgs:
                    print(f"[INFO] Package '{PACKAGE_FILTER}' explicitly requested, ignoring skip rule for it.")
                skipped = [s for s in spec_files if s.stem in effective_skip]
                if skipped:
                    print(f"[INFO] Skipping packages (per AGENTS.md): {', '.join(s.stem for s in skipped)}")
                spec_files[:] = [s for s in spec_files if s.stem not in effective_skip]
            return  # Skip AGENTS.md build order reordering when a specific package is requested

        _, build_order_hints, skip_pkgs = parse_agents_md_scripts(agents, scripts_dir)

        # Filter out skipped packages
        if skip_pkgs:
            skipped = [s for s in spec_files if s.stem in skip_pkgs]
            if skipped:
                print(f"[INFO] Skipping packages (per AGENTS.md): {', '.join(s.stem for s in skipped)}")
            spec_files[:] = [s for s in spec_files if s.stem not in skip_pkgs]

        # Apply build order hints to remaining specs
        if build_order_hints:
            print(f"[INFO] AGENTS.md build order hint: {', '.join(build_order_hints)}")
            hinted = [p for p in build_order_hints if any(s.stem == p for s in spec_files)]
            remaining = [s for s in spec_files if s.stem not in build_order_hints]
            reordered = []
            for pkg_name in hinted:
                for s in list(spec_files):
                    if s.stem == pkg_name:
                        reordered.append(s)
                        break
            reordered.extend(remaining)
            spec_files[:] = reordered

    def run_prebuild_scripts(spec_files):
        """Execute pre-build scripts from tool-scripts/ directory (only if --allow-tool-scripts)."""
        if not ALLOW_TOOL_SCRIPTS:
            return
        
        scripts_dir = Path(WORKSPACE_DIR) / "tool-scripts"
        if not scripts_dir.is_dir():
            if not any((Path(WORKSPACE_DIR) / _d).is_dir() for _d in ("skills", ".agents/skills", "_agents/skills")):
                print("[INFO] --allow-tool-scripts set but no tool-scripts/ directory found.")
            return

        # Make all scripts executable
        for script in scripts_dir.iterdir():
            if script.is_file():
                script.chmod(script.stat().st_mode | 0o111)
        
        # Parse AGENTS.md for startup script hints
        agents = manager.read_agents_md()
        startup_scripts, _, _ = parse_agents_md_scripts(agents or "", scripts_dir)
        
        # If no startup scripts hinted, run all scripts in sorted order
        if not startup_scripts:
            startup_scripts = sorted(
                f.name for f in scripts_dir.iterdir() if f.is_file()
            )
        
        for script_name in startup_scripts:
            script_path = scripts_dir / script_name
            if not script_path.is_file():
                print(f"[WARN] startup script {script_name} not found in tool-scripts/")
                continue
            print(f"[PREBUILD] Executing {script_name}...")
            try:
                result = subprocess.run(
                    [str(script_path)],
                    capture_output=True, text=True, cwd=WORKSPACE_DIR
                )
                out = (result.stdout or "").strip()
                err = (result.stderr or "").strip()
                if out:
                    print(f"[PREBUILD] {script_name} stdout:\n{out}")
                if err:
                    print(f"[PREBUILD] {script_name} stderr:\n{err}")
                if result.returncode != 0:
                    print(f"[WARN] {script_name} exited with code {result.returncode}")
            except Exception as e:
                print(f"[WARN] Failed to execute {script_name}: {e}")

    def _is_safe_url(url):
        return is_safe_url(url)

    def _resolve_path(path_str, for_write=False):
        from utils import resolve_path as _rp
        return _rp(path_str, WORKSPACE_DIR, for_write=for_write)


    def export_deep_fix_patch(workspace_dir, spec, package_stem):
        """Create a patch from workspace changes and add it to the spec file."""
        patch_name = f"{package_stem}-deep-fix.patch"
        patch_path = Path(workspace_dir) / patch_name
        patch_content = None

        try:
            r = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"],
                               cwd=workspace_dir, capture_output=True, text=True, timeout=10)
            if r.returncode == 0:
                r2 = subprocess.run(["git", "diff"],
                                    cwd=workspace_dir, capture_output=True, text=True, timeout=30)
                if r2.stdout.strip():
                    patch_content = r2.stdout
                else:
                    r3 = subprocess.run(["git", "diff", "--staged"],
                                        cwd=workspace_dir, capture_output=True, text=True, timeout=30)
                    if r3.stdout.strip():
                        patch_content = r3.stdout
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass

        if not patch_content:
            print("[PATCH] No git diff available. Skipping patch export.")
            return

        patch_path.write_text(patch_content)
        print(f"[PATCH] Exported changes to {patch_name} ({len(patch_content)} bytes)")

        spec_content = spec.read_text(encoding='utf-8')
        if f"Patch0: {patch_name}" in spec_content or f"Patch: {patch_name}" in spec_content:
            print("[PATCH] Patch already referenced in spec. Skipping spec update.")
            return

        lines = spec_content.split('\n')
        patch_num = 0
        for line in lines:
            m = re.match(r'^Patch(\d+):', line)
            if m:
                n = int(m.group(1))
                if n >= patch_num:
                    patch_num = n + 1
            elif re.match(r'^Patch:\s', line):
                if 0 >= patch_num:
                    patch_num = 1

        patch_ref = f"Patch{patch_num}: {patch_name}"

        insert_pos = None
        for i, line in enumerate(lines):
            if line.strip().startswith(('Source', 'Patch')):
                insert_pos = i + 1
            elif line.strip().startswith('%description'):
                if insert_pos is not None:
                    break

        if insert_pos is None:
            insert_pos = len(lines)
        lines.insert(insert_pos, patch_ref)

        setup_line = None
        for i, line in enumerate(lines):
            if line.strip().startswith('%setup'):
                setup_line = i
                break

        if setup_line is not None:
            lines.insert(setup_line + 1, f'%patch{patch_num} -p1')

        write_with_diff(spec, '\n'.join(lines), prefix="[PATCH]")
        print(f"[PATCH] Added {patch_ref} and %patch{patch_num} -p1 to spec.")

    def relocate_patches(tool_results, spec):
        """Move written .patch files to the spec's directory and update the spec to apply them."""
        for result in tool_results:
            if not (result.startswith("write_file: OK: Wrote ") or result.startswith("OK: Wrote ")) or not result.endswith(".patch"):
                continue
            rel_path = result[len("OK: Wrote "):]
            src = _resolve_path(rel_path)
            if not src or not src.exists():
                continue
            dst = spec.parent / src.name
            if src != dst:
                shutil.move(str(src), str(dst))
                print(f"[PATCH] Moved {rel_path} to {dst.relative_to(Path(WORKSPACE_DIR))}")
            patch_name = dst.name
            spec_content = spec.read_text(encoding='utf-8')
            patch_num = 0
            for line in spec_content.split('\n'):
                m = re.match(r'^Patch(\d+):', line)
                if m:
                    n = int(m.group(1))
                    if n >= patch_num:
                        patch_num = n + 1
            patch_ref = f"Patch{patch_num}: {patch_name}"
            if patch_ref in spec_content:
                print(f"[PATCH] {patch_ref} already in spec.")
                return
            lines = spec_content.split('\n')
            insert_pos = None
            for i, line in enumerate(lines):
                if line.strip().startswith(('Source', 'Patch')):
                    insert_pos = i + 1
                elif line.strip().startswith('%description'):
                    if insert_pos is not None:
                        break
            if insert_pos is None:
                insert_pos = len(lines)
            lines.insert(insert_pos, patch_ref)
            for i, line in enumerate(lines):
                if line.strip().startswith('%setup'):
                    lines.insert(i + 1, f'%patch{patch_num} -p1')
                    break
            write_with_diff(spec, '\n'.join(lines), prefix="[PATCH]")
            print(f"[PATCH] Added {patch_ref} and %patch{patch_num} -p1 to spec.")
            break  # only handle first patch per round

    def build_suggested_dependency(analysis, spec_files, manager, ai, full_context):
        """If AI suggests building another package first, build it and return True."""
        spec_map = {s.stem: s for s in spec_files}
        lower = analysis.lower()
        patterns = [
            r'(?:first\s+build|build\s+.*?first|need\s+to\s+build|before\s+building|prerequisite|depends?\s+on)\s+[`\']?([\w][\w\-\.\+]*)',
            r'([\w][\w\-\.\+]*)\s+(?:needs?\s+to\s+be\s+built|must\s+be\s+built|should\s+be\s+built)\s+first',
        ]
        for pat in patterns:
            for m in re.finditer(pat, lower):
                suggested = m.group(1)
                if suggested in spec_map:
                    print(f"\n[DEP] AI suggests building '{suggested}' first. Building it now...")
                    dep_spec = spec_map[suggested]
                    dep_skills = skill_manager.get_skills_for(dep_spec.name, manager.read_file_safe(dep_spec))
                    if dep_skills:
                        dep_prompt_parts = [getattr(s, 'AI_SPEC_PROMPT', '') for s in dep_skills if getattr(s, 'AI_SPEC_PROMPT', '')]
                        dep_prompt = "\n\n".join(dep_prompt_parts) if dep_prompt_parts else DEFAULT_SPEC_PROMPT
                    else:
                        dep_prompt = DEFAULT_SPEC_PROMPT
                    dep_spec_analysis = ai.analyze(dep_prompt, manager.read_file_safe(dep_spec), full_context, task="Analyzing dependency spec")
                    print(f"-> AI({ai.model}) says about {dep_spec.name}:\n{dep_spec_analysis}\n")
                    dep_success, dep_out = manager.run_project_build(suggested, preset=PRESET, dist=DIST, stream_output=SHOW_BUILDLOG)
                    if dep_success:
                        print(f"[DEP] '{suggested}' built successfully. Continuing with current package.")
                        return True
                    else:
                        print(f"[DEP WARN] '{suggested}' build also failed. Trying to continue with current package anyway.")
                        return False
        return False

    # Workspace packages already fixed because their binaries broke another
    # package's build root; a second failure of the same package aborts.
    _buildroot_fixed = set()

    def _buildroot_install_failure(spec, current_build_out, rebuild_func):
        """Handle rpm install failures in the build root of *spec*.

        Packages of other sources are not the fault of *spec*: in orphan mode
        (or when the packages are not part of the workspace) report and abort,
        in project mode fix the owning workspace packages first. Returns None
        when not applicable, else the (success, output) of the rebuild."""
        _names, _lines = parse_buildroot_install_failures(current_build_out)
        if not _names:
            # pbuild output may only summarize the failure; rpm's errors are in the log.
            _has_log, _log = manager.get_build_log(package_name=spec.stem)
            if _has_log:
                _names, _lines = parse_buildroot_install_failures(_log)
        _own = spec_binary_packages(manager.read_file_safe(spec))
        _foreign = [n for n in _names if n not in _own]
        if not _foreign:
            return None
        _owners = []
        if PROJECT_MODE or ctx.project_mode:
            for _s in manager.find_spec_files(project_mode=True):
                if _s == spec or _s.stem in _buildroot_fixed:
                    continue
                if spec_binary_packages(manager.read_file_safe(_s)) & set(_foreign):
                    _owners.append(_s)
        _details = "\n".join(_lines)
        if not _owners:
            print(f"\n[BUILDROOT] The build environment for {spec.stem} could not be set up: "
                  f"these packages fail to install: {', '.join(_foreign)}")
            for _l in _lines:
                print(f"[BUILDROOT]   {_l}")
            if PROJECT_MODE or ctx.project_mode:
                print(f"[BUILDROOT] This is a bug in those packages, not in {spec.name}, and they are "
                      f"not part of this workspace (or could not be fixed). Fix them first.")
            else:
                print(f"[BUILDROOT] This is a bug in those packages, not in {spec.name}. Orphan mode "
                      f"cannot change other packages — fix them first, or work in a project "
                      f"workspace that contains them.")
            ai.print_stats(manager, ctx.program_start, skill_manager)
            sys.exit(1)
        for _o in _owners:
            _buildroot_fixed.add(_o.stem)
            _broken_here = sorted(spec_binary_packages(manager.read_file_safe(_o)) & set(_foreign))
            print(f"\n[BUILDROOT] {', '.join(_broken_here)} from workspace package {_o.stem} fail to "
                  f"install into the build root of {spec.stem}. Fixing {_o.stem} first...")
            _ctx_text = (f"The binary packages {', '.join(_broken_here)} built from {_o.name} build fine, "
                         f"but rpm fails to install them into the build root of another package:\n"
                         f"{_details}\n\nFix {_o.name} so that its packages install cleanly.")
            run_fix_loop(_o, _o.stem, _ctx_text, DEFAULT_ERROR_PROMPT, rebuild_func)
        print(f"[BUILDROOT] Rebuilding {spec.stem}...")
        return rebuild_func(spec.stem)

    def _skill_build_error_fix(spec, current_build_out):
        """Let skills fix a known build error deterministically (e.g. a missing
        Python build backend). Returns True when the spec was changed."""
        _has_log, _log = manager.get_build_log(package_name=spec.stem)
        _text = (current_build_out or '') + ('\n' + _log if _has_log and _log else '')
        _spec_text = manager.read_file_safe(spec)
        for _s in skill_manager.get_skills_for(spec.name, _spec_text, prompt=_text):
            _hook = getattr(_s, 'fix_build_error', None)
            if not _hook:
                continue
            try:
                _new = _hook(spec, _spec_text, _text, print)
            except Exception as _e:
                print(f"[SKILL] {getattr(_s, 'SKILL_NAME', _s.__name__)} could not check the build error: {_e}")
                continue
            if _new and _new != _spec_text:
                show_diff(_spec_text, _new, spec)
                spec.write_text(_new)
                print(f"[FIX] {getattr(_s, 'SKILL_NAME', _s.__name__)} skill patched {spec.name}.")
                return True
        return False

    def run_fix_loop(spec, package_name, initial_build_out, error_prompt, rebuild_func, exit_on_no_changes=False, initial_from_log=False):
        """Shared fix loop: diagnose → apply tool changes → rebuild → repeat.

        initial_from_log marks initial_build_out as an externally provided
        --from-log failure description: on the first pass there is no local
        build behind it, so the no-build-log and environment-retry heuristics
        (which detect a local pbuild that died before writing a log) must not
        fire, and a stale local _build.* log must not replace the given text.
        """
        MAX_ATTEMPTS = FIX_ATTEMPTS if FIX_ATTEMPTS > 0 else 999999
        unlimited = FIX_ATTEMPTS == 0
        fix_attempt = 0
        current_build_out = initial_build_out
        messages = None
        build_success2 = False
        _latest_analysis = ""
        _ctx_file = Path(WORKSPACE_DIR) / ".pai.context"
        _prev_spec = ""
        _prev_diff_summary = ""
        _prev_error_context = ""
        _prev_error_analysis = ""
        _attempted_fixes = []
        import hashlib as _hashlib
        _initial_spec_hash = _hashlib.md5(manager.read_file_safe(spec).encode()).hexdigest()
        _spec_version_hashes = [(0, _initial_spec_hash)]
        # Shared anti-oscillation state, passed to every call_with_tools invocation
        # so version history and block state survive across fix attempts. Without
        # this, the model could re-write the ORIGINAL broken spec state on a later
        # attempt (e.g. resurrecting a removed BuildRequires) and never be stopped.
        _file_versions = {spec.name: [_initial_spec_hash]}
        _blocked_files = set()
        _build_skill_files = set()
        # True only for the first pass with a --from-log failure description.
        _external_log_pass = bool(initial_from_log)

        def _merge_build_skills(prompt, build_out):
            """Re-evaluate skills against build output and inject AI_ERROR_PROMPT from newly-matched skills."""
            if not build_out:
                return prompt
            # Also match CONTENT_PATTERN skills against the current spec content so
            # e.g. the python skill's AI_ERROR_PROMPT is re-injected on later fix
            # attempts even when the build log alone does not match.
            _skill_content = build_out
            try:
                _spec_content = manager.read_file_safe(spec)
                if _spec_content:
                    _skill_content = build_out + "\n\n--- spec ---\n" + _spec_content
            except Exception:
                pass
            _new_skills = skill_manager.get_skills_for(spec.name, _skill_content, prompt=MODIFY_PROMPT)
            for _s in _new_skills:
                _sf = getattr(_s, '__file__', None) or _s.__name__
                if _sf not in _build_skill_files:
                    _ep = getattr(_s, 'AI_ERROR_PROMPT', '')
                    if _ep and _ep.strip():
                        print(f"[SKILL] Build output matched skill: {_s.__name__} — injecting AI_ERROR_PROMPT")
                        prompt += "\n\n" + _ep.strip()
                        _build_skill_files.add(_sf)
            return prompt

        # Save conversation context on SIGINT/SIGTERM (Ctrl+C)
        def _interrupt_handler(signum, frame):
            if messages is not None and _ctx_file:
                try:
                    _ctx_file.write_text(json.dumps({
                        "version": 1,
                        "mode": "fix",
                        "spec_path": str(spec.relative_to(WORKSPACE_DIR)),
                        "package_name": package_name,
                        "messages": messages,
                        "timestamp": time.time(),
                        "interrupted": True,
                    }, indent=2))
                    print(f"\n[FIX] Saved conversation context to {_ctx_file.name} before interrupt.")
                except Exception:
                    pass
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            os._exit(130)

        _prev_sigint = signal.signal(signal.SIGINT, _interrupt_handler)
        _prev_sigterm = signal.signal(signal.SIGTERM, _interrupt_handler)

        def _build_attempted_fixes_context():
            if not _attempted_fixes:
                return ""
            lines = ["PREVIOUSLY ATTEMPTED FIXES (ALL FAILED — do NOT suggest these again):"]
            for _att, _diff, _err in _attempted_fixes:
                _diff_short = _diff.replace('\n', ' | ')[:500] if _diff else '(no diff)'
                _err_short = (_sanitize_analysis_context(_err or '')[:500] if _err else '').replace('\n', ' | ')
                lines.append(f"- Attempt {_att}: {_diff_short}")
                lines.append(f"  Result: {_err_short}")
            return "\n".join(lines) + "\n\n"

        # Load saved context (if any) for the same spec
        if _ctx_file.exists():
            try:
                _saved = json.loads(_ctx_file.read_text())
                if _saved.get("spec_path") == str(spec.relative_to(WORKSPACE_DIR)):
                    print(f"[FIX] Loaded saved context from {_ctx_file.name}")
                    messages = _saved.get("messages") or _saved.get("fix_messages", [])
                    if PROMPT_HINT:
                        messages.append({"role": "user", "content": task_focus_block(PROMPT_HINT)})
                else:
                    print(f"[FIX] Stale context (for {_saved.get('spec_path')}), discarding.")
                    _ctx_file.unlink()
            except Exception as e:
                print(f"[FIX] Corrupt context file: {e}")
                _ctx_file.unlink()
        elif PROMPT_HINT:
            print(f"[FIX] No saved context found, but --prompt will be included in the fix context.")
        _deep_retry_ok = False
        if DEEP_ANALYZE and initial_from_log:
            print("[DEEP ANALYZE] Skipped with --from-log: no local build "
                  "environment exists to investigate.")
        elif DEEP_ANALYZE:
            _fatal_reason = _fatal_pbuild_reason(current_build_out)
            if _fatal_reason and not manager.get_build_log(package_name=spec.stem)[0]:
                _abort_fatal_pbuild_error(_fatal_reason, ai=ai, manager=manager,
                                          program_start=ctx.program_start, skill_manager=skill_manager)
            if "unresolvable" in current_build_out.lower() or "nothing provides" in current_build_out.lower():
                print(f"\n[DEEP ANALYZE] Unresolvable dependencies in build output — build environment cannot be created. Skipping deep shell.")
            elif _is_environment_error(current_build_out):
                print(f"\n[DEEP ANALYZE] Build environment setup failure detected (stale build root). Retrying with --clean...")
                _retry_ok, _retry_out = rebuild_func(spec.stem, force_clean=True)
                if _retry_ok:
                    print(f"\n[OK] Build succeeded after --clean retry.")
                    _deep_retry_ok = True
                else:
                    print(f"[DEEP ANALYZE] Clean build also failed. Proceeding with fix loop.")
                    current_build_out = _retry_out
            else:
                print(f"\n[DEEP ANALYZE] Interactive investigation for {spec.stem} runs inside the fix loop: "
                      f"the AI gets the run_in_buildroot tool (a shell in the failed build environment).")
        _nolog_clean_retry_done = False
        while fix_attempt < MAX_ATTEMPTS:
            if _deep_retry_ok:
                break
            fix_attempt += 1
            _external_log = _external_log_pass
            _external_log_pass = False
            attempt_label = fix_attempt if not unlimited else "∞"
            print(f"\n[FIX MODE] Attempt {attempt_label}/{MAX_ATTEMPTS if not unlimited else '∞'} — Diagnosing build failure...")
            _br = None if _external_log else _buildroot_install_failure(spec, current_build_out, rebuild_func)
            if _br is not None:
                if _br[0]:
                    print(f"\n[OK] Build for {spec.name} succeeded after fixing its build root packages.")
                    build_success2 = True
                    break
                current_build_out = _br[1]
            if _skill_build_error_fix(spec, current_build_out):
                _ok, current_build_out = rebuild_func(spec.stem)
                if _ok:
                    print(f"\n[OK] Build for {spec.name} succeeded after the skill fix.")
                    build_success2 = True
                    break
                continue
            build_out_lower = current_build_out.lower()
            if _external_log:
                # --from-log pass: the provided log IS the diagnosis input.
                # A stale local _build.* log must not replace it, and the
                # no-local-log heuristics below do not apply to it.
                print("[DIAG] Analyzing the failure description from --from-log "
                      "(local build logs are ignored).")
                error_context, _staged_log = _prepare_external_log_context(current_build_out)
                if _staged_log and error_context != current_build_out:
                    print(f"[DIAG] Log too large to embed — the AI gets an excerpt; the full "
                          f"{len(current_build_out)} bytes are staged as {_staged_log} "
                          f"(greppable with the file tools).")
            elif "unresolvable" in build_out_lower or "nothing provides" in build_out_lower:
                print("[DIAG] Missing build dependencies detected.")
                error_context = current_build_out
            else:
                has_log, log_content = manager.get_build_log(package_name=spec.stem)
                if has_log:
                    print("[DIAG] Build log found. Analyzing...")
                    _err_ctx = _extract_error_context(log_content)
                    error_context = f"Build output:\n{current_build_out[:2000]}"
                    if _err_ctx:
                        error_context += f"\n\n{_err_ctx}"
                    error_context += f"\n\nBuild log:\n{log_content}"
                else:
                    print(f"[DIAG] Warning: {log_content}")
                    _fatal_reason = _fatal_pbuild_reason(current_build_out)
                    if _fatal_reason:
                        _abort_fatal_pbuild_error(_fatal_reason, ai=ai, manager=manager,
                                                  program_start=ctx.program_start, skill_manager=skill_manager)
                    # No log found — check unresolvable or env error in build output
                    if not PROJECT_MODE and not ("unresolvable" in build_out_lower or "nothing provides" in build_out_lower):
                        if _is_environment_error(current_build_out):
                            print(f"[DIAG] Infrastructure issue detected (no build log). Will retry.")
                        elif not _nolog_clean_retry_done:
                            _nolog_clean_retry_done = True
                            print(f"[DIAG] No build log — build phase likely never started. Retrying with --clean...")
                            _ok, current_build_out = rebuild_func(spec.stem, force_clean=True)
                            if _ok:
                                print(f"\n[OK] Build for {spec.name} succeeded after --clean retry.")
                                build_success2 = True
                                break
                            build_out_lower = current_build_out.lower()
                            print("[DIAG] Clean retry also failed. Re-diagnosing with its output...")
                            continue
                        else:
                            print("[DIAG] Still no build log after --clean retry — analyzing pbuild output instead.")
                    error_context = current_build_out
            _files_failure = any(p in build_out_lower for p in (
                "file not found", "unable to find", "unpackaged file",
                "directories not owned by a package",
            ))
            if _files_failure:
                _unpackaged_block = _extract_unpackaged_files(current_build_out)
                if _unpackaged_block:
                    error_context = _unpackaged_block + "\n\n" + error_context
                _spec_content_now = manager.read_file_safe(spec)
                _tarball_hint = _extract_source_tarball_hint(_spec_content_now, spec, WORKSPACE_DIR)
                if _tarball_hint:
                    error_context = _tarball_hint + error_context
            if error_context == _prev_error_context and _prev_error_analysis:
                print("[FIX] Error unchanged, reusing previous analysis.")
                error_analysis = _prev_error_analysis
            else:
                _fixes_ctx = _build_attempted_fixes_context()
                _spec_review = getattr(manager, '_spec_analysis', '')
                _current_spec_a = manager.read_file_safe(spec)
                _sanitized_error = _sanitize_analysis_context(error_context)
                _error_analysis_ctx = (
                    f"--- Initial spec review ---\n{_spec_review[:3000]}\n\n--- Current spec ---\n{_current_spec_a[:5000]}\n\n" + _fixes_ctx + _sanitized_error
                    if _spec_review else f"--- Current spec ---\n{_current_spec_a[:5000]}\n\n" + _fixes_ctx + _sanitized_error
                )
                error_prompt = _merge_build_skills(error_prompt, current_build_out)
                error_analysis = ai.analyze(error_prompt, _error_analysis_ctx, full_context, format_json=True, task="Analyzing build failure")
                _prev_error_context = error_context
                _prev_error_analysis = error_analysis
            _latest_analysis = error_analysis
            print(f"\n{_color(AI_COLOR, '--- AI ERROR ANALYSIS ---')}\n{error_analysis}\n{_color(AI_COLOR, '-----------------------------')}\n")
            ai._write_analysis_file(error_analysis)
            # Demote DEEP_ANALYZE for unpackaged-file-only errors (fix is trivial — just add files to %files)
            if "[DEEP_ANALYZE]" in error_analysis and _files_failure and not any(
                p in build_out_lower for p in ("file not found", "unable to find",
                                               "directories not owned by a package",
                                               "unresolvable", "nothing provides")
            ):
                print(f"[FIX] Unpackaged-files-only error — stripping [DEEP_ANALYZE] request (fix is straightforward: add all files to %files).")
                error_analysis = error_analysis.replace("[DEEP_ANALYZE]", "").strip()
                _latest_analysis = error_analysis
            # Demote DEEP_ANALYZE for %prep cd failures (fix is trivial — list_archive + correct dir name)
            _cd_failure = bool(re.search(r"cd:\s*\S+\s*:\s*No such file or directory", current_build_out)) and "%prep" in current_build_out
            if "[DEEP_ANALYZE]" in error_analysis and _cd_failure:
                print("[FIX] cd failure in %prep — stripping [DEEP_ANALYZE] (fix: list_archive to find actual dir name, then correct %setup -n).")
                error_analysis = error_analysis.replace("[DEEP_ANALYZE]", "").strip()
                _latest_analysis = error_analysis
            # Auto-trigger deep analysis if the AI requests it: instead of a
            # bespoke pre-loop shell, the fix tool loop of THIS attempt gets
            # the run_in_buildroot tool (batched commands, same session).
            _offer_buildroot = False
            if "[DEEP_ANALYZE]" in error_analysis and not DEEP_ANALYZE:
                if "unresolvable" in build_out_lower or "nothing provides" in build_out_lower:
                    print("\n[DEEP ANALYZE] AI requested deep analyze but build has unresolvable deps — environment cannot be created. Skipping.")
                    error_analysis = error_analysis.replace("[DEEP_ANALYZE]", "").strip()
                    _latest_analysis = error_analysis
                elif _is_environment_error(current_build_out):
                    print("\n[DEEP ANALYZE] AI requested deep analyze but build environment setup failed (stale build root). Skipping — will retry with --clean automatically.")
                    error_analysis = error_analysis.replace("[DEEP_ANALYZE]", "").strip()
                    _latest_analysis = error_analysis
                else:
                    print("\n[DEEP ANALYZE] AI requested interactive investigation — the fix tool loop gets the run_in_buildroot tool.")
                    _offer_buildroot = True
                    error_analysis = error_analysis.replace("[DEEP_ANALYZE]", "").strip()
                    _latest_analysis = error_analysis
            if "[DEEP_ANALYZE]" in error_analysis and DEEP_ANALYZE:
                # Deep mode always offers the run_in_buildroot tool in the
                # following tool loop, so the request marker is served.
                error_analysis = error_analysis.replace("[DEEP_ANALYZE]", "").strip()
                _latest_analysis = error_analysis
            if _is_environment_error(current_build_out) and not _external_log:
                print(f"[RETRY] Environment/VM issue detected. Retrying with --clean...")
                if PROJECT_MODE:
                    _retry_ok, _retry_out = manager.run_project_build(package_name, preset=PRESET, dist=DIST, stream_output=SHOW_BUILDLOG, force_clean=True)
                else:
                    _retry_ok, _retry_out = manager.run_orphan_build(preset=PRESET, dist=DIST, stream_output=SHOW_BUILDLOG, force_clean=True)
                if _retry_ok:
                    print(f"\n[OK] Build succeeded after --clean retry.")
                    build_success2 = True
                    break
                print(f"[RETRY] Clean build also failed. Re-analyzing with clean build output...")
                current_build_out = _retry_out
                continue
            if spec_files:
                build_suggested_dependency(error_analysis, spec_files, manager, ai, full_context)
            print("[FIX MODE] Applying suggested changes via tool calls...")
            spec_content = manager.read_file_safe(spec)
            fix_context = full_context or 'No AGENTS.md'
            if PROMPT_HINT:
                fix_context = f"{fix_context}\n\n{task_focus_block(PROMPT_HINT)}"
            # The run_in_buildroot session starts lazily on the first tool
            # call and is closed before the next rebuild — pbuild holds the
            # build root while its shell runs. Offered on every attempt with
            # --deep-analyze, or for a single attempt when the AI requested
            # it via the [DEEP_ANALYZE] marker.
            _br_runner = None
            _fix_tools = TOOLS
            _br_guide = BUILDROOT_GUIDE
            if ((_offer_buildroot or DEEP_ANALYZE) and not _external_log
                    and not ("unresolvable" in build_out_lower or "nothing provides" in build_out_lower)):
                _br_runner = BuildrootRunner(
                    lambda: manager.make_buildroot_session(package_name=spec.stem,
                                                           project_mode=PROJECT_MODE))
                _fix_tools = TOOLS + [RUN_IN_BUILDROOT_TOOL]
                _da_skill_prompt = (skill_manager.get_deep_analyze_prompt() or "").strip()
                if _da_skill_prompt:
                    _br_guide = f"{BUILDROOT_GUIDE}\n{_da_skill_prompt}"
            if messages is None:
                messages = [
                    {"role": "system", "content": _fix_system_prompt(
                        fix_context, _br_guide if _br_runner else "")},
                    {"role": "user", "content": f"""The build for {spec.name} failed.
Package: {package_name}
Spec file path: {spec.relative_to(WORKSPACE_DIR)}

Initial spec review (the root cause was identified here):
{getattr(manager, '_spec_analysis', '')[:3000]}

Error context:
{error_context[:6000]}

Error analysis (the specific fix was identified here):
{error_analysis[:3000]}

Current spec content (full file — use this, do NOT call read_file for the spec):
{spec_content}

Do NOT explain. Do NOT ask questions. Apply the fix using edit_file or write_file NOW.
IMPORTANT: Your edit_file/write_file calls must use the EXACT paths from your error analysis above — do not substitute different directories or files.
Prefer edit_file for targeted changes — it preserves all other lines.
IMPORTANT: write_file writes the ENTIRE file. Include EVERY line verbatim.
Keep changes minimal unless stated otherwise.
NOTE: If this is an 'Installed (but unpackaged) file(s) found:' error, EVERY file listed in the UNPACKAGED FILES section above MUST be added to the %files section. Do NOT skip any files — standard paths like /usr/share/info and /usr/share/man are NOT automatically handled."""}
                ]
            else:
                # Refresh system prompt (cross-mode compat: loaded from --modify or old --fix)
                if messages and messages[0].get("role") == "system":
                    messages[0] = {"role": "system", "content": _fix_system_prompt(
                        fix_context, _br_guide if _br_runner else "")}
                messages.append({"role": "assistant", "content": (error_analysis or "")[:2000]})
                messages.append({"role": "user", "content": f"""The previous fix attempt did not resolve the build for {package_name}. Here is what was changed:
{_prev_diff_summary}

Here is the new error context:

{error_context[:3000]}

--- Current spec content ---
{spec_content}

{_build_attempted_fixes_context()}Consult the skill rules (OPENSUSE.md / Build & Packaging Rules) in the system prompt for the exact fix pattern — the solution is almost certainly described there. Do NOT repeat any fix listed above — it already failed. Apply a DIFFERENT fix using write_file now."""})
                MAX_HISTORY = 40
                if len(messages) > MAX_HISTORY:
                    kept = [messages[0]] + messages[-(MAX_HISTORY - 1):]
                    # Strip read_file content from older tool messages, keep edit/write intact
                    for i in range(1, len(kept)):
                        if kept[i].get("role") == "tool" and kept[i].get("name") == "read_file":
                            content = kept[i].get("content", "")
                            if len(content) > 200:
                                kept[i]["content"] = content[:100] + f"\n... (truncated, {len(content)} bytes) ...\n" + content[-50:]
                    messages = kept
            try:
                tool_results = ai.call_with_tools(messages, _fix_tools, manager, WORKSPACE_DIR, ALLOW_TOOL_SCRIPTS, interactive=INTERACTIVE, max_rounds=ctx.max_rounds, task="Analyzing build failure", file_versions=_file_versions, blocked_files=_blocked_files, buildroot_runner=_br_runner)
            finally:
                if _br_runner is not None:
                    # Release the build root before any rebuild can start.
                    _br_runner.close()
            if _br_runner is not None and _br_runner.env_failure:
                print("[DEEP ANALYZE] run_in_buildroot: build environment setup failure "
                      "(stale build root). Retrying with --clean...")
                _retry_ok, _retry_out = rebuild_func(spec.stem, force_clean=True)
                if _retry_ok:
                    print(f"\n[OK] Build for {spec.name} succeeded after --clean retry.")
                    build_success2 = True
                    break
                print("[DEEP ANALYZE] Clean build also failed. Proceeding with fix loop.")
                current_build_out = _retry_out
                continue
            if isinstance(tool_results, str):
                print(f"[FIX ERROR] {tool_results}")
            elif tool_results:
                for r in tool_results:
                    if not r or r.endswith(": "):
                        continue
                    if r.startswith("read_file: ") and not r.startswith("read_file: Error"):
                        line_count = r.count('\n')
                        display = f"read_file: ({line_count} lines)"
                    elif r.startswith(("[Fetched ", "web_fetch: [Fetched ")):
                        display = r.split("\n", 1)[0]
                    elif r.startswith("list_files: "):
                        continue
                    else:
                        display = r[:500] + "..." if len(r) > 500 else r
                    print(f"[FIX] {display}")
                relocate_patches(tool_results, spec)
                if not any(r.startswith(("edit_file: OK: Edited", "write_file: OK: Wrote", "remove_file: OK: Removed", "rename_file: OK: Renamed")) for r in tool_results):
                    print("[FIX] Tool calls were all read-only. Trying rewrite from analysis instead...")
                    tool_results = None
            if not tool_results:
                    print("[FIX] No tool calls received. Asking AI to rewrite the spec file...")

                    def try_rewrite():
                        # Extract the explicit fix suggestion from the analysis
                        _fix_snippet = ""
                        _fix_match = re.search(r'\*\*Fix:\*\*\s*(.*?)(?:\n```|\n\n---|\Z)', error_analysis, re.DOTALL)
                        if _fix_match:
                            _fix_snippet = _fix_match.group(1).strip()
                        prompt = f"""The build for {spec.name} failed.

{_build_attempted_fixes_context()}Error (from analysis):
{error_analysis[:2000]}

Current spec (full file — use this, do NOT call read_file for the spec):
{spec_content}

The analysis identified the fix as:
{_fix_snippet or '(see error analysis above)'}

Apply this exact fix. Your output must be ONLY the complete raw spec file content.
- No markdown formatting
- No code fences
- No explanations, no introductory text, no summary
- Start with the first line of the spec (typically Name: or # or %)
- Output the COMPLETE spec, not just the changed parts
- Just raw spec content and nothing else
- Do NOT repeat any fix listed in the previously attempted fixes above — they all failed."""
                        result = ai.analyze("You are an RPM spec expert.", prompt, full_context, task="Analyzing spec")
                        if not result:
                            return None
                        extracted = extract_spec(result)
                        if extracted and len(extracted) > 50 and any(l.strip().startswith(("Name:", "Summary:", "BuildRequires:")) for l in extracted.split("\n")):
                            return extracted
                        if extracted and any(l.strip().startswith(("Name:", "%")) for l in extracted.split("\n")):
                            return extracted
                        print(f"[FIX] Spec output doesn't look like a spec file. Content preview: {extracted[:200].replace(chr(10), ' | ')}", flush=True)
                        return None

                    spec_fix = try_rewrite()
                    if spec_fix and _is_cosmetic_spec_change(spec_content, spec_fix + "\n"):
                        print("[FIX] Rewrite only changed style (macro braces, whitespace, "
                              "empty %changelog) — that cannot fix the build. Discarded.", flush=True)
                        spec_fix = None
                    if spec_fix:
                        show_diff(spec_content, spec_fix + "\n", spec)
                        try:
                            with open(spec, 'w', encoding='utf-8') as f:
                                f.write(spec_fix + "\n")
                            print(f"[FIX] Rewrote {spec.name} with the fix.", flush=True)
                        except Exception as ex:
                            print(f"[FIX] Failed to write spec: {ex}")
                            spec_fix = None

                    if not spec_fix:
                        print("[FIX] Spec rewrite failed. Parsing analysis for RPM tag changes...", flush=True)
                        rpm_tags = find_rpm_tags(error_analysis)
                        if rpm_tags:
                            print(f"[FIX] Found RPM tags in analysis: {rpm_tags}", flush=True)
                            spec_lines = spec_content.split("\n")
                            spec_lines, modified = apply_spec_insertions(spec_lines, rpm_tags)
                            if modified:
                                new_content = "\n".join(spec_lines)
                                show_diff(spec_content, new_content, spec)
                                with open(spec, 'w', encoding='utf-8') as f:
                                    f.write(new_content + "\n" if not new_content.endswith("\n") else new_content)
                                print(f"[FIX] Directly patched {spec.name} from analysis hints.", flush=True)
                                spec_fix = new_content
                            else:
                                print(f"[FIX] All tags already present in spec, no changes needed.", flush=True)
                        else:
                            print(f"[FIX] No RPM tags found in analysis. Analysis preview: {error_analysis[:300].replace(chr(10), ' | ')}", flush=True)

                    if not spec_fix:
                        _applied_direct = _apply_analysis_fix_patterns(spec, spec_content, error_analysis)
                        if _applied_direct:
                            print(f"[FIX] Applied fix patterns directly from analysis.", flush=True)
                            spec_fix = _applied_direct

                    if not spec_fix:
                        print("[FIX] Trying to parse change instructions from analysis...", flush=True)
                        spec_lines = spec_content.split("\n")
                        modified = False
                        lower_analysis = error_analysis.lower()
                        for m in re.finditer(r'(?:add|insert)\s*(?:line|tag|dependency)?\s*(?::)?\s*(BuildRequires|Requires|Recommends|Suggests|Supplements|Conflicts|Obsoletes|Provides)\s*:.+', lower_analysis):
                            full_line = m.group(0).strip()
                            tag, val = full_line.split(":", 1)
                            tag = tag.strip().title()
                            val = val.strip()
                            full_line = f"{tag}: {val}" if not val.startswith(":") else f"{tag}:{val}"
                            if full_line.strip() not in [l.strip() for l in spec_lines]:
                                spec_lines.insert(0, full_line)
                                modified = True
                                print(f"[FIX] From text instruction: {full_line}", flush=True)
                        if modified:
                            new_content = "\n".join(spec_lines)
                            show_diff(spec_content, new_content, spec)
                            with open(spec, 'w', encoding='utf-8') as f:
                                f.write(new_content + "\n" if not new_content.endswith("\n") else new_content)
                            print(f"[FIX] Patched {spec.name} from text instructions.", flush=True)

                    if not spec_fix:
                        print("[FIX] Could not apply any fix. Spec unchanged.", flush=True)

            current_spec = manager.read_file_safe(spec)
            changed = current_spec != spec_content
            if changed:
                diff_lines = list(difflib.unified_diff(
                    _prev_spec.splitlines(keepends=True),
                    current_spec.splitlines(keepends=True),
                    fromfile="before",
                    tofile="after",
                    lineterm=""
                ))
                # Keep max 20 lines of diff to avoid bloat
                _prev_diff_summary = "".join(diff_lines[:20])
                if len(diff_lines) > 20:
                    _prev_diff_summary += f"\n... ({len(diff_lines) - 20} more lines)"
                _prev_spec = current_spec
                # Record this fix attempt for anti-loop awareness
                _attempted_fixes.append((fix_attempt, _prev_diff_summary, (error_context or current_build_out or "")[:500]))
                # Circular spec detection: check if new spec matches a previous version
                _spec_hash = _hashlib.md5(current_spec.encode()).hexdigest()
                _match_count = sum(1 for _, h in _spec_version_hashes if h == _spec_hash)
                if _match_count > 0:
                    _prev_att = next(att for att, h in _spec_version_hashes if h == _spec_hash)
                    print(f"[FIX WARNING] Circular fix detected: spec content matches attempt {_prev_att}. The LLM is reverting a previous change.", flush=True)
                    if _match_count >= 2:
                        print(f"[FIX ERROR] Spec has cycled back to a previous version {_match_count} times. Aborting to prevent infinite loop.", flush=True)
                        ai.print_stats(manager, ctx.program_start, skill_manager)
                        sys.exit(1)
                _spec_version_hashes.append((fix_attempt, _spec_hash))
                # Keep the shared tool-loop version history in sync so the in-loop
                # anti-oscillation pre-filter also sees this attempt's state.
                _file_versions.setdefault(spec.name, []).append(_spec_hash)
            if not changed and not tool_results:
                if messages:
                    _ctx_file.write_text(json.dumps({"version": 1, "mode": "fix", "spec_path": str(spec.relative_to(WORKSPACE_DIR)), "package_name": package_name, "messages": messages, "spec_content": spec_content, "error_context": current_build_out, "error_analysis": _latest_analysis, "timestamp": time.time()}, indent=2))
                    print(f"[FIX] Saved conversation context to {_ctx_file.name} for restart.")
                print("[FIX ERROR] No source changes were made. Aborting rebuild.", flush=True)
                if exit_on_no_changes:
                    sys.exit(1)
                break

            if changed:
                # Ensure spec edits from rewrite paths are tracked too
                if str(spec.relative_to(WORKSPACE_DIR)) not in ai._changed_files:
                    ai._add_changed_file(str(spec))
                ai._write_tool_changes(
                    before_contents={str(spec.relative_to(WORKSPACE_DIR)): spec_content}
                )

            if changed and _is_comment_only_change(spec_content, current_spec):
                print("[INFO] Only comment/whitespace changes — skipping rebuild.")
                if _ctx_file.exists():
                    _ctx_file.unlink()
                break

            print("[FIX MODE] Re-building to verify...", flush=True)
            build_success2, build_out2 = rebuild_func(package_name)
            _build_out_lower = build_out2.lower() if build_out2 else ""
            if build_success2:
                print("[FIX MODE] Build was successful")
            elif "unresolvable" in _build_out_lower or "nothing provides" in _build_out_lower:
                print("[FIX MODE] Build was unresolvable")
            else:
                print("[FIX MODE] Build was failed")

            if build_success2:
                print(f"\n[OK] Fix verified: Build for {spec.name} succeeded after applying changes.")
                if DEEP_ANALYZE:
                    export_deep_fix_patch(WORKSPACE_DIR, spec, spec.stem)
                if _ctx_file.exists():
                    _ctx_file.unlink()
                    print(f"[FIX] Removed saved context ({_ctx_file.name}) after successful build.")
                break
            else:
                print(f"\n[WARN] Fix attempt {fix_attempt} still failing.")
                _fatal_reason = _fatal_pbuild_reason(build_out2)
                if _fatal_reason and not manager.get_build_log(package_name=package_name)[0]:
                    _abort_fatal_pbuild_error(_fatal_reason, ai=ai, manager=manager,
                                              program_start=ctx.program_start, skill_manager=skill_manager)
                if _is_environment_error(build_out2):
                    print(f"[RETRY] Environment/VM issue detected (attempt {fix_attempt}). Retrying with --clean...")
                    _retry_ok, _retry_out = rebuild_func(package_name, force_clean=True)
                    if _retry_ok:
                        print(f"\n[OK] Build succeeded after --clean retry.")
                        build_success2 = True
                        break
                    print(f"[RETRY] Clean build also failed. Falling through to re-analysis...")
                    build_out2 = _retry_out
                _fixes_ctx = _build_attempted_fixes_context()
                _current_spec_re = manager.read_file_safe(spec)
                error_prompt = _merge_build_skills(error_prompt, build_out2)
                error_analysis2 = ai.analyze(error_prompt, f"--- Current spec ---\n{_current_spec_re[:5000]}\n\n" + _fixes_ctx + _sanitize_analysis_context(build_out2), full_context, format_json=True, task="Analyzing build failure")
                _latest_analysis = error_analysis2
                print(f"\n{_color(AI_COLOR, f'--- AI ERROR ANALYSIS (attempt {fix_attempt}) ---')}\n{error_analysis2}\n{_color(AI_COLOR, '------------------------------------------')}\n")
                ai._write_analysis_file(error_analysis2)
                current_build_out = build_out2

        if not build_success2:
            if messages:
                _ctx_file.write_text(json.dumps({"version": 1, "mode": "fix", "spec_path": str(spec.relative_to(WORKSPACE_DIR)), "package_name": package_name, "messages": messages, "spec_content": spec_content, "error_context": current_build_out, "error_analysis": _latest_analysis, "timestamp": time.time()}, indent=2))
                print(f"[FIX] Saved conversation context to {_ctx_file.name} for restart.")
            label = MAX_ATTEMPTS if not unlimited else "unlimited"
            print(f"[FIX ERROR] All {label} fix attempts exhausted. Build still failing.")
            ai.print_stats(manager, ctx.program_start, skill_manager)
            sys.exit(1)

        return build_success2

    def run_project_fix_loop(spec_files, manager, ai, skill_manager, base_fc):
        """Run pbuild --abort-on-fail, detect failure, fix, and restart.
        Returns True if all packages built successfully.
        """
        spec_map = {s.stem: s for s in spec_files}
        max_attempts = 50
        last_failed_pkg = None

        for attempt in range(1, max_attempts + 1):
            print(f"\n[PROJECT BUILD] Full project build (attempt {attempt}/{max_attempts})...")
            all_success, all_out = manager.run_full_project_build(stream_output=SHOW_BUILDLOG, dist=DIST)
            if all_success:
                print("\n[OK] All packages built successfully.")
                return True

            if attempt >= max_attempts:
                print(f"\n[ERROR] All {max_attempts} full build attempts exhausted.")
                return False

            failed_pkg = parse_failed_package(all_out)
            if not failed_pkg or failed_pkg not in spec_map:
                fallback = None
                if last_failed_pkg and last_failed_pkg in spec_map:
                    fallback = last_failed_pkg
                    print(f"[PROJECT BUILD] Could not identify failed package from log. Trying previously fixed package '{fallback}'...")
                else:
                    candidates = [s.stem for s in spec_files]
                    if candidates:
                        fallback = candidates[0]
                        print(f"[PROJECT BUILD] Could not identify failed package from log. Trying '{fallback}'...")
                if fallback:
                    failed_pkg = fallback
                else:
                    print(f"\n[ERROR] Could not identify failing package. Build output:\n{all_out[:2000]}")
                    return False

            spec = spec_map[failed_pkg]
            last_failed_pkg = failed_pkg
            print(f"\n[PROJECT BUILD] Package '{failed_pkg}' failed. Running fix loop...")
            ai.reset_context()
            ai.reset_stats()

            skills = skill_manager.get_skills_for(spec.name, manager.read_file_safe(spec), prompt=MODIFY_PROMPT)
            if skills:
                for s in skills:
                    print(f"[INFO] Using skill profile: {s.__name__}")
                error_prompt_parts = []
                fix_funcs = []
                skill_ctx_parts = []
                for s in skills:
                    ep = getattr(s, 'AI_ERROR_PROMPT', '')
                    if ep:
                        error_prompt_parts.append(ep)
                    ff = getattr(s, 'fix_content', None)
                    if ff:
                        fix_funcs.append(ff)
                    sc = getattr(s, 'AI_SPEC_PROMPT', '')
                    if sc:
                        skill_ctx_parts.append(f"--- Skill: {s.__name__} ---\n{sc}")
                error_prompt = "\n\n".join(error_prompt_parts) if error_prompt_parts else DEFAULT_ERROR_PROMPT
                if fix_funcs:
                    def chained_fix(content):
                        for f in fix_funcs:
                            content = f(content)
                        return content
                    fix_func = chained_fix
                else:
                    fix_func = default_fix
                local_fc = f"{base_fc}\n\n" + "\n\n".join(skill_ctx_parts) if skill_ctx_parts else base_fc
            else:
                error_prompt = DEFAULT_ERROR_PROMPT
                fix_func = default_fix
                local_fc = base_fc

            if PROMPT_HINT:
                local_fc = f"{local_fc}\n\n{task_focus_block(PROMPT_HINT)}"

            # Enrich error_prompt with gitexplorer API results
            if all_out:
                error_prompt = _inject_gitexplorer_results(error_prompt, all_out)

            if not manager.build_phase_reached(package_name=failed_pkg):
                print(f"[PROJECT BUILD] Build did not reach build phase. Retrying {failed_pkg} with --clean...")
                build_ok, build_out2 = manager.run_project_build(failed_pkg, preset=PRESET, dist=DIST, stream_output=SHOW_BUILDLOG, force_clean=True)
                if build_ok:
                    print(f"\n[OK] {failed_pkg} succeeded after --clean retry.")
                    continue
                else:
                    all_out = build_out2
                    print(f"[PROJECT BUILD] Clean build also failed. Proceeding with fix loop.")

            if not run_fix_loop(spec, failed_pkg, all_out, error_prompt,
                lambda p, force_clean=False: manager.run_project_build(p, preset=PRESET, dist=DIST, stream_output=SHOW_BUILDLOG, force_clean=force_clean)):
                return False

        return True

    try:
        # Get project packages list (used for building with correct relative paths)
        packages = list_packages(WORKSPACE_DIR) if PROJECT_MODE else []

        spec_files = [f for f in find_spec_files(WORKSPACE_DIR, PROJECT_MODE) if manager._is_safe_path(f)]

        # For project mode, filter to only manifest packages; skip others
        if PROJECT_MODE and packages:
            spec_files = [s for s in spec_files if any(p[0] == s.stem for p in packages)]

        # Deduplicate by stem — each package built once
        seen_stems = set()
        deduped = []
        for s in spec_files:
            if s.stem not in seen_stems:
                seen_stems.add(s.stem)
                deduped.append(s)
        spec_files = deduped

        if not spec_files and not ctx.generate_prompt:
            print(f"[INFO] No .spec file found in {WORKSPACE_DIR}. To create a new package use "
                  f"--generate \"PROMPT\" (or --create \"PROMPT\" to also build it).")

        # Always parse AGENTS.md for build order hints (independent of --allow-tool-scripts)
        apply_build_order(spec_files)

        # When a specific package is requested on CLI, filter to only that package
        if PACKAGE_FILTER:
            spec_files = [s for s in spec_files if s.stem == PACKAGE_FILTER]
            if not spec_files:
                print(f"[ERROR] Package '{PACKAGE_FILTER}' not found in spec files.")
                sys.exit(1)

        # Execute pre-build scripts from tool-scripts/ (only with --allow-tool-scripts)
        if not PACKAGE_FILTER:
            run_prebuild_scripts(spec_files)
        ctx.spec_files = spec_files

        # --changelog mode: standalone changelog entry for current version
        if args.changelog:
            _email = resolve_changelog_author(EMAIL, INTERACTIVE) or "<Your Name> <your@email>"
            for _spec in spec_files:
                _spec_text = manager.read_file_safe(_spec)
                _v_match = re.search(r'^Version:\s*(\S+)', _spec_text, re.M)
                if not _v_match:
                    print(f"[CHANGELOG] Could not determine version from {_spec.name}, skipping.")
                    continue
                _changes_path = _spec.parent / (_spec.stem + '.changes')
                _description = None
                if is_new_package_changes(manager.read_file_safe(_changes_path) if _changes_path.exists() else ""):
                    _description = _new_package_description(ai, _spec_text, full_context)
                _version = _v_match.group(1)
                _changes_text = manager.read_file_safe(_changes_path) if _changes_path.exists() else ""
                _last = last_changelog_version(_changes_text) if _description is None else None
                if _last and not has_changelog_version(_changes_text, _version) \
                        and _parse_version(_last) < _parse_version(_version):
                    # Cover every upstream release since the last recorded
                    # one, as the --update-only version bump does.
                    print(f"[CHANGELOG] {_changes_path.name} ends at {_last}, collecting "
                          f"upstream release notes up to {_version}...")
                    _notes, _url = _upstream_release_notes(_spec_text, _last, _version,
                                                           _spec.parent,
                                                           extra_urls=_obs_origin_urls(manager))
                    _ok = _notes and _changelog_ai_round(
                        ai, _changes_path, _last, _version, _notes, _email, manager,
                        skill_manager=skill_manager, release_url=_url)
                    if not _ok:
                        write_changelog_entry(_changes_path, _last, _version, _email,
                                              release_notes=_notes, release_url=_url)
                    print(f"[CHANGELOG] Added entry for {_spec.stem} ({_last} -> {_version}).")
                elif write_changelog_entry(_changes_path, "", _version, _email,
                                           package_description=_description):
                    _kind = "initial entry" if _description is not None else "entry"
                    print(f"[CHANGELOG] Added {_kind} for {_spec.stem} ({_v_match.group(1)}).")
                else:
                    print(f"[CHANGELOG] Entry for {_spec.stem} ({_v_match.group(1)}) already exists, skipped.")
            sys.exit(0)

        # --generate mode: create a new package from scratch
        if ctx.generate_prompt:
            _generated = run_generate_mode(ctx)
            if not FIX_MODE:
                ai.print_stats(manager=manager, program_start=ctx.program_start, skill_manager=skill_manager)
                sys.exit(0 if _generated else 1)
            if not _generated:
                print("[ERROR] --generate did not create a .spec file — there is nothing to build.")
                ai.print_stats(manager=manager, program_start=ctx.program_start, skill_manager=skill_manager)
                sys.exit(1)
            # Re-scan for spec files created by generate mode before entering fix phase
            spec_files = [f for f in find_spec_files(WORKSPACE_DIR, PROJECT_MODE) if manager._is_safe_path(f)]
            ctx.spec_files = spec_files

        # --modify mode: hand sources + prompt to AI, apply changes locally
        modify_ai_calls = 0
        modify_ai_time = 0.0
        if ctx.modify_prompt:
            run_modify_mode(ctx)
            modify_ai_calls = ai.ai_calls
            modify_ai_time = ai.ai_time
            if not FIX_MODE:
                ai.print_stats(manager=manager, program_start=ctx.program_start, skill_manager=skill_manager)
                sys.exit(0)  # --modify without --fix: only modifies sources, does not build

        # A version bump that is not committed yet (e.g. an earlier --update
        # that stopped half-way, or a manual edit) must also be in _service,
        # otherwise the services fetch the old sources and the build fails.
        if FIX_MODE or UPDATE_VERSION is not None:
            for _spec in spec_files:
                _pending_svc = _pending_update(manager.read_file_safe(_spec),
                                               manager.read_committed_file(_spec), "")
                if _pending_svc:
                    sync_service_version(_spec, *_pending_svc)

        # Phase 1: Update pass — update all packages first without building
        updated_packages = set()
        if UPDATE_VERSION is not None:
            base_full_context = full_context
            # Configured/confirmed author wins; only when nothing is known
            # is the author of the previous .changes entry reused.
            _configured_author = resolve_changelog_author(EMAIL, INTERACTIVE)
            email_author = _configured_author or "<Your Name> <your@email>"
            spec_originals = {spec: manager.read_file_safe(spec) for spec in spec_files}
            for spec in spec_files:
                ai.reset_context()
                ai.reset_stats()

                skills = skill_manager.get_skills_for(spec.name, manager.read_file_safe(spec), prompt=MODIFY_PROMPT)
                if skills:
                    for s in skills:
                        print(f"[INFO] Using skill profile: {s.__name__}")
                    skill_ctx_parts = []
                    for s in skills:
                        skill_ctx = getattr(s, 'AI_SPEC_PROMPT', '')
                        if skill_ctx:
                            skill_ctx_parts.append(f"--- Skill: {s.__name__} ---\n{skill_ctx}")
                    if skill_ctx_parts:
                        full_context = f"{base_full_context}\n\n" + "\n\n".join(skill_ctx_parts)
                else:
                    print("[INFO] No specific skill found. Using default profile.")

                messages = []
                spec_before_update = manager.read_file_safe(spec)
                if spec in updated_packages:
                    current = manager.read_file_safe(spec)
                    if current == spec_originals.get(spec):
                        print(f"[UPDATE] {spec.name} hinted for rebuild (no source changes).")
                        continue
                    print(f"[UPDATE] {spec.name} already updated by AI. Skipping AI phase...")
                    spec_before_update = spec_originals[spec]
                    target_version = UPDATE_VERSION
                    for line in current.split('\n'):
                        m = re.match(r'^Version:\s*(\S+)', line)
                        if m:
                            target_version = m.group(1)
                            break
                    if not target_version:
                        target_version = 'latest'
                    _changes_file = spec.parent / (spec.stem + '.changes')
                    _changes_before = manager.read_file_safe(_changes_file) if _changes_file.exists() else None
                else:
                    target_version = UPDATE_VERSION
                    _changes_before = None
                    _committed_spec = manager.read_committed_file(spec)
                    _pending = _pending_update(spec_before_update, _committed_spec, UPDATE_VERSION)
                    if _pending:
                        # Continue from the committed state: the version bump is
                        # kept, the remaining steps (changelog check, post-update
                        # scripts) run against the committed old version.
                        print(f"[UPDATE] {spec.name}: unfinished update {_pending[0]} -> {_pending[1]} "
                              f"found (not committed yet). Continuing with the remaining steps.")
                        spec_before_update = _committed_spec
                        target_version = _pending[1]
                        _changes_file = spec.parent / (spec.stem + '.changes')
                        _changes_before = manager.read_committed_file(_changes_file)
                # Skills record the old source state (e.g. pyproject.toml)
                # before the update replaces the archive.
                _skill_snapshots = {}
                for _s in skills or []:
                    if hasattr(_s, 'snapshot') and hasattr(_s, 'update_spec'):
                        try:
                            _skill_snapshots[_s] = _s.snapshot(spec, spec_before_update)
                        except Exception as _e:
                            print(f"[UPDATE] Skill {getattr(_s, 'SKILL_NAME', _s.__name__)} "
                                  f"snapshot failed: {_e}")
                _release_notes = ""
                _release_url = ""
                _forge_hint = ""
                _prefetched_context = ""
                # Needed with and without --update-version (update prompt).
                _current_v_match = re.search(r'^Version:\s*(\S+)', spec_before_update, re.M)
                _current_version = _current_v_match.group(1) if _current_v_match else None
                # Pre-check: try version APIs before involving AI
                if not target_version:
                    print(f"\n[UPDATE] Researching latest upstream version for {spec.name}...")
                    spec_content = manager.read_file_safe(spec)
                    _source_url = None
                    for _line in spec_content.split('\n'):
                        _m = re.match(r'^Source\d*:\s*(.+)', _line, re.I)
                        if _m:
                            _source_url = _m.group(1).strip()
                            break
                    if not _source_url or '://' not in _source_url:
                        # 'Source: %{name}-%{version}.tar.gz' has no host; the
                        # URL: tag names the upstream project for the API checks.
                        _url_m = re.search(r'^URL:\s*(\S+)', spec_content, re.M | re.I)
                        if _url_m:
                            _source_url = _url_m.group(1)
                    if not _source_url or not re.search(r'github\.com|gitlab\.', _source_url):
                        # tar_scm packages name the forge project only in
                        # _service/.service, not in the spec.
                        _svc_forge = _forge_urls_from_service_files(spec.parent)
                        if _svc_forge:
                            _source_url = _svc_forge[0]
                    _prefetched_data = {}
                    _skip_spec = False
                    # Set when a version API positively reports a release
                    # older than the packaged one (stale or wrong project).
                    _stale_api = False

                    def _extract_by_key(_d, _k):
                        if isinstance(_k, str):
                            return _d.get(_k) if isinstance(_d, dict) else None
                        _cur = _d
                        for _p in _k if isinstance(_k, list) else []:
                            if not isinstance(_cur, dict):
                                return None
                            _cur = _cur.get(_p)
                            if _cur is None:
                                return None
                        return _cur

                    # Step 1: Try skill VERSION_APIs (ecosystem-specific)
                    _version_checks = skill_manager.get_version_api_checks(skills, spec.stem)
                    for _v_url, _v_key in _version_checks:
                        try:
                            _req = urllib.request.Request(_v_url, headers={"User-Agent": "pbuild-ai/1.0"})
                            _resp = urllib.request.urlopen(_req, timeout=10)
                            _data = json.loads(_resp.read())
                            _latest = _extract_by_key(_data, _v_key)
                            _prefetched_data[_v_url] = json.dumps(_prefetch_summary(_data), indent=2)[:2000]
                            # Ecosystem registries name the forge project even
                            # when the spec does not (PyPI project_urls, npm
                            # repository) — keep it for the changelog.
                            if not _forge_hint:
                                _forge_hint = _forge_hint_from_payload(_data)
                            if _latest:
                                _latest = str(_latest).lstrip('v')
                                if _current_version and _latest == _current_version:
                                    print(f"[UPDATE] {spec.name} already at latest version {_current_version}. Skipping.")
                                    _skip_spec = True
                                    break
                                if _is_prerelease(_latest):
                                    print(f"[UPDATE] Version API returned prerelease {_latest} ({_v_url}) — skipping.")
                                    _latest = None
                                if _is_downgrade(_latest, _current_version):
                                    print(f"[UPDATE] Version API returned {_latest} ({_v_url}) — older than current "
                                          f"{_current_version}, never downgrade.")
                                    _stale_api = True
                                    _latest = None
                            if _latest:
                                print(f"[UPDATE] Found latest version {_latest} via API for {spec.name}.")
                                target_version = _latest
                                break
                        except Exception as _e:
                            _status = getattr(_e, 'code', None) or getattr(_e, 'status', None) or type(_e).__name__
                            print(f"[UPDATE] Version API check ({_v_url}) failed: {_status}.")
                    if _skip_spec:
                        continue

                    # Step 2: Try GitHub API (generic fallback)
                    if not target_version and _source_url and 'github.com' in _source_url:
                        _gh_m = re.search(r'github\.com[/:]([^/]+/[^/]+?)(?:\.git|/|$)', _source_url)
                        if _gh_m:
                            _repo = _gh_m.group(1).rstrip('/')
                            _github_api_url = f'https://api.github.com/repos/{_repo}/releases?per_page=100'
                            if _current_version:
                                try:
                                    _req = urllib.request.Request(_github_api_url, headers={"User-Agent": "pbuild-ai/1.0", "Accept": "application/vnd.github.v3+json"})
                                    _resp = urllib.request.urlopen(_req, timeout=10)
                                    _data = json.loads(_resp.read())
                                    # Collect release notes for every release in
                                    # (current, latest] so the changelog can cover
                                    # formerly-shipped intermediate releases too.
                                    _latest, _notes = _notes_from_releases(
                                        _data if isinstance(_data, list) else [],
                                        _current_version, "body")
                                    if _notes:
                                        _release_notes = _notes
                                    _release_url = _release_url or _release_html_url(_data, _latest)
                                    _prefetched_data[_github_api_url] = json.dumps(_prefetch_summary(_data), indent=2)[:2000]
                                    if _latest and _current_version and _latest == _current_version:
                                        print(f"[UPDATE] {spec.name} already at latest version {_current_version}. Skipping.")
                                        continue
                                    elif _latest and _is_downgrade(_latest, _current_version):
                                        print(f"[UPDATE] GitHub releases top out at {_latest}, older than current "
                                              f"{_current_version} — never downgrade.")
                                        _stale_api = True
                                    elif _latest:
                                        print(f"[UPDATE] Found latest version {_latest} via GitHub API for {spec.name}.")
                                        target_version = _latest
                                except Exception as _e:
                                    _status = getattr(_e, 'code', None) or getattr(_e, 'status', None) or type(_e).__name__
                                    print(f"[UPDATE] GitHub API check ({_github_api_url}) failed: {_status} — falling back to AI research.")

                    # Step 3: Try GitLab API (generic fallback)
                    if not target_version and _source_url and 'gitlab' in _source_url:
                        _gl_m = re.search(r'gitlab\.com[/:]([^/]+/[^/]+?)(?:\.git|/|$)', _source_url)
                        if _gl_m:
                            _repo = _gl_m.group(1).rstrip('/')
                            _gl_api_url = f'https://gitlab.com/api/v4/projects/{urllib.parse.quote(_repo, safe="")}/releases?per_page=100'
                            if _current_version:
                                try:
                                    _req = urllib.request.Request(_gl_api_url, headers={"User-Agent": "pbuild-ai/1.0"})
                                    _resp = urllib.request.urlopen(_req, timeout=10)
                                    _data = json.loads(_resp.read())
                                    _latest, _notes = _notes_from_releases(
                                        _data if isinstance(_data, list) else [],
                                        _current_version, "description")
                                    if _notes:
                                        _release_notes = _notes
                                    _release_url = _release_url or _release_html_url(_data, _latest)
                                    _prefetched_data[_gl_api_url] = json.dumps(_prefetch_summary(_data), indent=2)[:2000]
                                    if _latest and _current_version and _latest == _current_version:
                                        print(f"[UPDATE] {spec.name} already at latest version {_current_version}. Skipping.")
                                        continue
                                    elif _latest and _is_downgrade(_latest, _current_version):
                                        print(f"[UPDATE] GitLab releases top out at {_latest}, older than current "
                                              f"{_current_version} — never downgrade.")
                                        _stale_api = True
                                    elif _latest:
                                        print(f"[UPDATE] Found latest version {_latest} via GitLab API for {spec.name}.")
                                        target_version = _latest
                                except Exception as _e:
                                    _status = getattr(_e, 'code', None) or getattr(_e, 'status', None) or type(_e).__name__
                                    print(f"[UPDATE] GitLab API check failed: {_status}.")

                    # Build pre-fetched context for AI research fallback
                    _prefetched_context = ""
                    if _prefetched_data:
                        _parts = []
                        for _u in _prefetched_data:
                            _parts.append(f"Source: {_u}\n{_prefetched_data[_u]}")
                        _prefetched_context = "## Pre-fetched project data\n\nThe following data was fetched from version APIs. Avoid re-fetching these URLs:\n\n" + "\n---\n".join(_parts) + "\n"
                    # NOTE: do NOT fold release notes into prefetched_context — the
                    # task prompts render {release_notes} separately. Appending them
                    # here duplicates the notes in the user turn.

                    if not target_version and _stale_api and _current_version:
                        # A registry entry older than the packaged version means it
                        # lags upstream or names a different project — there is no
                        # upgrade to be had from these APIs, so do not let AI
                        # research turn the stale number into a downgrade.
                        print(f"[UPDATE] {spec.name} is at {_current_version}; the version APIs know only older "
                              f"releases. Nothing to update.")
                        continue

                if not target_version:
                    skill_manager.note_skill_used("changelog")
                    research_system_content = VERSION_RESEARCH_SYSTEM_PROMPT.format(
                        full_context=full_context,
                        changelog_prompt=_changelog_prompt_for(email_author),
                    )
                    research_messages = [
                        {"role": "system", "content": research_system_content},
                        {"role": "user", "content": VERSION_RESEARCH_TASK_PROMPT.format(
                            spec=spec,
                            spec_content=spec_content,
                            prefetched_context=_prefetched_context,
                            release_notes=_release_notes,
                        )},
                    ]
                    if PROMPT_HINT:
                        research_messages.append({"role": "user", "content": f"--- User Hint ---\n{PROMPT_HINT}"})
                    _changes_file = spec.parent / (spec.stem + '.changes')
                    _changes_before = manager.read_file_safe(_changes_file) if _changes_file.exists() else None
                    results = ai.call_with_tools(research_messages, TOOLS, manager, WORKSPACE_DIR, ALLOW_TOOL_SCRIPTS, interactive=INTERACTIVE, max_rounds=ctx.max_rounds, task="Researching latest version")
                    if results:
                        for r in results:
                            if r.startswith("web_fetch: [Fetched ") or r.startswith("read_file: "):
                                display = r.split("\n", 1)[0]
                            elif DEBUG:
                                display = r
                            else:
                                display = r[:500] + "..." if len(r) > 500 else r
                            print(f"[UPDATE] {display}")
                    if _check_update_hints(results, research_messages, spec_files, spec_originals, updated_packages, manager):
                        print("[UPDATE] Aborting: a mandatory project step could not be completed.")
                        sys.exit(1)
                    if not target_version and results:
                        for _r in results:
                            if _r.startswith("web_fetch: [Fetched ") and "\n" in _r:
                                _fetched = _fetched_url(_r.split("\n", 1)[0])
                                if _fetched and not _forge_hint:
                                    # Even unfetchable/parse-failed content
                                    # reveals which forge project the AI used.
                                    _forge_hint = _forge_hint_from_url(_fetched)
                                _content = _r.split("\n", 1)[1].strip()
                                try:
                                    _data = json.loads(_content)
                                except (json.JSONDecodeError, TypeError):
                                    continue
                                _v = _version_from_research_data(_data)
                                if _v and _is_prerelease(_v):
                                    print(f"[UPDATE] Skipping prerelease {_v} from AI research data.")
                                    continue
                                if _v:
                                    _v = str(_v).lstrip('v')
                                    if _current_version and _v == _current_version:
                                        print(f"[UPDATE] AI research confirms {spec.name} already at latest version {_current_version}. Skipping.")
                                        _skip_spec = True
                                        break
                                    if _is_downgrade(_v, _current_version):
                                        print(f"[UPDATE] AI research returned {_v}, older than current {_current_version} — never downgrade.")
                                        continue
                                    target_version = _v
                                    # The JSON the AI fetched is the very
                                    # GitHub/GitLab data the changelog needs;
                                    # reuse it instead of discarding it.
                                    _rn, _ru = _notes_url_from_research_data(
                                        _data, _current_version, _v, _fetched)
                                    if _rn and not _release_notes:
                                        _release_notes = _rn
                                    _release_url = _release_url or _ru
                                    _forge_hint = (_forge_hint
                                                   or _forge_hint_from_url(_fetched)
                                                   or _forge_hint_from_payload(_data))
                                    print(f"[UPDATE] Found latest version {target_version} via research results for {spec.name}.")
                                    break
                        if _skip_spec:
                            continue
                    spec_content = manager.read_file_safe(spec)
                    _spec_new_version = None
                    for line in spec_content.split('\n'):
                        m = re.match(r'^Version:\s*(\S+)', line)
                        if m:
                            _spec_new_version = m.group(1)
                            break
                    if _current_version and _spec_new_version and _spec_new_version != _current_version:
                        if _is_downgrade(_spec_new_version, _current_version):
                            print(f"[UPDATE] Research rewrote the version to {_spec_new_version}, older than the "
                                  f"packaged {_current_version} — not an upgrade, REVIEW REQUIRED.")
                        else:
                            target_version = _spec_new_version
                            print(f"[UPDATE] Updated to version {target_version}")
                    if not target_version:
                        print("[UPDATE] Could not determine latest version.")
                        target_version = 'latest'

                if target_version and target_version != 'latest':
                    # Check if research AI already updated the spec — skip redundant update call
                    _spec_now = manager.read_file_safe(spec)
                    _v_now = None
                    for _l in _spec_now.split('\n'):
                        _m = re.match(r'^Version:\s*(\S+)', _l)
                        if _m:
                            _v_now = _m.group(1)
                            break
                    if _v_now == target_version:
                        print(f"[UPDATE] Research phase already updated {spec.name} to {target_version}. Skipping update phase.")
                    else:
                        update_system = VERSION_UPDATE_SYSTEM_PROMPT.format(
                            full_context=full_context,
                        )
                        messages = [
                            {"role": "system", "content": update_system},
                            {"role": "user", "content": VERSION_UPDATE_TASK_PROMPT.format(
                                target_version=target_version,
                                spec=spec.name,
                                cur_version=_current_version or '',
                            )},
                        ]
                        if PROMPT_HINT:
                            messages.append({"role": "user", "content": f"--- User Hint ---\n{PROMPT_HINT}"})
                        _changes_file = spec.parent / (spec.stem + '.changes')
                        _changes_before = manager.read_file_safe(_changes_file) if _changes_file.exists() else None
                        results = ai.call_with_tools(messages, TOOLS, manager, WORKSPACE_DIR, ALLOW_TOOL_SCRIPTS, interactive=INTERACTIVE, max_rounds=ctx.max_rounds, task=f"Updating spec to {target_version}")
                        if results:
                            for r in results:
                                if r.startswith("web_fetch: [Fetched ") or r.startswith("read_file: "):
                                    display = r.split("\n", 1)[0]
                                elif DEBUG:
                                    display = r
                                else:
                                    display = r[:500] + "..." if len(r) > 500 else r
                                print(f"[UPDATE] {display}")
                        else:
                            print("[UPDATE] No changes made.")
                            _ai_text = ai.last_text_response
                            _abort_match = ABORT_RE.search(_ai_text) if _ai_text else None
                            if _abort_match:
                                print(f"[ABORT] {_abort_match.group(1).strip() or 'aborted by AI'}")
                                print("[UPDATE] Aborting: a mandatory project step could not be completed.")
                                sys.exit(1)
                            _rewritten = _extract_rewritten_spec(_ai_text, _spec_now)
                            if _rewritten:
                                write_with_diff(spec, _rewritten)
                                _spec_now = _rewritten
                                print(f"[UPDATE] AI returned a full spec rewrite as TEXT "
                                      f"(no tool calls) — wrote {spec.name}. REVIEW REQUIRED.")
                        if _check_update_hints(results, messages, spec_files, spec_originals, updated_packages, manager):
                            print("[UPDATE] Aborting: a mandatory project step could not be completed.")
                            sys.exit(1)

                    # A Source URL the AI changed to a tag archive (v1.0.tar.gz)
                    # gets a '#/' name, otherwise the archive lands next to the
                    # <name>-<version> copy under a second, unversioned-looking name.
                    _spec_cur = manager.read_file_safe(spec)
                    _src_m = re.search(r'^(Source0?:\s*)(\S+)', _spec_cur, re.M | re.I)
                    _name_m = re.search(r'^Name:\s*(\S+)', _spec_cur, re.M)
                    if _src_m and _name_m and _src_m.group(0) not in spec_before_update:
                        _named = add_archive_name(_src_m.group(2), _name_m.group(1))
                        if _named != _src_m.group(2):
                            write_with_diff(spec, _spec_cur[:_src_m.start(2)] + _named + _spec_cur[_src_m.end(2):])
                            print(f"[UPDATE] Source URL does not name the archive — added '#/' name: {_named}")

                    # Clean up old source tarballs after update
                    def _source_fn(_spec_text, _pkg, _ver):
                        _s = None
                        for _l in _spec_text.split('\n'):
                            _m = re.match(r'^Source\d*:\s*(.+)', _l, re.I)
                            if _m:
                                _s = _m.group(1).strip()
                                break
                        if not _s:
                            return None
                        _s = expand_spec_macros(_s, _spec_text, name=_pkg, version=_ver)
                        # '#/name' is the local file name (OBS convention)
                        _s = _s.split('#/')[-1] if '#/' in _s else _s.split('#')[0]
                        _s = _s.split('/')[-1].split('?')[0]
                        return _s if _s else None
                    _old_name = None
                    for _l in spec_before_update.split('\n'):
                        _m = re.match(r'^Name:\s*(\S+)', _l)
                        if _m:
                            _old_name = _m.group(1)
                            break
                    _old_ver = re.search(r'^Version:\s*(\S+)', spec_before_update, re.M)
                    # Did the spec really move to a new version? Source archives may only
                    # be touched when it did, otherwise the workspace ends up with a
                    # tarball of a version the spec does not describe. This must be
                    # evaluated after the AI update phase, not before.
                    _v_pre = re.search(r'^Version:\s*(\S+)', spec_before_update, re.M)
                    _v_post = re.search(r'^Version:\s*(\S+)', manager.read_file_safe(spec), re.M)
                    _spec_version_moved = bool(_v_post and _v_pre
                                         and _v_post.group(1) != _v_pre.group(1))
                    if _spec_version_moved:
                        # Deterministic: never rely on the AI to move the
                        # revision pin in _service.
                        sync_service_version(spec, _v_pre.group(1), _v_post.group(1))
                    if not _spec_version_moved:
                        print("[UPDATE] Spec version did not change — "
                              "leaving source archives untouched.")
                    elif _old_name and _old_ver and target_version and target_version != 'latest':
                        _spec_after = manager.read_file_safe(spec)
                        _old_src = _source_fn(spec_before_update, _old_name, _old_ver.group(1))
                        _new_src = _source_fn(_spec_after, _old_name, target_version)
                        if _old_src and (not _new_src or _old_src != _new_src):
                            _old_path = spec.parent / _old_src
                            if _old_path.exists():
                                try:
                                    os.remove(_old_path)
                                    print(f"[CLEANUP] Removed old source: {_old_src}")
                                except Exception as _e:
                                    print(f"[CLEANUP] Failed to remove {_old_src}: {_e}")
                            # obs_scm may generate .obscpio instead of the Source extension
                            _old_stem = _old_src
                            for _ext in ('.tar.xz', '.tar.bz2', '.tar.gz', '.tar.lz', '.tar.zst', '.tar', '.tgz', '.tbz2', '.txz', '.zip', '.cpio', '.obscpio'):
                                if _old_stem.endswith(_ext):
                                    _old_stem = _old_stem[:-len(_ext)]
                                    break
                            for _alt_ext in ('.obscpio', '.cpio'):
                                _alt_path = spec.parent / (_old_stem + _alt_ext)
                                if _alt_path.exists():
                                    try:
                                        os.remove(_alt_path)
                                        print(f"[CLEANUP] Removed old source: {_alt_path.name}")
                                    except Exception as _e2:
                                        print(f"[CLEANUP] Failed to remove {_alt_path.name}: {_e2}")
                        # Download new source tarball if missing
                        _new_path = spec.parent / _new_src if _new_src else None
                        if _new_path and not _new_path.exists():
                            _src_line = None
                            for _l in _spec_after.split('\n'):
                                _m = re.match(r'^Source\d*:\s*(.+)', _l, re.I)
                                if _m:
                                    _src_line = _m.group(1).strip()
                                    break
                            if _src_line:
                                _dl_url = _src_line.split('::')[-1] if '::' in _src_line else (_src_line if _src_line.startswith(('http://', 'https://')) else None)
                                if _dl_url:
                                    _dl_url = expand_spec_macros(_dl_url.split('#')[0], _spec_after, version=target_version)
                                    try:
                                        print(f"[UPDATE] Downloading {_new_src}...")
                                        urllib.request.urlretrieve(_dl_url, str(_new_path))
                                        print(f"[UPDATE] Downloaded {_new_src}")
                                    except Exception as _e:
                                        print(f"[UPDATE] Failed to download {_dl_url}: {_e}")

                # If version didn't change, restore any corrupted files and skip download
                _old_v = re.search(r'^Version:\s*(\S+)', spec_before_update, re.M)
                if _old_v and target_version == _old_v.group(1):
                    _changes_file = spec.parent / (spec.stem + '.changes')
                    if _changes_file.exists() and _changes_before is not None:
                        _current_changes = manager.read_file_safe(_changes_file)
                        if _current_changes != _changes_before:
                            print(f"[UPDATE] Version unchanged, restoring changes file.")
                            _changes_file.write_text(_changes_before)
                    target_version = None  # prevent download and update tracking

                # If AI didn't update the Version tag but target_version differs,
                # force the mechanical update (Version tag + changelog) and run
                # post-update checks so AGENTS.md rules are executed.
                _spec_after_ai = manager.read_file_safe(spec)
                _actual_v = re.search(r'^Version:\s*(\S+)', _spec_after_ai, re.M)
                if target_version and target_version not in ('latest',) and _actual_v and _actual_v.group(1) != target_version:
                    print(f"[WARNING] AI did not update version; forcing mechanical update "
                          f"{_actual_v.group(1)} -> {target_version}")
                    # Update Version tag (keep the padding after the colon)
                    _spec_updated = re.sub(
                        r'^(Version:\s*)\S+',
                        lambda m: f'{m.group(1)}{target_version}',
                        _spec_after_ai,
                        count=1,
                        flags=re.M
                    )
                    write_with_diff(spec, _spec_updated)
                    # Changelog entry is handled by the unified step after
                    # downloads complete; only bump the Version tag here.
                    # Mark as moved so download/cleanup proceeds
                    _spec_version_moved = True

                # Post-format fix: repair mangled RemoteAsset/CreateArchive lines
                _spec_current = manager.read_file_safe(spec)
                _repaired, _fixed, _fix_notes = fix_remote_asset_formatting(_spec_current)
                if _fixed:
                    write_with_diff(spec, _repaired)
                    print(f"[UPDATE] Fixed RemoteAsset/CreateArchive formatting: "
                          f"{'; '.join(_fix_notes)}.")

                # Deterministic source tarball download (not relying on AI tool calls)
                _dl_failed = False
                if target_version and target_version not in ('latest',) and not _spec_version_moved:
                    print("[UPDATE] Spec version did not change — skipping tarball download.")
                elif target_version and target_version not in ('latest',):
                    try:
                        _spec_content = manager.read_file_safe(spec)
                        _skip_dl = False
                        # Check if MAIN source (Source0/Source) uses CreateArchive or RemoteAsset
                        _main_source_line = None
                        for _line in _spec_content.split('\n'):
                            _m = re.match(r'^(Source|Source0):\s*(.+)', _line, re.I)
                            if _m:
                                _main_source_line = _m.group(0)
                                break
                        if _main_source_line:
                            # Look for CreateArchive/RemoteAsset immediately before this Source line
                            _lines = _spec_content.split('\n')
                            for _i, _line in enumerate(_lines):
                                if _line.strip() == _main_source_line.strip():
                                    # Check preceding lines for CreateArchive/RemoteAsset
                                    for _j in range(max(0, _i-3), _i):
                                        _prev = _lines[_j].strip()
                                        if _prev.startswith('#!CreateArchive'):
                                            _skip_dl = True
                                            print(f"[UPDATE] Main source uses #!CreateArchive — skipping download.")
                                            break
                                        if _prev.startswith('#!RemoteAsset:'):
                                            _skip_dl = True
                                            print(f"[UPDATE] Main source uses #!RemoteAsset — skipping download.")
                                            break
                                    break
                        # Old source cleanup — runs even when _skip_dl is True
                        # Old source cleanup — runs even when _skip_dl is True
                        _old_source_url = None
                        for _oline in spec_before_update.split('\n'):
                            _om = re.match(r'^Source\d*:\s*(.+)', _oline, re.I)
                            if _om:
                                _old_source_url = _om.group(1).strip()
                                break
                        if _old_source_url:
                            _old_expanded = expand_spec_macros(_old_source_url, spec_before_update)
                            from urllib.parse import urlparse
                            _old_fname = Path(urlparse(_old_expanded).path).name or Path(_old_expanded).name
                            _old_path = spec.parent / _old_fname
                            if _old_path.exists():
                                _old_path.unlink()
                                print(f"[CLEANUP] Removed old source: {_old_fname}")
                            # Also try .obscpio variant (generated by obs_scm from _service)
                            _old_stem = _old_fname
                            for _ext in ('.tar.xz', '.tar.bz2', '.tar.gz', '.tar.lz', '.tar.zst', '.tar', '.tgz', '.tbz2', '.txz', '.zip', '.cpio', '.obscpio'):
                                if _old_stem.endswith(_ext):
                                    _old_stem = _old_stem[:-len(_ext)]
                                    break
                            for _alt_ext in ('.obscpio', '.cpio'):
                                _alt_path = spec.parent / (_old_stem + _alt_ext)
                                if _alt_path.exists():
                                    _alt_path.unlink()
                                    print(f"[CLEANUP] Removed old source: {_alt_path.name}")
                        if not _skip_dl and not (spec.parent / "_service").exists():
                            # Resolve Source URL via Build::Rpm (proper macro expansion)
                            _perl_script = Path(__file__).parent / 'query_source_url.pl'
                            _source_url = None
                            try:
                                _r = subprocess.run(['perl', str(_perl_script), str(spec)],
                                    capture_output=True, text=True, timeout=30)
                                if _r.returncode == 0:
                                    for _line in _r.stdout.strip().split('\n'):
                                        if ': ' in _line:
                                            _val = _line.split(': ', 1)[1]
                                            if not _val.startswith('git+') and _source_url is None:
                                                _source_url = _val
                                            elif _val.startswith('git+') and _source_url is None:
                                                _source_url = _val.replace('git+', '', 1)
                            except Exception:
                                pass
                            # Fallback: regex-based Source parsing (macros unexpanded)
                            if not _source_url:
                                for _line in _spec_content.split('\n'):
                                    _m = re.match(r'^Source\d*:\s*(.+)', _line, re.I)
                                    if _m:
                                        _source_url = _m.group(1).strip()
                                        break
                                # Best-effort manual macro expansion for fallback
                                _macros = {}
                                for _kv in re.finditer(r'^(Name|Version):\s*(\S+)', _spec_content, re.M):
                                    _macros[_kv.group(1).lower()] = _kv.group(2)
                                if _macros:
                                    _expanded = _source_url
                                    for _key, _val in _macros.items():
                                        _expanded = re.sub(r'%%\{?%s\}?(?!\w)' % _key, lambda _m, _v=_val: _v, _expanded)
                                    _old_v = re.search(r'^Version:\s*(\S+)', spec_before_update, re.M)
                                    if _old_v and _old_v.group(1) != target_version:
                                        _expanded = _expanded.replace(_old_v.group(1), target_version)
                                    _source_url = _expanded
                            _is_bare_name = False
                            if _source_url:
                                from urllib.parse import urlparse
                                _parsed = urlparse(_source_url)
                                _is_bare_name = not _parsed.scheme
                                if _is_bare_name and ('#!CreateArchive' in _spec_content or '#!RemoteAsset' in _spec_content):
                                    print(f"[UPDATE] Source is a local filename with RemoteAsset — skipping download.")
                                    _source_url = None
                            if _source_url and _is_bare_name:
                                # 'Source: %{name}-%{version}.tar.gz' names only the
                                # local file; derive the archive from the project URL.
                                def _download_to(_url, _dest):
                                    _rs = execute_tool_calls(
                                        [("download_file", {"url": _url, "filename": os.path.relpath(_dest, WORKSPACE_DIR)})],
                                        manager, WORKSPACE_DIR, ALLOW_TOOL_SCRIPTS, interactive=INTERACTIVE, debug=DEBUG)
                                    _ok = bool(_rs) and _rs[0].startswith("OK")
                                    if not _ok and _rs:
                                        print(f"[UPDATE]   {_rs[0][:200]}")
                                    return _ok
                                if not fetch_missing_source(spec, Path(_source_url).name, target_version, _download_to):
                                    _dl_failed = True
                            if _source_url and not _is_bare_name:
                                # Use #fragment as local filename if present (OBS convention)
                                if _parsed.fragment:
                                    _fname = _parsed.fragment.lstrip('/')
                                else:
                                    _fname = Path(_parsed.path).name or Path(_source_url).name
                                _rel = Path(spec).relative_to(Path(WORKSPACE_DIR))
                                if _rel.parent != Path('.'):
                                    _fname = str(_rel.parent / _fname)
                                print(f"[UPDATE] Downloading {_fname}...")
                                _dl_ok = False
                                for _r in execute_tool_calls(
                                    [("download_file", {"url": _source_url, "filename": _fname})],
                                    manager, WORKSPACE_DIR, ALLOW_TOOL_SCRIPTS, interactive=INTERACTIVE, debug=DEBUG
                                ):
                                    _d = _r[:500] + "..." if len(_r) > 500 else _r
                                    print(f"[UPDATE] {_d}")
                                    if _r.startswith("OK"):
                                        _dl_ok = True
                                # Fallback: if GitHub releases URL 404'd, try archive URL pattern
                                if not _dl_ok and 'github.com' in _source_url and '/releases/download/' in _source_url:
                                    _gh_m = re.search(r'github\.com/([^/]+/[^/]+?)(?:/|$)', _source_url)
                                    if _gh_m:
                                        _alt_url = f"https://github.com/{_gh_m.group(1)}/archive/refs/tags/v{target_version}.tar.gz"
                                        _alt_fname = _fname.rsplit('.', 2)[0] + '.tar.gz' if _fname.endswith('.tar.bz2') else _fname
                                        print(f"[UPDATE] GitHub release URL failed, trying archive: {_alt_url}")
                                        for _r in execute_tool_calls(
                                            [("download_file", {"url": _alt_url, "filename": _alt_fname})],
                                            manager, WORKSPACE_DIR, ALLOW_TOOL_SCRIPTS, interactive=INTERACTIVE, debug=DEBUG
                                        ):
                                            _d = _r[:500] + "..." if len(_r) > 500 else _r
                                            print(f"[UPDATE] {_d}")
                                            if _r.startswith("OK"):
                                                _dl_ok = True
                                                _fname = _alt_fname
                                        if _dl_ok:
                                            # The spec must name the URL that worked, not the 404 one.
                                            _src_m = re.search(r'^(Source0?:\s*)(\S+)', _spec_content, re.M | re.I)
                                            if _src_m:
                                                _raw_base = _src_m.group(2).split('#')[0].rsplit('/', 1)[-1]
                                                if _raw_base.endswith('.tar.bz2'):
                                                    _raw_base = _raw_base[:-len('.tar.bz2')] + '.tar.gz'
                                                _new_src = (f"https://github.com/{_gh_m.group(1)}/archive/refs/tags/"
                                                            f"v%{{version}}.tar.gz#/{_raw_base}")
                                                _spec_content = (_spec_content[:_src_m.start(2)] + _new_src
                                                                 + _spec_content[_src_m.end(2):])
                                                write_with_diff(spec, _spec_content)
                                                print(f"[UPDATE] Source now points to the tag archive: {_new_src}")
                                if not _dl_ok:
                                    _dl_failed = True
                                    print(f"[UPDATE] Source download failed — skipping build for {spec.name}.")
                                # Remove old source tarball only if new download succeeded
                                if _dl_ok:
                                    # Check if server suggests a different filename than what the URL basename implies
                                    _suggested = None
                                    _sug_m = re.search(r"Server suggests filename '([^']+)'", _r)
                                    if _sug_m:
                                        _suggested = _sug_m.group(1)
                                    if _suggested and not _parsed.fragment:
                                        _url_basename = Path(_parsed.path).name
                                        if _suggested != _url_basename:
                                            # Add #/fragment to Source URL so OBS saves with the correct name
                                            _new_url = f"{_source_url}#/{_suggested}"
                                            _spec_content = _spec_content.replace(_source_url, _new_url)
                                            write_with_diff(spec, _spec_content)
                                            print(f"[UPDATE] Added #/{_suggested} to Source URL for correct local filename.")
                                    _old_source_url = None
                                    for _oline in spec_before_update.split('\n'):
                                        _om = re.match(r'^Source\d*:\s*(.+)', _oline, re.I)
                                        if _om:
                                            _old_source_url = _om.group(1).strip()
                                            break
                                    if _old_source_url:
                                        _old_expanded = expand_spec_macros(_old_source_url, spec_before_update)
                                        _old_parsed = urlparse(_old_expanded)
                                        _old_fname = (_old_parsed.fragment.lstrip('/') if _old_parsed.fragment
                                                       else Path(_old_parsed.path).name or Path(_old_expanded).name)
                                        _old_rel = Path(spec).relative_to(Path(WORKSPACE_DIR))
                                        if _rel.parent != Path('.'):
                                            _old_fname = str(_old_rel.parent / _old_fname)
                                        _old_path = Path(WORKSPACE_DIR) / _old_fname
                                        _new_path = Path(WORKSPACE_DIR) / _fname
                                        if _old_path.exists() and _old_path != _new_path:
                                            _old_path.unlink()
                                            print(f"[UPDATE] Removed old source: {_old_fname}")
                                    # Remove _service file — tarball replaces obs_scm
                                    _svc = spec.parent / "_service"
                                    if _svc.exists():
                                        _svc.unlink()
                                        print(f"[UPDATE] Removed _service file (tarball replaces obs_scm).")
                    except Exception as e:
                        _dl_failed = True
                        print(f"[UPDATE] Source download failed: {e}")

                spec_after = manager.read_file_safe(spec)
                _new_v = re.search(r'^Version:\s*(\S+)', spec_after, re.M)
                _old_v = re.search(r'^Version:\s*(\S+)', spec_before_update, re.M)
                if _new_v and _old_v and _new_v.group(1) != _old_v.group(1) and not _dl_failed:
                    # Skill hooks adapt the spec to the new source (e.g. the
                    # Python dependencies of pyproject.toml).
                    for _s in skills or []:
                        _hook = getattr(_s, 'update_spec', None)
                        if not _hook:
                            continue
                        try:
                            if _s in _skill_snapshots:
                                _updated = _hook(spec, spec_after, _old_v.group(1), _new_v.group(1), print,
                                                 snapshot=_skill_snapshots[_s])
                            else:
                                _updated = _hook(spec, spec_after, _old_v.group(1), _new_v.group(1), print)
                        except Exception as _e:
                            print(f"[UPDATE] Skill {getattr(_s, 'SKILL_NAME', _s.__name__)} "
                                  f"could not adapt {spec.name}: {_e}")
                            continue
                        if _updated and _updated != spec_after:
                            write_with_diff(spec, _updated)
                            spec_after = _updated
                if spec_after != spec_before_update and _new_v and _old_v and _new_v.group(1) != _old_v.group(1):
                    # Deterministic changes file update if AI didn't handle it
                    _changes_file = spec.parent / (spec.stem + '.changes')
                    # Baseline is the pre-update snapshot; fall back to the
                    # current content when the snapshot was never taken
                    # (e.g. the forced-update path).
                    _changes_before_text = (_changes_before
                                            if _changes_before is not None
                                            else (manager.read_file_safe(_changes_file)
                                                  if _changes_file.exists() else ''))
                    _author_from_changes = _extract_changelog_author(_changes_before_text)
                    if _author_from_changes and not _configured_author:
                        email_author = _author_from_changes
                        print(f"[UPDATE] Reusing changelog author: {email_author}")
                    if not _release_notes:
                        # The version may have come from another API (PyPI,
                        # ...); the release notes still live on GitHub/GitLab
                        # — possibly at the project the AI research found.
                        _release_notes, _refetched_url = _upstream_release_notes(
                            spec_before_update, _old_v.group(1), _new_v.group(1), spec.parent,
                            extra_urls=[_forge_hint] if _forge_hint else _obs_origin_urls(manager))
                        if _refetched_url:
                            _release_url = _refetched_url
                    _changes_after = manager.read_file_safe(_changes_file) if _changes_file.exists() else ''
                    _changelog_restored = False
                    if (_changes_after != _changes_before_text
                            and _changes_before_text
                            and _norm_ws(_changes_before_text)
                            and _norm_ws(_changes_after).find(_norm_ws(_changes_before_text)) == -1):
                        # The AI rewrote the whole .changes file and dropped
                        # older entries. Restore it so no history is lost, then
                        # regenerate the new entry deterministically below.
                        print("[UPDATE] AI dropped older .changes entries — "
                              "restoring file and regenerating entry.")
                        _changes_file.write_text(_changes_before_text)
                        _changes_after = _changes_before_text
                        _changelog_restored = True
                    if _changes_after == _changes_before_text and not _changelog_restored:
                        # Untouched by AI — dedicated short AI round: a tiny,
                        # single-purpose prompt for just the entry text, which
                        # works even on models that collapse on the big
                        # multi-mandate update prompt.
                        print(f"[UPDATE] Asking AI to write .changes entry "
                              f"for {spec.name}...")
                        if _changelog_ai_round(
                                ai, _changes_file, _old_v.group(1), _new_v.group(1),
                                _release_notes, email_author, manager,
                                skill_manager=ctx.skill_manager, release_url=_release_url):
                            _changes_after = manager.read_file_safe(_changes_file)
                    if _changelog_restored or _changes_after == _changes_before_text:
                        # Deterministic fallback: enriched from release notes
                        if write_changelog_entry(
                                _changes_file, _old_v.group(1),
                                _new_v.group(1), email_author,
                                release_notes=_release_notes, release_url=_release_url):
                            print(f"[UPDATE] Added changelog entry for "
                                  f"{_old_v.group(1)} -> {_new_v.group(1)}.")
                    if not _dl_failed:
                        updated_packages.add(spec)
                        print(f"[UPDATE] Updated {spec.name}.")
                elif spec_after != spec_before_update:
                    print(f"[UPDATE] No changes for {spec.name}.")

                # Ask the AI what the project rules still require after this upgrade.
                # The mechanical upgrade was done by pbuild-ai, so the mandatory
                # follow-up steps are handed to the AI as its own focused turn.
                if (_new_v and _old_v and _new_v.group(1) != _old_v.group(1)
                        and not _ai_requested_abort(messages)):
                    print(f"\n[UPDATE] Asking AI about follow-up steps required for "
                          f"{spec.name} {_old_v.group(1)} -> {_new_v.group(1)}...")
                    _agents_text = manager.read_agents_md() or ""
                    if agent_skills_text:
                        _agents_text = f"{_agents_text}\n\n{agent_skills_text}"
                    _post_scripts = _unique_script_refs(
                        parse_post_update_scripts(_agents_text))
                    _followup_system = POST_UPDATE_CHECK_PROMPT.format(
                        spec=spec.name,
                        old_version=_old_v.group(1),
                        new_version=_new_v.group(1),
                        post_scripts=", ".join(
                            f"`{s}`" for s in _post_scripts) or "(none)",
                        full_context=full_context,
                    )
                    if _post_scripts:
                        _post_directive = (
                            "AGENTS.md mandates these post-version-change scripts: "
                            + ", ".join(f"`{s}`" for s in _post_scripts)
                            + ". Call run_tool_script for each one now, then reply "
                            "exactly: nothing-to-do."
                        )
                    else:
                        _post_directive = (
                            "AGENTS.md defines no post-version-change scripts. "
                            "Reply exactly: nothing-to-do. Do NOT edit .changes or "
                            "any other file."
                        )
                    _followup_messages = [
                        {"role": "system", "content": _followup_system},
                        {"role": "user", "content": (
                            f"{_post_directive}\n\n"
                            f"Perform the mandated post-update steps on {spec.name} using "
                            f"run_tool_script tool calls per the system instructions. Do NOT "
                            f"paste any file contents as text."
                        )},
                    ]
                    _followup_results = ai.call_with_tools(
                        _followup_messages, TOOLS, manager, WORKSPACE_DIR,
                        ALLOW_TOOL_SCRIPTS, interactive=INTERACTIVE, max_rounds=ctx.max_rounds,
                        task="Running post-update steps")
                    if _followup_results:
                        for _r in _followup_results:
                            if _r.startswith("web_fetch: [Fetched ") or _r.startswith("read_file: "):
                                display = _r.split("\n", 1)[0]
                            elif DEBUG:
                                display = _r
                            else:
                                display = _r[:500] + "..." if len(_r) > 500 else _r
                            print(f"[UPDATE] {display}")
                    _failed_script = _mandated_script_failed(_followup_results, _post_scripts, _followup_messages)
                    if _failed_script:
                        print(f"[ABORT] {_failed_script} could not be executed.")
                        sys.exit(1)
                    if _check_update_hints(_followup_results, _followup_messages,
                                           spec_files, spec_originals, updated_packages, manager):
                        print("[UPDATE] Aborting: a mandatory follow-up step could not be completed.")
                        sys.exit(1)
                    # Validate the AI actually did its job.  The follow-up prompt
                    # expects the AI to either (a) call run_tool_script for mandated
                    # scripts, (b) respond with exactly "nothing-to-do", or (c)
                    # respond with [ABORT: reason].  A text-only response that is
                    # none of these means the AI failed to produce tool calls —
                    # treat it as a hard failure instead of silently continuing.
                    if not _followup_results:
                        _assistant_text = " ".join(
                            m.get("content", "") or "" for m in _followup_messages
                            if m.get("role") == "assistant"
                        ).strip()
                        if not _assistant_text:
                            _assistant_text = ai.last_text_response
                        _is_valid_terminal = (
                            _assistant_text.lower() in ("nothing-to-do",)
                            or bool(ABORT_RE.search(_assistant_text))
                        )
                        if not _is_valid_terminal:
                            _preview = _assistant_text[:200]
                            print(f"[UPDATE] Follow-up failed: AI produced no tool calls. "
                                  f"Response: {_preview!r}. Aborting.")
                            sys.exit(1)
                        _abort_match = ABORT_RE.search(_assistant_text)
                        if _abort_match:
                            print(f"[ABORT] {_abort_match.group(1).strip() or 'aborted by AI'}")
                            sys.exit(1)

            if ctx.update_only:
                ai.print_stats(manager=manager, program_start=ctx.program_start, skill_manager=skill_manager)
                if not updated_packages:
                    print("[UPDATE] No changes found. Exiting (--update-only).")
                else:
                    print(f"[UPDATE] Sources updated for {len(updated_packages)} packages. Exiting (--update-only, no build).")
                sys.exit(0)

            if not updated_packages:
                print("[UPDATE] No packages were updated. Exiting.")
                sys.exit(0)

            print(f"\n[BUILD] All packages updated. Starting build phase...\n")
            full_context = base_full_context

        # Dispatch build strategy
        if PROJECT_MODE and not PACKAGE_FILTER and FIX_MODE:
            # Project-wide abort-on-fail + fix loop (merged --all behavior)
            if not run_project_fix_loop(spec_files, manager, ai, skill_manager, full_context):
                sys.exit(1)
        else:
            for spec in spec_files:
                ai.reset_context()
                ai.reset_stats()

                if UPDATE_VERSION is not None and spec not in updated_packages:
                    continue

                # 1. Determine skills
                skills = skill_manager.get_skills_for(spec.name, manager.read_file_safe(spec), prompt=MODIFY_PROMPT)
                skill_ctx_parts = []
                if skills:
                    for s in skills:
                        print(f"[INFO] Using skill profile: {s.__name__}")
                    spec_prompt_parts = []
                    error_prompt_parts = []
                    fix_funcs = []
                    skill_ctx_parts = []
                    for s in skills:
                        sp = getattr(s, 'AI_SPEC_PROMPT', '')
                        if sp:
                            spec_prompt_parts.append(f"--- Skill: {s.__name__} ---\n{sp}")
                            skill_ctx_parts.append(f"--- Skill: {s.__name__} ---\n{sp}")
                        ep = getattr(s, 'AI_ERROR_PROMPT', '')
                        if ep:
                            error_prompt_parts.append(ep)
                        ff = getattr(s, 'fix_content', None)
                        if ff:
                            fix_funcs.append(ff)
                    spec_prompt = "\n\n".join(spec_prompt_parts) if spec_prompt_parts else DEFAULT_SPEC_PROMPT
                    error_prompt = "\n\n".join(error_prompt_parts) if error_prompt_parts else DEFAULT_ERROR_PROMPT
                    if fix_funcs:
                        def chained_fix(content):
                            for f in fix_funcs:
                                content = f(content)
                            return content
                        fix_func = chained_fix
                    else:
                        fix_func = default_fix
                    if skill_ctx_parts:
                        full_context = f"{full_context}\n\n" + "\n\n".join(skill_ctx_parts)
                else:
                    print("[INFO] No specific skill found. Using default profile.")
                    spec_prompt = DEFAULT_SPEC_PROMPT
                    error_prompt = DEFAULT_ERROR_PROMPT
                    fix_func = default_fix

                if UPDATE_VERSION is not None:
                    pass  # Update already done in Phase 1 — build directly
                else:
                    # Normal flow: spec analysis and skill-based fix
                    if ctx.try_build_first:
                        print(f"[INFO] --try-build-first: Skipping AI analysis. Building {spec.name} first...")
                    elif not ctx.modify_prompt:
                        _spec_content = manager.read_file_safe(spec)
                        # full_context has the skill block appended as context;
                        # spec_prompt already carries the same skill as its
                        # system/user prompt, so strip the duplicated tail to
                        # keep the model from losing track of the spec below.
                        _base_context = full_context
                        if skill_ctx_parts:
                            _joined_skills = "\n\n".join(skill_ctx_parts)
                            if _base_context.endswith(_joined_skills):
                                _base_context = _base_context[:_base_context.rfind(_joined_skills)].rstrip()
                        analysis_context = _base_context
                        # Check for saved .pai.context from a previous fix session
                        _pai_ctx = Path(WORKSPACE_DIR) / ".pai.context"
                        if FIX_MODE and _pai_ctx.exists():
                            try:
                                _saved = json.loads(_pai_ctx.read_text())
                                if _saved.get("spec_path") == str(spec.relative_to(WORKSPACE_DIR)):
                                    _saved_analysis = _saved.get("error_analysis", "")
                                    if _saved_analysis:
                                        analysis_context = (
                                            f"{analysis_context}\n\n"
                                            f"--- PREVIOUS FIX SESSION ---\n"
                                            f"Previous error analysis:\n{_saved_analysis[:2000]}"
                                        )
                                        if _saved.get("error_context", ""):
                                            _err_snippet = _saved["error_context"].replace("\n", " | ")[:500]
                                            analysis_context += f"\nBuild output: {_err_snippet}"
                                    print(f"[FIX] Loaded saved context from {_pai_ctx.name} for initial analysis")
                            except Exception:
                                pass
                        if PROMPT_HINT and FIX_MODE:
                            # A concrete user task replaces the generic best-practice
                            # review: the auto-applied initial analysis must implement
                            # exactly the task, not audit the package.
                            spec_prompt = task_spec_review_prompt(PROMPT_HINT)
                        elif PROMPT_HINT:
                            analysis_context = f"{analysis_context}\n\n--- User Hint ---\n{PROMPT_HINT}"
                        _tok = ai.count_tokens(spec_prompt + "\n\nHere is the context:\n" + _spec_content + (f"\n\n--- AGENTS.md ---\n{analysis_context}" if analysis_context else ""))
                        print(f"[AI] Analyzing Spec-file: {spec.name}... ({_tok//1024}k/{ai.max_tokens//1024}k tok)")
                        spec_analysis = ai.analyze(spec_prompt, _spec_content, analysis_context, format_json=True, task="Analyzing spec")
                        print(f"-> AI({ai.model}) says:\n{spec_analysis}\n")
                        manager._spec_analysis = spec_analysis
                        if not FIX_MODE or manager.has_prior_failed_build() or PROMPT_HINT:
                            manager.fix_file_content(spec, fix_func)

                # 4. Build guard: only run pbuild when --fix or --update is active
                error_prompt = _run_build_guard(
                    spec, manager, ai, full_context, error_prompt, ctx,
                    ctx.program_start, run_fix_loop,
                )

        # Check build result on normal exit — last build attempt determines exit code
        if manager and manager.pbuild_calls > 0 and not manager.last_build_successful:
            print("[EXIT] Last build attempt failed. Exiting with code 1.")
            sys.exit(1)

        ai.ai_calls += modify_ai_calls
        ai.ai_time += modify_ai_time
        ai.print_stats(manager=manager, program_start=ctx.program_start, skill_manager=skill_manager)
    except Exception as e:
        import traceback
        traceback.print_exc()
        try:
            print(f"Script aborted: {e}", file=sys.stderr)
        except BlockingIOError:
            sys.stderr.write(f"Script aborted: {e}\n")
        sys.exit(2)

def main():
    """Entry point for pbuild-ai CLI."""
    import runpy
    runpy.run_path(__file__, run_name="__main__")
