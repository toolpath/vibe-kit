"""The setup prompt, progress, result and toolbar (``kit_ui``) inside a mocked
Fusion, with ``bootstrap.prepare``/``run`` and the key subprocess faked. No
real setup runs."""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import re
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, Protocol, cast

import pytest
from fusion_fakes import ADDIN_SOURCE, addin_package, application

if TYPE_CHECKING:  # the add-in's own modules, loaded at run time as Fusion does
    from camkit_host.bootstrap_core import Plan
    from camkit_host.kit_ui_core import Choice

KEY = "tp_live_secret_key_123"

# -- a fake Fusion UI -----------------------------------------------------------------


class Handler(Protocol):
    def notify(self, args: object) -> None: ...


class FakeEvent:
    def __init__(self) -> None:
        self.handlers: list[Handler] = []

    def add(self, handler: Handler) -> bool:
        self.handlers.append(handler)
        return True

    def remove(self, handler: Handler) -> bool:
        self.handlers.remove(handler)
        return True

    def fire(self, args: object) -> None:
        for handler in list(self.handlers):
            handler.notify(args)


@dataclass
class FakeDefinition:
    id: str
    name: str
    owner: dict[str, FakeDefinition]
    resources: str = ""
    commandCreated: FakeEvent = field(default_factory=FakeEvent)

    def deleteMe(self) -> bool:
        return self.owner.pop(self.id, None) is not None


class FakeDefinitions:
    def __init__(self) -> None:
        self.items: dict[str, FakeDefinition] = {}

    def itemById(self, id: str) -> FakeDefinition | None:
        return self.items.get(id)

    def addButtonDefinition(
        self, id: str, name: str, tooltip: str, resourceFolder: str = ""
    ) -> FakeDefinition:
        self.items[id] = FakeDefinition(id, name, self.items, resourceFolder)
        return self.items[id]


@dataclass
class FakeControl:
    id: str
    name: str
    owner: list[FakeControl]
    isPromoted: bool = False
    isPromotedByDefault: bool = False

    def deleteMe(self) -> bool:
        self.owner.remove(self)
        return True


@dataclass
class FakePanel:
    id: str
    name: str
    owner: dict[str, FakePanel]
    items: list[FakeControl] = field(default_factory=list)

    @property
    def controls(self) -> FakePanel:
        return self

    @property
    def commands(self) -> list[str]:
        return [control.name for control in self.items]

    def addCommand(
        self, definition: FakeDefinition, positionID: str = "", isBefore: bool = True
    ) -> FakeControl:
        """At the end, or before or after the control ``positionID``."""
        control = FakeControl(definition.id, definition.name, self.items)
        ids = [c.id for c in self.items]
        at = ids.index(positionID) + (not isBefore) if positionID in ids else len(ids)
        self.items.insert(at, control)
        return control

    def deleteMe(self) -> bool:
        return self.owner.pop(self.id, None) is not None


class FakeTab:
    def __init__(self) -> None:
        self.panels: dict[str, FakePanel] = {}

    @property
    def toolbarPanels(self) -> FakeTab:
        return self

    def itemById(self, id: str) -> FakePanel | None:
        return self.panels.get(id)

    def add(self, id: str, name: str) -> FakePanel:
        self.panels[id] = FakePanel(id, name, self.panels)
        return self.panels[id]


class FakeWorkspace:
    def __init__(self, tabs: dict[str, FakeTab]) -> None:
        self.tabs = tabs

    @property
    def toolbarTabs(self) -> FakeWorkspace:
        return self

    def itemById(self, id: str) -> FakeTab | None:
        return self.tabs.get(id)


@dataclass
class FakeProgress:
    shown: tuple[object, ...] = ()
    messages: list[str] = field(default_factory=list)
    values: list[int] = field(default_factory=list)
    hidden: bool = False
    isCancelButtonShown: bool = True

    def show(self, *args: object) -> bool:
        self.shown = args
        return True

    def hide(self) -> bool:
        self.hidden = True
        return True

    @property
    def message(self) -> str:
        return self.messages[-1]

    @message.setter
    def message(self, value: str) -> None:
        self.messages.append(value)

    @property
    def progressValue(self) -> int:
        return self.values[-1]

    @progressValue.setter
    def progressValue(self, value: int) -> None:
        self.values.append(value)


