"""The chat palette: each message runs the agent ``chat_core.command`` names,
its output streamed into the palette.

``chat_core`` builds the command line and parses the stream; this file is the
Fusion shell. The subprocess runs on a worker thread, which reaches Fusion only
through a custom event: Fusion's API must be called from its main thread. Every
palette handler returns at once, because the agent calls back into Fusion
through the kit's bridge, which needs the main thread free.

The Chat button sits first in the kit's own toolbar panel (``kit_ui``), shown
on the toolbar; this module owns its command definition.
"""

from __future__ import annotations

import collections
import contextlib
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

import adsk.cam
import adsk.core
import adsk.fusion

from .. import constants, discovery, kit_ui
from . import chat_core

Event = dict[str, Any]
Action = Callable[[dict[str, Any]], Event]

NAME = "Chat"
TOOLTIP = "Chat with an agent that runs the Toolpath CAM Kit"
# Resolved, so the files are found when Fusion loads the add-in through a symlink.
HERE = Path(os.path.realpath(__file__)).parent
RESOURCES = str(HERE / "resources")
PAGE = (HERE / "palette" / "index.html").as_uri()
# Turn events the palette repaints from; the others (problems) are not part of the
# conversation.
TRANSCRIPT_KINDS = {"user", "session", "text", "tool", "denied", "done", "error"}
# The transcript keeps only its last events: a repaint of a long conversation shows
# its end.
MAX_TRANSCRIPT = 400
# After its result, a process gets this long to exit on its own before it is
# terminated.
EXIT_GRACE_S = 5.0
# After Stop's SIGINT, the turn gets this long to end before SIGTERM; SIGKILL follows
# SIGTERM after KILL_S.
STOP_GRACE_S = 5.0
KILL_S = 2.0
# On Windows there are no process groups: every signal is terminate, but the last kill.
SIGNALS = {
    "int": signal.SIGINT,
    "term": signal.SIGTERM,
    "kill": getattr(signal, "SIGKILL", signal.SIGTERM),
}
NOT_SET_UP = (
    "Toolpath CAM Kit is not set up yet: run Toolpath CAM Kit > Run setup again."
)

# Fusion drops handlers nothing holds on to.
handlers: list[object] = []
# What `stop` undoes, in the order it was done.
_cleanups: list[Callable[[], object]] = []


def _not_recorded(event: str, detail: str) -> None:
    pass


_record: kit_ui.Record = _not_recorded
session_id: str | None = None
# Whether a turn is running: set by `send`, cleared when its `done` reaches the main
# thread.
running = False
current: Turn | None = None
transcript: list[Event] = []
# The number of the last event given to the palette or the transcript.
seq = 0
events: queue.Queue[Event] = queue.Queue()
# Whether `start` has run and `stop` not since: a stopped chat delivers nothing.
_started = False
# Held while a custom event is in flight, so only one is.
_busy = threading.Lock()
_pending = False  # a deliver request is in flight; guarded by _busy


class _Source[H](Protocol):
    def add(self, handler: H) -> bool: ...
    def remove(self, handler: H) -> bool: ...


def start(folder: Path, record: kit_ui.Record) -> None:
    """Register the update event, the Chat command and its button, and the
    selection and document listeners. Raises when a step fails; ``stop`` undoes
    what was done."""
    global _record, _started, session_id, running, current, seq, events
    stop()
    _record, _started = record, True
    session_id, running, current, seq, events = None, False, None, 0, queue.Queue()
    transcript.clear()
    app = adsk.core.Application.get()
    ui = app.userInterface
    event = app.registerCustomEvent(constants.CHAT_EVENT_ID)
    _cleanups.append(lambda: app.unregisterCustomEvent(constants.CHAT_EVENT_ID))
    listen(event, Deliver())
    old = ui.commandDefinitions.itemById(constants.CHAT_COMMAND_ID)
    if old is not None:
        old.deleteMe()
    cmd = ui.commandDefinitions.addButtonDefinition(
        constants.CHAT_COMMAND_ID, NAME, TOOLTIP, RESOURCES
    )
    _cleanups.append(cmd.deleteMe)
    created = CommandCreated()
    handlers.append(created)
    cmd.commandCreated.add(created)
    for control in kit_ui.add_promoted(cmd):
        _cleanups.append(control.deleteMe)
    listen(ui.activeSelectionChanged, SelectionChanged())
    listen(app.documentActivated, DocumentChanged())
    listen(app.documentClosed, DocumentChanged())


