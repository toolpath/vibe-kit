"""The Bedrock agent's pure side, no I/O: the tools it offers the model and the checks that keep
them to the kit, the stream-json lines `chat_core.StreamParser` already reads, the turning of
Converse stream events into those lines and the stored message, and the history kept between turns.

`bedrock_agent.py` is the shell that calls Bedrock, runs the tools and keeps the session files.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shlex
from collections.abc import Callable, Iterable, Mapping
from typing import Any

Line = dict[str, Any]
Message = dict[str, Any]

# Autodesk's Fusion tools, as the kit's `fusion` server offers them on every server, and their names
# in an agent's session.
FUSION_TOOLS = ("fusion_mcp_execute", "fusion_mcp_read", "fusion_mcp_update")


def mcp_tool(name: str) -> str:
    return f"mcp__fusion__{name}"


FUSION_TOOL = mcp_tool(FUSION_TOOLS[0])
MAX_SLEEP_S = 60
# The kit's own commands, each with what it is for: a script by its path from the kit root and its
# arguments, else what follows `python3`. The only commands the Bedrock agent runs.
KIT_COMMANDS = (
    ("engine/toolpath.py <command> ...",
     "planning a part (the toolpath-plan skill); its results go under ./out: add `--out out` to each command that makes them"),
    ("fusion_run.py <command> ...", "working in Fusion from outside it (the toolpath-fusion skill)"),
    ("verify_report.py <run dir>", "the gouge and uncut check of a run (the toolpath-verify skill)"),
    ('-c "import time; time.sleep(N)"', f"a pause of N seconds, N at most {MAX_SLEEP_S}"),
)
KIT_SCRIPTS = tuple(usage.split()[0] for usage, _ in KIT_COMMANDS if usage.split()[0].endswith(".py"))
SLEEP_FLAG, SLEEP_CODE = shlex.split(next(usage for usage, _ in KIT_COMMANDS if "sleep(N)" in usage))
MAX_PROGRESS = 200  # characters of a progress line
USAGE_FIELDS = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheWriteInputTokens")
SESSION_ID = re.compile(r"[0-9a-f-]{8,64}")  # fullmatch: `$` would let a trailing newline in


def _code_pattern(code: str) -> str:
    """`code` as a regex: any spacing between its tokens (some between two words), N a number."""
    tokens = re.findall(r"\w+|\S", code)
    out = [r"(\d+(?:\.\d*)?|\.\d+)" if t == "N" else re.escape(t) for t in tokens]
    return "".join(p + (r"\s+" if a[-1:].isalnum() and b[:1].isalnum() else r"\s*")
                   for p, a, b in zip(out, tokens, tokens[1:] + [""]))


SLEEP = re.compile(r"\s*" + _code_pattern(SLEEP_CODE) + r";?\s*")  # the sleep command's code, as the table writes it
# A token the shell would have read as an operator; with no shell it would only confuse the command.
OPERATOR = re.compile(r"[|&;<>()]+")
# Put in history after a turn that was stopped, so a new message from the person can follow it.
STOPPED = {"role": "assistant", "content": [{"text": "(The turn was stopped here.)"}]}


class Refused(Exception):
    """A tool call outside what this panel allows; the message tells the model what is allowed."""


def _tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    schema = {"type": "object", "properties": properties, "required": required}
    return {"toolSpec": {"name": name, "description": description, "inputSchema": {"json": schema}}}


def command_lines(kit_root: str) -> list[str]:
    """Each of `KIT_COMMANDS` as it is written, with the kit's scripts under `kit_root`, and what it is for."""
    return [f"python3 {kit_root}/{usage}   {purpose}" if usage.split()[0] in KIT_SCRIPTS
            else f"python3 {usage}   {purpose}" for usage, purpose in KIT_COMMANDS]


