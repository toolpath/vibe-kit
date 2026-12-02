"""The ``kit`` object an agent's ``kit_python`` code gets: helpers that encode
known Fusion hazards so code using them avoids those failure modes.

Every public method of :class:`Kit` is documented for agents: ``camkit api show
kit.<name>`` prints its signature and docstring (read from this file), and
``camkit api search`` finds it. Fusion's API works in centimetres; the helpers
say which unit each value is in.

Sources of the hazards (measured on Fusion 2706.1.17): generation waits and
``doEvents`` (toolpath/f360-experiments ``tp_import/fusion.py:303-312``),
deleting selected geometry (f360 ``fusion.py:388-391``, toolpath/vibe-kit
``references/fusion-mcp.md:48``), enum quoting and switch-before-dependent
writes (the kit's own live notes, ``kit_exec.py``).
"""

from __future__ import annotations

import contextlib
import difflib
import hashlib
import json
import math
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Protocol, cast

import adsk
import adsk.cam
import adsk.core
import adsk.fusion

from . import targets, upstream
from .constants import ATTRIBUTE_GROUP

MM_PER_CM = 10.0
_PUMP_SLEEP_S = 0.02
_MAX_DEPTH = 40
_MAX_NODES = 200_000
_OWNED_KEYS = ("workspace_id", "logical_id", "mutation_id")
_MAX_ATTRIBUTE_CHARS = 200
_VECTORS = frozenset(
    {
        "adsk::core::Point2D",
        "adsk::core::Point3D",
        "adsk::core::Vector2D",
        "adsk::core::Vector3D",
        "adsk::core::Matrix2D",
        "adsk::core::Matrix3D",
    }
)
_BOXES = frozenset({"adsk::core::BoundingBox2D", "adsk::core::BoundingBox3D"})

type JSON = bool | int | float | str | list[JSON] | dict[str, JSON] | None


class KitError(Exception):
    """A helper refused or failed; ``code`` is stable, nothing was half-done
    unless the message says so."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message


class CallTimeout(BaseException):
    """The call ran past its ``timeout_s``. Raised between lines of the agent's
    code and inside ``kit.wait``/``kit.pump``; a ``BaseException`` so an
    ``except Exception`` in the agent's code does not swallow it."""


def _get(value: object, name: str) -> object:
    """``value.name``, or None when it is absent or raises (Fusion proxies)."""
    try:
        return getattr(value, name)
    except Exception:
        return None


def _object_type(value: object) -> str | None:
    kind = _get(value, "objectType")
    return kind if isinstance(kind, str) else None


def _count_items(value: object) -> list[object] | None:
    """The items of a Fusion collection (``count`` + ``item(i)``), or None."""
    count = _get(value, "count")
    item = _get(value, "item")
    if not isinstance(count, int) or isinstance(count, bool) or not callable(item):
        return None
    return [item(i) for i in range(count)]


class _Budget:
    def __init__(self, nodes: int) -> None:
        self.nodes = nodes


def _convert(value: object, path: str, depth: int, budget: _Budget) -> JSON:
    budget.nodes -= 1
    if budget.nodes < 0:
        raise KitError("not_jsonable", f"{path}: more than {_MAX_NODES} values")
    if depth > _MAX_DEPTH:
        raise KitError("not_jsonable", f"{path}: nested deeper than {_MAX_DEPTH}")
    if value is None or isinstance(value, bool | str):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise KitError("not_jsonable", f"{path}: {value} is not a finite number")
        return value
    if isinstance(value, Mapping):
        out: dict[str, JSON] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise KitError("not_jsonable", f"{path}: key {key!r} is not a string")
            out[key] = _convert(item, f"{path}[{key!r}]", depth + 1, budget)
        return out
    if isinstance(value, list | tuple):
        return [
            _convert(v, f"{path}[{i}]", depth + 1, budget) for i, v in enumerate(value)
        ]
    if isinstance(value, set | frozenset):
        items = list(value)
        if all(isinstance(v, str) for v in items) or all(
            isinstance(v, int) and not isinstance(v, bool) for v in items
        ):
            items.sort(key=lambda v: (str(type(v)), v))
        return [
            _convert(v, f"{path}[{i}]", depth + 1, budget) for i, v in enumerate(items)
        ]
    kind = _object_type(value)
    if kind in _VECTORS:
        as_array = _get(value, "asArray")
        if callable(as_array):
            return _convert(list(as_array()), path, depth + 1, budget)
    if kind in _BOXES:
        return {
            "min": _convert(
                _get(value, "minPoint"), f"{path}.minPoint", depth + 1, budget
            ),
            "max": _convert(
                _get(value, "maxPoint"), f"{path}.maxPoint", depth + 1, budget
            ),
        }
    if kind is not None and kind.startswith("adsk::"):
        members = _count_items(value)
        if members is not None:
            return [
                _convert(v, f"{path}[{i}]", depth + 1, budget)
                for i, v in enumerate(members)
            ]
        raise KitError(
            "not_jsonable",
            f"{path} is a Fusion {kind}; return plain values such as its .name, "
            ".entityToken or .operationId instead",
        )
    raise KitError(
        "not_jsonable",
        f"{path} is a {type(value).__name__}; return JSON values (None, bool, "
        "int, float, str, list, dict with str keys)",
    )


