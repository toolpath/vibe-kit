"""``kit_python``: run an agent's Python on Fusion's main thread, with guardrails.

The code gets the full ``adsk`` API, the same power as Autodesk's built-in
Fusion MCP script tool, plus:

- a **fresh namespace per call** (``adsk``, ``app``, ``ui``, ``design``,
  ``cam`` (looked up only when the code names it), ``doc``, ``args``, ``kit``
  and a private copy of the builtins). Nothing a call defines survives into the
  next one. Autodesk's server shares one ``__main__`` across every call and
  client; this deliberately does not.
- ``result``: the value the code leaves in ``result``, converted by
  ``kit.jsonable`` (a Fusion object that cannot be converted is an error).
- stdout and stderr of this call only, each bounded to 64 KB. Output from other
  threads (the server, other add-ins) goes where it always went.
- ``timeout_s`` (default 30, at most 300): checked before every line of the
  agent's code and inside ``kit.wait``/``kit.pump``. Everything runs on
  Fusion's main thread, so a long call blocks Fusion's UI for its whole run,
  and one blocking Fusion call cannot be interrupted midway.
- a structured error (type, message, traceback with line numbers of the
  agent's code, host frames removed), always as an ``isError`` result.
- a **receipt**: snapshots of the document before and after (modified flag,
  timeline length and health, setups, operations and NC programs with ids,
  names, strategies and toolpath states, component and body counts) and their
  diff. ``mode='read'`` refuses nothing up front but reports
  ``read_mode_violation`` when the snapshot changed (nothing is rolled back);
  ``mode='write'`` needs ``expect_document`` (checked on the main thread by the
  upstream write guard right before the code runs) and is refused as
  ``command_dialog_open`` while a Fusion command dialog is open.
"""

from __future__ import annotations

import builtins
import contextlib
import hashlib
import io
import json
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterator, Mapping
from types import CodeType, FrameType, TracebackType
from typing import TYPE_CHECKING, TextIO

import adsk
import adsk.cam
import adsk.core
import adsk.fusion

from . import upstream
from .kit_helpers import JSON, CallTimeout, Kit, KitError, jsonable
from .results import ToolResult, ok, refuse

FILENAME = "<kit_python>"
DEFAULT_TIMEOUT_S = 30.0
MAX_TIMEOUT_S = 300.0
MAX_CODE_CHARS = 256 * 1024
MAX_OUTPUT_BYTES = 64 * 1024
MAX_RESULT_BYTES = 4 * 1024 * 1024
MAX_SNAPSHOT_NODES = 2000
MAX_TIMELINE_ITEMS = 2000
MAX_COMPONENTS = 500
IDLE_COMMANDS = frozenset({"", "SelectCommand"})
"""``ui.activeCommand`` while no command dialog is open."""
_HEALTH = {0: "healthy", 1: "warning", 2: "error", 3: "suppressed", 4: "rolled_back"}
_TOOLPATH_KEYS = ("state", "has_toolpath", "valid")
_NODE_KEYS = (
    "name", "strategy", "setup_id", "suppressed", "machine", "children", "params",
)  # fmt: skip
MAX_PARAMETER_NODES = 100
"""Setups and operations whose parameters are digested for the receipt; past
this the digests are skipped (``params`` None) to keep snapshots fast."""


# -- output capture ---------------------------------------------------------------


class _Bounded(io.TextIOBase):
    """Keeps the first ``MAX_OUTPUT_BYTES`` of UTF-8 text and counts the rest."""

    def __init__(self) -> None:
        self._parts: list[str] = []
        self._kept = 0
        self.dropped = 0

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        size = len(text.encode("utf-8", "replace"))
        room = MAX_OUTPUT_BYTES - self._kept
        if size <= room:
            self._parts.append(text)
            self._kept += size
        else:
            head = text.encode("utf-8", "replace")[: max(0, room)]
            self._parts.append(head.decode("utf-8", "ignore"))
            self._kept = MAX_OUTPUT_BYTES
            self.dropped += size - len(head)
        return len(text)

    def value(self) -> str:
        return "".join(self._parts)


