"""The Bedrock agent's pure side, no I/O beyond resolving paths: the tools it offers
the model and the checks on them, the stream-json lines `chat_core.StreamParser`
already reads, the turning of Converse stream events into those lines and the stored
message, and the history kept between turns.

The checks keep a well-behaved model on the kit's launcher and folders and refuse
obvious mistakes; they are not a sandbox. A script the model writes in its working
folder and runs with `camkit run` executes as the person, with their files and
credentials. Use the chat on your own parts and prompts.

Standard library only, valid on Python 3.11. `bedrock_agent.py` is the shell that
calls Bedrock, runs the tools and keeps the session files.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shlex
import sys
from collections.abc import Iterable, Mapping
from typing import Any

Line = dict[str, Any]
Message = dict[str, Any]

SUBCOMMANDS = ("context", "workspace", "run", "doctor", "api")
# `camkit run`'s own options that take a value (src/camkit/cli.py).
RUN_OPTIONS = ("--document", "--save-as")
SHOP_FILE = "shop.toml"
MAX_SLEEP_S = 60
USAGE_FIELDS = (
    "inputTokens",
    "outputTokens",
    "cacheReadInputTokens",
    "cacheWriteInputTokens",
)
SESSION_ID = re.compile(r"[0-9a-f-]{8,64}")  # fullmatch: `$` would let a newline in
SLEEP = re.compile(
    r"\s*import\s+time\s*;\s*time\s*\.\s*sleep\s*\(\s*(\d+(?:\.\d*)?|\.\d+)\s*\)\s*;?\s*"
)
# A token the shell would have read as an operator; with no shell it would only
# confuse the command.
OPERATOR = re.compile(r"[|&;<>()]+")
KIT_FILES = "{tool} does not reach the kit's, the add-in's or the chat's files."
# Put in history after a turn that was stopped, so a new message can follow it.
STOPPED = {"role": "assistant", "content": [{"text": "(The turn was stopped here.)"}]}


class Refused(Exception):
    """A tool call outside what this panel allows; the message tells the model what
    is allowed."""


def _tool(
    name: str, description: str, properties: dict[str, Any], required: list[str]
) -> dict[str, Any]:
    schema = {"type": "object", "properties": properties, "required": required}
    spec = {"name": name, "description": description, "inputSchema": {"json": schema}}
    return {"toolSpec": spec}


TOOLS = [
    _tool(
        "Bash",
        "Run one Toolpath CAM Kit command through its launcher, written exactly as in "
        "the instructions: `'<launcher>' context|workspace|run|doctor|api ...`, or "
        '`python3 -c "import time; time.sleep(N)"` (N at most 60). There is no '
        "shell: no cd, pipes, && or other programs.",
        {"command": {"type": "string"}},
        ["command"],
    ),
    _tool(
        "Read",
        "Read a text file under the kit's skills, its workspaces, its job template "
        "or the working folder. offset is the first line (1-based), limit the number of lines "
        "(2000 at most).",
        {
            "file_path": {"type": "string"},
            "offset": {"type": "integer"},
            "limit": {"type": "integer"},
        },
        ["file_path"],
    ),
    _tool(
        "Write",
        "Write a text file (1 MB at most) under the working folder, or a workspace's "
        "shop.toml, replacing it if it exists.",
        {"file_path": {"type": "string"}, "content": {"type": "string"}},
        ["file_path", "content"],
    ),
]
TOOL_CONFIG = {"tools": TOOLS}
_TYPES: dict[str, type] = {"string": str, "integer": int, "boolean": bool}


def check_input(name: str, args: object) -> dict[str, Any]:
    """`args` when it fits tool `name`'s schema; `Refused` for a tool this panel
    lacks, ValueError for input that does not fit."""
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
            raise ValueError(
                f"{name}'s {key!r} must be a {schema['properties'][key]['type']}."
            )
    return args


def _inside(real: str, root: str) -> bool:
    try:
        return os.path.commonpath([real, root]) == root
    except ValueError:  # different drives
        return False


def _resolve(path: str, workdir: str) -> str:
    return os.path.realpath(os.path.join(workdir, os.path.expanduser(path)))


def check_command(
    line: str, launcher: str, skills: str, workdir: str, python: str = sys.executable
) -> list[str]:
    """The argv to run for `line` when it is the kit's launcher with one of the
    allowed subcommands (or the short sleep, run with `python`); `Refused`
    otherwise. Nothing goes through a shell. A `run` script must be a `.py` file
    under `skills` or `workdir`; it is passed on resolved."""
    allowed = (
        f"Only the kit's launcher runs, as `'{launcher}' "
        f"{'|'.join(SUBCOMMANDS)} ...`, with no shell (no cd, pipes, && or "
        'redirection), and `python3 -c "import time; time.sleep(N)"` with N at most '
        f"{MAX_SLEEP_S}. Read files with the Read tool."
    )
    try:
        argv = shlex.split(line)
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        operators = [t for t in lexer if OPERATOR.fullmatch(t)]
    except ValueError:
        raise Refused(f"The command could not be read. {allowed}") from None
    if operators:
        raise Refused(allowed)
    if argv[:2] in (["python3", "-c"], ["python", "-c"]):
        match = SLEEP.fullmatch(argv[2]) if len(argv) == 3 else None
        if match and float(match.group(1)) <= MAX_SLEEP_S:
            return [python, "-c", argv[2]]
        raise Refused(allowed)
    if len(argv) < 2 or argv[0] != launcher or argv[1] not in SUBCOMMANDS:
        raise Refused(allowed)
    if argv[1] != "run":
        return argv
    return [*argv[:2], *_check_run(argv[2:], skills, workdir)]


def _check_run(args: list[str], skills: str, workdir: str) -> list[str]:
    """`camkit run`'s arguments, its script resolved, when the script is allowed."""
    i = 0
    while i < len(args) and args[i].startswith("-") and args[i] != "-":
        name = args[i].partition("=")[0]
        if name not in RUN_OPTIONS:
            raise Refused(
                f"`run` takes only {' and '.join(RUN_OPTIONS)} before its script; "
                f"{args[i]!r} is not one of them."
            )
        i += 1 if "=" in args[i] else 2
    if i >= len(args):
        raise Refused("`run` needs a script: a recipe from the skills or a .py file.")
    script = args[i]
    if script == "-":
        raise Refused(
            "`run -` (a script on stdin) is not allowed here. Write the script to the "
            f"working folder {workdir} with Write, then run that file."
        )
    real = _resolve(script, workdir)
    roots = [os.path.realpath(skills), os.path.realpath(workdir)]
    if not (
        real.endswith(".py")
        and os.path.isfile(real)
        and any(_inside(real, root) for root in roots)
    ):
        raise Refused(
            f"`run` takes a .py file that exists under the skills ({skills}) or the "
            f"working folder ({workdir}); {script} is not one."
        )
    return [*args[:i], real, *args[i + 1 :]]