def jsonable(value: object) -> JSON:
    """``value`` as JSON (module-level twin of :meth:`Kit.jsonable`)."""
    return _convert(value, "result", 0, _Budget(_MAX_NODES))


def _quoted(text: str) -> bool:
    return len(text) >= 2 and text[0] == text[-1] == "'"


class _Param(Protocol):
    """``adsk.cam.CAMParameter`` as the helpers use it."""

    @property
    def name(self) -> str: ...
    @property
    def expression(self) -> str: ...
    @expression.setter
    def expression(self, value: str) -> None: ...
    @property
    def error(self) -> str: ...
    @property
    def isEditable(self) -> bool: ...
    @property
    def value(self) -> object: ...


class _Params(Protocol):
    """``adsk.cam.CAMParameters`` as the helpers use it."""

    def itemByName(self, name: str) -> _Param | None: ...
    def item(self, index: int) -> _Param: ...
    @property
    def count(self) -> int: ...


class _Attribute(Protocol):
    @property
    def name(self) -> str: ...
    @property
    def value(self) -> str: ...
    @value.setter
    def value(self, value: str) -> None: ...


class _Attributes(Protocol):
    def itemByName(self, group: str, name: str) -> _Attribute | None: ...
    def itemsByGroup(self, group: str) -> Sequence[_Attribute]: ...
    def add(self, group: str, name: str, value: str) -> object: ...


def _parameters(target: object) -> _Params:
    params = _get(target, "parameters")
    if params is None or not callable(_get(params, "itemByName")):
        raise KitError(
            "no_parameters",
            f"{_object_type(target) or type(target).__name__} has no CAM "
            "parameters; pass an operation, setup or OperationInput",
        )
    return cast(_Params, params)


def _names(params: _Params) -> list[str]:
    out: list[str] = []
    for i in range(params.count):
        with contextlib.suppress(Exception):
            out.append(params.item(i).name)
    return out


def _is_switch(value: object) -> bool:
    return isinstance(value, bool) or (
        isinstance(value, str) and value.strip().lower() in ("true", "false")
    )


def _choice_values(p: _Param) -> list[str] | None:
    choice = adsk.cam.ChoiceParameterValue.cast(p.value)
    if choice is None:
        return None
    try:
        _ok, _names, values = choice.getChoices()
    except Exception:
        return []
    return [str(v) for v in values]


def _is_length(p: _Param) -> bool:
    value = adsk.cam.FloatParameterValue.cast(p.value)
    return value is not None and int(value.type) == int(
        adsk.cam.FloatParameterValueTypes.LengthValueType
    )