def allowed(kit_root: str) -> str:
    """What the Bash tool runs, in words, for its description and its refusals."""
    return ("Only the kit's own commands run, one at a time and with no shell (no cd, pipes, && or redirection):\n"
            + "".join(f"  {line}\n" for line in command_lines(kit_root))
            + "A kit script may be given by its absolute path or relative to the kit root. "
              "Read files with the Read tool.")


TOOLS = [
    _tool("Bash", f"Run one of the vibe kit's commands. {allowed('<kit>')}", {"command": {"type": "string"}},
          ["command"]),
    _tool("Read", "Read a text file under the working folder or the kit. offset is the first line (1-based), "
          "limit the number of lines (2000 at most).",
          {"file_path": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}},
          ["file_path"]),
    _tool("Write", "Write a text file (1 MB at most) under the working folder, replacing it if it exists.",
          {"file_path": {"type": "string"}, "content": {"type": "string"}}, ["file_path", "content"]),
    _tool(FUSION_TOOL, "Run a Python script inside Fusion. The script must define "
          "`run(_context)`; set readOnly when it changes nothing. One call at a time, never waiting inside it.",
          {"script": {"type": "string"}, "readOnly": {"type": "boolean"}}, ["script"]),
]
TOOL_CONFIG = {"tools": TOOLS}
_TYPES = {"string": str, "integer": int, "boolean": bool}


def check_input(name: str, args: object) -> dict[str, Any]:
    """`args` when it fits tool `name`'s schema; `Refused` for a tool this panel lacks, ValueError
    for input that does not fit."""
    spec = next((t["toolSpec"] for t in TOOLS if t["toolSpec"]["name"] == name), None)
    if spec is None:
        names = ", ".join(t["toolSpec"]["name"] for t in TOOLS)
        raise Refused(f"There is no tool {name!r} here. The tools are: {names}.")
    schema = spec["inputSchema"]["json"]
    if not isinstance(args, dict):
        raise ValueError(f"{name} takes a JSON object.")
    for key in schema["required"]:
        if key not in args:
            raise ValueError(f"{name} needs {key!r}.")
    for key, value in args.items():
        kind = _TYPES.get(schema["properties"].get(key, {}).get("type", ""))
        if kind is None:
            raise ValueError(f"{name} takes no {key!r}.")
        if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
            raise ValueError(f"{name}'s {key!r} must be a {schema['properties'][key]['type']}.")
    return args


def check_command(command: str, kit_root: str, python: str) -> list[str]:
    """The argv to run for `command`, with `python` for its python3, when it is one of `KIT_COMMANDS`;
    `Refused` otherwise. A kit script given relative to the kit root is run by its absolute path. Nothing goes through a shell, so nothing but these forms can run."""
    try:
        argv = shlex.split(command)
        operators = [t for t in shlex.shlex(command, posix=True, punctuation_chars=True) if OPERATOR.fullmatch(t)]
    except ValueError:
        raise Refused(f"The command could not be read. {allowed(kit_root)}") from None
    if len(argv) < 2 or argv[0] not in ("python3", "python") or operators:
        raise Refused(allowed(kit_root))
    first = argv[1]
    if first == SLEEP_FLAG:
        match = SLEEP.fullmatch(argv[2]) if len(argv) == 3 else None
        ok = bool(match) and float(match.group(1)) <= MAX_SLEEP_S
    else:
        first = os.path.join(kit_root, first)  # an absolute path stays as it is
        scripts = (os.path.join(kit_root, script) for script in KIT_SCRIPTS)
        ok = os.path.realpath(first) in map(os.path.realpath, scripts)
    if not ok:
        raise Refused(allowed(kit_root))
    return [python, first, *argv[2:]]


def check_path(path: str, roots: Iterable[str], workdir: str) -> str:
    """`path`, relative to `workdir` when not absolute, resolved through any symlinks, when it lies
    inside one of `roots`; `Refused` otherwise."""
    real = os.path.realpath(os.path.join(workdir, os.path.expanduser(path)))
    roots = [os.path.realpath(r) for r in roots]
    for root in roots:
        try:
            if os.path.commonpath([real, root]) == root:
                return real
        except ValueError:  # different drives
            continue
    raise Refused(f"{path} is outside the folders this tool may use: {', '.join(roots)}.")


