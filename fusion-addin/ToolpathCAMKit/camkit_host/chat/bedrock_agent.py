"""One chat turn on a model served by Amazon Bedrock, started by the add-in in place
of `claude -p`: the message on stdin, `--resume <session>` to go on, and on stdout
the same stream-json lines Claude Code prints, so the palette and
`chat_core.StreamParser` stay as they are.

The shell around `agent_core`: it calls Bedrock, runs the three tools and keeps the
session files. Its checks are not a sandbox: see `agent_core`. Nothing but
stream-json goes to stdout; diagnostics go to stderr. Runs as a script under a
Python 3.11 or later that has boto3; the AWS profile and region come from
AWS_PROFILE and AWS_REGION.
"""

from __future__ import annotations

import argparse
import datetime
import importlib
import itertools
import json
import os
import re
import signal
import subprocess
import sys
import time
import traceback
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, cast

if TYPE_CHECKING or __package__:
    from . import agent_core, chat_core
else:  # run as `python <path>/bedrock_agent.py`: its neighbours, not a package
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    import agent_core
    import chat_core

MAX_STEPS = 40
# A model call Bedrock failed on its own side is sent again this many times, a
# little later each time.
RETRIES = 3
TRANSIENT = re.compile(
    r"internalserver|modelstreamerror|throttling|serviceunavailable|modeltimeout", re.I
)
MAX_TOKENS = 8000
BASH_TIMEOUT_S = 900
MAX_OUTPUT = 30_000
MAX_READ = 100_000
MAX_LINES = 2000
MAX_WRITE = 1_000_000
# A failure that `aws sso login` fixes.
LOGIN = re.compile(
    r"(?=.*\b(sso|token))(?=.*(expir|missing|invalid|refresh|not found))"
    r"|unable to locate credentials",
    re.I | re.S,
)
# Not passed to the kit's commands, whose output goes into the session files; not a
# sandbox (see `agent_core`).
SECRET_ENV = re.compile(r"AWS_.*|TOOLPATH_API_KEY.*|ANTHROPIC_API_KEY")
ADDIN = Path(__file__).resolve().parents[2]


class Bedrock(Protocol):
    """The one call of boto3's `bedrock-runtime` client the agent makes."""

    def converse_stream(self, **request: Any) -> Mapping[str, Any]: ...


class Failure(Exception):
    """A turn that cannot go on, with a message fit for the palette as it is."""


def emit(line: agent_core.Line) -> None:
    print(json.dumps(line), flush=True)


def system_prompt(kit: chat_core.KitPaths, workdir: Path) -> str:
    return chat_core.rules(kit, workdir) + (
        "\nThere is no Skill, Glob or Grep tool here: open a skill's files with Read. "
        f"Commands and file tools run in the working folder {workdir}, so a relative "
        "path is under it.\n"
    )


def child_environment(base: Mapping[str, str]) -> dict[str, str]:
    """`base` without AWS credentials or any API key, for the kit's commands."""
    return {k: v for k, v in base.items() if not SECRET_ENV.fullmatch(k)}


