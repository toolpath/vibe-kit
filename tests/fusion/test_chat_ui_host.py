"""The chat palette's Fusion shell (``chat.chat_ui``) inside a mocked Fusion, with
a fake ``chat_core`` and a fake agent process. No agent runs."""

from __future__ import annotations

import importlib
import io
import json
import queue
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import cast

import pytest
from fusion_fakes import ADDIN_SOURCE, application
from test_kit_ui_host import (
    _DISCOVERY,
    _UI,
    FakeEvent,
    FakeUI,
    World,
    _bootstrap,
    _run_entry,
    kit_world,
)

PID = 4242

# -- a fake Fusion palette ----------------------------------------------------------


@dataclass
class FakePalette:
    id: str
    url: str
    owner: dict[str, FakePalette]
    isVisible: bool = False
    dockingState: object = None
    incomingFromHTML: FakeEvent = field(default_factory=FakeEvent)
    sent: list[tuple[str, str]] = field(default_factory=list)

    def sendInfoToHTML(self, action: str, data: str) -> str:
        self.sent.append((action, data))
        return "OK"

    def deleteMe(self) -> bool:
        return self.owner.pop(self.id, None) is not None


class FakePalettes:
    def __init__(self) -> None:
        self.items: dict[str, FakePalette] = {}

    def itemById(self, id: str) -> FakePalette | None:
        return self.items.get(id)

    def add(self, id: str, name: str, url: str, *flags: object) -> FakePalette:
        self.items[id] = FakePalette(id, url, self.items, bool(flags[0]))
        return self.items[id]


class ChatUI(FakeUI):
    def __init__(self) -> None:
        super().__init__()
        self.palettes = FakePalettes()
        self.activeSelectionChanged = FakeEvent()


# -- a fake chat_core and agent process ---------------------------------------------


class FakeParser:
    """Each line is text, but ``SESSION <id>`` (the session) and ``DONE`` (the result)."""

    def __init__(self) -> None:
        self.saw_result = False

    def feed(self, line: str) -> list[dict[str, object]]:
        line = line.strip()
        if line.startswith("SESSION "):
            return [{"kind": "session", "id": line.split()[1]}]
        if line == "DONE":
            self.saw_result = True
            return [{"kind": "done", "ok": True}]
        return [{"kind": "text", "delta": line}]

    def finish(self, code: int, tail: str) -> list[dict[str, object]]:
        return [{"kind": "done", "ok": code == 0, "error": f"exit {code}"}]


@dataclass
class FakeCore:
    workdir: Path
    problems_found: list[str] = field(default_factory=list)
    kit: object = "kit paths"
    resumes: list[str | None] = field(default_factory=list)

    def module(self) -> ModuleType:
        settings = SimpleNamespace(workdir=str(self.workdir))
        ns = SimpleNamespace(
            Settings=SimpleNamespace,
            KitPaths=object,
            MAX_ENTITIES=20,
            StreamParser=FakeParser,
            load_settings=lambda root, home: settings,
            kit_paths=lambda root, platform: self.kit,
            problems=lambda s, kit: list(self.problems_found),
            command=self.command,
            environment=lambda s, base: {"FAKE_ENV": "1"},
            with_context=lambda text, context: f"{text}\n[context]",
            chips=lambda context: [],
        )
        return cast(ModuleType, ns)

    def command(self, settings: object, kit: object, resume: str | None) -> list[str]:
        self.resumes.append(resume)
        return ["agent", "--kit", str(kit)]


class Stdin(io.StringIO):
    text = ""

    def close(self) -> None:
        self.text = self.getvalue()
        super().close()


class FakeProcess:
    def __init__(self, command: list[str], **kw: object) -> None:
        self.command, self.kw = command, kw
        self.pid = PID
        self.code: int | None = None
        self.ended = threading.Event()
        self.lines: queue.Queue[str | None] = queue.Queue()
        self.stdin = Stdin()
        self.stdout = iter(self.lines.get, None)
        self.stderr: list[str] = []

    def say(self, *lines: str) -> None:
        for line in lines:
            self.lines.put(line + "\n")

    def exit(self, code: int) -> None:
        self.code = code
        self.ended.set()
        self.lines.put(None)

    def poll(self) -> int | None:
        return self.code

    def wait(self, timeout: float | None = None) -> int:
        if not self.ended.wait(timeout):
            raise subprocess.TimeoutExpired("agent", timeout or 0)
        assert self.code is not None
        return self.code