@dataclass
class FakeInput:
    id: str
    name: str
    value: str = ""
    isPassword: bool = False


class FakeInputs:
    def __init__(self) -> None:
        self.items: dict[str, FakeInput] = {}
        self.help: list[str] = []

    def addStringValueInput(self, id: str, name: str) -> FakeInput:
        self.items[id] = FakeInput(id, name)
        return self.items[id]

    def addTextBoxCommandInput(self, id: str, name: str, text: str, *_: object) -> None:
        self.help.append(text)

    def itemById(self, id: str) -> FakeInput | None:
        return self.items.get(id)


@dataclass
class FakeCommand:
    commandInputs: FakeInputs = field(default_factory=FakeInputs)
    execute: FakeEvent = field(default_factory=FakeEvent)


class FakeUI:
    def __init__(self) -> None:
        self.boxes: list[tuple[str, str]] = []
        self.answers: list[object] = []
        self.progress: list[FakeProgress] = []
        self.commandDefinitions = FakeDefinitions()
        self.milling = FakeTab()
        # The Design workspace here has no Solid tab: it is skipped.
        self.spaces = {
            "CAMEnvironment": FakeWorkspace({"MillingTab": self.milling}),
            "FusionSolidEnvironment": FakeWorkspace({}),
        }

    @property
    def workspaces(self) -> FakeUI:
        return self

    def itemById(self, id: str) -> FakeWorkspace | None:
        return self.spaces.get(id)

    def messageBox(self, text: str, title: str = "", *_: object) -> object:
        self.boxes.append((title, text))
        return self.answers.pop(0) if self.answers else None

    def createProgressDialog(self) -> FakeProgress:
        self.progress.append(FakeProgress())
        return self.progress[-1]


# -- the world --------------------------------------------------------------------


@dataclass
class World:
    ui_module: ModuleType
    core: ModuleType
    bootstrap: ModuleType
    bootstrap_core: ModuleType
    ui: FakeUI
    folder: Path
    kit_root: Path
    recorded: list[str] = field(default_factory=list)
    state: str = "needed"
    run: Callable[..., object] = print
    """The fake ``bootstrap.run``; set by the fixture."""

    @property
    def yes(self) -> object:
        return sys.modules["adsk.core"].DialogResults.DialogYes

    @property
    def no(self) -> object:
        return sys.modules["adsk.core"].DialogResults.DialogNo

    def plan(self) -> Plan:
        c = self.bootstrap_core
        steps = (
            c.Step("download", ("uv",), "Downloading uv"),
            c.Step("sync", ("uv", "sync"), "Installing packages"),
        )
        log = self.kit_root / "runtime" / "bootstrap.log"
        return cast("Plan", c.Plan("0.2.0", self.kit_root, False, steps, log))

    def prepared(self, name: str) -> object:
        state = self.bootstrap_core.State(name, f"state is {name}.")
        plan = None if name == "unsupported" else self.plan()
        claude = self.kit_root.parent / "claude config" / "skills"
        codex = self.kit_root.parent / "home" / ".agents" / "skills"
        return self.bootstrap.Prepared(state, plan, claude, codex)

    def record(self, event: str, detail: str = "") -> None:
        self.recorded.append(f"{event}\n{detail}")

    def start(self) -> None:
        self.ui_module.start(self.folder, self.record)

    def session(self) -> SimpleNamespace:
        return cast(SimpleNamespace, self.ui_module._session)

    def join(self) -> None:
        worker = self.session().worker
        assert worker is not None
        worker.join(10)
        assert not worker.is_alive()

    def click(
        self, command_id: str, fill: Callable[[FakeCommand], None] | None = None
    ) -> FakeCommand:
        """What Fusion does for a toolbar click: commandCreated, then execute."""
        command = FakeCommand()
        definition = self.ui.commandDefinitions.items[command_id]
        definition.commandCreated.fire(SimpleNamespace(command=command))
        if fill is not None:
            fill(command)
        command.execute.fire(SimpleNamespace(command=command))
        return command