class _Routed(io.TextIOBase):
    """``sys.stdout``/``sys.stderr`` for the call: writes from the main thread
    go to the call's buffer, other threads' to the original stream."""

    def __init__(self, original: TextIO, mine: _Bounded, thread: int) -> None:
        self._original = original
        self._mine = mine
        self._thread = thread

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        if threading.get_ident() == self._thread:
            return self._mine.write(text)
        return self._original.write(text)

    def flush(self) -> None:
        if threading.get_ident() != self._thread:
            with contextlib.suppress(Exception):
                self._original.flush()


@contextlib.contextmanager
def _captured(out: _Bounded, err: _Bounded) -> Iterator[None]:
    thread = threading.get_ident()
    old_out, old_err = sys.stdout, sys.stderr
    sys.stdout = _Routed(old_out, out, thread)
    sys.stderr = _Routed(old_err, err, thread)
    try:
        yield
    finally:
        sys.stdout, sys.stderr = old_out, old_err


# -- deadline ---------------------------------------------------------------------

if TYPE_CHECKING:
    from _typeshed import TraceFunction


@contextlib.contextmanager
def deadline_trace(
    deadline: float, clock: Callable[[], float] = time.monotonic
) -> Iterator[None]:
    """Raise ``CallTimeout`` before any line of the agent's code (frames from
    ``FILENAME``) once ``deadline`` passed. Other frames are not traced."""

    def local(frame: FrameType, event: str, arg: object) -> TraceFunction | None:
        if event == "line" and clock() >= deadline:
            raise CallTimeout(f"timeout_s passed (line {frame.f_lineno})")
        return local

    def global_trace(frame: FrameType, event: str, arg: object) -> TraceFunction | None:
        if frame.f_code.co_filename != FILENAME:
            return None
        if clock() >= deadline:
            raise CallTimeout(f"timeout_s passed (line {frame.f_lineno})")
        return local

    previous = sys.gettrace()
    sys.settrace(global_trace)
    try:
        yield
    finally:
        sys.settrace(previous)


# -- errors -----------------------------------------------------------------------


def _source_line(lines: list[str], number: int) -> str:
    return lines[number - 1].strip() if 0 < number <= len(lines) else ""


def describe_error(e: BaseException, code: str) -> dict[str, JSON]:
    """Type, message and the traceback through the agent's code only (line
    numbers are the code's own; host frames are dropped). The frame that
    raised is kept when it is a kit helper, so ``kit.x`` failures say where."""
    lines = code.splitlines()
    frames: list[JSON] = []
    tb: TracebackType | None = e.__traceback__
    summary = traceback.extract_tb(tb)
    for i, frame in enumerate(summary):
        ours = frame.filename == FILENAME
        last = i == len(summary) - 1
        if not ours and not (last and "kit_helpers" in frame.filename):
            continue
        number = frame.lineno or 0
        frames.append(
            {
                "file": "<code>" if ours else "kit",
                "line": number,
                "function": frame.name,
                "text": _source_line(lines, number) if ours else (frame.line or ""),
            }
        )
    if isinstance(e, SyntaxError) and e.filename == FILENAME:
        number = e.lineno or 0
        frames.append(
            {
                "file": "<code>",
                "line": number,
                "function": "<module>",
                "text": _source_line(lines, number),
                "column": e.offset or 0,
            }
        )
    text = ["Traceback (your code):"]
    for f in frames:
        if isinstance(f, dict):
            where = "line" if f.get("file") == "<code>" else "kit helper, line"
            text.append(f"  {where} {f['line']}, in {f['function']}")
            if f.get("text"):
                text.append(f"    {f['text']}")
    message = e.message if isinstance(e, KitError) else str(e)
    kind = type(e).__name__
    text.append(f"{kind}: {message}")
    row: dict[str, JSON] = {
        "type": kind,
        "message": message,
        "frames": frames,
        "traceback": "\n".join(text),
    }
    if isinstance(e, KitError):
        row["kit_code"] = e.code
    return row