# -- the world ----------------------------------------------------------------------


@dataclass
class Chat:
    kit: World
    module: ModuleType
    core: FakeCore
    processes: list[FakeProcess] = field(default_factory=list)
    kills: list[tuple[int, int]] = field(default_factory=list)

    @property
    def ui(self) -> ChatUI:
        return cast(ChatUI, self.kit.ui)

    @property
    def palette(self) -> FakePalette:
        return self.ui.palettes.items[self.module.constants.CHAT_PALETTE_ID]

    def page(self, action: str, data: dict[str, object] | None = None) -> object:
        """A message from the page, as Fusion hands it over; returns the reply."""
        args = SimpleNamespace(
            action=action, data=json.dumps(data or {}), returnData=""
        )
        self.palette.incomingFromHTML.fire(args)
        return json.loads(args.returnData)

    def events(self) -> list[dict[str, object]]:
        """Every event pushed to the page, in order."""
        batches = [
            json.loads(d) for action, d in self.palette.sent if action == "events"
        ]
        return [event for batch in batches for event in batch]

    def turn_ended(self) -> None:
        wait_until(lambda: not self.module.running)

    def send(self, text: str) -> FakeProcess:
        count = len(self.processes)
        assert self.page("send", {"text": text}) == {"seq": self.module.seq}
        wait_until(
            lambda: len(self.processes) > count and self.processes[-1].stdin.closed
        )
        return self.processes[-1]


def wait_until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


@pytest.fixture
def chat(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Chat]:
    with kit_world(monkeypatch, tmp_path, ChatUI()) as kit:
        adsk_core = sys.modules["adsk.core"]
        for name in (
            "HTMLEventHandler",
            "ActiveSelectionEventHandler",
            "DocumentEventHandler",
        ):
            setattr(adsk_core, name, type(name, (), {"__init__": lambda self: None}))
        package = kit.ui_module.__name__.rpartition(".camkit_host")[0]
        core = FakeCore(tmp_path / "work")
        monkeypatch.setitem(
            sys.modules, f"{package}.camkit_host.chat.chat_core", core.module()
        )
        module = importlib.import_module(f"{package}.camkit_host.chat.chat_ui")
        c = Chat(kit, module, core)

        def popen(command: list[str], **kw: object) -> FakeProcess:
            c.processes.append(FakeProcess(command, **kw))
            return c.processes[-1]

        def killpg(pid: int, sig: int) -> None:
            c.kills.append((pid, sig))
            process = c.processes[-1]
            if process.code is None:
                process.exit(-sig)

        monkeypatch.setattr(module.subprocess, "Popen", popen)
        monkeypatch.setattr(module.os, "killpg", killpg)
        kit.state = "ready"
        kit.start()
        module.start(kit.folder, kit.record)
        try:
            yield c
        finally:
            module.stop()
            for process in c.processes:
                if process.code is None:
                    process.exit(0)


def _open(chat: Chat) -> None:
    chat.kit.click(chat.module.constants.CHAT_COMMAND_ID)
    chat.page("ready")


# -- the button and the palette ------------------------------------------------------


def test_the_chat_button_comes_first_with_its_icons_and_is_promoted(
    chat: Chat,
) -> None:
    constants = chat.module.constants
    definition = chat.ui.commandDefinitions.items[constants.CHAT_COMMAND_ID]
    resources = Path(definition.resources)
    assert resources == ADDIN_SOURCE.resolve() / "camkit_host" / "chat" / "resources"
    assert (resources / "16x16.png").is_file()
    assert (resources / "32x32@2x.png").is_file()
    (panel,) = chat.ui.milling.panels.values()
    assert panel.commands == ["Chat", "Status", "Set API key", "Run setup again"]
    assert [c.isPromoted for c in panel.items] == [True, False, False, False]
    assert panel.items[0].isPromotedByDefault
    assert chat.kit.recorded == []