def _ok_run(world: World) -> Callable[..., object]:
    def run(plan: Plan, report: Callable[[str], None], log_path: Path) -> object:
        for action in plan.actions:
            report(action.say)
        return world.bootstrap.Result("ok", "set up.", log_path=log_path)

    return run


@contextlib.contextmanager
def kit_world(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ui: FakeUI | None = None
) -> Iterator[World]:
    """The add-in loaded over a fake Fusion UI, ``kit_ui`` not yet started."""
    with addin_package(monkeypatch, ADDIN_SOURCE) as package:
        adsk_core = sys.modules["adsk.core"]
        for name in ("CommandCreatedEventHandler", "CommandEventHandler"):
            setattr(adsk_core, name, type(name, (), {"__init__": lambda self: None}))
        adsk_core.StringValueCommandInput.cast = lambda value: value

        def load(name: str) -> ModuleType:
            return importlib.import_module(f"{package}.camkit_host.{name}")

        w = World(
            load("kit_ui"),
            load("kit_ui_core"),
            load("bootstrap"),
            load("bootstrap_core"),
            ui or FakeUI(),
            tmp_path / "ToolpathCAMKit",
            tmp_path / "kit",
        )
        w.run = _ok_run(w)
        application().userInterface = w.ui
        monkeypatch.setenv("CAMKIT_HOME", str(w.kit_root))
        monkeypatch.setattr(
            w.bootstrap, "prepare", lambda folder, root: w.prepared(w.state)
        )
        monkeypatch.setattr(w.bootstrap, "run", lambda *a: w.run(*a))
        try:
            yield w
        finally:
            w.ui_module.stop()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[World]:
    with kit_world(monkeypatch, tmp_path) as w:
        yield w


# -- the pure core ----------------------------------------------------------------


def test_each_state_gets_its_own_prompt_or_notice(world: World) -> None:
    core = world.core
    home = PurePosixPath("/home/me")
    folders = core.Folders(
        PurePosixPath("/k"), home / ".claude/skills", home / ".agents/skills"
    )

    def choose(name: str | None, **kw: bool) -> Choice:
        flags = {"declined": False, "again": False} | kw
        choice = core.choose(name, f"{name} message.", folders, **flags)
        return cast("Choice", choice)

    needed = choose("needed")
    assert needed.kind == "prompt" and needed.box.title == "Set up Toolpath CAM Kit?"
    body = needed.box.body
    assert (
        "It downloads the kit's own Python and packages once and uses about 300 MB "
        "of disk." in body
    )
    for folder in ("/k", "/home/me/.claude/skills", "/home/me/.agents/skills"):
        assert f"  {folder}\n" in body
    assert "Nothing is downloaded or written until you agree." in body
    upgrade = choose("upgrade")
    assert upgrade.box.title == "Update Toolpath CAM Kit?"
    assert upgrade.box.body.startswith("upgrade message.")
    assert choose("ready") is None
    assert choose("ready", again=True).kind == "notice"
    assert choose("needed", declined=True) is None
    assert choose("needed", declined=True, again=True).kind == "prompt"
    for name in ("other_copy", "folder_outdated", "unsupported", None):
        notice = choose(name)
        assert notice.kind == "notice" and notice.box.body == f"{name} message."
        assert choose(name, again=True) == notice
    # Claude Code's skills from the plugin: no Claude line.
    plugin = core.choose(
        "upgrade",
        "m.",
        replace(folders, claude_skills=None),
        declined=False,
        again=False,
    )
    assert ".claude" not in plugin.box.body
    assert "  /k\n  /home/me/.agents/skills\n\n" in plugin.box.body


def test_success_and_failure_texts(world: World) -> None:
    core = world.core
    success = core.success_box(False).body
    assert success.startswith("Toolpath CAM Kit is set up.")
    assert "Set API key" in success and "Claude Code and Codex" in success
    assert core.success_box(True).body.endswith(
        "- Claude Code gets its skills from the vibe-kit plugin (if you removed the "
        "plugin, run camkit install-skills); Codex skills are installed."
    )
    failure = core.failure_box("Installing packages", "It broke.", "/k/b.log").body
    assert "Setup failed at: Installing packages." in failure
    assert "It broke." in failure and "Log: /k/b.log" in failure
    assert failure.endswith(
        "Nothing was left half-installed; you can run setup again from the toolbar."
    )
    assert core.failure_box(None, "It broke.", None).body.startswith("Setup failed.")