def session_id_ok(session_id: str) -> bool:
    return bool(SESSION_ID.fullmatch(session_id))


def clip(text: str, limit: int) -> str:
    """`text` cut to about `limit` characters, keeping its head and its tail, where errors usually are."""
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n… {len(text) - 2 * half} characters omitted …\n{text[-half:]}"


def add_usage(totals: Mapping[str, int], usage: Mapping[str, Any]) -> dict[str, int]:
    """`totals` plus one step's Converse `usage`."""
    return {k: totals.get(k, 0) + (usage.get(k) if isinstance(usage.get(k), int) else 0) for k in USAGE_FIELDS}


# --- the stream-json lines the add-in reads ----------------------------------------------------


def init_line(session_id: str, model: str, fusion_connected: bool) -> Line:
    return {"type": "system", "subtype": "init", "session_id": session_id, "model": model,
            "mcp_servers": [{"name": "fusion", "status": "connected" if fusion_connected else "failed"}]}


def _block(event: dict[str, Any]) -> Line:
    return {"type": "stream_event", "event": event}


def text_line(index: int, text: str) -> Line:
    return _block({"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": text}})


def tool_start_line(index: int, tool_id: str, name: str) -> Line:
    return _block({"type": "content_block_start", "index": index,
                   "content_block": {"type": "tool_use", "id": tool_id, "name": name}})


def tool_input_line(index: int, partial: str) -> Line:
    return _block({"type": "content_block_delta", "index": index,
                   "delta": {"type": "input_json_delta", "partial_json": partial}})


def stop_line(index: int) -> Line:
    return _block({"type": "content_block_stop", "index": index})


def tool_result_line(tool_id: str) -> Line:
    return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": tool_id}]}}


def progress_line(tool_id: str, text: str) -> Line:
    """Not Claude Code's: the latest line a running kit command printed (`chat_core.StreamParser`)."""
    return {"type": "toolpath_progress", "tool_use_id": tool_id, "text": text[:MAX_PROGRESS]}


class Throttle:
    """The lines a command prints, as the ones worth showing: non-empty, at most one every
    `interval` seconds (by `clock`); the others are dropped."""

    def __init__(self, interval: float, clock: Callable[[], float]) -> None:
        self.interval, self.clock = interval, clock
        self.last: float | None = None

    def __call__(self, line: str) -> str | None:
        line, now = line.strip(), self.clock()
        if not line or (self.last is not None and now - self.last < self.interval):
            return None
        self.last = now
        return line


def result_line(subtype: str, text: str, session_id: str | None, duration_ms: int, steps: int,
                usage: Mapping[str, int], denied: Iterable[str]) -> Line:
    return {"type": "result", "subtype": subtype, "is_error": subtype == "error", "result": text,
            "session_id": session_id, "duration_ms": duration_ms, "num_turns": steps, "total_cost_usd": None,
            "usage": dict(usage), "permission_denials": [{"tool_name": name} for name in denied]}


# --- one model step ----------------------------------------------------------------------------


