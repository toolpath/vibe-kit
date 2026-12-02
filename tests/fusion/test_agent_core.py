"""The Bedrock agent's pure side (``chat/agent_core``): the command and path checks,
the tools, the stream it prints and the history it keeps. Nothing runs."""

from __future__ import annotations

import dataclasses
import importlib
import json
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest
from fusion_fakes import ADDIN_SOURCE, addin_package

PY = "/usr/local/bin/python3.11"


@dataclasses.dataclass(frozen=True)
class Mods:
    agent: ModuleType
    chat: ModuleType


@pytest.fixture
def mods(monkeypatch: pytest.MonkeyPatch) -> Iterator[Mods]:
    with addin_package(monkeypatch, ADDIN_SOURCE) as package:
        chat = f"{package}.camkit_host.chat"
        yield Mods(
            importlib.import_module(f"{chat}.agent_core"),
            importlib.import_module(f"{chat}.chat_core"),
        )


@dataclasses.dataclass(frozen=True)
class Kit:
    core: ModuleType
    root: Path
    launcher: str
    skills: Path
    workspaces: Path
    workdir: Path
    outside: Path

    @property
    def job_template(self) -> Path:
        return self.root / "releases" / "0.2.0" / "project" / "job-template"

    def check(self, line: str) -> list[str]:
        result: list[str] = self.core.check_command(
            line, self.launcher, str(self.skills), str(self.workdir), PY
        )
        return result

    def refused(self, line: str) -> str:
        with pytest.raises(self.core.Refused) as caught:
            self.check(line)
        return str(caught.value)


