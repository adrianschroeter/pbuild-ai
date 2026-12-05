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

import difflib
import hashlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from pbuild_ai.spinner import Spinner, AI_COLOR, _color
from pbuild_ai.skills.changelog_skill import would_duplicate_changelog_entry
from pbuild_ai.utils import resolve_path, ReadCoverageTracker, truncate_tool_result
from pbuild_ai.tools import (execute_tool_calls, format_tool_display, FINISH_TOOL, FINISH_TOOL_NAME,
                             MODIFICATION_TOOLS, ask_tool_selection, instruction_messages)


def _extract_text_from_json(obj, min_length=20):
    """Recursively collect meaningful text strings from a parsed JSON structure.
    Walks into nested dicts and lists to find all strings longer than min_length.
    """
    texts = []
    if isinstance(obj, str) and len(obj) > min_length:
        texts.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            texts.extend(_extract_text_from_json(v, min_length))
    elif isinstance(obj, list):
        for item in obj:
            texts.extend(_extract_text_from_json(item, min_length))
    return texts


def prune_messages(messages, keep_rounds=2):
    """Keep system prompt and the last N assistant rounds (each round = assistant
    message + its tool result messages). Older messages are dropped to limit
    context size and avoid re-tokenizing the full conversation history on
    every round.

    Returns the pruned list. Does NOT modify the input list in place.
    """
    if len(messages) <= 3:
        return messages[:]

    # Find positions of all assistant messages (with or without tool_calls)
    assistant_positions = [
        i for i, m in enumerate(messages) if m.get('role') == 'assistant'
    ]

    if len(assistant_positions) <= keep_rounds:
        return messages[:]

    keep_from = assistant_positions[-keep_rounds]

    # Always keep system message
    preserved = [messages[0]]
    # Keep original user message if present and before the cutoff
    for m in messages[1:keep_from]:
        if m.get('role') == 'user' and not m.get('tool_call_id'):
            preserved.append(m)
            break

    # Add everything from the cutoff point onwards
    preserved.extend(messages[keep_from:])

    return preserved