def stop() -> None:
    """End a running turn, then remove the palette, handlers, button, command and
    event. Each step is tried, a failure recorded."""
    global _started
    _started = False
    turn = current
    steps: list[Callable[[], object]] = [turn.shut_down] if turn else []
    steps.append(_delete_palette)
    steps += reversed(_cleanups)
    _cleanups.clear()
    for step in steps:
        try:
            step()
        except Exception:
            _record("chat stop step failed", traceback.format_exc())
    handlers.clear()


def listen[H](event: _Source[H], handler: H) -> None:
    event.add(handler)
    handlers.append(handler)
    _cleanups.append(lambda: event.remove(handler))


def _ui() -> adsk.core.UserInterface:
    return adsk.core.Application.get().userInterface


def _delete_palette() -> None:
    palette = _ui().palettes.itemById(constants.CHAT_PALETTE_ID)
    if palette:
        palette.deleteMe()


def _settings() -> tuple[chat_core.Settings, chat_core.KitPaths | None]:
    """The chat settings and the kit's paths, read afresh on every call."""
    root = discovery.kit_root()
    return chat_core.load_settings(root, Path.home()), chat_core.kit_paths(
        root, sys.platform
    )


# --- the palette ----------------------------------------------------------------


class CommandCreated(adsk.core.CommandCreatedEventHandler):
    def notify(self, args: adsk.core.CommandCreatedEventArgs) -> None:
        # Every click makes the command anew, and it goes with its handlers; this
        # one stays.
        args.command.execute.add(SHOW_PALETTE)


class ShowPalette(adsk.core.CommandEventHandler):
    def notify(self, args: adsk.core.CommandEventArgs) -> None:
        try:
            ui = _ui()
            palette = ui.palettes.itemById(constants.CHAT_PALETTE_ID)
            if palette is None:
                palette = ui.palettes.add(
                    constants.CHAT_PALETTE_ID,
                    "Toolpath Chat",
                    PAGE,
                    True,
                    True,
                    True,
                    380,
                    640,
                    True,
                )
                palette.dockingState = (
                    adsk.core.PaletteDockingStates.PaletteDockStateRight
                )
                listen(palette.incomingFromHTML, FromPage())
                palette.isVisible = True
                return
            palette.isVisible = True
            # Events that came while it was hidden went only to the transcript.
            palette.sendInfoToHTML("repaint", "")
        except Exception:
            _ui().messageBox(f"Toolpath Chat:\n{traceback.format_exc()}")


SHOW_PALETTE = ShowPalette()


def visible_palette() -> adsk.core.Palette | None:
    palette = _ui().palettes.itemById(constants.CHAT_PALETTE_ID)
    return palette if palette and palette.isVisible else None


class FromPage(adsk.core.HTMLEventHandler):
    def notify(self, args: adsk.core.HTMLEventArgs) -> None:
        action = ACTIONS.get(args.action)
        if action is None:
            # Fusion's own messages, as the answer to `sendInfoToHTML`, arrive here too.
            return
        try:
            reply = action(json.loads(args.data or "{}")) or {}
        except Exception:
            reply = {"error": traceback.format_exc()}
        args.returnData = json.dumps(reply)


class Deliver(adsk.core.CustomEventHandler):
    """On the main thread: the worker threads' events, numbered, to the transcript
    and the palette."""

    def notify(self, args: adsk.core.CustomEventArgs) -> None:
        global running, session_id
        try:
            batch = []
            while not events.empty():
                event = number(events.get_nowait())
                if event["kind"] == "session" and event.get("id"):
                    session_id = event["id"]
                if event["kind"] == "done":
                    running = False
                if event["kind"] in TRANSCRIPT_KINDS:
                    remember(event)
                batch.append(event)
            palette = visible_palette()
            if batch and palette:
                palette.sendInfoToHTML("events", json.dumps(batch))
        finally:
            _clear_pending()
            # An event queued after the drain found one still in flight: fire again
            # for it, from a timer so this handler is not re-entered.
            if not events.empty():
                later(0.05, fire)


