"""One chat turn on a model served by Amazon Bedrock, started by the add-in in place of `claude -p`:
the message on stdin, `--resume <session>` to go on, and on stdout the same stream-json lines
Claude Code prints, so the palette and `chat_core.StreamParser` stay as they are.

The shell around `agent_core`: it calls Bedrock, runs the four tools, reaches Fusion through the
kit's `fusion_transport` and keeps the session files. Nothing but stream-json goes to stdout;
diagnostics go to stderr.
"""

from __future__ import annotations

import argparse
import datetime
import itertools
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
import uuid
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import agent_core  # noqa: E402
import chat_core  # noqa: E402

MAX_STEPS = 40
# A model call Bedrock failed on its own side is sent again this many times, a little later each time.
RETRIES = 3
TRANSIENT = re.compile(r"internalserver|modelstreamerror|throttling|serviceunavailable|modeltimeout", re.I)
MAX_TOKENS = 8000
BASH_TIMEOUT_S = 900
MAX_OUTPUT = 30_000
# A running command's latest line goes to the palette at most this often.
PROGRESS_S = 1.0
# How long the rest of a command's output is waited for once it has ended.
READER_JOIN_S = 5.0
MAX_READ = 100_000
MAX_LINES = 2000
MAX_WRITE = 1_000_000
# A failure that `aws sso login` fixes.
LOGIN = re.compile(r"(?=.*\b(sso|token))(?=.*(expir|missing|invalid|refresh|not found))|unable to locate credentials",
                   re.I | re.S)


class Failure(Exception):
    """A turn that cannot go on, with a message fit for the palette as it is."""


def emit(line: agent_core.Line) -> None:
    # One write, so a progress line from a command's reader thread never splits another line.
    sys.stdout.write(json.dumps(line) + "\n")
    sys.stdout.flush()


class Fusion:
    """Fusion through the kit's `fusion_transport`, whichever server it has, with every failure
    worded for the model there."""

    def __init__(self, kit_root: str) -> None:
        self.transport = chat_core.transport(kit_root)
        self.fusion = self.transport.Fusion()

    def start(self) -> bool:
        """Whether Fusion answers now; a later call tries again where it did not."""
        try:
            self.fusion.connect()
        except self.transport.NotConnected as e:
            print(f"No Fusion connection: {e}", file=sys.stderr)
            return False
        return True

    def execute(self, script: str, read_only: bool | None) -> tuple[str, bool]:
        try:
            autodesk = self.fusion.connect().name == "autodesk"
        except self.transport.NotConnected:
            autodesk = False
        if not autodesk:
            outcome = self.fusion.run(script, bool(read_only))
            return outcome.text, outcome.ok
        # Fusion's built-in server: its own tool, script and reply as they are, as Claude Code sees them.
        script_object: dict[str, Any] = {"script": script}
        if read_only is not None:
            script_object["readOnly"] = read_only
        reply = self.fusion.forward("tools/call", {"name": "fusion_mcp_execute",
                                                   "arguments": {"featureType": "script", "object": script_object}})
        if "error" in reply:
            return f"Fusion's MCP server answered with an error: {json.dumps(reply['error'])}", False
        return self.transport.reply_text(reply), not (reply.get("result") or {}).get("isError")


