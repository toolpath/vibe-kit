"""The executor's client side: build translated CAM-export passes as native
Fusion operations through the ``kit_exec_*`` host tools.

    from camkit.cam_export.translate import translate_setups
    from camkit.fusion import Fusion

    with Fusion.connect() as fusion:
        prepared = fusion.prepare_setup(name, target, wcs=setup.wcs, ...)
        for t in setup_translation.passes:
            for spec in t.operations:
                outcome = fusion.execute_operation(prepared.setup_id, target, spec, ...)

Every pass's operation is its own call: a refusal for one (``outcome.status ==
"refused"`` with ``outcome.code``) leaves the others alone. Geometry goes in as
the export states it, in part coordinates (mm); the host draws it into a
hidden, owned "Toolpath helper geometry" component placed like the target.
Generation launches ``cam_generate`` per operation and waits on its future
through ``cam_get_status`` (never per-operation ``isGenerating``).

Ported from toolpath/f360-experiments (``tp_import/fusion.py``), typed.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from camkit._json import (
    JSONValue,
    arr,
    boolean,
    integer,
    number,
    obj,
    opt,
    string,
    to_json_value,
)
from camkit._json import field as required
from camkit.cam_export.translate import (
    CurveSelection,
    CylinderSelection,
    OperationSpec,
    ParameterWrite,
    PointSelection,
    Selection,
    SheetSelection,
)
from camkit.cam_export.translate.passes import Arc, Chain, PassFeeds
from camkit.errors import CamKitError, FusionError, InvalidInput
from camkit.geometry import Frame, Vec3
from camkit.ids import DocumentHandle

from .client import HostCaller
from .records import CaptureTarget, OperationRecord, SetupRecord

UNCERTAIN_OR_SESSION = frozenset(
    {"fusion_unavailable", "stale_document", "host_incompatible", "host_timeout"}
)
"""Errors that are no refusal: the call may have landed, or never reached a
document the caller meant."""
PREPARE_TIMEOUT_S = 300.0
OPERATION_TIMEOUT_S = 120.0

type ExecStatus = Literal["created", "refused"]
type StockMode = Literal["box", "continue"]
"""A setup's stock: the export's initial box, or what the setup before it left."""
type GenerationState = Literal["valid", "empty", "invalid", "timeout", "missing"]


@dataclass(frozen=True, slots=True)
class Ownership:
    """The ``toolpath.camkit`` attributes stamped on what the executor makes:
    each setup and operation carries its own ``logical_id``."""

    workspace_id: str
    logical_id: str
    mutation_id: str

    def arguments(self) -> dict[str, JSONValue]:
        return {
            "workspace_id": self.workspace_id,
            "logical_id": self.logical_id,
            "mutation_id": self.mutation_id,
        }


@dataclass(frozen=True, slots=True)
class ExecTool:
    """A document library entry, identified by its index and canonical JSON digest."""

    index: int
    entry_sha256: str


# -- encoding -----------------------------------------------------------------------------


def _vec(v: Vec3) -> list[JSONValue]:
    return [v.x, v.y, v.z]


def encode_frame(f: Frame) -> dict[str, JSONValue]:
    return {
        "origin_mm": _vec(f.origin),
        "x_axis": _vec(f.x_axis),
        "z_axis": _vec(f.z_axis),
    }


def _chain(c: Chain, reversed_: bool) -> dict[str, JSONValue]:
    pieces: list[JSONValue] = []
    for q in c.pieces:
        pts: list[JSONValue] = [_vec(p) for p in q.points]
        pieces.append({"arc": pts} if isinstance(q, Arc) else {"line": pts})
    return {"closed": c.closed, "reversed": reversed_, "pieces": pieces}


def encode_selection(selection: Selection) -> dict[str, JSONValue]:
    """A spec's selection as the host reads it (part mm)."""
    match selection:
        case CurveSelection():
            chains: list[JSONValue] = [
                _chain(s.chain, s.reversed) for s in selection.chains
            ]
            return {"kind": "curves", "param": selection.param, "chains": chains}
        case PointSelection():
            points: list[JSONValue] = [_vec(p) for p in selection.points]
            return {"kind": "points", "param": selection.param, "points": points}
        case SheetSelection():
            return {
                "kind": "sheet",
                "param": selection.param,
                "step": selection.step,
                "as_faces": selection.as_faces,
            }
        case CylinderSelection():
            pts: list[JSONValue] = [_vec(p) for p in selection.points]
            return {
                "kind": "cylinders",
                "param": selection.param,
                "points": pts,
                "tolerance_mm": selection.tolerance,
            }


