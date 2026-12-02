"""The Bedrock agent's loop (``chat/bedrock_agent``) with a fake Bedrock client and a
fake launcher script: refusals reach the model, the launcher runs, history and
session files are kept owner only, and no secret reaches them. No AWS, no kit."""

from __future__ import annotations

import dataclasses
import importlib
import io
import json
import os
import stat
import subprocess
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fusion_fakes import ADDIN_SOURCE, addin_package

AGENT = ADDIN_SOURCE / "camkit_host" / "chat" / "bedrock_agent.py"
MODEL = "us.anthropic.claude-haiku-5-5"
FAKE_LAUNCHER = """#!/bin/sh
echo "ran $*"
echo "cwd $(pwd)"
[ -n "$AWS_SECRET_ACCESS_KEY$TOOLPATH_API_KEY" ] && echo "leaked $AWS_SECRET_ACCESS_KEY$TOOLPATH_API_KEY"
exit 0
"""


def text_reply(text: str) -> list[dict[str, object]]:
    return [
        {"contentBlockDelta": {"delta": {"text": text}, "contentBlockIndex": 0}},
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"messageStop": {"stopReason": "end_turn"}},
        {"metadata": {"usage": {"inputTokens": 5, "outputTokens": 2}}},
    ]


def tool_reply(
    tool_id: str, name: str, args: Mapping[str, object]
) -> list[dict[str, object]]:
    start = {"toolUse": {"toolUseId": tool_id, "name": name}}
    return [
        {"contentBlockStart": {"start": start, "contentBlockIndex": 0}},
        {
            "contentBlockDelta": {
                "delta": {"toolUse": {"input": json.dumps(args)}},
                "contentBlockIndex": 0,
            }
        },
        {"contentBlockStop": {"contentBlockIndex": 0}},
        {"messageStop": {"stopReason": "tool_use"}},
        {"metadata": {"usage": {"inputTokens": 7, "outputTokens": 3}}},
    ]


class FakeBedrock:
    """Replies in order; keeps a copy of every request."""

    def __init__(self, *replies: list[dict[str, object]] | BaseException) -> None:
        self.replies = list(replies)
        self.requests: list[dict[str, Any]] = []

    def converse_stream(self, **request: Any) -> Mapping[str, Any]:
        self.requests.append(json.loads(json.dumps(request)))
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return {"stream": iter(reply)}


@dataclasses.dataclass(frozen=True)
class World:
    mod: ModuleType
    root: Path
    launcher: Path
    skills: Path
    workspaces: Path
    workdir: Path
    sessions: Path
    capsys: pytest.CaptureFixture[str]
    monkeypatch: pytest.MonkeyPatch

    def argv(self, *more: str) -> list[str]:
        return [
            "--model",
            MODEL,
            "--kit-root",
            str(self.root),
            "--kit-version",
            "0.2.0",
            "--launcher",
            str(self.launcher),
            "--skills",
            str(self.skills),
            "--workspaces",
            str(self.workspaces),
            "--job-template",
            str(self.job_template),
            "--workdir",
            str(self.workdir),
            "--sessions",
            str(self.sessions),
            *more,
        ]

    @property
    def job_template(self) -> Path:
        return self.root / "releases" / "0.2.0" / "project" / "job-template"

    def turn(
        self, client: FakeBedrock, message: str, *more: str
    ) -> list[dict[str, Any]]:
        """One turn through `main`, as the add-in starts it; the lines it printed."""
        self.monkeypatch.setattr(self.mod.Agent, "client", lambda _self: client)
        self.monkeypatch.setattr(sys, "stdin", io.StringIO(message))
        assert self.mod.main(self.argv(*more)) == 0
        out = self.capsys.readouterr().out
        return [json.loads(line) for line in out.splitlines()]