class Step:
    """Turns one `converse_stream`'s events into stream-json lines as they come, and keeps what the
    step said: its text, its tool calls, why it stopped and what it used."""

    def __init__(self) -> None:
        self.blocks: dict[int, dict[str, Any]] = {}  # by contentBlockIndex: {text} or {id, name, json}
        self.stop_reason: str | None = None
        self.usage: dict[str, Any] = {}
        self.latency_ms: int | None = None

    def feed(self, event: Mapping[str, Any]) -> list[Line]:
        if "contentBlockStart" in event:
            body = event["contentBlockStart"]
            use = body.get("start", {}).get("toolUse")
            if not use:
                return []
            index = body.get("contentBlockIndex", 0)
            self.blocks[index] = {"id": use.get("toolUseId", ""), "name": use.get("name", ""), "json": ""}
            return [tool_start_line(index, self.blocks[index]["id"], self.blocks[index]["name"])]
        if "contentBlockDelta" in event:
            body = event["contentBlockDelta"]
            index, delta = body.get("contentBlockIndex", 0), body.get("delta", {})
            if isinstance(delta.get("text"), str):
                self.blocks.setdefault(index, {"text": ""})["text"] += delta["text"]
                return [text_line(index, delta["text"])] if delta["text"] else []
            partial = delta.get("toolUse", {}).get("input")
            if isinstance(partial, str) and "json" in self.blocks.get(index, {}):
                self.blocks[index]["json"] += partial
                return [tool_input_line(index, partial)] if partial else []
            return []  # reasoning and other kinds are not shown
        if "contentBlockStop" in event:
            return [stop_line(event["contentBlockStop"].get("contentBlockIndex", 0))]
        if "messageStop" in event:
            self.stop_reason = event["messageStop"].get("stopReason")
        elif "metadata" in event:
            self.usage = event["metadata"].get("usage", {})
            self.latency_ms = event["metadata"].get("metrics", {}).get("latencyMs")
        return []

    def text(self) -> str:
        return "".join(b.get("text", "") for _, b in sorted(self.blocks.items()))

    def tool_calls(self) -> list[dict[str, Any]]:
        """{id, name, input, valid}: input is {} and valid False where its JSON did not parse to an object."""
        calls = []
        for _, block in sorted(self.blocks.items()):
            if "json" in block:
                try:
                    args = json.loads(block["json"] or "{}")
                except ValueError:
                    args = None
                valid = isinstance(args, dict)
                calls.append({"id": block["id"], "name": block["name"], "input": args if valid else {}, "valid": valid})
        return calls

    def message(self) -> Message:
        """The assistant message to keep, in Converse's shape; empty text blocks are left out."""
        calls = iter(self.tool_calls())
        content = []
        for _, block in sorted(self.blocks.items()):
            if "json" in block:
                call = next(calls)
                content.append({"toolUse": {"toolUseId": call["id"], "name": call["name"], "input": call["input"]}})
            elif block["text"]:
                content.append({"text": block["text"]})
        return {"role": "assistant", "content": content}


# --- history -----------------------------------------------------------------------------------


def _ids(message: Mapping[str, Any], key: str) -> set[str]:
    return {b[key]["toolUseId"] for b in message.get("content", []) if key in b}


def repair(messages: list[Message]) -> list[Message]:
    """History Converse accepts, ending where a new user message may follow: cut at the first
    assistant message whose tool calls the next message does not answer exactly, and close a
    history that ends on the user's side (a stopped or failed turn) with a short assistant note."""
    kept = []
    for i, message in enumerate(messages):
        if not kept and message.get("role") != "user":
            continue  # Converse starts with the user
        if kept and message.get("role") == kept[-1].get("role"):
            break
        uses = _ids(message, "toolUse") if message.get("role") == "assistant" else set()
        following = messages[i + 1] if i + 1 < len(messages) else {}
        if uses and (following.get("role") != "user" or _ids(following, "toolResult") != uses):
            break
        kept.append(message)
    if kept and kept[-1].get("role") == "user":
        kept.append(copy.deepcopy(STOPPED))
    return kept


def with_cache_points(model: str, system: list[dict[str, Any]], messages: list[Message]
                      ) -> tuple[list[dict[str, Any]], list[Message]]:
    """For Anthropic models, `system` and `messages` with a cache point after each, so the repeated
    prefix is billed as cached; unchanged for others, whose providers cache on their own. Copies,
    never what is stored."""
    if "anthropic." not in model or not messages:
        return system, messages
    point = {"cachePoint": {"type": "default"}}
    last = {**messages[-1], "content": [*messages[-1]["content"], point]}
    return [*system, point], [*messages[:-1], last]