# -- receipt ----------------------------------------------------------------------


def _safe[T](read: Callable[[], T], default: T) -> T:
    try:
        return read()
    except Exception:
        return default


def _attr(value: object, name: str) -> object:
    try:
        return getattr(value, name)
    except Exception:
        return None


def _int(value: object, name: str, default: int = -1) -> int:
    raw = _attr(value, name)
    if isinstance(raw, bool):
        return int(raw)
    if isinstance(raw, int | float | str):
        try:
            return int(raw)
        except ValueError:
            return default
    return default


def _text(value: object, name: str) -> str:
    raw = _attr(value, name)
    return raw if isinstance(raw, str) else ""


def _flag(value: object, name: str) -> bool:
    return bool(_attr(value, name))


def _items(collection: object, limit: int) -> tuple[list[object], bool]:
    count = max(0, _int(collection, "count", 0))
    item = _attr(collection, "item")
    if not callable(item):
        return [], False
    out: list[object] = []
    for i in range(min(count, limit)):
        try:
            out.append(item(i))
        except Exception:
            out.append(None)
    return out, count > limit


def _timeline(design: adsk.fusion.Design) -> dict[str, JSON] | None:
    timeline = _attr(design, "timeline")
    if timeline is None:
        return None
    items, more = _items(timeline, MAX_TIMELINE_ITEMS)
    health: dict[str, JSON] = {}
    for entry in items:
        name = _HEALTH.get(_int(entry, "healthState"), "unknown")
        if name != "healthy":
            current = health.get(name, 0)
            health[name] = (current if isinstance(current, int) else 0) + 1
    return {
        "count": _int(timeline, "count", 0),
        "marker": _int(timeline, "markerPosition"),
        "unhealthy": health,
        "truncated": more,
    }


def _model_counts(design: adsk.fusion.Design) -> dict[str, JSON]:
    components, more = _items(_attr(design, "allComponents"), MAX_COMPONENTS)
    bodies = sum(max(0, _int(_attr(c, "bRepBodies"), "count", 0)) for c in components)
    root = _attr(design, "rootComponent")
    return {
        "components": len(components),
        "bodies": bodies,
        "occurrences": _int(_attr(root, "allOccurrences"), "count", 0),
        "truncated": more,
    }


def _params_digest(node: object) -> str | None:
    """A digest of every parameter's name and expression (an edit shows even
    when the document was already modified)."""
    params, more = _items(_attr(node, "parameters"), 5000)
    if more:
        return None
    h = hashlib.sha1(usedforsecurity=False)
    for p in params:
        h.update(f"{_text(p, 'name')}={_text(p, 'expression')}\n".encode())
    return h.hexdigest()


