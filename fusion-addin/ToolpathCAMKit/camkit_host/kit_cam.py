"""Kit CAM handlers: tool libraries, operation read-back and ownership marks."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator

import adsk.cam
import adsk.core
import adsk.fusion

from . import faces as face_reads
from . import targets, upstream
from .constants import ATTRIBUTE_GROUP
from .results import Refused, ToolResult, ok, refuse
from .targets import MM_PER_CM

LOCATIONS = ("local", "cloud", "hub", "fusion")
_LOCATION_MEMBERS = {
    "local": "LocalLibraryLocation",
    "cloud": "CloudLibraryLocation",
    "hub": "HubLibraryLocation",
    "fusion": "Fusion360LibraryLocation",
}
_DIRECT_FACE_PARAMS = ("holeFaces", "circularFaces")
_CURVE_PARAMS = ("pockets", "contours")
_OWNED_KEYS = ("workspace_id", "logical_id", "mutation_id")
_MAX_ATTRIBUTE_CHARS = 200
_MAX_ALL_PARAMETER_OPS = 10


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def cam_or_refusal() -> adsk.cam.CAM | Refused:
    cam, why = upstream.cam_common().get_cam()
    if cam is None:
        return Refused(
            refuse("no_cam_product", why or "This document has no CAM product.")
        )
    return cam


def _tool_libraries() -> adsk.cam.ToolLibraries:
    return adsk.cam.CAMManager.get().libraryManager.toolLibraries


def kit_tool_library(source: str = "document", url: str = "") -> ToolResult:
    """The document tool library, or a library by URL, as Fusion's own JSON."""
    if source == "document":
        cam = cam_or_refusal()
        if isinstance(cam, Refused):
            return cam.result
        library: adsk.cam.ToolLibrary | None = cam.documentToolLibrary
    elif source == "url":
        if not url:
            return refuse("invalid_input", "Pass the library url for source='url'.")
        library = _tool_libraries().toolLibraryAtURL(adsk.core.URL.create(url))
    else:
        return refuse("invalid_input", "source must be 'document' or 'url'.")
    if library is None:
        return refuse("library_not_found", f"No tool library at '{url}'.", {"url": url})
    text = library.toJson()
    return ok(
        {
            "source": source,
            "url": url or None,
            "tool_count": library.count,
            "sha256": sha256(text),
            "json": text,
        }
    )


def kit_tool_libraries(
    locations: list[str] | None = None, max_results: int = 500
) -> ToolResult:
    """Tool library URLs by location, bounded."""
    wanted = list(locations or LOCATIONS)
    unknown = [w for w in wanted if w not in LOCATIONS]
    if unknown:
        return refuse(
            "invalid_input", f"Unknown locations {unknown}; use {list(LOCATIONS)}."
        )
    libs = _tool_libraries()
    remaining = max(1, min(int(max_results), 2000))
    rows: list[dict[str, object]] = []
    truncated = False
    for location in wanted:
        member = int(getattr(adsk.cam.LibraryLocations, _LOCATION_MEMBERS[location]))
        root = libs.urlByLocation(member)
        assets, capped = upstream.cam_common().library_assets(
            libs, root, max_assets=remaining - len(rows)
        )
        truncated = truncated or capped
        rows.extend(
            {"location": location, "name": a.leafName, "url": a.toString()}
            for a in assets
        )
        if len(rows) >= remaining:
            truncated = True
            break
    return ok({"libraries": rows, "truncated": truncated})


def camkit_attributes(attrs: adsk.core.Attributes) -> dict[str, str]:
    return {a.name: a.value for a in attrs.itemsByGroup(ATTRIBUTE_GROUP)}


def _nodes(cam: adsk.cam.CAM) -> Iterator[tuple[str, adsk.cam.OperationBase]]:
    for setup in upstream.cam_common().setups(cam):
        yield "setup", setup
    for op in upstream.cam_common().walk_operations(cam):
        yield "operation", op


def _float_reading(value: adsk.cam.FloatParameterValue) -> dict[str, object]:
    kind = int(value.type)
    row: dict[str, object] = {"value": value.value, "value_type": kind}
    if kind == int(adsk.cam.FloatParameterValueTypes.LengthValueType):
        row["value_mm"] = value.value * MM_PER_CM
    return row


def _scalar(raw: adsk.cam.ParameterValue | None) -> object:
    """The plain value of a scalar parameter value, or None for other kinds."""
    as_float = adsk.cam.FloatParameterValue.cast(raw)
    if as_float is not None:
        return as_float.value
    as_int = adsk.cam.IntegerParameterValue.cast(raw)
    if as_int is not None:
        return as_int.value
    as_bool = adsk.cam.BooleanParameterValue.cast(raw)
    if as_bool is not None:
        return as_bool.value
    as_str = adsk.cam.StringParameterValue.cast(raw)
    if as_str is not None:
        return as_str.value
    as_choice = adsk.cam.ChoiceParameterValue.cast(raw)
    return as_choice.value if as_choice is not None else None