def number(event: Event) -> Event:
    """`event` with the next sequence number, by which the page tells pushed events
    it has from new."""
    global seq
    seq += 1
    return {**event, "seq": seq}


def remember(event: Event) -> None:
    """Into the transcript, text deltas joined so a repaint replays few events, and
    only the last MAX_TRANSCRIPT events kept."""
    if event["kind"] == "text" and transcript and transcript[-1]["kind"] == "text":
        transcript[-1] = {**event, "delta": transcript[-1]["delta"] + event["delta"]}
    else:
        transcript.append(event)
    del transcript[:-MAX_TRANSCRIPT]


def post(batch: list[Event]) -> None:
    """From any thread: queue events for the main thread."""
    for event in batch:
        events.put(event)
    fire()


def _clear_pending() -> None:
    global _pending
    with _busy:
        _pending = False


def fire() -> None:
    """Ask the main thread to deliver, unless a request is already in flight.

    `_pending` is a flag under a lock, not a lock held across threads: clearing it
    twice is harmless.
    """
    global _pending
    with _busy:
        if _pending:
            return
        _pending = True
    try:
        fired = bool(
            adsk.core.Application.get().fireCustomEvent(constants.CHAT_EVENT_ID, "")
        )
    except Exception:
        fired = False
    if not fired:
        _clear_pending()
        # Nothing was delivered: try again shortly, so queued events are not
        # stranded; not once the chat is stopped, when nothing will deliver them.
        if _started and not events.empty():
            later(0.5, fire)


class SelectionChanged(adsk.core.ActiveSelectionEventHandler):
    def notify(self, args: adsk.core.ActiveSelectionEventArgs) -> None:
        push_context()


class DocumentChanged(adsk.core.DocumentEventHandler):
    def notify(self, args: adsk.core.DocumentEventArgs) -> None:
        push_context()


def push_context() -> None:
    palette = visible_palette()
    if palette:
        palette.sendInfoToHTML("context", json.dumps(chat_core.chips(fusion_context())))


def theme() -> str:
    dark = (
        adsk.core.UserInterfaceThemes.DarkBlueUserInterfaceTheme,
        adsk.core.UserInterfaceThemes.DarkGrayUserInterfaceTheme,
    )
    app = adsk.core.Application.get()
    active = app.preferences.generalPreferences.activeUserInterfaceTheme
    return "dark" if active in dark else "light"


# --- Fusion's state, read on the main thread --------------------------------------


SURFACES = {
    adsk.core.SurfaceTypes.PlaneSurfaceType: "plane",
    adsk.core.SurfaceTypes.CylinderSurfaceType: "cylinder",
    adsk.core.SurfaceTypes.ConeSurfaceType: "cone",
    adsk.core.SurfaceTypes.SphereSurfaceType: "sphere",
    adsk.core.SurfaceTypes.TorusSurfaceType: "torus",
    adsk.core.SurfaceTypes.EllipticalCylinderSurfaceType: "elliptical cylinder",
    adsk.core.SurfaceTypes.EllipticalConeSurfaceType: "elliptical cone",
    adsk.core.SurfaceTypes.NurbsSurfaceType: "freeform",
}


def mm(point: adsk.core.Point3D) -> list[float]:
    # Fusion's internal length unit is the centimetre.
    return [round(point.x * 10, 4), round(point.y * 10, 4), round(point.z * 10, 4)]