def test_status_text_with_and_without_a_key(world: World) -> None:
    core = world.core
    root = PurePosixPath("/k")
    stored = core.status_box(
        "0.1.0", "set up.", root, "API key source: system keychain", 51234
    ).body
    assert "Add-in version: 0.1.0" in stored and "Kit folder: /k" in stored
    assert "API key source: system keychain" in stored and "51234" in stored
    unset = core.status_box("0.1.0", "not set up.", root, None, None).body
    assert "API key: unknown until the kit is set up." in unset
    assert "Bridge: not running." in unset


# -- the shell --------------------------------------------------------------------


def test_a_ready_kit_shows_nothing_and_adds_the_toolbar(world: World) -> None:
    world.state = "ready"
    world.start()
    assert world.ui.boxes == [] and world.ui.progress == []
    panels = list(world.ui.milling.panels.values())
    assert [p.name for p in panels] == ["Toolpath CAM Kit"]
    assert panels[0].commands == ["Status", "Set API key", "Run setup again"]


def test_not_now_starts_nothing_and_is_not_asked_again(world: World) -> None:
    world.ui.answers = [world.no]
    world.start()
    assert [title for title, _ in world.ui.boxes] == ["Set up Toolpath CAM Kit?"]
    body = world.ui.boxes[0][1]  # the folders prepare resolved
    assert f"  {world.kit_root.parent / 'claude config' / 'skills'}\n" in body
    assert world.ui.progress == [] and world.session().worker is None
    world.ui_module._offer(world.session(), again=False)
    assert len(world.ui.boxes) == 1
    world.ui.answers = [world.no]
    world.click(world.ui_module.constants.SETUP_COMMAND_ID)
    assert len(world.ui.boxes) == 2


def test_set_up_runs_and_reports_each_step_in_order(world: World) -> None:
    world.ui.answers = [world.yes]
    world.start()
    world.join()
    (progress,) = world.ui.progress
    assert progress.messages == ["Downloading uv", "Installing packages"]
    assert progress.values == [0, 1] and progress.hidden
    assert not progress.isCancelButtonShown
    assert world.ui.boxes[-1] == (
        "Toolpath CAM Kit",
        world.core.success_box(False).body,
    )
    assert world.recorded == []


def test_a_failed_setup_shows_the_step_message_and_log(world: World) -> None:
    def run(plan: Plan, report: Callable[[str], None], log_path: Path) -> object:
        report("Installing packages")
        return world.bootstrap.Result(
            "step_failed", "Installing packages failed (exit 3).", "sync", 3, log_path
        )

    world.run = run
    world.ui.answers = [world.yes]
    world.start()
    world.join()
    _, body = world.ui.boxes[-1]
    assert "Setup failed at: Installing packages." in body
    assert "Installing packages failed (exit 3)." in body
    assert str(world.kit_root / "runtime" / "bootstrap.log") in body
    assert "you can run setup again from the toolbar." in body