def _parameter(op: adsk.cam.OperationBase, name: str) -> dict[str, object]:
    param = op.parameters.itemByName(name)
    if param is None:
        return {"missing": True}
    row: dict[str, object] = {
        "expression": param.expression,
        "is_editable": param.isEditable,
    }
    raw = param.value
    as_float = adsk.cam.FloatParameterValue.cast(raw)
    if as_float is not None:
        return {**row, **_float_reading(as_float)}
    value = _scalar(raw)
    if value is None and raw is not None:
        return {**row, "value": None, "value_kind": raw.objectType}
    return {**row, "value": value}


def design_path(path: str, body: adsk.fusion.BRepBody) -> str:
    """The design-relative occurrence path of a body reached through ``path``.

    Faces read from a CAM operation sit under CAM's own wrapper occurrences
    (observed on 2706.1.17: ``CAM Component:1+<document>:1+...``). Drop leading
    segments until the rest names an occurrence of the active design whose
    component owns ``body``, or nothing when the root component owns it. A path
    that fits neither is returned unchanged, so it cannot match a target.
    """
    design = upstream.common().design()
    if design is None or not path:
        return path
    owner = body.parentComponent
    by_path = {o.fullPathName: o for o in targets.occurrences(design)[0]}
    segments = path.split("+")
    for start in range(len(segments) + 1):
        rest = "+".join(segments[start:])
        if not rest:
            if owner == design.rootComponent:
                return ""
        elif rest in by_path and by_path[rest].component == owner:
            return rest
    return path


def _face_ref(
    face: adsk.fusion.BRepFace, cache: dict[str, dict[int, int]]
) -> dict[str, object]:
    native = face.nativeObject or face
    body = native.body
    context = face.assemblyContext
    path = design_path(context.fullPathName if context is not None else "", body)
    key = f"{path}|{body.revisionId}|{body.name}"
    if key not in cache:
        cache[key] = face_reads.face_index_map(body)
    return {
        "occurrence_path": path,
        "body_name": body.name,
        "body_revision": body.revisionId,
        "face_index": cache[key].get(native.tempId),
    }


def selected_face_refs(
    op: adsk.cam.Operation, parameter: str
) -> list[dict[str, object]]:
    """Face references selected on one face parameter, as read back: a direct
    face parameter, or the input geometry of a curve-selection parameter."""
    param = op.parameters.itemByName(parameter)
    entities: list[adsk.core.Base] = []
    direct = adsk.cam.CadObjectParameterValue.cast(param.value) if param else None
    curves = adsk.cam.CadContours2dParameterValue.cast(param.value) if param else None
    if direct is not None:
        entities = list(direct.value)
    elif curves is not None:
        selections = curves.getCurveSelections()
        for i in range(selections.count):
            entities.extend(selections.item(i).inputGeometry)
    cache: dict[str, dict[int, int]] = {}
    rows: list[dict[str, object]] = []
    for entity in entities:
        face = adsk.fusion.BRepFace.cast(entity)
        if face is not None:
            rows.append(_face_ref(face, cache))
    return rows


def length_mm(params: adsk.cam.CAMParameters, name: str) -> float | None:
    p = params.itemByName(name)
    value = adsk.cam.FloatParameterValue.cast(p.value) if p is not None else None
    return None if value is None else value.value * MM_PER_CM


def _wcs(setup: adsk.cam.Setup) -> dict[str, list[float]]:
    """``Setup.workCoordinateSystem``: its translation reads in world mm."""
    m = setup.workCoordinateSystem
    return {
        "matrix_mm": [m.getCell(r, c) for r in range(4) for c in range(4)],
        "origin_mm": [m.getCell(r, 3) for r in range(3)],
        "x_axis": [m.getCell(r, 0) for r in range(3)],
        "y_axis": [m.getCell(r, 1) for r in range(3)],
        "z_axis": [m.getCell(r, 2) for r in range(3)],
    }


_STOCK_LOWS = ("stockXLow", "stockYLow", "stockZLow")
_STOCK_HIGHS = ("stockXHigh", "stockYHigh", "stockZHigh")
SETUP_EXPRESSIONS = (
    "wcs_orientation_mode",
    "wcs_origin_mode",
    "wcs_origin_boxPoint",
    "job_stockMode",
    "job_continueMachining",
    "job_stockFixedX",
    "job_stockFixedY",
    "job_stockFixedZ",
    "job_stockFixedXMode",
    "job_stockFixedYMode",
    "job_stockFixedZMode",
    "job_stockFixedXOffset",
    "job_stockFixedYOffset",
    "job_stockFixedZOffset",
)