class Agent:
    """One turn: the history of the session, the model steps and the tools they
    call."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.kit_root = str(args.kit_root)
        self.launcher = str(args.launcher)
        self.skills = str(args.skills)
        self.workspaces = str(args.workspaces)
        self.job_template = str(args.job_template)
        # Absolute already (`chat_core.settings_from`), and taken as given: the
        # process runs in it, so resolving it again would double a relative one.
        self.workdir = str(args.workdir)
        self.sessions = os.path.abspath(os.path.expanduser(args.sessions))
        self.kit = chat_core.KitPaths(
            root=Path(self.kit_root),
            version=args.kit_version,
            launcher=Path(self.launcher),
            skills=Path(self.skills),
            workspaces=Path(self.workspaces),
            sessions=Path(self.sessions),
            job_template=Path(self.job_template),
        )
        # Write never reaches these, nor anything under the kit root but a
        # workspace's shop.toml, wherever the working folder is set.
        self.forbidden = [str(ADDIN), self.sessions]
        self.session_id: str | None = None
        self.messages: list[agent_core.Message] = []
        self.loaded = False
        self.started = time.monotonic()
        self.steps = 0
        self.retries = 0
        self.usage: dict[str, int] = {}
        self.denied: list[str] = []
        self.tools = {"Bash": self.bash, "Read": self.read, "Write": self.write}

    def path(self, suffix: str) -> str:
        return os.path.join(self.sessions, f"{self.session_id}{suffix}")

    # --- the turn

    def run(self, message: str) -> None:
        if not message.strip():
            raise Failure("No message was given.")
        os.makedirs(self.sessions, 0o700, exist_ok=True)
        os.chmod(self.sessions, 0o700)
        os.makedirs(self.workdir, exist_ok=True)
        self.load()
        emit(agent_core.init_line(self.session_id or "", self.args.model))
        self.messages.append({"role": "user", "content": [{"text": message}]})
        self.save(self.messages)
        client = self.client()
        system = [{"text": system_prompt(self.kit, Path(self.workdir))}]
        while self.steps < MAX_STEPS:
            step, called = self.step(client, system)
            if called:
                continue
            if step.stop_reason in ("end_turn", "stop_sequence"):
                self.finish("success", step.text())
            else:
                reason = step.stop_reason or "no reason given"
                self.finish("error", f"The model stopped early ({reason}).")
            return
        self.finish(
            "error",
            f"The turn stopped after {MAX_STEPS} model steps without finishing. "
            "Ask again to go on.",
        )

    def load(self) -> None:
        resume = self.args.resume
        if resume is None:
            self.session_id = str(uuid.uuid4())
        else:
            if not agent_core.session_id_ok(resume):
                raise Failure(
                    "That conversation id is not valid. Start a new conversation."
                )
            self.session_id = resume
            try:
                with open(self.path(".json"), encoding="utf-8") as f:
                    self.messages = agent_core.repair(json.load(f)["messages"])
            except (OSError, ValueError, KeyError, TypeError) as e:
                raise Failure(
                    f"The saved conversation could not be read ({e}). "
                    "Start a new conversation."
                ) from None
        self.loaded = True

    def client(self) -> Bedrock:
        boto3 = importlib.import_module("boto3")
        config = importlib.import_module("botocore.config")
        session = boto3.Session(
            profile_name=os.environ.get("AWS_PROFILE") or None,
            region_name=os.environ.get("AWS_REGION") or None,
        )
        # A model that thinks before its first token can be quiet longer than
        # botocore's default minute.
        timeouts = config.Config(read_timeout=600, connect_timeout=10)
        return cast(Bedrock, session.client("bedrock-runtime", config=timeouts))

    def reply(
        self,
        client: Bedrock,
        system: list[dict[str, Any]],
        messages: list[agent_core.Message],
    ) -> agent_core.Step:
        """One model reply, printed as it streams. Where Bedrock fails on its own
        side (it says to try again, and the same request then works) the request is
        sent again; what the failed attempt had printed stays, set off by a blank
        line, with its tool cards closed."""
        for attempt in range(RETRIES + 1):
            step, printed = agent_core.Step(), False
            try:
                response = client.converse_stream(
                    modelId=self.args.model,
                    system=system,
                    messages=messages,
                    toolConfig=agent_core.TOOL_CONFIG,
                    inferenceConfig={"maxTokens": MAX_TOKENS},
                )
                for event in response["stream"]:
                    for line in step.feed(event):
                        emit(line)
                        printed = True
                return step
            except Exception as e:
                if attempt == RETRIES or not TRANSIENT.search(
                    f"{type(e).__name__} {e}"
                ):
                    raise
                print(f"retrying after {type(e).__name__}: {e}", file=sys.stderr)
                self.retries += 1
                for call in step.tool_calls():
                    emit(agent_core.tool_result_line(call["id"]))
                if printed:
                    emit(agent_core.text_line(0, "\n\n"))
                time.sleep(2**attempt)
        raise AssertionError("unreachable")

    def step(
        self, client: Bedrock, system: list[dict[str, Any]]
    ) -> tuple[agent_core.Step, bool]:
        """One model call and the tools it asks for; whether it asked for any."""
        self.steps += 1
        system, messages = agent_core.with_cache_points(
            self.args.model, system, self.messages
        )
        step = self.reply(client, system, messages)
        message = step.message()
        if message["content"]:
            self.messages.append(message)
        self.usage = agent_core.add_usage(self.usage, step.usage)
        calls = step.tool_calls() if step.stop_reason == "tool_use" else []
        if not calls:  # a call cut short (max_tokens) was shown starting: close it
            for call in step.tool_calls():
                emit(agent_core.tool_result_line(call["id"]))
        results, log = [], []
        for call in calls:
            began = time.monotonic()
            text, ok, refused = self.call(call)
            result = {
                "toolUseId": call["id"],
                "content": [{"text": text or "(no output)"}],
                "status": "success" if ok else "error",
            }
            results.append({"toolResult": result})
            emit(agent_core.tool_result_line(call["id"]))
            log.append(
                {
                    "name": call["name"],
                    "refused": refused,
                    "error": not ok,
                    "seconds": round(time.monotonic() - began, 1),
                }
            )
        if results:
            self.messages.append({"role": "user", "content": results})
        self.save(self.messages)
        self.log(step, log)
        return step, bool(results)

    def finish(self, subtype: str, text: str) -> None:
        elapsed = int((time.monotonic() - self.started) * 1000)
        emit(
            agent_core.result_line(
                subtype,
                text,
                self.session_id,
                elapsed,
                self.steps,
                self.usage,
                self.denied,
            )
        )

    def interrupted(self) -> None:
        """Stop pressed: the history is kept without the cut-off step. A running
        command was already killed by `subprocess.run`."""
        if self.loaded:
            self.save(agent_core.repair(self.messages))
        self.finish("interrupted", "Stopped.")

    def failed(self, error: Exception) -> None:
        if isinstance(error, Failure):
            text = str(error)
        else:
            text = f"The turn failed: {type(error).__name__}: {error}"
            if LOGIN.search(f"{type(error).__name__} {error}"):
                profile = os.environ.get("AWS_PROFILE")
                flag = f" --profile {profile}" if profile else ""
                text = text.rstrip(". ") + f". Run `aws sso login{flag}`."
        self.finish("error", text)

    # --- session files, owner only

    def save(self, messages: list[agent_core.Message]) -> None:
        data = {"model": self.args.model, "messages": messages}
        chat_core.write_private(self.path(".json"), json.dumps(data))

    def log(self, step: agent_core.Step, tools: list[dict[str, Any]]) -> None:
        entry = {
            "ts": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
            "model": self.args.model,
            "step": self.steps,
            "stopReason": step.stop_reason,
            **{k: step.usage.get(k, 0) for k in agent_core.USAGE_FIELDS},
            "latencyMs": step.latency_ms,
            "tools": tools,
            "retries": self.retries,
        }
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
        fd = os.open(self.path(".log.jsonl"), flags, 0o600)
        with open(fd, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")

    # --- tools: (text for the model, ok, refused)

    def call(self, call: dict[str, Any]) -> tuple[str, bool, bool]:
        if not call["valid"]:
            name = call["name"]
            return (
                f"The input to {name} was not valid JSON. Send one JSON object.",
                False,
                False,
            )
        try:
            args = agent_core.check_input(call["name"], call["input"])
            text, ok = self.tools[call["name"]](args)
        except agent_core.Refused as e:
            self.denied.append(call["name"])
            return str(e), False, True
        except Exception as e:  # The model sees what went wrong; the turn goes on.
            return f"{type(e).__name__}: {e}", False, False
        return text, ok, False

    def bash(self, args: dict[str, Any]) -> tuple[str, bool]:
        argv = agent_core.check_command(
            args["command"], self.launcher, self.skills, self.workdir
        )
        try:
            done = subprocess.run(
                argv,
                cwd=self.workdir,
                env=child_environment(os.environ),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=BASH_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired as e:
            output = e.output or ""
            if isinstance(output, bytes):
                output = output.decode("utf-8", "replace")
            stopped = f"\n(stopped after {BASH_TIMEOUT_S} s)"
            return agent_core.clip(output, MAX_OUTPUT) + stopped, False
        code = done.returncode
        exit_note = f"\n(exit code {code})" if code else ""
        return agent_core.clip(done.stdout, MAX_OUTPUT) + exit_note, code == 0

    def read(self, args: dict[str, Any]) -> tuple[str, bool]:
        path = agent_core.check_read(
            args["file_path"],
            self.skills,
            self.workspaces,
            self.job_template,
            self.workdir,
            self.kit_root,
        )
        first = max(args.get("offset", 1), 1)
        limit = min(max(args.get("limit", MAX_LINES), 1), MAX_LINES)
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = list(itertools.islice(f, first - 1, first + limit))
        text = "".join(
            f"{first + i:>6}\t{line}" for i, line in enumerate(lines[:limit])
        )
        if len(lines) > limit:
            text += f"\n(more lines follow: read on from offset {first + limit})"
        return agent_core.clip(text, MAX_READ) or "(no lines there)", True

    def write(self, args: dict[str, Any]) -> tuple[str, bool]:
        path = agent_core.check_write(
            args["file_path"],
            self.workdir,
            self.workspaces,
            self.kit_root,
            self.forbidden,
        )
        data = args["content"].encode("utf-8")
        if len(data) > MAX_WRITE:
            raise agent_core.Refused(
                f"Write takes at most {MAX_WRITE} bytes; this was {len(data)}."
            )
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        return f"Wrote {len(data)} bytes to {path}.", True


def parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--model", required=True, help="Bedrock inference profile id")
    parser.add_argument("--kit-root", required=True, help="the kit's folder")
    parser.add_argument("--kit-version", required=True, help="the kit's version")
    parser.add_argument("--launcher", required=True, help="the kit's launcher")
    parser.add_argument("--skills", required=True, help="the kit's skills folder")
    parser.add_argument("--workspaces", required=True, help="the kit's workspaces")
    parser.add_argument("--job-template", required=True, help="the job template")
    parser.add_argument(
        "--workdir", required=True, help="the agent's working folder, absolute"
    )
    parser.add_argument("--sessions", required=True, help="session and log files")
    parser.add_argument("--resume")
    args = parser.parse_args(argv)
    if not os.path.isabs(args.workdir):
        parser.error("--workdir must be an absolute path")
    return args


def main(argv: list[str] | None = None) -> int:
    if sys.version_info < (3, 11):  # noqa: UP036 (the person's own Python)
        sys.exit("bedrock_agent.py needs Python 3.11 or later")
    agent = Agent(parse(argv))
    try:
        agent.run(sys.stdin.read())
    except KeyboardInterrupt:
        # The add-in follows a slow stop with SIGTERM, not more SIGINT.
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        agent.interrupted()
    except Exception as e:
        # To a file, not stderr: the add-in shows stderr under a failed turn, and
        # the message says enough.
        if agent.session_id:
            chat_core.write_private(agent.path(".error.txt"), traceback.format_exc())
        agent.failed(e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
