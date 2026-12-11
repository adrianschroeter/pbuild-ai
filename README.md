pbuild-ai is an AI helper for the [pbuild](https://github.com/openSUSE/pbuild) tool.
It works on single packages or entire package sets and is designed to
work with all package formats and AI models.

The main functionality is either:

* Analyze the source (`--analyze`; this is the default when no other option is given)
* Modify sources via a natural-language prompt (`--modify`)
* Run builds and fix possible build failures (`--fix`)
* Update sources to current upstream version and verify (`--update`)
* Generate a new package from scratch (`--generate`)
* Generate a new package and test-build it (`--create`)

pbuild-ai is safe by default — it only allows modifications to local
package sources.

The goal is a fully automated tool to update, fix, or prepare local
package sources. It is designed around git-based projects or single
packages, but pbuild-ai does not depend on git. However, git is useful
for reviewing and exchanging changes.

## Notes

It intentionally does not support pushing sources or creating pull
requests. The user is expected to review local changes before requesting
reviews from others.

Since the tool could run indefinitely, it is recommended to use AI
servers with a fixed-cost plan — ideally a local instance on your own
hardware.

## Requirements

* Python 3.10 or newer.
* PyYAML (`python3-PyYAML`); `manifest.py` imports it unconditionally at
  startup, so it is needed even without project mode.
* `pbuild` from the [obs-build](https://github.com/openSUSE/obs-build)
  package — it performs the actual builds.
* `osc` is optional: the project, repository and API URL are read from an
  osc checkout's `.osc/` directory when present.
* `git` is optional: it is only used for reviewing local changes.

From a git checkout the wrapper script runs the tool without installing:

```bash
./pbuild-ai --fix bc
```

## Command form

The main command may also be given as the first word instead of a flag:
`pbuild-ai analyze|fix|update|changelog|generate|create|modify`. For
`generate`, `create` and `modify` the prompt is taken from `--prompt` or
from the next positional argument:

```bash
pbuild-ai fix bc
pbuild-ai update bc
pbuild-ai generate --prompt "package hello from https://example.org/hello-1.0.tar.gz" hello
```

The command word is only recognized when no directory of that name
exists, so a workspace called `fix` keeps working.

## AI Models

### Known to work

 * gemma4:26b-a4b-it-q4_K_M
 * gemma4:31b-it-bf16
 * qwen3.6:27b
 * qwen3.6:35b-a3b

### Known to be problematic

 * gemma4:e2b
   it may be used just with --update-only switch, but it is halicunating
   version numbers already sometimes.
 * qwen3 or qwen coder versions

 Also, some server backends only expose a compatible OpenAI API from
version 0.30 onward — use that version at least.

## Single package

Create a simple analysis of a package source with no modifications.
The only required argument is the directory to work in:

```bash
git clone https://src.opensuse.org/pool/bc
pbuild-ai bc
```

Test-build a package and attempt to fix failures automatically.
Tumbleweed is the default build target; use `--dist` to change it:

```bash
git clone https://src.opensuse.org/pool/bc
pbuild-ai --fix bc
```

Update to the latest upstream version, test-build, and fix:

```bash
git clone https://src.opensuse.org/pool/bc
pbuild-ai --update bc
```

In project mode (`_manifest` present), only packages whose version was actually
updated are rebuilt. Unchanged packages are skipped entirely.

### `--analyze`

Explicitly analyze spec files and exit (same behavior as running without any
flags). No build is performed. Conflicts with `--fix`, `--update`, `--generate`,
`--changelog`, and `--modify`.

### `--changelog`

Prepend a changelog entry for the current version in the `.changes` file, then
exit. No build or research is performed. Conflicts with `--fix` and `--analyze`.

### `--email AUTHOR` and the changelog author

New `.changes` entries are written as `Name <email>`. The author is taken from
`--email` (`'Name <email>'`, or just the email combined with the stored name),
otherwise from `~/.config/pbuild-ai/config` (`$XDG_CONFIG_HOME` is honored):

```ini
[changelog]
name = Jane Doe
email = jane@example.org
```

When it is not set, interactive runs ask once and store the answer. The
proposed values come from the osc config (`realname`/`email` of the default
API server), `git config --global user.name`/`user.email`, `$EMAIL`
/ `$DEBEMAIL` / `$DEBFULLNAME`, and the passwd entry. Non-interactive runs use
that proposal without storing it; only when nothing is known is the author of
the previous `.changes` entry reused.

### `--dist DISTRIBUTION_CONFIG`

Controls the build target distribution (e.g., `tumbleweed`, `leap-16.1`).
The value is passed through to pbuild and determines which repository
set is used for dependency resolution. Defaults to `tumbleweed` if unset.
An explicit `--dist` (or `--preset`) overrides the project/repository
detected from an osc checkout's `.osc/` directory.

### `--obs OBS_API_URL`

Build against a specific OBS API URL, e.g. `https://api.opensuse.org`.
Passed through as `--obs` to pbuild and overrides the API URL read from
an osc checkout's `.osc/_apiurl`. Without a `--dist`/`--preset`,
`--obs` uses the osc checkout's project/repository (or `tumbleweed` as
fallback) to complete the `--dist obs://project/repo` argument.

pbuild fetches OBS data without authentication. When no osc credentials
are configured for the API URL (no non-empty `user`, `pass`,
`credential_handler` or `sslcert` in its `oscrc` section and no
`credential_handler` in `[general]`), pbuild-ai probes the server's
anonymously readable configuration at `<apiurl>/public/configuration`;
when it reports `<anonymous>on</anonymous>`, the API base automatically
becomes `<apiurl>/public`, the read-only anonymous interface — both for
the URL given here and for the one detected from an osc checkout. A URL
that already ends in `/public` is used as given. With credentials the
authenticated base is kept and a notice is printed. Since pbuild always
downloads anonymously, a 401 on such a kept base triggers one retry of
the build through `<apiurl>/public` when the server reports anonymous
access; if that fails the same way, the project is private or does not
exist and pbuild-ai aborts.

### `-M FLAVOR`, `--flavor FLAVOR`

Build only the defined flavor of the package source. The value is
passed through as `--buildflavor` to pbuild, which restricts the build
to that flavor (e.g. for spec files defining several `%flavor` blocks).
This applies to single-package builds — pbuild builds the package as
`package:flavor` — and to the per-package fix loop. The initial
whole-project build in project mode ignores the flavor (pbuild only
supports flavors together with `--single`) and prints an info line.

## Package set (project mode)

When your working directory contains a `_manifest` file, it is parsed
to determine the set of packages and their locations. The directory
should also have a `_pbuild` file to define the repositories to build
against.

A common scenario is referencing the same git repository that is also
built inside an OBS project. The published binaries from OBS can be
used for local building so not every package needs to be rebuilt from
scratch. A fully self-contained local build is also supported.

pbuild-ai can be called without extra options, or with `--fix` or `--update`.
Pass a package name as an optional second argument to target a single
package inside the project:

```bash
pbuild-ai --fix bc
pbuild-ai --fix bc --modify "disable network-dependent tests"
```


## AGENTS.md

Your package or project may contain an `AGENTS.md` file to give hints on
how to process or update. Packages listed there under a "skip" rule are
excluded from the build loop.

```text
skip: package-a, package-b, package-c
```

Lines matching `skip\s*:` (case-insensitive) are parsed for a
comma-separated list of package names to exclude from building. This is
useful when a project contains auxiliary packages that do not need
local testing.

## `_pbuild` file format

When working on a package set (project mode), a `_pbuild` file in the
working directory defines which repositories to build against. It follows
the standard pbuild format:

```text
repo oss https://download.opensuse.org/repositories/my_project/openSUSE_Factory oss
repo update https://download.opensuse.org/update/openSUSE-Factory oss
```

Each line specifies a repository alias, a source URL, and an architecture.
This is required for dependency resolution when building packages
outside of OBS.

## Tool calling & Security

pbuild-ai enforces a defined set of rules that only allow local
modifications of the package sources. By default, it only calls tools
that are safe for your system. Reading any file outside the working
directory is blocked.

Running inside a VM is not required but adds an extra layer of safety.

You can extend the tool set by placing scripts in a `tool-scripts/`
directory. To enable them, pass `--allow-tool-scripts`. pbuild-ai does
not allow modifying scripts inside this directory. Project scripts may
also live in `skills/`, `.agents/skills/` or `_agents/skills/` (the dot
and underscore spellings are equivalent); `run_tool_script` only runs
scripts from these directories, never from elsewhere in the workspace.
Markdown documents in `.agents/skills/` (or `_agents/skills/`) are loaded
as project skill rules for the AI.

## Advanced options

### `--deep-analyze`

Gives the AI the `run_in_buildroot` tool during the fix loop: an
interactive shell inside the build environment (VM/chroot) of the failed
build — source tree under `~/rpmbuild/BUILD/`, spec and patches under
`~/rpmbuild/SOURCES/`, all BuildRequires installed. The AI batches shell
commands into single tool calls (`ls`, `rpm -q`, `pkg-config`,
`rpmbuild -bi --short-circuit ...`) and can investigate and fix in the
same round. The environment is re-created on the first call (it can take
several minutes) and released before the next rebuild.

Without this flag, the AI can still request the tool for a single fix
attempt by marking its analysis with `[DEEP_ANALYZE]`.

### `--modify PROMPT`

Applies source changes based on the given prompt without running a test
build. Shows the diff and exits. Combine with `--fix` to also build and
verify after the modification.

### `--fix`

Test-build a package and attempt to fix failures automatically. Requires AI
to diagnose build failures and apply source changes.
Conflicts with `--analyze` and `--changelog`.

In project mode (`_manifest` present), the full package set is built on each
attempt. pbuild calculates which packages need rebuilding and only rebuilds
changed and depending ones. When a package fails, only that one is fixed,
then the set is built again to verify.

### `--fix --from-log FILE`

Fix a failure described by an existing log file instead of reproducing it
first: the initial test build is skipped and the file — e.g. output saved
with `--build-log`, a build log from another machine, or an OBS build log —
becomes the failure input for the AI diagnosis and fix loop. The provided
log is analyzed as-is: stale local `_build.*` logs are ignored and the
"no build log / environment issue" retries never trigger a rebuild based
on it. The loop still verifies each applied change with a real test build;
such a build only counts as successful when it actually reached the build
phase — pbuild exiting 0 with an empty result directory is reported as a
failure. Requires `--fix`; cannot be combined with `--update` or
`--update-only`. Oversized logs are not embedded into the AI prompt whole
(that would exceed the model's context window): the AI gets the extracted
error lines plus the head and tail, and the full log is staged in the
workspace as `.pai.from-log.log` so it can keep searching it with `grep`
and read any part with `read_file`. Staging only happens when the log is
too large to embed; the copy is a temporary file that is deleted when the
run ends (it may contain credentials from the log — if the run is killed,
remove it yourself). Small logs are embedded verbatim and not staged.

### `--try-build-first`

Skips the initial AI spec analysis and builds first; the AI is only
invoked when the build fails. Useful for packages that normally build and
to save AI requests.

### `--fresh`

Discards the saved `.pai.context` file and starts without previous
conversation context.

### `--fix --prompt PROMPT`

Runs a test build, and if it fails, passes your hint to AI to guide
the fix towards your preferred solution.

### `--prompt HINT`

Used alongside `--fix` or `--modify` (and `--update`). Provides a general
hint that is preferred over AI's generic analysis when making source changes.
With `--update`, the hint is also sent to the AI during version research
(e.g. `--prompt "avoid beta or rc versions"`).

Version updates avoid alpha/beta/rc/preview/dev/milestone releases by
default: the automatic version-API pre-checks (skill APIs, GitHub, GitLab)
and the AI research step select the latest stable release. Use
`--update=VERSION` to force a specific version, including a prerelease.

### `--interactive` / `--non-interactive`

Interactive mode is the default when stdin and stdout are a terminal. In
interactive mode pbuild-ai asks which changes to apply when the AI proposes
several modifications at once, asks for permission before running a tool
script (unless `--allow-tool-scripts` is given), and lets the AI ask you
questions. `-i`/`--interactive` forces it on; `--non-interactive` turns it
off, e.g. for scripted runs from a terminal. Piped or scheduled runs (no
terminal) are never interactive.

### `--ai-server URL`

Sets the AI server URL. Overrides the `AI_HOST` environment
variable (the legacy `OLLAMA_HOST` is also honored as a fallback).
Defaults to `http://localhost:11434`.

For a plain-`http` URL the configured name stays the primary address, so
name-based vhosts and reverse proxies keep working. Only when the server
rejects the `Host` header because it is a name (llama.cpp-style DNS
rebinding protection answers `403 disallowed Host header`) is the name
resolved and replaced by its IPv4 address (IPv6 only when no A record
exists), for the rest of the run. IP literals, `localhost`, names that do
not resolve and `https` URLs (an IP would break certificate verification)
are never rewritten. Set `AI_KEEP_HOST=1` to disable the fallback.

### `--model NAME`, `--ai-model NAME`

Sets the AI model name. Overrides the `AI_MODEL` environment
variable (the legacy `OLLAMA_MODEL` is also honored as a fallback,
but only when no new-style server is configured via `--ai-server` or
`AI_HOST` — with one set, a stale `OLLAMA_MODEL` is ignored and the
model is auto-discovered from that server).
The default `default` auto-discovers the model the server offers; an
explicit name is used as given.

### `--ai-timeout SECONDS`

Timeout for AI API requests in seconds (default: 900). Overrides the
`AI_TIMEOUT` environment variable; the legacy `OLLAMA_TIMEOUT` is also
honored as a fallback.

### `--ai-option KEY=VALUE`

Pass a model parameter to AI (repeatable). Supported keys include
`temperature`, `num_ctx`, `top_p`, `stop`, `seed`, etc. Common use cases:

```bash
# Reduce creativity for more deterministic fixes
pbuild-ai --fix bc --ai-option temperature=0.1

# Increase context window for large spec files
pbuild-ai --fix bc --ai-option num_ctx=16384

# Disable thinking/reasoning (for models that support it, e.g. gemma4, qwen3)
pbuild-ai --fix bc --ai-option thinking=false

# Reduce maximum tokens to predict
pbuild-ai --fix bc --ai-option num_predict=2048
```

Values are automatically coerced: strings containing `.` become floats,
integer-like strings become ints, and `true`/`false`/`yes`/`no` become
booleans. Everything else is passed as a string.

`think`/`thinking` is sent as Ollama's top-level `think` field (it is
enabled by default for tool-calling rounds; see also `--thinking-level`).
If the model does not support thinking, pbuild-ai retries without it.

`force_tools` (default `true`) makes tool-calling rounds require a tool
call instead of relying on a nudge. The AI gets an additional `finish` tool
to end a task (done, nothing-to-do, already-at-version or abort).
OpenAI-compatible servers are sent `tool_choice=required`. If a model still
answers with text, pbuild-ai asks once more with the output
grammar-constrained to a tool call (Ollama `format` / OpenAI
`response_format` JSON schema). `--ai-option force_tools=false` restores the
plain text nudge.

### `--show-thinking`

Streams the AI's thinking live to the terminal while the response is
generated, instead of waiting on a spinner while the model works. With
thinking-capable models (e.g. qwen3.6) the chain-of-thought is shown as it
is generated; with other models the plain response streams as it is
written. Tool calls are announced by name. The output goes to stderr, so
stdout stays machine-parseable:

```bash
pbuild-ai --fix --show-thinking bc
```

### `--thinking-level LEVEL`

Controls how much reasoning the model spends per round — the main cost
driver when a model rambles through thousands of thinking tokens before
emitting a single tool call:

| Level | Effect |
|-------|--------|
| `auto` (default) | Thinking on for tool-calling rounds of thinking-capable models (historical behaviour) |
| `off` | Thinking disabled (Ollama `think=false`, OpenAI `reasoning_effort=none`); tool rounds also get a smaller output budget |
| `on` | Thinking enabled |
| `low` / `medium` / `high` | Request that thinking budget where the server supports it (Ollama `think` level string, OpenAI `reasoning_effort`) |

An explicit `--ai-option think=...` always overrides the level.

```bash
pbuild-ai --fix --thinking-level low bc
```

### `--generate PROMPT`

Creates a new openSUSE RPM package from scratch. The given prompt
describes what to package. pbuild-ai researches upstream sources via
web fetch, asks clarifying questions, and writes spec files and
supporting files into the workspace directory.
No build is performed.

The run ends with exit code 1 when the workspace still has no `.spec`
file — the AI running out of tool-call rounds or aborting is a failure,
not a success. Two mechanisms keep the round budget from being spent on
research alone:

* Before every round pbuild-ai injects a `[WORKSPACE STATUS]` message
  listing the workspace files, the source archives with the directory
  they extract to, the URLs already fetched and the files already read.
  It replaces what context pruning dropped, so the AI does not
  re-download and re-read the same sources.
* From half of the rounds on (80% and the final round with stronger
  wording) that message tells the AI to stop researching and write the
  spec from what it knows, marking open points with `# TODO` comments.

The budget is 200 rounds; change it with `--max-generate-rounds`
(0 = unlimited).

### `--create PROMPT`

Same as `--generate`, but also runs a test build and automatically fixes
any build failures via the AI fix loop (equivalent to
`--generate PROMPT --fix`).

### `--show-buildlog`, `-L`

Show the pbuild build log output on the console while building. Without
it only the tail of pbuild's output is captured for the AI.

### `--build-log FILE`

Write the full pbuild build log (stdout and stderr, unfiltered) to this
file on both success and failure, overwriting previous content. The saved
log can be fed back with `--fix --from-log FILE`.

### `--root ROOT`

Root directory for pbuild, passed through as `--root`; pbuild keeps its
build roots and chroot/VM images below it.

### `--vm-type TYPE` / `--vm-memory MEMORY`

Select the build isolation backend (`kvm`, `qemu`, …) and its memory in
MB, both passed through to pbuild.

### `--shell-after-build`

Open a shell in the build environment when the build fails, for manual
debugging.

### `--clean` / `--no-clean`

Clean build artifacts before building, or keep the existing build root
and speed up rebuilds (the default). pbuild-ai nevertheless falls back to
a clean build on its own when the build did not reach the build phase or
pbuild reports an incomplete setup.

### `--max-fix-attempts N`

Maximum fix retry attempts per package (default: 10; 0 = unlimited).
Each attempt is followed by a verification build.

### `--max-ai-rounds N`

Maximum AI tool-call rounds per fix attempt (default: 30; 0 = unlimited).
This controls how many times the AI may call tools within one fix cycle
before the attempt is given up.

### `--auto-deps [DEPTH]`

Automatically create missing dependency packages inside the project when
the build fails with `unresolvable` / `nothing provides`. The optional
depth (a bare `--auto-deps` uses 10; `--auto-deps=0` means unlimited)
limits how deeply dependencies of newly created packages are followed.
Without the flag auto-deps is off. In interactive mode `--auto-deps=0`
asks whether to create each missing package (free text is taken as
instructions for creating it); an explicit depth creates them without
asking.

### `--skills-dir DIR`

Load additional skill `.py` files from `DIR` (repeatable). The built-in
skills directory is always loaded, plus `~/.config/pbuild-ai/skills/`
when it exists.

### `--debug`, `-D`

Print the raw JSON requests and responses of the AI API, including
timings.

### `--version`

Print the program version and exit.

