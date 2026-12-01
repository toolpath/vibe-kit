"""Executor handlers: build any translated CAM-export pass (an ``OperationSpec``
from ``camkit.cam_export.translate``) as a native Fusion operation.

- ``kit_exec_prepare``: the setup (through ``kit_setup_create``), owned, plus the
  hidden helper geometry component with every selection drawn and every sheet
  imported up front (sketches before operations: CAM re-evaluates on each design
  change).
- ``kit_exec_operation``: one operation in the order measured on Fusion
  2706.1.17: tool (identity-verified library entry), preset after the tool,
  every parameter on the OperationInput before ``add()``, the shaft-and-holder
  mode where offered, then the selection and the after-selection writes. Marked
  owned and read back. A refusal leaves nothing behind; generation is left to
  ``cam_generate``/``cam_get_status`` (which wait on the generation future).
- ``kit_exec_toolpath_stats``: machining time and feed/rapid distances.
- ``kit_exec_cleanup``: removes the workspace's helper geometry once nothing of
  the workspace selects it.

Each handler re-checks the target body's revision on Fusion's main thread.

Ported from toolpath/f360-experiments (``tp_import/fusion.py``), typed.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass

import adsk.cam
import adsk.core
import adsk.fusion

from . import kit_apply, kit_cam, targets, upstream
from . import kit_exec_geometry as geo
from .constants import ATTRIBUTE_GROUP
from .results import Refused, ToolResult, active_design, ok, refuse, refused

STAGES = ("input", "optional", "after_selection")
SELECTION_KINDS = ("curves", "points", "sheet", "cylinders")
CURVE_PARAMETERS = (
    "machiningBoundarySel",
    "contours",
    "stockContours",
    "pockets",
)
CAD_PARAMETERS = ("holePoints", "centerPositions", "driveSurfaces", "circularFaces")
SHAFT_AND_HOLDER_MODE = "shaftAndHolderMode"
TIME_ARGS = (100.0, 10.58, 1.5)
"""``CAM.getMachiningTime`` feed scale %, rapid feed cm/s, tool change s (upstream's)."""
MAX_NAME = 200
MAX_SHEET_CHARS = 20_000_000
MAX_POINTS = 100_000
MM_PER_CM = 10.0

type Scalar = bool | int | str


# -- decoding (strict) -----------------------------------------------------------------


class SpecError(Exception):
    """The spec is malformed; the message names the field."""


@dataclass(frozen=True, slots=True)
class Write:
    name: str
    value: Scalar
    stage: str


@dataclass(frozen=True, slots=True)
class SelectionSpec:
    kind: str
    param: str
    chains: tuple[geo.ChainSpec, ...] = ()
    points: tuple[geo.Vec, ...] = ()
    step: str = ""
    as_faces: bool = False
    tolerance_mm: float = 0.0


def drawing_key(name: str, selection: SelectionSpec) -> str:
    """The key of the sketches drawn for operation ``name``'s selection: the
    name and a digest of what they draw. A drawing is reused only for the
    same curves or points, never for whatever an earlier operation of that
    name drew (a released operation's drawing stays, unselected)."""
    if selection.kind == "curves":
        drawn: object = [dataclasses.asdict(c) for c in selection.chains]
    else:
        drawn = [list(p) for p in selection.points]
    text = json.dumps([selection.kind, drawn], sort_keys=True)
    return f"{name} drawing {hashlib.sha256(text.encode()).hexdigest()[:12]}"


@dataclass(frozen=True, slots=True)
class OpSpec:
    name: str
    strategy: str
    writes: tuple[Write, ...]
    selection: SelectionSpec | None
    shaft_and_holder_mode: str | None


def _field(d: Mapping[str, object], key: str, where: str) -> object:
    if key not in d:
        raise SpecError(f"{where}.{key} is missing")
    return d[key]


def _mapping(value: object, where: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise SpecError(f"{where} must be an object")
    return {str(k): v for k, v in value.items()}


def _list(value: object, where: str) -> list[object]:
    if not isinstance(value, list):
        raise SpecError(f"{where} must be an array")
    return list(value)


def _text(value: object, where: str, *, empty: bool = False) -> str:
    if not isinstance(value, str) or (not value and not empty) or len(value) > MAX_NAME:
        raise SpecError(f"{where} must be a string of 1..{MAX_NAME} characters")
    return value


def _vec(value: object, where: str) -> geo.Vec:
    if not isinstance(value, list) or len(value) != 3:
        raise SpecError(f"{where} must be three numbers")
    out: list[float] = []
    for v in value:
        if isinstance(v, bool) or not isinstance(v, int | float):
            raise SpecError(f"{where} must be three numbers")
        if not math.isfinite(float(v)):
            raise SpecError(f"{where} must be finite")
        out.append(float(v))
    return (out[0], out[1], out[2])


def _vecs(value: object, where: str, minimum: int) -> tuple[geo.Vec, ...]:
    raw = _list(value, where)
    if not minimum <= len(raw) <= MAX_POINTS:
        raise SpecError(f"{where} must hold {minimum}..{MAX_POINTS} points")
    return tuple(_vec(v, f"{where}[{i}]") for i, v in enumerate(raw))


def _piece(value: object, where: str) -> geo.Piece:
    d = _mapping(value, where)
    if set(d) == {"line"}:
        return geo.Piece(_vecs(d["line"], f"{where}.line", 2), arc=False)
    if set(d) == {"arc"}:
        pts = _vecs(d["arc"], f"{where}.arc", 3)
        if len(pts) != 3:
            raise SpecError(f"{where}.arc must be start, mid and end")
        return geo.Piece(pts, arc=True)
    raise SpecError(f"{where} must be {{line: [...]}} or {{arc: [s, m, e]}}")


def _chain(value: object, where: str) -> geo.ChainSpec:
    d = _mapping(value, where)
    closed, rev = _field(d, "closed", where), _field(d, "reversed", where)
    if not isinstance(closed, bool) or not isinstance(rev, bool):
        raise SpecError(f"{where}.closed and .reversed must be booleans")
    pieces = _list(_field(d, "pieces", where), f"{where}.pieces")
    if not pieces:
        raise SpecError(f"{where}.pieces must not be empty")
    return geo.ChainSpec(
        tuple(_piece(p, f"{where}.pieces[{i}]") for i, p in enumerate(pieces)),
        closed,
        rev,
    )


def decode_selection(value: object, where: str = "selection") -> SelectionSpec:
    d = _mapping(value, where)
    kind = _field(d, "kind", where)
    if kind not in SELECTION_KINDS:
        raise SpecError(f"{where}.kind must be one of {list(SELECTION_KINDS)}")
    param = _text(_field(d, "param", where), f"{where}.param")
    if kind == "curves":
        if param not in CURVE_PARAMETERS:
            raise SpecError(f"{where}.param must be one of {list(CURVE_PARAMETERS)}")
        raw = _list(_field(d, "chains", where), f"{where}.chains")
        if not raw:
            raise SpecError(f"{where}.chains must not be empty")
        chains = tuple(_chain(c, f"{where}.chains[{i}]") for i, c in enumerate(raw))
        return SelectionSpec("curves", param, chains=chains)
    if param not in CAD_PARAMETERS:
        raise SpecError(f"{where}.param must be one of {list(CAD_PARAMETERS)}")
    if kind == "points":
        return SelectionSpec(
            "points", param, points=_vecs(_field(d, "points", where), where, 1)
        )
    if kind == "sheet":
        as_faces = _field(d, "as_faces", where)
        if not isinstance(as_faces, bool):
            raise SpecError(f"{where}.as_faces must be a boolean")
        step = _text(_field(d, "step", where), f"{where}.step")
        return SelectionSpec("sheet", param, step=step, as_faces=as_faces)
    tol = _field(d, "tolerance_mm", where)
    if isinstance(tol, bool) or not isinstance(tol, int | float) or not tol > 0:
        raise SpecError(f"{where}.tolerance_mm must be a positive number")
    pts = _vecs(_field(d, "points", where), where, 1)
    return SelectionSpec("cylinders", param, points=pts, tolerance_mm=float(tol))


def decode_spec(value: object) -> OpSpec:
    d = _mapping(value, "spec")
    name = _text(_field(d, "name", "spec"), "spec.name")
    strategy = _text(_field(d, "strategy", "spec"), "spec.strategy")
    writes: list[Write] = []
    for i, w in enumerate(_list(_field(d, "writes", "spec"), "spec.writes")):
        where = f"spec.writes[{i}]"
        wd = _mapping(w, where)
        stage = _field(wd, "stage", where)
        if stage not in STAGES:
            raise SpecError(f"{where}.stage must be one of {list(STAGES)}")
        v = _field(wd, "value", where)
        if not isinstance(v, bool | int | str):
            raise SpecError(f"{where}.value must be a boolean, integer or string")
        writes.append(
            Write(_text(_field(wd, "name", where), f"{where}.name"), v, stage)
        )
    raw_sel = d.get("selection")
    selection = None if raw_sel is None else decode_selection(raw_sel, "spec.selection")
    mode = d.get("shaft_and_holder_mode")
    if mode is not None and not isinstance(mode, str):
        raise SpecError("spec.shaft_and_holder_mode must be a string or null")
    return OpSpec(name, strategy, tuple(writes), selection, mode)


def _owner(
    workspace_id: str, logical_id: str, mutation_id: str
) -> dict[str, str] | str:
    values = {
        "workspace_id": workspace_id,
        "logical_id": logical_id,
        "mutation_id": mutation_id,
    }
    bad = [k for k, v in values.items() if not v or len(v) > MAX_NAME]
    if bad:
        return f"Pass non-empty values of at most {MAX_NAME} chars for {bad}."
    return values


def _stamp(attrs: adsk.core.Attributes, values: Mapping[str, str]) -> None:
    for key, value in values.items():
        existing = attrs.itemByName(ATTRIBUTE_GROUP, key)
        if existing is not None:
            existing.value = value
        else:
            attrs.add(ATTRIBUTE_GROUP, key, value)


def _expression(value: Scalar) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _set(params: adsk.cam.CAMParameters, name: str, value: Scalar) -> str | None:
    """Write one value as an expression; the error text, or None."""
    p = params.itemByName(name)
    if p is None:
        return "no such parameter"
    try:
        p.expression = _expression(value)
    except Exception as e:
        return str(e) or type(e).__name__
    return p.error or None


def _target(
    target: str, revision: str
) -> tuple[adsk.fusion.Design, targets.Target] | Refused:
    design = active_design()
    if isinstance(design, Refused):
        return design
    found = targets.resolve(design, target)
    if isinstance(found, targets.Refusal):
        return Refused(refused(found))
    if found.body.revisionId != revision:
        return Refused(
            refuse(
                "revision_changed",
                "The body revision differs from the expected one; capture again.",
                {"expected": revision, "observed": found.body.revisionId},
            )
        )
    return design, found


def _is_part_design(design: adsk.fusion.Design) -> bool:
    try:
        intent = design.designIntent
    except Exception:
        return False
    return intent == adsk.fusion.DesignIntentTypes.PartDesignIntentType


# -- prepare ------------------------------------------------------------------------------


def _draw(
    helper: adsk.fusion.Occurrence, key: str, selection: SelectionSpec
) -> dict[str, object]:
    """Draw one selection unless drawn already; a row saying what happened."""
    row: dict[str, object] = {"key": key, "kind": selection.kind}
    key = drawing_key(key, selection)
    if selection.kind == "curves":
        existing = geo.drawn_chains(helper, key)
        if existing is not None:
            return {**row, "status": "present", "chains": len(existing)}
        chains = geo.draw_chains(helper, key, selection.chains)
        return {
            **row,
            "status": "drawn",
            "chains": len(chains),
            "curves": [len(c.curves) for c in chains],
            "against": [c.against for c in chains],
        }
    if selection.kind == "points":
        if geo.drawn_points(helper, key) is not None:
            return {**row, "status": "present"}
        return {
            **row,
            "status": "drawn",
            "points": len(geo.draw_points(helper, key, selection.points)),
        }
    return {**row, "status": "nothing_to_draw"}


def kit_exec_prepare(
    name: str = "",
    target: str = "",
    revision: str = "",
    origin_mm: list[float] | None = None,
    x_axis: list[float] | None = None,
    z_axis: list[float] | None = None,
    stock_wcs_lower_mm: list[float] | None = None,
    stock_wcs_upper_mm: list[float] | None = None,
    workspace_id: str = "",
    logical_id: str = "",
    mutation_id: str = "",
    drawings: list[dict[str, object]] | None = None,
    sheets: list[dict[str, object]] | None = None,
    setup_id: int | None = None,
) -> ToolResult:
    """Create an owned milling setup on the target (``kit_setup_create``: WCS in
    world mm, a box stock in WCS coordinates) and the workspace's hidden helper
    geometry component, then draw every selection in ``drawings``
    (``{key, selection}``: an operation's name and its spec's selection, part mm)
    and import every sheet in ``sheets`` (``{entry, step_text}``).

    With ``setup_id``, nothing is created: the existing setup of that id, named
    ``name`` and unmarked or already carrying these markers (an adopted setup the
    client verified), is stamped, and the helper, drawings and sheets are made
    where absent. Repeating the call changes nothing.

    A drawing or sheet that fails is reported in its row; the rest go on.
    """
    owner = _owner(workspace_id, logical_id, mutation_id)
    if isinstance(owner, str):
        return refuse("invalid_input", owner)
    try:
        wanted = [
            (
                _text(_field(_mapping(d, "drawing"), "key", "drawing"), "drawing.key"),
                decode_selection(
                    _field(_mapping(d, "drawing"), "selection", "drawing")
                ),
            )
            for d in drawings or []
        ]
        imports = [
            (
                _text(_field(_mapping(s, "sheet"), "entry", "sheet"), "sheet.entry"),
                _field(_mapping(s, "sheet"), "step_text", "sheet"),
            )
            for s in sheets or []
        ]
    except SpecError as e:
        return refuse("invalid_input", str(e))
    if any(not isinstance(t, str) or len(t) > MAX_SHEET_CHARS for _, t in imports):
        return refuse("invalid_input", "sheet.step_text must be STEP text (<= 20 MB).")
    found = _target(target, revision)
    if isinstance(found, Refused):
        return found.result
    design, tgt = found
    if _is_part_design(design):
        return refuse(
            "part_design",
            "A part design refuses the helper component and STEP import; make the "
            "design hybrid first.",
        )
    if setup_id is None:
        made = kit_apply.kit_setup_create(
            name=name,
            target=target,
            revision=revision,
            origin_mm=origin_mm,
            x_axis=x_axis,
            z_axis=z_axis,
            stock_wcs_lower_mm=stock_wcs_lower_mm,
            stock_wcs_upper_mm=stock_wcs_upper_mm,
        )
        if made.get("isError"):
            return made
    cam = kit_cam.cam_or_refusal()
    if isinstance(cam, Refused):
        return cam.result
    setups = upstream.cam_common().setups(cam)
    if setup_id is None:
        setup = next((s for s in setups if s.name == name), None)
        if setup is None:
            return refuse("write_unverified", "The new setup is not in the CAM tree.")
    else:
        setup = next((s for s in setups if s.operationId == setup_id), None)
        if setup is None:
            return refuse("not_found", f"Setup {setup_id} is not in the CAM tree.")
        if setup.name != name:
            return refuse(
                "name_mismatch",
                f"Setup {setup_id} is named {setup.name!r}, not {name!r}.",
            )
        marks = kit_cam.camkit_attributes(setup.attributes)
        if marks and any(marks.get(k) != v for k, v in owner.items()):
            return refuse(
                "ownership_mismatch",
                f"Setup {setup_id} carries other markers; it was not changed.",
            )
    _stamp(setup.attributes, owner)
    helper, created = geo.ensure_helper(design, tgt, owner)
    rows: list[dict[str, object]] = []
    for key, selection in wanted:
        try:
            rows.append(_draw(helper, key, selection))
        except Exception as e:
            rows.append({"key": key, "status": "failed", "message": str(e)})
    sheet_rows: list[dict[str, object]] = []
    for entry, text in imports:
        assert isinstance(text, str)
        try:
            occ = geo.sheet_occurrence(helper, entry) or geo.import_sheet(
                helper, entry, text
            )
            sheet_rows.append(
                {
                    "entry": entry,
                    "status": "imported",
                    "faces": len(geo.sheet_faces(occ)),
                }
            )
        except Exception as e:
            sheet_rows.append({"entry": entry, "status": "failed", "message": str(e)})
    return ok(
        {
            "setup": kit_cam.setup_readback(setup),
            "setup_attributes": kit_cam.camkit_attributes(setup.attributes),
            "helper": {
                "name": helper.component.name,
                "occurrence_path": helper.fullPathName,
                "created": created,
                "visible": helper.isLightBulbOn,
                "attributes": kit_cam.camkit_attributes(helper.attributes),
            },
            "drawings": rows,
            "sheets": sheet_rows,
            "body_revision_after": tgt.body.revisionId,
        }
    )


# -- operation -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Resolved:
    """A selection's entities: chains (curves, against, spec) or a flat list."""

    chains: list[tuple[geo.DrawnChain, geo.ChainSpec]]
    entities: list[adsk.core.Base]


def _resolve(
    design: adsk.fusion.Design,
    tgt: targets.Target,
    helper: adsk.fusion.Occurrence | None,
    key: str,
    selection: SelectionSpec,
) -> _Resolved | str:
    """The selection's entities, drawing what prepare did not; or why not."""
    if selection.kind == "cylinders":
        faces = geo.part_cylinders(
            design, tgt, selection.points, selection.tolerance_mm
        )
        if not faces:
            return (
                f"no cylinder of the part within {selection.tolerance_mm} mm of "
                f"{list(selection.points)}"
            )
        return _Resolved([], faces)
    if helper is None:
        return "no helper geometry"
    if selection.kind == "curves":
        drawn = geo.drawn_chains(helper, key)
        if drawn is None:
            drawn = geo.draw_chains(helper, key, selection.chains)
        if len(drawn) != len(selection.chains):
            return f"{len(drawn)} chains are drawn for '{key}', the spec has {len(selection.chains)}"
        return _Resolved(list(zip(drawn, selection.chains, strict=True)), [])
    if selection.kind == "points":
        pts = geo.drawn_points(helper, key)
        if pts is None:
            pts = geo.draw_points(helper, key, selection.points)
        if len(pts) != len(selection.points):
            return f"{len(pts)} points are drawn for '{key}', the spec has {len(selection.points)}"
        return _Resolved([], pts)
    occ = geo.sheet_occurrence(helper, selection.step)
    if occ is None:
        return f"sheet {selection.step} is not imported (pass it to kit_exec_prepare)"
    sheet = geo.sheet_faces(occ)
    return _Resolved([], sheet) if sheet else f"sheet {selection.step} has no faces"


def _select(
    op: adsk.cam.Operation, selection: SelectionSpec, resolved: _Resolved
) -> str | None:
    """Apply the selection; the error text, or None."""
    p = op.parameters.itemByName(selection.param)
    if p is None:
        return f"the strategy has no parameter '{selection.param}'"
    if selection.kind == "curves" or (
        selection.kind == "sheet" and not selection.as_faces
    ):
        value = adsk.cam.CadContours2dParameterValue.cast(p.value)
        if value is None:
            return f"'{selection.param}' is not a curve selection"
        curves = value.getCurveSelections()
        curves.clear()
        if selection.kind == "curves":
            for drawn, spec in resolved.chains:
                chain = curves.createNewChainSelection()
                chain.isOpen = not spec.closed
                # Fusion runs the chain the way its first curve does.
                chain.isReverted = spec.reversed != drawn.against
                chain.inputGeometry = drawn.curves
        else:
            curves.createNewFaceContourSelection().inputGeometry = resolved.entities
        value.applyCurveSelections(curves)
        back = value.getCurveSelections()
        for i in range(back.count):
            s = back.item(i)
            if s.hasError:
                return f"Fusion rejected curve selection {i}: {s.error}"
        if back.count == 0:
            return "no curve selection read back"
        return None
    cad = adsk.cam.CadObjectParameterValue.cast(p.value)
    if cad is None:
        return f"'{selection.param}' is not an object selection"
    cad.value = resolved.entities
    if len(cad.value) != len(resolved.entities):
        return f"{len(cad.value)} of {len(resolved.entities)} entities read back"
    return None


def _unique_count(entities: list[adsk.core.Base]) -> int:
    tokens: set[str] = set()
    other = 0
    for e in entities:
        sketch = adsk.fusion.SketchEntity.cast(e)
        face = adsk.fusion.BRepFace.cast(e)
        token = sketch.entityToken if sketch else face.entityToken if face else None
        if token is None:
            other += 1
        else:
            tokens.add(token)
    return len(tokens) + other


def _summary(errors: list[dict[str, object]]) -> str:
    """Refused writes as text: the client's error details keep scalars only."""
    return "; ".join(f"{e['name']}={e['value']!r}: {e['error']}" for e in errors)


def selection_readback(op: adsk.cam.Operation, param: str) -> dict[str, object]:
    """What a selection parameter holds, as read back."""
    p = op.parameters.itemByName(param)
    if p is None:
        return {"param": param, "missing": True}
    curves = adsk.cam.CadContours2dParameterValue.cast(p.value)
    if curves is not None:
        sels = curves.getCurveSelections()
        rows: list[dict[str, object]] = []
        for i in range(sels.count):
            s = sels.item(i)
            chain = adsk.cam.ChainSelection.cast(s)
            row: dict[str, object] = {
                "type": s.objectType.rpartition("::")[2],
                # Fusion lists each chained sketch curve twice (2706.1.17).
                "input_count": _unique_count(s.inputGeometry),
                "has_error": s.hasError,
                "error": s.error or None,
            }
            if chain is not None:
                row["is_open"] = chain.isOpen
                row["is_reverted"] = chain.isReverted
            rows.append(row)
        return {"param": param, "kind": "curves", "selections": rows}
    cad = adsk.cam.CadObjectParameterValue.cast(p.value)
    if cad is not None:
        entities = cad.value
        types = sorted({e.objectType.rpartition("::")[2] for e in entities})
        return {
            "param": param,
            "kind": "objects",
            "count": len(entities),
            "types": types,
        }
    return {"param": param, "kind": "other", "expression": p.expression}


def _mismatch(params: adsk.cam.CAMParameters, write: Write) -> dict[str, object] | None:
    """How a written value reads back, where it differs from the write."""
    p = params.itemByName(write.name)
    if p is None:
        return None
    raw = p.value
    v = write.value
    got: object
    as_float = adsk.cam.FloatParameterValue.cast(raw)
    if isinstance(v, str) and v.endswith(" mm") and as_float is not None:
        try:
            want = float(v.removesuffix(" mm"))
        except ValueError:
            return None
        got = as_float.value * MM_PER_CM
        same = abs(float(got) - want) <= 1e-6 * max(1.0, abs(want))
    elif isinstance(v, bool):
        flag = adsk.cam.BooleanParameterValue.cast(raw)
        got = flag.value if flag is not None else p.expression
        same = got == v
    elif isinstance(v, str) and v.startswith("'") and v.endswith("'"):
        choice = adsk.cam.ChoiceParameterValue.cast(raw)
        got = choice.value if choice is not None else p.expression
        same = got == v[1:-1] or p.expression == v
    elif isinstance(v, int):
        number = adsk.cam.IntegerParameterValue.cast(raw)
        got = number.value if number is not None else p.expression
        same = got == v
    else:
        got = p.expression
        same = p.expression.replace(" ", "") == str(v).replace(" ", "")
    if same:
        return None
    return {
        "name": write.name,
        "written": v,
        "read": got,
        "expression": p.expression,
        # A disabled parameter takes the expression and reads its own value.
        "is_editable": p.isEditable,
    }


def _write_all(
    params: adsk.cam.CAMParameters, writes: list[Write], strict: bool
) -> tuple[list[dict[str, object]], list[str]]:
    """Write each; ``(errors, skipped)``. Missing parameters are errors where
    ``strict`` (stage 'input'/'after_selection'), skipped otherwise."""
    errors: list[dict[str, object]] = []
    skipped: list[str] = []
    for w in writes:
        if params.itemByName(w.name) is None and not strict:
            skipped.append(w.name)
            continue
        error = _set(params, w.name, w.value)
        if error:
            errors.append(
                {"name": w.name, "value": w.value, "stage": w.stage, "error": error}
            )
    return errors, skipped


def _setup_of(
    cam: adsk.cam.CAM, setup_id: int, workspace_id: str
) -> adsk.cam.Setup | Refused:
    setup = cam.setups.itemByOperationId(int(setup_id))
    if setup is None:
        return Refused(refuse("not_found", f"No setup has operationId {setup_id}."))
    attrs = kit_cam.camkit_attributes(setup.attributes)
    if attrs.get("workspace_id") != workspace_id:
        return Refused(
            refuse(
                "setup_not_owned",
                f"Setup {setup_id} is not owned by this workspace.",
                {"attributes": attrs},
            )
        )
    return setup


def _tool(
    cam: adsk.cam.CAM, tool_index: int, tool_entry_sha256: str
) -> adsk.cam.Tool | Refused:
    library = cam.documentToolLibrary
    if not 0 <= int(tool_index) < library.count:
        return Refused(
            refuse(
                "missing_tool",
                f"The document library has no tool {tool_index} ({library.count} tools).",
            )
        )
    tool = library.item(int(tool_index))
    observed = kit_apply.canonical_sha256(tool.toJson())
    if observed != tool_entry_sha256:
        return Refused(
            refuse(
                "tool_changed",
                f"Document tool {tool_index} is not the captured tool (JSON differs).",
                {"index": tool_index, "observed_entry_sha256": observed},
            )
        )
    return tool


def _entitled(strategy: str) -> bool | str:
    try:
        return bool(
            adsk.cam.OperationStrategy.createFromString(strategy).isGenerationAllowed
        )
    except Exception as e:
        return f"Fusion knows no strategy '{strategy}': {e}"


def kit_exec_operation(
    setup_id: int = -1,
    target: str = "",
    revision: str = "",
    spec: dict[str, object] | None = None,
    tool_index: int = -1,
    tool_entry_sha256: str = "",
    preset_name: str = "",
    workspace_id: str = "",
    logical_id: str = "",
    mutation_id: str = "",
) -> ToolResult:
    """Create one native operation from a translated spec in an owned setup.

    Order: verified library tool, ``preset_name`` (a preset of that tool) after
    the tool, the 'input' writes (each must exist) and the 'optional' ones (where
    the strategy has them) on the OperationInput, the shaft-and-holder mode where
    offered, ``add()`` with generation deferred, the selection (drawn into the
    helper geometry if prepare did not), the 'after_selection' writes, ownership,
    and a read-back. Refusals (``parameter_refused``, ``selection_failed``,
    ``strategy_not_entitled``...) leave no operation behind.
    """
    owner = _owner(workspace_id, logical_id, mutation_id)
    if isinstance(owner, str):
        return refuse("invalid_input", owner)
    try:
        op_spec = decode_spec(spec)
    except SpecError as e:
        return refuse("invalid_input", str(e))
    cam = kit_cam.cam_or_refusal()
    if isinstance(cam, Refused):
        return cam.result
    found = _target(target, revision)
    if isinstance(found, Refused):
        return found.result
    design, tgt = found
    setup = _setup_of(cam, setup_id, workspace_id)
    if isinstance(setup, Refused):
        return setup.result
    if any(
        op.name == op_spec.name for op in upstream.cam_common().walk_operations(cam)
    ):
        return refuse(
            "name_clash", f"An operation named '{op_spec.name}' already exists."
        )
    tool = _tool(cam, tool_index, tool_entry_sha256)
    if isinstance(tool, Refused):
        return tool.result
    entitled = _entitled(op_spec.strategy)
    if isinstance(entitled, str):
        return refuse("unknown_strategy", entitled)
    if not entitled:
        return refuse(
            "strategy_not_entitled",
            f"Strategy '{op_spec.strategy}' reads isGenerationAllowed false on this install.",
        )
    resolved: _Resolved | None = None
    selection = op_spec.selection
    helpers = geo.helper_occurrences(design, workspace_id)
    helper = helpers[0] if helpers else None
    drawn_key = "" if selection is None else drawing_key(op_spec.name, selection)
    # Sketches this call draws go again on a refusal: nothing of a refused spec stays.
    fresh = (
        helper is not None
        and selection is not None
        and selection.kind in ("curves", "points")
        and not geo.has_drawing(helper, drawn_key)
    )

    def refusal(code: str, message: str) -> ToolResult:
        if fresh and helper is not None:
            geo.delete_drawing(helper, drawn_key)
        return refuse(code, message)

    if selection is not None:
        if helper is None and selection.kind != "cylinders":
            return refuse(
                "helper_missing",
                "No helper geometry for this workspace; call kit_exec_prepare first.",
            )
        try:
            got = _resolve(design, tgt, helper, drawn_key, selection)
        except Exception as e:
            return refusal("selection_failed", f"Drawing the selection raised: {e}")
        if isinstance(got, str):
            return refusal("selection_failed", got)
        resolved = got
    try:
        result = _create(cam, setup, op_spec, tool, preset_name, owner, resolved)
    except Exception as e:
        # _create removed any operation it made before re-raising.
        return refusal("operation_failed", f"Creating '{op_spec.name}' raised: {e}")
    if isinstance(result, Refused):
        if fresh and helper is not None:
            geo.delete_drawing(helper, drawn_key)
        return result.result
    return ok(result[1])


def _create(
    cam: adsk.cam.CAM,
    setup: adsk.cam.Setup,
    spec: OpSpec,
    tool: adsk.cam.Tool,
    preset_name: str,
    owner: Mapping[str, str],
    resolved: _Resolved | None,
) -> tuple[adsk.cam.Operation, dict[str, object]] | Refused:
    op_input = setup.operations.createInput(spec.strategy)
    op_input.tool = tool
    op_input.displayName = spec.name
    op_input.generationMode = adsk.cam.AutomaticGenerationModes.SkipGeneration
    if preset_name:
        # itemsByName matches a case-insensitive wildcard pattern: keep exact names.
        presets = [
            p
            for p in op_input.tool.presets.itemsByName(preset_name)
            if p.name == preset_name
        ]
        if not presets:
            return Refused(
                refuse(
                    "preset_missing",
                    f"The tool has no preset named '{preset_name}'.",
                )
            )
        op_input.toolPreset = presets[0]
    params = op_input.parameters
    by_stage = {s: [w for w in spec.writes if w.stage == s] for s in STAGES}
    errors, _ = _write_all(params, by_stage["input"], strict=True)
    optional_errors, skipped = _write_all(params, by_stage["optional"], strict=False)
    errors += optional_errors
    mode_note: str | None = None
    if spec.shaft_and_holder_mode is not None:
        mode_note = _set_mode(params, spec.shaft_and_holder_mode)
    if errors:
        return Refused(
            refuse(
                "parameter_refused",
                f"Fusion refused {len(errors)} parameter write(s) on the input of "
                f"'{spec.name}'; nothing was created: {_summary(errors)}",
                {"errors": errors, "skipped": skipped},
            )
        )
    made = adsk.cam.Operation.cast(setup.operations.add(op_input))
    if made is None:
        return Refused(
            refuse("write_failed", "Fusion did not return the new operation.")
        )
    try:
        if spec.selection is not None and resolved is not None:
            problem = _select(made, spec.selection, resolved)
            if problem is not None:
                made.deleteMe()
                return Refused(refuse("selection_failed", problem))
        after_errors, _ = _write_all(
            made.parameters, by_stage["after_selection"], strict=True
        )
        if after_errors:
            made.deleteMe()
            return Refused(
                refuse(
                    "parameter_refused",
                    f"Fusion refused {len(after_errors)} after-selection write(s) on "
                    f"'{spec.name}'; the operation was removed: {_summary(after_errors)}",
                    {"errors": after_errors},
                )
            )
        _stamp(made.attributes, owner)
    except Exception:
        made.deleteMe()
        raise
    written = [w.name for w in spec.writes]
    names = list(dict.fromkeys([*written, SHAFT_AND_HOLDER_MODE]))
    row = kit_cam._operation_row(cam, made, names)
    mismatches = [
        m
        for w in spec.writes
        if w.name not in skipped
        for m in (_mismatch(made.parameters, w),)
        if m is not None
    ]
    return made, {
        **row,
        "is_generation_allowed": True,
        "skipped": skipped,
        "shaft_and_holder_mode": mode_note,
        "selection": None
        if spec.selection is None
        else selection_readback(made, spec.selection.param),
        "mismatches": mismatches,
    }


def _set_mode(params: adsk.cam.CAMParameters, mode: str) -> str:
    """Set the shaft-and-holder mode where offered; what happened."""
    p = params.itemByName(SHAFT_AND_HOLDER_MODE)
    choice = adsk.cam.ChoiceParameterValue.cast(p.value) if p is not None else None
    if p is None or choice is None:
        return "not offered"
    _ok, _names, values = choice.getChoices()
    if mode not in values:
        return f"not offered: choices {values}"
    error = _set(params, SHAFT_AND_HOLDER_MODE, mode)
    return f"refused: {error}" if error else "set"


# -- stats and cleanup ----------------------------------------------------------------


def kit_exec_toolpath_stats(operation_ids: list[int] | None = None) -> ToolResult:
    """Per operation: state, machining time (s) and feed/rapid distances (mm)
    from ``CAM.getMachiningTime``, plus Fusion's error and warning text."""
    ids = [int(i) for i in (operation_ids or [])]
    if not ids or len(ids) > MAX_NAME:
        return refuse("invalid_input", f"Pass 1..{MAX_NAME} operation ids.")
    cam = kit_cam.cam_or_refusal()
    if isinstance(cam, Refused):
        return cam.result
    by_id = {op.operationId: op for op in upstream.cam_common().walk_operations(cam)}
    rows: list[dict[str, object]] = []
    for i in ids:
        op = by_id.get(i)
        if op is None:
            rows.append({"operation_id": i, "found": False})
            continue
        facts = upstream.cam_common().op_state_facts(op)
        row: dict[str, object] = {
            "operation_id": i,
            "found": True,
            "name": op.name,
            "strategy": op.strategy,
            "operation_state": facts.get("operation_state"),
            "has_toolpath": facts.get("has_toolpath"),
            "is_toolpath_valid": facts.get("is_toolpath_valid"),
            "error": op.error or None,
            "warning": op.warning or None,
        }
        if facts.get("operation_state") == 0 and facts.get("has_toolpath") is True:
            try:
                t = cam.getMachiningTime(op, *TIME_ARGS)
                row.update(
                    {
                        "machining_time_s": t.machiningTime,
                        "feed_time_s": t.totalFeedTime,
                        "feed_distance_mm": t.feedDistance * MM_PER_CM,
                        "rapid_distance_mm": t.rapidDistance * MM_PER_CM,
                    }
                )
            except Exception as e:
                row["time_error"] = str(e)
        rows.append(row)
    return ok({"operations": rows})


def _selects_helper(
    op: adsk.cam.Operation, helpers: list[adsk.fusion.Component]
) -> bool:
    for name in (*CURVE_PARAMETERS, *CAD_PARAMETERS):
        p = op.parameters.itemByName(name)
        if p is None:
            continue
        entities: list[adsk.core.Base] = []
        curves = adsk.cam.CadContours2dParameterValue.cast(p.value)
        cad = adsk.cam.CadObjectParameterValue.cast(p.value)
        if curves is not None:
            sels = curves.getCurveSelections()
            for i in range(sels.count):
                entities.extend(sels.item(i).inputGeometry)
        elif cad is not None:
            entities = cad.value
        for e in entities:
            component = geo.helper_component_of(e)
            if component is not None and any(component == h for h in helpers):
                return True
    return False


def kit_exec_cleanup(workspace_id: str = "") -> ToolResult:
    """Remove the workspace's helper geometry. Refused (``helper_in_use``) while
    any setup or operation of the workspace exists or any operation selects the
    geometry: deleting geometry a selection holds can take Fusion down."""
    if not workspace_id or len(workspace_id) > MAX_NAME:
        return refuse("invalid_input", "Pass the workspace_id.")
    design = active_design()
    if isinstance(design, Refused):
        return design.result
    helpers = geo.helper_occurrences(design, workspace_id)
    if not helpers:
        return ok({"removed": [], "note": "no helper geometry for this workspace"})
    cam, _why = upstream.cam_common().get_cam()
    if cam is not None:
        users: list[dict[str, object]] = []
        components = [h.component for h in helpers]
        for setup in upstream.cam_common().setups(cam):
            if (
                kit_cam.camkit_attributes(setup.attributes).get("workspace_id")
                == workspace_id
            ):
                users.append(
                    {
                        "kind": "setup",
                        "operation_id": setup.operationId,
                        "name": setup.name,
                    }
                )
        for op in upstream.cam_common().walk_operations(cam):
            owned = (
                kit_cam.camkit_attributes(op.attributes).get("workspace_id")
                == workspace_id
            )
            if owned or _selects_helper(op, components):
                users.append(
                    {
                        "kind": "operation",
                        "operation_id": op.operationId,
                        "name": op.name,
                    }
                )
        if users:
            return refuse(
                "helper_in_use",
                f"{len(users)} setup(s) or operation(s) still use the helper geometry; "
                "remove them first.",
                {"users": users},
            )
    removed: list[dict[str, object]] = []
    for occ in helpers:
        path = occ.fullPathName
        sketches = occ.component.sketches.count
        if not occ.deleteMe():
            return refuse(
                "write_failed",
                f"Fusion did not delete '{path}'.",
                {"removed": removed},
            )
        removed.append({"occurrence_path": path, "sketches": sketches})
    left = geo.helper_occurrences(design, workspace_id)
    if left:
        return refuse(
            "write_unverified",
            "Helper geometry is still present.",
            {"removed": removed},
        )
    return ok({"removed": removed})


# -- registration -------------------------------------------------------------------------

_S: dict[str, object] = {"type": "string"}
_I: dict[str, object] = {"type": "integer"}
_O: dict[str, object] = {"type": "object"}
_V3: dict[str, object] = {
    "type": "array",
    "items": {"type": "number"},
    "minItems": 3,
    "maxItems": 3,
}
_OWNER = {"workspace_id": _S, "logical_id": _S, "mutation_id": _S}

# name, write status, handler, main-thread timeout enforced, properties, required, description
# (registration.KIT_TOOLS' shape). The writes commit model and CAM changes, so they are
# exempt from the server's main-thread timeout, as upstream's doc_save is.
TOOLS: tuple[
    tuple[str, str, upstream.Handler, bool, dict[str, dict[str, object]], tuple[str, ...], str],
    ...,
] = (
    (
        "kit_exec_prepare", "write", kit_exec_prepare, False,
        {
            "name": _S, "target": _S, "revision": _S,
            "origin_mm": _V3, "x_axis": _V3, "z_axis": _V3,
            "stock_wcs_lower_mm": _V3, "stock_wcs_upper_mm": _V3, **_OWNER,
            "drawings": {"type": "array", "items": _O},
            "sheets": {"type": "array", "items": _O},
            "setup_id": _I,
        },
        (
            "name", "revision", "origin_mm", "x_axis", "z_axis",
            "stock_wcs_lower_mm", "stock_wcs_upper_mm", *_OWNER,
        ),
        "Executor: an owned setup (or, with setup_id, an adopted existing one) plus "
        "hidden helper geometry with selections drawn and sheets imported (part mm).",
    ),
    (
        "kit_exec_operation", "write", kit_exec_operation, False,
        {
            "setup_id": _I, "target": _S, "revision": _S, "spec": _O,
            "tool_index": _I, "tool_entry_sha256": _S, "preset_name": _S, **_OWNER,
        },
        ("setup_id", "revision", "spec", "tool_index", "tool_entry_sha256", *_OWNER),
        "Executor: one native operation from a translated spec (parameters on the "
        "input, selection, ownership, read-back); generation deferred.",
    ),
    (
        "kit_exec_toolpath_stats", "read", kit_exec_toolpath_stats, True,
        {"operation_ids": {"type": "array", "items": _I}}, ("operation_ids",),
        "Executor: state, machining time and feed/rapid distances (mm) per operation.",
    ),
    (
        "kit_exec_cleanup", "write", kit_exec_cleanup, False,
        {"workspace_id": _S}, ("workspace_id",),
        "Executor: remove the workspace's helper geometry once nothing uses it.",
    ),
)  # fmt: skip


__all__: list[str] = [
    "TOOLS",
    "decode_selection",
    "decode_spec",
    "kit_exec_cleanup",
    "kit_exec_operation",
    "kit_exec_prepare",
    "kit_exec_toolpath_stats",
    "selection_readback",
]