def _cam_nodes(cam: adsk.cam.CAM) -> dict[str, JSON]:
    setups: list[JSON] = []
    counted = _int(_attr(cam, "setups"), "count", 0) + _int(
        _attr(cam, "allOperations"), "count", 0
    )
    digest = counted <= MAX_PARAMETER_NODES
    for s in _items(_attr(cam, "setups"), MAX_SNAPSHOT_NODES)[0]:
        if s is None:
            continue
        machine = _attr(s, "machine")
        setups.append(
            {
                "id": _int(s, "operationId"),
                "name": _text(s, "name"),
                "suppressed": _flag(s, "isSuppressed"),
                "machine": None
                if machine is None
                else f"{_text(machine, 'vendor')} {_text(machine, 'model')}".strip(),
                "children": _int(_attr(s, "children"), "count", 0),
                "params": _params_digest(s) if digest else None,
            }
        )
    ops: list[JSON] = []
    states: dict[str, JSON] = {}
    raw_ops, more = _items(_attr(cam, "allOperations"), MAX_SNAPSHOT_NODES)
    for op in raw_ops:
        if op is None:
            continue
        parent = _attr(op, "parentSetup")
        state = _int(op, "operationState")
        current = states.get(str(state), 0)
        states[str(state)] = (current if isinstance(current, int) else 0) + 1
        ops.append(
            {
                "id": _int(op, "operationId"),
                "name": _text(op, "name"),
                "strategy": _text(op, "strategy"),
                "setup_id": None if parent is None else _int(parent, "operationId"),
                "suppressed": _flag(op, "isSuppressed"),
                "state": state,
                "has_toolpath": _flag(op, "hasToolpath"),
                "valid": _flag(op, "isToolpathValid"),
                "params": _params_digest(op) if digest else None,
            }
        )
    programs: list[JSON] = [
        {"id": _int(r, "operationId"), "name": _text(r, "name")}
        for r in _items(_attr(cam, "ncPrograms"), MAX_SNAPSHOT_NODES)[0]
        if r is not None
    ]
    return {
        "setups": setups,
        "operations": ops,
        "nc_programs": programs,
        "operation_states": states,
        "truncated": more,
    }


def snapshot(
    doc: adsk.core.Document | None,
    design: adsk.fusion.Design | None,
    cam: adsk.cam.CAM | None,
) -> dict[str, JSON]:
    """What a receipt compares: document flags, model counts, timeline and the
    CAM tree. Every read is guarded; an unreadable value reads as a default."""
    if doc is None:
        return {"document": None}
    handle = _safe(lambda: upstream.write_guard().document_handle(doc), None)
    return {
        "document": {
            "name": _safe(lambda: doc.name, ""),
            "session_handle": handle,
            "is_modified": _safe(lambda: bool(doc.isModified), False),
            "is_saved": _safe(lambda: bool(doc.isSaved), False),
        },
        "model": None if design is None else _model_counts(design),
        "timeline": None if design is None else _timeline(design),
        "cam": None if cam is None else _cam_nodes(cam),
    }


def _rows(snap: Mapping[str, JSON], kind: str) -> dict[int, dict[str, JSON]]:
    cam = snap.get("cam")
    if not isinstance(cam, dict):
        return {}
    rows = cam.get(kind)
    out: dict[int, dict[str, JSON]] = {}
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and isinstance(row.get("id"), int):
            ident = row["id"]
            assert isinstance(ident, int)
            out[ident] = row
    return out


def diff(before: Mapping[str, JSON], after: Mapping[str, JSON]) -> dict[str, JSON]:
    """What changed between two snapshots. ``changed`` is True for anything
    but toolpath state changes alone (generation finishing is not an edit)."""
    out: dict[str, JSON] = {}
    b_doc, a_doc = before.get("document"), after.get("document")
    if isinstance(b_doc, dict) and a_doc is None:
        closed: JSON = {"before": b_doc.get("name"), "after": None}
        return {"changed": True, "document_closed": closed}
    if isinstance(b_doc, dict) and isinstance(a_doc, dict):
        if b_doc.get("session_handle") != a_doc.get("session_handle"):
            # Two documents: their contents are not comparable.
            switched: JSON = {"before": b_doc.get("name"), "after": a_doc.get("name")}
            return {"changed": True, "document_switched": switched}
        if b_doc.get("is_modified") != a_doc.get("is_modified"):
            out["modified"] = {
                "before": b_doc.get("is_modified"),
                "after": a_doc.get("is_modified"),
            }
        if b_doc.get("name") != a_doc.get("name"):
            out["renamed"] = {"before": b_doc.get("name"), "after": a_doc.get("name")}
    for part in ("model", "timeline"):
        b_part, a_part = before.get(part), after.get(part)
        if b_part != a_part:
            out[part] = {"before": b_part, "after": a_part}
    for kind in ("setups", "operations", "nc_programs"):
        b_rows, a_rows = _rows(before, kind), _rows(after, kind)
        added: list[JSON] = [a_rows[i] for i in a_rows if i not in b_rows]
        removed: list[JSON] = [b_rows[i] for i in b_rows if i not in a_rows]
        edited: list[JSON] = []
        toolpaths: list[JSON] = []
        for i in sorted(set(a_rows) & set(b_rows)):
            fields = {
                k: {"before": b_rows[i].get(k), "after": a_rows[i].get(k)}
                for k in _NODE_KEYS
                if b_rows[i].get(k) != a_rows[i].get(k)
            }
            states = {
                k: {"before": b_rows[i].get(k), "after": a_rows[i].get(k)}
                for k in _TOOLPATH_KEYS
                if b_rows[i].get(k) != a_rows[i].get(k)
            }
            if fields:
                edited.append({"id": i, **fields})
            if states:
                toolpaths.append({"id": i, "name": a_rows[i].get("name"), **states})
        if added or removed or edited:
            out[kind] = {"added": added, "removed": removed, "edited": edited}
        if toolpaths:
            out[f"{kind}_toolpaths"] = toolpaths
    structural = [k for k in out if not k.endswith("_toolpaths")]
    return {"changed": bool(structural), **out}