@pytest.fixture
def world(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> Iterator[World]:
    base = tmp_path.resolve()
    root = base / "kit"
    launcher = root / "bin" / "camkit"
    launcher.parent.mkdir(parents=True)
    launcher.write_text(FAKE_LAUNCHER, "utf-8")
    launcher.chmod(0o755)
    skills = root / "releases" / "0.2.0" / "project" / "skills"
    (skills / "toolpath-cam-plan").mkdir(parents=True)
    (skills / "toolpath-cam-plan" / "SKILL.md").write_text(
        "# plan\nstep one\n", "utf-8"
    )
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret-value")
    monkeypatch.setenv("TOOLPATH_API_KEY", "tp-secret-value")
    with addin_package(monkeypatch, ADDIN_SOURCE) as package:
        mod = importlib.import_module(f"{package}.camkit_host.chat.bedrock_agent")
        yield World(
            mod,
            root,
            launcher,
            skills,
            root / "workspaces",
            base / "Toolpath Chat",
            root / "chat" / "sessions",
            capsys,
            monkeypatch,
        )


def session_files(world: World) -> list[Path]:
    return sorted(world.sessions.iterdir())


def tool_results(request: Mapping[str, Any]) -> list[dict[str, Any]]:
    last = request["messages"][-1]
    assert last["role"] == "user"
    return [b["toolResult"] for b in last["content"] if "toolResult" in b]


def test_a_refused_command_reaches_the_model_as_a_tool_result(world: World) -> None:
    client = FakeBedrock(
        tool_reply("t1", "Bash", {"command": "ls -la"}), text_reply("No.")
    )
    lines = world.turn(client, "list the files")
    [refusal] = tool_results(client.requests[1])
    assert refusal["status"] == "error"
    assert "Only the kit's launcher runs" in refusal["content"][0]["text"]
    assert lines[0]["type"] == "system"
    result = lines[-1]
    assert result["type"] == "result"
    assert (result["subtype"], result["result"]) == ("success", "No.")
    assert result["permission_denials"] == [{"tool_name": "Bash"}]
    assert result["num_turns"] == 2


def test_a_launcher_call_runs_in_the_working_folder_without_secrets(
    world: World,
) -> None:
    command = f"'{world.launcher}' context --json"
    client = FakeBedrock(
        tool_reply("t1", "Bash", {"command": command}), text_reply("Open.")
    )
    lines = world.turn(client, "what part is open?")
    [ran] = tool_results(client.requests[1])
    assert ran["status"] == "success"
    output = ran["content"][0]["text"]
    assert "ran context --json" in output
    assert f"cwd {world.workdir}" in output
    assert "leaked" not in output
    assert lines[-1]["subtype"] == "success"
    for path in session_files(world):
        text = path.read_text("utf-8")
        assert "aws-secret-value" not in text
        assert "tp-secret-value" not in text


def test_the_system_prompt_is_the_cheat_sheet_and_the_working_folder(
    world: World,
) -> None:
    client = FakeBedrock(text_reply("Hi."))
    world.turn(client, "hi")
    [system, point] = client.requests[0]["system"]
    assert point == {"cachePoint": {"type": "default"}}
    assert f"'{world.launcher}' context|workspace|run|doctor|api" in system["text"]
    assert f"{world.skills}/toolpath-cam-plan/SKILL.md" in system["text"]
    assert f"working folder {world.workdir}" in system["text"]
    assert "There is no Skill, Glob or Grep tool here" in system["text"]
    assert "`{{CAMKIT_VERSION}}` is the kit's version, 0.2.0" in system["text"]
    assert (
        f"job template, with shop.example.toml, is {world.job_template}"
        in (system["text"])
    )
    names = [t["toolSpec"]["name"] for t in client.requests[0]["toolConfig"]["tools"]]
    assert names == ["Bash", "Read", "Write"]


def test_read_and_write_go_through_their_checks(world: World) -> None:
    skill = world.skills / "toolpath-cam-plan" / "SKILL.md"
    client = FakeBedrock(
        tool_reply("t1", "Read", {"file_path": str(skill)}),
        tool_reply("t2", "Write", {"file_path": "plan.py", "content": "print(1)\n"}),
        tool_reply("t3", "Read", {"file_path": str(world.launcher)}),
        text_reply("Done."),
    )
    lines = world.turn(client, "go")
    [read] = tool_results(client.requests[1])
    assert "step one" in read["content"][0]["text"]
    [wrote] = tool_results(client.requests[2])
    assert wrote["status"] == "success"
    assert (world.workdir / "plan.py").read_text("utf-8") == "print(1)\n"
    [refused] = tool_results(client.requests[3])
    assert refused["status"] == "error"
    assert "outside the folders" in refused["content"][0]["text"]
    assert lines[-1]["permission_denials"] == [{"tool_name": "Read"}]


def test_session_files_are_owner_only_and_resume_the_history(world: World) -> None:
    lines = world.turn(FakeBedrock(text_reply("First.")), "one")
    session = lines[-1]["session_id"]
    assert stat.S_IMODE(world.sessions.stat().st_mode) == 0o700
    files = session_files(world)
    assert [p.name for p in files] == [f"{session}.json", f"{session}.log.jsonl"]
    for path in files:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    log = json.loads(files[1].read_text("utf-8").splitlines()[0])
    assert (log["model"], log["inputTokens"], log["stopReason"]) == (
        MODEL,
        5,
        "end_turn",
    )

    client = FakeBedrock(text_reply("Second."))
    world.turn(client, "two", "--resume", session)
    texts = [m["content"][0]["text"] for m in client.requests[0]["messages"]]
    assert texts == ["one", "First.", "two"]


def test_history_is_repaired_after_a_stopped_turn(world: World) -> None:
    session = "3f2b8c1e-4d5a-4f6b-9c7d-0e1f2a3b4c5d"
    world.sessions.mkdir(parents=True)
    stopped = [
        {"role": "user", "content": [{"text": "plan it"}]},
        {
            "role": "assistant",
            "content": [{"toolUse": {"toolUseId": "t1", "name": "Bash", "input": {}}}],
        },
    ]
    path = world.sessions / f"{session}.json"
    path.write_text(json.dumps({"model": MODEL, "messages": stopped}), "utf-8")
    client = FakeBedrock(text_reply("Go on."))
    world.turn(client, "go on", "--resume", session)
    messages = client.requests[0]["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    assert messages[1]["content"][0]["text"] == "(The turn was stopped here.)"


def test_a_stop_keeps_the_history_without_the_cut_off_step(world: World) -> None:
    client = FakeBedrock(
        tool_reply("t1", "Bash", {"command": "ls"}), KeyboardInterrupt()
    )
    world.monkeypatch.setattr(world.mod.signal, "signal", lambda *_: None)
    lines = world.turn(client, "go")
    assert lines[-1]["subtype"] == "interrupted"
    session = lines[-1]["session_id"]
    saved = json.loads((world.sessions / f"{session}.json").read_text("utf-8"))
    roles = [m["role"] for m in saved["messages"]]
    assert roles == ["user", "assistant", "user", "assistant"]


def test_a_failed_turn_writes_its_traceback_owner_only(world: World) -> None:
    lines = world.turn(FakeBedrock(RuntimeError("model unavailable")), "go")
    assert lines[-1]["subtype"] == "error"
    assert "RuntimeError: model unavailable" in lines[-1]["result"]
    [error] = [p for p in session_files(world) if p.name.endswith(".error.txt")]
    assert stat.S_IMODE(error.stat().st_mode) == 0o600
    assert "Traceback" in error.read_text("utf-8")


def test_transient_bedrock_errors_are_retried(world: World) -> None:
    world.monkeypatch.setattr(world.mod.time, "sleep", lambda _s: None)
    throttled = type("ThrottlingException", (Exception,), {})("slow down")
    client = FakeBedrock(throttled, text_reply("Fine."))
    lines = world.turn(client, "go")
    assert lines[-1]["result"] == "Fine."
    assert len(client.requests) == 2


def test_an_expired_login_names_the_profile(world: World) -> None:
    world.monkeypatch.setenv("AWS_PROFILE", "stage-admin")
    expired = RuntimeError("Error when retrieving token from sso: Token has expired")
    lines = world.turn(FakeBedrock(expired), "go")
    assert lines[-1]["result"].endswith("Run `aws sso login --profile stage-admin`.")


def test_the_step_cap(world: World) -> None:
    world.monkeypatch.setattr(world.mod, "MAX_STEPS", 2)
    client = FakeBedrock(
        tool_reply("t1", "Bash", {"command": "ls"}),
        tool_reply("t2", "Bash", {"command": "ls"}),
    )
    lines = world.turn(client, "go")
    assert "after 2 model steps" in lines[-1]["result"]


def test_the_agent_runs_as_a_script_beside_its_neighbours(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    done = subprocess.run(
        [sys.executable, str(AGENT), "--help"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert "--launcher" in done.stdout
    assert "--kit-root" in done.stdout


def test_a_relative_working_folder_is_refused_not_resolved_again(
    world: World, tmp_path: Path
) -> None:
    """The add-in passes the working folder absolute and runs the agent in it; a
    relative one would be resolved against that folder a second time."""
    world.monkeypatch.chdir(tmp_path)
    argv = world.argv()
    argv[argv.index("--workdir") + 1] = "chat"
    with pytest.raises(SystemExit):
        world.mod.parse(argv)
    assert "--workdir must be an absolute path" in world.capsys.readouterr().err
    assert world.mod.Agent(world.mod.parse(world.argv())).workdir == str(world.workdir)


def test_the_kit_files_are_refused_wherever_the_working_folder_is(
    world: World,
) -> None:
    """The kit root comes from `--kit-root`; on or above it, Read and Write still
    reach only the skills, the workspaces and the job template."""
    example = world.job_template / "shop.example.toml"
    example.parent.mkdir(parents=True)
    example.write_text("[stock]\n", "utf-8")
    (world.root / "chat.json").write_text("{}", "utf-8")
    above = dataclasses.replace(world, workdir=world.root.parent)
    client = FakeBedrock(
        tool_reply("t1", "Read", {"file_path": str(world.root / "chat.json")}),
        tool_reply("t2", "Write", {"file_path": "kit/active.json", "content": "{}"}),
        tool_reply("t3", "Read", {"file_path": str(example)}),
        text_reply("Done."),
    )
    lines = above.turn(client, "go")
    for request in client.requests[1:3]:
        [refused] = tool_results(request)
        assert "does not reach the kit's" in refused["content"][0]["text"]
    [read] = tool_results(client.requests[3])
    assert "[stock]" in read["content"][0]["text"]
    assert not (world.root / "active.json").exists()
    assert lines[-1]["permission_denials"] == [
        {"tool_name": "Read"},
        {"tool_name": "Write"},
    ]