@pytest.fixture
def kit(mods: Mods, tmp_path: Path) -> Kit:
    base = tmp_path.resolve()
    root = base / "Toolpath CAMKit"
    launcher = root / "bin" / "camkit"
    skills = root / "releases" / "0.2.0" / "project" / "skills"
    workdir, outside = base / "Toolpath Chat", base / "other"
    for path in (
        launcher,
        skills / "toolpath-cam-plan" / "recipes" / "query_maps.py",
        skills / "toolpath-cam-plan" / "SKILL.md",
        root / "releases" / "0.2.0" / "project" / "job-template" / "shop.example.toml",
        workdir / "mine.py",
        workdir / "notes.txt",
        outside / "evil.py",
        outside / "camkit",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", "utf-8")
    (root / "workspaces" / "fusion" / "ab12").mkdir(parents=True)
    return Kit(
        mods.agent,
        root,
        str(launcher),
        skills,
        root / "workspaces",
        workdir,
        outside,
    )


# --- check_command --------------------------------------------------------------------


def test_each_allowed_subcommand_runs_as_written(kit: Kit) -> None:
    q = f"'{kit.launcher}'"
    assert kit.check(f"{q} context --json") == [kit.launcher, "context", "--json"]
    assert kit.check(f"{q} workspace --document 'doc 1' --json") == [
        kit.launcher,
        "workspace",
        "--document",
        "doc 1",
        "--json",
    ]
    assert kit.check(f"{q} doctor") == [kit.launcher, "doctor"]
    assert kit.check(f"{q} api search setup folder") == [
        kit.launcher,
        "api",
        "search",
        "setup",
        "folder",
    ]
    recipe = kit.skills / "toolpath-cam-plan" / "recipes" / "query_maps.py"
    assert kit.check(f"{q} run --document d '{recipe}' --at 1 -2.5 3") == [
        kit.launcher,
        "run",
        "--document",
        "d",
        str(recipe),
        "--at",
        "1",
        "-2.5",
        "3",
    ]


def test_run_takes_its_own_options_before_the_script(kit: Kit) -> None:
    q = f"'{kit.launcher}'"
    mine = str(kit.workdir / "mine.py")
    assert kit.check(f"{q} run --document=d --save-as x.py mine.py --write -")[2:] == [
        "--document=d",
        "--save-as",
        "x.py",
        mine,
        "--write",
        "-",
    ]
    assert kit.check(f"{q} run '{mine}'")[2:] == [mine]
    for line in (f"{q} run --json mine.py", f"{q} run --doc d mine.py", f"{q} run -x"):
        assert "takes only --document and --save-as" in kit.refused(line), line
    assert "needs a script" in kit.refused(f"{q} run --document d")
    assert "needs a script" in kit.refused(f"{q} run")


def test_a_script_is_passed_on_resolved(kit: Kit) -> None:
    other_spelling = (
        f"{kit.skills}/toolpath-cam-plan/../toolpath-cam-plan/recipes/query_maps.py"
    )
    argv = kit.check(f"'{kit.launcher}' run '{other_spelling}'")
    assert argv[2] == str(
        kit.skills / "toolpath-cam-plan" / "recipes" / "query_maps.py"
    )


@pytest.mark.parametrize(
    "rest",
    [
        "uninstall",
        "auth set",
        "auth status",
        "install-skills",
        "repair",
        "fusion start",
    ],
)
def test_other_subcommands_are_refused(kit: Kit, rest: str) -> None:
    text = kit.refused(f"'{kit.launcher}' {rest}")
    assert kit.launcher in text
    assert "context|workspace|run|doctor|api" in text


def test_other_programs_and_other_launchers_are_refused(kit: Kit) -> None:
    for line in (
        "ls",
        "ls -la out",
        "camkit context",
        f"{kit.outside}/camkit context",
        f"{kit.launcher}x context",
        f"{kit.root}/bin/../bin/camkit context",
        "python3 other.py",
        "python3 -m pip install x",
        f"bash -c '{kit.launcher} doctor'",
        "",
        f"'{kit.launcher}'",
    ):
        kit.refused(line)


def test_run_on_stdin_is_refused_with_the_way_to_do_it(kit: Kit) -> None:
    for line in (f"'{kit.launcher}' run -", f"'{kit.launcher}' run --document d - x"):
        text = kit.refused(line)
        assert "Write" in text
        assert str(kit.workdir) in text


def test_run_on_a_script_outside_the_skills_and_working_folder_is_refused(
    kit: Kit,
) -> None:
    q = f"'{kit.launcher}'"
    (kit.workdir / "link").symlink_to(kit.outside)
    (kit.workdir / "linked.py").symlink_to(kit.outside / "evil.py")
    for script in (
        kit.outside / "evil.py",
        "../other/evil.py",
        f"{kit.workdir}/../other/evil.py",
        "link/evil.py",
        "linked.py",
        "notes.txt",
        "missing.py",
        str(kit.workdir),
        f"{kit.skills}/../../venv/x.py",
    ):
        text = kit.refused(f"{q} run '{script}'")
        assert "a .py file that exists under the skills" in text, script


def test_shell_operators_are_refused(kit: Kit) -> None:
    q = f"'{kit.launcher}'"
    for line in (
        f"{q} doctor ; rm -rf ~",
        f"{q} doctor;ls",
        f"{q} doctor | head",
        f"{q} doctor && ls",
        f"{q} doctor > out.txt",
        f"{q} doctor 2>&1",
        f"{q} api search $(ls)",
        f"cd out && {q} doctor",
        f"{q} api search ';'",
        f"{q} api 'search",
    ):
        kit.refused(line)


def test_quoted_metacharacters_arrive_as_inert_arguments(kit: Kit) -> None:
    q = f"'{kit.launcher}'"
    assert kit.check(f"{q} api search '$(rm -rf ~)' '`id`' 'a;b' \"x|y\"")[2:] == [
        "search",
        "$(rm -rf ~)",
        "`id`",
        "a;b",
        "x|y",
    ]
    assert kit.check(f"{q} api search `id`")[3] == "`id`"


def test_the_short_sleep(kit: Kit) -> None:
    for code in (
        "import time; time.sleep(20)",
        "import time;time.sleep( 60 )",
        "  import  time ;  time.sleep(0.5);",
    ):
        assert kit.check(f'python3 -c "{code}"') == [PY, "-c", code]
    for code in (
        "import time; time.sleep(61)",
        "import os; os.system('ls')",
        "import time; time.sleep(1); print(1)",
        "import time; time.sleep(1e9)",
    ):
        kit.refused(f'python3 -c "{code}"')
    kit.refused('python3 -c "import time; time.sleep(5)" extra')
    assert "time.sleep(N)" in kit.refused("ls")


# --- check_read and check_write -------------------------------------------------------


def test_read_reaches_the_skills_the_workspaces_and_the_working_folder(
    kit: Kit,
) -> None:
    core = kit.core

    def read(path: str, workdir: Path = kit.workdir) -> str:
        found: str = core.check_read(
            path,
            str(kit.skills),
            str(kit.workspaces),
            str(kit.job_template),
            str(workdir),
            str(kit.root),
        )
        return found

    skill = kit.skills / "toolpath-cam-plan" / "SKILL.md"
    assert read(str(skill)) == str(skill)
    assert read("notes.txt") == str(kit.workdir / "notes.txt")
    shop = kit.workspaces / "fusion" / "ab12" / "shop.toml"
    assert read(str(shop)) == str(shop)
    example = kit.job_template / "shop.example.toml"
    assert read(str(example)) == str(example)
    # A working folder set on or above the kit still opens none of its other files.
    for workdir in (kit.root, kit.root.parent):
        for kit_file in (
            kit.root / "chat.json",
            kit.root / "chat" / "sessions" / "s.json",
            kit.root / "runtime" / "instances" / "x.json",
            kit.root / "active.json",
            kit.root / "installed.json",
            Path(kit.launcher),
            kit.root / "releases" / "0.2.0" / "venv" / "x",
            kit.root / "releases" / "0.2.0" / "project" / "pyproject.toml",
        ):
            with pytest.raises(core.Refused, match="Read does not reach the kit's"):
                read(str(kit_file), workdir)
        assert read(str(example), workdir) == str(example)
    (kit.workdir / "link").symlink_to(kit.outside)
    for path in (
        f"{kit.outside}/evil.py",
        "../other/evil.py",
        "link/evil.py",
        kit.launcher,
        f"{kit.root}/active.json",
        f"{kit.root}/releases/0.2.0/venv/x",
        "/etc/passwd",
        "~/.aws/config",
        f"{kit.workdir}-evil/x",
    ):
        with pytest.raises(core.Refused):
            read(str(path))


def test_write_reaches_the_working_folder_and_a_workspaces_shop_toml(
    kit: Kit,
) -> None:
    core = kit.core
    forbidden = [str(ADDIN_SOURCE), str(kit.root / "chat" / "sessions")]

    def write(path: str, workdir: Path = kit.workdir) -> str:
        found: str = core.check_write(
            path, str(workdir), str(kit.workspaces), str(kit.root), forbidden
        )
        return found

    assert write("plan.py") == str(kit.workdir / "plan.py")
    assert write("sub/dir/x.py") == str(kit.workdir / "sub" / "dir" / "x.py")
    shop = kit.workspaces / "fusion" / "ab12" / "shop.toml"
    assert write(str(shop)) == str(shop)
    (kit.workspaces / "fusion" / "cd34").mkdir()
    (kit.workspaces / "fusion" / "cd34" / "shop.toml").symlink_to(
        kit.outside / "evil.py"
    )
    (kit.workdir / "link").symlink_to(kit.outside)
    for path in (
        kit.workspaces / "shop.toml",
        kit.workspaces / "fusion" / "shop.toml",
        kit.workspaces / "fusion" / "ab12" / "state.json",
        kit.workspaces / "fusion" / "ab12" / "recipes" / "shop.toml",
        kit.workspaces / "fusion" / "missing" / "shop.toml",
        kit.workspaces / "fusion" / "cd34" / "shop.toml",
        kit.skills / "toolpath-cam-plan" / "SKILL.md",
        Path(kit.launcher),
        kit.outside / "x.py",
        Path("link/x.py"),
        Path("../other/x.py"),
    ):
        with pytest.raises(core.Refused):
            write(str(path))
    # A working folder set on or above the kit still does not open its own files.
    for workdir in (kit.root, kit.root.parent):
        for path in (
            Path(kit.launcher),
            kit.skills / "x.py",
            kit.job_template / "shop.example.toml",
            kit.root / "chat" / "sessions" / "s.json",
            kit.root / "chat.json",
            kit.root / "chat" / "x",
            kit.root / "runtime" / "x",
            kit.root / "active.json",
            kit.root / "installed.json",
        ):
            with pytest.raises(core.Refused, match="kit's, the add-in's or the chat's"):
                write(str(path), workdir=workdir)
        assert write(str(shop), workdir=workdir) == str(shop)
    with pytest.raises(core.Refused):
        write(str(ADDIN_SOURCE / "x.py"), workdir=ADDIN_SOURCE.parent)


def test_check_path(mods: Mods, tmp_path: Path) -> None:
    core = mods.agent
    base = tmp_path.resolve()
    work, kit, other = (base / n for n in ("work", "kit", "other"))
    for folder in (work, kit, other):
        folder.mkdir()
    roots = [str(work), str(kit)]
    assert core.check_path("out/p.json", roots, str(work)) == str(work / "out/p.json")
    assert core.check_path(str(work), roots, str(work)) == str(work)
    for path in (f"{other}/x", "../other/x", "out/../../other/x", f"{work}-evil/x"):
        with pytest.raises(core.Refused):
            core.check_path(path, roots, str(work))


# --- tools ----------------------------------------------------------------------------


def test_the_tools(mods: Mods) -> None:
    core = mods.agent
    names = [t["toolSpec"]["name"] for t in core.TOOL_CONFIG["tools"]]
    assert names == ["Bash", "Read", "Write"]
    for tool in core.TOOLS:
        assert tool["toolSpec"]["inputSchema"]["json"]["type"] == "object"
    assert not hasattr(core, "FUSION_TOOL")


def test_check_input(mods: Mods) -> None:
    core = mods.agent
    args = {"file_path": "a", "offset": 3}
    assert core.check_input("Read", args) == args
    for name, bad in (
        ("Bash", {}),
        ("Bash", {"command": 3}),
        ("Read", {"file_path": "a", "offset": True}),
        ("Write", {"file_path": "a"}),
        ("Bash", {"command": "x", "cwd": "/"}),
        ("Bash", []),
    ):
        with pytest.raises(ValueError):
            core.check_input(name, bad)
    with pytest.raises(core.Refused):
        core.check_input("mcp__fusion__fusion_mcp_execute", {"script": "x"})


# --- the stream -----------------------------------------------------------------------

# One step, in the shapes Bedrock streams for us.openai.gpt-6.2-astra and
# us.anthropic.claude-haiku-5-5.
EVENTS: list[dict[str, object]] = [
    {"messageStart": {"role": "assistant"}},
    {"contentBlockDelta": {"delta": {"text": "Planning "}, "contentBlockIndex": 0}},
    {"contentBlockDelta": {"delta": {"reasoningContent": {"text": "hmm"}}}},
    {"contentBlockDelta": {"delta": {"text": "now."}, "contentBlockIndex": 0}},
    {"contentBlockStop": {"contentBlockIndex": 0}},
    {
        "contentBlockStart": {
            "start": {"toolUse": {"toolUseId": "call_1", "name": "Bash"}},
            "contentBlockIndex": 1,
        }
    },
    {
        "contentBlockDelta": {
            "delta": {"toolUse": {"input": ""}},
            "contentBlockIndex": 1,
        }
    },
    {
        "contentBlockDelta": {
            "delta": {"toolUse": {"input": '{"command":"'}},
            "contentBlockIndex": 1,
        }
    },
    {
        "contentBlockDelta": {
            "delta": {"toolUse": {"input": 'ls -la"}'}},
            "contentBlockIndex": 1,
        }
    },
    {"contentBlockStop": {"contentBlockIndex": 1}},
    {
        "contentBlockStart": {
            "start": {"toolUse": {"toolUseId": "call_2", "name": "Read"}},
            "contentBlockIndex": 2,
        }
    },
    {
        "contentBlockDelta": {
            "delta": {"toolUse": {"input": '{"file_path": "a.txt"}'}},
            "contentBlockIndex": 2,
        }
    },
    {"contentBlockStop": {"contentBlockIndex": 2}},
    {"messageStop": {"stopReason": "tool_use"}},
    {
        "metadata": {
            "usage": {
                "inputTokens": 78,
                "outputTokens": 42,
                "totalTokens": 120,
                "cacheReadInputTokens": 10,
            },
            "metrics": {"latencyMs": 1250},
        }
    },
]


def test_a_step_through_the_real_parser(mods: Mods) -> None:
    core = mods.agent
    step = core.Step()
    lines = [core.init_line("abc-123-def", "us.openai.gpt-6.2-astra")]
    lines += [line for event in EVENTS for line in step.feed(event)]
    lines += [core.tool_result_line("call_1"), core.tool_result_line("call_2")]
    usage = core.add_usage({}, step.usage)
    lines.append(
        core.result_line("success", "Planned.", "abc-123-def", 2500, 2, usage, ["Bash"])
    )
    parser = mods.chat.StreamParser()
    events = [e for line in lines for e in parser.feed(json.dumps(line))]
    bash = {"kind": "tool", "id": "call_1", "name": "Bash", "label": "Running the kit"}
    read = {"kind": "tool", "id": "call_2", "name": "Read", "label": "Reading files"}
    assert events == [
        {"kind": "session", "id": "abc-123-def", "model": "us.openai.gpt-6.2-astra"},
        {"kind": "text", "delta": "Planning "},
        {"kind": "text", "delta": "now."},
        {**bash, "state": "start"},
        {**bash, "state": "start", "detail": "ls -la"},
        {**read, "state": "start"},
        {"kind": "tool", "id": "call_1", "state": "done"},
        {"kind": "tool", "id": "call_2", "state": "done"},
        {"kind": "denied", "tools": ["Bash"]},
        {
            "kind": "done",
            "ok": True,
            "cost": None,
            "seconds": 2.5,
            "turns": 2,
            "error": None,
        },
    ]
    assert step.stop_reason == "tool_use"
    assert step.latency_ms == 1250
    assert step.text() == "Planning now."
    assert step.message() == {
        "role": "assistant",
        "content": [
            {"text": "Planning now."},
            {
                "toolUse": {
                    "toolUseId": "call_1",
                    "name": "Bash",
                    "input": {"command": "ls -la"},
                }
            },
            {
                "toolUse": {
                    "toolUseId": "call_2",
                    "name": "Read",
                    "input": {"file_path": "a.txt"},
                }
            },
        ],
    }
    assert all(c["valid"] for c in step.tool_calls())


def test_invalid_tool_json_is_stored_empty_and_flagged(mods: Mods) -> None:
    core = mods.agent
    step = core.Step()
    broken = {
        "contentBlockDelta": {
            "delta": {"toolUse": {"input": '{"command": '}},
            "contentBlockIndex": 1,
        }
    }
    for event in (EVENTS[5], broken, EVENTS[9]):
        step.feed(event)
    assert step.tool_calls() == [
        {"id": "call_1", "name": "Bash", "input": {}, "valid": False}
    ]
    assert step.message()["content"] == [
        {"toolUse": {"toolUseId": "call_1", "name": "Bash", "input": {}}}
    ]


def test_a_tool_call_with_no_input_is_an_empty_object(mods: Mods) -> None:
    step = mods.agent.Step()
    step.feed(EVENTS[5])
    assert step.tool_calls()[0]["input"] == {}
    assert step.tool_calls()[0]["valid"]


def test_empty_text_is_dropped(mods: Mods) -> None:
    step = mods.agent.Step()
    empty = {"contentBlockDelta": {"delta": {"text": ""}, "contentBlockIndex": 0}}
    assert step.feed(empty) == []
    step.feed({"messageStop": {"stopReason": "end_turn"}})
    assert step.message() == {"role": "assistant", "content": []}


def test_stopped_and_failed_results(mods: Mods) -> None:
    for subtype in ("interrupted", "error"):
        line = mods.agent.result_line(subtype, "Stopped.", "s", 10, 1, {}, [])
        assert line["is_error"] == (subtype == "error")
        done = mods.chat.StreamParser().feed(json.dumps(line))[-1]
        assert (done["ok"], done["error"]) == (False, "Stopped.")


# --- history --------------------------------------------------------------------------


def user(text: str) -> dict[str, object]:
    return {"role": "user", "content": [{"text": text}]}


def assistant(text: str | None, *uses: str) -> dict[str, object]:
    content: list[object] = [{"text": text}] if text else []
    content += [
        {"toolUse": {"toolUseId": u, "name": "Bash", "input": {}}} for u in uses
    ]
    return {"role": "assistant", "content": content}


def results(*ids: str) -> dict[str, object]:
    content = [
        {
            "toolResult": {
                "toolUseId": i,
                "content": [{"text": "ok"}],
                "status": "success",
            }
        }
        for i in ids
    ]
    return {"role": "user", "content": content}


def test_a_finished_history_is_kept(mods: Mods) -> None:
    history = [user("a"), assistant(None, "t1"), results("t1"), assistant("done")]
    assert mods.agent.repair(history) == history
    assert mods.agent.repair([]) == []


def test_an_unanswered_tool_call_is_cut_and_closed(mods: Mods) -> None:
    core = mods.agent
    history = [
        user("a"),
        assistant("x"),
        user("b"),
        assistant(None, "t1"),
        results("t1"),
        assistant("go", "t2"),
    ]
    assert core.repair(history) == [*history[:5], core.STOPPED]


def test_a_partly_answered_call_is_cut(mods: Mods) -> None:
    core = mods.agent
    history = [
        user("a"),
        assistant("x"),
        user("b"),
        assistant(None, "t1", "t2"),
        results("t1"),
    ]
    assert core.repair(history) == [*history[:3], core.STOPPED]


def test_a_message_with_no_reply(mods: Mods) -> None:
    core = mods.agent
    assert core.repair([user("a")]) == [user("a"), core.STOPPED]


def test_the_result_alternates_and_starts_with_the_user(mods: Mods) -> None:
    core = mods.agent
    repaired = core.repair([assistant("stray"), user("a"), user("b"), assistant("c")])
    assert repaired == [user("a"), core.STOPPED]
    assert repaired[-1] is not core.STOPPED


def test_cache_points_for_anthropic_only(mods: Mods) -> None:
    core = mods.agent
    system = [{"text": "rules"}]
    history = [user("a"), assistant(None, "t1"), results("t1")]
    before = json.dumps(history)
    s, m = core.with_cache_points("us.anthropic.claude-haiku-5-5", system, history)
    point = {"cachePoint": {"type": "default"}}
    assert s == [{"text": "rules"}, point]
    assert m[-1]["content"][-1] == point
    assert m[:2] == history[:2]
    assert json.dumps(history) == before
    assert system == [{"text": "rules"}]
    other = core.with_cache_points("us.openai.gpt-6.2-astra", system, history)
    assert other == (system, history)


def test_usage_totals(mods: Mods) -> None:
    core = mods.agent
    totals = core.add_usage(
        {}, {"inputTokens": 78, "outputTokens": 42, "totalTokens": 120}
    )
    more = {
        "inputTokens": 10,
        "outputTokens": 1,
        "cacheReadInputTokens": 70,
        "cacheWriteInputTokens": 5,
    }
    assert core.add_usage(totals, more) == {
        "inputTokens": 88,
        "outputTokens": 43,
        "cacheReadInputTokens": 70,
        "cacheWriteInputTokens": 5,
    }


def test_clip(mods: Mods) -> None:
    core = mods.agent
    assert core.clip("short", 10) == "short"
    clipped = core.clip("a" * 50 + "b" * 50, 20)
    assert clipped.startswith("a" * 10)
    assert clipped.endswith("b" * 10)
    assert "80 characters omitted" in clipped


def test_session_ids(mods: Mods) -> None:
    core = mods.agent
    assert core.session_id_ok("3f2b8c1e-4d5a-4f6b-9c7d-0e1f2a3b4c5d")
    for bad in ("", "short", "../../etc/passwd", "ABCDEF12", "3f2b8c1e/4d5a", "a" * 65):
        assert not core.session_id_ok(bad), bad
    assert not core.session_id_ok("3f2b8c1e\n")