def encode_spec(
    spec: OperationSpec, extra: Sequence[ParameterWrite] = ()
) -> dict[str, JSONValue]:
    """An operation spec (plus ``extra`` writes, such as feeds) as the host reads it."""
    writes: list[JSONValue] = [
        {"name": w.name, "value": w.value, "stage": w.stage}
        for w in (*spec.writes, *extra)
    ]
    return {
        "name": spec.name,
        "strategy": spec.strategy,
        "writes": writes,
        "selection": None
        if spec.selection is None
        else encode_selection(spec.selection),
        "shaft_and_holder_mode": spec.shaft_and_holder_mode,
        **(
            {}
            if spec.tool_orientation is None
            else {"tool_orientation": encode_frame(spec.tool_orientation)}
        ),
    }


def feed_writes(
    feeds: PassFeeds, ramp_deg: float, strategy: str
) -> tuple[ParameterWrite, ...]:
    """The pass's feeds and speeds as operation parameters, written after the
    preset (stage 'optional': a strategy lacking one skips it). A drill cycle
    feeds at its plunge rate, so the cutting feed goes there. The ramp turns at
    the cutting speed, as tp-rs's does."""

    def mm_min(v: float) -> str:
        return f"{v:.6f} mm/min"

    rpm = f"{feeds.spindle_rpm:.6f} rpm"
    drilling = strategy == "drill"
    values: list[tuple[str, str]] = [
        ("tool_spindleSpeed", rpm),
        ("tool_rampSpindleSpeed", rpm),
        ("tool_feedCutting", mm_min(feeds.cutting_feed_rate)),
        ("tool_feedEntry", mm_min(feeds.cutting_feed_rate)),
        ("tool_feedExit", mm_min(feeds.cutting_feed_rate)),
        ("tool_feedRamp", mm_min(feeds.ramp_feed_rate)),
        (
            "tool_feedPlunge",
            mm_min(feeds.cutting_feed_rate if drilling else feeds.ramp_feed_rate),
        ),
    ]
    if feeds.retract_feed_rate is not None:
        values.append(("tool_feedRetract", mm_min(feeds.retract_feed_rate)))
    values.append(("tool_rampAngle", f"{ramp_deg} deg"))
    return tuple(
        ParameterWrite(name, value, value.rpartition(" ")[2], "optional")
        for name, value in values
    )


# -- records ------------------------------------------------------------------------------


def _json_map(value: object, path: str) -> Mapping[str, JSONValue]:
    out = to_json_value(value, path)
    if not isinstance(out, dict):
        raise FusionError("host_error", f"{path} is not an object")
    return out


@dataclass(frozen=True, slots=True)
class DrawingRow:
    key: str
    kind: str | None
    status: str
    """``drawn``, ``present``, ``nothing_to_draw`` or ``failed``."""
    message: str | None
    detail: Mapping[str, JSONValue] = field(repr=False)

    @classmethod
    def decode(cls, value: object, path: str) -> DrawingRow:
        d = obj(value, path)
        return cls(
            key=required(d, "key", path, string),
            kind=opt(d, "kind", path, string),
            status=required(d, "status", path, string),
            message=opt(d, "message", path, string),
            detail=_json_map(value, path),
        )


@dataclass(frozen=True, slots=True)
class SheetRow:
    entry: str
    status: str
    faces: int | None
    message: str | None

    @classmethod
    def decode(cls, value: object, path: str) -> SheetRow:
        d = obj(value, path)
        return cls(
            entry=required(d, "entry", path, string),
            status=required(d, "status", path, string),
            faces=opt(d, "faces", path, integer),
            message=opt(d, "message", path, string),
        )


