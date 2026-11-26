import contextlib
import fnmatch
import json
import os
import re
import subprocess
import tarfile
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from pbuild_ai.diff_utils import show_diff
from pbuild_ai.spinner import Spinner, GREEN

from pbuild_ai.network import is_safe_url

from pbuild_ai.utils import resolve_path

_FORMAT_SPEC_FILE_PATH = "/usr/lib/obs/service/format_spec_file"

MAX_ARCHIVE_READ_SIZE = 512 * 1024  # 500 KB
_ARCHIVE_EXTS = ('.tar.gz', '.tgz', '.tar.bz2', '.tar.xz', '.tar', '.zip')

# Directories searched, in order, when run_tool_script gets a bare script name.
# Scripts may only be executed from these directories; they hold user-owned
# content which the AI must never be able to author itself. .agents/skills and
# _agents/skills are equivalent spellings (dot or underscore).
_TOOL_SCRIPT_DIRS = ("tool-scripts", "skills", ".agents/skills", "_agents/skills")
_SCRIPT_DIRS_TEXT = "tool-scripts/, skills/, .agents/skills/ or _agents/skills/"

# Directories the AI may never create, modify, delete or move files in. The
# whole .agents/_agents trees are protected (not only their skills/ subdir) so
# the AI cannot plant scripts for later execution — e.g. writing a helper
# script into .agents/ and asking the user (or run_tool_script) to run it.
_PROTECTED_WRITE_DIRS = ("tool-scripts", "skills", ".agents", "_agents")


def _write_blocked_reason(file_path, workspace, action, shown=None):
    """Return an error message when file_path lies in a protected directory.

    *action* completes the message template, e.g. 'write to' produces
    'Cannot write to tool-scripts/ directory: <path>'. Returns None when the
    path may be written."""
    try:
        resolved = Path(file_path).resolve(strict=False)
        for name in _PROTECTED_WRITE_DIRS:
            if resolved.is_relative_to(Path(workspace) / name):
                return f"Error: Cannot {action} {name}/ directory: {shown if shown is not None else file_path}"
    except (ValueError, OSError):
        pass
    return None


# Scripts the user interactively approved for execution during this process.
# Grants are per script name, process-scoped and never persisted.
_GRANTED_TOOL_SCRIPTS = set()


def tool_script_granted(script_name):
    """True if the user interactively approved execution of this script name."""
    return (script_name or "").strip() in _GRANTED_TOOL_SCRIPTS


def grant_tool_script(script_name):
    """Record user consent to run this script name for the rest of the process."""
    _GRANTED_TOOL_SCRIPTS.add((script_name or "").strip())


def reset_tool_script_grants():
    """Drop all interactive grants."""
    _GRANTED_TOOL_SCRIPTS.clear()


def _resolve_tool_script(workspace, manager, script_name):
    """Resolve a run_tool_script reference to a path inside the workspace.

    Accepts a bare script name (searched under tool-scripts/, skills/,
    .agents/skills/ and _agents/skills/) or a workspace-relative path inside
    one of those directories, such as '.agents/skills/post-update.sh' or
    '_agents/skills/post-update.sh'. Paths elsewhere in
    the workspace are rejected: only user-owned scripts from the known script
    directories may ever be executed. Returns (path, error); path is None when
    unresolvable, and error is None when nothing exists at all and no script
    directory is present.
    """
    name = (script_name or "").strip()
    if not name:
        return None, "Error: run_tool_script requires a script_name."
    if "/" in name:
        candidate = (workspace / name).resolve(strict=False)
        if not manager._is_safe_path(candidate):
            return None, f"Error: Script '{script_name}' is outside the workspace directory."
        if candidate.is_file():
            if not any(candidate.is_relative_to((workspace / base).resolve(strict=False))
                       for base in _TOOL_SCRIPT_DIRS):
                return None, (f"Error: Script '{script_name}' is not executable: scripts can "
                              f"only run from {_SCRIPT_DIRS_TEXT}.")
            return candidate, None
    for base in _TOOL_SCRIPT_DIRS:
        candidate = (workspace / base / name).resolve(strict=False)
        if manager._is_safe_path(candidate) and candidate.is_file():
            return candidate, None
    if not any((workspace / base).is_dir() for base in _TOOL_SCRIPT_DIRS):
        return None, None
    return None, (f"Error: Script '{script_name}' not found in {_SCRIPT_DIRS_TEXT} "
                  "(a workspace-relative path is also accepted).")


MODIFICATION_TOOLS = frozenset({"write_file", "edit_file", "remove_file", "rename_file", "run_tool_script"})
_YES_ANSWERS = ("y", "yes")
_NO_ANSWERS = ("", "n", "no")


