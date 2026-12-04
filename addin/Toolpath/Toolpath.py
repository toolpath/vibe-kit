"""Fusion add-in: Toolpath Chat. A palette in which each message runs one agent turn headless
(`claude -p` with the vibe kit as a plugin, `codex exec`, or the Bedrock agent), its output
streamed into the palette, and a settings screen in the same palette.

`chat_core` builds the command line and parses the stream; this file is the Fusion shell. The
subprocess runs on a worker thread, which reaches Fusion only through a custom event: Fusion's API
must be called from its main thread. Every palette handler returns at once, because the agent
calls back into Fusion through the kit's `fusion_transport`, whose servers need the main thread
free; for the same reason this file calls `fusion_transport` only from worker threads.
"""

from __future__ import annotations

import collections
import dataclasses
import json
import os
import pathlib
import queue
import signal
import subprocess
import sys
import threading
import traceback
from collections.abc import Callable
from typing import Any

import adsk.cam
import adsk.core
import adsk.fusion

# Restarting the add-in runs this file again but keeps the modules it imported, so drop them.
for name in [m for m in sys.modules if m.startswith(f"{__name__}.")]:
    del sys.modules[name]

from . import chat_core  # noqa: E402

CMD_ID = "ToolpathChat_palette"
PALETTE_ID = "ToolpathChat_palette"
EVENT_ID = "ToolpathChat_update"
PANEL_IDS = ["SolidScriptsAddinsPanel", "CAMScriptsAddinsPanel"]
# A panel of its own, its button shown on the toolbar, in each workspace a plan is worked in:
# (workspace, tab, the panel's id, the panel it follows).
TOOLBAR_PANELS = [
    ("CAMEnvironment", "MillingTab", "ToolpathChat_panel", "CAMAutomatePanel"),
    ("FusionSolidEnvironment", "SolidTab", "ToolpathChat_panel_design", "SelectPanel"),
]
# Resolved, so the kit is found from the repo when Fusion loads the add-in through a symlink.
HERE = os.path.dirname(os.path.realpath(__file__))
RESOURCES = os.path.join(HERE, "resources")
HOME = os.path.expanduser("~")
SETTINGS = chat_core.settings_path(HOME)
PAGE = pathlib.Path(HERE, "palette", "index.html").as_uri()
# Turn events the palette repaints from; the others (problems) are not part of the conversation.
TRANSCRIPT_KINDS = {"user", "session", "text", "tool", "denied", "done", "error"}
# The transcript keeps only its last events: a repaint of a long conversation shows its end.
MAX_TRANSCRIPT = 400
# After its result, a process gets this long to exit on its own before it is terminated.
EXIT_GRACE_S = 5.0
# After Stop's SIGINT, the turn gets this long to end before SIGTERM; SIGKILL follows SIGTERM after KILL_S.
STOP_GRACE_S = 5.0
KILL_S = 2.0
STOP_FIRST = "Stop the running turn before changing settings."
# On Windows there are no process groups: every signal is terminate, but the last kill.
SIGNALS = {"int": signal.SIGINT, "term": signal.SIGTERM, "kill": getattr(signal, "SIGKILL", signal.SIGTERM)}

app = adsk.core.Application.get()
ui = app.userInterface
# Fusion drops handlers nothing holds on to; each with the event it is on, to remove on stop.
handlers = []
session_id: str | None = None
# The agent `session_id` belongs to: another agent starts a conversation of its own.
session_backend: str | None = None
# The settings file's own `kit_root`, kept there even when another kit is used in its place.
asked_kit: str | None = None
# Whether a turn is running: set by `send`, cleared when its `done` reaches the main thread.
running = False
current: Turn | None = None
transcript: list[dict[str, Any]] = []
# The number of the last event given to the palette or the transcript.
seq = 0
events: queue.Queue[dict[str, Any]] = queue.Queue()
# Held while a custom event is in flight, so only one is.
_busy = threading.Lock()
_pending = False  # a deliver request is in flight; guarded by _busy