@dataclass(frozen=True, slots=True)
class PreparedSetup:
    """The owned setup and the helper geometry drawn for its operations."""

    setup: SetupRecord
    helper_path: str
    helper_created: bool
    helper_visible: bool
    drawings: tuple[DrawingRow, ...]
    sheets: tuple[SheetRow, ...]
    body_revision_after: str

    @property
    def setup_id(self) -> int:
        return int(self.setup.setup_id)

    @classmethod
    def decode(cls, value: object) -> PreparedSetup:
        d = obj(value, "prepare")
        helper = obj(required(d, "helper", "prepare", lambda v, p: v), "prepare.helper")
        return cls(
            setup=SetupRecord.decode(
                required(d, "setup", "prepare", lambda v, p: v), "setup"
            ),
            helper_path=required(helper, "occurrence_path", "prepare.helper", string),
            helper_created=required(helper, "created", "prepare.helper", boolean),
            helper_visible=required(helper, "visible", "prepare.helper", boolean),
            drawings=tuple(
                DrawingRow.decode(r, f"prepare.drawings[{i}]")
                for i, r in enumerate(arr(d.get("drawings", []), "prepare.drawings"))
            ),
            sheets=tuple(
                SheetRow.decode(r, f"prepare.sheets[{i}]")
                for i, r in enumerate(arr(d.get("sheets", []), "prepare.sheets"))
            ),
            body_revision_after=required(d, "body_revision_after", "prepare", string),
        )


@dataclass(frozen=True, slots=True)
class OperationOutcome:
    """One spec's outcome: the operation made and read back, or the refusal.

    ``code`` is the host's refusal code (``parameter_refused``,
    ``selection_failed``, ``strategy_not_entitled``, ``unknown_strategy``,
    ``preset_missing``, ``tool_changed``, ``name_clash``, ``operation_failed``...);
    nothing of a refused spec stays in the document."""

    name: str
    strategy: str
    status: ExecStatus
    code: str | None
    message: str | None
    elapsed_s: float
    operation: OperationRecord | None = None
    selection: Mapping[str, JSONValue] | None = field(default=None, repr=False)
    skipped: tuple[str, ...] = ()
    """Optional writes the strategy lacks."""
    mismatches: tuple[Mapping[str, JSONValue], ...] = ()
    """Writes that read back otherwise than written."""
    shaft_and_holder_mode: str | None = None
    placement_error: str | None = None
    """Why an operation asked to go before another stayed where Fusion added
    it (last in the setup); None when it moved or was not asked to."""

    @property
    def ok(self) -> bool:
        return self.status == "created"


@dataclass(frozen=True, slots=True)
class ToolpathStats:
    operation_id: int
    found: bool
    name: str | None = None
    strategy: str | None = None
    operation_state: int | None = None
    has_toolpath: bool | None = None
    is_toolpath_valid: bool | None = None
    machining_time_s: float | None = None
    feed_time_s: float | None = None
    feed_distance_mm: float | None = None
    rapid_distance_mm: float | None = None
    error: str | None = None
    warning: str | None = None

    @classmethod
    def decode(cls, value: object, path: str) -> ToolpathStats:
        d = obj(value, path)
        return cls(
            operation_id=required(d, "operation_id", path, integer),
            found=required(d, "found", path, boolean),
            name=opt(d, "name", path, string),
            strategy=opt(d, "strategy", path, string),
            operation_state=opt(d, "operation_state", path, integer),
            has_toolpath=opt(d, "has_toolpath", path, boolean),
            is_toolpath_valid=opt(d, "is_toolpath_valid", path, boolean),
            machining_time_s=opt(d, "machining_time_s", path, number),
            feed_time_s=opt(d, "feed_time_s", path, number),
            feed_distance_mm=opt(d, "feed_distance_mm", path, number),
            rapid_distance_mm=opt(d, "rapid_distance_mm", path, number),
            error=opt(d, "error", path, string),
            warning=opt(d, "warning", path, string),
        )

    @property
    def state(self) -> GenerationState:
        if not self.found:
            return "missing"
        if self.operation_state != 0 or self.is_toolpath_valid is not True:
            return "invalid"
        if not self.has_toolpath or not self.machining_time_s:
            return "empty"
        return "valid"


