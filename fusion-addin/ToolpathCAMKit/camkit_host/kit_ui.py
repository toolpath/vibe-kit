"""The add-in's own UI: the first-start prompt, setup progress and result, and
the Toolpath CAM Kit toolbar panel (Status, Set API key, Run setup again, and
the Chat button ``chat.chat_ui`` places first with ``add_promoted``).

A thin shell over ``kit_ui_core`` (the words and choices) and ``bootstrap``
(setup). Every ``adsk`` UI call runs on Fusion's main thread: in ``start``, in
command handlers and in the setup event handler. The setup worker thread only
fires ``constants.SETUP_EVENT_ID`` with a JSON payload; a payload from a setup
this session did not start (the add-in was stopped or reloaded) is dropped.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import subprocess
import threading
import traceback
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import adsk.core

from . import bootstrap, constants, discovery, lifecycle
from . import kit_ui_core as core
from .bootstrap_core import Plan

Record = Callable[[str, str], None]

_WORKSPACES = (
    ("CAMEnvironment", "MillingTab"),
    ("FusionSolidEnvironment", "SolidTab"),
)
_COMMANDS = (
    (
        constants.STATUS_COMMAND_ID,
        "Status",
        "Show the kit's install state, API key status and bridge.",
    ),
    (constants.KEY_COMMAND_ID, "Set API key", "Store your Toolpath API key."),
    (
        constants.SETUP_COMMAND_ID,
        "Run setup again",
        "Check the kit and set it up or update it.",
    ),
)
_KEY_INPUT = "apiKey"
_AUTH_TIMEOUT_S = 15.0

_handlers: list[object] = []
"""Every handler handed to Fusion, so none is garbage collected."""


@dataclass(slots=True)
class _Session:
    folder: Path
    record: Record
    panels: list[adsk.core.ToolbarPanel] = field(default_factory=list)
    definitions: list[adsk.core.CommandDefinition] = field(default_factory=list)
    declined: bool = False
    """The user chose "Not now"; not asked again at start this session."""
    token: str | None = None
    """The running setup's id; None when no setup runs."""
    worker: threading.Thread | None = None
    progress: adsk.core.ProgressDialog | None = None
    step: str | None = None
    """The words of the last step the running setup reported."""
    reported: int = 0
    skills_from_plugin: bool = False
    """The running setup writes no Claude Code skills (the plugin has them)."""


_session: _Session | None = None


def start(folder: Path, record: Record) -> None:
    """Register the setup event and the toolbar, then offer setup if needed."""
    global _session
    stop()
    app = adsk.core.Application.get()
    session = _Session(folder, record)
    _session = session
    app.registerCustomEvent(constants.SETUP_EVENT_ID).add(_keep(_SetupEvents()))
    _safely("toolbar not added", lambda: _add_toolbar(app.userInterface, session))
    _safely("setup check failed", lambda: _offer(session, again=False))


def stop() -> None:
    """Remove the toolbar, handlers and event. A running setup is left to
    finish; its results are dropped."""
    global _session
    session, _session = _session, None
    if session is None:
        return
    app = adsk.core.Application.get()
    cleanups: list[Callable[[], object]] = [
        lambda: app.unregisterCustomEvent(constants.SETUP_EVENT_ID)
    ]
    if session.progress is not None:
        cleanups.append(session.progress.hide)
    cleanups += [panel.deleteMe for panel in session.panels]
    cleanups += [definition.deleteMe for definition in session.definitions]
    for cleanup in cleanups:
        try:
            cleanup()
        except Exception:
            session.record("kit ui stop step failed", traceback.format_exc())
    _handlers.clear()


# -- handlers -----------------------------------------------------------------------


def _keep[H](handler: H) -> H:
    _handlers.append(handler)
    return handler


def _safely(what: str, action: Callable[[], None]) -> None:
    """Run ``action``; record a failure in the add-in log instead of raising."""
    session = _session
    try:
        action()
    except Exception:
        if session is not None:
            session.record(f"kit ui {what}", traceback.format_exc())


class _SetupEvents(adsk.core.CustomEventHandler):
    def notify(self, args: adsk.core.CustomEventArgs) -> None:
        _safely("setup event failed", lambda: _on_setup_event(args.additionalInfo))


class _Created(adsk.core.CommandCreatedEventHandler):
    def __init__(self, command_id: str) -> None:
        super().__init__()
        self.command_id = command_id

    def notify(self, args: adsk.core.CommandCreatedEventArgs) -> None:
        _safely(
            f"{self.command_id} failed", lambda: _created(self.command_id, args.command)
        )