def _primary_arg(tool_name, tool_input):
    """Return the most informative argument of a tool call for log display."""
    if tool_name == "run_in_buildroot":
        cmds = tool_input.get("commands")
        if not isinstance(cmds, list) and tool_input.get("command"):
            cmds = [tool_input["command"]]
        if isinstance(cmds, list) and cmds:
            first = str(cmds[0]).strip()[:60]
            return first + (f" (+{len(cmds) - 1})" if len(cmds) > 1 else "")
        return ""
    for key in ("script_name", "filename", "pattern", "query", "path", "url",
                "old_string", "content"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            val = val.strip().splitlines()[0]
            val = val.strip().strip('`')
            return val[:60]
    return ""


def _parse_tool_args(raw):
    """Accept a tool-call arguments payload as dict or JSON string and return
    a dict — empty when it is neither or cannot be parsed."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _tool_call_label(name, args_obj=None):
    """One-line display of a tool call: the name plus its most telling
    arguments, e.g. 'read_file foo.spec' or
    'grep protoc (regex, include=*.spec, in src)'."""
    args_obj = _parse_tool_args(args_obj)
    if not args_obj:
        return name
    label = name
    arg = _primary_arg(name, args_obj)
    if arg:
        label = f"{name} {arg}"
    if name == "grep":
        flags = []
        if args_obj.get("regex"):
            flags.append("regex")
        if args_obj.get("ignore_case") is False:
            flags.append("case-sensitive")
        if args_obj.get("include"):
            flags.append(f"include={args_obj['include']}")
        path = args_obj.get("path")
        if isinstance(path, str) and path.strip() and path.strip() != ".":
            flags.append(f"in {path.strip()}")
        if flags:
            label += f" ({', '.join(flags)})"
    elif name == "search_package":
        search_by = args_obj.get("search_by")
        if isinstance(search_by, str) and search_by and search_by != "name":
            label += f" (search_by={search_by})"
    return label


def _summarize_round_calls(merged_results):
    """Build a short human summary of one tool round from ``(name, inp, result)``
    triples, e.g. ``edit_file ollama.changes -> skipped; read_file ollama.changes -> ok``."""
    parts = []
    for name, inp, result in merged_results:
        result = str(result)
        if result.startswith("OK:"):
            status = "ok"
        elif result.startswith("SKIP:"):
            status = "skipped"
        elif result.startswith("Error:") or result.startswith("[ERROR"):
            status = "error"
        else:
            status = "done"
        arg = _primary_arg(name, inp)
        parts.append(f"{name}{f' {arg}' if arg else ''} -> {status}")
    return "; ".join(parts)


def _format_round_task(base, n, total, activity=""):
    """Compose the per-round spinner label, e.g. ``Running post-update steps
    (3/30) — read_file ollama.changes``. When *base* is empty only the
    activity (round-independent) is shown."""
    label = f"{base} ({n}/{total})" if base and total else (base or "")
    if activity:
        label = f"{label} — {activity}" if label else activity
    return label


def _finish_text(args):
    """Map finish(status, summary) onto the text markers callers already check
    (``[ABORT: reason]``, ``nothing-to-do``, ``already-at-version``)."""
    args = args if isinstance(args, dict) else {}
    status = str(args.get("status") or "done").strip().lower()
    summary = " ".join(str(args.get("summary") or "").split())
    if status == "abort":
        reason = summary.replace("[", "(").replace("]", ")") or "aborted by AI"
        return f"[ABORT: {reason}]"
    if status in ("nothing-to-do", "already-at-version"):
        return status
    return summary or "done"


def _tool_call_schema(tools):
    """JSON schema accepting exactly one call of one of *tools* as
    ``{"name": ..., "arguments": {...}}``. Used as a grammar constraint
    (Ollama ``format`` / OpenAI ``response_format``) when a model replied
    with text instead of a tool call."""
    variants = []
    for tool in tools or []:
        func = tool.get("function", {}) if isinstance(tool, dict) else {}
        name = func.get("name")
        if not name:
            continue
        variants.append({
            "type": "object",
            "properties": {
                "name": {"const": name},
                "arguments": func.get("parameters") or {"type": "object"},
            },
            "required": ["name", "arguments"],
        })
    return {"type": "object", "anyOf": variants}


def _tool_signatures(tools):
    """Compact ``name(arg, arg?)`` list of *tools* for prompts that are sent
    without the tool definitions themselves."""
    sigs = []
    for tool in tools or []:
        func = tool.get("function", {}) if isinstance(tool, dict) else {}
        params = func.get("parameters") or {}
        required = set(params.get("required") or [])
        args = ", ".join(a if a in required else f"{a}?" for a in (params.get("properties") or {}))
        sigs.append(f"- {func.get('name')}({args})")
    return "\n".join(sigs)


# Constrained tool-call retries per call_with_tools() when the model answers
# with text instead of a tool call.
_MAX_FORCED_RETRIES = 2

# Ollama aborts generations that loop: "prediction aborted, token repeat
# limit reached" (HTTP 500).
_REPEAT_LIMIT_RETRIES = 2


def _is_repeat_limit_error(error):
    return "repeat limit" in str(error)


_THINKING_COLOR = "90"  # dim gray for the live-streamed thinking text


def _wants_streaming(ai):
    """True only when --show-thinking was explicitly enabled on *ai*.
    The strict check keeps MagicMock test doubles (which auto-create the
    attribute as a truthy Mock) out of the streaming path."""
    return getattr(ai, "show_thinking", False) is True


class _StreamAggregator:
    """Consumes a streaming AI response (--show-thinking) and aggregates it
    into the same result shape the corresponding non-streaming response
    would have produced, so all downstream handling stays unchanged.

    Thinking and content tokens are echoed live to stderr while they arrive,
    giving immediate feedback on slow thinking models. Supported wire
    formats: Ollama NDJSON (native /api/generate and /api/chat) and OpenAI
    server-sent events (/v1/chat/completions)."""

    def __init__(self, openai_mode):
        self._openai_mode = openai_mode
        self._model = None
        # Live echo state
        self._think_header = False
        self._content_header = False
        self._line_open = False
        # Native (Ollama) aggregation
        self._native_content = []
        self._native_thinking = []
        self._tool_calls = []
        self._context = None
        self._final_message = None   # message of the done=true chunk (fallback)
        self._final_response = None  # response/thinking of the done chunk
        self._final_thinking = None
        # OpenAI aggregation
        self._oai_content = []
        self._oai_reasoning = []
        self._oai_tc = {}  # index -> {"id", "type", "name", "args": [str]}
        self._complete_message = None  # server ignored stream=true
        self._fed_any = False

    # -- live echo ----------------------------------------------------------
    def _write(self, text):
        sys.stderr.write(text)
        sys.stderr.flush()

    def _end_line(self):
        if self._line_open:
            self._write("\n")
            self._line_open = False

    def _echo_thinking(self, text):
        if not text:
            return
        if not self._think_header:
            self._end_line()
            self._write(_color(_THINKING_COLOR, "[AI] thinking:") + "\n")
            self._think_header = True
        self._line_open = True
        self._write(_color(_THINKING_COLOR, text))

    def _echo_content(self, text):
        if not text:
            return
        if self._think_header and not self._content_header:
            self._end_line()
            self._write("[AI] response:\n")
            self._content_header = True
        self._line_open = True
        self._write(text)

    def _echo_tool_call(self, name, args_obj=None):
        self._end_line()
        self._write(f"[AI] tool call: {_tool_call_label(name, args_obj)}\n")

    # -- Ollama NDJSON -------------------------------------------------------
    def feed_ollama(self, obj):
        if obj.get("error"):
            self._end_line()
            raise RuntimeError(str(obj["error"]))
        self._model = obj.get("model") or self._model
        if obj.get("done"):
            msg = obj.get("message")
            if msg:
                self._final_message = msg
            self._final_response = obj.get("response")
            self._final_thinking = obj.get("thinking")
            if obj.get("context") is not None:
                self._context = obj.get("context")
            return
        msg = obj.get("message")
        if msg is not None:
            self._echo_thinking(msg.get("thinking") or "")
            self._echo_content(msg.get("content") or "")
            if msg.get("content"):
                self._native_content.append(msg["content"])
            if msg.get("thinking"):
                self._native_thinking.append(msg["thinking"])
            for tc in (msg.get("tool_calls") or []):
                self._tool_calls.append(tc)
                func = tc.get("function") or {}
                self._echo_tool_call(func.get("name", "?"), func.get("arguments"))
        else:
            # /api/generate chunks keep content and thinking at the top level
            response = obj.get("response") or ""
            thinking = obj.get("thinking") or ""
            self._echo_thinking(thinking)
            self._echo_content(response)
            if response:
                self._native_content.append(response)
            if thinking:
                self._native_thinking.append(thinking)

    # -- OpenAI server-sent events -------------------------------------------
    def feed_openai_chunk(self, chunk):
        self._fed_any = True
        if chunk.get("error"):
            self._end_line()
            raise RuntimeError(str(chunk["error"]))
        choices = chunk.get("choices") or []
        if not choices:
            return  # keep-alive or usage-only chunk
        choice = choices[0]
        if "delta" not in choice:
            # Server ignored stream=true and sent the complete message
            message = choice.get("message") or {}
            self._complete_message = message
            self._echo_thinking(message.get("reasoning_content") or "")
            self._echo_content(message.get("content") or "")
            for tc in (message.get("tool_calls") or []):
                func = tc.get("function") or {}
                self._echo_tool_call(func.get("name", "?"), func.get("arguments"))
            return
        delta = choice.get("delta") or {}
        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
        content = delta.get("content")
        self._echo_thinking(reasoning or "")
        self._echo_content(content or "")
        if reasoning:
            self._oai_reasoning.append(reasoning)
        if content:
            self._oai_content.append(content)
        for tc in (delta.get("tool_calls") or []):
            idx = tc.get("index") or 0
            entry = self._oai_tc.setdefault(
                idx, {"id": "", "type": "function", "name": "", "args": []})
            if tc.get("id"):
                entry["id"] = tc["id"]
            if tc.get("type"):
                entry["type"] = tc["type"]
            func = tc.get("function") or {}
            if func.get("name"):
                entry["name"] += func["name"]
            if func.get("arguments"):
                entry["args"].append(func["arguments"])

    # -- result assembly -------------------------------------------------------
    def finish(self, is_chat):
        """Return the aggregated result in the non-streaming response shape."""
        self._end_line()
        if self._openai_mode:
            if self._complete_message is not None:
                return {"model": self._model,
                        "choices": [{"message": self._complete_message}]}
            # Deltas carry the tool name before the arguments JSON is
            # complete — echo the tool calls only now, with their full
            # arguments.
            for i in sorted(self._oai_tc):
                entry = self._oai_tc[i]
                self._echo_tool_call(entry["name"], "".join(entry["args"]))
            message = {"role": "assistant"}
            content = "".join(self._oai_content)
            reasoning = "".join(self._oai_reasoning)
            if content:
                message["content"] = content
            if reasoning:
                message["reasoning_content"] = reasoning
            if self._oai_tc:
                message["tool_calls"] = [
                    {"id": self._oai_tc[i]["id"],
                     "type": self._oai_tc[i]["type"],
                     "function": {"name": self._oai_tc[i]["name"],
                                  "arguments": "".join(self._oai_tc[i]["args"])}}
                    for i in sorted(self._oai_tc)]
            return {"model": self._model, "choices": [{"message": message}]}
        thinking = "".join(self._native_thinking)
        if is_chat:
            # The done=true chunk may repeat the complete message (Ollama) or
            # carry an empty one (some servers) — merge field by field so
            # neither duplication nor loss can happen.
            fm = self._final_message or {}
            content = "".join(self._native_content) or (fm.get("content") or "")
            thinking = thinking or (fm.get("thinking") or "")
            tool_calls = self._tool_calls or (fm.get("tool_calls") or [])
            message = {"role": fm.get("role", "assistant"), "content": content}
            if thinking:
                message["thinking"] = thinking
            if tool_calls:
                message["tool_calls"] = tool_calls
            result = {"model": self._model, "message": message, "done": True}
            if self._context is not None:
                result["context"] = self._context
            return result
        # /api/generate shape
        response = "".join(self._native_content)
        if not response and self._final_response:
            response = self._final_response
        if not thinking and self._final_thinking:
            thinking = self._final_thinking
        result = {"model": self._model, "response": response, "done": True}
        if thinking:
            result["thinking"] = thinking
        if self._context is not None:
            result["context"] = self._context
        return result

    # -- wire consumption --------------------------------------------------------
    def consume(self, response, is_chat):
        """Read the streaming body line by line and return the aggregated
        result dict. Handles Ollama NDJSON, OpenAI SSE, and servers that
        ignored stream=true and answered with one plain JSON body."""
        buf = ""
        try:
            for raw_line in response:
                line = (raw_line.decode('utf-8', errors='replace')
                        if isinstance(raw_line, (bytes, bytearray)) else raw_line)
                if self._openai_mode:
                    stripped = line.strip()
                    if not stripped or stripped.startswith(":"):
                        continue  # empty line or keep-alive comment
                    if stripped.startswith("data:"):
                        data = stripped[len("data:"):].strip()
                        if data == "[DONE]":
                            break
                        self.feed_openai_chunk(json.loads(data))
                        continue
                    # Not an SSE field: a server that ignored stream=true and
                    # sent one plain (possibly pretty-printed) JSON body.
                    buf += line + "\n"
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    # Not one-object-per-line: a server that ignored
                    # stream=true and sent one (pretty-printed) JSON body.
                    buf += line + "\n"
                    continue
                self.feed_ollama(obj)
        finally:
            self._end_line()
        if buf:
            if self._openai_mode:
                if not self._fed_any:
                    self.feed_openai_chunk(json.loads(buf))
            else:
                self.feed_ollama(json.loads(buf))
        return self.finish(is_chat)


def _rewrite_host_to_ip(url):
    """Rewrite the hostname of a plain-HTTP AI server URL to its resolved
    address, preferring IPv4. Used as a fallback when the server rejects a
    name in the Host header (llama.cpp-style DNS rebinding protection, 403
    'disallowed Host header'). URLs that already carry an IP literal, a
    loopback name or https (an IP would break certificate verification) are
    returned unchanged, as is a name that does not resolve."""
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    if parsed.scheme != "http" or not parsed.hostname:
        return url
    host = parsed.hostname
    if host == "localhost" or host.endswith(".localhost"):
        return url
    try:
        # An IP literal needs no rewrite; urlsplit strips the brackets of
        # IPv6 hosts, so ip_address() sees the bare form.
        ipaddress.ip_address(host)
        return url
    except ValueError:
        pass
    try:
        port = parsed.port
    except ValueError:
        return url
    try:
        infos = socket.getaddrinfo(host, None)
    except (OSError, UnicodeError):
        return url
    if not infos:
        return url
    # IPv4 first: an IPv6 record does not help when the server only listens
    # on v4, which is the common case for local AI servers.
    ipv4 = [i for i in infos if i[0] == socket.AF_INET]
    ip = (ipv4 or infos)[0][4][0]
    # Keep port, userinfo, path, query and fragment as given.
    userinfo, at, _ = parsed.netloc.rpartition("@")
    netloc = f"{userinfo}{at}{f'[{ip}]' if ':' in ip else ip}"
    if port is not None:
        netloc += f":{port}"
    return urllib.parse.urlunsplit(parsed._replace(netloc=netloc))


def _ip_host_variant(url):
    """The IP form of *url*'s host, or '' when *url* needs no rewrite."""
    rewritten = _rewrite_host_to_ip(url)
    return "" if rewritten == url else rewritten


def _env_flag(name):
    """True when the environment variable is set to a truthy value."""
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _is_host_header_rejection(error):
    """True for an HTTP 403 that complains about the Host header (llama.cpp
    answers 'disallowed Host header' when DNS rebinding protection rejects a
    name but would accept the IP)."""
    message = str(error)
    return "403" in message and "host" in message.lower()


class LlmAnalyzer:
    def __init__(self, host=None, model="default", debug=False, timeout=None, options=None, show_thinking=False, thinking_level="auto"):
        self.host = (host or os.environ.get("AI_HOST") or os.environ.get("OLLAMA_HOST") or "http://localhost:11434").rstrip('/')
        self.model = model
        self.debug = debug
        self.show_thinking = show_thinking
        # --thinking-level: auto | off | on | low | medium | high. Controls the
        # Ollama 'think' field (bool or budget level) and the OpenAI
        # 'reasoning_effort' parameter; an explicit --ai-option think=... wins.
        self.thinking_level = thinking_level or "auto"
        self.timeout = timeout if timeout is not None else int(os.environ.get("AI_TIMEOUT", os.environ.get("OLLAMA_TIMEOUT", "900")))
        self.options = options or {}
        # Trust tool capability by default: pbuild-ai supplies the tools itself,
        # and Ollama's advertised 'tools' tag is unreliable (e.g. qwen3.8:27b-q4
        # performs tool calls correctly yet is tagged 'completion' only). The
        # guard can be re-enabled on the strict path with trust_tools=false.
        # Popped here so it is never forwarded to the model.
        self._trust_tools = bool(self.options.pop("trust_tools", True))
        # Force tool calls in tool-calling rounds: tool_choice=required on
        # OpenAI-compatible servers, and a JSON-schema constrained retry instead
        # of a free-text nudge when a model still answers with text.
        # force_tools=false restores the plain nudge. Popped like trust_tools.
        self._force_tools = bool(self.options.pop("force_tools", True))
        # Cleared when the server rejects tool_choice / the model rejects 'think'.
        self._tool_choice_supported = True
        self._think_unsupported = False
        # Current human-readable label shown in the [AI] spinner while a
        # request runs (e.g. "Analyzing build failure"). Set by the callers.
        self._task = ""
        # Create opener early for Ollama detection
        self._opener = urllib.request.build_opener()
        self._opener.addheaders = [('Connection', 'keep-alive')]
        # Connecting by IP is only a fallback: the configured name stays the
        # primary address (name-based vhosts and proxies keep working), and
        # the resolved IP is used when the server rejects the Host header.
        # AI_KEEP_HOST=1 disables the fallback entirely.
        self._keep_host = _env_flag("AI_KEEP_HOST")
        self._host_is_ip = False
        self._ip_host = None

        # Detect OpenAI-compatible mode; fall back to the IP form of the host
        # when neither API answers by name.
        self._probed_context = None
        if not self._detect_server():
            _ip = self._ip_host_variant()
            if _ip and self._detect_server(_ip):
                self._switch_host(_ip, "probe")
        self._set_endpoints()
        self._context = None
        self._chat_context = None
        self.last_text_response = ""
        self._chat_supported = True
        self._tool_capability_cache = None
        self._model_thinking_capable = False
        self._tool_capable_names = []
        self.manager = None
        self._changed_files: set[str] = set()
        self._transcript_log_base = None
        self._transcript_index = 0
        self.reset_stats()

        # Discover the actual model name and context size
        # Only auto-discover when no explicit model was provided (i.e. still "default")
        self.max_tokens = 32768
        if self.model == "default":
            if self._is_ollama:
                # Ollama detected — use /api/tags for model discovery
                self._discover_ollama_model()
            elif self._openai_mode:
                self._discover_openai_model()
            if self.debug:
                source = "explicit /v1" if '/v1' in self.host else ("Ollama" if self._is_ollama else ("probed /v1" if self._openai_mode else "server"))
                print(f"[DEBUG] Server detected ({source}): {self.host} (model: {self.model})", flush=True)
        elif self._probed_context:
            # Explicit model: keep the context length the probe matched for it
            self.max_tokens = self._probed_context

        if self.options.get("num_ctx"):
            self.max_tokens = int(self.options["num_ctx"])
        elif not self._openai_mode:
            _ctx = self._fetch_default_num_ctx()
            if _ctx:
                self.max_tokens = _ctx

    def _detect_server(self, host=None):
        """Identify the server API at *host* (default: the configured host).

        An explicit /v1 URL means OpenAI mode. Otherwise Ollama's /api/version
        is probed first (native API with tools and num_ctx), then /v1/models
        so plain OpenAI-compatible server URLs work as well. Returns True
        when an API was identified; the flags keep the last result."""
        host = host or self.host
        self._is_ollama = False
        self._openai_mode = False
        if '/v1' in host:
            # Explicit /v1 in URL → OpenAI mode
            self._openai_mode = True
            return True
        _base_host = host.rstrip('/')
        if self._detect_ollama(_base_host):
            return True
        self._openai_mode = self._detect_openai(_base_host)
        return self._openai_mode

    def _set_endpoints(self):
        """(Re)compute the base URL and the API endpoints for the current
        host and detected mode."""
        if self._openai_mode:
            _base_host = (self.host.replace('/v1', '').rstrip('/')
                          if '/v1' in self.host else self.host.rstrip('/'))
            self._base_host = _base_host
            self.api_url = f"{_base_host}/v1/chat/completions"
            self.chat_api_url = self.api_url
        else:
            self._base_host = self.host.rstrip('/')
            self.api_url = f"{self._base_host}/api/generate"
            self.chat_api_url = f"{self._base_host}/api/chat"

    def _ip_host_variant(self):
        """The resolved-IP form of the configured host ('' when none is
        possible or the fallback is disabled). Resolved once, lazily."""
        if self._ip_host is None:
            self._ip_host = ("" if self._keep_host or self._host_is_ip
                             else _ip_host_variant(self.host))
        return self._ip_host

    def _switch_host(self, host, reason=""):
        """Use *host* instead of the configured one and recompute endpoints."""
        old = self.host
        self.host = host
        self._host_is_ip = True
        self._set_endpoints()
        if reason == "host":
            why = " (the server rejected the Host header)"
        elif reason == "probe":
            why = " (the server did not answer by name)"
        else:
            why = ""
        print(f"[AI] Using {host} for AI server {old}{why}. "
              f"Set AI_KEEP_HOST=1 to keep the name.", flush=True)

    def _failover_url(self, url):
        """URL rewritten to the IP form after a Host-header rejection, or ''
        when no failover applies. Switches the analyzer to the IP for the rest
        of the run."""
        if self._host_is_ip or self._keep_host:
            return ""
        if not self._ip_host_variant():
            return ""
        # Rewrite the URL itself so a path prefix shorter than self.host
        # (e.g. the /v1 base) is preserved.
        new_url = _rewrite_host_to_ip(url)
        if not new_url or new_url == url:
            return ""
        self._switch_host(self._ip_host_variant(), "host")
        return new_url

    def _detect_ollama(self, host):
        """Detect if the server is Ollama by querying /api/version.
        Returns True if Ollama is detected, False otherwise."""
        try:
            req = urllib.request.Request(
                f"{host.rstrip('/')}/api/version",
                headers={"Content-Type": "application/json"}
            )
            with self._opener.open(req, timeout=3) as resp:
                data = json.loads(resp.read().decode())
            # Ollama returns {"version": "0.x.x"} or similar
            is_ollama = isinstance(data, dict) and "version" in data
            if is_ollama:
                self._is_ollama = True
            return is_ollama
        except Exception:
            return False

    def _detect_openai(self, host):
        """Detect an OpenAI-compatible server by probing /v1/models.
        Returns True when the endpoint answers with a model list. Also
        records the context length advertised for the selected model
        (meta.n_ctx or context_length) so an explicit --ai-model still
        gets the right window."""
        try:
            req = urllib.request.Request(
                f"{host.rstrip('/')}/v1/models",
                headers={"Content-Type": "application/json"}
            )
            with self._opener.open(req, timeout=3) as resp:
                data = json.loads(resp.read().decode())
        except Exception:
            return False
        if not isinstance(data, dict):
            return False
        models = data.get("data") or data.get("models") or []
        if not isinstance(models, list):
            return False
        for entry in models:
            if not isinstance(entry, dict):
                continue
            name = entry.get("id") or entry.get("name") or entry.get("model") or ""
            if name == self.model:
                ctx = (entry.get("meta") or {}).get("n_ctx") or entry.get("context_length")
                if isinstance(ctx, int) and ctx > 0:
                    self._probed_context = ctx
                break
        return True

    def _model_supports_tools(self):
        """Whether the resolved model can receive tool-calling rounds.

        Ollama's advertised 'tools' tag is unreliable (qwen3.8:27b-q4 performs
        tool calls yet is tagged 'completion' only), and pbuild-ai supplies the
        tools itself, so this defaults to True and skips the advertising check.
        Setting trust_tools=false re-enables the strict advertised-capability
        gate. Fail-open: returns True on any error and for unknown models."""
        if getattr(self, '_trust_tools', False):
            # The model is trusted (default). Treat it as thinking- and
            # tool-capable so tool rounds get the usual reasoning defaults.
            self._model_thinking_capable = True
            return True
        if not getattr(self, '_is_ollama', False):
            return True
        if self._tool_capability_cache is not None:
            return self._tool_capability_cache
        supported = True
        self._model_thinking_capable = False
        self._tool_capable_names = []
        try:
            req = urllib.request.Request(
                f"{self.host}/api/tags",
                headers={"Content-Type": "application/json"}
            )
            with self._opener.open(req, timeout=10) as resp:
                data = json.loads(resp.read().decode())
            models = data.get("models") or []
            if models and isinstance(models, list):
                self._tool_capable_names = sorted(
                    (m.get("name") or m.get("model") or "")
                    for m in models
                    if "tools" in m.get("capabilities", [])
                )
                entry = next(
                    (m for m in models
                     if (m.get("name") or m.get("model")) == self.model),
                    None
                )
                if entry is not None:
                    supported = "tools" in entry.get("capabilities", [])
                    self._model_thinking_capable = (
                        "thinking" in entry.get("capabilities", [])
                    )
        except Exception:
            supported = True
        self._tool_capability_cache = supported
        return supported

    def _discover_ollama_model(self):
        """Discover Ollama model via /api/tags.
        Picks the first model that supports tool calling."""
        try:
            data = self._get_json(f"{self.host}/api/tags", timeout=10)
            if self.debug:
                print(f"[DEBUG] /api/tags response: {json.dumps(data)[:500]}", flush=True)
            models = data.get("models") or []
            if models and isinstance(models, list):
                # Prefer models with "tools" capability
                tool_models = [m for m in models if "tools" in m.get("capabilities", [])]
                candidates = tool_models if tool_models else models
                # Sort by parameter_size descending (prefer largest model)
                def _param_size(m):
                    s = m.get("details", {}).get("parameter_size", "")
                    # Parse "36.0B" -> 36.0, "5.1B" -> 5.1, "4.7B" -> 4.7
                    try:
                        return float(s.rstrip("Bb"))
                    except (ValueError, AttributeError):
                        return 0.0
                candidates.sort(key=_param_size, reverse=True)
                first = candidates[0]
                discovered = first.get("name") or first.get("model") or ""
                if discovered:
                    self.model = discovered
                    if self.debug:
                        print(f"[DEBUG] Discovered Ollama model: {self.model}", flush=True)
        except Exception as e:
            if self.debug:
                print(f"[DEBUG] Ollama model discovery failed: {e}", flush=True)

    def _extract_tool_calls_from_content(self, text):
        """Extract tool calls from message content when model outputs them as JSON text.
        Handles formats like:
        - Single JSON object per line: {"name": "edit_file", "arguments": {...}}
        - Multiple JSON objects concatenated
        - JSON with "args" or "arguments" field
        """
        tool_calls = []

        # First, fix literal newlines inside JSON string values
        def fix_json_newlines(s):
            result = []
            i = 0
            in_string = False
            escape = False
            while i < len(s):
                c = s[i]
                if escape:
                    escape = False
                    result.append(c)
                    i += 1
                    continue
                if c == '\\':
                    escape = True
                    result.append(c)
                    i += 1
                    continue
                if c == '\"':
                    in_string = not in_string
                    result.append(c)
                    i += 1
                    continue
                if in_string and c == '\n':
                    result.append('\\n')
                    i += 1
                    continue
                result.append(c)
                i += 1
            return ''.join(result)

        fixed_text = fix_json_newlines(text)

        # Extract complete JSON objects by tracking brace balance
        i = 0
        while i < len(fixed_text):
            if fixed_text[i] == '{':
                depth = 0
                in_string = False
                escape = False
                start = i
                for j in range(i, len(fixed_text)):
                    c = fixed_text[j]
                    if escape:
                        escape = False
                        continue
                    if c == '\\':
                        escape = True
                        continue
                    if c == '\"' and not escape:
                        in_string = not in_string
                        continue
                    if not in_string:
                        if c == '{':
                            depth += 1
                        elif c == '}':
                            depth -= 1
                            if depth == 0:
                                obj_str = fixed_text[start:j+1]
                                try:
                                    obj = json.loads(obj_str)
                                    if isinstance(obj, dict) and "name" in obj:
                                        name = obj["name"]
                                        # Handle different argument formats
                                        args = None
                                        if "arguments" in obj and isinstance(obj["arguments"], dict):
                                            args = obj["arguments"]
                                        elif "args" in obj and isinstance(obj["args"], dict):
                                            args = obj["args"]
                                        elif "path" in obj or "old_string" in obj or "new_string" in obj:
                                            # Inline format: {name, path, old_string, new_string}
                                            args = {k: v for k, v in obj.items() if k != "name" and k != "type"}
                                        if args is not None:
                                            tool_calls.append({
                                                "function": {"name": name, "arguments": json.dumps(args)},
                                                "type": "function"
                                            })
                                except json.JSONDecodeError:
                                    pass
                                i = j + 1
                                break
                else:
                    i += 1
            else:
                i += 1
        return tool_calls

    @staticmethod
    def _estimate_tokens(text):
        return max(1, len(text) // 4)

    def _fetch_default_num_ctx(self):
        if self._openai_mode:
            return None
        try:
            payload = json.dumps({"model": self.model}).encode()
            req = urllib.request.Request(
                f"{self.host}/api/show",
                data=payload,
                headers={"Content-Type": "application/json"}
            )
            with self._opener.open(req, timeout=30) as resp:
                data = json.loads(resp.read().decode())
            for key, value in data.get("model_info", {}).items():
                if key.endswith(".context_length"):
                    return int(value)
        except Exception:
            pass
        return None

    def _get_json(self, url, timeout=10):
        """GET *url* and decode the JSON body. A 403 complaining about the
        Host header switches to the IP form of the host once and retries."""
        def _open(target):
            req = urllib.request.Request(
                target, headers={"Content-Type": "application/json"})
            with self._opener.open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())

        try:
            return _open(url)
        except urllib.error.HTTPError as e:
            body = e.read().decode('utf-8', errors='replace')[:2000] if e.fp else ''
            error = RuntimeError(f"HTTP Error {e.code}: {e.reason} — {body}")
            new_url = self._failover_url(url) if _is_host_header_rejection(error) else ""
            if not new_url:
                raise
            return _open(new_url)

    def _discover_openai_model(self):
        """Query /v1/models to get the actual model name and context size.
        Handles both OpenAI standard format ({"data": [{"id": ...}]})
        and llama.cpp format ({"models": [{"name": ...}]}).
        Also extracts n_ctx from llama.cpp meta field."""
        try:
            data = self._get_json(f"{self._base_host}/v1/models", timeout=10)
            if self.debug:
                print(f"[DEBUG] /v1/models response: {json.dumps(data)[:500]}", flush=True)
            # OpenAI standard: {"data": [{"id": "model-name", ...}]}
            # llama.cpp: {"models": [{"name": "model-name", ...}], "data": [{"id": ..., "meta": {"n_ctx": ...}}]}
            models = data.get("data") or data.get("models") or []
            if models and isinstance(models, list):
                first = models[0]
                discovered = first.get("id") or first.get("name") or first.get("model") or ""
                if discovered:
                    self.model = discovered
                # Extract n_ctx from meta (llama.cpp format) or the
                # context_length field some servers advertise directly
                meta = first.get("meta") or {}
                n_ctx = meta.get("n_ctx") or first.get("context_length")
                if n_ctx and isinstance(n_ctx, int) and n_ctx > 0:
                    self.max_tokens = n_ctx
                    if self.debug:
                        print(f"[DEBUG] Context size from /v1/models: {n_ctx}", flush=True)
        except Exception as e:
            if self.debug:
                print(f"[DEBUG] Model discovery failed: {e}", flush=True)

    def count_tokens(self, text):
        if not text:
            return 0
        if self._openai_mode:
            return self._estimate_tokens(text)
        try:
            payload = json.dumps({"model": self.model, "content": text}).encode()
            req = urllib.request.Request(
                f"{self.host}/api/tokenize",
                data=payload,
                headers={"Content-Type": "application/json"}
            )
            with self._opener.open(req, timeout=30) as resp:
                data = json.loads(resp.read().decode())
            return len(data.get("tokens", []))
        except Exception:
            return self._estimate_tokens(text)

    def reset_context(self):
        self._context = None
        self._chat_context = None
        self.last_text_response = ""

    def _apply_options_and_format(self, payload, tool_calling=False):
        """Inject AI options and format into payload.

        By default format=json is sent on every /api/generate request.
        Tool-calling requests (/api/chat with tools) skip format=json
        because it conflicts with the native tool_calls response format.

        Models can opt out entirely by setting format=text in their config
        (e.g. via models.yaml or --ai-option format=text).
        The 'format' key is removed from options since it is not a model
        option — it is a top-level field.
        """
        if self._openai_mode:
            return payload
        opts = self.options.copy() if self.options else {}
        fmt = opts.pop("format", None)
        if fmt == "text":
            pass
        elif not tool_calling:
            payload["format"] = "json"
        # Always set num_ctx/num_predict so large prompts (e.g. a spec file
        # plus AGENTS.md context) are not clipped by Ollama's 4096 default.
        # Must not run after format removal failed or the caller may get a
        # truncated prompt and start answering prose instead of tool calls.
        opts.setdefault("num_ctx", self.max_tokens)
        # Cap the output budget on tool-calling rounds: a collapsed model with a
        # huge num_predict (defaults to max_tokens = full context) otherwise
        # rambles for tens of thousands of tokens (e.g. fenced 'write_file(...)'
        # escapes) instead of returning a structured tool_call. An explicit user
        # value wins. 16384 leaves room for thinking-capable models (qwen3.6) to
        # reason about the change AND still emit the tool call — 8192 was fully
        # consumed by the reasoning itself on big prompts, so _extract_tool_calls
        # never saw a complete call. With --thinking-level off/low the models
        # spend no tokens on reasoning, so the smaller budget is enough.
        _lvl = getattr(self, "thinking_level", "auto")
        _tool_budget = 8192 if _lvl in ("off", "low") else 16384
        opts.setdefault("num_predict", (_tool_budget if tool_calling else self.max_tokens))
        # Thinking-capable models (e.g. qwen3.6) drift into prose replies and
        # skip tool calls when thinking is not explicitly enabled on Ollama,
        # so default it on for tool-calling rounds. An explicit user value
        # (think or thinking) always wins. Ollama reads 'think' as a top-level
        # request field and ignores it inside 'options'.
        think = None
        for _k in ("think", "thinking"):
            if _k in opts:
                _v = opts.pop(_k)
                if think is None:
                    think = _v
        if think is None:
            think = self._default_think(tool_calling)
        if think is not None and not (think and self._think_unsupported):
            payload["think"] = think
        if opts:
            payload["options"] = opts
        return payload

    def _default_think(self, tool_calling):
        """Default value for Ollama's 'think' field when the user set no
        think/thinking option, derived from --thinking-level. Returns None to
        omit the field. Explicit --ai-option think=... bypasses this entirely."""
        lvl = getattr(self, "thinking_level", "auto")
        if lvl == "auto":
            # Historical default: thinking on for tool-calling rounds of
            # models detected as thinking-capable.
            return True if (tool_calling and self._model_thinking_capable) else None
        # Explicit levels also apply to trusted models (Ollama's advertised
        # capability tags are unreliable, so trust_tools treats them capable).
        if not (self._model_thinking_capable or getattr(self, '_trust_tools', False)):
            return None
        if lvl == "off":
            return False
        if lvl == "on":
            return True
        # low|medium|high: thinking budget levels accepted by recent Ollama.
        return lvl

    def _to_openai_options(self):
        """Map AI-style options to OpenAI API parameters."""
        opts = self.options.copy() if self.options else {}
        openai_params = {}
        # --thinking-level maps to 'reasoning_effort' on OpenAI-compatible
        # servers; 'auto'/'on' leave the server default untouched.
        lvl = getattr(self, "thinking_level", "auto")
        if lvl == "off":
            openai_params["reasoning_effort"] = "none"
        elif lvl in ("low", "medium", "high"):
            openai_params["reasoning_effort"] = lvl
        # Direct mappings
        if "temperature" in opts:
            openai_params["temperature"] = opts["temperature"]
        if "top_p" in opts:
            openai_params["top_p"] = opts["top_p"]
        if "num_predict" in opts:
            openai_params["max_tokens"] = opts["num_predict"]
        elif "num_ctx" in opts:
            openai_params["max_tokens"] = opts["num_ctx"]
        if "seed" in opts:
            openai_params["seed"] = opts["seed"]
        if "stop" in opts:
            openai_params["stop"] = opts["stop"]
        # Always set max_tokens to avoid Ollama's default 4096 limit
        # which is too small for thinking models + long prompts
        if "max_tokens" not in openai_params:
            openai_params["max_tokens"] = self.max_tokens
        return openai_params

    def _to_openai_tools(self, tools):
        """Convert AI-style tools to OpenAI function-calling format."""
        if not tools:
            return None
        openai_tools = []
        for tool in tools:
            if tool.get("type") == "function":
                func = tool.get("function", {})
                openai_tools.append({
                    "type": "function",
                    "function": {
                        "name": func.get("name", ""),
                        "description": func.get("description", ""),
                        "parameters": func.get("parameters", {}),
                    }
                })
            else:
                openai_tools.append(tool)
        return openai_tools

    def _to_openai_messages(self, messages):
        """Convert AI messages to OpenAI chat format."""
        openai_msgs = []
        for msg in messages:
            role = msg.get("role", "")
            content = msg.get("content", "")
            if role == "tool":
                # AI tool result -> OpenAI tool message
                openai_msgs.append({
                    "role": "tool",
                    "content": str(content),
                    "tool_call_id": msg.get("tool_call_id", ""),
                })
            elif role == "assistant" and msg.get("tool_calls"):
                # AI assistant with tool_calls -> OpenAI assistant
                openai_tool_calls = []
                for tc in msg["tool_calls"]:
                    func = tc.get("function", {})
                    args = func.get("arguments", "")
                    if isinstance(args, dict):
                        args = json.dumps(args)
                    openai_tool_calls.append({
                        "id": tc.get("id", f"call_{len(openai_tool_calls)}"),
                        "type": "function",
                        "function": {
                            "name": func.get("name", ""),
                            "arguments": args,
                        }
                    })
                openai_msgs.append({
                    "role": "assistant",
                    "content": content or None,
                    "tool_calls": openai_tool_calls,
                })
            else:
                openai_msgs.append({
                    "role": role,
                    "content": content,
                })
        return openai_msgs

    def _ai_response_from_openai(self, result):
        """Convert OpenAI chat completion response to AI format."""
        choice = result.get("choices", [{}])[0]
        message = choice.get("message", {})
        ai_msg = {"role": message.get("role", "assistant")}
        content = message.get("content", "")
        if content:
            ai_msg["content"] = content
        # Thinking/CoT OpenAI-compatible servers (e.g. llama.cpp /v1 with
        # reasoning models) put the chain-of-thought in 'reasoning_content';
        # carry it over as the AI 'thinking' field so the native/OpenAI
        # handling stays uniform.
        reasoning = message.get("reasoning_content")
        if reasoning:
            ai_msg["thinking"] = reasoning
        if message.get("tool_calls"):
            ai_msg["tool_calls"] = []
            for tc in message["tool_calls"]:
                func = tc.get("function", {})
                args = func.get("arguments", "{}")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        args = {}
                ai_msg["tool_calls"].append({
                    "id": tc.get("id", ""),
                    "function": {
                        "name": func.get("name", ""),
                        "arguments": args,
                    }
                })
        return {"message": ai_msg}

    def _generate_to_openai_payload(self, payload):
        """Convert AI /api/generate payload to OpenAI /v1/chat/completions format."""
        messages = []
        system = payload.get("system", "")
        prompt = payload.get("prompt", "")
        if system:
            messages.append({"role": "system", "content": system})
        if prompt:
            messages.append({"role": "user", "content": prompt})
        openai_payload = {
            "model": self.model,
            "messages": messages,
            "stream": False,
        }
        openai_params = self._to_openai_options()
        openai_payload.update(openai_params)
        return openai_payload

    def reset_stats(self):
        self.ai_calls = 0
        self.ai_time = 0.0

    def print_stats(self, manager=None, program_start=None, skill_manager=None):
        if skill_manager is not None and skill_manager.activated_skills:
            print(f"[STATS] Skills used: {', '.join(sorted(skill_manager.activated_skills))}")
        parts = [f"[STATS] AI model: {self.model}  |  AI calls: {self.ai_calls}  |  AI time: {self.ai_time:.1f}s"]
        if manager is not None:
            parts.append(f"pbuild calls: {manager.pbuild_calls}  |  pbuild time: {manager.pbuild_time:.1f}s")
        if program_start is not None:
            total = time.time() - program_start
            parts.append(f"total runtime: {total:.1f}s")
        print("  |  ".join(parts))

    def _chat_to_generate_payload(self, messages):
        """Convert chat-format messages to /api/generate payload (system + prompt, no tools)."""
        system = ''
        prompt_parts = []
        for msg in messages:
            role = msg.get('role', '')
            content = msg.get('content', '')
            if role == 'system' and content:
                system += content + '\n'
            elif content:
                prompt_parts.append(f"{role}: {content}")
        payload = {
            "model": self.model,
            "system": system.strip() or None,
            "prompt": '\n'.join(prompt_parts) if prompt_parts else '.',
            "stream": False,
        }
        self._apply_options_and_format(payload)
        return payload

    def _request(self, url, payload):
        """Send one request. Ollama aborts a generation that keeps repeating
        the same tokens ("token repeat limit reached"); such a request is
        retried with a higher repeat penalty and temperature (and thinking
        off on the last try) instead of failing the whole run."""
        for attempt in range(_REPEAT_LIMIT_RETRIES + 1):
            try:
                return self._request_once(url, payload)
            except RuntimeError as e:
                if _is_host_header_rejection(e):
                    # The server rejects a Host header that is a name: retry
                    # once through the resolved IP, then stay on it.
                    _new_url = self._failover_url(url)
                    if _new_url:
                        return self._request_once(_new_url, payload)
                if not _is_repeat_limit_error(e) or attempt == _REPEAT_LIMIT_RETRIES:
                    raise
                payload = self._less_repetitive(payload, attempt)
                print(f"[AI] Model got stuck repeating itself; retrying "
                      f"({attempt + 1}/{_REPEAT_LIMIT_RETRIES}) with repeat_penalty="
                      f"{payload.get('options', {}).get('repeat_penalty', payload.get('frequency_penalty'))}"
                      f"{', thinking off' if payload.get('think') is False else ''}...", flush=True)

    def _less_repetitive(self, payload, attempt):
        payload = dict(payload)
        opts = dict(payload.get("options") or self.options or {})
        for _k in ("format", "think", "thinking"):
            opts.pop(_k, None)
        opts["repeat_penalty"] = round(max(float(opts.get("repeat_penalty") or 1.0), 1.1) + 0.1, 2)
        opts["temperature"] = round(min(1.0, float(opts.get("temperature") or 0.7) + 0.2), 2)
        payload["options"] = opts
        if self._openai_mode:
            payload["frequency_penalty"] = round(0.3 * (attempt + 1), 2)
            payload["temperature"] = opts["temperature"]
        if attempt >= 1:
            payload["think"] = False
        return payload

    def _fetch_raw(self, req, payload, spinner_prefix, spinner_suffix):
        """One HTTP round trip returning the raw response body. With
        --show-thinking the response is consumed as a stream — thinking and
        content are echoed live to stderr while they arrive, and the
        aggregated result is re-serialized so callers see the same
        non-streaming shape. The spinner is suppressed while streaming: the
        live output replaces it as progress feedback."""
        if self.show_thinking:
            with self._opener.open(req, timeout=self.timeout) as response:
                result = _StreamAggregator(self._openai_mode).consume(
                    response, is_chat="messages" in payload)
            return json.dumps(result)
        with Spinner(prefix=spinner_prefix, suffix=spinner_suffix, color=AI_COLOR):
            with self._opener.open(req, timeout=self.timeout) as response:
                return response.read().decode('utf-8')

    def _request_once(self, url, payload):
        if self._openai_mode:
            _passthrough = {k: payload[k] for k in ("tool_choice", "response_format",
                                                    "frequency_penalty", "temperature") if k in payload}
            # Transform AI payload to OpenAI format
            if payload.get("messages") and payload.get("tools"):
                # Chat completion with tools
                openai_payload = {
                    "model": self.model,
                    "messages": self._to_openai_messages(payload["messages"]),
                    "tools": self._to_openai_tools(payload["tools"]),
                    "stream": False,
                }
                openai_params = self._to_openai_options()
                openai_payload.update(openai_params)
                payload = openai_payload
            elif payload.get("messages"):
                # Chat completion without tools
                openai_payload = {
                    "model": self.model,
                    "messages": self._to_openai_messages(payload["messages"]),
                    "stream": False,
                }
                openai_params = self._to_openai_options()
                openai_payload.update(openai_params)
                payload = openai_payload
            elif payload.get("prompt") or payload.get("system"):
                # Generate -> chat completions
                payload = self._generate_to_openai_payload(payload)
            payload.update(_passthrough)
            # Remove AI-specific fields
            payload.pop("context", None)
            payload.pop("format", None)
            payload.pop("options", None)
        else:
            if payload.get("context") is None:
                payload.pop("context", None)
        if self.show_thinking:
            payload = dict(payload, stream=True)
        if self.debug:
            payload_str = json.dumps(payload)
            print(f"[DEBUG] AI request ({len(payload_str)} bytes):\n{payload_str}", flush=True)
        t0 = time.time()
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode('utf-8'),
            headers={'Content-Type': 'application/json'}
        )
        try:
            model_name = payload.get('model', self.model)
            _psize = payload.get("prompt")
            if _psize:
                _tok = self.count_tokens(_psize)
                _ctx_str = f" ({_tok//1024}k/{self.max_tokens//1024}k tok)"
            elif payload.get("messages"):
                _all_text = "\n".join(m.get("content", "") or "" for m in payload["messages"])
                _tok = self.count_tokens(_all_text)
                _ctx_str = f" ({_tok//1024}k/{self.max_tokens//1024}k tok)"
            else:
                _ctx_str = ""
            raw = self._fetch_raw(req, payload, f"[AI] {model_name}{_ctx_str}",
                                  getattr(self, "_task", "") or "")
        except urllib.error.HTTPError as e:
            body = e.read().decode('utf-8', errors='replace')[:2000] if e.fp else ''
            if self.debug:
                print(f"[DEBUG] AI HTTP {e.code} response body:\n{body}", flush=True)
            raise RuntimeError(f"HTTP Error {e.code}: {e.reason} — {body}") from e
        except OSError as e:
            if self.debug:
                print(f"[DEBUG] AI request failed (will retry once): {e}", flush=True)
            time.sleep(2)
            try:
                raw = self._fetch_raw(req, payload, f"[AI] {model_name}{_ctx_str}",
                                      getattr(self, "_task", "") or "")
            except urllib.error.HTTPError as e2:
                body2 = e2.read().decode('utf-8', errors='replace')[:2000] if e2.fp else ''
                raise RuntimeError(f"HTTP Error {e2.code}: {e2.reason} — {body2}") from e2
            except OSError as e2:
                raise RuntimeError(
                    f"AI connection failed after retry ({self.timeout}s timeout): {e2}"
                ) from e2
        elapsed = time.time() - t0
        self.ai_calls += 1
        self.ai_time += elapsed
        if self.debug:
            print(f"[DEBUG] AI raw response ({len(raw)} bytes, {elapsed:.1f}s):\n{raw}", flush=True)
        result = json.loads(raw)
        # Transform OpenAI response to AI format
        if self._openai_mode:
            result = self._ai_response_from_openai(result)
        self._write_ai_transcript(payload, raw)
        return result

    def analyze(self, system_prompt, context_data, agents_md=None, format_json=False, task=""):
        self._task = task or ""
        _char_limit = self.max_tokens * 6
        context_data = (context_data or "")[:_char_limit]
        if agents_md:
            agents_md = agents_md[:20000]
        # OpenAI-compatible chat servers keep the system prompt in a dedicated
        # role instead of folding it into the user turn, so the skill rules do
        # not get repeated inside the context and long prompts stay parseable.
        # The native mode keeps the historical flat "system + context" prompt.
        if self._openai_mode:
            payload = {"model": self.model, "system": system_prompt, "stream": False}
            prompt = f"Here is the context:\n{context_data}"
            if agents_md:
                prompt += f"\n\n--- AGENTS.md ---\n{agents_md}"
            payload["prompt"] = prompt[:_char_limit]
        else:
            full_prompt = f"{system_prompt}\n\nHere is the context:\n{context_data}"
            if agents_md:
                full_prompt += f"\n\n--- AGENTS.md ---\n{agents_md}"
            full_prompt = full_prompt[:_char_limit]
            payload = {"model": self.model, "prompt": full_prompt, "stream": False}
        if format_json:
            self._apply_options_and_format(payload)
        else:
            opts = self.options.copy() if self.options else {}
            opts.pop("format", None)
            if opts:
                payload["options"] = opts
        self._context = None
        try:
            result = self._request(self.api_url, payload)
            if (not self._openai_mode and not (result.get('response') or '').strip()
                    and not (result.get('thinking') or '').strip()
                    and payload.get('think') is not False):
                # Thinking models sometimes stop right away with neither an
                # answer nor thoughts; one retry without thinking usually works.
                print("[AI] Empty response; retrying once with thinking off...", flush=True)
                payload = dict(payload, think=False)
                result = self._request(self.api_url, payload)
            self._context = result.get("context")
            if self._openai_mode:
                # OpenAI responses keep the answer in message.content (and
                # thinking in message.thinking via _ai_response_from_openai).
                _ai_msg = result.get("message", {})
                response_text = (_ai_msg.get("content") or "").strip()
                if not response_text and _ai_msg.get("thinking"):
                    response_text = _ai_msg.get("thinking", "").strip()
            else:
                response_text = result.get('response', '').strip()
                # Some thinking/CoT models (e.g. qwen3.6) put the JSON output
                # in the 'thinking' field when format=json is active.
                if not response_text and result.get('thinking'):
                    response_text = result.get('thinking', '').strip()
            # When format=json is sent, the model outputs JSON text.
            # Try to extract meaningful content from the JSON structure.
            if response_text:
                try:
                    parsed = json.loads(response_text)
                    if isinstance(parsed, dict):
                        texts = _extract_text_from_json(parsed)
                        if texts:
                            response_text = max(texts, key=len)
                except (json.JSONDecodeError, ValueError):
                    pass
            # If the response is empty (or only contains empty JSON), show a clean message
            if not response_text:
                response_text = "(model returned empty response)"
            else:
                try:
                    parsed = json.loads(response_text)
                    if isinstance(parsed, dict) and not _extract_text_from_json(parsed, min_length=1):
                        response_text = "(model returned empty response)"
                except (json.JSONDecodeError, ValueError, TypeError):
                    pass
            return response_text
        except Exception as e:
            print(f"[AI ERROR] {e}")
            if _is_repeat_limit_error(e):
                return "(model returned empty response)"
            sys.exit(2)

    def _write_analysis_file(self, response_text):
        if self.manager and hasattr(self.manager, '_last_log_path') and self.manager._last_log_path:
            base = str(self.manager._last_log_path)
            analyze_path = Path(base + '.analyze')
            analyze_path.parent.mkdir(parents=True, exist_ok=True)
            filtered = self._strip_spec_from_analysis(response_text)
            analyze_path.write_text(filtered, encoding='utf-8')
            print(f"[BUILD LOG] Wrote {len(filtered)} bytes to {analyze_path}")

    def _write_ai_transcript(self, request_payload, response_raw):
        """Store the raw AI request payload and raw HTTP response body next to
        the current build log as build-N.log.ai_raw_request.<idx> and
        build-N.log.ai_raw_answer.<idx>. The per-build counter restarts for
        every new build step, so each build attempt gets its own numbering."""
        try:
            base = ""
            if self.manager and hasattr(self.manager, '_last_log_path') and self.manager._last_log_path:
                base = str(self.manager._last_log_path)
            if not base:
                return
            if getattr(self, '_transcript_log_base', None) != base:
                self._transcript_log_base = base
                self._transcript_index = 0
            self._transcript_index += 1
            idx = self._transcript_index
            req_path = Path(base + f'.ai_raw_request.{idx}')
            ans_path = Path(base + f'.ai_raw_answer.{idx}')
            req_path.parent.mkdir(parents=True, exist_ok=True)
            req_text = json.dumps(request_payload, indent=2, ensure_ascii=False)
            req_path.write_text(req_text, encoding='utf-8')
            ans_path.write_text(response_raw, encoding='utf-8')
            print(f"[BUILD LOG] Wrote {len(req_text)}/{len(response_raw)} bytes to "
                  f"{req_path.name}, {ans_path.name}")
        except Exception as e:
            print(f"[WARNING] Failed to write AI transcript: {e}")

    def _add_changed_file(self, abs_or_rel_path):
        """Track a file modified outside call_with_tools (e.g. via spec rewrite)."""
        if self.manager and hasattr(self.manager, 'base_dir'):
            try:
                p = Path(abs_or_rel_path)
                if p.is_absolute():
                    p = p.relative_to(self.manager.base_dir)
                self._changed_files.add(str(p))
            except ValueError:
                pass

    def _write_tool_changes(self, before_contents=None):
        """Write .tool_changes file next to the current build log with diffs of
        every source file the LLM modified this round. Only writes when files
        were actually changed (self._changed_files is non-empty).

        before_contents: optional dict[str, str] mapping relative file paths to
        their content BEFORE edits — used to generate proper diffs for untracked
        files (instead of showing the entire file as new via git diff --no-index)."""
        if not (self.manager and hasattr(self.manager, '_last_log_path') and self.manager._last_log_path):
            return
        base = str(self.manager._last_log_path)
        diff_path = Path(base + '.tool_changes')
        try:
            ws = self.manager.base_dir if hasattr(self.manager, 'base_dir') else None
            if not ws:
                return

            def _is_source_file(path: str) -> bool:
                parts = path.split('/')
                if any(p.startswith('_build.') or p == 'results' or p == '.pc'
                       for p in parts):
                    return False
                filename = parts[-1]
                if filename.startswith('results.') or filename == 'benchmark-report.html':
                    return False
                if any(path.endswith(ext) for ext in ('.log', '.analyze', '.pai.context')):
                    return False
                return True

            if not self._changed_files:
                print("[DIFF_DEBUG] no files changed by LLM this round")
                return

            changed = [f for f in self._changed_files if _is_source_file(f)]
            excluded = [f for f in self._changed_files if not _is_source_file(f)]
            if excluded:
                print(f"[DIFF_DEBUG] filtered out (not source): {excluded}")
            if not changed:
                print("[DIFF_DEBUG] all changed files are non-source — no diff")
                return

            before_contents = before_contents or {}

            def _content_based_diff(rel_path):
                """Generate a unified diff from before/after content snapshots."""
                before = before_contents.get(rel_path)
                if before is None:
                    return None
                abs_path = Path(ws) / rel_path
                try:
                    after = abs_path.read_text(encoding='utf-8')
                except Exception:
                    return None
                if before == after:
                    return None
                lines = list(difflib.unified_diff(
                    before.splitlines(),
                    after.splitlines(),
                    fromfile=rel_path,
                    tofile=rel_path,
                ))
                if not lines:
                    return None
                return '\n'.join(line.rstrip('\n') for line in lines) + '\n'

            diff_parts = []
            for f in sorted(changed):
                # 1) Try git diff (works for tracked files)
                r = subprocess.run(
                    ["git", "diff", "--", f],
                    cwd=ws, capture_output=True, text=True, timeout=30
                )
                if r.returncode == 0 and r.stdout.strip():
                    diff_parts.append(r.stdout)
                    continue
                # 2) Try git diff --staged
                r = subprocess.run(
                    ["git", "diff", "--staged", "--", f],
                    cwd=ws, capture_output=True, text=True, timeout=30
                )
                if r.returncode == 0 and r.stdout.strip():
                    diff_parts.append(r.stdout)
                    continue
                # 3) Try content-based diff (for untracked files with before snapshot)
                cd = _content_based_diff(f)
                if cd is not None:
                    diff_parts.append(cd)
                    continue
                # 4) Last resort: show as new file (untracked, no before snapshot)
                r = subprocess.run(
                    ["git", "diff", "--no-index", "/dev/null", f],
                    cwd=ws, capture_output=True, text=True, timeout=30
                )
                if r.returncode in (0, 1) and r.stdout.strip():
                    diff_parts.append(r.stdout)

            if diff_parts:
                diff_text = '\n'.join(p.rstrip('\n') for p in diff_parts) + '\n'
                diff_path.write_text(diff_text, encoding='utf-8')
                print(f"[BUILD LOG] Wrote {len(diff_text)} bytes to {diff_path}")
                self._changed_files.clear()
            else:
                print("[DIFF_DEBUG] no diffs could be generated for changed files")
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            pass

    @staticmethod
    def _strip_spec_from_analysis(text):
        """Remove embedded spec file content from analysis text, keeping only the analysis."""
        if not text:
            return text
        # Check if the entire response IS a spec file (no analysis at all)
        _first = next((l.strip() for l in text.split('\n') if l.strip()), '')
        _has_analysis_markers = any(m in text for m in (
            '### Error', '### Solution', '### Root Cause', '### Fix',
            '**Error**', '**Fix**', '**Solution**', '**Root Cause**',
            'Error Analysis', 'Error Cause', 'root cause',
        ))
        _looks_like_spec = _first.startswith('#') and 'Name:' in text and 'Version:' in text and (
            '%prep' in text or '%build' in text or '%install' in text or '%files' in text or '%description' in text
        )
        if _looks_like_spec and not _has_analysis_markers:
            return "(LLM returned spec file content instead of error analysis — see terminal output for the actual analysis)"
        # Strip fenced spec blocks
        lines = text.split('\n')
        result_lines = []
        in_spec_block = False
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith('```spec') or (stripped.startswith('```') and any(
                l.strip().startswith(('Name:', 'Summary:', 'Version:', '%', '#'))
                for l in lines[max(0, i):min(len(lines), i + 5)]
            )):
                in_spec_block = True
                continue
            if in_spec_block and stripped == '```':
                in_spec_block = False
                continue
            if in_spec_block:
                continue
            result_lines.append(line)
        filtered = '\n'.join(result_lines).rstrip()
        if not filtered or len(filtered) < 20:
            return text
        return filtered

    def _request_tool_round(self, payload):
        """_request() for tool-calling rounds. Drops optional fields the server
        rejects with HTTP 4xx and retries: 'think' for models without thinking
        support (trust_tools marks every model thinking-capable) and
        'tool_choice' for OpenAI-compatible servers that do not implement it."""
        while True:
            try:
                return self._request(self.chat_api_url, payload)
            except RuntimeError as e:
                _msg = str(e)
                if not _msg.startswith("HTTP Error 4"):
                    raise
                if payload.get("think") and "think" in _msg.lower():
                    print(f"[AI] {self.model} rejected thinking — retrying without 'think'.", flush=True)
                    self._think_unsupported = True
                    payload.pop("think")
                    continue
                if "tool_choice" in payload:
                    print("[AI] Server rejected tool_choice=required — retrying without it.", flush=True)
                    self._tool_choice_supported = False
                    payload.pop("tool_choice")
                    continue
                raise

    def _forced_tool_call(self, messages, tools):
        """Ask again for a tool call with the output grammar-constrained to
        ``{"name", "arguments"}`` of one of *tools*, so the model cannot answer
        with prose. Returns the extracted tool calls, or None when the request
        itself failed (e.g. the server does not support the constraint)."""
        payload = {"model": self.model, "messages": messages, "stream": False}
        schema = _tool_call_schema(tools)
        if self._openai_mode:
            payload["response_format"] = {"type": "json_schema",
                                          "json_schema": {"name": "tool_call", "schema": schema}}
        else:
            self._apply_options_and_format(payload, tool_calling=True)
            payload["format"] = schema
            # The reasoning already happened in the text reply; thinking output
            # is not grammar-constrained and would only delay the call.
            if payload.get("think"):
                payload["think"] = False
        try:
            result = self._request(self.chat_api_url, payload)
        except Exception as e:
            print(f"[AI] Constrained tool-call request failed: {e}", flush=True)
            return None
        message = result.get("message", {}) or {}
        text = (message.get("content") or message.get("thinking") or "").strip()
        tool_calls = message.get("tool_calls") or []
        if not tool_calls and text:
            tool_calls = self._extract_tool_calls_from_content(text)
        return tool_calls

    def _finish_tool_loop(self, messages, args, all_results):
        """Handle a finish() call: record its outcome as the assistant's text
        reply (so [ABORT: ...] / nothing-to-do checks keep working) and end
        the loop like a text-only answer would."""
        text = _finish_text(args)
        self.last_text_response = text
        messages.append({"role": "assistant", "content": text})
        print(f"[AI] finish: {text[:200]}", flush=True)
        return all_results

    def call_with_tools(self, messages, tools, manager, workspace_dir=None, allow_tool_scripts=False, max_rounds=15, interactive=False, task="", file_versions=None, blocked_files=None, buildroot_runner=None):
        # Human-readable task label shown in the [AI] spinner while a round runs.
        self._task = task or ""
        _base_task = task or ""
        _max_display = max_rounds if max_rounds > 0 else 999999
        _last_activity = ""
        max_rounds = max_rounds if max_rounds > 0 else 999999
        # Reset the Ollama conversation context only when this call starts a FRESH
        # conversation (no prior assistant tool-calling rounds in `messages`).
        # Fresh calls — version research, version update, post-update follow-up,
        # or the first fix attempt — must not inherit stale context from an earlier
        # unrelated call (which previously made the AI echo unrelated text instead
        # of producing tool calls).  Continuation calls (2nd+ fix attempt on the
        # same package) keep the context, because message-pruning drops older
        # rounds from `messages` and `_chat_context` is the remaining memory of
        # the earlier fix attempts and build failures.
        if not any(m.get("role") == "assistant" and m.get("tool_calls") for m in messages):
            self._chat_context = None
        # Tool calling is the only thing this method can do.  If the chat API
        # is unavailable (e.g. a server that only speaks /api/generate), do not
        # silently degrade to a tool-less text round — that used to produce
        # "results" nobody looked at.  Fail loudly instead.
        if not self._chat_supported:
            print("[AI ERROR] Tool calling requires the chat API, which is "
                  "unavailable on this server. Cannot proceed without tools.",
                  flush=True)
            sys.exit(2)
        if not self._model_supports_tools():
            _hint = ""
            if self._tool_capable_names:
                _hint = (" Tool-capable models on this server: "
                         + ", ".join(self._tool_capable_names[:6]) + ".")
            print(f"[AI ERROR] Model {self.model} does not advertise a 'tools' "
                  f"capability on {self.host}; tool-calling phases cannot work. "
                  f"Select a tool-capable model with --model.{_hint}", flush=True)
            sys.exit(2)
        _nudged = False
        _forced_retries = 0
        _forced_failed = False
        # Offer the finish tool so the model can end the loop with a tool call;
        # only then is it safe to require a tool call in every reply.
        _force = self._force_tools and bool(tools)
        if _force and not any(t.get("function", {}).get("name") == FINISH_TOOL_NAME for t in tools):
            tools = list(tools) + [FINISH_TOOL]
        all_results = []
        # Reuse caller-provided version/block state so anti-oscillation detection
        # survives across fix attempts (each attempt calls call_with_tools again).
        # Without this, a model could freely re-write the ORIGINAL broken spec state
        # on a later attempt, because its hash was only recorded in the first call.
        _file_versions = file_versions if file_versions is not None else {}
        _blocked_files = blocked_files if blocked_files is not None else set()
        _WRITE_TOOLS = {"write_file", "edit_file"}
        _READ_TOOLS = {"read_file", "read_file_from_archive"}
        self._changed_files = set()
        _read_tracker = ReadCoverageTracker()

        # Record initial versions of all spec files so reverts to original are caught.
        # Only seed when the caller did not already provide version history for this
        # file (e.g. a shared accumulator passed across fix attempts), so earlier
        # versions seen on previous attempts are never forgotten.
        if workspace_dir:
            try:
                for _sf in Path(workspace_dir).glob("*.spec"):
                    try:
                        _init = manager.read_file_safe(_sf)
                        _init_hash = hashlib.md5(_init.encode()).hexdigest()
                        if _sf.name not in _file_versions:
                            _file_versions[_sf.name] = [_init_hash]
                    except Exception:
                        pass
            except Exception:
                pass
        for round_idx in range(max_rounds):
            # Only the round counter (+ task) goes on the spinner label: the
            # previous round's activity is already printed on its own line and
            # duplicating it here makes the spinner line too long.
            self._task = _format_round_task(_base_task, round_idx + 1, _max_display)
            payload = {
                "model": self.model,
                "messages": messages,
                "tools": tools,
                "stream": False,
            }
            self._apply_options_and_format(payload, tool_calling=True)
            if _force and self._openai_mode and self._tool_choice_supported:
                payload["tool_choice"] = "required"
            if self._chat_context is not None:
                payload["context"] = self._chat_context
            try:
                result = self._request_tool_round(payload)
                self._chat_context = result.get("context")
            except RuntimeError as e:
                if _is_repeat_limit_error(e):
                    print(f"[AI ERROR] {e}", flush=True)
                    print("[AI] Model kept repeating itself; ending this tool loop.", flush=True)
                    return all_results
                if "HTTP Error 405" in str(e):
                    print(f"[AI ERROR] Chat API not supported at {self.chat_api_url}; "
                          "tool calling cannot proceed without /api/chat.", flush=True)
                else:
                    print(f"[AI ERROR] {e}", flush=True)
                sys.exit(2)
            except Exception as e:
                print(f"[AI ERROR] {e}", flush=True)
                sys.exit(2)

            message = result.get('message', {})
            self.last_text_response = (message.get('content') or '').strip()
            tool_calls = message.get('tool_calls', [])
            if not tool_calls:
                # Some models (e.g., qwen via Ollama) put tool calls in content as JSON text
                text = self.last_text_response
                if text:
                    tool_calls = self._extract_tool_calls_from_content(text)
                    if tool_calls and self.debug:
                        print(f"[DEBUG] Extracted {len(tool_calls)} tool calls from content", flush=True)
                if not tool_calls:
                    # Thinking models (qwen3 via Ollama) can finalize the tool call inside
                    # the 'thinking' field and leave message.content empty (e.g. generation
                    # stopped right after <|endofthinking|>). Recover the call from there.
                    _thinking = (message.get('thinking') or '').strip()
                    if not text and _thinking:
                        text = _thinking
                        tool_calls = self._extract_tool_calls_from_content(text)
                        if tool_calls and self.debug:
                            print(f"[DEBUG] Extracted {len(tool_calls)} tool calls from thinking", flush=True)
                if tool_calls:
                    # Round-trip the extracted (as opposed to native) calls back
                    # onto the message, so the assistant-message append below
                    # (message['tool_calls']) and followed-up rounds can see them.
                    message['tool_calls'] = tool_calls
                if not tool_calls:
                    if text:
                        preview = text[:500].replace('\n', ' | ')
                        if self.debug:
                            print(f"[AI] No tool calls. Text response: {preview}", flush=True)
                    # A legitimate terminal reply (nothing-to-do /
                    # already-at-version / [ABORT:]) ends the loop as is; any
                    # other text reply is asked once more for a real tool call.
                    terminal = ("[abort:" in text.lower() or text.strip().lower()
                                in ("nothing-to-do", "already-at-version"))
                    # Instead of a free-text nudge, re-ask with the output
                    # constrained to a tool call (finish included, so "done"
                    # stays expressible).
                    if _force and not terminal and not _forced_failed and _forced_retries < _MAX_FORCED_RETRIES:
                        _forced_retries += 1
                        print("[AI] No tool call in reply — requesting a constrained tool call.", flush=True)
                        if text:
                            messages.append({"role": "assistant", "content": text})
                        messages.append({"role": "user", "content":
                            "Your previous reply contained no tool call. Reply now with exactly one "
                            "tool call as a JSON object {\"name\": ..., \"arguments\": {...}}. "
                            "Continue the task with one of the tools below; if the task is complete, "
                            "nothing had to change, or it cannot be done, call finish.\n"
                            + _tool_signatures(tools)})
                        _forced = self._forced_tool_call(messages, tools)
                        _forced_failed = _forced is None
                        if _forced:
                            tool_calls = _forced
                            message = {"role": "assistant", "content": "", "tool_calls": tool_calls}
                if not tool_calls:
                    # Plain nudge only when constrained retries are off or the
                    # server could not serve one.
                    if (text and tools and not _nudged and not terminal
                            and (not _force or _forced_failed)):
                        print("[AI] No tool calls in reply — nudging to use tools.", flush=True)
                        _nudged = True
                        messages.append({"role": "user", "content":
                            "Your previous answer contained no tool call. You MUST now respond "
                            "by calling one of the available tools (e.g. edit_file). Do not "
                            "explain — issue the tool call."})
                        continue
                    if all_results:
                        return all_results
                    if not terminal and self._model_thinking_capable:
                        for _k in ("thinking", "think"):
                            _opt = (self.options or {}).get(_k)
                            if _opt is False:
                                print("[AI] Hint: tool calls may fail while "
                                      f"--ai-option {_k}=false is set for this "
                                      f"thinking model; try {_k}=true.", flush=True)
                                break
                    return []

            round_calls = []
            for tc in tool_calls:
                tool_name = tc['function']['name']
                raw_args = tc['function']['arguments']
                if isinstance(raw_args, dict):
                    tool_input = raw_args
                else:
                    try:
                        tool_input = json.loads(raw_args) if raw_args else {}
                    except (json.JSONDecodeError, TypeError):
                        tool_input = {}
                if not isinstance(tool_input, dict):
                    tool_input = {}
                # Round-trip arguments as an object: calls extracted from text
                # carry a JSON string, which Ollama rejects in the next request
                # ("Value looks like object, but can't find closing '}' symbol").
                # The OpenAI conversion re-serializes dicts itself.
                tc['function']['arguments'] = tool_input
                round_calls.append((tool_name, tool_input))

            # finish() ends the loop after the round's other calls ran. It gets
            # no tool result, so keep it out of the round-tripped assistant turn.
            _finish_args = next((inp for name, inp in round_calls if name == FINISH_TOOL_NAME), None)
            if _finish_args is not None:
                round_calls = [c for c in round_calls if c[0] != FINISH_TOOL_NAME]
                message['tool_calls'] = [tc for tc in tool_calls if tc['function']['name'] != FINISH_TOOL_NAME]
                if not round_calls:
                    return self._finish_tool_loop(messages, _finish_args, all_results)

            # Interactive mode: let user select which tool calls to execute (only for modification ops)
            mod_count = sum(1 for name, _ in round_calls if name in MODIFICATION_TOOLS)
            if interactive and mod_count > 1:
                round_calls, _instruction = ask_tool_selection(round_calls)
                if _instruction:
                    print("[INTERACTIVE] Passing your instruction to the AI.")
                    messages.extend(instruction_messages(
                        message, [tc['function']['name'] for tc in message['tool_calls']], _instruction))
                    continue
                if not round_calls:
                    print("No tool calls selected.")
                    continue

            for name, tool_input in round_calls:
                args_preview = json.dumps(tool_input)[:300]
                if self.debug:
                    print(f"[AI] Tool call: {name}({args_preview})", flush=True)

            # Anti-oscillation: pre-filter write/edit calls to detect reverts, no-ops, and blocked files
            _filtered_calls = []
            _filtered_indices = []
            _skipped_results = []
            _skipped_indices = []
            _all_skipped = True

            _filtered_read_calls, _read_skipped = _read_tracker.filter_reads(round_calls, workspace_dir, manager)

            for _ci, (name, tool_input) in enumerate(round_calls):
                if name in _READ_TOOLS:
                    if _ci in _read_skipped:
                        _skipped_results.append(_read_skipped[_ci])
                        _skipped_indices.append(_ci)
                        continue
                    _filtered_calls.append((name, tool_input))
                    _filtered_indices.append(_ci)
                    _all_skipped = False
                    continue
                if name not in _WRITE_TOOLS:
                    _filtered_calls.append((name, tool_input))
                    _filtered_indices.append(_ci)
                    _all_skipped = False
                    continue
                _path = tool_input.get("path", "")
                _resolved = resolve_path(_path, workspace_dir) if workspace_dir else None
                if _path in _blocked_files:
                    _msg = f"SKIP: {_path} is blocked (reverted a previous change). No further edits accepted."
                    _skipped_results.append(_msg)
                    _skipped_indices.append(_ci)
                    print(f"[FIX] {_msg}", flush=True)
                    continue
                if name == "write_file":
                    _new_content = tool_input.get("content", "")
                    _new_hash = hashlib.md5(_new_content.encode()).hexdigest()
                    if _resolved and _resolved.exists():
                        try:
                            _current = manager.read_file_safe(_resolved)
                            if hashlib.md5(_current.encode()).hexdigest() == _new_hash:
                                _msg = f"OK: File unchanged: {_path}"
                                _skipped_results.append(_msg)
                                _skipped_indices.append(_ci)
                                print(f"[FIX] {_msg}", flush=True)
                                continue
                        except Exception:
                            pass
                    _versions = _file_versions.get(_path, [])
                    if _new_hash in _versions:
                        _blocked_files.add(_path)
                        _msg = f"SKIP: write_file to {_path} reverts to a previous version. File is now blocked."
                        _skipped_results.append(_msg)
                        _skipped_indices.append(_ci)
                        print(f"[FIX] {_msg}", flush=True)
                        continue
                    if _resolved and _resolved.name.endswith('.changes') and would_duplicate_changelog_entry(_new_content):
                        _blocked_files.add(_path)
                        _msg = f"SKIP: write_file to {_path} would create duplicate changelog entries for the same version. File is now blocked."
                        _skipped_results.append(_msg)
                        _skipped_indices.append(_ci)
                        print(f"[FIX] {_msg}", flush=True)
                        continue
                    if _resolved and _resolved.name.endswith('.spec'):
                        _has_name_tag = bool(re.search(r'(?m)^Name:\s*\S', _new_content))
                        if not _has_name_tag:
                            _msg = f"SKIP: write_file to {_path} would produce an invalid .spec file (missing Name: tag). write_file writes the ENTIRE file — rejected content will not be saved. Re-read {_path} and write the COMPLETE valid spec."
                            _skipped_results.append(_msg)
                            _skipped_indices.append(_ci)
                            print(f"[FIX] {_msg}", flush=True)
                            continue
                    _filtered_calls.append((name, tool_input))
                    _filtered_indices.append(_ci)
                    _all_skipped = False
                elif name == "edit_file":
                    if not _resolved or not _resolved.exists():
                        _filtered_calls.append((name, tool_input))
                        _filtered_indices.append(_ci)
                        _all_skipped = False
                        continue
                    _old_string = tool_input.get("old_string", "")
                    _new_string = tool_input.get("new_string", "")
                    if not _old_string:
                        _filtered_calls.append((name, tool_input))
                        _filtered_indices.append(_ci)
                        _all_skipped = False
                        continue
                    try:
                        _current = manager.read_file_safe(_resolved)
                    except Exception:
                        _filtered_calls.append((name, tool_input))
                        _filtered_indices.append(_ci)
                        _all_skipped = False
                        continue
                    _old_count = _current.count(_old_string)
                    if _old_count == 0:
                        _msg = f"SKIP: edit_file to {_path}: old_string not found in the current file."
                        _skipped_results.append(_msg)
                        _skipped_indices.append(_ci)
                        print(f"[FIX] {_msg}", flush=True)
                        continue
                    if _old_count > 1:
                        _msg = f"SKIP: edit_file to {_path}: old_string found {_old_count} times — provide more surrounding context so old_string matches exactly one location."
                        _skipped_results.append(_msg)
                        _skipped_indices.append(_ci)
                        print(f"[FIX] {_msg}", flush=True)
                        continue
                    _new_content = _current.replace(_old_string, _new_string, 1)
                    _new_hash = hashlib.md5(_new_content.encode()).hexdigest()
                    _versions = _file_versions.get(_path, [])
                    if _new_hash in _versions:
                        _blocked_files.add(_path)
                        _msg = f"SKIP: edit_file to {_path} reverts to a previous version. File is now blocked."
                        _skipped_results.append(_msg)
                        _skipped_indices.append(_ci)
                        print(f"[FIX] {_msg}", flush=True)
                        continue
                    if _resolved.name.endswith('.changes') and would_duplicate_changelog_entry(_new_content):
                        _blocked_files.add(_path)
                        _msg = f"SKIP: edit_file to {_path} would create duplicate changelog entries for the same version. File is now blocked."
                        _skipped_results.append(_msg)
                        _skipped_indices.append(_ci)
                        print(f"[FIX] {_msg}", flush=True)
                        continue
                    _filtered_calls.append((name, tool_input))
                    _filtered_indices.append(_ci)
                    _all_skipped = False

            if _all_skipped and _filtered_calls == [] and all_results:
                for _si, _ci in enumerate(_skipped_indices):
                    name, inp = round_calls[_ci]
                    _skip_msg = _skipped_results[_si]
                    all_results.append(f"{name}: {_skip_msg}")
                print(f"[AI] All tool calls skipped (reverts/no-ops). Stopping tool loop.", flush=True)
                if _finish_args is not None:
                    return self._finish_tool_loop(messages, _finish_args, all_results)
                return all_results

            round_results = execute_tool_calls(_filtered_calls, manager, workspace_dir or str(Path.cwd()), allow_tool_scripts, interactive=interactive, debug=self.debug, buildroot_runner=buildroot_runner)
            # Merge executed and skipped results in original round_calls order by index
            _merged_results = []
            for _ci, (name, inp) in enumerate(round_calls):
                if _ci in _filtered_indices:
                    _fi = _filtered_indices.index(_ci)
                    if _fi < len(round_results):
                        _merged_results.append((name, inp, round_results[_fi]))
                    else:
                        _path = inp.get("path", "?") if isinstance(inp, dict) else "?"
                        _merged_results.append((name, inp, f"Error: {name} for {_path} produced no result"))
                elif _ci in _skipped_indices:
                    _si = _skipped_indices.index(_ci)
                    _merged_results.append((name, inp, _skipped_results[_si]))
                else:
                    _path = inp.get("path", "?") if isinstance(inp, dict) else "?"
                    _merged_results.append((name, inp, f"Error: {name} for {_path} was not executed (skipped by anti-oscillation filter)"))
            for name, inp, r in _merged_results:
                display = format_tool_display(name, inp, r, self.debug)
                if display is None:
                    continue
                print(f"[FIX] {display}", flush=True)
            all_results.extend(f"{name}: {r}" for name, _, r in _merged_results if r)

            _last_activity = _summarize_round_calls(_merged_results)
            print(f"[AI] round {round_idx + 1}/{_max_display}: "
                  f"{_last_activity or 'no tool calls'}", flush=True)

            # Record file versions after successful write/edit
            for name, inp, r in _merged_results:
                if name in _WRITE_TOOLS and r.startswith("OK:"):
                    _path = inp.get("path", "")
                    if _path:
                        self._changed_files.add(_path)
                        _resolved = resolve_path(_path, workspace_dir) if workspace_dir else None
                        if _resolved and _resolved.exists():
                            try:
                                _content = manager.read_file_safe(_resolved)
                                _hash = hashlib.md5(_content.encode()).hexdigest()
                                if _path not in _file_versions:
                                    _file_versions[_path] = []
                                _file_versions[_path].append(_hash)
                            except Exception:
                                pass

            # Update read coverage from merged results
            _read_tracker.update_from_results(
                [(name, inp) for name, inp, _ in _merged_results],
                [r for _, _, r in _merged_results],
                workspace_dir, manager
            )

            # Round-trip the assistant turn. Ollama thinking models require
            # the<think>content to be included in the assistant message for
            # proper multi-turn context; without it the template breaks and
            # the server rejects the payload.  Pass it as the separate
            # 'thinking' field (not embedded in content) so the template
            # renders it correctly without confusing the model.
            _asst_msg = {"role": "assistant", "content": message.get('content', ''), "tool_calls": message['tool_calls']}
            _thinking = (message.get('thinking') or '').strip()
            if _thinking:
                _asst_msg['thinking'] = _thinking
            messages.append(_asst_msg)
            _injected_edit_help = False
            for name, inp, content in _merged_results:
                content = truncate_tool_result(name, content, self.debug)
                messages.append({"role": "tool", "content": content, "name": name})
                if not _injected_edit_help and name == "edit_file" and ("old_string not found" in str(content) or "old_string found" in str(content)):
                    _path = inp.get("path", "")
                    _resolved = resolve_path(_path, workspace_dir) if workspace_dir else None
                    if _resolved and _resolved.exists():
                        try:
                            _file_content = manager.read_file_safe(_resolved)
                            messages.append({"role": "user", "content": f"The edit_file call for {_path} failed. Here is the current content of {_path}:\n\n```\n{_file_content[:8000]}\n```\nAnalyze the content and retry the edit with the correct old_string."})
                            _injected_edit_help = True
                            print(f"[FIX] Injected file content to help edit_file retry for {_path}", flush=True)
                        except Exception:
                            pass

            # Prune old messages to keep context manageable — keep system
            # prompt (index 0) and the last 2 assistant rounds.
            messages[:] = prune_messages(messages, keep_rounds=2)
            if _finish_args is not None:
                return self._finish_tool_loop(messages, _finish_args, all_results)

        print(f"[AI] Reached max rounds ({max_rounds}).", flush=True)
        return all_results


