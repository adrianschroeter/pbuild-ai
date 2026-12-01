import hashlib
import re
from pathlib import Path

# A model that cannot complete a mandated step says so with this marker
# instead of pretending success.
ABORT_RE = re.compile(r'\[ABORT:\s*([^\]\n]*)\]')


def task_focus_block(task):
    """Prompt block pinning the AI to one concrete task.

    Used whenever the user supplies a task (--prompt with --fix, --modify):
    without it the model treats the run as a chance to audit the whole
    package instead of doing the requested job."""
    return (f"--- Task Focus ---\n"
            f"Your task is exactly: {task}\n"
            f"Do this task and nothing else. Do NOT scan for, improve, or fix unrelated\n"
            f"problems (style, best practices, hypothetical issues). Changes are only\n"
            f"in scope when the task or the concrete build failure requires them.\n"
            f"If you notice an unrelated issue, leave it untouched and mention it in\n"
            f"at most one sentence.\n"
            f"--- End Task Focus ---")


def task_spec_review_prompt(task):
    """Initial-review instruction for --fix --prompt: work the task, no audit.

    Replaces the generic best-practice spec review prompt when the user gave
    a concrete task, so the auto-applied initial analysis implements exactly
    that task."""
    return (f"The user has a concrete task for this package:\n{task}\n\n"
            f"Analyze the spec file and describe exactly the changes needed to "
            f"accomplish this task. Do NOT review the spec for unrelated issues, "
            f"potential problems, or general best-practice improvements — those are "
            f"out of scope.")


def ranges_covered(ranges, start, end):
    for rs, rend in ranges:
        if rs <= start and (rend is None or (end is not None and rend >= end)):
            return True
    return False


def ranges_merge(ranges, start, end):
    if not ranges:
        return [(start, end)]
    for rs, rend in ranges:
        if rs <= start and (rend is None or (end is not None and rend >= end)):
            return ranges
    new_ranges = [r for r in ranges if not (start <= r[0] and (end is None or (r[1] is not None and end >= r[1])))]
    new_ranges.append((start, end))
    new_ranges.sort()
    merged = []
    for rs, re in new_ranges:
        if merged:
            lrs, lre = merged[-1]
            if lre is None or (rs is not None and rs <= (lre if lre is not None else rs)):
                if re is None:
                    merged[-1] = (lrs, None)
                elif lre is not None and re > lre:
                    merged[-1] = (lrs, re)
                continue
        merged.append((rs, re))
    return merged


def resolve_path(path_str, workspace_dir, for_write=False):
    """Resolve a path from the model relative to workspace_dir.
    Tries: exact path, basename only, and stripped package prefix.
    Returns None if path escapes workspace_dir."""
    if "\x00" in str(path_str):
        return None
    workspace = Path(workspace_dir).resolve()
    candidates = [
        workspace / path_str,
        workspace / Path(path_str).name,
    ]
    parts = Path(path_str).parts
    # "pkg/file" while the workspace already is pkg/: writing it as given
    # would create a needless pkg/ subdirectory.
    if (for_write and len(parts) >= 2 and parts[0] == workspace.name
            and not (workspace / parts[0]).exists()):
        candidates.insert(0, workspace / Path(*parts[1:]))
    if len(parts) >= 2:
        cand = workspace / Path(*parts[1:])
        candidates.append(cand)
    for p in candidates:
        try:
            resolved = p.resolve()
            try:
                resolved.relative_to(workspace)
            except ValueError:
                continue
            if resolved.exists() or for_write:
                return resolved
        except (OSError, ValueError):
            continue
    last = (workspace / path_str).resolve()
    try:
        last.relative_to(workspace)
        return last
    except ValueError:
        return None


# Tool results are shortened before they go back to the model. File reads
# get more room: an edit needs the exact current text of the lines it changes.
TOOL_RESULT_LIMIT = 2000
READ_RESULT_LIMIT = 16000
GREP_RESULT_LIMIT = 8000
BUILDROOT_RESULT_LIMIT = 12000
_READ_TOOLS = ("read_file", "read_file_from_archive")
_EDIT_TOOLS = ("edit_file", "apply_patch", "write_file")


def tool_result_limit(name):
    if name in _READ_TOOLS:
        return READ_RESULT_LIMIT
    if name == "grep":
        return GREP_RESULT_LIMIT
    if name == "run_in_buildroot":
        return BUILDROOT_RESULT_LIMIT
    return TOOL_RESULT_LIMIT


def truncate_tool_result(name, content, debug=False):
    """Shorten a tool result to its head and tail for the model."""
    content = str(content)
    limit = tool_result_limit(name)
    if len(content) <= limit:
        return content
    if debug:
        print(f"[DEBUG] Truncating {name} result: {len(content)} chars -> {limit} chars", flush=True)
    head = limit // 2
    return content[:head] + "\n... (truncated) ...\n" + content[-(limit - head - 100):]