def test_clicking_chat_shows_the_palette_and_again_repaints_it(chat: Chat) -> None:
    chat.kit.click(chat.module.constants.CHAT_COMMAND_ID)
    palette = chat.palette
    assert palette.isVisible and palette.url == chat.module.PAGE
    assert palette.url.startswith("file://")
    assert palette.url.endswith("/camkit_host/chat/palette/index.html")
    assert Path(chat.module.HERE, "palette", "index.html").is_file()
    palette.isVisible = False
    chat.kit.click(chat.module.constants.CHAT_COMMAND_ID)
    assert palette.isVisible and palette.sent == [("repaint", "")]
    assert len(chat.ui.palettes.items) == 1


def test_ready_reports_the_problems_and_the_empty_transcript(chat: Chat) -> None:
    chat.core.problems_found = ["Set `backend` in chat.json."]
    chat.kit.click(chat.module.constants.CHAT_COMMAND_ID)
    reply = cast(dict[str, object], chat.page("ready"))
    assert reply["problems"] == ["Set `backend` in chat.json."]
    assert (reply["transcript"], reply["seq"], reply["running"]) == ([], 0, False)


# -- a turn -------------------------------------------------------------------------


def test_a_message_runs_one_agent_with_the_command_and_message_on_stdin(
    chat: Chat,
) -> None:
    _open(chat)
    process = chat.send("plan this part")
    assert process.command == ["agent", "--kit", "kit paths"]
    assert process.kw["env"] == {"FAKE_ENV": "1"}
    assert process.kw["cwd"] == str(chat.core.workdir)
    assert chat.core.workdir.is_dir()
    assert process.stdin.text == "plan this part\n[context]"
    assert chat.core.resumes == [None]
    process.say("SESSION s1", "first", "second", "DONE")
    process.exit(0)
    chat.turn_ended()
    kinds = [(e["kind"], e.get("delta")) for e in chat.events()]
    assert kinds == [
        ("session", None),
        ("text", "first"),
        ("text", "second"),
        ("done", None),
    ]
    # Numbered after the user's message (1), in order.
    assert [e["seq"] for e in chat.events()] == [2, 3, 4, 5]
    assert len(chat.processes) == 1


def test_problems_are_shown_and_no_agent_starts(chat: Chat) -> None:
    _open(chat)
    chat.core.problems_found = ["Install Claude Code.", "Set `python`."]
    reply = chat.page("send", {"text": "hello"})
    assert reply == {"error": "Install Claude Code.\nSet `python`."}
    chat.core.problems_found, chat.core.kit = [], None
    assert chat.page("send", {"text": "hello"}) == {"error": chat.module.NOT_SET_UP}
    assert chat.processes == [] and not chat.module.running
    assert chat.module.transcript == []


def test_a_second_message_while_a_turn_runs_is_refused(chat: Chat) -> None:
    _open(chat)
    process = chat.send("one")
    assert chat.page("send", {"text": "two"}) == {"error": "busy"}
    assert chat.page("new") == {"error": "busy"}
    assert len(chat.processes) == 1
    process.say("DONE")
    process.exit(0)
    chat.turn_ended()


def test_stop_interrupts_the_agent(chat: Chat) -> None:
    _open(chat)
    chat.send("long job")
    assert chat.page("stop") == {}
    chat.turn_ended()
    assert chat.kills == [(PID, signal.SIGINT)]
    done = chat.events()[-1]
    assert (done["kind"], done["error"]) == ("done", "Stopped.")


def test_new_conversation_clears_the_session(chat: Chat) -> None:
    _open(chat)
    for _ in range(2):
        process = chat.send("again")
        process.say("SESSION s1", "DONE")
        process.exit(0)
        chat.turn_ended()
    assert chat.core.resumes == [None, "s1"]
    assert chat.page("new") == {}
    assert chat.module.transcript == [] and chat.module.session_id is None
    process = chat.send("fresh")
    assert chat.core.resumes == [None, "s1", None]
    process.exit(0)
    chat.turn_ended()


# -- stopping -----------------------------------------------------------------------