def describe(entity: adsk.core.Base) -> Event:
    try:
        face = adsk.fusion.BRepFace.cast(entity)
        if face:
            _, normal = face.evaluator.getNormalAtPoint(face.pointOnFace)
            box = face.boundingBox
            return {
                "type": "face",
                "surface": SURFACES.get(face.geometry.surfaceType, "other"),
                "area_mm2": round(face.area * 100, 4),
                "normal": [round(normal.x, 6), round(normal.y, 6), round(normal.z, 6)],
                "centroid_mm": mm(face.centroid),
                "bbox_mm": [mm(box.minPoint), mm(box.maxPoint)],
                "body": face.body.name,
            }
        mesh = adsk.fusion.MeshBody.cast(entity)
        if mesh:
            return {"type": "mesh body", "name": mesh.name}
        operation = adsk.cam.Operation.cast(entity)
        if operation:
            return {
                "type": "operation",
                "name": operation.name,
                "strategy": operation.strategy,
            }
        setup = adsk.cam.Setup.cast(entity)
        if setup:
            return {"type": "setup", "name": setup.name}
    except Exception:
        pass
    return {"type": entity.objectType}


def fusion_context() -> Event:
    """The active document, workspace, units and selection, as
    `chat_core.with_context` takes them: only the entities it describes are read,
    and the count of all."""
    try:
        app = adsk.core.Application.get()
        ui = app.userInterface
        doc = app.activeDocument
        if doc is None:
            return {}
        design = adsk.fusion.Design.cast(
            doc.products.itemByProductType("DesignProductType")
        )
        workspace = ui.activeWorkspace
        selections = ui.activeSelections
        shown = min(selections.count, chat_core.MAX_ENTITIES)
        return {
            "document": doc.name,
            "workspace": workspace.name if workspace else None,
            "units": design.unitsManager.defaultLengthUnits if design else None,
            "selection": [describe(selections.item(i).entity) for i in range(shown)],
            "selection_count": selections.count,
        }
    except Exception:
        return {}


# --- actions --------------------------------------------------------------------


def ready(data: dict[str, Any]) -> Event:
    settings, kit = _settings()
    return {
        "theme": theme(),
        "transcript": transcript,
        "seq": seq,
        "problems": chat_core.problems(settings, kit),
        "chips": chat_core.chips(fusion_context()),
        "running": running,
    }


def send(data: dict[str, Any]) -> Event:
    global running, current
    if running:
        return {"error": "busy"}
    text = str(data.get("text", "")).strip()
    if not text:
        return {}
    settings, kit = _settings()
    lines = chat_core.problems(settings, kit)
    if lines or kit is None:
        return {"error": "\n".join(lines) or NOT_SET_UP}
    message = chat_core.with_context(text, fusion_context())
    turn = Turn(
        chat_core.command(settings, kit, session_id),
        chat_core.environment(settings, os.environ),
        str(settings.workdir),
        message,
    )
    threading.Thread(target=turn.run, daemon=True).start()
    # Set only now that nothing above can fail; the turn's `done` reaches Deliver
    # after this handler returns, both being on the main thread.
    current = turn
    running = True
    remember(number({"kind": "user", "text": text}))
    return {"seq": seq}


def stop_turn(data: dict[str, Any]) -> Event:
    if running and current:
        current.stop()
    return {}


def new(data: dict[str, Any]) -> Event:
    global session_id
    if running:
        return {"error": "busy"}
    session_id = None
    transcript.clear()
    return {}


def chips(data: dict[str, Any]) -> Event:
    return {"chips": chat_core.chips(fusion_context())}


ACTIONS: dict[str, Action] = {
    "ready": ready,
    "send": send,
    "stop": stop_turn,
    "new": new,
    "context": chips,
}


# --- the turn, on worker and timer threads: no adsk here but fireCustomEvent -------


def later(seconds: float, action: Callable[[], object]) -> None:
    timer = threading.Timer(seconds, action)
    timer.daemon = True
    timer.start()