def ask_yes_no_or_instruction(prompt, input_fn=None):
    """Ask a yes/no question that also accepts a free-text instruction.

    Returns ``(True, "")`` for y/yes, ``(False, "")`` for n/no/empty/EOF and
    ``(None, text)`` when the user typed anything else."""
    try:
        answer = (input_fn or input)(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return False, ""
    if answer.lower() in _YES_ANSWERS:
        return True, ""
    if answer.lower() in _NO_ANSWERS:
        return False, ""
    return None, answer


def ask_tool_selection(round_calls, input_fn=None):
    """Show the proposed tool calls and let the user pick some of them, or
    type an instruction for the AI instead.

    Returns ``(selected_calls, instruction)``; ``instruction`` is '' unless
    the user typed free text, in which case no call is selected."""
    print(f"\n--- AI proposes {len(round_calls)} tool calls ---")
    for idx, (name, inp) in enumerate(round_calls, 1):
        print(f"  [{idx}] {name}({json.dumps(inp)[:300]})")
    print("  [a] Execute all")
    print("  [n] Execute none")
    print("  or type an instruction for the AI instead")
    try:
        answer = (input_fn or input)("Select tool calls to execute (e.g. '1,3' or 'a') or enter an instruction: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return [], ""
    selection = answer.lower()
    if selection in ("a", "all", "y", "yes"):
        return list(round_calls), ""
    if selection in ("n", "none", "no", ""):
        return [], ""
    if re.fullmatch(r"[\d,\s]+", selection):
        picked = {int(p) - 1 for p in re.split(r"[,\s]+", selection) if p}
        return [c for i, c in enumerate(round_calls) if i in picked], ""
    return [], answer


def instruction_messages(message, call_names, instruction):
    """Chat messages telling the AI that its proposed tool calls were not run
    because the user answered with *instruction*."""
    asst = {"role": "assistant", "content": message.get('content', '') or '',
            "tool_calls": message.get('tool_calls') or []}
    thinking = (message.get('thinking') or '').strip()
    if thinking:
        asst['thinking'] = thinking
    msgs = [asst]
    for name in call_names:
        msgs.append({"role": "tool", "name": name,
                     "content": "Not executed: the user gave an instruction instead."})
    msgs.append({"role": "user", "content":
                 f"Instruction from the user (follow it, then continue the task):\n{instruction}"})
    return msgs


def _ask_tool_script_consent(script_path, args, input_fn=None):
    """Ask the user to allow execution of one specific tool script.

    Returns ``(allowed, instruction)``; a typed instruction means 'not run'."""
    arg_text = " ".join(str(a) for a in (args or [])) or "(none)"
    print("\n[ASK USER] Tool-script execution is disabled (--allow-tool-scripts not set),")
    print("           but the project rules appear to require this script:")
    print(f"             Script: {script_path}")
    print(f"             Args:   {arg_text}")
    allowed, instruction = ask_yes_no_or_instruction(
        "      Allow running this script for this session? [y/N or instruction for the AI]: ", input_fn)
    return bool(allowed), instruction


def _blocked_tool_script_message(script_name, script_path):
    """Result text returned when a tool script may not be executed."""
    shown = str(script_path) if script_path else script_name
    return (
        f"BLOCKED: execution of '{shown}' is not permitted because tool-script execution "
        "is disabled (re-run with --allow-tool-scripts, or with --interactive to be asked "
        "for permission per script). If AGENTS.md or the skill rules mark this step as "
        "required, do NOT continue and do NOT claim success: respond with a line "
        f"containing exactly [ABORT: tool-script {script_name} execution blocked]."
    )


def format_tool_display(name, inp, r, debug):
    """Format a tool result for user-facing display.

    Returns the display string, or None if the result should be skipped.
    """
    if not r:
        return None
    if name == "read_file":
        # Successful reads are already logged by the executor as a
        # "[TOOL] read_file: <path> ..." line; the [FIX] summary would be
        # redundant then.  Errors are not logged by the executor, so keep
        # those visible.
        if isinstance(r, str) and not r.startswith("Error"):
            return None
        line_count = r.count('\n')
        # Some models send file_path instead of path (alias accepted by the
        # executor) — resolve the same way so the log shows the real file.
        _p = (inp.get("path") or inp.get("file_path")) if isinstance(inp, dict) else None
        return f"read_file: {_p or '?'} ({line_count} lines)"
    if name in ("list_archive", "list_files"):
        return None
    if name == "grep":
        # Successful matches are summarized by the "[TOOL] grep ..." line the
        # executor prints; errors and the no-match note carry information the
        # executor did not print.
        if isinstance(r, str) and not r.startswith("Error") and not r.startswith("No matches"):
            return None
    if name == "read_file_from_archive":
        if not debug:
            return None
        return r[:500] + "..." if len(r) > 500 else r
    if name == "run_in_buildroot":
        # Outputs are long; show the command count and the first command.
        _cmds = inp.get("commands") if isinstance(inp, dict) else None
        if not isinstance(_cmds, list):
            _cmds = [inp.get("command", "")] if isinstance(inp, dict) else []
        _first = str(_cmds[0])[:100] if _cmds else "?"
        return f"run_in_buildroot: {len(_cmds)} command(s): {_first}"
    if r.startswith("[Fetched ") or r.startswith("web_fetch: [Fetched "):
        return r.split("\n", 1)[0]
    return r[:500] + "..." if len(r) > 500 else r


def _is_safe_archive_path(file_path):
    """Reject path-traversal inside an archive (absolute or ../ components)."""
    if os.path.isabs(file_path):
        return False
    for part in Path(file_path).parts:
        if part == '..':
            return False
    return True


def _archive_type(path):
    """Return 'tar' or 'zip' based on file extension, or None if unsupported."""
    name = path.name.lower()
    if name.endswith('.zip'):
        return 'zip'
    if any(name.endswith(e) for e in ('.tar.gz', '.tgz', '.tar.bz2', '.tar.xz', '.tar')):
        return 'tar'
    return None


def _resolve_archive_path(archive, file_path):
    """Resolve file_path within archive, trying common top-level prefix if direct lookup fails.

    GitHub tarballs have a ``{repo}-{version}/`` prefix on all entries —
    this strips that layer so callers can use bare filenames.
    """
    _lookup = (
        (lambda p: archive.getmember(p))
        if hasattr(archive, 'getmember')
        else (lambda p: archive.getinfo(p))
    )
    try:
        _lookup(file_path)
        return file_path
    except (KeyError, LookupError):
        pass
    names = (
        archive.getnames()
        if hasattr(archive, 'getnames')
        else archive.namelist()
    )
    top = None
    for name in names:
        parts = name.split('/')
        if len(parts) >= 2:
            d = parts[0]
            if top is None:
                top = d
            elif top != d:
                return file_path
    if top:
        candidate = f"{top}/{file_path}"
        try:
            _lookup(candidate)
            return candidate
        except (KeyError, LookupError):
            pass
    return file_path


def _strip_html(text):
    """Remove HTML tags, decode common entities, and collapse whitespace."""
    text = re.sub(r'<[^>]+>', ' ', text)
    text = text.replace('&amp;', '&').replace('&lt;', '<').replace('&gt;', '>')
    text = text.replace('&quot;', '"').replace('&#39;', "'").replace('&nbsp;', ' ')
    text = re.sub(r'&[#a-zA-Z0-9]+;', ' ', text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip()


def _auth_headers(url):
    """Return auth headers for known APIs. Reads tokens from environment."""
    headers = {}
    if "api.github.com" in url:
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
    return headers

def build_tools_list(interactive=False):
    """Return the standard AI tool definitions.
    When interactive=False, the ask_user tool is excluded so AI
    cannot waste a round on a question nobody will answer."""
    tools = [
        {
            "type": "function",
            "function": {
                "name": "write_file",
                "description": "Write or overwrite a file in the workspace directory. Use ONLY for large/wholesale rewrites or new files. For targeted changes, prefer edit_file to avoid accidentally dropping lines.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Path to the file (relative to workspace root)"
                        },
                        "content": {
                            "type": "string",
                            "description": "Content to write to the file"
                        }
                    },
                    "required": ["path", "content"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "edit_file",
                "description": "Apply a targeted search-and-replace edit to an existing file in the workspace. PREFER this over write_file for small, specific changes — it preserves all lines not being modified. IMPORTANT: Include enough surrounding lines (the full target line plus 1-2 lines of context before/after) so that old_string matches EXACTLY ONE location.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Path to the file (relative to workspace root)"
                        },
                        "old_string": {
                            "type": "string",
                            "description": "Exact text to search for. Include adjacent surrounding lines (full target line + 1-2 lines before/after) so that this string appears ONLY ONCE in the file."
                        },
                        "new_string": {
                            "type": "string",
                            "description": "Replacement text"
                        }
                    },
                    "required": ["path", "old_string", "new_string"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "apply_patch",
                "description": "Apply a unified diff patch to an existing file in the workspace. PREFER this over multiple edit_file calls when you need to make multiple changes to the same file — it applies all hunks in a single tool call, saving multiple round trips. The diff must be in standard unified diff format (as produced by `diff -u`). Each hunk's context lines are validated before applying.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Path to the file to patch (relative to workspace root)"
                        },
                        "diff": {
                            "type": "string",
                            "description": "Unified diff content containing one or more hunks to apply"
                        }
                    },
                    "required": ["path", "diff"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read the content of a file in the workspace directory. Optionally read a portion of the file by specifying offset and/or limit (both in characters). Only files within the workspace are allowed.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Path to the file (relative to workspace root)"
                        },
                        "offset": {
                            "type": "integer",
                            "description": "Character offset to start reading from (0-based, inclusive). If omitted, reads from the beginning."
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of characters to read. If omitted, reads to end of file."
                        }
                    },
                    "required": ["path"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "list_files",
                "description": "List files and directories in a directory within the workspace. Returns entries with trailing / for subdirectories.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Directory path (relative to workspace root)"
                        }
                    },
                    "required": ["path"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "grep",
                "description": "Search text inside files in the workspace: one file or a whole directory tree (directory scans skip hidden directories and files above 1 MB; a file given directly as path= is searched regardless of size, binary files always skipped). Tar and zip archives in the workspace, including the source tarball, are searched member by member; those hits are labelled 'archive.tar.gz!member/path:lineno:' and can be opened with read_file_from_archive. The pattern is a literal string by default; set regex=true to interpret it as a Python regular expression. Use this to scan sources, specs and tarballs instead of reading every file.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "pattern": {
                            "type": "string",
                            "description": "Text to search for (literal by default, regular expression with regex=true)"
                        },
                        "path": {
                            "type": "string",
                            "description": "File, archive or directory to search in (relative to workspace root). Defaults to '.' (the whole workspace)."
                        },
                        "regex": {
                            "type": "boolean",
                            "description": "Interpret pattern as a Python regular expression. Default false (literal match)."
                        },
                        "ignore_case": {
                            "type": "boolean",
                            "description": "Case-insensitive matching. Default true."
                        },
                        "include": {
                            "type": "string",
                            "description": "Optional glob to restrict what is searched, plain files and archive members alike (e.g. '*.spec', '*.py', '*.rs', 'CMakeLists.txt')."
                        }
                    },
                    "required": ["pattern"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "web_fetch",
                "description": "Fetch content from a remote HTTPS URL into the AI context (read-only). For release notes, API responses, or web pages. Do NOT use this to download source tarballs — use download_file instead, which saves the file to disk permanently. Only HTTPS URLs to public servers are allowed. file://, http://, ftp://, and private/local IP addresses are blocked.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "url": {
                            "type": "string",
                            "description": "The HTTPS URL to fetch"
                        }
                    },
                    "required": ["url"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "search_package",
                "description": "Look up openSUSE/SLE packages via the gitexplorer.opensuse.org API. ALWAYS use this instead of web_fetch when you need the real package name for a BuildRequires/Requires: search_by='file' finds the packages providing a given file path (e.g. query '/usr/bin/protoc' → the protobuf devel package), search_by='name' finds packages whose name contains the query. NEVER write a file path such as /usr/bin/protoc as a dependency name — resolve it with this tool and require the returned PACKAGE name.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "File path (with search_by='file') or package-name substring (with search_by='name')"
                        },
                        "search_by": {
                            "type": "string",
                            "enum": ["name", "file"],
                            "description": "'file' to find packages providing a file, 'name' to search package names. Defaults to 'name'."
                        }
                    },
                    "required": ["query"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "download_file",
                "description": "Download a file from a remote HTTPS URL and save it to the workspace directory. Use this for source tarballs — unlike web_fetch, this saves the file permanently to disk. Only safe HTTPS URLs are allowed.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "url": {
                            "type": "string",
                            "description": "The HTTPS URL to download"
                        },
                        "filename": {
                            "type": "string",
                            "description": "Filename to save as (relative to workspace root)"
                        }
                    },
                    "required": ["url", "filename"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "update_assets",
                "description": "Update remote assets in the workspace directory by running `/usr/lib/build/download_assets --update <dir>`. Call this AFTER modifying `#!RemoteAsset:` or `#!CreateArchive` lines in the spec file to regenerate the asset metadata and re-download any changed sources.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "directory": {
                            "type": "string",
                            "description": "Directory to update assets in (relative to workspace root). Use '.' for the workspace root."
                        }
                    },
                    "required": ["directory"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "git_command",
                "description": "Execute a git command within the workspace directory. Only local git operations are allowed.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {
                            "type": "string",
                            "description": "The git command to execute (e.g., 'git submodule add https://example.com/repo.git path/to/submodule')"
                        }
                    },
                    "required": ["command"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "run_tool_script",
                "description": "Execute a user-owned project script inside the workspace. Pass either a bare script name (looked up in tool-scripts/, skills/, .agents/skills/ and _agents/skills/) or a workspace-relative path inside one of those directories, exactly as written in AGENTS.md, e.g. .agents/skills/post-update.sh. Scripts are only executable from those directories; never create your own scripts and try to run them.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "script_name": {
                            "type": "string",
                            "description": "Bare script name (e.g. 'setup.sh') or a workspace-relative path such as '.agents/skills/post-update.sh'"
                        },
                        "args": {
                            "type": "array",
                            "description": "Optional arguments to pass to the script"
                        }
                    },
                    "required": ["script_name"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "remove_file",
                "description": "Remove/delete a file from the workspace directory. Only files within the workspace are allowed.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Path to the file to remove (relative to workspace root)"
                        }
                    },
                    "required": ["path"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "rename_file",
                "description": "Rename or move a file within the workspace directory. Both source and destination must be within the workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "source": {
                            "type": "string",
                            "description": "Current path of the file (relative to workspace root)"
                        },
                        "destination": {
                            "type": "string",
                            "description": "New path for the file (relative to workspace root)"
                        }
                    },
                    "required": ["source", "destination"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "list_archive",
                "description": "List files inside a compressed archive (tar.gz, tar.bz2, tar.xz, tar, zip) in the workspace. Returns paths relative to archive root. Optionally filter with a glob pattern.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "archive_path": {
                            "type": "string",
                            "description": "Path to the archive file (relative to workspace root)"
                        },
                        "pattern": {
                            "type": "string",
                            "description": "Optional glob filter (e.g. '*.md', '**/*.py'). Only matching entries are returned."
                        }
                    },
                    "required": ["archive_path"]
                }
            }
        },
        {
            "type": "function",
            "function": {
                "name": "read_file_from_archive",
                "description": "Read a specific file from inside a compressed archive (tar.gz, tar.bz2, tar.xz, tar, zip) in the workspace. Optionally read a portion by specifying offset and/or limit (both in characters). Symlinks, hardlinks, files over 500 KB, and paths with ../ are rejected for security.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "archive_path": {
                            "type": "string",
                            "description": "Path to the archive file (relative to workspace root)"
                        },
                        "file_path": {
                            "type": "string",
                            "description": "Path to the file inside the archive"
                        },
                        "offset": {
                            "type": "integer",
                            "description": "Character offset to start reading from (0-based, inclusive). If omitted, reads from the beginning."
                        },
                        "limit": {
                            "type": "integer",
                            "description": "Maximum number of characters to read. If omitted, reads to end of file."
                        }
                    },
                    "required": ["archive_path", "file_path"]
                }
            }
        }
    ]
    if interactive:
        tools.append({
            "type": "function",
            "function": {
                "name": "ask_user",
                "description": "Ask the user a clarifying question and get their answer. Use this when you need more information to proceed, e.g., choosing between options or confirming details.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "question": {
                            "type": "string",
                            "description": "The question to ask the user"
                        }
                    },
                    "required": ["question"]
                }
            }
        })
    return tools