def test_stop_removes_the_palette_handlers_button_and_command(chat: Chat) -> None:
    _open(chat)
    module, constants = chat.module, chat.module.constants
    module.stop()
    assert chat.ui.palettes.items == {}
    assert constants.CHAT_COMMAND_ID not in chat.ui.commandDefinitions.items
    (panel,) = chat.ui.milling.panels.values()
    assert panel.commands == ["Status", "Set API key", "Run setup again"]
    assert module.handlers == [] and chat.ui.activeSelectionChanged.handlers == []
    application().unregisterCustomEvent.assert_any_call(constants.CHAT_EVENT_ID)
    assert chat.kit.recorded == []


def test_stopping_the_add_in_ends_a_running_turn(chat: Chat) -> None:
    _open(chat)
    process = chat.send("long job")
    chat.module.stop()
    assert process.code is not None
    # Reaped by its wait: no SIGKILL follows to a process that is gone.
    assert chat.kills == [(PID, signal.SIGTERM)]


def test_stopping_the_add_in_after_a_turn_signals_nothing(chat: Chat) -> None:
    _open(chat)
    process = chat.send("short job")
    process.say("DONE")
    process.exit(0)
    chat.turn_ended()
    wait_until(lambda: chat.module.current.process is None)
    chat.module.stop()
    assert chat.kills == []


@pytest.mark.parametrize("how", ["shut_down", "stop"])
def test_a_stop_before_the_agent_starts_starts_none(chat: Chat, how: str) -> None:
    turn = chat.module.Turn(["agent"], {}, str(chat.core.workdir), "hello")
    getattr(turn, how)()
    turn.run()
    assert chat.processes == [] and turn.finished


@pytest.mark.parametrize("how", ["shut_down", "stop"])
def test_a_stop_while_the_agent_starts_kills_it(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    turn = chat.module.Turn(["agent"], {}, str(chat.core.workdir), "hello")
    popen = chat.module.subprocess.Popen

    def stopped_meanwhile(command: list[str], **kw: object) -> FakeProcess:
        process = cast(FakeProcess, popen(command, **kw))
        getattr(turn, how)()
        return process

    monkeypatch.setattr(chat.module.subprocess, "Popen", stopped_meanwhile)
    turn.run()
    [process] = chat.processes
    assert process.code is not None and process.stdin.text == ""
    assert chat.kills == [(PID, signal.SIGKILL)]
    assert turn.finished and turn.process is None


# -- the entry file -----------------------------------------------------------------

# The fake chat writes into the fake toolbar's list, so the order shows.
_CHAT = """
from .. import kit_ui
def start(folder, record):
    kit_ui.started.append("chat")
def stop():
    kit_ui.started.append("chat stopped")
"""

_BROKEN_CHAT = """
def start(folder, record):
    raise RuntimeError("the chat broke")
def stop():
    pass
"""

_UI_STOPS = _UI.replace("    pass", "    started.append('toolbar stopped')")


def _files(state: str, chat: str) -> dict[str, str]:
    return {
        "kit_ui": _UI_STOPS,
        "discovery": _DISCOVERY,
        "bootstrap": _bootstrap(state),
        "chat/chat_ui": chat,
    }


def test_a_broken_chat_never_stops_the_bridge_or_the_toolbar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = _files("ready", _BROKEN_CHAT)
    with _run_entry(tmp_path, monkeypatch, files) as module:
        assert module("lifecycle").started == ["bridge"]
        assert module("kit_ui").started == ["toolbar"]
    log = (tmp_path / "kit" / "runtime" / "addin.log").read_text()
    assert "start ok" in log and "chat start failed" in log
    assert "the chat broke" in log


@pytest.mark.parametrize(("state", "chat"), [("other_copy", []), ("ready", ["chat"])])
def test_a_second_copy_starts_no_chat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str, chat: list[str]
) -> None:
    with _run_entry(tmp_path, monkeypatch, _files(state, _CHAT)) as module:
        assert module("kit_ui").started == ["toolbar", *chat]


def test_the_chat_stops_before_the_toolbar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _run_entry(tmp_path, monkeypatch, _files("ready", _CHAT)) as module:
        started = module("kit_ui").started
        sys.modules["ToolpathCAMKit"].stop({})
    assert started == ["toolbar", "chat", "chat stopped", "toolbar stopped"]