def test_the_success_box_names_where_claude_skills_come_from(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def from_plugin(*_: object) -> object:
        prepared = world.prepared("upgrade")
        return replace(prepared, claude_skills=None)  # type: ignore[type-var]

    monkeypatch.setattr(world.bootstrap, "prepare", from_plugin)
    world.ui.answers = [world.yes]
    world.start()
    world.join()
    assert world.ui.boxes[-1][1] == world.core.success_box(True).body


def test_a_newer_kit_is_a_notice_at_start_and_from_the_toolbar(world: World) -> None:
    world.state = "folder_outdated"
    world.start()
    world.click(world.ui_module.constants.SETUP_COMMAND_ID)
    notice = ("Toolpath CAM Kit", "state is folder_outdated.")
    assert world.ui.boxes == [notice, notice] and world.ui.progress == []


def test_a_second_setup_is_refused_while_one_runs(world: World) -> None:
    release = threading.Event()
    ok = _ok_run(world)

    def slow(*args: object) -> object:
        release.wait(10)
        return ok(*args)

    world.run = slow
    world.ui.answers = [world.yes]
    world.start()
    world.click(world.ui_module.constants.SETUP_COMMAND_ID)
    assert world.ui.boxes[-1][1] == world.core.ALREADY_RUNNING
    assert len(world.ui.progress) == 1
    release.set()
    world.join()
    assert world.ui.boxes[-1][1] == world.core.success_box(False).body


def test_a_failing_check_is_recorded_and_keeps_the_toolbar(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object) -> object:
        raise RuntimeError("prepare broke")

    monkeypatch.setattr(world.bootstrap, "prepare", broken)
    world.start()
    assert world.ui.milling.panels
    assert "kit ui setup check failed" in world.recorded[0]
    assert "prepare broke" in world.recorded[0]


def test_stop_removes_the_toolbar_and_drops_a_running_setup(world: World) -> None:
    release = threading.Event()
    ok = _ok_run(world)
    world.run = lambda *a: (release.wait(10), ok(*a))[1]
    world.ui.answers = [world.yes]
    world.start()
    worker = world.session().worker
    boxes = len(world.ui.boxes)
    world.ui_module.stop()
    assert world.ui.milling.panels == {} and world.ui.commandDefinitions.items == {}
    assert world.ui_module._handlers == [] and world.ui.progress[0].hidden
    application().unregisterCustomEvent.assert_called_with(
        world.ui_module.constants.SETUP_EVENT_ID
    )
    release.set()
    assert worker is not None
    worker.join(10)
    assert len(world.ui.boxes) == boxes and world.recorded == []


def test_the_key_goes_only_to_the_subprocess_input(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_run(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        calls.append((argv, kw))
        out = "API key source: system keychain\n" if "status" in argv else ""
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(world.ui_module.subprocess, "run", fake_run)
    world.state = "ready"
    world.start()
    constants = world.ui_module.constants

    def enter(command: FakeCommand) -> None:
        field = command.commandInputs.items["apiKey"]
        assert field.isPassword
        assert command.commandInputs.help == [world.core.KEY_HELP]
        field.value = KEY

    world.click(constants.KEY_COMMAND_ID, enter)
    world.click(constants.STATUS_COMMAND_ID)
    (set_argv, set_kw), (status_argv, _) = calls
    python = str(world.kit_root / "releases/0.2.0/venv/bin/python")
    assert set_argv == [python, "-I", "-m", "camkit.auth", "set", "--stdin"]
    assert set_kw["input"] == KEY + "\n"
    assert status_argv == [python, "-I", "-m", "camkit.auth", "status"]
    assert world.ui.boxes[0][1] == "Key stored."
    assert "API key source: system keychain" in world.ui.boxes[1][1]
    elsewhere = [
        repr(set_argv),
        repr({k: v for k, v in set_kw.items() if k != "input"}),
        repr(calls[1]),
        repr(world.ui.boxes),
        repr(application().mock_calls),
        *world.recorded,
    ]
    assert not [text for text in elsewhere if KEY in text]


def test_a_refused_key_and_an_unset_kit_say_why(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(argv: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        err = "error [invalid_api_key]: The API key contains spaces or controls.\n"
        return subprocess.CompletedProcess(argv, 2, "", err)

    monkeypatch.setattr(world.ui_module.subprocess, "run", refuse)
    world.state = "ready"
    world.start()
    key_id = world.ui_module.constants.KEY_COMMAND_ID
    world.click(
        key_id, lambda c: setattr(c.commandInputs.items["apiKey"], "value", "a b")
    )
    assert world.ui.boxes[-1][1] == (
        "The key was not stored: The API key contains spaces or controls."
    )
    world.state = "needed"
    command = world.click(key_id)
    assert world.ui.boxes[-1][1] == world.core.SETUP_FIRST
    assert command.commandInputs.items == {} and command.execute.handlers == []


# -- the entry file ---------------------------------------------------------------

_FAKE_LIFECYCLE = """
started = []
_running = None
def start():
    started.append("bridge")
    return True
def stop():
    started.clear()
"""

_BROKEN_UI = """
def start(folder, record):
    raise RuntimeError("the ui broke")
def stop():
    pass
"""


_UI = """
started = []
def start(folder, record):
    started.append("toolbar")
def stop():
    pass
"""

_DISCOVERY = """
from pathlib import Path
def kit_root():
    return Path("/nowhere")
"""


def _bootstrap(state: str | None) -> str:
    """A fake ``bootstrap`` whose ``prepare`` gives ``state`` (None: raises)."""
    if state is None:
        return "def prepare(folder, root):\n    raise RuntimeError('prepare broke')\n"
    return (
        "from types import SimpleNamespace as N\n"
        "class Prepared:\n    state = N(name=" + repr(state) + ")\n"
        "def prepare(folder, root):\n    return Prepared()\n"
    )


@contextlib.contextmanager
def _run_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host_files: dict[str, str]
) -> Iterator[Callable[[str], ModuleType]]:
    """Run the entry file over a fake host package; yields its module lookup."""
    monkeypatch.setenv("CAMKIT_HOME", str(tmp_path / "kit"))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    folder = tmp_path / "ToolpathCAMKit"
    host = folder / "camkit_host"
    host.mkdir(parents=True)
    (folder / "ToolpathCAMKit.py").write_bytes(
        (ADDIN_SOURCE / "ToolpathCAMKit.py").read_bytes()
    )
    (host / "__init__.py").write_text("")
    (host / "lifecycle.py").write_text(_FAKE_LIFECYCLE)
    for name, text in host_files.items():
        (host / f"{name}.py").parent.mkdir(exist_ok=True)
        (host / f"{name}.py").write_text(text)
    spec = importlib.util.spec_from_file_location(
        "ToolpathCAMKit", folder / "ToolpathCAMKit.py"
    )
    assert spec is not None and spec.loader is not None
    entry = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "ToolpathCAMKit", entry)
    spec.loader.exec_module(entry)
    private = "toolpath_camkit_addin"
    try:
        entry.run({})
        yield lambda name: sys.modules[f"{private}.camkit_host.{name}"]
    finally:
        for key in [k for k in sys.modules if k.split(".")[0] == private]:
            del sys.modules[key]


def test_a_broken_ui_never_stops_the_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _run_entry(tmp_path, monkeypatch, {"kit_ui": _BROKEN_UI}) as module:
        assert module("lifecycle").started == ["bridge"]
    log = (tmp_path / "kit" / "runtime" / "addin.log").read_text()
    assert "start ok" in log and "kit ui start failed" in log
    assert "the ui broke" in log


@pytest.mark.parametrize(
    ("state", "bridge"),
    [("other_copy", []), ("ready", ["bridge"]), (None, ["bridge"])],
)
def test_a_second_copy_starts_no_bridge_but_keeps_the_toolbar(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str | None,
    bridge: list[str],
) -> None:
    files = {"kit_ui": _UI, "discovery": _DISCOVERY, "bootstrap": _bootstrap(state)}
    with _run_entry(tmp_path, monkeypatch, files) as module:
        assert module("lifecycle").started == bridge
        assert module("kit_ui").started == ["toolbar"]


def test_command_and_panel_ids_are_ones_fusion_accepts() -> None:
    """Live 2026-12-02: Fusion refused a command id with a dot ("invalid id")."""
    text = (ADDIN_SOURCE / "camkit_host" / "constants.py").read_text(encoding="utf-8")
    pattern = r'^(?:PANEL|\w+_COMMAND|CHAT_PALETTE|CHAT_EVENT)_ID = "([^"]*)"$'
    ids = re.findall(pattern, text, flags=re.M)
    assert len(ids) == 7, ids
    assert all(re.fullmatch(r"[A-Za-z0-9_]+", i) for i in ids), ids
    # The panel's id in each workspace is built from PANEL_ID: no dot there either.
    shell = (ADDIN_SOURCE / "camkit_host" / "kit_ui.py").read_text(encoding="utf-8")
    assert 'f"{constants.PANEL_ID}_{workspace_id}"' in shell
    # The chat creates its command, palette and event only from these constants.
    chat = (ADDIN_SOURCE / "camkit_host" / "chat" / "chat_ui.py").read_text("utf-8")
    for name in ("CHAT_COMMAND_ID", "CHAT_PALETTE_ID", "CHAT_EVENT_ID"):
        assert f"constants.{name}" in chat, name
    assert not re.search(r'"ToolpathChat_', chat)