# Terminal tool, added by LlmAnalyzer.call_with_tools (not by build_tools_list):
# it lets the model end a tool loop with a tool call instead of a text reply,
# so servers can be told that every reply MUST be a tool call.
FINISH_TOOL_NAME = "finish"
FINISH_STATUSES = ("done", "nothing-to-do", "already-at-version", "abort")
FINISH_TOOL = {
    "type": "function",
    "function": {
        "name": FINISH_TOOL_NAME,
        "description": "End the task. Call this instead of replying with text once no further tool calls are needed: status=done when the work is complete, nothing-to-do when nothing had to be changed, already-at-version when the spec already has the target version, abort when a required step cannot be performed (put the reason in summary).",
        "parameters": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": list(FINISH_STATUSES),
                    "description": "Outcome of the task"
                },
                "summary": {
                    "type": "string",
                    "description": "Short summary of what was done, or the reason for abort"
                }
            },
            "required": ["status"]
        }
    }
}

# Build-environment investigation tool. NOT part of build_tools_list: the fix
# loop adds it only while a live BuildrootRunner is wired into
# execute_tool_calls (deep analysis during --fix), since it can only work
# against the build root of a failed build.
RUN_IN_BUILDROOT_TOOL = {
    "type": "function",
    "function": {
        "name": "run_in_buildroot",
        "description": "Run shell commands inside the RPM build environment where the last build of this package failed (same VM/chroot: source tree, installed BuildRequires, partial build results). The FIRST call re-creates the build environment and waits for the shell, which can take several minutes — use it only when the build log alone is not enough. Commands run sequentially in ONE persistent shell, so a cd in one command applies to the later ones. Batch 1-8 related commands into a single call instead of one call per command. Useful: ls/find under ~/rpmbuild/BUILD/ and ~/rpmbuild/SOURCES/, rpm -q, pkg-config --list-all, ldd; 'rpmbuild -bi --short-circuit ~/rpmbuild/SOURCES/<pkg>.spec' re-runs only %install and %files checking. Files changed in this shell are NOT part of the package — apply real fixes with edit_file/write_file in the workspace.",
        "parameters": {
            "type": "object",
            "properties": {
                "commands": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Shell command lines to run in the build environment, in order (max 8 per call)"
                }
            },
            "required": ["commands"]
        }
    }
}


def _extract_header(content):
    """Extract leading comment block (lines starting with '# ') and the rest of the content.
    Lines starting with '#!' (shebangs) are NOT treated as copyright header lines."""
    lines = content.split('\n')
    header_lines = []
    rest_start = 0
    for i, line in enumerate(lines):
        if line.startswith('# ') or line == '#':
            header_lines.append(line)
        else:
            rest_start = i
            break
    else:
        rest_start = len(lines)
    return '\n'.join(header_lines), '\n'.join(lines[rest_start:])


_SNAPSHOT_MAX_SIZE = 1024 * 1024  # text files above 1 MB are not diffed


def _snapshot_text_files(dirs):
    """Map path -> text content of the small text files directly in `dirs`.
    Used to make changes by external programs (tool scripts, format_spec_file)
    visible, since they bypass the diff of write_file/edit_file."""
    snap = {}
    for d in dirs:
        try:
            entries = list(Path(d).iterdir())
        except OSError:
            continue
        for p in entries:
            if p in snap or p.name.endswith(_ARCHIVE_EXTS) or p.suffix in ('.obscpio', '.cpio'):
                continue
            try:
                if not p.is_file() or p.stat().st_size > _SNAPSHOT_MAX_SIZE:
                    continue
                snap[p] = p.read_text(encoding='utf-8')
            except (OSError, UnicodeDecodeError):
                continue
    return snap


def _report_snapshot_changes(before, dirs, prefix="[TOOL]"):
    """Show diffs for files changed since `before`; return changed file names."""
    after = _snapshot_text_files(dirs)
    changed = []
    for p in sorted(set(before) | set(after)):
        old, new = before.get(p), after.get(p)
        if old == new:
            continue
        if new is None:
            print(f"{prefix} {p.name} was " +
                  ("replaced by a binary or large file" if p.exists() else "removed"))
        else:
            show_diff(old or "", new, p, prefix=prefix)
        changed.append(p.name)
    return changed


_PATCH_LINE_RE = re.compile(r'^\s*Patch\d*\s*:\s*(\S+)', re.MULTILINE)


def _spec_patch_refs(text):
    """Set of file names referenced by Patch/PatchN: lines in a spec file."""
    return {m.group(1) for m in _PATCH_LINE_RE.finditer(text)}


def _patch_removal_hint(old_text, new_text, spec_path):
    """Return a hint appended to the tool result when Patch: lines vanished.

    openSUSE policy: a removed patch must also be deleted from disk and the
    .changes entry must name the exact patch filename with a reason. Neither
    is enforced mechanically here — the hint reminds the AI to do both."""
    if spec_path.suffix != '.spec':
        return ""
    dropped = sorted(_spec_patch_refs(old_text) - _spec_patch_refs(new_text))
    if not dropped:
        return ""
    orphans = [n for n in dropped if (spec_path.parent / Path(n).name).is_file()]
    changes_text = ""
    for cf in spec_path.parent.glob("*.changes"):
        try:
            changes_text += cf.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
    unmentioned = [n for n in dropped if Path(n).name not in changes_text]
    if not orphans and not unmentioned:
        return ""
    msg = f"\n[pbuild-ai] Patch reference(s) removed from {spec_path.name}: {', '.join(dropped)}."
    if orphans:
        msg += (f" Still on disk: {', '.join(orphans)} — these orphaned patch files must be "
                "deleted with remove_file as well.")
    if unmentioned:
        msg += (f" openSUSE policy: the .changes entry must name {', '.join(unmentioned)} and "
                "state why the patch was removed (e.g. 'Remove foo.patch (fixed upstream)').")
    return msg


def _spec_write_hints(file_path, new_text):
    """Collect content hints from skills for a spec file the AI just wrote.

    The packaging policy lives in the skills — e.g. unresolvable_skill flags
    file-path BuildRequires and appends the gitexplorer provider candidates.
    A failing skill must never break the file write, so hints are best
    effort."""
    hint = ""
    try:
        from pbuild_ai.skills.unresolvable_skill import spec_write_hint
        hint += spec_write_hint(file_path, new_text) or ""
    except Exception:
        pass
    return hint


_GREP_MAX_MATCHES = 100
_GREP_MAX_LINE_CHARS = 300
_GREP_MAX_FILES = 5000
_GREP_MEMBER_MAX_SIZE = 512 * 1024       # per archive member
_GREP_ARCHIVE_MAX_SIZE = 64 * 1024 * 1024  # archives on disk above this are skipped
_GREP_TOTAL_SCAN_BYTES = 64 * 1024 * 1024  # total scan budget per call