# -- the handler ------------------------------------------------------------------


def _code_names(code: CodeType) -> set[str]:
    names = set(code.co_names)
    for const in code.co_consts:
        if isinstance(const, CodeType):
            names |= _code_names(const)
    return names


def _active_command(ui: adsk.core.UserInterface | None) -> str:
    return _safe(lambda: str(ui.activeCommand) if ui is not None else "", "")


class _Bound:
    """The products of the document ``kit`` works on, not of whichever
    document is active when a helper runs."""

    def __init__(self, doc: adsk.core.Document | None) -> None:
        self.doc = doc

    def bind(self, doc: adsk.core.Document) -> None:
        self.doc = doc

    def _product(self, kind: str) -> adsk.core.Product | None:
        doc = self.doc
        # itemByProductType raises (not None) when the product is absent.
        if doc is None:
            return None
        return _safe(lambda: doc.products.itemByProductType(kind), None)

    def cam(self) -> adsk.cam.CAM | None:
        return adsk.cam.CAM.cast(self._product("CAMProductType"))

    def design(self) -> adsk.fusion.Design | None:
        return adsk.fusion.Design.cast(self._product("DesignProductType"))


def _is_active(doc: adsk.core.Document) -> bool:
    """Whether ``doc`` is still Fusion's active document (by session handle;
    a closed document has none). True when the handles cannot be read."""

    def same() -> bool:
        guard = upstream.write_guard()
        handle = guard.document_handle(doc)
        return handle is not None and handle == guard.document_handle()

    return _safe(same, True)


def _failure(code: str, message: str, details: Mapping[str, JSON]) -> ToolResult:
    payload: dict[str, object] = dict(details)
    return refuse(code, message, payload)


