"""Kit apply handlers: load tools, and create a setup with an explicit WCS and
fixed-box stock (the executor's ``kit_exec_prepare`` uses it). Each write is
read back before it is reported.

Units, measured on Fusion 2706.1.17: CAM length parameters are cm, feed
parameters mm/min, spindle speed rpm, and ``Setup.workCoordinateSystem`` is
world mm. Inputs and outputs here are mm.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import adsk.cam
import adsk.core
import adsk.fusion

from . import kit_cam, targets, upstream
from .kit_exec_geometry import Axes as HelperAxes
from .results import Refused, ToolResult, active_design, ok, refuse, refused

MATCH_MM = 0.01
"""Point and distance match tolerance, mm."""
ANGLE_TOLERANCE_DEG = 0.1
"""Axis match tolerance, degrees."""
UNIT_TOLERANCE = 1e-6
"""Unit length and orthogonality of a requested frame."""
_PLANE = 0
_X = (1.0, 0.0, 0.0)
_Z = (0.0, 0.0, 1.0)
_SURFACE_LOWS = ("surfaceXLow", "surfaceYLow", "surfaceZLow")
_SURFACE_HIGHS = ("surfaceXHigh", "surfaceYHigh", "surfaceZHigh")
_MAX_NAME = 200
CONTINUE_EXPRESSIONS = (
    ("job_stockMode", "'previoussetup'"),
    ("job_continueMachining", "true"),
)
"""How a setup continuing from the one before it reads back."""

type Vec = tuple[float, float, float]


def _vec(value: object, label: str) -> Vec | str:
    if not isinstance(value, list | tuple) or len(value) != 3:
        return f"{label} must be three numbers"
    out: list[float] = []
    for v in value:
        if isinstance(v, bool) or not isinstance(v, int | float):
            return f"{label} must be three numbers"
        if not math.isfinite(float(v)):
            return f"{label} must be finite"
        out.append(float(v))
    return (out[0], out[1], out[2])


def _close(a: Sequence[float], b: Sequence[float], tol: float) -> bool:
    return all(abs(x - y) <= tol for x, y in zip(a, b, strict=True))


def _mm(value: float) -> str:
    return f"{value:.10g} mm"


def canonical_sha256(text: str) -> str | None:
    """SHA-256 of JSON re-serialized with sorted keys and compact separators.

    A tool's ``toJson()`` and its entry in ``ToolLibrary.toJson()`` agree in
    this form (checked on 2706.1.17), so it identifies a library entry.
    """
    try:
        parsed: object = json.loads(text)
    except ValueError:
        return None
    canonical = json.dumps(parsed, sort_keys=True, separators=(",", ":"))
    return kit_cam.sha256(canonical)


def _guid(text: str) -> str | None:
    try:
        parsed: object = json.loads(text)
    except ValueError:
        return None
    guid = parsed.get("guid") if isinstance(parsed, dict) else None
    return guid if isinstance(guid, str) and guid else None


# -- tool library -------------------------------------------------------------


def kit_tool_library_import(library_json: str = "") -> ToolResult:
    """Add the tools of a Fusion tool-library JSON to the document library.

    Idempotent by tool GUID: a tool whose GUID is already present with the same
    JSON is reported ``present``; the same GUID with other JSON is refused before
    anything is added.
    """
    if not library_json:
        return refuse("invalid_input", "Pass the library JSON text.")
    cam = kit_cam.cam_or_refusal()
    if isinstance(cam, Refused):
        return cam.result
    try:
        incoming = adsk.cam.ToolLibrary.createFromJson(library_json)
    except Exception as e:
        return refuse("invalid_library", f"Fusion could not read the library: {e}")
    if incoming is None or incoming.count == 0:
        return refuse("invalid_library", "The library holds no tools.")
    library = cam.documentToolLibrary
    existing: dict[str, list[tuple[int, str]]] = {}
    for i in range(library.count):
        text = library.item(i).toJson()
        guid = _guid(text)
        if guid is not None:
            existing.setdefault(guid, []).append((i, kit_cam.sha256(text)))
    todo: list[tuple[int, adsk.cam.Tool, str, str]] = []
    rows: list[dict[str, object]] = []
    seen: set[str] = set()
    for i in range(incoming.count):
        tool = incoming.item(i)
        text = tool.toJson()
        guid = _guid(text)
        if guid is None or guid in seen:
            return refuse(
                "invalid_library",
                f"Tool {i} has {'no' if guid is None else 'a duplicate'} guid.",
                {"entry": i},
            )
        seen.add(guid)
        digest = kit_cam.sha256(text)
        hits = existing.get(guid, [])
        if len(hits) > 1:
            return refuse(
                "ambiguous_tool",
                f"The document library holds {len(hits)} tools with guid {guid}.",
                {"guid": guid, "indices": [h[0] for h in hits]},
            )
        if hits and hits[0][1] != digest:
            return refuse(
                "tool_conflict",
                f"Document tool {hits[0][0]} has guid {guid} but different JSON.",
                {"guid": guid, "index": hits[0][0]},
            )
        if hits:
            rows.append({"entry": i, "guid": guid, "status": "present"})
        else:
            todo.append((i, tool, guid, digest))
    for i, tool, guid, _digest in todo:
        if not library.add(tool):
            return refuse(
                "write_failed",
                f"Fusion refused to add tool {i}; {len(rows)} earlier tools are as listed.",
                {"entry": i, "guid": guid, "done": rows},
            )
        rows.append({"entry": i, "guid": guid, "status": "added"})
    landed: dict[str, tuple[int, str]] = {}
    for i in range(library.count):
        text = library.item(i).toJson()
        guid = _guid(text)
        if guid in seen:
            landed[guid] = (i, kit_cam.sha256(text))
    for row in rows:
        guid = str(row["guid"])
        if guid not in landed:
            return refuse(
                "write_unverified",
                f"Tool {guid} is not in the document library after the write.",
                {"rows": rows},
            )
        index, digest = landed[guid]
        row["index"] = index
        row["json_sha256"] = digest
    rows.sort(key=lambda r: int(str(r["entry"])))
    text = library.toJson()
    return ok(
        {
            "tools": rows,
            "tool_count": library.count,
            "library_sha256": kit_cam.sha256(text),
        }
    )


# -- setup ----------------------------------------------------------------------


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def _cross(a: Sequence[float], b: Sequence[float]) -> Vec:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _norm(a: Sequence[float]) -> float:
    return math.sqrt(_dot(a, a))


def angle_deg(a: Sequence[float], b: Sequence[float]) -> float:
    """The angle between two directions, degrees (inf for a zero vector)."""
    n = _norm(a) * _norm(b)
    if n == 0:
        return math.inf
    return math.degrees(math.acos(max(-1.0, min(1.0, _dot(a, b) / n))))


def _set(params: adsk.cam.CAMParameters, name: str, expression: str) -> str | None:
    """Write one expression; the error text, or None."""
    p = params.itemByName(name)
    if p is None:
        return f"{name}: no such parameter"
    try:
        p.expression = expression
    except Exception as e:
        return f"{name}: {e}"
    error = p.error
    return f"{name}: {error}" if error else None


def _frame_problem(x_axis: Vec, z_axis: Vec) -> str | None:
    if (
        abs(_norm(x_axis) - 1) > UNIT_TOLERANCE
        or abs(_norm(z_axis) - 1) > UNIT_TOLERANCE
    ):
        return "x_axis and z_axis must be unit vectors"
    if abs(_dot(x_axis, z_axis)) > UNIT_TOLERANCE:
        return "x_axis must be perpendicular to z_axis"
    return None


def _is_axis_permutation(axes: Sequence[Vec]) -> bool:
    """Every axis lies along a world axis, so a world box is a WCS box."""
    return all(max(abs(c) for c in a) >= 1 - UNIT_TOLERANCE for a in axes)


def _in_frame(p: Sequence[float], origin: Sequence[float], axes: Sequence[Vec]) -> Vec:
    d = [p[k] - origin[k] for k in range(3)]
    return (_dot(d, axes[0]), _dot(d, axes[1]), _dot(d, axes[2]))


def _world_box_in_wcs(
    lo: Vec, hi: Vec, origin: Vec, axes: Sequence[Vec]
) -> tuple[Vec, Vec]:
    corners = [
        _in_frame((x, y, z), origin, axes)
        for x in (lo[0], hi[0])
        for y in (lo[1], hi[1])
        for z in (lo[2], hi[2])
    ]
    return (
        (
            min(c[0] for c in corners),
            min(c[1] for c in corners),
            min(c[2] for c in corners),
        ),
        (
            max(c[0] for c in corners),
            max(c[1] for c in corners),
            max(c[2] for c in corners),
        ),
    )


@dataclass(frozen=True, slots=True)
class AxisPick:
    """Model geometry of the target body whose direction gives one WCS axis."""

    entity: adsk.core.Base
    kind: str
    index: int
    direction: Vec

    def describe(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "index": self.index,
            "direction": list(self.direction),
        }


def _world_direction(entity: adsk.core.Base) -> Vec | None:
    """A planar face's outward normal or a linear edge's direction (world)."""
    face = adsk.fusion.BRepFace.cast(entity)
    if face is not None:
        if face.geometry.surfaceType != _PLANE:
            return None
        found, normal = face.evaluator.getNormalAtPoint(face.pointOnFace)
        return (normal.x, normal.y, normal.z) if found else None
    edge = adsk.fusion.BRepEdge.cast(entity)
    line = adsk.core.Line3D.cast(edge.geometry) if edge is not None else None
    if line is None:
        return None
    s, e = line.startPoint, line.endPoint
    d = (e.x - s.x, e.y - s.y, e.z - s.z)
    n = _norm(d)
    return None if n == 0 else (d[0] / n, d[1] / n, d[2] / n)


def pick_axis(target: targets.Target, direction: Vec) -> AxisPick | None:
    """The first planar face, else the first linear edge, of the target body
    whose world direction is parallel (either sense) to ``direction``.

    Only the target body's own geometry is used, so the WCS adds nothing to the
    design. The sense is fixed afterwards with the setup's flip parameter.
    """
    body = target.body
    for kind, count, item in (
        ("face", body.faces.count, body.faces.item),
        ("edge", body.edges.count, body.edges.item),
    ):
        for i in range(count):
            native = item(i)
            entity = (
                native.createForAssemblyContext(target.occurrence)
                if target.occurrence is not None
                else native
            )
            d = _world_direction(entity)
            if d is None:
                continue
            a = angle_deg(d, direction)
            if min(a, 180.0 - a) <= ANGLE_TOLERANCE_DEG:
                return AxisPick(entity, kind, i, d)
    return None


def kit_setup_create(
    name: str = "",
    target: str = "",
    revision: str = "",
    origin_mm: list[float] | None = None,
    x_axis: list[float] | None = None,
    z_axis: list[float] | None = None,
    stock_lower_mm: list[float] | None = None,
    stock_upper_mm: list[float] | None = None,
    stock_wcs_lower_mm: list[float] | None = None,
    stock_wcs_upper_mm: list[float] | None = None,
) -> ToolResult:
    """Create a milling setup with an explicit WCS and a fixed box stock (see
    :func:`create_setup`, which the executor calls with more)."""
    return create_setup(
        name=name,
        target=target,
        revision=revision,
        origin_mm=origin_mm,
        x_axis=x_axis,
        z_axis=z_axis,
        stock_lower_mm=stock_lower_mm,
        stock_upper_mm=stock_upper_mm,
        stock_wcs_lower_mm=stock_wcs_lower_mm,
        stock_wcs_upper_mm=stock_wcs_upper_mm,
    )


type AxesSource = Callable[[], HelperAxes]
"""Draws (or finds) the WCS as helper construction lines, once asked."""


def create_setup(
    name: str = "",
    target: str = "",
    revision: str = "",
    origin_mm: list[float] | None = None,
    x_axis: list[float] | None = None,
    z_axis: list[float] | None = None,
    stock_lower_mm: list[float] | None = None,
    stock_upper_mm: list[float] | None = None,
    stock_wcs_lower_mm: list[float] | None = None,
    stock_wcs_upper_mm: list[float] | None = None,
    *,
    stock_mode: str = "box",
    previous_setup_id: int | None = None,
    helper_axes: AxesSource | None = None,
) -> ToolResult:
    """Create a milling setup on one target body with an explicit right-handed
    WCS (world mm origin, unit Z and X) and a fixed-size box stock, then verify
    origin, axes, model and stock by read-back.

    ``stock_mode="continue"`` takes instead what the setup before it left
    (``job_stockMode 'previoussetup'``, ``job_continueMachining``): it is
    refused unless ``previous_setup_id`` is the last setup in the CAM tree, the
    one Fusion continues from. ``helper_axes`` (the executor's) draws the WCS
    as construction lines in the helper geometry, selected where the body has
    no face or edge along an axis, or no stock box point at the origin.

    The stock is either a world box (``stock_lower_mm``/``stock_upper_mm``,
    only when every WCS axis lies along a world axis) or a box in WCS
    coordinates (``stock_wcs_lower_mm``/``stock_wcs_upper_mm``). World +X/+Z
    use Fusion's model orientation; any other frame selects a planar face or
    linear edge of the target body for Z and for X (``axesZX``) and flips them
    as needed, so nothing is added to the design. The origin is the stock box
    point (or model origin) at ``origin_mm``. Anything Fusion cannot express is
    refused; a setup that does not read back within 0.01 mm and 0.1 degrees is
    removed and refused as ``write_unverified``.
    """
    world_given = stock_lower_mm is not None or stock_upper_mm is not None
    wcs_given = stock_wcs_lower_mm is not None or stock_wcs_upper_mm is not None
    if world_given == wcs_given:
        return refuse(
            "invalid_input",
            "Pass the stock as stock_lower_mm/stock_upper_mm (world) or as "
            "stock_wcs_lower_mm/stock_wcs_upper_mm (WCS), not both.",
        )
    low_key, high_key = (
        ("stock_lower_mm", "stock_upper_mm")
        if world_given
        else ("stock_wcs_lower_mm", "stock_wcs_upper_mm")
    )
    values = {
        "origin_mm": _vec(origin_mm, "origin_mm"),
        "x_axis": _vec(x_axis, "x_axis"),
        "z_axis": _vec(z_axis, "z_axis"),
        low_key: _vec(stock_lower_mm if world_given else stock_wcs_lower_mm, low_key),
        high_key: _vec(stock_upper_mm if world_given else stock_wcs_upper_mm, high_key),
    }
    bad = [v for v in values.values() if isinstance(v, str)]
    if bad:
        return refuse("invalid_input", "; ".join(str(b) for b in bad))
    origin, xa, za, lo, hi = (v for v in values.values() if not isinstance(v, str))
    if not name or len(name) > _MAX_NAME:
        return refuse("invalid_input", "Pass a setup name of 1..200 characters.")
    if not all(a < b for a, b in zip(lo, hi, strict=True)):
        return refuse("invalid_input", f"{low_key} must be below {high_key}.")
    problem = _frame_problem(xa, za)
    if problem:
        return refuse("invalid_input", problem)
    axes = (xa, _cross(za, xa), za)
    world_box: tuple[Vec, Vec] | None = None
    if world_given:
        if not _is_axis_permutation(axes):
            return refuse(
                "stock_not_wcs_aligned",
                "A world stock box needs WCS axes along world axes; pass the stock "
                "box in WCS coordinates (stock_wcs_lower_mm/stock_wcs_upper_mm).",
            )
        world_box = (lo, hi)
        lo, hi = _world_box_in_wcs(lo, hi, origin, axes)
    cam = kit_cam.cam_or_refusal()
    if isinstance(cam, Refused):
        return cam.result
    design = active_design()
    if isinstance(design, Refused):
        return design.result
    found = targets.resolve(design, target)
    if isinstance(found, targets.Refusal):
        return refused(found)
    if found.body.revisionId != revision:
        return refuse(
            "revision_changed",
            "The body revision differs from the expected one; capture again.",
            {"expected": revision, "observed": found.body.revisionId},
        )
    existing = upstream.cam_common().setups(cam)
    if any(s.name == name for s in existing):
        return refuse("name_clash", f"A setup named '{name}' already exists.")
    if stock_mode not in ("box", "continue"):
        return refuse("invalid_input", "stock_mode must be 'box' or 'continue'.")
    if stock_mode == "continue":
        last = existing[-1].operationId if existing else None
        if previous_setup_id is None or last != previous_setup_id:
            return refuse(
                "previous_setup_not_last",
                f"Setup {previous_setup_id} must be the last setup in the CAM tree "
                "for a new setup to continue from its stock; the last is "
                f"{last}. Nothing was written.",
                {"previous_setup_id": previous_setup_id, "last_setup_id": last},
            )
    picks: tuple[AxisPick, AxisPick] | None = None
    if not (_close(xa, _X, UNIT_TOLERANCE) and _close(za, _Z, UNIT_TOLERANCE)):
        z_pick, x_pick = pick_axis(found, za), pick_axis(found, xa)
        if (z_pick is None or x_pick is None) and helper_axes is not None:
            drawn = helper_axes()
            z_pick = AxisPick(drawn.z_line, "helper_line", 0, za)
            x_pick = AxisPick(drawn.x_line, "helper_line", 1, xa)
        if z_pick is None or x_pick is None:
            missing = [n for n, p in (("z_axis", z_pick), ("x_axis", x_pick)) if not p]
            return refuse(
                "wcs_axis_geometry_missing",
                f"The target body has no planar face or straight edge along {missing}; "
                "the WCS cannot be set from its geometry.",
                {"axes": missing},
            )
        picks = (z_pick, x_pick)
    body = (
        found.body
        if found.occurrence is None
        else found.body.createForAssemblyContext(found.occurrence)
    )
    setup_input = cam.setups.createInput(adsk.cam.OperationTypes.MillingOperation)
    setup_input.models = [body]
    setup_input.name = name
    setup = cam.setups.add(setup_input)
    request = _SetupRequest(
        origin, axes, picks, lo, hi, world_box, found, stock_mode, helper_axes
    )
    try:
        result = _configure_setup(setup, request)
    except Exception as e:
        result = refuse("write_failed", f"Configuring the setup raised: {e}")
    if "isError" in result and result.get("isError"):
        setup.deleteMe()
    return result


@dataclass(frozen=True, slots=True)
class _SetupRequest:
    origin: Vec
    axes: tuple[Vec, Vec, Vec]
    """X, Y, Z (world)."""
    picks: tuple[AxisPick, AxisPick] | None
    """Model geometry for Z and X, or None for Fusion's model orientation."""
    wcs_lower: Vec
    wcs_upper: Vec
    """The stock box in WCS coordinates (relative to ``origin``)."""
    world_box: tuple[Vec, Vec] | None
    target: targets.Target
    stock_mode: str = "box"
    """``box``, or ``continue`` from the setup before it."""
    helper_axes: AxesSource | None = None


def _wcs_frame(setup: adsk.cam.Setup) -> tuple[Vec, tuple[Vec, Vec, Vec]]:
    """``(origin, (x, y, z))`` of ``Setup.workCoordinateSystem`` (world mm)."""
    m = setup.workCoordinateSystem

    def column(c: int) -> Vec:
        return (m.getCell(0, c), m.getCell(1, c), m.getCell(2, c))

    return column(3), (column(0), column(1), column(2))


def _orient(setup: adsk.cam.Setup, request: _SetupRequest) -> str | None:
    """Set the WCS orientation; an error text, or None."""
    params = setup.parameters
    if request.picks is None:
        return _set(params, "wcs_orientation_mode", "'modelOrientation'")
    error = _set(params, "wcs_orientation_mode", "'axesZX'")
    if error:
        return error
    for pick, axis, column in (
        (request.picks[0], "Z", 2),
        (request.picks[1], "X", 0),
    ):
        p = params.itemByName(f"wcs_orientation_axis{axis}")
        value = adsk.cam.CadObjectParameterValue.cast(p.value) if p else None
        if value is None:
            return f"wcs_orientation_axis{axis}: not a selection parameter"
        value.value = [pick.entity]
        wanted = request.axes[column]
        got = _wcs_frame(setup)[1][column]
        if angle_deg(got, wanted) > 90.0:
            error = _set(params, f"wcs_orientation_flip{axis}", "true")
            if error:
                return error
    return None


def _configure_setup(setup: adsk.cam.Setup, request: _SetupRequest) -> ToolResult:
    params = setup.parameters
    errors = [
        e
        for e in (
            _orient(setup, request),
            _set(params, "wcs_origin_mode", "'modelOrigin'"),
        )
        if e
    ]
    if errors:
        return refuse("write_failed", "; ".join(errors))
    t, axes = _wcs_frame(setup)
    off = [
        {"axis": label, "observed": list(axes[k]), "requested": list(request.axes[k])}
        for k, label in ((0, "x_axis"), (2, "z_axis"))
        if angle_deg(axes[k], request.axes[k]) > ANGLE_TOLERANCE_DEG
    ]
    if off:
        return refuse(
            "write_unverified",
            "Fusion did not orient the WCS as requested; the setup was removed.",
            {"problems": off},
        )
    if request.stock_mode == "continue":
        return _continue_stock(setup, request)
    surf_lo = [kit_cam.length_mm(params, n) for n in _SURFACE_LOWS]
    surf_hi = [kit_cam.length_mm(params, n) for n in _SURFACE_HIGHS]
    if any(v is None for v in (*surf_lo, *surf_hi)):
        return refuse("unreadable", "The setup's model box did not read back.")
    # Model box and stock in WCS axes, both relative to the model-origin WCS t.
    model_lo = [float(v or 0.0) for v in surf_lo]
    model_hi = [float(v or 0.0) for v in surf_hi]
    shift = _in_frame(request.origin, t, request.axes)
    stock_lo = [request.wcs_lower[k] + shift[k] for k in range(3)]
    stock_hi = [request.wcs_upper[k] + shift[k] for k in range(3)]
    if any(
        model_lo[k] < stock_lo[k] - MATCH_MM or model_hi[k] > stock_hi[k] + MATCH_MM
        for k in range(3)
    ):
        return refuse(
            "stock_does_not_contain_model",
            "The stock box does not contain the model.",
            {
                "model_wcs_lower_mm": [model_lo[k] - shift[k] for k in range(3)],
                "model_wcs_upper_mm": [model_hi[k] - shift[k] for k in range(3)],
            },
        )
    writes = [
        ("job_stockMode", "'fixedbox'"),
        ("job_stockFixedX", _mm(stock_hi[0] - stock_lo[0])),
        ("job_stockFixedY", _mm(stock_hi[1] - stock_lo[1])),
        ("job_stockFixedZ", _mm(stock_hi[2] - stock_lo[2])),
        ("job_stockFixedXMode", "'left'"),
        ("job_stockFixedYMode", "'front'"),
        ("job_stockFixedZMode", "'bottom'"),
        ("job_stockFixedXOffset", _mm(model_lo[0] - stock_lo[0])),
        ("job_stockFixedYOffset", _mm(model_lo[1] - stock_lo[1])),
        ("job_stockFixedZOffset", _mm(model_lo[2] - stock_lo[2])),
        ("wcs_origin_mode", "'stockPoint'"),
    ]
    errors = [e for e in (_set(params, n, x) for n, x in writes) if e]
    if errors:
        return refuse("write_failed", "; ".join(errors))
    point = _choose_box_point(setup, request.origin)
    origin = "box point"
    if point is None:
        error, origin = _origin_at(setup, request)
        if error:
            return refuse(
                "wcs_origin_unsupported",
                f"{error}; the setup was removed.",
                {"origin_mm": list(request.origin)},
            )
    back = kit_cam.setup_readback(setup)
    problems = _readback_problems(back, request)
    if problems:
        return refuse(
            "write_unverified",
            "The setup did not read back as requested; it was removed.",
            {"problems": problems},
        )
    model_world_lo = [
        t[k] + sum(model_lo[j] * axes[j][k] for j in range(3)) for k in range(3)
    ]
    return ok(
        {
            **back,
            "origin_box_point": point,
            "origin": origin,
            "model_lower_mm": model_world_lo,
            "orientation": _orientation(request),
        }
    )


def _orientation(request: _SetupRequest) -> object:
    if request.picks is None:
        return "model"
    return {
        "z_from": request.picks[0].describe(),
        "x_from": request.picks[1].describe(),
    }


def _origin_at(setup: adsk.cam.Setup, request: _SetupRequest) -> tuple[str, str]:
    """Put the WCS origin at the requested point without a stock box point:
    the model origin where it stands there, else the helper's origin point.
    ``(error, how)``: an empty error where it reads back there."""
    params = setup.parameters
    if _set(params, "wcs_origin_mode", "'modelOrigin'") is None and _close(
        _wcs_frame(setup)[0], request.origin, MATCH_MM
    ):
        return "", "model origin"
    if request.helper_axes is None:
        return "The origin is neither a stock box point nor the model origin", ""
    drawn = request.helper_axes()
    error = _set(params, "wcs_origin_mode", "'point'")
    if error:
        return error, ""
    p = params.itemByName("wcs_origin_point")
    value = adsk.cam.CadObjectParameterValue.cast(p.value) if p else None
    if value is None:
        return "wcs_origin_point: not a selection parameter", ""
    value.value = [drawn.origin]
    if not _close(_wcs_frame(setup)[0], request.origin, MATCH_MM):
        return "The helper origin point does not read back at the origin", ""
    return "", "helper point"


def _continue_stock(setup: adsk.cam.Setup, request: _SetupRequest) -> ToolResult:
    """The stock as what the setup before it left, then the origin; verified
    by read-back. The mode goes first: ``job_continueMachining`` reads not
    editable until it lands."""
    params = setup.parameters
    errors = [
        e
        for e in (
            _set(params, "job_stockMode", "'previoussetup'"),
            _set(params, "job_continueMachining", "true"),
        )
        if e
    ]
    if errors:
        return refuse("write_failed", "; ".join(errors))
    error, origin = _origin_at(setup, request)
    if error:
        return refuse(
            "wcs_origin_unsupported",
            f"{error}; the setup was removed.",
            {"origin_mm": list(request.origin)},
        )
    back = kit_cam.setup_readback(setup)
    problems = _readback_problems(back, request)
    if problems:
        return refuse(
            "write_unverified",
            "The setup did not read back as requested; it was removed.",
            {"problems": problems},
        )
    return ok(
        {
            **back,
            "origin_box_point": None,
            "origin": origin,
            "orientation": _orientation(request),
        }
    )


def _readback_problems(
    back: dict[str, object], request: _SetupRequest
) -> list[dict[str, object]]:
    """Every read-back field that departs from the request (0.01 mm, 0.1 deg)."""
    wcs = back["wcs"]
    stock = back["stock"]
    assert isinstance(wcs, dict) and isinstance(stock, dict)
    problems: list[dict[str, object]] = []

    def numbers(value: object) -> list[float] | None:
        if not isinstance(value, list) or len(value) != 3:
            return None
        if not all(isinstance(v, int | float) for v in value):
            return None
        return [float(v) for v in value]

    checks: list[tuple[str, object, Sequence[float], str]] = [
        ("origin_mm", wcs.get("origin_mm"), request.origin, "mm"),
        ("x_axis", wcs.get("x_axis"), request.axes[0], "deg"),
        ("z_axis", wcs.get("z_axis"), request.axes[2], "deg"),
    ]
    if request.stock_mode == "continue":
        expressions = back.get("expressions")
        read = expressions if isinstance(expressions, dict) else {}
        for name, expected in CONTINUE_EXPRESSIONS:
            if read.get(name) != expected:
                problems.append(
                    {"field": name, "observed": read.get(name), "requested": expected}
                )
    else:
        checks += [
            ("stock_wcs_lower_mm", stock.get("wcs_lower_mm"), request.wcs_lower, "mm"),
            ("stock_wcs_upper_mm", stock.get("wcs_upper_mm"), request.wcs_upper, "mm"),
        ]
    if request.world_box is not None and request.stock_mode != "continue":
        checks += [
            ("stock_lower_mm", stock.get("world_lower_mm"), request.world_box[0], "mm"),
            ("stock_upper_mm", stock.get("world_upper_mm"), request.world_box[1], "mm"),
        ]
    for label, got, want, unit in checks:
        observed = numbers(got)
        fits = observed is not None and (
            angle_deg(observed, want) <= ANGLE_TOLERANCE_DEG
            if unit == "deg"
            else _close(observed, want, MATCH_MM)
        )
        if not fits:
            problems.append({"field": label, "observed": got, "requested": list(want)})
    target = request.target
    wanted_model = [
        {
            "occurrence_path": target.path,
            "body_name": target.body.name,
            "body_revision": target.body.revisionId,
        }
    ]
    if back.get("models") != wanted_model:
        problems.append(
            {
                "field": "models",
                "observed": back.get("models"),
                "requested": wanted_model,
            }
        )
    return problems


def _choose_box_point(setup: adsk.cam.Setup, origin: Vec) -> str | None:
    """The unique stock box point at ``origin``, tried one choice at a time."""
    params = setup.parameters
    p = params.itemByName("wcs_origin_boxPoint")
    choice = adsk.cam.ChoiceParameterValue.cast(p.value) if p is not None else None
    if p is None or choice is None:
        return None
    _ok, _names, values = choice.getChoices()
    hits = []
    for value in values:
        if _set(params, "wcs_origin_boxPoint", value) is None and _close(
            _wcs_frame(setup)[0], origin, MATCH_MM
        ):
            hits.append(value)
    if len(hits) != 1:
        return None
    _set(params, "wcs_origin_boxPoint", hits[0])
    return hits[0].strip("'")