def _grep_target_files(root, workspace=None):
    """Files to grep: a single file, or a directory tree with hidden
    directories and files that escape the workspace through a symlink skipped.
    Archives are included — _grep_documents() searches their members."""
    if root.is_file():
        yield root
        return
    for dirpath, dirnames, filenames in os.walk(root):
        # Hidden dirs (.git, .osc, .pc, .pbuild) hold no project source; _build.*
        # is the local build result dir (a root tree, same rule as the change
        # diff in llm_client). Pointing path= at one of them still works.
        dirnames[:] = sorted(d for d in dirnames
                             if not d.startswith('.') and not d.startswith('_build.'))
        for name in sorted(filenames):
            f = Path(dirpath) / name
            if workspace is not None:
                try:
                    # Same rule as WorkspaceManager._is_safe_path: resolve
                    # symlinks and stay inside the workspace — a link to
                    # /etc/passwd must not leak external content.
                    if not f.resolve(strict=False).is_relative_to(workspace):
                        continue
                except (OSError, ValueError):
                    continue
            yield f


def _grep_member_ok(name, include):
    if not include:
        return True
    base = name.rsplit('/', 1)[-1]
    return fnmatch.fnmatch(base, include) or fnmatch.fnmatch(name, include)


def _archive_member_texts(archive_path, include):
    """Yield (member_name, data) for the file members of a tar/zip archive.
    Members above _GREP_MEMBER_MAX_SIZE are skipped; a broken archive or
    member ends its iteration silently."""
    try:
        if archive_path.name.endswith('.zip'):
            with zipfile.ZipFile(archive_path) as zf:
                for info in zf.infolist():
                    if info.is_dir() or info.file_size > _GREP_MEMBER_MAX_SIZE:
                        continue
                    if not _grep_member_ok(info.filename, include):
                        continue
                    try:
                        with zf.open(info) as fh:
                            yield info.filename, fh.read(_GREP_MEMBER_MAX_SIZE)
                    except (OSError, RuntimeError):
                        continue
        else:
            with tarfile.open(archive_path, 'r:*') as tar:
                for member in tar:
                    if not member.isfile() or member.size > _GREP_MEMBER_MAX_SIZE:
                        continue
                    if not _grep_member_ok(member.name, include):
                        continue
                    try:
                        fh = tar.extractfile(member)
                        if fh is not None:
                            yield member.name, fh.read(_GREP_MEMBER_MAX_SIZE)
                    except (OSError, tarfile.TarError):
                        continue
    except (tarfile.TarError, zipfile.BadZipFile, zipfile.LargeZipFile,
            EOFError, OSError):
        return


def _grep_documents(search_path, include, workspace, stats):
    """Yield (label, data) text documents to grep: plain workspace files plus
    the members of tar/zip archives — the source tarball included — labelled
    'archive.tar.gz!member/path' so a hit can be re-read via
    read_file_from_archive. `include` filters file names and member names.
    Plain files above _SNAPSHOT_MAX_SIZE are skipped unless search_path IS
    that one file (an explicitly targeted big file, e.g. a staged
    --from-log copy, stays greppable within the byte budget).
    `stats` tracks scanned documents/bytes and flags truncation (file count
    and byte budget)."""
    for f in _grep_target_files(search_path, workspace):
        try:
            if not f.is_file():
                continue
            size = f.stat().st_size
        except OSError:
            continue
        rel = f.relative_to(workspace) if f.is_relative_to(workspace) else f
        if any(f.name.endswith(ext) for ext in _ARCHIVE_EXTS):
            if size > _GREP_ARCHIVE_MAX_SIZE:
                continue
            for member, data in _archive_member_texts(f, include):
                if stats["docs"] >= _GREP_MAX_FILES or stats["bytes"] >= _GREP_TOTAL_SCAN_BYTES:
                    stats["truncated"] = True
                    return
                stats["docs"] += 1
                stats["bytes"] += len(data)
                yield f"{rel}!{member}", data
            continue
        if f.name.endswith(('.obscpio', '.cpio')):
            continue
        if include and not (fnmatch.fnmatch(f.name, include)
                            or fnmatch.fnmatch(str(rel), include)):
            continue
        if size > _SNAPSHOT_MAX_SIZE:
            # Tree scans skip files above 1 MB; a file the caller explicitly
            # pointed path= at is searched regardless of size (within the
            # total scan budget) — e.g. a multi-megabyte staged --from-log
            # copy must stay greppable.
            if not search_path.is_file() or size > _GREP_TOTAL_SCAN_BYTES:
                continue
        if stats["docs"] >= _GREP_MAX_FILES or stats["bytes"] >= _GREP_TOTAL_SCAN_BYTES:
            stats["truncated"] = True
            return
        stats["docs"] += 1
        try:
            yield str(rel), f.read_bytes()
        except OSError:
            continue


def _grep_matcher(pattern, regex, ignore_case):
    """Return (match_line, error); match_line(line) -> bool."""
    if regex:
        try:
            compiled = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
        except re.error as exc:
            return None, f"Error: grep: invalid regular expression {pattern!r}: {exc}"
        return (lambda line, _m=compiled: _m.search(line) is not None), None
    needle = pattern.lower() if ignore_case else pattern
    return (lambda line, _n=needle, _ic=ignore_case:
            (_n in line.lower()) if _ic else (_n in line)), None


# Independent read-only tools may run concurrently: they never change the
# workspace, so a model that batches several of them into one round gets all
# answers in the time of the slowest one. Everything that writes files,
# executes scripts or talks to the user always runs strictly sequentially.
_PARALLEL_SAFE_TOOLS = frozenset({
    "read_file", "list_files", "grep", "web_fetch", "search_package",
    "list_archive", "read_file_from_archive",
})
_MAX_PARALLEL = 8


def _plan_tool_chunks(names):
    """Split tool-call indices into execution chunks, covering the calls in
    their original order.

    Maximal runs of at least two consecutive read-only calls become one
    parallel chunk; everything else is grouped into sequential chunks so the
    engine keeps its cross-call state (e.g. _spec_dir tracking after a
    write_file) within them."""
    chunks = []
    i = 0
    n = len(names)
    while i < n:
        j = i
        while j < n and names[j] in _PARALLEL_SAFE_TOOLS:
            j += 1
        if j - i > 1:
            chunks.append((list(range(i, j)), True))
            i = j
            continue
        # Sequential run: extend until the next parallel-eligible read run.
        j = i + 1
        while j < n:
            if names[j] in _PARALLEL_SAFE_TOOLS:
                k = j
                while k < n and names[k] in _PARALLEL_SAFE_TOOLS:
                    k += 1
                if k - j > 1:
                    break
            j += 1
        chunks.append((list(range(i, j)), False))
        i = j
    return chunks


def execute_tool_calls(tool_calls, manager, workspace_dir, allow_tool_scripts=False, interactive=False, debug=False, buildroot_runner=None):
    """Execute tool calls returned by AI. Returns list of tool results.

    Independent read-only calls that the model batched into one round run
    concurrently (up to _MAX_PARALLEL); state-changing calls always run alone,
    in order. The returned results keep the order of tool_calls."""
    results = [None] * len(tool_calls)
    names = [name for name, _ in tool_calls]
    for indices, parallel in _plan_tool_chunks(names):
        if parallel:
            with ThreadPoolExecutor(max_workers=min(_MAX_PARALLEL, len(indices))) as pool:
                futures = {
                    pool.submit(_execute_tool_calls_seq, [tool_calls[_i]], manager, workspace_dir,
                                allow_tool_scripts, interactive, debug, buildroot_runner): _i
                    for _i in indices}
                for fut, _i in futures.items():
                    try:
                        _res = fut.result()
                        results[_i] = _res[0] if _res else f"Error: {names[_i]} produced no result"
                    except Exception as e:
                        # Isolate a failing parallel call: its siblings and the
                        # caller's index alignment must survive.
                        results[_i] = f"Error executing {names[_i]}: {e}"
        else:
            seq_results = _execute_tool_calls_seq([tool_calls[_i] for _i in indices], manager,
                                                  workspace_dir, allow_tool_scripts, interactive,
                                                  debug, buildroot_runner)
            for _k, _i in enumerate(indices):
                results[_i] = (seq_results[_k] if _k < len(seq_results)
                               else f"Error: {names[_i]} produced no result")
    return results