def _expression(p: _Param, value: object) -> str:
    """The expression to write for ``value``; raises KitError when ambiguous."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        if _is_length(p):
            raise KitError(
                "unit_required",
                f"{p.name} is a length: pass it with a unit, for example "
                f"'{value} mm' (a bare number is read in centimetres)",
            )
        return repr(value) if isinstance(value, float) else str(value)
    if not isinstance(value, str):
        raise KitError(
            "invalid_value",
            f"{p.name}: pass a str expression, bool or number, not "
            f"{type(value).__name__}",
        )
    text = value.strip()
    if adsk.cam.StringParameterValue.cast(p.value) is not None and not _quoted(text):
        # A string setter quotes without escaping (registry 21): escape first.
        return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"
    choices = _choice_values(p)
    if choices is not None and not _quoted(text):
        quoted = f"'{text}'"
        if not choices or quoted in choices:
            return quoted
        raise KitError(
            "invalid_choice",
            f"{p.name} takes one of {choices}; {text!r} is not one",
        )
    if choices and _quoted(text) and text not in choices:
        raise KitError(
            "invalid_choice", f"{p.name} takes one of {choices}; {text} is not one"
        )
    return text


def _rank(params: _Params, name: str, value: object) -> int:
    """Switches first (they unlock their dependents), then choices, then values."""
    if _is_switch(value):
        return 0
    p = params.itemByName(name)
    if p is not None and _choice_values(p) is not None:
        return 1
    return 2


def _same(expected: str, observed: str) -> bool:
    return expected.replace(" ", "").lower() == observed.replace(" ", "").lower()


def _entity_keys(entity: object, depth: int = 0) -> set[str]:
    """Identity keys of ``entity`` and of everything that owns it (body,
    sketch, component, occurrence path), for the safe_delete check."""
    keys: set[str] = set()
    if entity is None or depth > 4:
        return keys
    token = _get(entity, "entityToken")
    if isinstance(token, str) and token:
        keys.add(f"token:{token}")
    path = _get(entity, "fullPathName")
    if isinstance(path, str) and path:
        keys.add(f"occurrence:{path}")
    native = _get(entity, "nativeObject")
    if native is not None:
        keys |= _entity_keys(native, depth + 1)
    for owner in ("body", "parentSketch", "parentComponent", "component"):
        parent = _get(entity, owner)
        if parent is not None:
            keys |= _entity_keys(parent, depth + 1)
    context = _get(entity, "assemblyContext")
    while context is not None and depth < 4:
        name = _get(context, "fullPathName")
        if isinstance(name, str) and name:
            keys.add(f"occurrence:{name}")
        context = _get(context, "assemblyContext")
    return keys


def _own_keys(entity: object) -> set[str]:
    """Keys naming ``entity`` itself (not its owners)."""
    keys: set[str] = set()
    for candidate in (entity, _get(entity, "nativeObject")):
        token = _get(candidate, "entityToken")
        if isinstance(token, str) and token:
            keys.add(f"token:{token}")
    path = _get(entity, "fullPathName")
    if isinstance(path, str) and path:
        keys.add(f"occurrence:{path}")
    return keys


def _selected_entities(node: object) -> list[object]:
    """Every entity a setup's or operation's parameters select (CAD objects
    and the input geometry of curve selections)."""
    params = _get(node, "parameters")
    found: list[object] = []
    for p in _count_items(params) or []:
        raw = _get(p, "value")
        cad = adsk.cam.CadObjectParameterValue.cast(raw)
        if cad is not None:
            found.extend(cad.value)
            continue
        curves = adsk.cam.CadContours2dParameterValue.cast(raw)
        if curves is not None:
            selections = curves.getCurveSelections()
            for i in range(selections.count):
                found.extend(selections.item(i).inputGeometry)
    return found


_GEOMETRY_KEYS = ("DC", "LCF", "LB", "OAL", "NOF", "RE", "SIG", "TA", "NT")
"""Tool geometry fields that survive a save and reopen (``tip-diameter`` does
not: registry row 29)."""
_HEIGHTS = ("clearance", "retract", "feed", "top", "bottom")
_MACHINING_FEED_SCALE = 100.0
_MACHINING_RAPID_CM_S = 10.58
_MACHINING_TOOL_CHANGE_S = 1.5
_MANUFACTURE = "CAMEnvironment"
_OPEN_RETRY_S = 0.5


def _tool_json(tool: object) -> dict[str, object]:
    to_json = _get(tool, "toJson")
    if not callable(to_json):
        raise KitError("not_a_tool", "Pass a Fusion CAM tool")
    try:
        parsed = json.loads(str(to_json()))
    except ValueError as e:
        raise KitError("tool_unreadable", f"The tool's JSON did not parse: {e}") from e
    if not isinstance(parsed, dict):
        raise KitError("tool_unreadable", "The tool's JSON is not an object")
    return {str(k): v for k, v in parsed.items()}


def tool_identity(tool: object) -> dict[str, JSON]:
    """GUID plus the fields that stay put across save and reopen, and their
    digest (module-level twin of :meth:`Kit.tool_identity`)."""
    data = _tool_json(tool)
    geometry = data.get("geometry")
    shape: dict[str, JSON] = {}
    if isinstance(geometry, dict):
        for key in _GEOMETRY_KEYS:
            value = geometry.get(key)
            if isinstance(value, int | float | str) and not isinstance(value, bool):
                shape[key] = value
    guid = data.get("guid")
    post = data.get("post-process")
    number = post.get("number") if isinstance(post, dict) else None
    identity: dict[str, JSON] = {
        "guid": guid if isinstance(guid, str) else None,
        "type": str(data.get("type") or ""),
        "description": str(data.get("description") or ""),
        "product_id": str(data.get("product-id") or ""),
        "number": number
        if isinstance(number, int) and not isinstance(number, bool)
        else None,
        "geometry": shape,
    }
    text = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    identity["sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return identity


def operation_status(
    cam: adsk.cam.CAM | None, op: adsk.cam.Operation, *, completed: bool = True
) -> dict[str, JSON]:
    """One operation's toolpath verdict: ``valid``, ``empty`` (generated but
    no cut, machining time 0), ``warning`` (Fusion's text kept), ``invalid``,
    ``error`` or ``pending`` (generation not finished)."""
    error = str(_get(op, "error") or "")
    warning = str(_get(op, "warning") or "")
    has_path = bool(_get(op, "hasToolpath"))
    valid = bool(_get(op, "isToolpathValid"))
    seconds: float | None = None
    if cam is not None and has_path and valid:
        with contextlib.suppress(Exception):
            seconds = float(
                cam.getMachiningTime(
                    op,
                    _MACHINING_FEED_SCALE,
                    _MACHINING_RAPID_CM_S,
                    _MACHINING_TOOL_CHANGE_S,
                ).machiningTime
            )
    if bool(_get(op, "hasError")) or error:
        status = "error"
    elif not completed:
        status = "pending"
    elif not has_path or seconds == 0.0:
        status = "empty"
    elif not valid:
        status = "invalid"
    elif warning:
        status = "warning"
    else:
        status = "valid"
    return {
        "operation_id": int(op.operationId),
        "name": op.name,
        "strategy": op.strategy,
        "status": status,
        "machining_time_s": seconds,
        "warning": warning or None,
        "error": error or None,
    }


class Kit:
    """Helpers for Fusion code run through ``kit_python`` (the ``kit`` name).

    ``kit.remaining()`` is the time left in this call; the call stops with
    ``CallTimeout`` when it passes. Numbers in brackets cite the hazard
    registry row each helper guards against.
    """

    def __init__(
        self,
        *,
        deadline: float,
        cam: Callable[[], adsk.cam.CAM | None],
        design: Callable[[], adsk.fusion.Design | None],
        clock: Callable[[], float] = time.monotonic,
        pump_events: Callable[[], None] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        document: adsk.core.Document | None = None,
        active: Callable[[adsk.core.Document], bool] | None = None,
        bind: Callable[[adsk.core.Document], None] | None = None,
    ) -> None:
        """``cam`` and ``design`` look up the products of ``document``, the
        document this kit is bound to; ``active`` says whether a document is
        still Fusion's active one, and ``bind`` points the lookups at another
        document (``open_document``)."""
        self._deadline = deadline
        self._cam = cam
        self._design = design
        self._clock = clock
        self._pump_events = pump_events
        self._sleep = sleep
        self._document = document
        self._active = active
        self._bind = bind

    def __repr__(self) -> str:
        return "<kit helpers: camkit api search kit>"

    # -- time (rows 11, 12) -------------------------------------------------

    def remaining(self) -> float:
        """Seconds left before this call's ``timeout_s`` stops it."""
        return self._deadline - self._clock()

    def _check_time(self) -> None:
        if self._clock() >= self._deadline:
            raise CallTimeout("the call's timeout_s passed")

    def _check_document(self) -> None:
        doc, active = self._document, self._active
        if doc is None or active is None or active(doc):
            return
        name = getattr(doc, "name", "") or "the document"
        raise KitError(
            "document_switched",
            "The active document changed while this call waited; nothing more ran. "
            f"Activate {name} and run it again.",
        )

    def _check(self) -> None:
        self._check_time()
        self._check_document()

    def pump(self, timeout_s: float = 0.1) -> None:
        """Let Fusion process pending UI and background events for
        ``timeout_s`` seconds (use instead of ``time.sleep`` while waiting on
        Fusion) [11]. ``adsk.doEvents()`` can raise ``SystemError`` mid-wait;
        this catches it and keeps going. Stops with ``CallTimeout`` at the
        call's own timeout, and with ``KitError("document_switched")`` when
        another document became active while it waited."""
        until = self._clock() + max(0.0, timeout_s)
        while True:
            self._check()
            with contextlib.suppress(SystemError):
                (self._pump_events or adsk.doEvents)()
            self._check_document()
            if self._clock() >= until:
                return
            self._sleep(_PUMP_SLEEP_S)

    def _await(self, future: adsk.cam.GenerateToolpathFuture, until: float) -> bool:
        done = bool(future.isGenerationCompleted)
        while not done and self._clock() < until:
            self.pump(min(0.25, max(0.0, until - self._clock())))
            done = bool(future.isGenerationCompleted)
        return done

    def wait(
        self, future: adsk.cam.GenerateToolpathFuture, timeout_s: float | None = None
    ) -> dict[str, JSON]:
        """Wait for a toolpath generation you started with
        ``cam.generateToolpath(...)`` [4, 11].

        Waits on ``future.isGenerationCompleted`` while pumping events; it
        never polls an operation's ``isGenerating`` (that slows generation
        about ninefold, and the flag can read true after the path is valid).
        Returns ``{"completed", "seconds", "operations": [verdict, ...]}``,
        one verdict per operation as :meth:`status` gives it (``valid``,
        ``empty``, ``warning``, ``invalid``, ``error``, ``pending``).
        ``completed`` is False when ``timeout_s`` (default: the rest of the
        call) ran out first; generation goes on after the call ends, so wait
        again in a new call. Prefer :meth:`generate`, which starts one
        operation at a time."""
        started = self._clock()
        limit = self.remaining() if timeout_s is None else max(0.0, timeout_s)
        done = self._await(future, started + min(limit, max(0.0, self.remaining())))
        cam = self._cam()
        rows: list[JSON] = []
        for item in _count_items(_get(future, "operations")) or []:
            op = adsk.cam.Operation.cast(item)
            if op is not None:
                rows.append(operation_status(cam, op, completed=done))
        return {
            "completed": done,
            "seconds": round(self._clock() - started, 3),
            "operations": rows,
        }

    def generate(
        self,
        operations: Sequence[adsk.cam.Operation] | adsk.cam.Setup | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, JSON]:
        """Generate toolpaths one operation at a time and judge each [4, 5, 31,
        32]: ``operations`` (a list), a setup (its operations), or None (every
        operation). Each gets its own future, waited on as :meth:`wait` does;
        regenerate-all on complex parts was reported to crash.

        Returns ``{"completed", "seconds", "operations": [verdict, ...]}``
        with ``valid``, ``empty`` (generated but nothing cut), ``warning``
        (Fusion's message kept: "Top height is below the stock", lead
        collisions), ``invalid``, ``error``, ``pending`` (still generating
        when time ran out) or ``not_started`` (no time left). Run it again in
        a new call for the rest."""
        cam = self._need_cam()
        if operations is None:
            ops = self.operations()
        elif isinstance(operations, Sequence):
            ops = list(operations)
        else:
            ops = self.operations(operations)
        started = self._clock()
        until = started + min(
            self.remaining() if timeout_s is None else max(0.0, timeout_s),
            max(0.0, self.remaining()),
        )
        rows: list[JSON] = []
        complete = True
        for op in ops:
            if self._clock() >= until:
                complete = False
                rows.append({**operation_status(cam, op), "status": "not_started"})
                continue
            future = cam.generateToolpath(op)
            done = self._await(future, until)
            complete = complete and done
            rows.append(operation_status(cam, op, completed=done))
        return {
            "completed": complete,
            "seconds": round(self._clock() - started, 3),
            "operations": rows,
        }

    def status(self, op: adsk.cam.Operation) -> dict[str, JSON]:
        """One operation's toolpath verdict without generating [31, 32]:
        ``valid``, ``empty`` (machining time 0 or no path), ``warning`` (with
        Fusion's text), ``invalid`` or ``error``, plus its machining time."""
        return operation_status(self._cam(), op)

    # -- units (row 16) ---------------------------------------------------------

    def mm(self, cm: float) -> float:
        """Centimetres (Fusion's internal length unit) to millimetres [16]."""
        return cm * MM_PER_CM

    def cm(self, mm: float) -> float:
        """Millimetres to centimetres, for API calls that take lengths
        (``Point3D.create``, ``ValueInput.createByReal``, ``.value =``) [16].
        Setup WCS reads and feed parameters are already mm and mm/min."""
        return mm / MM_PER_CM

    # -- values ---------------------------------------------------------------

    def jsonable(self, value: object) -> JSON:
        """``value`` as JSON for ``result``: None, bool, int, finite float, str,
        lists and tuples, dicts with str keys, sets (sorted). Fusion values:
        Point/Vector/Matrix (2D and 3D) become ``asArray()`` lists and bounding
        boxes ``{"min", "max"}``, all in Fusion's own units (cm); Fusion
        collections (``count``/``item``) become lists. Any other Fusion object
        raises ``KitError("not_jsonable")`` naming where it sits: return its
        ``.name``, ``.entityToken`` or ``.operationId`` instead. ``result`` is
        converted this way automatically."""
        return jsonable(value)

    def same(self, a: object, b: object) -> bool:
        """Whether two Fusion objects are the same entity [38]. API objects are
        fresh wrappers on every access, so ``a is b`` is False for one entity;
        this compares with ``==`` (never raises)."""
        try:
            return bool(a == b)
        except Exception:
            return False

    # -- documents and products (rows 35-37) ------------------------------------

    def _need_cam(self) -> adsk.cam.CAM:
        cam = self._cam()
        if cam is None:
            raise KitError(
                "no_cam_product",
                "This document has no Manufacture (CAM) product yet; kit.cam() "
                "creates it (in a mode='write' call).",
            )
        return cam

    def cam(self) -> adsk.cam.CAM:
        """The document's CAM product, entering the Manufacture workspace once
        when the design has none yet [35] (a fresh design gains its CAM
        product only then, and ``itemByProductType`` raises instead of
        returning None). Entering Manufacture changes the document: use a
        ``mode='write'`` call."""
        cam = self._cam()
        if cam is not None:
            return cam
        # Activating the workspace acts on the active document, not the bound one.
        self._check_document()
        ui = adsk.core.Application.get().userInterface
        workspace = ui.workspaces.itemById(_MANUFACTURE)
        if workspace is None or not workspace.activate():
            raise KitError("no_cam_product", "Could not open the Manufacture workspace")
        cam = self._cam()
        if cam is None:
            raise KitError("no_cam_product", "Manufacture opened but no CAM product")
        return cam

    def open_document(
        self, file_id: str, timeout_s: float = 30.0
    ) -> adsk.core.Document:
        """Open a hub file by its id (``dataFile.id``, a lineage URN) and make
        it the active document [36, 37]. Right after Fusion starts,
        ``app.data.findFileById`` raises "file not found" for about 20 s while
        the hub loads; this retries for up to ``timeout_s``. The opened
        document is activated (workspace switches fail until it is). Use a
        ``mode='write'`` call; ``doc`` and ``design`` in this call still name
        the document that was active when it started, while the ``kit``
        helpers work on the opened one from here on."""
        app = adsk.core.Application.get()
        until = self._clock() + max(0.0, min(timeout_s, self.remaining()))
        last = ""
        while True:
            try:
                found = app.data.findFileById(file_id)
            except Exception as e:
                found, last = None, str(e) or type(e).__name__
            if found is not None:
                break
            if self._clock() >= until:
                raise KitError(
                    "file_not_found",
                    f"No hub file {file_id!r} after {timeout_s:g} s ({last or 'none'})",
                )
            self.pump(_OPEN_RETRY_S)
        document = app.documents.open(found, True)
        if document is None:
            raise KitError("open_failed", f"Fusion did not open {file_id!r}")
        self._document = document
        if self._bind is not None:
            self._bind(document)
        document.activate()
        return document

    # -- CAM lookups -------------------------------------------------------------

    def operations(
        self, setup: str | int | adsk.cam.Setup | None = None
    ) -> list[adsk.cam.Operation]:
        """Every operation of the document, in browser order, including those in
        folders and patterns; with ``setup`` (a name, operationId or Setup) only
        that setup's. Operations only: setups, folders and patterns are not in
        the list."""
        cam = self._need_cam()
        source: object = cam.allOperations
        if setup is not None:
            chosen = setup if not isinstance(setup, str | int) else self.setup(setup)
            source = chosen.allOperations
        out: list[adsk.cam.Operation] = []
        for item in _count_items(source) or []:
            op = adsk.cam.Operation.cast(item)
            if op is not None:
                out.append(op)
        return out

    def setup(self, name_or_id: str | int) -> adsk.cam.Setup:
        """One setup by exact name (str) or ``operationId`` (int). Raises
        ``KitError`` ``not_found`` (listing the setups) or ``ambiguous_name``
        when two setups share the name (pass the id then)."""
        cam = self._need_cam()
        found = [
            s
            for s in (adsk.cam.Setup.cast(i) for i in _count_items(cam.setups) or [])
            if s is not None
        ]
        if isinstance(name_or_id, int) and not isinstance(name_or_id, bool):
            hits = [s for s in found if s.operationId == name_or_id]
        else:
            hits = [s for s in found if s.name == str(name_or_id)]
        if len(hits) == 1:
            return hits[0]
        listing = ", ".join(f"{s.operationId} {s.name!r}" for s in found[:30])
        if not hits:
            near = difflib.get_close_matches(str(name_or_id), [s.name for s in found])
            hint = f" Did you mean {near[0]!r}?" if near else ""
            raise KitError(
                "not_found",
                f"No setup {name_or_id!r}.{hint} Setups: {listing or '(none)'}",
            )
        ids = ", ".join(str(s.operationId) for s in hits)
        raise KitError(
            "ambiguous_name", f"{len(hits)} setups are named {name_or_id!r} (ids {ids})"
        )

    def find_operation(self, path: str) -> adsk.cam.Operation:
        """One operation by its browser path ``"Setup / Folder / Operation"``
        (exact names joined by ``" / "``), as ``camkit`` listings print it.
        Raises ``KitError`` ``not_found`` (with near matches) or
        ``ambiguous_path``."""
        cam = self._need_cam()
        walk = _get(
            upstream.module("commands.mcpServer.tools._cam_common"), "walk_cam_tree"
        )
        if not callable(walk):
            raise KitError("host_error", "The CAM tree walk is unavailable")
        nodes = [n for n in walk(cam) if _get(n, "kind") == "operation"]
        hits = [n for n in nodes if _get(n, "path") == path]
        if len(hits) == 1:
            op = adsk.cam.Operation.cast(_get(hits[0], "obj"))
            if op is not None:
                return op
        if len(hits) > 1:
            raise KitError(
                "ambiguous_path",
                f"{len(hits)} operations have the path {path!r}; use their operationId",
            )
        near = difflib.get_close_matches(
            path, [str(_get(n, "path")) for n in nodes], n=3
        )
        raise KitError(
            "not_found",
            f"No operation at {path!r}."
            + (f" Did you mean {', '.join(repr(p) for p in near)}?" if near else ""),
        )

    def unique_name(self, base: str, kind: str = "operation") -> str:
        """``base``, or ``"base (2)"``, ``"base (3)"``... if taken [17]. Fusion
        renames a clashing setup or operation silently ("name (2)"), so pick
        the name first, set it on the input and read it back. ``kind``:
        ``"operation"`` (unique across the document) or ``"setup"``."""
        if kind not in ("operation", "setup"):
            raise KitError("invalid_input", "kind must be 'operation' or 'setup'")
        cam = self._cam()
        source: object = None
        if cam is not None:
            source = cam.allOperations if kind == "operation" else cam.setups
        taken = {str(_get(n, "name")) for n in _count_items(source) or []}
        if base not in taken:
            return base
        n = 2
        while f"{base} ({n})" in taken:
            n += 1
        return f"{base} ({n})"

    # -- tools (rows 18, 19, 29, 34) -------------------------------------------

    def tool(self, guid: str) -> adsk.cam.Tool:
        """The document library's tool with this GUID (exact) [18]. Never match
        tools by description: "1.5mm" and "15mm" read alike once punctuation
        goes. Raises ``KitError`` ``not_found`` or ``ambiguous_guid``."""
        library = self._need_cam().documentToolLibrary
        hits = [
            library.item(i)
            for i in range(library.count)
            if _tool_json(library.item(i)).get("guid") == guid
        ]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise KitError(
                "ambiguous_guid", f"{len(hits)} document tools share the GUID {guid}"
            )
        raise KitError("not_found", f"No document tool has the GUID {guid}")

    def tool_identity(self, tool: adsk.cam.Tool) -> dict[str, JSON]:
        """What identifies a tool across save and reopen [29]: GUID, type,
        description, product id, number and the stable geometry fields (mm or
        the library's own unit), with their ``sha256``. Fusion rewrites
        ``tip-diameter``, ``GRADE`` and preset ``f_n`` on save, so a digest of
        the whole JSON changes with no edit; compare this instead."""
        return tool_identity(tool)

    def preset(self, tool: adsk.cam.Tool, name: str) -> adsk.cam.ToolPreset:
        """The tool's preset with exactly this name [19].
        ``ToolPresets.itemsByName`` is a case-insensitive wildcard match."""
        hits = [p for p in tool.presets.itemsByName(name) if p.name == name]
        if len(hits) != 1:
            raise KitError(
                "not_found" if not hits else "ambiguous_name",
                f"{len(hits)} presets are named exactly {name!r}",
            )
        return hits[0]

    def strategy_allowed(self, strategy: str) -> bool:
        """Whether this seat may generate ``strategy`` (``'adaptive'``,
        ``'pocket2d'``...) [34]; some need an extension licence. Raises
        ``KitError("unknown_strategy")`` for a name Fusion does not know."""
        try:
            found = adsk.cam.OperationStrategy.createFromString(strategy)
        except Exception as e:
            raise KitError("unknown_strategy", f"{strategy!r}: {e}") from e
        return bool(found.isGenerationAllowed)

    def add_operation(
        self,
        setup: str | int | adsk.cam.Setup,
        strategy: str,
        *,
        name: str,
        tool: adsk.cam.Tool,
        preset: str | None = None,
        params: Mapping[str, object] | None = None,
    ) -> dict[str, JSON]:
        """Create an operation the proven way [17, 19, 20, 34, 42]: check the
        strategy is allowed, a free name (:meth:`unique_name`), tool first,
        then the exact preset, then ``params`` written on the
        ``OperationInput`` before ``add()`` (0.14 s each on a created
        operation), generation skipped. Selections come after (they are not
        on the input). Returns ``{"operation_id", "name", "params"}`` where
        ``params`` is :meth:`set_params`' report; the operation is
        ``kit.find_operation`` -able or ``adsk.cam`` by id."""
        if not self.strategy_allowed(strategy):
            raise KitError(
                "strategy_not_entitled", f"This seat may not generate {strategy!r}"
            )
        chosen = setup if not isinstance(setup, str | int) else self.setup(setup)
        free = self.unique_name(name)
        op_input = chosen.operations.createInput(strategy)
        op_input.tool = tool
        if preset is not None:
            op_input.toolPreset = self.preset(tool, preset)
        report = self.set_params(op_input, params or {})
        op_input.displayName = free
        op_input.generationMode = int(adsk.cam.AutomaticGenerationModes.SkipGeneration)
        made = chosen.operations.add(op_input)
        return {
            "operation_id": int(made.operationId),
            "name": made.name,
            "params": report,
        }

    # -- geometry -------------------------------------------------------------

    def face(self, ref: Mapping[str, object]) -> adsk.fusion.BRepFace:
        """The face a kit ``FaceRef`` names (``occurrence_path``,
        ``body_revision``, ``face_index``; pass ``dataclasses.asdict(ref)``
        through ``args``) [39]. Refuses with ``KitError("revision_changed")``
        when the body changed since the reference was read, so a stale index
        never selects the wrong face. In an occurrence the face comes back in
        its assembly context, ready to select in CAM."""
        path = ref.get("occurrence_path")
        revision = ref.get("body_revision")
        index = ref.get("face_index")
        if not isinstance(path, str) or not isinstance(revision, str):
            raise KitError(
                "invalid_ref", "Pass occurrence_path and body_revision strings"
            )
        if not isinstance(index, int) or isinstance(index, bool) or index < 0:
            raise KitError("invalid_ref", "Pass face_index, an int >= 0")
        design = self._design()
        if design is None:
            raise KitError("no_active_design", "No active design")
        found = targets.resolve(design, path)
        if isinstance(found, targets.Refusal):
            raise KitError(found.code, found.message)
        body = found.body
        if body.revisionId != revision:
            raise KitError(
                "revision_changed",
                f"The body changed (revision {body.revisionId}, the reference has "
                f"{revision}); read its faces again",
            )
        if index >= body.faces.count:
            raise KitError(
                "invalid_ref",
                f"face_index {index} is past the body's {body.faces.count} faces",
            )
        face = body.faces.item(index)
        if found.occurrence is not None:
            return face.createForAssemblyContext(found.occurrence)
        return face

    # -- writes ------------------------------------------------------------------

    def mark_owned(
        self,
        entity: adsk.core.Base,
        *,
        workspace_id: str,
        logical_id: str,
        mutation_id: str,
    ) -> dict[str, str]:
        """Stamp the kit's ownership attributes (group ``toolpath.camkit``:
        ``workspace_id``, ``logical_id``, ``mutation_id``) on a setup,
        operation or any entity with ``attributes``, and return them as read
        back. Kit tools then treat it as theirs (``kit_find_owned``); use the
        job's workspace id so ``job.verify()`` sees it. Raises
        ``KitError("write_unverified")`` when the read-back differs."""
        values = {
            "workspace_id": workspace_id,
            "logical_id": logical_id,
            "mutation_id": mutation_id,
        }
        bad = [k for k, v in values.items() if not v or len(v) > _MAX_ATTRIBUTE_CHARS]
        if bad:
            raise KitError("invalid_input", f"Pass 1..200 characters for {bad}")
        raw = _get(entity, "attributes")
        if raw is None or not callable(_get(raw, "itemsByGroup")):
            raise KitError("no_attributes", "This entity takes no attributes")
        attrs = cast(_Attributes, raw)
        for key in _OWNED_KEYS:
            existing = attrs.itemByName(ATTRIBUTE_GROUP, key)
            if existing is not None:
                existing.value = values[key]
            else:
                attrs.add(ATTRIBUTE_GROUP, key, values[key])
        landed = {a.name: a.value for a in attrs.itemsByGroup(ATTRIBUTE_GROUP)}
        if any(landed.get(k) != values[k] for k in _OWNED_KEYS):
            raise KitError("write_unverified", f"Attributes read back as {landed}")
        return {k: landed[k] for k in _OWNED_KEYS}

    def set_params(
        self, target: object, values: Mapping[str, object]
    ) -> dict[str, JSON]:
        """Write CAM parameters on an operation, setup or ``OperationInput``
        the proven way, and say what changed [20-23, 28].

        Order: switches (bools) first, because they unlock their dependents
        (``doMultipleDepths`` before ``maximumStepdown``), then choices, then
        the rest. Values: ``True``/``False``; a choice by its value, quoted for
        you (``"from stock top"`` is written ``'from stock top'``) and checked
        against the parameter's ``getChoices()``; a text parameter's value,
        quoted and escaped for you; an expression string with
        units (``"1.5 mm"``, ``"7500 rpm"``, ``"tool_feedCutting/3"``). A bare
        number for a length is refused (``unit_required``): Fusion would read
        it in cm. Each write is read back and its ``error`` checked. Returns
        ``{"changed": {name: {"before", "after"}}, "unchanged": [...],
        "failed": {name: reason}, "mismatched": {name: {"written", "read",
        "editable"}}}``; one failure does not stop the others. Assigning a
        tool resets the preset's values: set the tool and preset first."""
        params = _parameters(target)
        known: list[str] | None = None
        changed: dict[str, JSON] = {}
        unchanged: list[JSON] = []
        failed: dict[str, JSON] = {}
        mismatched: dict[str, JSON] = {}
        order = sorted(values, key=lambda n: (_rank(params, n, values[n]), n))
        for name in order:
            self._check_time()
            p = params.itemByName(name)
            if p is None:
                known = known if known is not None else _names(params)
                near = difflib.get_close_matches(name, known, n=3)
                failed[name] = "no such parameter" + (
                    f"; did you mean {', '.join(near)}?" if near else ""
                )
                continue
            before = p.expression
            try:
                expression = _expression(p, values[name])
                p.expression = expression
            except KitError as e:
                failed[name] = e.message
                continue
            except Exception as e:
                failed[name] = str(e) or type(e).__name__
                continue
            if p.error:
                failed[name] = p.error
            after = p.expression
            if not _same(expression, after):
                mismatched[name] = {
                    "written": expression,
                    "read": after,
                    "editable": bool(p.isEditable),
                }
            if after != before:
                changed[name] = {"before": before, "after": after}
            else:
                unchanged.append(name)
        return {
            "changed": changed,
            "unchanged": unchanged,
            "failed": failed,
            "mismatched": mismatched,
        }

    def set_heights(
        self,
        target: object,
        *,
        clearance: tuple[str, str],
        retract: tuple[str, str],
        feed: tuple[str, str] | None,
        top: tuple[str, str],
        bottom: tuple[str, str],
    ) -> dict[str, JSON]:
        """Set all five heights explicitly [24], each as ``(mode, offset)``, for
        example ``top=("from stock top", "0 mm")``. Unset heights keep the
        user's defaults, and some strategies measure "from top" off the stock
        top. ``feed=None`` for strategies without a feed height (adaptive,
        flat). Writes through :meth:`set_params` (modes before offsets), then
        reads ``<height>Height_value`` back and adds ``order_problems`` when
        feed is not under retract or clearance is below retract."""
        chosen = {
            "clearance": clearance,
            "retract": retract,
            "feed": feed,
            "top": top,
            "bottom": bottom,
        }
        values: dict[str, object] = {}
        for height, pair in chosen.items():
            if pair is None:
                continue
            mode, offset = pair
            values[f"{height}Height_mode"] = mode
            values[f"{height}Height_offset"] = offset
        report = self.set_params(target, values)
        params = _parameters(target)
        levels: dict[str, float] = {}
        for height in _HEIGHTS:
            p = params.itemByName(f"{height}Height_value")
            value = (
                adsk.cam.FloatParameterValue.cast(p.value) if p is not None else None
            )
            if value is not None:
                levels[height] = value.value * MM_PER_CM
        problems: list[JSON] = []
        if {"feed", "retract"} <= set(levels) and levels["feed"] > levels["retract"]:
            problems.append("feed height is above the retract height")
        if {"clearance", "retract"} <= set(levels) and levels["clearance"] < levels[
            "retract"
        ]:
            problems.append("clearance height is below the retract height")
        if {"top", "bottom"} <= set(levels) and levels["bottom"] > levels["top"]:
            problems.append("bottom height is above the top height")
        return {
            **report,
            "heights_mm": {k: v for k, v in levels.items()},
            "order_problems": problems,
        }

    def safe_delete(self, entity: adsk.core.Base) -> bool:
        """Delete ``entity`` unless a setup or operation selects it or something
        it owns [1]: deleting selected geometry, then selecting again, crashed
        Fusion. Covers bodies, faces, edges, sketches and their curves and
        points, occurrences and components; setups, operations and folders
        are deleted directly. Raises ``KitError("selected_by_cam")`` naming
        the users, otherwise returns what ``deleteMe()`` returned."""
        kind = _object_type(entity) or ""
        delete = _get(entity, "deleteMe")
        if not callable(delete):
            raise KitError("not_deletable", f"{kind or 'this'} has no deleteMe()")
        if not kind.startswith("adsk::cam::"):
            mine = _own_keys(entity)
            if not mine:
                raise KitError(
                    "identity_unknown",
                    f"Cannot tell whether CAM selects this {kind}; it has no "
                    "entityToken. Not deleted.",
                )
            users = self._selecting(mine)
            if users:
                raise KitError(
                    "selected_by_cam",
                    f"{', '.join(users[:10])} select this {kind} or geometry it "
                    "owns. Not deleted: change or delete those first.",
                )
        return bool(delete())

    def _selecting(self, keys: set[str]) -> list[str]:
        cam = self._cam()
        if cam is None:
            return []
        nodes: list[object] = list(_count_items(cam.setups) or [])
        nodes += list(_count_items(cam.allOperations) or [])
        users: list[str] = []
        for node in nodes:
            self._check_time()
            for selected in _selected_entities(node):
                if keys & _entity_keys(selected):
                    users.append(str(_get(node, "name")))
                    break
        return users


def kit_names() -> Sequence[str]:
    """The public helper names (for listings and tests)."""
    return sorted(n for n in dir(Kit) if not n.startswith("_"))