@dataclass(frozen=True, slots=True)
class GenerationOutcome:
    """One operation's generation: launched, waited for, and its result."""

    operation_id: int
    address: str
    state: GenerationState
    elapsed_s: float
    handle: str | None
    stats: ToolpathStats | None
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.state == "valid"


# -- calls --------------------------------------------------------------------------------


def box_in_wcs(wcs: Frame, lower: Vec3, upper: Vec3) -> tuple[Vec3, Vec3]:
    """A part-axis box as the WCS-aligned box around its corners, WCS coordinates."""
    corners = [
        wcs.to_local_point(Vec3(x, y, z))
        for x in (lower.x, upper.x)
        for y in (lower.y, upper.y)
        for z in (lower.z, upper.z)
    ]
    return (
        Vec3(
            min(c.x for c in corners),
            min(c.y for c in corners),
            min(c.z for c in corners),
        ),
        Vec3(
            max(c.x for c in corners),
            max(c.y for c in corners),
            max(c.z for c in corners),
        ),
    )


def prepare_setup(
    host: HostCaller,
    name: str,
    target: CaptureTarget,
    *,
    wcs: Frame,
    stock_lower: Vec3,
    stock_upper: Vec3,
    owner: Ownership,
    specs: Sequence[OperationSpec] = (),
    sheets: Mapping[str, bytes] | None = None,
    document: DocumentHandle | str,
    setup_id: int | None = None,
    stock_mode: StockMode = "box",
    previous_setup_id: int | None = None,
) -> PreparedSetup:
    """Create the owned setup for an export setup and draw every selection of
    ``specs`` (and import ``sheets``, export entry -> STEP bytes) into the
    hidden helper geometry before any operation exists.

    ``wcs`` and the stock box are in part coordinates, as the export states
    them; they are placed through the target's transform. The stock is the
    WCS-aligned box around the part box's corners.

    ``stock_mode="continue"`` takes the stock the setup ``previous_setup_id``
    left instead of the box; the host refuses it unless that setup is the last
    in the CAM tree. Where the body has no face or edge along a WCS axis, or no
    stock box point at its origin, the host selects construction lines drawn
    in the helper geometry (``wcs`` goes along in part mm for them). A spec's
    ``tool_orientation`` is drawn as lines there too.

    With ``setup_id``, no setup is created: that existing setup (named
    ``name``, unmarked or carrying ``owner``'s markers) is stamped and the
    helper geometry is made where absent; repeating it changes nothing."""
    to_world = target.transform
    world = Frame(
        origin=to_world.point(wcs.origin),
        x_axis=to_world.direction(wcs.x_axis),
        z_axis=to_world.direction(wcs.z_axis),
    )
    lo, hi = box_in_wcs(wcs, stock_lower, stock_upper)
    drawings: list[JSONValue] = [
        {
            "key": s.name,
            **(
                {}
                if s.selection is None
                else {"selection": encode_selection(s.selection)}
            ),
            **(
                {}
                if s.tool_orientation is None
                else {"tool_orientation": encode_frame(s.tool_orientation)}
            ),
        }
        for s in specs
        if s.selection is not None or s.tool_orientation is not None
    ]
    sheet_rows: list[JSONValue] = [
        {"entry": entry, "step_text": data.decode("utf-8", "replace")}
        for entry, data in (sheets or {}).items()
    ]
    payload = host.call(
        "kit_exec_prepare",
        {
            "name": name,
            "target": target.occurrence_path,
            "revision": target.body_revision,
            "origin_mm": _vec(world.origin),
            "x_axis": _vec(world.x_axis),
            "z_axis": _vec(world.z_axis),
            "stock_wcs_lower_mm": _vec(lo),
            "stock_wcs_upper_mm": _vec(hi),
            **owner.arguments(),
            "drawings": drawings,
            "sheets": sheet_rows,
            "wcs_part": encode_frame(wcs),
            **({} if setup_id is None else {"setup_id": setup_id}),
            **(
                {}
                if stock_mode == "box"
                else {"stock_mode": stock_mode, "previous_setup_id": previous_setup_id}
            ),
        },
        document=document,
        timeout_s=PREPARE_TIMEOUT_S,
    )
    return PreparedSetup.decode(payload)