def check_path(path: str, roots: Iterable[str], workdir: str) -> str:
    """`path`, relative to `workdir` when not absolute, resolved through any
    symlinks, when it lies inside one of `roots`; `Refused` otherwise."""
    real = _resolve(path, workdir)
    reals = [os.path.realpath(r) for r in roots]
    if any(_inside(real, root) for root in reals):
        return real
    raise Refused(
        f"{path} is outside the folders this tool may use: {', '.join(reals)}."
    )


def check_read(
    path: str,
    skills: str,
    workspaces: str,
    job_template: str,
    workdir: str,
    kit_root: str,
) -> str:
    """`path` resolved, when Read may open it: under the skills, the workspaces, the
    job template or the working folder, and nowhere else under `kit_root`, wherever
    the working folder is."""
    kit = [skills, workspaces, job_template]
    real = check_path(path, [*kit, workdir], workdir)
    if _inside(real, os.path.realpath(kit_root)) and not any(
        _inside(real, os.path.realpath(r)) for r in kit
    ):
        raise Refused(KIT_FILES.format(tool="Read"))
    return real


def check_write(
    path: str, workdir: str, workspaces: str, kit_root: str, forbidden: Iterable[str]
) -> str:
    """`path` resolved, when Write may replace it: under the working folder, or a
    `shop.toml` directly in a workspace's folder (`<workspaces>/<host>/<id>/`); never
    anything else under `kit_root` or one of `forbidden` (the add-in and the
    sessions), wherever the working folder is."""
    real = _resolve(path, workdir)
    root = os.path.realpath(workspaces)
    if _inside(real, root):
        parts = os.path.relpath(real, root).split(os.sep)
        if (
            len(parts) == 3
            and parts[2] == SHOP_FILE
            and os.path.isdir(os.path.dirname(real))
        ):
            return real
    elif any(_inside(real, os.path.realpath(f)) for f in [kit_root, *forbidden]):
        raise Refused(KIT_FILES.format(tool="Write"))
    elif _inside(real, os.path.realpath(workdir)):
        return real
    raise Refused(
        f"Write takes a file under the working folder {workdir}, or shop.toml in a "
        f"workspace's folder under {workspaces}; {path} is neither."
    )


def session_id_ok(session_id: str) -> bool:
    return bool(SESSION_ID.fullmatch(session_id))


def clip(text: str, limit: int) -> str:
    """`text` cut to about `limit` characters, keeping its head and its tail, where
    errors usually are."""
    if len(text) <= limit:
        return text
    half = limit // 2
    return (
        f"{text[:half]}\n… {len(text) - 2 * half} characters omitted …\n{text[-half:]}"
    )


def add_usage(totals: Mapping[str, int], usage: Mapping[str, Any]) -> dict[str, int]:
    """`totals` plus one step's Converse `usage`."""
    return {
        k: totals.get(k, 0) + (v if isinstance(v := usage.get(k), int) else 0)
        for k in USAGE_FIELDS
    }