class _Execute(adsk.core.CommandEventHandler):
    def __init__(self, action: Callable[[adsk.core.Command], None]) -> None:
        super().__init__()
        self.action = action

    def notify(self, args: adsk.core.CommandEventArgs) -> None:
        _safely("command failed", lambda: self.action(args.command))


def _ui() -> adsk.core.UserInterface:
    return adsk.core.Application.get().userInterface


def _tell(box: core.Box) -> None:
    _ui().messageBox(box.body, box.title)


# -- toolbar --------------------------------------------------------------------------


def _add_toolbar(ui: adsk.core.UserInterface, session: _Session) -> None:
    for command_id, name, tooltip in _COMMANDS:
        old = ui.commandDefinitions.itemById(command_id)
        if old is not None:
            old.deleteMe()
        definition = ui.commandDefinitions.addButtonDefinition(
            command_id, name, tooltip
        )
        definition.commandCreated.add(_keep(_Created(command_id)))
        session.definitions.append(definition)
    for workspace_id, tab_id in _WORKSPACES:
        _safely(
            f"toolbar in {workspace_id} failed",
            functools.partial(_add_panel, ui, session, workspace_id, tab_id),
        )


def _add_panel(
    ui: adsk.core.UserInterface, session: _Session, workspace_id: str, tab_id: str
) -> None:
    workspace = ui.workspaces.itemById(workspace_id)
    tab = workspace.toolbarTabs.itemById(tab_id) if workspace is not None else None
    if tab is None:
        return
    panel_id = f"{constants.PANEL_ID}_{workspace_id}"
    old = tab.toolbarPanels.itemById(panel_id)
    if old is not None:
        old.deleteMe()
    panel = tab.toolbarPanels.add(panel_id, core.TITLE)
    session.panels.append(panel)
    for definition in session.definitions:
        panel.controls.addCommand(definition)


def add_promoted(
    definition: adsk.core.CommandDefinition,
) -> list[adsk.core.ToolbarControl]:
    """Put ``definition`` first in the kit's panel in each workspace, shown on
    the toolbar (the others stay in the panel's drop-down). Returns the
    controls added; a workspace that fails is recorded and skipped."""
    session = _session
    controls: list[adsk.core.ToolbarControl] = []

    def add(panel: adsk.core.ToolbarPanel) -> None:
        control = panel.controls.addCommand(
            definition, constants.STATUS_COMMAND_ID, True
        )
        control.isPromoted = True
        control.isPromotedByDefault = True
        controls.append(control)

    for panel in session.panels if session is not None else []:
        _safely(f"{definition.id} in {panel.id} failed", functools.partial(add, panel))
    return controls


def _created(command_id: str, command: adsk.core.Command) -> None:
    session = _session
    if session is None:
        return
    if command_id == constants.STATUS_COMMAND_ID:
        command.execute.add(_keep(_Execute(lambda _: _show_status(session))))
    elif command_id == constants.SETUP_COMMAND_ID:
        command.execute.add(_keep(_Execute(lambda _: _offer(session, again=True))))
    elif command_id == constants.KEY_COMMAND_ID:
        plan = _ready_plan(_prepare(session))
        if plan is None:
            _ui().messageBox(core.SETUP_FIRST, core.TITLE)
            return
        inputs = command.commandInputs
        inputs.addStringValueInput(_KEY_INPUT, "API key").isPassword = True
        inputs.addTextBoxCommandInput("help", "", core.KEY_HELP, 2, True)
        command.execute.add(_keep(_Execute(lambda c: _store_key(c, plan))))


# -- setup ------------------------------------------------------------------------


def _prepare(session: _Session) -> bootstrap.Prepared | bootstrap.Result:
    return bootstrap.prepare(session.folder, discovery.kit_root())


def _ready_plan(outcome: bootstrap.Prepared | bootstrap.Result) -> Plan | None:
    if isinstance(outcome, bootstrap.Prepared) and outcome.state.name == "ready":
        return outcome.plan
    return None


def _offer(session: _Session, *, again: bool) -> None:
    """Decide from ``prepare`` what to show; start setup when the user agrees."""
    if session.token is not None:
        _ui().messageBox(core.ALREADY_RUNNING, core.TITLE)
        return
    outcome = _prepare(session)
    folders = None
    if isinstance(outcome, bootstrap.Prepared):
        name, message, plan = outcome.state.name, outcome.state.message, outcome.plan
        if plan is not None:
            folders = core.Folders(
                plan.kit_root, outcome.claude_skills, outcome.codex_skills
            )
    else:
        log = f"\n\nLog: {outcome.log_path}" if outcome.log_path else ""
        name, message, plan = None, outcome.message + log, None
    choice = core.choose(name, message, folders, declined=session.declined, again=again)
    if choice is None:
        return
    if choice.kind == "notice" or plan is None:
        _tell(choice.box)
        return
    answer = _ui().messageBox(
        choice.box.body,
        choice.box.title,
        adsk.core.MessageBoxButtonTypes.YesNoButtonType,
        adsk.core.MessageBoxIconTypes.QuestionIconType,
    )
    if answer != adsk.core.DialogResults.DialogYes:
        session.declined = True
        return
    session.skills_from_plugin = folders is not None and folders.claude_skills is None
    _begin(session, plan)