def run(context):
    try:
        listen(app.registerCustomEvent(EVENT_ID), Deliver())
        cmd = ui.commandDefinitions.itemById(CMD_ID) or ui.commandDefinitions.addButtonDefinition(
            CMD_ID, "Toolpath Chat", "Chat with an agent that runs the Toolpath vibe kit", RESOURCES
        )
        listen(cmd.commandCreated, CommandCreated())
        for panel_id in PANEL_IDS:
            panel = ui.allToolbarPanels.itemById(panel_id)
            if panel and not panel.controls.itemById(CMD_ID):
                panel.controls.addCommand(cmd)
        for workspace_id, tab_id, panel_id, after in TOOLBAR_PANELS:
            tab = ui.workspaces.itemById(workspace_id).toolbarTabs.itemById(tab_id)
            panel = tab.toolbarPanels.itemById(panel_id) or tab.toolbarPanels.add(panel_id, "Toolpath Chat", after, False)
            control = panel.controls.itemById(CMD_ID) or panel.controls.addCommand(cmd)
            control.isPromoted = True
            control.isPromotedByDefault = True
        listen(ui.activeSelectionChanged, SelectionChanged())
        listen(app.documentActivated, DocumentChanged())
        listen(app.documentClosed, DocumentChanged())
    except Exception:
        ui.messageBox(f"Toolpath Chat failed to start:\n{traceback.format_exc()}")


def stop(context):
    try:
        if current:
            current.shut_down()
        for event, handler in handlers:
            event.remove(handler)
        handlers.clear()
        palette = ui.palettes.itemById(PALETTE_ID)
        if palette:
            palette.deleteMe()
        for panel_id in PANEL_IDS:
            panel = ui.allToolbarPanels.itemById(panel_id)
            control = panel and panel.controls.itemById(CMD_ID)
            if control:
                control.deleteMe()
        for workspace_id, tab_id, panel_id, _ in TOOLBAR_PANELS:
            tab = ui.workspaces.itemById(workspace_id).toolbarTabs.itemById(tab_id)
            panel = tab and tab.toolbarPanels.itemById(panel_id)
            if panel:
                panel.deleteMe()
        cmd = ui.commandDefinitions.itemById(CMD_ID)
        if cmd:
            cmd.deleteMe()
        app.unregisterCustomEvent(EVENT_ID)
    except Exception:
        ui.messageBox(f"Toolpath Chat failed to stop:\n{traceback.format_exc()}")


def listen(event, handler):
    event.add(handler)
    handlers.append((event, handler))


def settings() -> chat_core.Settings:
    """The settings file, with what it lacks found on this machine and written back for editing. A
    `kit_root` it names stays there when it is passed over (`asked_kit`), for `problems` to say."""
    global asked_kit
    saved = chat_core.load(SETTINGS)
    found = chat_core.discover(saved, HOME, HERE, os.environ.get("PATH", ""))
    asked_kit = saved.kit_root
    kept = dataclasses.replace(found, kit_root=saved.kit_root or found.kit_root)
    if not os.path.exists(SETTINGS):
        chat_core.save(kept, SETTINGS)
    elif kept != saved:  # the paths found only: the rest is written by the settings screen's Save
        chat_core.write_keys(SETTINGS, {k: getattr(kept, k) for k in chat_core.DISCOVERED
                                        if getattr(kept, k) != getattr(saved, k)})
    return found


# --- the palette ----------------------------------------------------------------------------