class Agent:
    """One turn: the history of the session, the model steps and the tools they call."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.kit_root = args.kit_root
        self.workdir = os.path.abspath(os.path.expanduser(args.workdir))
        self.sessions = os.path.expanduser(args.sessions_dir)
        self.session_id: str | None = None
        self.messages: list[agent_core.Message] = []
        self.loaded = False
        self.started = time.monotonic()
        self.steps = 0
        self.retries = 0
        self.usage: dict[str, int] = {}
        self.denied: list[str] = []
        self.process: subprocess.Popen[str] | None = None
        self.call_id = ""  # the tool call running now
        self.fusion: Fusion | None = None
        self.tools = {"Bash": self.bash, "Read": self.read, "Write": self.write, agent_core.FUSION_TOOL: self.execute}

    def path(self, suffix: str) -> str:
        return os.path.join(self.sessions, f"{self.session_id}{suffix}")

    # --- the turn

    def run(self, message: str) -> None:
        if not message.strip():
            raise Failure("No message was given.")
        os.makedirs(self.sessions, 0o700, exist_ok=True)
        os.chmod(self.sessions, 0o700)
        self.load()
        self.fusion = Fusion(self.kit_root)
        emit(agent_core.init_line(self.session_id or "", self.args.model, self.fusion.start()))
        self.messages.append({"role": "user", "content": [{"text": message}]})
        self.save(self.messages)
        client = self.client()
        system = [{"text": chat_core.agent_instructions(self.kit_root, self.workdir)}]
        while self.steps < MAX_STEPS:
            step, called = self.step(client, system)
            if called:
                continue
            if step.stop_reason in ("end_turn", "stop_sequence"):
                self.finish("success", step.text())
            else:
                self.finish("error", f"The model stopped early ({step.stop_reason or 'no reason given'}).")
            return
        self.finish("error", f"The turn stopped after {MAX_STEPS} model steps without finishing. Ask again to go on.")

    def load(self) -> None:
        resume = self.args.resume
        if resume is None:
            self.session_id = str(uuid.uuid4())
        else:
            if not agent_core.session_id_ok(resume):
                raise Failure("That conversation id is not valid. Start a new conversation.")
            self.session_id = resume
            try:
                with open(self.path(".json"), encoding="utf-8") as f:
                    self.messages = agent_core.repair(json.load(f)["messages"])
            except (OSError, ValueError, KeyError, TypeError) as e:
                raise Failure(f"The saved conversation could not be read ({e}). Start a new conversation.") from None
        self.loaded = True

    def client(self) -> Any:
        import boto3
        from botocore.config import Config

        session = boto3.Session(profile_name=self.args.profile, region_name=self.args.region)
        # A model that thinks before its first token can be quiet longer than botocore's default minute.
        return session.client("bedrock-runtime", config=Config(read_timeout=600, connect_timeout=10))

    def reply(self, client: Any, system: list[dict[str, Any]], messages: list[agent_core.Message]) -> agent_core.Step:
        """One model reply, printed as it streams. Where Bedrock fails on its own side (it says to
        try again, and the same request then works) the request is sent again; what the failed
        attempt had printed stays, set off by a blank line, with its tool cards closed."""
        for attempt in range(RETRIES + 1):
            step, printed = agent_core.Step(), False
            try:
                response = client.converse_stream(modelId=self.args.model, system=system, messages=messages,
                                                  toolConfig=agent_core.TOOL_CONFIG,
                                                  inferenceConfig={"maxTokens": MAX_TOKENS})
                for event in response["stream"]:
                    for line in step.feed(event):
                        emit(line)
                        printed = True
                return step
            except Exception as e:
                if attempt == RETRIES or not TRANSIENT.search(f"{type(e).__name__} {e}"):
                    raise
                print(f"retrying after {type(e).__name__}: {e}", file=sys.stderr)
                self.retries += 1
                for call in step.tool_calls():
                    emit(agent_core.tool_result_line(call["id"]))
                if printed:
                    emit(agent_core.text_line(0, "\n\n"))
                time.sleep(2 ** attempt)
        raise AssertionError("unreachable")

    def step(self, client: Any, system: list[dict[str, Any]]) -> tuple[agent_core.Step, bool]:
        """One model call and the tools it asks for; whether it asked for any."""
        self.steps += 1
        system, messages = agent_core.with_cache_points(self.args.model, system, self.messages)
        step = self.reply(client, system, messages)
        message = step.message()
        if message["content"]:
            self.messages.append(message)
        self.usage = agent_core.add_usage(self.usage, step.usage)
        calls = step.tool_calls() if step.stop_reason == "tool_use" else []
        if not calls:  # a call cut short (max_tokens) was shown starting: close its card
            for call in step.tool_calls():
                emit(agent_core.tool_result_line(call["id"]))
        results, log = [], []
        for call in calls:
            began = time.monotonic()
            text, ok, refused = self.call(call)
            results.append({"toolResult": {"toolUseId": call["id"], "content": [{"text": text or "(no output)"}],
                                           "status": "success" if ok else "error"}})
            emit(agent_core.tool_result_line(call["id"]))
            log.append({"name": call["name"], "refused": refused, "error": not ok,
                        "seconds": round(time.monotonic() - began, 1)})
        if results:
            self.messages.append({"role": "user", "content": results})
        self.save(self.messages)
        self.log(step, log)
        return step, bool(results)

    def finish(self, subtype: str, text: str) -> None:
        emit(agent_core.result_line(subtype, text, self.session_id, int((time.monotonic() - self.started) * 1000),
                                    self.steps, self.usage, self.denied))

    def interrupted(self) -> None:
        """Stop pressed: the running command goes, and the history is kept without the cut-off step."""
        if self.process and self.process.poll() is None:
            self.process.kill()
        if self.loaded:
            self.save(agent_core.repair(self.messages))
        self.finish("interrupted", "Stopped.")

    def failed(self, error: Exception) -> None:
        text = str(error) if isinstance(error, Failure) else f"The turn failed: {type(error).__name__}: {error}"
        if not isinstance(error, Failure) and LOGIN.search(f"{type(error).__name__} {error}"):
            profile = f" --profile {self.args.profile}" if self.args.profile else ""
            text = text.rstrip(". ") + f". Run `aws sso login{profile}`."
        self.finish("error", text)

    # --- session files, owner only

    def save(self, messages: list[agent_core.Message]) -> None:
        chat_core.write_private(self.path(".json"), json.dumps({"model": self.args.model, "messages": messages}))

    def log(self, step: agent_core.Step, tools: list[dict[str, Any]]) -> None:
        entry = {
            "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "model": self.args.model, "step": self.steps, "stopReason": step.stop_reason,
            **{k: step.usage.get(k, 0) for k in agent_core.USAGE_FIELDS},
            "latencyMs": step.latency_ms, "tools": tools, "retries": self.retries,
        }
        fd = os.open(self.path(".log.jsonl"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with open(fd, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")

    # --- tools: (text for the model, ok, refused)

    def call(self, call: dict[str, Any]) -> tuple[str, bool, bool]:
        if not call["valid"]:
            return f"The input to {call['name']} was not valid JSON. Send one JSON object.", False, False
        try:
            args = agent_core.check_input(call["name"], call["input"])
            self.call_id = call["id"]
            text, ok = self.tools[call["name"]](args)
        except agent_core.Refused as e:
            self.denied.append(call["name"])
            return str(e), False, True
        except Exception as e:  # The model sees what went wrong and can correct it; the turn goes on.
            return f"{type(e).__name__}: {e}", False, False
        return text, ok, False

    def bash(self, args: dict[str, Any]) -> tuple[str, bool]:
        argv = agent_core.check_command(args["command"], self.kit_root, sys.executable)
        process = self.process = subprocess.Popen(
            argv, cwd=self.workdir, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace")
        # Read as it comes, so the palette shows the latest line ("3 of 30 operations generating").
        # No progress line goes out once the command is over: `over` is set under `lock` first.
        lines: list[str] = []
        throttle, tool_id = agent_core.Throttle(PROGRESS_S, time.monotonic), self.call_id
        lock, over = threading.Lock(), threading.Event()

        def read() -> None:
            try:
                for line in process.stdout:
                    lines.append(line)
                    shown = throttle(line)
                    if shown:
                        with lock:
                            if not over.is_set():
                                emit(agent_core.progress_line(tool_id, shown))
            except (OSError, ValueError):  # the pipe closed under it
                pass

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        code = None
        try:
            code = process.wait(timeout=BASH_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            pass
        finally:  # on every way out, Stop's KeyboardInterrupt too
            with lock:
                over.set()
            if process.poll() is None:
                process.kill()
                process.wait()
            reader.join(timeout=READER_JOIN_S)
            process.stdout.close()
            self.process = None
        output = agent_core.clip("".join(lines), MAX_OUTPUT)
        if code is None:
            return output + f"\n(stopped after {BASH_TIMEOUT_S} s)", False
        return output + (f"\n(exit code {code})" if code else ""), code == 0

    def read(self, args: dict[str, Any]) -> tuple[str, bool]:
        path = agent_core.check_path(args["file_path"], [self.workdir, self.kit_root], self.workdir)
        first = max(args.get("offset", 1), 1)
        limit = min(max(args.get("limit", MAX_LINES), 1), MAX_LINES)
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = list(itertools.islice(f, first - 1, first + limit))
        text = "".join(f"{first + i:>6}\t{line}" for i, line in enumerate(lines[:limit]))
        if len(lines) > limit:
            text += f"\n(more lines follow: read on from offset {first + limit})"
        return agent_core.clip(text, MAX_READ) or "(no lines there)", True

    def write(self, args: dict[str, Any]) -> tuple[str, bool]:
        path = agent_core.check_path(args["file_path"], [self.workdir], self.workdir)
        for code in (self.kit_root, chat_core.HERE):  # a working folder set above the kit must not open its code
            if os.path.commonpath([os.path.realpath(code), path]) == os.path.realpath(code):
                raise agent_core.Refused("Write does not reach the kit's or the add-in's own files.")
        data = args["content"].encode("utf-8")
        if len(data) > MAX_WRITE:
            raise agent_core.Refused(f"Write takes at most {MAX_WRITE} bytes; this was {len(data)}.")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        return f"Wrote {len(data)} bytes to {path}.", True

    def execute(self, args: dict[str, Any]) -> tuple[str, bool]:
        assert self.fusion is not None  # made at the start of the turn
        return self.fusion.execute(args["script"], args.get("readOnly"))


def parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--model", required=True, help="Bedrock inference profile id")
    parser.add_argument("--kit-root", required=True)
    parser.add_argument("--workdir", default=os.getcwd())
    parser.add_argument("--resume")
    parser.add_argument("--profile")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--sessions-dir", default=os.path.join("~", ".toolpath", "bedrock-sessions"))
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    if sys.version_info < (3, 11):  # `python3 -P`, which keeps the working folder off the module path
        sys.exit("bedrock_agent.py needs Python 3.11 or later")
    agent = Agent(parse(argv))
    try:
        agent.run(sys.stdin.read())
    except KeyboardInterrupt:
        signal.signal(signal.SIGINT, signal.SIG_IGN)  # the add-in follows a slow stop with SIGTERM, not more SIGINT
        agent.interrupted()
    except Exception as e:
        # To a file, not stderr: the add-in shows stderr under a failed turn, and the message says enough.
        chat_core.write_private(agent.path(".error.txt"), traceback.format_exc())
        agent.failed(e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