class Turn:
    """One agent run. It posts exactly one `done`: at its first result, when the
    process ends without one, when Stop has killed it, or when anything fails."""

    def __init__(
        self, command: list[str], env: dict[str, str], workdir: str, message: str
    ) -> None:
        self.command, self.env, self.workdir = command, env, workdir
        self.message = message
        self.lock = threading.Lock()
        # Set while the process runs; None again once `wait` has reaped it.
        self.process: subprocess.Popen[str] | None = None
        self.stops = 0
        self.shut = False  # the add-in stopped
        self.finished = False
        self.tail: collections.deque[str] = collections.deque(maxlen=20)

    def end(self, batch: list[Event]) -> None:
        """Post `batch`, which holds the turn's `done`, unless one was posted already."""
        with self.lock:
            if self.finished or not batch:
                return
            self.finished = True
        post(batch)

    def failed(self, error: str) -> list[Event]:
        return [
            {
                "kind": "done",
                "ok": False,
                "cost": None,
                "seconds": None,
                "turns": None,
                "error": error,
            }
        ]

    def run(self) -> None:
        try:
            self._run()
        except Exception as e:
            self.end(self.failed(f"The turn failed: {e}"))
        finally:
            self.end(self.failed("The turn ended."))

    def stopped(self) -> bool:
        with self.lock:
            return bool(self.stops) or self.shut

    def _run(self) -> None:
        os.makedirs(self.workdir, exist_ok=True)
        if self.stopped():
            self.end(self.failed("Stopped."))
            return
        try:
            proc = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                cwd=self.workdir,
                env=self.env,
                # Its own process group, so Stop reaches whatever it started too.
                start_new_session=os.name != "nt",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as e:
            self.end(self.failed(f"Could not start the agent: {e}"))
            return
        with self.lock:
            self.process = proc
        # A stop that came while it started: it never gets the message.
        if self.stopped():
            self.send_signal("kill")
            self.reap(proc)
            self.end(self.failed("Stopped."))
            return
        stdin, stdout, stderr = proc.stdin, proc.stdout, proc.stderr
        assert stdin is not None and stdout is not None and stderr is not None
        # Drained so a full stderr pipe cannot stall the process.
        drain = threading.Thread(target=self.tail.extend, args=(stderr,), daemon=True)
        drain.start()
        try:
            stdin.write(self.message)
            stdin.close()
        except OSError:
            pass
        parser = chat_core.StreamParser()
        for line in stdout:
            try:
                batch = parser.feed(line)
            except Exception as e:
                message = f"Could not read a line of the agent's output: {e}"
                batch = [{"kind": "error", "message": message}]
            if not self.finished:
                post([e for e in batch if e["kind"] != "done"])
            done = [e for e in batch if e["kind"] == "done"]
            if done:
                for event in done:
                    if not event["ok"] and self.tail:
                        event["stderr"] = "".join(self.tail).strip()[-1500:]
                self.end(done)
                later(EXIT_GRACE_S, self.terminate)
        code = self.reap(proc)
        drain.join(timeout=5)
        tail = "".join(self.tail).strip()[-1500:]
        stopped = self.stops and not parser.saw_result
        self.end(self.failed("Stopped.") if stopped else parser.finish(code, tail))

    def reap(self, proc: subprocess.Popen[str]) -> int:
        """Wait for `proc`, then forget it: a reaped process is never signalled."""
        code = proc.wait()
        with self.lock:
            self.process = None
        return code

    # --- stopping: SIGINT, then SIGTERM, then SIGKILL, to the whole process group

    def send_signal(self, name: str) -> None:
        """To a live process not yet reaped, else nothing."""
        proc = self.process
        if proc is None or proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                proc.kill() if name == "kill" else proc.terminate()
            else:
                os.killpg(proc.pid, SIGNALS[name])
        except OSError:
            pass

    def stop(self) -> None:
        """Stop pressed (main thread): SIGINT first, harder on a second press or
        when it does not end."""
        with self.lock:
            self.stops += 1
            stops = self.stops
            started = self.process is not None
        if started:  # Otherwise `_run` applies it once the process exists.
            self.signal_stop(stops)

    def signal_stop(self, stops: int) -> None:
        if stops == 1:
            self.send_signal("int")
            later(STOP_GRACE_S, lambda: None if self.finished else self.escalate())
        else:
            self.escalate()

    def escalate(self) -> None:
        self.terminate()
        later(KILL_S, lambda: self.end(self.failed("Stopped.")))

    def terminate(self) -> None:
        self.send_signal("term")
        later(KILL_S, lambda: self.send_signal("kill"))

    def shut_down(self) -> None:
        """The add-in stops: the whole group goes, after one short bounded wait; a
        process not started yet never starts."""
        with self.lock:
            self.shut = True
            proc = self.process
        if proc is None:
            return
        self.send_signal("term")
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=KILL_S)
        self.send_signal("kill")