class CommandCreated(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        # Every click makes the command anew, and it goes with its handlers; this one stays.
        args.command.execute.add(SHOW_PALETTE)


class ShowPalette(adsk.core.CommandEventHandler):
    def notify(self, args):
        try:
            palette = ui.palettes.itemById(PALETTE_ID)
            if palette is None:
                palette = ui.palettes.add(PALETTE_ID, "Toolpath Chat", PAGE, True, True, True, 380, 640, True)
                palette.dockingState = adsk.core.PaletteDockingStates.PaletteDockStateRight
                listen(palette.incomingFromHTML, FromPage())
                palette.isVisible = True
                return
            palette.isVisible = True
            # Events that came while it was hidden went only to the transcript.
            palette.sendInfoToHTML("repaint", "")
        except Exception:
            ui.messageBox(f"Toolpath Chat:\n{traceback.format_exc()}")


SHOW_PALETTE = ShowPalette()


def visible_palette():
    palette = ui.palettes.itemById(PALETTE_ID)
    return palette if palette and palette.isVisible else None


class FromPage(adsk.core.HTMLEventHandler):
    def notify(self, args):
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
    """On the main thread: the worker threads' events, numbered, to the transcript and the palette."""

    def notify(self, args):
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
            # An event queued after the drain found one still in flight: fire again for it, from a
            # timer so this handler is not re-entered.
            if not events.empty():
                threading.Timer(0.05, fire).start()


def number(event: dict[str, Any]) -> dict[str, Any]:
    """`event` with the next sequence number, by which the page tells pushed events it has from new."""
    global seq
    seq += 1
    return {**event, "seq": seq}


def remember(event: dict[str, Any]) -> None:
    """Into the transcript, text deltas joined so a repaint replays few events, and only the last
    MAX_TRANSCRIPT events kept."""
    if event["kind"] == "text" and transcript and transcript[-1]["kind"] == "text":
        transcript[-1] = {**event, "delta": transcript[-1]["delta"] + event["delta"]}
    else:
        transcript.append(event)
    del transcript[:-MAX_TRANSCRIPT]


def post(batch: list[dict[str, Any]]) -> None:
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

    `_pending` is a flag under a lock, not a lock held across threads: clearing it twice is
    harmless. The first version released a lock here when `fireCustomEvent` reported failure and
    again in the handler when the event was delivered after all, and that second release raised
    "release unlocked lock" and ended the turn.
    """
    global _pending
    with _busy:
        if _pending:
            return
        _pending = True
    try:
        fired = bool(app.fireCustomEvent(EVENT_ID, ""))
    except Exception:
        fired = False
    if not fired:
        _clear_pending()
        # Nothing was delivered: try again shortly, so queued events are not stranded.
        if not events.empty():
            threading.Timer(0.5, fire).start()


class SelectionChanged(adsk.core.ActiveSelectionEventHandler):
    def notify(self, args):
        push_context()


class DocumentChanged(adsk.core.DocumentEventHandler):
    def notify(self, args):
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
    return "dark" if app.preferences.generalPreferences.activeUserInterfaceTheme in dark else "light"


# --- Fusion's state, read on the main thread ------------------------------------------------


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


def mm(point) -> list[float]:
    # Fusion's internal length unit is the centimetre.
    return [round(point.x * 10, 4), round(point.y * 10, 4), round(point.z * 10, 4)]


def describe(entity) -> dict[str, Any]:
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
            return {"type": "operation", "name": operation.name, "strategy": operation.strategy}
        setup = adsk.cam.Setup.cast(entity)
        if setup:
            return {"type": "setup", "name": setup.name}
    except Exception:
        pass
    return {"type": entity.objectType}


def fusion_context() -> dict[str, Any]:
    """The active document, workspace, units and selection, as `chat_core.with_context` takes them:
    only the entities it describes are read, and the count of all."""
    try:
        doc = app.activeDocument
        if doc is None:
            return {}
        design = adsk.fusion.Design.cast(doc.products.itemByProductType("DesignProductType"))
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


# --- actions --------------------------------------------------------------------------------


def ready(data):
    current_settings = settings()
    threading.Thread(target=probe, args=(current_settings,), daemon=True).start()
    return {
        "theme": theme(),
        "transcript": transcript,
        "seq": seq,
        "problems": chat_core.problems(current_settings, None, asked_kit),
        "chips": chat_core.chips(fusion_context()),
        "running": running,
        "agent": chat_core.agent_label(current_settings),
    }


def probe(found: chat_core.Settings) -> None:
    """Worker thread: whether Fusion answers, as the full list of problems. Finding a server can
    take seconds, and the CAM Kit server answers on the main thread: never call this there."""
    reachable, said = chat_core.mcp_probe(found.kit_root) if found.kit_root else (False, None)
    post([{"kind": "problems", "mcp": reachable,
           "lines": chat_core.problems(found, None if reachable else said, asked_kit)}])


def send(data):
    global running, current, session_id, session_backend
    if running:
        return {"error": "busy"}
    text = str(data.get("text", "")).strip()
    if not text:
        return {}
    found = settings()
    backend = chat_core.BACKENDS.get(found.backend)
    if backend is None:
        return {"error": chat_core.unknown_agent(found)}
    if not found.kit_root:
        return {"error": "The vibe kit was not found. Set `kit_root` in ~/.toolpath/chat.json."}
    try:
        facts = chat_core.kit_facts(found.kit_root)
    except Exception as e:
        return {"error": f"The vibe kit at {found.kit_root} could not be loaded: {e}"}
    if session_backend != found.backend:
        session_id, session_backend = None, found.backend
    message = chat_core.with_context(text, fusion_context())
    turn = Turn(
        chat_core.command(found, session_id, facts), chat_core.environment(found, os.environ, facts),
        os.path.expanduser(found.workdir), message, backend.parser(found),
    )
    threading.Thread(target=turn.run, daemon=True).start()
    # The status dot follows the probe, not the agent: the kit's `fusion` server starts without Fusion.
    threading.Thread(target=probe, args=(found,), daemon=True).start()
    # Set only now that nothing above can fail; the turn's `done` reaches Deliver after this
    # handler returns, both being on the main thread.
    current = turn
    running = True
    remember(number({"kind": "user", "text": text}))
    return {"seq": seq}


def stop_turn(data):
    if running and current:
        current.stop()
    return {}


def new(data):
    global session_id
    if running:
        return {"error": "busy"}
    session_id = None
    transcript.clear()
    return {}


def chips(data):
    return {"chips": chat_core.chips(fusion_context())}


def settings_screen(data):
    """The settings screen's values as the file has them, what this build can do, and its version
    and kit; the status lines follow from a worker thread (`check`), as they reach Fusion."""
    saved = chat_core.load(SETTINGS)
    found = chat_core.discover(saved, HOME, HERE, os.environ.get("PATH", ""))
    threading.Thread(target=check, args=(found,), daemon=True).start()
    return {"values": {k: getattr(saved, k) for k in chat_core.FORM_FIELDS},
            "capabilities": chat_core.CAPABILITIES,
            "build": chat_core.build_line(chat_core.addin_version(HERE), found.kit_root)}


def check(found: chat_core.Settings) -> None:
    """Worker thread: each agent's status line and the Fusion connection's, for the settings screen."""
    agents = {name: chat_core.agent_status(found, name) for name in chat_core.BACKENDS}
    if found.kit_root:
        reachable, said = chat_core.mcp_probe(found.kit_root)
    else:
        reachable, said = False, "The vibe kit was not found, so the connection cannot be checked."
    post([{"kind": "settings_status", "agents": agents, "fusion": {"ok": reachable, "text": said}}])


def save_settings(data):
    """Save: the screen's values written when they pass `chat_core.validate`, else its errors by
    field. Another agent starts a new conversation, as New conversation does: the screen never
    shows history the agent does not have. Refused while a turn runs."""
    if running:
        return {"error": STOP_FIRST}
    values, errors = chat_core.validate(data)
    if errors:
        return {"errors": errors}
    switched = chat_core.agent_changed(chat_core.load(SETTINGS), values)
    failed = chat_core.write_keys(SETTINGS, values)
    if failed:
        return {"errors": {"save": failed}}
    if switched:
        new({})
    found = settings()
    threading.Thread(target=probe, args=(found,), daemon=True).start()
    return {"ok": True, "agent": chat_core.agent_label(found), "new": switched}


ACTIONS = {"ready": ready, "send": send, "stop": stop_turn, "new": new, "context": chips,
           "settings": settings_screen, "save_settings": save_settings}


# --- the turn, on worker and timer threads: no adsk here but fireCustomEvent -----------------


def later(seconds: float, action: Callable[[], None]) -> None:
    timer = threading.Timer(seconds, action)
    timer.daemon = True
    timer.start()


class Turn:
    """One agent run, its lines read by `parser`. It posts exactly one `done`: at its first result,
    when the process ends without one, when Stop has killed it, or when anything fails."""

    def __init__(self, command: list[str], env: dict[str, str], workdir: str, message: str,
                 parser: chat_core.Parser) -> None:
        self.command, self.env, self.workdir, self.message = command, env, workdir, message
        self.parser = parser
        self.lock = threading.Lock()
        self.process: subprocess.Popen[str] | None = None
        self.stops = 0
        self.finished = False
        self.tail: collections.deque[str] = collections.deque(maxlen=20)

    def end(self, batch: list[dict[str, Any]]) -> None:
        """Post `batch`, which holds the turn's `done`, unless one was posted already."""
        with self.lock:
            if self.finished or not batch:
                return
            self.finished = True
        post(batch)

    def failed(self, error: str) -> list[dict[str, Any]]:
        return [chat_core.done_event(False, error)]

    def run(self) -> None:
        try:
            self._run()
        except Exception as e:
            self.end(self.failed(f"The turn failed: {e}"))
        finally:
            self.end(self.failed("The turn ended."))

    def _run(self) -> None:
        os.makedirs(self.workdir, exist_ok=True)
        try:
            proc = subprocess.Popen(
                self.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", bufsize=1, cwd=self.workdir, env=self.env,
                # Its own process group, so Stop reaches whatever it started too.
                start_new_session=os.name != "nt",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except Exception as e:
            self.end(self.failed(f"Could not start {self.parser.program}: {e}"))
            return
        with self.lock:
            self.process = proc
            stops = self.stops
        if stops:
            self.signal_stop(stops)
        # Drained so a full stderr pipe cannot stall the process.
        drain = threading.Thread(target=self.tail.extend, args=(proc.stderr,), daemon=True)
        drain.start()
        try:
            proc.stdin.write(self.message)
            proc.stdin.close()
        except OSError:
            pass
        parser = self.parser
        for line in proc.stdout:
            try:
                batch = parser.feed(line)
            except Exception as e:
                batch = [{"kind": "error", "message": f"Could not read a line of {parser.program}'s output: {e}"}]
            if not self.finished:
                post([e for e in batch if e["kind"] != "done"])
            done = [e for e in batch if e["kind"] == "done"]
            if done:
                for event in done:
                    if not event["ok"] and self.tail:
                        event["stderr"] = "".join(self.tail).strip()[-1500:]
                self.end(done)
                later(EXIT_GRACE_S, self.terminate)
        code = proc.wait()
        drain.join(timeout=5)
        tail = "".join(self.tail).strip()[-1500:]
        self.end(self.failed("Stopped.") if self.stops and not parser.saw_result else parser.finish(code, tail))

    # --- stopping: SIGINT, then SIGTERM, then SIGKILL, to the whole process group

    def send_signal(self, name: str, always: bool = False) -> None:
        proc = self.process
        if proc is None or (proc.poll() is not None and not always):
            return
        try:
            if os.name == "nt":
                proc.kill() if name == "kill" else proc.terminate()
            else:
                os.killpg(proc.pid, SIGNALS[name])
        except OSError:
            pass

    def stop(self) -> None:
        """Stop pressed (main thread): SIGINT first, harder on a second press or when it does not end."""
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
        """The add-in stops: the whole group goes, after one short bounded wait."""
        proc = self.process
        if proc is None:
            return
        self.send_signal("term", always=True)
        try:
            proc.wait(timeout=KILL_S)
        except subprocess.TimeoutExpired:
            pass
        self.send_signal("kill", always=True)