def _execute_tool_calls_seq(tool_calls, manager, workspace_dir, allow_tool_scripts=False, interactive=False, debug=False, buildroot_runner=None):
    """Sequential tool engine — the single source of tool semantics. Must not
    be called concurrently for calls that share state; the execute_tool_calls
    wrapper only ever runs independent read-only calls in parallel."""
    results = []
    workspace = Path(workspace_dir).resolve()
    _spec_dir = workspace  # tracks spec directory for subsequent lookups
    for tool_name, tool_input in tool_calls:
        if tool_name == "write_file":
            path = tool_input.get("path")
            content = tool_input.get("content", "")
            if not path:
                # If content looks like a spec file, try to infer path
                inferred = None
                content_start = content.strip()[:200].lower()
                if "spec file for package" in content_start or content_start.startswith("name:"):
                    spec_files = sorted(_spec_dir.glob("*.spec"))
                    if len(spec_files) == 1:
                        inferred = spec_files[0].name
                    elif spec_files:
                        m = re.search(r'spec file for package\s+(\S+)', content) or re.search(r'^Name:\s*(\S+)', content, re.MULTILINE)
                        if m:
                            pkg = m.group(1)
                            for sf in spec_files:
                                if sf.stem == pkg or sf.stem == f"python-{pkg}":
                                    inferred = sf.name
                                    break
                        if not inferred:
                            inferred = spec_files[0].name if spec_files else None
                if inferred:
                    path = inferred
                    tool_input["path"] = inferred
                    print(f"[TOOL] write_file: inferred path='{inferred}' from content")
            if not path:
                keys = list(tool_input.keys())
                results.append(f"Error: write_file: missing 'path'. Got keys: {keys}. Must have 'path' (relative path) and 'content'.")
                continue
            if "content" not in tool_input or not isinstance(tool_input["content"], str):
                keys = list(tool_input.keys())
                results.append(f"Error: write_file: missing 'content'. Got keys: {keys}. Must have 'path' (relative path) and 'content'.")
                continue
            file_path = resolve_path(path, workspace_dir, for_write=True)
            if file_path is None or not manager._is_safe_path(file_path):
                results.append(f"Error: {tool_input['path']} is outside the workspace directory.")
                continue
            _blocked = _write_blocked_reason(file_path, workspace, "write to", shown=tool_input['path'])
            if _blocked:
                results.append(_blocked)
                continue
            try:
                old = manager.read_file_safe(file_path) if file_path.exists() else ""
            except Exception:
                old = ""
            # Preserve copyright header in .spec files
            if old and file_path.suffix == '.spec':
                old_header, _ = _extract_header(old)
                new_header, new_rest = _extract_header(tool_input["content"])
                if old_header and new_header and old_header != new_header:
                    tool_input["content"] = old_header + '\n' + new_rest
                    print(f"[TOOL] Preserved copyright header in {tool_input['path']}")
            show_diff(old, tool_input["content"], file_path, prefix="[TOOL]")
            file_path.parent.mkdir(parents=True, exist_ok=True)
            with open(file_path, 'w', encoding='utf-8') as f:
                f.write(tool_input["content"])
            print(f"[TOOL] write_file: {tool_input['path']}")
            results.append(f"OK: Wrote {tool_input['path']}"
                           + _patch_removal_hint(old, tool_input["content"], file_path)
                           + _spec_write_hints(file_path, tool_input["content"]))
            # Track spec directory for subsequent tool call lookups
            if file_path.suffix == '.spec':
                _spec_dir = file_path.parent
                fmt_cmd = [_FORMAT_SPEC_FILE_PATH, str(file_path.parent)]
                try:
                    fmt_result = subprocess.run(fmt_cmd, capture_output=True, text=True, timeout=30)
                    if fmt_result.returncode == 0:
                        formatted = file_path.read_text(encoding='utf-8')
                        if formatted != tool_input["content"]:
                            show_diff(tool_input["content"], formatted, file_path, prefix="[TOOL]")
                            print(f"[TOOL] format_spec_file: normalized {tool_input['path']}")
                except (FileNotFoundError, subprocess.TimeoutExpired, PermissionError):
                    pass
        elif tool_name == "edit_file":
            path = tool_input.get("path")
            old_string = tool_input.get("old_string")
            new_string = tool_input.get("new_string", "")
            if not path:
                results.append(f"Error: edit_file: missing 'path'. Got keys: {list(tool_input.keys())}.")
                continue
            if not old_string:
                results.append(f"Error: edit_file: missing 'old_string'. Got keys: {list(tool_input.keys())}.")
                continue
            file_path = resolve_path(path, workspace_dir)
            if file_path is None or not manager._is_safe_path(file_path):
                results.append(f"Error: {path} is outside the workspace directory.")
                continue
            _blocked = _write_blocked_reason(file_path, workspace, "edit files in", shown=path)
            if _blocked:
                results.append(_blocked)
                continue
            if not file_path.exists():
                results.append(f"Error: File not found: {path}")
                continue
            try:
                content = manager.read_file_safe(file_path)
            except Exception as e:
                results.append(f"Error reading file: {e}")
                continue
            count = content.count(old_string)
            if count == 0:
                results.append(f"Error: edit_file: old_string not found in {path}")
                continue
            if count > 1:
                results.append(f"Error: edit_file: old_string found {count} times in {path}. Provide more context to make the match unique.")
                continue
            new_content = content.replace(old_string, new_string, 1)
            if content == new_content:
                results.append(f"OK: No change (old_string == new_string in {path})")
                continue
            show_diff(content, new_content, file_path, prefix="[TOOL]")
            with open(file_path, 'w', encoding='utf-8') as f:
                f.write(new_content)
            print(f"[TOOL] edit_file: {path} (1 match replaced)")
            results.append(f"OK: Edited {path}"
                           + _patch_removal_hint(content, new_content, file_path)
                           + _spec_write_hints(file_path, new_content))
            # Track spec directory for subsequent tool call lookups
            if file_path.suffix == '.spec':
                _spec_dir = file_path.parent
                fmt_cmd = ["/usr/lib/obs/service/format_spec_file", str(file_path.parent)]
                try:
                    fmt_result = subprocess.run(fmt_cmd, capture_output=True, text=True, timeout=30)
                    if fmt_result.returncode == 0:
                        formatted = file_path.read_text(encoding='utf-8')
                        if formatted != new_content:
                            show_diff(new_content, formatted, file_path, prefix="[TOOL]")
                            print(f"[TOOL] format_spec_file: normalized {path}")
                except (FileNotFoundError, subprocess.TimeoutExpired, PermissionError):
                    pass
        elif tool_name == "apply_patch":
            path = tool_input.get("path")
            diff_text = tool_input.get("diff", "")
            if not path:
                results.append(f"Error: apply_patch: missing 'path'. Got keys: {list(tool_input.keys())}.")
                continue
            if not diff_text:
                results.append(f"Error: apply_patch: missing 'diff'. Got keys: {list(tool_input.keys())}.")
                continue
            file_path = resolve_path(path, workspace_dir)
            if file_path is None or not manager._is_safe_path(file_path):
                results.append(f"Error: {path} is outside the workspace directory.")
                continue
            _blocked = _write_blocked_reason(file_path, workspace, "patch files in", shown=path)
            if _blocked:
                results.append(_blocked)
                continue
            if not file_path.exists():
                results.append(f"Error: File not found: {path}")
                continue
            try:
                content = manager.read_file_safe(file_path)
            except Exception as e:
                results.append(f"Error reading file: {e}")
                continue
            # Parse unified diff hunks and apply
            hunk_re = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@')
            hunks = []
            for line in diff_text.split('\n'):
                m = hunk_re.match(line)
                if m:
                    hunks.append({
                        'old_start': int(m.group(1)),
                        'old_count': int(m.group(2)) if m.group(2) else 1,
                        'new_start': int(m.group(3)),
                        'new_count': int(m.group(4)) if m.group(4) else 1,
                        'lines': [],
                    })
                elif hunks:
                    if line.startswith('\\'):
                        continue
                    hunks[-1]['lines'].append(line)
            if not hunks:
                results.append(f"Error: apply_patch: no valid hunks found in diff for {path}")
                continue
            # Validate and apply hunks bottom-to-top so line numbers stay valid
            result_lines = content.split('\n')
            for hunk in reversed(hunks):
                old_start = hunk['old_start']
                lines = hunk['lines']
                # Build old-section sequence (context + removed) and new-section (context + added)
                old_section = []
                new_section = []
                for line in lines:
                    if len(line) == 0:
                        continue
                    prefix = line[0]
                    rest = line[1:]
                    if prefix == '-':
                        old_section.append(rest)
                    elif prefix == '+':
                        new_section.append(rest)
                    elif prefix == ' ':
                        old_section.append(rest)
                        new_section.append(rest)
                file_idx = old_start - 1
                if file_idx < 0:
                    results.append(f"Error: apply_patch: hunk start line {old_start} is before file start in {path}")
                    break
                if file_idx + len(old_section) > len(result_lines):
                    results.append(f"Error: apply_patch: hunk at line {old_start} extends past end of file in {path}")
                    break
                for i, expected in enumerate(old_section):
                    actual = result_lines[file_idx + i]
                    if actual != expected:
                        results.append(
                            f"Error: apply_patch: context mismatch at line {file_idx + i + 1} in {path}: "
                            f"expected {expected!r}, got {actual!r}"
                        )
                        break
                else:
                    # All matched — apply the replacement
                    result_lines[file_idx:file_idx + len(old_section)] = new_section
                    continue
                break
            else:
                # All hunks applied successfully
                new_content = '\n'.join(result_lines)
                if content == new_content:
                    results.append(f"OK: No change (patch resulted in identical content for {path})")
                    continue
                # Preserve copyright header in .spec files (same as write_file)
                if file_path.suffix == '.spec':
                    old_header, _ = _extract_header(content)
                    new_header, new_rest = _extract_header(new_content)
                    if old_header and new_header and old_header != new_header:
                        new_content = old_header + '\n' + new_rest
                        print(f"[TOOL] Preserved copyright header in {path}")
                show_diff(content, new_content, file_path, prefix="[TOOL]")
                with open(file_path, 'w', encoding='utf-8') as f:
                    f.write(new_content)
                print(f"[TOOL] apply_patch: {path} ({len(hunks)} hunk(s) applied)")
                results.append(f"OK: Patched {path}"
                               + _patch_removal_hint(content, new_content, file_path)
                               + _spec_write_hints(file_path, new_content))
                if file_path.suffix == '.spec':
                    _spec_dir = file_path.parent
                    fmt_cmd = [_FORMAT_SPEC_FILE_PATH, str(file_path.parent)]
                    try:
                        fmt_result = subprocess.run(fmt_cmd, capture_output=True, text=True, timeout=30)
                        if fmt_result.returncode == 0:
                            formatted = file_path.read_text(encoding='utf-8')
                            if formatted != new_content:
                                show_diff(new_content, formatted, file_path, prefix="[TOOL]")
                                print(f"[TOOL] format_spec_file: normalized {path}")
                    except (FileNotFoundError, subprocess.TimeoutExpired, PermissionError):
                        pass
        elif tool_name == "read_file":
            # Some models confuse read_file with read_file_from_archive and
            # send 'file_path' instead of 'path' — accept it as an alias.
            path = tool_input.get("path") or tool_input.get("file_path")
            if not path:
                results.append(f"Error: read_file: missing 'path'. Got keys: {list(tool_input.keys())}.")
                continue
            file_path = resolve_path(path, workspace_dir)
            if file_path is None or not manager._is_safe_path(file_path):
                results.append(f"Error: {tool_input['path']} is outside the workspace directory.")
                continue
            try:
                content = manager.read_file_safe(file_path)
                offset = tool_input.get("offset")
                limit = tool_input.get("limit")
                if offset is not None or limit is not None:
                    start = offset if offset is not None else 0
                    end = start + limit if limit is not None else None
                    content = content[start:end]
                print(f"[TOOL] read_file: {tool_input['path']}" +
                      (f" (offset={offset}, limit={limit})" if offset is not None or limit is not None else ""))
                results.append(content)
            except FileNotFoundError:
                results.append(f"Error: File not found: {tool_input['path']}")
            except Exception as e:
                results.append(f"Error reading file: {e}")
        elif tool_name == "list_files":
            path = tool_input.get("path")
            if not path:
                results.append(f"Error: list_files: missing 'path'. Got keys: {list(tool_input.keys())}.")
                continue
            dir_path = resolve_path(path, workspace_dir)
            if dir_path is None or not manager._is_safe_path(dir_path):
                results.append(f"Error: {tool_input['path']} is outside the workspace directory.")
                continue
            if not dir_path.is_dir():
                results.append(f"Error: Not a directory: {tool_input['path']}")
                continue
            try:
                entries = []
                for entry in sorted(dir_path.iterdir()):
                    suffix = "/" if entry.is_dir() else ""
                    entries.append(f"{entry.name}{suffix}")
                print(f"[TOOL] list_files: {tool_input['path']} ({len(entries)} entries)")
                results.append("\n".join(entries) if entries else "(empty directory)")
            except Exception as e:
                results.append(f"Error listing directory: {e}")
        elif tool_name == "grep":
            pattern = tool_input.get("pattern")
            if not pattern:
                results.append("Error: grep: missing 'pattern'.")
                continue
            target = (tool_input.get("path") or ".").strip() or "."
            search_path = resolve_path(target, workspace_dir)
            if search_path is None or not manager._is_safe_path(search_path):
                results.append(f"Error: {target} is outside the workspace directory.")
                continue
            if not search_path.exists():
                results.append(f"Error: grep: path not found: {target}")
                continue
            match_line, err = _grep_matcher(pattern, bool(tool_input.get("regex")),
                                            bool(tool_input.get("ignore_case", True)))
            if err:
                results.append(err)
                continue
            out, stats = [], {"docs": 0, "bytes": 0, "truncated": False}
            for label, data in _grep_documents(search_path, tool_input.get("include"),
                                               workspace, stats):
                if b'\x00' in data[:8192]:
                    continue  # binary file or member
                for lineno, line in enumerate(data.decode('utf-8', errors='replace').splitlines(), 1):
                    if match_line(line):
                        out.append(f"{label}:{lineno}: {line.strip()[:_GREP_MAX_LINE_CHARS]}")
                        if len(out) >= _GREP_MAX_MATCHES:
                            stats["truncated"] = True
                            break
                if stats["truncated"]:
                    break
            truncated = stats["truncated"]
            if out:
                print(f"[TOOL] grep '{pattern}': {len(out)} match(es) in {target}")
                if truncated:
                    out.append(f"[truncated at {len(out)} matches — narrow the pattern, path or include filter]")
                results.append("\n".join(out))
            else:
                note = " (search stopped at the scan limit — narrow path or include)" if truncated else "."
                results.append(f"No matches for '{pattern}' in {target}{note}")
        elif tool_name == "web_fetch":
            url = tool_input.get("url")
            if not url:
                results.append("Error: web_fetch requires a 'url' argument")
                continue
            safe, result = is_safe_url(url)
            if not safe:
                results.append(f"Error: {result}")
                continue
            try:
                req = urllib.request.Request(url, headers=_auth_headers(url))
                with Spinner(prefix="[TOOL] web_fetch", color=GREEN):
                    with urllib.request.urlopen(req, timeout=30) as response:
                        content = response.read().decode("utf-8", errors="replace")
                    stripped = _strip_html(content)
                    display = stripped[:100000] if len(stripped) < len(content) else content[:100000]
                    print(f"[TOOL] web_fetch: {url} ({len(content)} bytes -> {len(stripped)} stripped)")
                    results.append(f"[Fetched {len(content)} bytes from {url}]\n{display}")
            except Exception as e:
                msg = f"Error fetching {url}: {e}"
                if "api.github.com" in url and hasattr(e, 'code') and e.code == 403:
                    if not os.environ.get("GITHUB_TOKEN") and not os.environ.get("GH_TOKEN"):
                        msg += " [HINT] Set GITHUB_TOKEN env var to increase GitHub API rate limits."
                results.append(msg)
        elif tool_name == "search_package":
            query = (tool_input.get("query") or "").strip()
            search_by = (tool_input.get("search_by") or "name").strip().lower()
            if not query:
                results.append("Error: search_package requires a 'query' argument.")
                continue
            if search_by not in ("name", "file"):
                results.append(f"Error: search_package: unknown search_by '{search_by}' — use 'name' or 'file'.")
                continue
            try:
                from pbuild_ai.query_gitexplorer import query_package_by_file, query_package_by_name, format_results
                with Spinner(prefix="[TOOL] search_package", color=GREEN):
                    if search_by == "file":
                        found = query_package_by_file(query)
                    else:
                        found = query_package_by_name(query)
            except Exception as e:
                results.append(f"Error: search_package: gitexplorer query failed: {e}")
                continue
            if found:
                print(f"[TOOL] search_package: {search_by} '{query}' -> {len(found)} package(s)")
                if search_by == "file":
                    results.append(f"Packages providing '{query}' — use one of these PACKAGE NAMES "
                                   f"as BuildRequires, never the file path itself:\n"
                                   + format_results(found))
                else:
                    results.append(f"Packages whose name matches '{query}':\n" + format_results(found))
            else:
                results.append(f"No packages found for {search_by} '{query}' in any openSUSE/SLE repo. "
                               "Do NOT invent a file-path dependency — try a broader query "
                               "(e.g. the library or tool name without version) or search_by='file'.")
        elif tool_name == "download_file":
            url = tool_input.get("url")
            filename = tool_input.get("filename")
            if not url:
                results.append("Error: download_file requires a 'url' argument")
                continue
            if not filename:
                results.append("Error: download_file requires a 'filename' argument")
                continue

            # Expand RPM macros (%{name}, %{version}, etc.) using spec files in the tracked directory
            if "%{" in filename:
                macros = {}
                for spec_file in sorted(_spec_dir.glob("*.spec")):
                    spec_text = spec_file.read_text(encoding="utf-8", errors="replace")
                    for m in re.finditer(r'^(Name|Version):\s*(\S+)', spec_text, re.MULTILINE):
                        macros[m.group(1).lower()] = m.group(2)
                expanded = filename
                for key, val in macros.items():
                    expanded = expanded.replace(f"%{{{key}}}", val)
                expanded = expanded.replace(f"%{{version}}", macros.get("version", ""))
                if expanded != filename:
                    print(f"[TOOL] download_file: expanded RPM macros: '{filename}' -> '{expanded}'")
                    filename = expanded
                    tool_input["filename"] = expanded
            safe, result = is_safe_url(url)
            if not safe:
                results.append(f"Error: {result}")
                continue
            file_path = resolve_path(filename, workspace_dir, for_write=True)
            if file_path is None or not manager._is_safe_path(file_path):
                results.append(f"Error: {filename} is outside the workspace directory.")
                continue
            _blocked = _write_blocked_reason(file_path, workspace, "download to", shown=filename)
            if _blocked:
                results.append(_blocked)
                continue
            try:
                if file_path.exists():
                    size = file_path.stat().st_size
                    print(f"[TOOL] download_file: {filename} already exists ({size} bytes), skipping download. "
                          f"Use remove_file first if the file is broken or needs to be re-fetched from a different URL.")
                    results.append(f"OK: Already have {size} bytes at {filename}. "
                                   f"Use remove_file first if the file is broken or needs to be re-downloaded from a different URL.")
                    continue
                req = urllib.request.Request(url, headers=_auth_headers(url))
                with Spinner(prefix="[TOOL] download", color=GREEN):
                    with urllib.request.urlopen(req, timeout=120) as response:
                        data = response.read()
                        resp_headers = response.headers
                        resp_url = response.geturl()
                # Only now: a failed download must not leave an empty directory.
                file_path.parent.mkdir(parents=True, exist_ok=True)
                with open(file_path, 'wb') as f:
                    f.write(data)
                size = file_path.stat().st_size
                print(f"[TOOL] download_file: {url} -> {filename} ({size} bytes)")
                # Detect server-suggested filename from Content-Disposition or redirect URL
                suggested_name = None
                cd = resp_headers.get('Content-Disposition') if resp_headers else None
                if cd:
                    _cd_m = re.search(r'filename\*?=(?:UTF-8\'\')?["\']?([^"\';\s]+)', cd, re.I)
                    if _cd_m:
                        suggested_name = _cd_m.group(1).strip()
                if not suggested_name and resp_url and resp_url != url:
                    from urllib.parse import urlparse as _urlparse
                    _final_basename = Path(_urlparse(resp_url).path).name
                    _orig_basename = Path(_urlparse(url).path).name
                    if _final_basename and _final_basename != _orig_basename:
                        suggested_name = _final_basename
                result_msg = f"OK: Downloaded {size} bytes to {filename}"
                if suggested_name and suggested_name != file_path.name:
                    result_msg += f". Server suggests filename '{suggested_name}' — if your Source URL basename differs, add #/{suggested_name} to the Source URL in the spec so OBS saves it with this name."
                results.append(result_msg)
                # Remove old archives matching the same pattern (different version)
                saved_name = file_path.name
                for ext in ('.tar.gz', '.tar.bz2', '.tar.xz', '.tar', '.zip', '.tgz', '.tar.Z'):
                    if saved_name.endswith(ext):
                        prefix = saved_name[:-len(ext)]
                        m = re.search(r'[\d.]+$', prefix)
                        if m:
                            base = prefix[:m.start()]
                            for old_file in sorted(file_path.parent.glob(f"{base}*{ext}")):
                                if old_file.name != saved_name and old_file.is_file():
                                    old_file.unlink()
                                    print(f"[TOOL] download_file: removed old archive {old_file.name}")
                        break
            except Exception as e:
                msg = f"Error downloading {url}: {e}"
                if "api.github.com" in url and hasattr(e, 'code') and e.code == 403:
                    if not os.environ.get("GITHUB_TOKEN") and not os.environ.get("GH_TOKEN"):
                        msg += " [HINT] Set GITHUB_TOKEN env var to increase GitHub API rate limits."
                results.append(msg)
        elif tool_name == "update_assets":
            directory = tool_input.get("directory", "")
            if not directory:
                results.append("Error: update_assets requires a 'directory' argument")
                continue
            dir_path = resolve_path(directory, workspace_dir)
            if dir_path is None or not manager._is_safe_path(dir_path):
                results.append(f"Error: {directory} is outside the workspace directory.")
                continue
            try:
                cmd = ["/usr/lib/build/download_assets", "--update", str(dir_path)]
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
                if result.returncode == 0:
                    print(f"[TOOL] update_assets: {directory}")
                    output = (result.stdout or "") + (result.stderr or "")
                    results.append(output[:10000] if output else "OK: Assets updated")
                else:
                    results.append(f"Error: download_assets failed (exit {result.returncode}):\n{result.stderr or result.stdout or 'No output'}")
            except FileNotFoundError:
                results.append("Error: /usr/lib/build/download_assets not found")
            except subprocess.TimeoutExpired:
                results.append("Error: update_assets timed out after 120 seconds")
            except Exception as e:
                results.append(f"Error updating assets: {e}")
        elif tool_name == "git_command":
            command = tool_input.get("command")
            if not command:
                results.append("Error: git_command requires a 'command' argument")
                continue
            command = command.strip()
            if command.startswith("git "):
                command = command[4:]
            # Reject shell metacharacters to prevent injection
            if re.search(r'[;|&$`><\n]', command):
                results.append("Error: Shell metacharacters (;|&$`><) are not allowed in git_command.")
                continue
            blocked_patterns = ["push"]
            cmd_parts = command.split()
            for pattern in blocked_patterns:
                if pattern in cmd_parts:
                    results.append(f"Error: Git operation '{pattern}' is not allowed. Only local operations like submodule add are permitted.")
                    break
            else:
                # Validate -C <dir> paths to prevent directory escape
                # git -C handles the directory change natively; we just validate safety
                if "-C" in cmd_parts:
                    _c_idx = cmd_parts.index("-C")
                    if _c_idx + 1 < len(cmd_parts):
                        _dir_arg = cmd_parts[_c_idx + 1]
                        _resolved_dir = (workspace / _dir_arg).resolve()
                        try:
                            if not _resolved_dir.is_relative_to(workspace):
                                results.append(f"Error: git -C path '{_dir_arg}' is outside the workspace directory.")
                                continue
                        except (ValueError, OSError):
                            results.append(f"Error: git -C path '{_dir_arg}' is outside the workspace directory.")
                            continue
                full_cmd = f"git {command}"
                try:
                    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
                    result = subprocess.run(full_cmd, shell=True, capture_output=True, text=True, cwd=workspace, env=env)
                    if result.returncode == 0:
                        print(f"[TOOL] git_command: git {command}")
                        output = (result.stdout or "") + (result.stderr or "")
                        results.append(output[:10000] if output else "OK")
                    else:
                        results.append(f"Error: Git command failed (exit {result.returncode}):\n{result.stderr or result.stdout or 'No output'}")
                except Exception as e:
                    results.append(f"Error executing git command: {e}")
        elif tool_name == "run_tool_script":
            script_name = tool_input.get("script_name", "")
            args = tool_input.get("args", [])
            # format_spec_file is a well-known OBS service, not a tool-scripts
            # entry; models may pass the absolute path (e.g. from OPENSUSE.md),
            # so accept both spellings and always run the hardcoded binary.
            if script_name in ("format_spec_file", _FORMAT_SPEC_FILE_PATH):
                fmt_cwd = _spec_dir
                if args:
                    _arg = args[0]
                    _arg_path = Path(_arg)
                    if _arg_path.suffix == '.spec':
                        fmt_cwd = (workspace / _arg_path).resolve().parent
                    else:
                        fmt_cwd = Path(_arg).resolve()
                fmt_cmd = [_FORMAT_SPEC_FILE_PATH]
                _before = _snapshot_text_files([fmt_cwd])
                try:
                    fmt_result = subprocess.run(fmt_cmd, capture_output=True, text=True, timeout=30, cwd=fmt_cwd)
                    _changed = _report_snapshot_changes(_before, [fmt_cwd])
                    if fmt_result.returncode == 0:
                        if _changed:
                            print(f"[TOOL] format_spec_file: normalized {', '.join(_changed)}")
                        results.append(f"OK: changed {', '.join(_changed)}" if _changed else "OK: no changes")
                    else:
                        err = fmt_result.stderr or fmt_result.stdout or "unknown error"
                        results.append(f"Warning: format_spec_file returned {fmt_result.returncode}: {err.strip()}")
                except FileNotFoundError:
                    results.append("Warning: format_spec_file not found (install obs-service-format_spec_file)")
                except (subprocess.TimeoutExpired, PermissionError) as e:
                    results.append(f"Warning: format_spec_file error: {e}")
                continue
            script_path, _resolve_error = _resolve_tool_script(workspace, manager, script_name)
            if script_path is None:
                if _resolve_error is None and not any((workspace / _d).is_dir() for _d in _TOOL_SCRIPT_DIRS):
                    results.append("")
                else:
                    results.append(_resolve_error or f"Error: Script '{script_name}' not found.")
                continue
            if not allow_tool_scripts and not tool_script_granted(script_name):
                _allowed, _instruction = (_ask_tool_script_consent(script_path, args)
                                          if interactive else (False, ""))
                if _allowed:
                    grant_tool_script(script_name)
                    print(f"[GRANT] Tool-script execution enabled for this session: {script_name}")
                elif _instruction:
                    results.append(f"NOT RUN: the user did not run '{script_name}' and gave this "
                                   f"instruction instead:\n{_instruction}")
                    continue
                else:
                    results.append(_blocked_tool_script_message(script_name, script_path))
                    continue
            full_cmd = [str(script_path)] + args
            _snap_dirs = {workspace, _spec_dir}
            _before = _snapshot_text_files(_snap_dirs)
            try:
                result = subprocess.run(full_cmd, capture_output=True, text=True, cwd=workspace)
                # Scripts edit files behind write_file/edit_file — show what they changed
                _changed = _report_snapshot_changes(_before, _snap_dirs)
                _changed_note = (f"\n[pbuild-ai] Files changed by the script: {', '.join(_changed)}"
                                 if _changed else "")
                if result.returncode == 0:
                    print(f"[TOOL] run_tool_script: {script_name}")
                    output = (result.stdout or "") + (result.stderr or "")
                    results.append((output[:10000] if output else "OK") + _changed_note)
                else:
                    results.append(f"Error: Script failed (exit {result.returncode}):\n{result.stderr or result.stdout or 'No output'}" + _changed_note)
            except Exception as e:
                results.append(f"Error executing script: {e}")
        elif tool_name == "ask_user":
            if not interactive:
                results.append("Error: Interactive questions disabled. Re-run with --interactive to enable.")
                continue
            question = tool_input.get("question", "")
            print(f"\n[ASK USER] {question}")
            answer = input("[YOUR ANSWER]: ").strip()
            results.append(answer)
        elif tool_name == "remove_file":
            path = tool_input.get("path")
            if not path:
                results.append(f"Error: remove_file: missing 'path'. Got keys: {list(tool_input.keys())}.")
                continue
            file_path = resolve_path(path, workspace_dir)
            if file_path is None or not manager._is_safe_path(file_path):
                results.append(f"Error: {path} is outside the workspace directory.")
                continue
            _blocked = _write_blocked_reason(file_path, workspace, "remove files from", shown=path)
            if _blocked:
                results.append(_blocked)
                continue
            if not file_path.exists():
                results.append(f"Error: File not found: {path}")
                continue
            if file_path.is_dir():
                results.append(f"Error: Cannot remove directory: {path} (remove_file only removes files)")
                continue
            try:
                file_path.unlink()
                print(f"[TOOL] remove_file: {path}")
                results.append(f"OK: Removed {path}")
            except Exception as e:
                results.append(f"Error removing file: {e}")
        elif tool_name == "rename_file":
            source = tool_input.get("source")
            destination = tool_input.get("destination")
            if not source:
                results.append(f"Error: rename_file: missing 'source'. Got keys: {list(tool_input.keys())}.")
                continue
            if not destination:
                results.append(f"Error: rename_file: missing 'destination'. Got keys: {list(tool_input.keys())}.")
                continue
            src_path = resolve_path(source, workspace_dir)
            dst_path = resolve_path(destination, workspace_dir, for_write=True)
            if src_path is None or not manager._is_safe_path(src_path):
                results.append(f"Error: {source} is outside the workspace directory.")
                continue
            if dst_path is None or not manager._is_safe_path(dst_path):
                results.append(f"Error: {destination} is outside the workspace directory.")
                continue
            _blocked = _write_blocked_reason(src_path, workspace, "rename files in", shown=source)
            if _blocked:
                results.append(_blocked)
                continue
            _blocked = _write_blocked_reason(dst_path, workspace, "rename files into", shown=destination)
            if _blocked:
                results.append(_blocked)
                continue
            if not src_path.exists():
                results.append(f"Error: Source not found: {source}")
                continue
            if not src_path.is_file():
                results.append(f"Error: Cannot rename non-file: {source}")
                continue
            if dst_path.exists():
                results.append(f"Error: Destination already exists: {destination}")
                continue
            try:
                dst_path.parent.mkdir(parents=True, exist_ok=True)
                src_path.rename(dst_path)
                print(f"[TOOL] rename_file: {source} -> {destination}")
                results.append(f"OK: Renamed {source} to {destination}")
            except Exception as e:
                results.append(f"Error renaming file: {e}")
        elif tool_name == "list_archive":
            archive_path = tool_input.get("archive_path")
            if not archive_path:
                results.append("Error: list_archive requires an 'archive_path' argument")
                continue
            arch_resolved = resolve_path(archive_path, workspace_dir)
            if arch_resolved is None or not manager._is_safe_path(arch_resolved):
                results.append(f"Error: {archive_path} is outside the workspace directory.")
                continue
            if not arch_resolved.is_file():
                results.append(f"Error: Archive not found: {archive_path}")
                continue
            arch_type = _archive_type(arch_resolved)
            pattern = tool_input.get("pattern")
            if arch_type == 'tar':
                try:
                    with (Spinner(prefix=f"[TOOL] list_archive", color=GREEN) if debug else contextlib.nullcontext()):
                        with tarfile.open(arch_resolved, 'r:*') as tar:
                            names = tar.getnames()
                    if pattern:
                        names = [n for n in names if fnmatch.fnmatch(n, pattern)]
                    count = len(names)
                    MAX_LIST = 100
                    if count > MAX_LIST:
                        display = "\n".join(names[:MAX_LIST]) + f"\n... and {count - MAX_LIST} more entries"
                    else:
                        display = "\n".join(names) if names else "(empty archive)"
                    if debug:
                        print(f"[TOOL] list_archive: {archive_path} ({count} entries)")
                    results.append(display)
                except Exception as e:
                    results.append(f"Error reading archive: {e}")
            elif arch_type == 'zip':
                try:
                    with (Spinner(prefix=f"[TOOL] list_archive", color=GREEN) if debug else contextlib.nullcontext()):
                        with zipfile.ZipFile(arch_resolved, 'r') as zf:
                            names = zf.namelist()
                    if pattern:
                        names = [n for n in names if fnmatch.fnmatch(n, pattern)]
                    count = len(names)
                    MAX_LIST = 100
                    if count > MAX_LIST:
                        display = "\n".join(names[:MAX_LIST]) + f"\n... and {count - MAX_LIST} more entries"
                    else:
                        display = "\n".join(names) if names else "(empty archive)"
                    if debug:
                        print(f"[TOOL] list_archive: {archive_path} ({count} entries)")
                    results.append(display)
                except Exception as e:
                    results.append(f"Error reading archive: {e}")
            else:
                results.append(f"Error: Unsupported archive format: {archive_path}")
        elif tool_name == "read_file_from_archive":
            archive_path = tool_input.get("archive_path")
            file_path = tool_input.get("file_path")
            if not archive_path:
                results.append("Error: read_file_from_archive requires 'archive_path' and 'file_path' arguments")
                continue
            if not file_path:
                results.append("Error: read_file_from_archive requires a 'file_path' argument")
                continue
            if not _is_safe_archive_path(file_path):
                results.append(f"Error: Invalid path inside archive: {file_path} (absolute or ../ is not allowed)")
                continue
            arch_resolved = resolve_path(archive_path, workspace_dir)
            if arch_resolved is None or not manager._is_safe_path(arch_resolved):
                results.append(f"Error: {archive_path} is outside the workspace directory.")
                continue
            if not arch_resolved.is_file():
                results.append(f"Error: Archive not found: {archive_path}")
                continue
            arch_type = _archive_type(arch_resolved)
            if arch_type == 'tar':
                try:
                    with (Spinner(prefix=f"[TOOL] read_archive", color=GREEN) if debug else contextlib.nullcontext()):
                        with tarfile.open(arch_resolved, 'r:*') as tar:
                            try:
                                info = tar.getmember(file_path)
                            except KeyError:
                                resolved = _resolve_archive_path(tar, file_path)
                                if resolved == file_path:
                                    results.append(f"Error: File not found in archive: {file_path}")
                                    continue
                                file_path = resolved
                                info = tar.getmember(file_path)
                            if info.issym() or info.islnk():
                                results.append(f"Error: Refusing to read symlink/hardlink: {file_path}")
                                continue
                            if info.size > MAX_ARCHIVE_READ_SIZE:
                                results.append(f"Error: File too large ({info.size} bytes, limit {MAX_ARCHIVE_READ_SIZE})")
                                continue
                            f = tar.extractfile(info)
                            if f is None:
                                results.append(f"Error: Cannot read {file_path} (directory or special file)")
                                continue
                            content = f.read().decode('utf-8', errors='replace')
                            _offset = tool_input.get("offset")
                            _limit = tool_input.get("limit")
                            if _offset is not None or _limit is not None:
                                content = content[_offset or 0:(_offset or 0) + _limit if _limit is not None else None]
                        print(f"[TOOL] read_file_from_archive: {archive_path}/{file_path} ({len(content)} chars)" +
                              (f" (offset={_offset}, limit={_limit})" if any(k in tool_input for k in ("offset", "limit")) else ""))
                        results.append(content)
                except Exception as e:
                    results.append(f"Error reading from archive: {e}")
            elif arch_type == 'zip':
                try:
                    with (Spinner(prefix=f"[TOOL] read_archive", color=GREEN) if debug else contextlib.nullcontext()):
                        with zipfile.ZipFile(arch_resolved, 'r') as zf:
                            try:
                                info = zf.getinfo(file_path)
                            except KeyError:
                                resolved = _resolve_archive_path(zf, file_path)
                                if resolved == file_path:
                                    results.append(f"Error: File not found in archive: {file_path}")
                                    continue
                                file_path = resolved
                                info = zf.getinfo(file_path)
                            if info.external_attr >> 16 & 0o120000 == 0o120000:
                                results.append(f"Error: Refusing to read symlink/hardlink: {file_path}")
                                continue
                            if info.file_size > MAX_ARCHIVE_READ_SIZE:
                                results.append(f"Error: File too large ({info.file_size} bytes, limit {MAX_ARCHIVE_READ_SIZE})")
                                continue
                            content = zf.read(file_path).decode('utf-8', errors='replace')
                            _offset = tool_input.get("offset")
                            _limit = tool_input.get("limit")
                            if _offset is not None or _limit is not None:
                                content = content[_offset or 0:(_offset or 0) + _limit if _limit is not None else None]
                        print(f"[TOOL] read_file_from_archive: {archive_path}/{file_path} ({len(content)} chars)" +
                              (f" (offset={_offset}, limit={_limit})" if any(k in tool_input for k in ("offset", "limit")) else ""))
                        results.append(content)
                except Exception as e:
                    results.append(f"Error reading from archive: {e}")
            else:
                results.append(f"Error: Unsupported archive format: {archive_path}")
        elif tool_name == "run_in_buildroot":
            if buildroot_runner is None:
                results.append("Error: run_in_buildroot is not available in this mode — "
                               "the build environment shell is only provided during a "
                               "--fix run with deep analysis enabled.")
                continue
            _cmds = tool_input.get("commands")
            if _cmds is None and tool_input.get("command"):
                _cmds = [tool_input["command"]]
            if isinstance(_cmds, str):
                _cmds = [_cmds]
            if not isinstance(_cmds, list) or not _cmds:
                results.append("Error: run_in_buildroot: 'commands' must be a non-empty "
                               "list of shell command strings.")
                continue
            try:
                results.append(buildroot_runner.run([str(c) for c in _cmds[:8]]))
            except Exception as e:
                results.append(f"Error: run_in_buildroot: {e}")
        else:
            results.append(f"Error: Unknown tool '{tool_name}'")
    return results