def execute_operation(
    host: HostCaller,
    setup_id: int,
    target: CaptureTarget,
    spec: OperationSpec,
    *,
    tool: ExecTool,
    owner: Ownership,
    preset: str | None = None,
    feeds: Sequence[ParameterWrite] = (),
    document: DocumentHandle | str,
    before: int | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> OperationOutcome:
    """Create one operation from ``spec``; a host refusal is an outcome
    (``status="refused"``), not an exception, so one pass never stops the rest.
    ``before``: a kit operation of the workspace in the same setup the new one
    is moved before (its plan position); without it Fusion adds it last.
    Transport and session errors still raise: ``fusion_unavailable``,
    ``stale_document``, ``host_incompatible`` and ``host_timeout``, after which
    the operation may or may not exist (resolve it from its markers)."""
    started = clock()
    args: dict[str, JSONValue] = {
        "setup_id": setup_id,
        "target": target.occurrence_path,
        "revision": target.body_revision,
        "spec": encode_spec(spec, feeds),
        "tool_index": tool.index,
        "tool_entry_sha256": tool.entry_sha256,
        "preset_name": preset or "",
        **owner.arguments(),
    }
    if before is not None:
        args["before_id"] = before
    try:
        payload = host.call(
            "kit_exec_operation", args, document=document, timeout_s=OPERATION_TIMEOUT_S
        )
    except CamKitError as e:
        if e.code in UNCERTAIN_OR_SESSION:
            raise
        return OperationOutcome(
            spec.name, spec.strategy, "refused", e.code, e.message, clock() - started
        )
    d = obj(payload, "operation")
    selection = d.get("selection")
    mismatches = arr(d.get("mismatches", []), "operation.mismatches")
    placement = d.get("placement")
    placement_error: str | None = None
    if placement is not None:
        placed = obj(placement, "operation.placement")
        if opt(placed, "placed", "operation.placement", boolean) is not True:
            placement_error = (
                opt(placed, "error", "operation.placement", string) or "not moved"
            )
    return OperationOutcome(
        name=spec.name,
        strategy=spec.strategy,
        status="created",
        code=None,
        message=None,
        elapsed_s=clock() - started,
        operation=OperationRecord.decode(payload, "operation"),
        selection=None if selection is None else _json_map(selection, "selection"),
        skipped=tuple(
            string(s, "skipped") for s in arr(d.get("skipped", []), "operation.skipped")
        ),
        mismatches=tuple(
            _json_map(m, f"mismatches[{i}]") for i, m in enumerate(mismatches)
        ),
        shaft_and_holder_mode=opt(d, "shaft_and_holder_mode", "operation", string),
        placement_error=placement_error,
    )


@dataclass(frozen=True, slots=True)
class Note:
    """A kit note: a Manual NC comment in a setup saying why a pass has no
    operation. ``logical_id`` ends ``#note``."""

    logical_id: str
    name: str
    text: str


@dataclass(frozen=True, slots=True)
class NoteRow:
    logical_id: str
    status: str
    """``kept``, ``created``, ``deleted`` or ``failed``."""
    operation_id: int | None
    message: str | None

    @classmethod
    def decode(cls, value: object, path: str) -> NoteRow:
        d = obj(value, path)
        return cls(
            logical_id=required(d, "logical_id", path, string),
            status=required(d, "status", path, string),
            operation_id=opt(d, "operation_id", path, integer),
            message=opt(d, "message", path, string),
        )


def replace_notes(
    host: HostCaller,
    setup_id: int,
    notes: Sequence[Note],
    *,
    workspace_id: str,
    mutation_id: str,
    document: DocumentHandle | str,
) -> tuple[NoteRow, ...]:
    """Replace the workspace's notes in an owned setup with ``notes``: one the
    same is kept, every other note of the workspace there is deleted, the
    missing ones are made (``kit_exec_notes``)."""
    rows: list[JSONValue] = [
        {"logical_id": n.logical_id, "name": n.name, "text": n.text} for n in notes
    ]
    payload = obj(
        host.call(
            "kit_exec_notes",
            {
                "setup_id": setup_id,
                "workspace_id": workspace_id,
                "mutation_id": mutation_id,
                "notes": rows,
            },
            document=document,
        ),
        "notes",
    )
    return tuple(
        NoteRow.decode(r, f"notes[{i}]")
        for i, r in enumerate(arr(payload.get("notes", []), "notes.notes"))
    )


def toolpath_stats(
    host: HostCaller, operation_ids: Sequence[int]
) -> tuple[ToolpathStats, ...]:
    payload = obj(
        host.call("kit_exec_toolpath_stats", {"operation_ids": list(operation_ids)}),
        "stats",
    )
    return tuple(
        ToolpathStats.decode(r, f"stats[{i}]")
        for i, r in enumerate(arr(payload.get("operations"), "stats.operations"))
    )


def _completed(payload: JSONValue) -> bool:
    return isinstance(payload, dict) and payload.get("completed") is True


def generate(
    host: HostCaller,
    operations: Sequence[tuple[int, str]],
    *,
    document: DocumentHandle | str,
    timeout_s: float = 600.0,
    poll_s: float = 1.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[GenerationOutcome, ...]:
    """Generate each ``(operation_id, "Setup / Operation")`` in turn and wait for
    it within ``timeout_s`` (each): ``cam_generate`` launches it and
    ``cam_get_status`` follows its generation future. The result reads the
    operation's state, machining time and distances."""
    if not operations:
        raise InvalidInput("invalid_input", "Pass at least one operation")
    out: list[GenerationOutcome] = []
    for op_id, address in operations:
        started = clock()
        payload = host.call(
            "cam_generate", {"target": address, "skip_valid": False}, document=document
        )
        raw = payload.get("handle") if isinstance(payload, dict) else None
        handle = raw if isinstance(raw, str) else None
        done = handle is None
        message = "" if handle else "cam_generate returned no handle"
        while not done:
            try:
                status = host.call(
                    "cam_get_status", {"handle": handle, "include_operations": False}
                )
            except FusionError:
                # A finished handle is released by the host: read the scope's live state.
                status = host.call(
                    "cam_get_status", {"target": address, "include_operations": False}
                )
            done = _completed(status)
            if done or clock() - started >= timeout_s:
                break
            sleep(poll_s)
        elapsed = clock() - started
        [stats] = toolpath_stats(host, [op_id])
        state: GenerationState = stats.state if done else "timeout"
        if state == "empty":
            message = "empty path: not a success"
        out.append(
            GenerationOutcome(op_id, address, state, elapsed, handle, stats, message)
        )
    return tuple(out)


def cleanup_helper(
    host: HostCaller, workspace_id: str, *, document: DocumentHandle | str
) -> tuple[str, ...]:
    """Remove the workspace's helper geometry; the occurrence paths removed.
    Refused (``helper_in_use``) while the workspace's setups or operations exist."""
    payload = obj(
        host.call(
            "kit_exec_cleanup", {"workspace_id": workspace_id}, document=document
        ),
        "cleanup",
    )
    return tuple(
        string(obj(r, "removed").get("occurrence_path"), "removed.occurrence_path")
        for r in arr(payload.get("removed", []), "cleanup.removed")
    )


__all__ = [
    "DrawingRow",
    "ExecStatus",
    "ExecTool",
    "GenerationOutcome",
    "GenerationState",
    "Note",
    "NoteRow",
    "OperationOutcome",
    "Ownership",
    "PreparedSetup",
    "SheetRow",
    "StockMode",
    "ToolpathStats",
    "box_in_wcs",
    "cleanup_helper",
    "encode_frame",
    "encode_selection",
    "encode_spec",
    "execute_operation",
    "feed_writes",
    "generate",
    "prepare_setup",
    "replace_notes",
    "toolpath_stats",
]