def chat_completion(ai, messages, tools, debug=False, track_stats=False):
    """Send a non-streaming chat completion request with retry on transient errors
    and empty responses. Returns the parsed result dict.
    On HTTP/protocol errors or after 3 failed attempts, prints diagnostic info
    and calls sys.exit(2)."""
    if ai._openai_mode:
        payload = {
            "model": ai.model,
            "messages": ai._to_openai_messages(messages),
            "stream": False,
        }
        if tools:
            payload["tools"] = ai._to_openai_tools(tools)
        openai_params = ai._to_openai_options()
        payload.update(openai_params)
    else:
        payload = {"model": ai.model, "messages": messages, "tools": tools, "stream": False}
        _opts = (ai.options or {}).copy() if isinstance(ai.options, dict) else {}
        fmt = _opts.pop("format", None) if _opts else None
        if fmt == "text":
            pass
        elif not tools:
            payload["format"] = "json"
        # Always set num_ctx/num_predict to avoid Ollama's 4096 default
        if "num_ctx" not in _opts:
            _opts["num_ctx"] = ai.max_tokens
        if "num_predict" not in _opts:
            _opts["num_predict"] = ai.max_tokens
        # Ollama reads 'think' as a top-level field, not a model option.
        for _k in ("think", "thinking"):
            if _k in _opts:
                payload.setdefault("think", _opts.pop(_k))
        if _opts:
            payload["options"] = _opts
    if _wants_streaming(ai):
        payload = dict(payload, stream=True)
    _payload_str = None
    data_bytes = b''
    try:
        _payload_str = json.dumps(payload)
        data_bytes = _payload_str.encode('utf-8')
    except (TypeError, ValueError) as e:
        # Identify problematic messages
        for mi, msg in enumerate(messages):
            for field in ("content", "tool_call_id", "name"):
                val = msg.get(field)
                if val is not None and not isinstance(val, (str, type(None))):
                    print(f"[AI ERROR] Message {mi} field '{field}' is {type(val).__name__}, not str: {val!r}", flush=True)
        print(f"[AI ERROR] Failed to serialize payload: {e}", flush=True)
        # Use minimal fallback so HTTP error handling can still trigger
        data_bytes = b'{}'

    for attempt in range(3):
        try:
            _t0 = time.time()
            if debug and _payload_str:
                print(f"[DEBUG] AI request ({len(_payload_str)} bytes):\n{_payload_str}", flush=True)
            req = urllib.request.Request(
                ai.chat_api_url,
                data=data_bytes,
                headers={'Content-Type': 'application/json'},
            )
            with urllib.request.urlopen(req, timeout=ai.timeout) as resp:
                if _wants_streaming(ai):
                    # Stream the response and echo thinking/content live;
                    # the aggregated result is re-serialized so the handling
                    # below stays identical to a non-streaming response.
                    result = _StreamAggregator(ai._openai_mode).consume(resp, is_chat=True)
                    raw = json.dumps(result)
                else:
                    raw = resp.read().decode('utf-8')
            if debug:
                print(f"[DEBUG] AI response ({len(raw)} bytes):\n{raw}", flush=True)
            result = json.loads(raw)
            ai._write_ai_transcript(payload, raw)
            if track_stats:
                ai.ai_calls += 1
                ai.ai_time += time.time() - _t0
        except urllib.error.HTTPError as e:
            body = e.read().decode('utf-8', errors='replace')[:2000] if e.fp else ''
            print(f"[AI ERROR] HTTP {e.code}: {e.reason} - {body}")
            _payload_len = len(data_bytes) if data_bytes else 0
            print(f"[AI DEBUG] Payload size: {_payload_len} bytes. Messages: {len(messages)}.")
            if debug and _payload_str:
                # Show tool calls + results in last few messages
                for mi in range(max(0, len(messages)-4), len(messages)):
                    msg = messages[mi]
                    role = msg.get("role", "?")
                    if role == "assistant" and "tool_calls" in msg:
                        tcs = msg["tool_calls"]
                        print(f"[DEBUG] msg[{mi}] tool_calls={len(tcs)}: "
                              f"{[{t['function']['name']: t['function']['arguments'][:100]} for t in tcs]}", flush=True)
                    elif role == "tool":
                        tc_id = msg.get("tool_call_id", "?")
                        name = msg.get("name", "?")
                        content_len = len(msg.get("content", ""))
                        print(f"[DEBUG] msg[{mi}] tool_result id={tc_id} name={name} content_len={content_len}", flush=True)
            sys.exit(2)
        except OSError as e:
            if attempt < 2:
                print(f"[AI] Transient error (retry {attempt+2}/3): {e}", flush=True)
                time.sleep(2)
                continue
            print(f"[AI ERROR] {e}")
            sys.exit(2)
        except Exception as e:
            print(f"[AI ERROR] {e}")
            sys.exit(2)

        # Transform OpenAI response to AI format
        if ai._openai_mode:
            result = ai._ai_response_from_openai(result)

        message = result.get('message', {})
        if message.get('content', '').strip() or message.get('tool_calls'):
            return result

        # Collect model-level diagnostics for the error message
        _model_name = result.get('model', '?')
        _done_reason = result.get('done_reason', '?')
        _eval_count = result.get('eval_count', '?')

        if attempt < 2:
            print(f"[AI] Empty response (retry {attempt+2}/3, "
                  f"model={_model_name}, eval_count={_eval_count}, "
                  f"done_reason={_done_reason}, message keys: "
                  f"{list(message.keys())})...")
            if debug:
                print(f"[DEBUG] Response ({len(raw)} bytes): {raw[:1000]}", flush=True)
            time.sleep(2)
        else:
            hint = ""
            if message.get('content') == '' and not message.get('tool_calls'):
                hint = " (model returned empty content with no tool calls)"
                if isinstance(_eval_count, int) and _eval_count <= 1:
                    hint += (" -- the model produced no meaningful tokens. "
                             "This model may not support tool/function calling. "
                             "Try a model that supports tools (e.g. qwen2.5, llama3, mistral).")
            print(f"[AI ERROR] Empty response after 3 attempts."
                  f"{hint} Model: {_model_name}, eval_count: {_eval_count}, "
                  f"done_reason: {_done_reason}.")
            if debug:
                print(f"[DEBUG] Full response ({len(raw)} bytes):\n{raw}", flush=True)
            sys.exit(2)