def _begin(session: _Session, plan: Plan) -> None:
    app = adsk.core.Application.get()
    session.token, session.step, session.reported = uuid.uuid4().hex, None, 0
    progress = app.userInterface.createProgressDialog()
    progress.isCancelButtonShown = False
    progress.show(core.PROGRESS_TITLE, "Starting", 0, len(plan.actions))
    session.progress = progress
    session.worker = threading.Thread(
        target=_work,
        args=(app, plan, session.token),
        name="camkit-setup",
        daemon=True,
    )
    session.worker.start()


def _work(app: adsk.core.Application, plan: Plan, token: str) -> None:
    """The worker thread: run setup, hand each step and the result to the
    main thread. Calls no ``adsk`` UI."""

    def post(payload: dict[str, object]) -> None:
        # Raises when the add-in was stopped and nobody is listening.
        with contextlib.suppress(Exception):
            app.fireCustomEvent(
                constants.SETUP_EVENT_ID, json.dumps({"token": token, **payload})
            )

    try:
        result = bootstrap.run(
            plan, lambda say: post({"say": say}), Path(plan.log_path)
        )
        log = result.log_path
        done = {"ok": result.ok, "message": result.message, "log": log and str(log)}
    except Exception as e:
        done = {
            "ok": False,
            "message": f"Setup stopped unexpectedly: {e}",
            "log": str(plan.log_path),
        }
    post({"done": done})


def _on_setup_event(info: str) -> None:
    session = _session
    payload = json.loads(info)
    if session is None or payload.get("token") != session.token:
        return
    say, done = payload.get("say"), payload.get("done")
    if isinstance(say, str):
        session.step = say
        if session.progress is not None:
            session.progress.message = say
            session.progress.progressValue = session.reported
        session.reported += 1
    elif isinstance(done, dict):
        session.token = None
        if session.progress is not None:
            session.progress.hide()
            session.progress = None
        log = done.get("log")
        _tell(
            core.success_box(session.skills_from_plugin)
            if done.get("ok") is True
            else core.failure_box(
                session.step,
                str(done.get("message")),
                log if isinstance(log, str) else None,
            )
        )


# -- status and key ---------------------------------------------------------------


def _auth(plan: Plan, *args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(plan.python), "-I", "-m", "camkit.auth", *args],
        input=stdin,
        text=True,
        capture_output=True,
        env=plan.environment(os.environ),
        timeout=_AUTH_TIMEOUT_S,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _last_line(text: str) -> str:
    lines = text.strip().splitlines()
    return lines[-1] if lines else ""


def _show_status(session: _Session) -> None:
    outcome = _prepare(session)
    state = (
        outcome.state.message
        if isinstance(outcome, bootstrap.Prepared)
        else outcome.message
    )
    plan = _ready_plan(outcome)
    key_line = None
    if plan is not None:
        try:
            proc = _auth(plan, "status")
            key_line = core.key_status_line(
                proc.returncode, _last_line(proc.stdout), _last_line(proc.stderr)
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            key_line = core.key_status_line(None, "", str(e))
    _tell(
        core.status_box(
            constants.ADDIN_VERSION, state, discovery.kit_root(), key_line, _port()
        )
    )


def _port() -> int | None:
    running = lifecycle._running
    address = getattr(running.http_server, "server_address", None) if running else None
    return int(address[1]) if isinstance(address, tuple) else None


def _store_key(command: adsk.core.Command, plan: Plan) -> None:
    """Hand the dialog's key to ``camkit.auth set --stdin``; the key is read
    from the input straight into the subprocess and kept nowhere else."""
    key_input = adsk.core.StringValueCommandInput.cast(
        command.commandInputs.itemById(_KEY_INPUT)
    )
    if key_input is None:
        return
    try:
        proc = _auth(plan, "set", "--stdin", stdin=key_input.value + "\n")
        sentence = (
            core.KEY_STORED
            if proc.returncode == 0
            else core.key_failed(_last_line(proc.stderr))
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        sentence = core.key_failed(str(e))
    _ui().messageBox(sentence, core.TITLE)