class ReadCoverageTracker:
    """Tracks which file ranges have been read to avoid redundant read tool calls.

    Maintains coverage for read_file (with content hash invalidation) and
    read_file_from_archive (immutable content, no hash check).
    """

    def __init__(self):
        self._file_coverage = {}
        self._archive_coverage = {}

    def filter_reads(self, round_calls, workspace_dir, manager=None):
        """Check read_file/read_file_from_archive calls against current coverage.

        Returns (filtered_calls, skipped_lookup) where filtered_calls contains
        only calls not covered, and skipped_lookup maps original index to skip message.
        """
        skipped = {}
        for ci, (name, inp) in enumerate(round_calls):
            if name == "read_file":
                path = inp.get("path", "")
                resolved = resolve_path(path, workspace_dir) if workspace_dir else None
                if resolved and resolved.exists():
                    offset = inp.get("offset")
                    limit = inp.get("limit")
                    # Only suppress EXACT full-file re-reads. A read that
                    # requests a specific range (offset/limit) is a fresh,
                    # focused request — e.g. after a full read whose result
                    # was truncated for the model — and must be served even
                    # when range coverage already exists.
                    if offset is None and limit is None:
                        prev = self._file_coverage.get(str(resolved))
                        if prev and manager:
                            current_hash = hashlib.md5(manager.read_file_safe(resolved).encode()).hexdigest()
                            if prev["hash"] == current_hash and ranges_covered(prev["ranges"], 0, None):
                                skipped[ci] = (f"READ SKIP: {path} was already read in full — do not read it "
                                               f"again and do not download a copy of it, work with what you have.")
            elif name == "read_file_from_archive":
                archive_path = inp.get("archive_path", "")
                file_path = inp.get("file_path", "")
                arch_resolved = resolve_path(archive_path, workspace_dir) if workspace_dir else None
                if arch_resolved:
                    offset = inp.get("offset")
                    limit = inp.get("limit")
                    if offset is None and limit is None:
                        cache_key = (str(arch_resolved), file_path)
                        if ranges_covered(self._archive_coverage.get(cache_key, []), 0, None):
                            skipped[ci] = (f"READ SKIP: {archive_path}/{file_path} was already read in full — do not "
                                           f"read it again and do not fetch a copy from upstream, work with what you have.")

        filtered = [c for ci, c in enumerate(round_calls) if ci not in skipped]
        return filtered, skipped

    def update_from_results(self, round_calls, round_results, workspace_dir, manager=None):
        """Update coverage from executed read results.

        round_calls: list of (name, inp) tuples
        round_results: list of result strings (same length as round_calls)
        """
        for (name, inp), r in zip(round_calls, round_results):
            r = str(r) if r is not None else ""
            if name in _EDIT_TOOLS and r.startswith("Error"):
                # The model's picture of the file is wrong; let it read again.
                resolved = resolve_path(inp.get("path", ""), workspace_dir) if workspace_dir else None
                if resolved:
                    self._file_coverage.pop(str(resolved), None)
                continue
            if len(r) > tool_result_limit(name):
                # Only a truncated version reached the model.
                continue
            if name == "read_file" and r and not r.startswith(("Error", "READ SKIP", "OK:")):
                path = inp.get("path", "")
                resolved = resolve_path(path, workspace_dir) if workspace_dir else None
                if resolved and resolved.exists():
                    current_hash = ""
                    if manager:
                        current_hash = hashlib.md5(manager.read_file_safe(resolved).encode()).hexdigest()
                    offset = inp.get("offset")
                    limit = inp.get("limit")
                    start = offset if offset is not None else 0
                    end = start + limit if limit is not None else None
                    prev = self._file_coverage.get(str(resolved), {"hash": "", "ranges": []})
                    self._file_coverage[str(resolved)] = {
                        "hash": current_hash,
                        "ranges": ranges_merge(prev["ranges"], start, end)
                    }
            elif name == "read_file_from_archive" and r and not r.startswith(("Error", "READ SKIP", "OK:")):
                archive_path = inp.get("archive_path", "")
                file_path = inp.get("file_path", "")
                arch_resolved = resolve_path(archive_path, workspace_dir) if workspace_dir else None
                if arch_resolved:
                    cache_key = (str(arch_resolved), file_path)
                    offset = inp.get("offset")
                    limit = inp.get("limit")
                    start = offset if offset is not None else 0
                    end = start + limit if limit is not None else None
                    prev_ranges = self._archive_coverage.get(cache_key, [])
                    self._archive_coverage[cache_key] = ranges_merge(prev_ranges, start, end)

    def fully_read(self, workspace_dir=None):
        """Labels of the files already read complete, for the model's status block.

        Partial (offset/limit) reads are left out on purpose: reading the rest of
        such a file is a legitimate next step.
        """
        labels = []
        for path, info in sorted(self._file_coverage.items()):
            if not ranges_covered(info["ranges"], 0, None):
                continue
            label = path
            if workspace_dir:
                try:
                    label = str(Path(path).relative_to(Path(workspace_dir).resolve()))
                except ValueError:
                    pass
            labels.append(label)
        for (archive, file_path), ranges in sorted(self._archive_coverage.items()):
            if not ranges_covered(ranges, 0, None):
                continue
            labels.append(f"{Path(archive).name}!{file_path}")
        return labels

    @staticmethod
    def merge_results(round_calls, filtered_results, skipped_lookup):
        """Reconstruct results list in original round_calls order.

        filtered_results: results from executing filtered_calls
        skipped_lookup: dict from filter_reads()
        Returns list of result strings matching len(round_calls).
        """
        results = []
        fi = 0
        for ci in range(len(round_calls)):
            if ci in skipped_lookup:
                results.append(skipped_lookup[ci])
            else:
                results.append(filtered_results[fi])
                fi += 1
        return results