def kit_python(
    code: object = "",
    mode: object = "read",
    timeout_s: object = DEFAULT_TIMEOUT_S,
    args: object = None,
) -> ToolResult:
    """Run ``code`` with the full ``adsk`` API (see the module docstring)."""
    if not isinstance(code, str) or not code.strip():
        return refuse("invalid_input", "Pass the Python code to run.")
    if len(code) > MAX_CODE_CHARS:
        return refuse("invalid_input", f"The code is over {MAX_CODE_CHARS} characters.")
    if mode not in ("read", "write"):
        return refuse("invalid_input", "mode must be 'read' or 'write'.")
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, int | float):
        return refuse("invalid_input", "timeout_s must be a number of seconds.")
    if not 0 < float(timeout_s) <= MAX_TIMEOUT_S:
        return refuse(
            "invalid_input",
            f"timeout_s must be over 0 and at most {MAX_TIMEOUT_S:g} s; past 30 s "
            "the call blocks Fusion's UI for its whole run.",
        )
    if args is not None and not isinstance(args, dict):
        return refuse("invalid_input", "args must be a JSON object.")
    started = time.monotonic()
    try:
        compiled = compile(code, FILENAME, "exec", dont_inherit=True)
    except SyntaxError as e:
        return _failure(
            "python_syntax_error",
            f"Line {e.lineno}: {e.msg}",
            {"python_error": describe_error(e, code), "duration_ms": 0},
        )
    app = adsk.core.Application.get()
    ui = _safe(lambda: app.userInterface, None)
    if mode == "write":
        active = _active_command(ui)
        if active not in IDLE_COMMANDS:
            return refuse(
                "command_dialog_open",
                f"Fusion has the command {active!r} open. Ask the user to finish or "
                "cancel it, then retry. Nothing ran.",
                {"active_command": active},
            )
    doc = _safe(lambda: app.activeDocument, None)
    design = upstream.common().design() if doc is not None else None

    def find_cam() -> adsk.cam.CAM | None:
        found, _why = upstream.cam_common().get_cam()
        return found

    cam = find_cam() if doc is not None else None
    before = snapshot(doc, design, cam)
    deadline = started + float(timeout_s)
    bound = _Bound(doc)
    kit = Kit(
        deadline=deadline,
        cam=bound.cam,
        design=bound.design,
        document=doc,
        active=_is_active,
        bind=bound.bind,
    )
    namespace: dict[str, object] = {
        "__name__": "__kit_python__",
        "__builtins__": dict(vars(builtins)),
        "adsk": adsk,
        "app": app,
        "ui": ui,
        "doc": doc,
        "design": design,
        "args": dict(args or {}),
        "kit": kit,
    }
    if "cam" in _code_names(compiled):
        namespace["cam"] = cam
    out, err = _Bounded(), _Bounded()
    failure: BaseException | None = None
    with _captured(out, err):
        try:
            with deadline_trace(deadline):
                exec(compiled, namespace)
        except BaseException as e:  # the agent's code: report everything
            failure = e
    after = snapshot(
        _safe(lambda: app.activeDocument, None), upstream.common().design(), find_cam()
    )
    changes = diff(before, after)
    receipt: dict[str, JSON] = {
        "mode": mode,
        "before": before,
        "after": after,
        "diff": changes,
    }
    details: dict[str, JSON] = {
        "stdout": out.value(),
        "stderr": err.value(),
        "output_dropped_bytes": out.dropped + err.dropped,
        "receipt": receipt,
    }
    result: JSON = None
    if failure is None:
        try:
            result = jsonable(namespace.get("result"))
            if len(json.dumps(result)) > MAX_RESULT_BYTES:
                raise KitError(
                    "result_too_large", f"result is over {MAX_RESULT_BYTES} bytes"
                )
        except KitError as e:
            failure = e
    details["duration_ms"] = round((time.monotonic() - started) * 1000.0, 1)
    if isinstance(failure, CallTimeout):
        return _failure(
            "python_timeout",
            f"The code ran past timeout_s={float(timeout_s):g} and was stopped "
            "between lines. Changes it made before that stay (see the receipt).",
            {**details, "python_error": describe_error(failure, code)},
        )
    if isinstance(failure, KitError) and failure.code in (
        "not_jsonable",
        "result_too_large",
    ):
        return _failure(
            "result_not_jsonable",
            f"The code ran (see the receipt), but result could not be returned: "
            f"{failure.message}",
            {**details, "python_error": describe_error(failure, code)},
        )
    if failure is not None:
        return _failure(
            "python_error",
            f"{type(failure).__name__}: {failure}",
            {**details, "python_error": describe_error(failure, code)},
        )
    if mode == "read" and changes.get("changed"):
        return _failure(
            "read_mode_violation",
            "mode='read' code changed the document (see receipt.diff). Nothing was "
            "rolled back; check the document, and use mode='write' with "
            "expect_document for changes.",
            {**details, "result": result},
        )
    payload: dict[str, object] = {**details, "result": result}
    return ok(payload)