def setup_readback(setup: adsk.cam.Setup) -> dict[str, object]:
    """Effective WCS (world mm) and stock box (in WCS and world mm) of a setup.

    Fusion reports the stock bounds (``stockXLow``...) in WCS coordinates, cm.
    """
    params = setup.parameters
    wcs = _wcs(setup)
    lows = [length_mm(params, n) for n in _STOCK_LOWS]
    highs = [length_mm(params, n) for n in _STOCK_HIGHS]
    stock: dict[str, object] = {"wcs_lower_mm": lows, "wcs_upper_mm": highs}
    lo = [v for v in lows if v is not None]
    hi = [v for v in highs if v is not None]
    if len(lo) == 3 and len(hi) == 3:
        o, axes = wcs["origin_mm"], (wcs["x_axis"], wcs["y_axis"], wcs["z_axis"])
        corners = [
            [o[k] + sum(local[j] * axes[j][k] for j in range(3)) for k in range(3)]
            for local in (
                (x, y, z)
                for x in (lo[0], hi[0])
                for y in (lo[1], hi[1])
                for z in (lo[2], hi[2])
            )
        ]
        stock["world_lower_mm"] = [min(c[k] for c in corners) for k in range(3)]
        stock["world_upper_mm"] = [max(c[k] for c in corners) for k in range(3)]
    expressions: dict[str, str | None] = {}
    for n in SETUP_EXPRESSIONS:
        p = params.itemByName(n)
        expressions[n] = p.expression if p is not None else None
    return {
        "setup_id": setup.operationId,
        "name": setup.name,
        "wcs": wcs,
        "stock": stock,
        "expressions": expressions,
        "models": model_refs(setup),
    }


def model_refs(setup: adsk.cam.Setup) -> list[dict[str, object]]:
    """The setup's model bodies (``job_model``) on their design paths."""
    p = setup.parameters.itemByName("job_model")
    value = adsk.cam.CadObjectParameterValue.cast(p.value) if p is not None else None
    rows: list[dict[str, object]] = []
    for entity in value.value if value is not None else []:
        body = adsk.fusion.BRepBody.cast(entity)
        if body is None:
            rows.append({"object_type": entity.objectType})
            continue
        native = body.nativeObject or body
        context = body.assemblyContext
        rows.append(
            {
                "occurrence_path": design_path(
                    context.fullPathName if context is not None else "", native
                ),
                "body_name": native.name,
                "body_revision": native.revisionId,
            }
        )
    return rows


def _selected_entities(op: adsk.cam.Operation) -> list[adsk.core.Base]:
    entities: list[adsk.core.Base] = []
    for name in _DIRECT_FACE_PARAMS:
        param = op.parameters.itemByName(name)
        direct = adsk.cam.CadObjectParameterValue.cast(param.value) if param else None
        if direct is not None:
            entities.extend(direct.value)
    for name in _CURVE_PARAMS:
        param = op.parameters.itemByName(name)
        curves = (
            adsk.cam.CadContours2dParameterValue.cast(param.value) if param else None
        )
        if curves is not None:
            selections = curves.getCurveSelections()
            for i in range(selections.count):
                entities.extend(selections.item(i).inputGeometry)
    return entities


def tool_row(tool: adsk.cam.Tool) -> dict[str, object]:
    text = tool.toJson()
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    guid = parsed.get("guid") if isinstance(parsed, dict) else None

    def param(name: str) -> object:
        p = tool.parameters.itemByName(name)
        return _scalar(p.value) if p is not None else None

    diameter = param("tool_diameter")
    return {
        "description": tool.description,
        "number": upstream.cam_tools()._read_tool_number(tool),
        "type": param("tool_type"),
        "diameter_mm": diameter * MM_PER_CM
        if isinstance(diameter, float | int)
        else None,
        "guid": guid if isinstance(guid, str) else None,
        "json_sha256": sha256(text),
    }


def _all_parameter_names(op: adsk.cam.OperationBase) -> list[str]:
    params = op.parameters
    return [params.item(i).name for i in range(params.count)]