# --- the stream-json lines the add-in reads -------------------------------------------


def init_line(session_id: str, model: str) -> Line:
    return {
        "type": "system",
        "subtype": "init",
        "session_id": session_id,
        "model": model,
    }


def _block(event: dict[str, Any]) -> Line:
    return {"type": "stream_event", "event": event}


def text_line(index: int, text: str) -> Line:
    delta = {"type": "text_delta", "text": text}
    return _block({"type": "content_block_delta", "index": index, "delta": delta})


def tool_start_line(index: int, tool_id: str, name: str) -> Line:
    block = {"type": "tool_use", "id": tool_id, "name": name}
    return _block(
        {"type": "content_block_start", "index": index, "content_block": block}
    )


def tool_input_line(index: int, partial: str) -> Line:
    delta = {"type": "input_json_delta", "partial_json": partial}
    return _block({"type": "content_block_delta", "index": index, "delta": delta})


def stop_line(index: int) -> Line:
    return _block({"type": "content_block_stop", "index": index})


def tool_result_line(tool_id: str) -> Line:
    content = [{"type": "tool_result", "tool_use_id": tool_id}]
    return {"type": "user", "message": {"content": content}}


def result_line(
    subtype: str,
    text: str,
    session_id: str | None,
    duration_ms: int,
    steps: int,
    usage: Mapping[str, int],
    denied: Iterable[str],
) -> Line:
    return {
        "type": "result",
        "subtype": subtype,
        "is_error": subtype == "error",
        "result": text,
        "session_id": session_id,
        "duration_ms": duration_ms,
        "num_turns": steps,
        "total_cost_usd": None,
        "usage": dict(usage),
        "permission_denials": [{"tool_name": name} for name in denied],
    }


# --- one model step -------------------------------------------------------------------


class Step:
    """Turns one `converse_stream`'s events into stream-json lines as they come, and
    keeps what the step said: its text, its tool calls, why it stopped and what it
    used."""

    def __init__(self) -> None:
        # by contentBlockIndex: {text} or {id, name, json}
        self.blocks: dict[int, dict[str, Any]] = {}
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
            block = {"id": use.get("toolUseId", ""), "name": use.get("name", "")}
            self.blocks[index] = {**block, "json": ""}
            return [tool_start_line(index, block["id"], block["name"])]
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
        """{id, name, input, valid}: input is {} and valid False where its JSON did
        not parse to an object."""
        calls = []
        for _, block in sorted(self.blocks.items()):
            if "json" in block:
                try:
                    args = json.loads(block["json"] or "{}")
                except ValueError:
                    args = None
                valid = isinstance(args, dict)
                calls.append(
                    {
                        "id": block["id"],
                        "name": block["name"],
                        "input": args if valid else {},
                        "valid": valid,
                    }
                )
        return calls

    def message(self) -> Message:
        """The assistant message to keep, in Converse's shape; empty text blocks are
        left out."""
        calls = iter(self.tool_calls())
        content: list[dict[str, Any]] = []
        for _, block in sorted(self.blocks.items()):
            if "json" in block:
                call = next(calls)
                use = {
                    "toolUseId": call["id"],
                    "name": call["name"],
                    "input": call["input"],
                }
                content.append({"toolUse": use})
            elif block["text"]:
                content.append({"text": block["text"]})
        return {"role": "assistant", "content": content}


# --- history --------------------------------------------------------------------------


def _ids(message: Mapping[str, Any], key: str) -> set[str]:
    return {b[key]["toolUseId"] for b in message.get("content", []) if key in b}


def repair(messages: list[Message]) -> list[Message]:
    """History Converse accepts, ending where a new user message may follow: cut at
    the first assistant message whose tool calls the next message does not answer
    exactly, and close a history that ends on the user's side (a stopped or failed
    turn) with a short assistant note."""
    kept: list[Message] = []
    for i, message in enumerate(messages):
        if not kept and message.get("role") != "user":
            continue  # Converse starts with the user
        if kept and message.get("role") == kept[-1].get("role"):
            break
        uses = _ids(message, "toolUse") if message.get("role") == "assistant" else set()
        following = messages[i + 1] if i + 1 < len(messages) else {}
        if uses and (
            following.get("role") != "user" or _ids(following, "toolResult") != uses
        ):
            break
        kept.append(message)
    if kept and kept[-1].get("role") == "user":
        kept.append(copy.deepcopy(STOPPED))
    return kept


def with_cache_points(
    model: str, system: list[dict[str, Any]], messages: list[Message]
) -> tuple[list[dict[str, Any]], list[Message]]:
    """For Anthropic models, `system` and `messages` with a cache point after each,
    so the repeated prefix is billed as cached; unchanged for others, whose providers
    cache on their own. Copies, never what is stored."""
    if "anthropic." not in model or not messages:
        return system, messages
    point = {"cachePoint": {"type": "default"}}
    last = {**messages[-1], "content": [*messages[-1]["content"], point]}
    return [*system, point], [*messages[:-1], last]