def _operation_row(
    cam: adsk.cam.CAM, op: adsk.cam.Operation, names: list[str], every: bool = False
) -> dict[str, object]:
    if every:
        names = list(dict.fromkeys([*_all_parameter_names(op), *names]))
    cache: dict[str, dict[int, int]] = {}
    faces: list[dict[str, object]] = []
    other = 0
    for entity in _selected_entities(op):
        face = adsk.fusion.BRepFace.cast(entity)
        if face is None:
            other += 1
        else:
            faces.append(_face_ref(face, cache))
    setup = op.parentSetup
    preset = op.toolPreset
    tool = op.tool
    return {
        "operation_id": op.operationId,
        "found": True,
        "name": op.name,
        "strategy": op.strategy,
        "setup_name": setup.name if setup is not None else None,
        "setup_id": setup.operationId if setup is not None else None,
        "tool": tool_row(tool) if tool is not None else None,
        "preset_name": preset.name if preset is not None else None,
        "parameters": {n: _parameter(op, n) for n in names},
        "selected_faces": faces,
        "selected_other_count": other,
        "state": upstream.cam_common().op_state_facts(op, cam),
        "setup": setup_readback(setup) if setup is not None else None,
        "attributes": camkit_attributes(op.attributes),
    }


def kit_operation_read(
    operation_ids: list[int] | None = None,
    parameter_names: list[str] | None = None,
    all_parameters: bool = False,
) -> ToolResult:
    """Read back operations by native operationId.

    ``parameter_names`` picks parameters; ``all_parameters`` reads every
    parameter of each operation (an exemplar's full process settings).
    """
    cam = cam_or_refusal()
    if isinstance(cam, Refused):
        return cam.result
    ids = [int(i) for i in (operation_ids or [])]
    if not ids:
        return refuse("invalid_input", "Pass at least one operation id.")
    if all_parameters and len(ids) > _MAX_ALL_PARAMETER_OPS:
        return refuse(
            "invalid_input",
            f"all_parameters reads at most {_MAX_ALL_PARAMETER_OPS} operations a call.",
        )
    by_id = {op.operationId: op for op in upstream.cam_common().walk_operations(cam)}
    names = [str(n) for n in (parameter_names or [])]
    rows = [
        _operation_row(cam, by_id[i], names, bool(all_parameters))
        if i in by_id
        else {"operation_id": i, "found": False}
        for i in ids
    ]
    return ok({"operations": rows})


def kit_find_owned() -> ToolResult:
    """Every setup or operation carrying a ``toolpath.camkit`` attribute."""
    cam = cam_or_refusal()
    if isinstance(cam, Refused):
        return cam.result
    rows: list[dict[str, object]] = []
    for kind, node in _nodes(cam):
        attrs = camkit_attributes(node.attributes)
        if attrs:
            setup = node.parentSetup if kind == "operation" else None
            rows.append(
                {
                    "kind": kind,
                    "operation_id": node.operationId,
                    "name": node.name,
                    "setup_name": setup.name if setup is not None else None,
                    "attributes": attrs,
                }
            )
    return ok({"group": ATTRIBUTE_GROUP, "owned": rows})


def kit_mark_owned(
    operation_id: int = -1,
    kind: str = "operation",
    workspace_id: str = "",
    logical_id: str = "",
    mutation_id: str = "",
) -> ToolResult:
    """Stamp ownership attributes on a setup or operation and read them back."""
    values = {
        "workspace_id": workspace_id,
        "logical_id": logical_id,
        "mutation_id": mutation_id,
    }
    bad = [k for k, v in values.items() if not v or len(v) > _MAX_ATTRIBUTE_CHARS]
    if bad:
        return refuse(
            "invalid_input", f"Pass non-empty values of at most 200 chars for {bad}."
        )
    if kind not in ("setup", "operation"):
        return refuse("invalid_input", "kind must be 'setup' or 'operation'.")
    cam = cam_or_refusal()
    if isinstance(cam, Refused):
        return cam.result
    matches = [
        n for k, n in _nodes(cam) if k == kind and n.operationId == int(operation_id)
    ]
    if len(matches) != 1:
        return refuse(
            "not_found",
            f"No unique {kind} has operationId {operation_id} ({len(matches)} matched).",
            {"operation_id": operation_id, "kind": kind},
        )
    node = matches[0]
    for key in _OWNED_KEYS:
        existing = node.attributes.itemByName(ATTRIBUTE_GROUP, key)
        if existing is not None:
            existing.value = values[key]
        else:
            node.attributes.add(ATTRIBUTE_GROUP, key, values[key])
    landed = camkit_attributes(node.attributes)
    if any(landed.get(k) != values[k] for k in _OWNED_KEYS):
        return refuse(
            "write_unverified",
            "The ownership attributes did not read back as written.",
            {"operation_id": operation_id, "observed": landed},
        )
    return ok(
        {
            "kind": kind,
            "operation_id": node.operationId,
            "name": node.name,
            "attributes": landed,
        }
    )
