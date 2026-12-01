"""Helper geometry for the executor: the hidden, owned "Toolpath helper geometry"
component holding the sketches (drive curves, points) and the imported sheets of
machined faces a translated operation selects.

A deviation from the kit's no-helper-geometry rule, made on purpose: Fusion's
curve, point and drive-surface selections take model entities, and the CAM
export states curves, points and sheets, not faces of the part. The component
stands where the target's component does (identity for a root body), so part
coordinates (mm) go in unchanged apart from the unit. Everything here carries
``toolpath.camkit`` attributes; cleanup removes owned geometry only.

Ported from toolpath/f360-experiments (``tp_import/fusion.py``, ``step.py``),
typed.
"""

from __future__ import annotations

import math
import os
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass

import adsk.core
import adsk.fusion

from .constants import ATTRIBUTE_GROUP
from .targets import HELPER_ROLE, ROLE_KEY, Target

HELPER_NAME = "Toolpath helper geometry"
DRAWING_KEY = "drawing"
"""Attribute naming the operation a sketch was drawn for."""
CHAIN_KEY = "chain"
"""Attribute holding a sketch's chain index within its drawing."""
AGAINST_KEY = "against"
"""Attribute: '1' where the chain's first curve runs against the chain."""
FIRST_KEY = "first"
"""Attribute: the entity token of a chain sketch's first curve."""
SHEET_KEY = "sheet"
"""Attribute naming the export entry an imported sheet came from."""
AXIS_LENGTH_MM = 10.0
"""How long the construction lines a frame is selected by run from its origin."""
OWNER_KEYS = ("workspace_id", "logical_id", "mutation_id")
CM_PER_MM = 0.1
ARC_AS_CHORD_MM = 1e-3
"""Fusion refuses an arc it cannot tell from its chord (measured 2706.1.17: r 0.397
mm over a 6 um chord); such an arc goes in as its chord where that stays this close."""

type Vec = tuple[float, float, float]


class DrawError(Exception):
    """A selection could not be drawn; the message says why."""


@dataclass(frozen=True, slots=True)
class Piece:
    """A chain piece: a polyline (``arc`` False) or an arc by start, mid, end."""

    points: tuple[Vec, ...]
    arc: bool


@dataclass(frozen=True, slots=True)
class ChainSpec:
    pieces: tuple[Piece, ...]
    closed: bool
    reversed: bool


@dataclass(frozen=True, slots=True)
class DrawnChain:
    """A drawn chain as the root assembly sees it, and whether its first curve
    runs against it (Fusion keeps sketch arcs counterclockwise)."""

    curves: list[adsk.core.Base]
    against: bool


def point(p: Sequence[float]) -> adsk.core.Point3D:
    return adsk.core.Point3D.create(
        p[0] * CM_PER_MM, p[1] * CM_PER_MM, p[2] * CM_PER_MM
    )


def _sub(a: Sequence[float], b: Sequence[float]) -> Vec:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def off_chord(start: Vec, mid: Vec, end: Vec) -> float:
    """How far an arc's middle point lies from its chord (mm)."""
    ab, am = _sub(end, start), _sub(mid, start)
    length2 = _dot(ab, ab)
    t = min(max(_dot(am, ab) / length2, 0.0), 1.0) if length2 > 0 else 0.0
    foot = (start[0] + ab[0] * t, start[1] + ab[1] * t, start[2] + ab[2] * t)
    return math.dist(mid, foot)


# -- the helper component -----------------------------------------------------------


def _owned_by(attrs: adsk.core.Attributes, workspace_id: str) -> bool:
    found = attrs.itemByName(ATTRIBUTE_GROUP, "workspace_id")
    return found is not None and found.value == workspace_id


def _stamp(attrs: adsk.core.Attributes, values: dict[str, str]) -> None:
    for key, value in values.items():
        existing = attrs.itemByName(ATTRIBUTE_GROUP, key)
        if existing is not None:
            existing.value = value
        else:
            attrs.add(ATTRIBUTE_GROUP, key, value)


def helper_occurrences(
    design: adsk.fusion.Design, workspace_id: str | None = None
) -> list[adsk.fusion.Occurrence]:
    """The root's helper occurrences (``role`` attribute), those of one workspace
    where given."""
    occs = design.rootComponent.occurrences
    out: list[adsk.fusion.Occurrence] = []
    for i in range(occs.count):
        occ = occs.item(i)
        role = occ.attributes.itemByName(ATTRIBUTE_GROUP, ROLE_KEY)
        if role is None or role.value != HELPER_ROLE:
            continue
        if workspace_id is None or _owned_by(occ.attributes, workspace_id):
            out.append(occ)
    return out


def ensure_helper(
    design: adsk.fusion.Design, target: Target, owner: dict[str, str]
) -> tuple[adsk.fusion.Occurrence, bool]:
    """The workspace's hidden helper occurrence, made where absent at the
    target's own placement; ``(occurrence, created)``."""
    existing = helper_occurrences(design, owner["workspace_id"])
    if existing:
        return existing[0], False
    transform = (
        target.occurrence.transform2
        if target.occurrence is not None
        else adsk.core.Matrix3D.create()
    )
    occ = design.rootComponent.occurrences.addNewComponent(transform)
    occ.component.name = HELPER_NAME
    _stamp(occ.attributes, {ROLE_KEY: HELPER_ROLE, **owner})
    occ.isLightBulbOn = False
    return occ, True


# -- sketches -----------------------------------------------------------------------------


class Sketcher:
    """Draws chains and points into one sketch on a component's XY plane, whose
    frame is the component's: part coordinates go in apart from the unit."""

    def __init__(
        self, component: adsk.fusion.Component, name: str, marks: dict[str, str]
    ) -> None:
        self.sketch = component.sketches.add(component.xYConstructionPlane)
        self.sketch.name = name
        self.sketch.isComputeDeferred = True
        _stamp(self.sketch.attributes, marks)
        self.against = False

    def chain(self, chain: ChainSpec) -> list[adsk.fusion.SketchCurve]:
        """The chain's pieces as connected sketch lines and arcs, in order. An arc
        Fusion refuses goes in as its chord where that stays within
        ``ARC_AS_CHORD_MM``. Sets ``against`` where the first curve runs
        against the chain."""
        curves: list[adsk.fusion.SketchCurve] = []
        self.against = False
        sketch_points = self.sketch.sketchPoints
        lines = self.sketch.sketchCurves.sketchLines
        arcs = self.sketch.sketchCurves.sketchArcs
        first: adsk.fusion.SketchPoint | None = None
        prev: adsk.fusion.SketchPoint | None = None
        last = len(chain.pieces) - 1

        def end(p: Vec, is_last: bool) -> adsk.fusion.SketchPoint | adsk.core.Point3D:
            # A closed chain ends on its first point, which must be the same sketch point.
            if chain.closed and is_last and first is not None:
                return first
            return point(p)

        for i, piece in enumerate(chain.pieces):
            pts = piece.points
            if prev is None:
                prev = first = sketch_points.add(point(pts[0]))
            if piece.arc:
                start, mid, stop = pts
                try:
                    arc = arcs.addByThreePoints(prev, point(mid), end(stop, i == last))
                except Exception as e:
                    if off_chord(start, mid, stop) > ARC_AS_CHORD_MM:
                        raise DrawError(f"Fusion refused an arc: {e}") from e
                    pts = (start, stop)  # drawn as its chord, below
                else:
                    curves.append(arc)
                    a, b = arc.startSketchPoint, arc.endSketchPoint
                    target = point(stop)
                    reversed_arc = a.geometry.distanceTo(
                        target
                    ) < b.geometry.distanceTo(target)
                    prev = a if reversed_arc else b
                    if i == 0:
                        self.against = reversed_arc
                    continue
            for j, p in enumerate(pts[1:], start=2):
                line = lines.addByTwoPoints(prev, end(p, i == last and j == len(pts)))
                curves.append(line)
                prev = line.endSketchPoint
        return curves

    def points(self, pts: Sequence[Vec]) -> list[adsk.fusion.SketchPoint]:
        return [self.sketch.sketchPoints.add(point(p)) for p in pts]

    def done(self) -> adsk.fusion.Sketch:
        self.sketch.isComputeDeferred = False
        return self.sketch


def _in_context(
    entities: Sequence[adsk.fusion.SketchCurve | adsk.fusion.SketchPoint],
    occ: adsk.fusion.Occurrence,
) -> list[adsk.core.Base]:
    return [e.createForAssemblyContext(occ) for e in entities]


def _sketches(
    occ: adsk.fusion.Occurrence, key: str
) -> list[tuple[int, adsk.fusion.Sketch]]:
    sketches = occ.component.sketches
    out: list[tuple[int, adsk.fusion.Sketch]] = []
    for i in range(sketches.count):
        s = sketches.item(i)
        mark = s.attributes.itemByName(ATTRIBUTE_GROUP, DRAWING_KEY)
        if mark is None or mark.value != key:
            continue
        index = s.attributes.itemByName(ATTRIBUTE_GROUP, CHAIN_KEY)
        out.append((int(index.value) if index is not None else 0, s))
    return sorted(out, key=lambda kv: kv[0])


def has_drawing(occ: adsk.fusion.Occurrence, key: str) -> bool:
    return bool(_sketches(occ, key))


def delete_drawing(occ: adsk.fusion.Occurrence, key: str) -> int:
    """Delete the sketches drawn for ``key`` (none selected by an operation);
    how many went."""
    found = _sketches(occ, key)
    for _index, sketch in found:
        sketch.deleteMe()
    return len(found)


def draw_chains(
    occ: adsk.fusion.Occurrence, key: str, chains: Sequence[ChainSpec]
) -> list[DrawnChain]:
    """One sketch per chain (a chain selection takes in its sketch's curves).
    All or nothing: where a chain is refused, the sketches drawn for ``key`` so
    far are deleted (no operation selects them yet) and the error goes on."""
    out: list[DrawnChain] = []
    made: list[adsk.fusion.Sketch] = []
    try:
        for i, c in enumerate(chains):
            sketcher = Sketcher(
                occ.component, f"{key} {i + 1}", {DRAWING_KEY: key, CHAIN_KEY: str(i)}
            )
            made.append(sketcher.sketch)
            curves = sketcher.chain(c)
            sketch = sketcher.done()
            _stamp(
                sketch.attributes,
                {
                    AGAINST_KEY: "1" if sketcher.against else "0",
                    FIRST_KEY: curves[0].entityToken if curves else "",
                },
            )
            out.append(DrawnChain(_in_context(curves, occ), sketcher.against))
    except Exception:
        for sketch in made:
            sketch.deleteMe()
        raise
    return out


def drawn_chains(occ: adsk.fusion.Occurrence, key: str) -> list[DrawnChain] | None:
    """The chains drawn for ``key`` earlier, first curve first; None if none."""
    found = _sketches(occ, key)
    if not found:
        return None
    out: list[DrawnChain] = []
    for _index, sketch in found:
        against = sketch.attributes.itemByName(ATTRIBUTE_GROUP, AGAINST_KEY)
        first = sketch.attributes.itemByName(ATTRIBUTE_GROUP, FIRST_KEY)
        all_curves = sketch.sketchCurves
        curves = [all_curves.item(i) for i in range(all_curves.count)]
        token = first.value if first is not None else ""
        curves.sort(key=lambda c: c.entityToken != token)
        out.append(
            DrawnChain(
                _in_context(curves, occ), against is not None and against.value == "1"
            )
        )
    return out


def draw_points(
    occ: adsk.fusion.Occurrence, key: str, pts: Sequence[Vec]
) -> list[adsk.core.Base]:
    sketcher = Sketcher(occ.component, key, {DRAWING_KEY: key, CHAIN_KEY: "0"})
    drawn = sketcher.points(pts)
    sketcher.done()
    return _in_context(drawn, occ)


def drawn_points(occ: adsk.fusion.Occurrence, key: str) -> list[adsk.core.Base] | None:
    """The points drawn for ``key`` earlier (not the sketch's origin); None if none."""
    found = _sketches(occ, key)
    if not found:
        return None
    sketch = found[0][1]
    origin = sketch.originPoint
    sp = sketch.sketchPoints
    pts = [sp.item(i) for i in range(sp.count)]
    return _in_context([p for p in pts if p != origin], occ)


@dataclass(frozen=True, slots=True)
class Axes:
    """A frame drawn as fixed construction lines along its Z and X from its
    origin, as the root assembly sees them: what a setup's WCS (``axesZX``,
    origin ``point``) or an operation's tool orientation selects."""

    z_line: adsk.core.Base
    x_line: adsk.core.Base
    origin: adsk.core.Base


def draw_axes(
    occ: adsk.fusion.Occurrence, key: str, origin: Vec, x_axis: Vec, z_axis: Vec
) -> Axes:
    """Draw a frame (part mm, unit axes) as ``Axes`` in one sketch keyed ``key``."""
    sketcher = Sketcher(occ.component, key, {DRAWING_KEY: key, CHAIN_KEY: "0"})
    sketch = sketcher.sketch
    start = sketch.sketchPoints.add(point(origin))
    lines = sketch.sketchCurves.sketchLines
    drawn: list[adsk.fusion.SketchLine] = []
    for axis in (z_axis, x_axis):
        end = tuple(o + AXIS_LENGTH_MM * a for o, a in zip(origin, axis, strict=True))
        line = lines.addByTwoPoints(start, point(end))
        line.isConstruction = True
        line.isFixed = True
        drawn.append(line)
    sketcher.done()
    z_line, x_line = drawn
    return Axes(
        z_line.createForAssemblyContext(occ),
        x_line.createForAssemblyContext(occ),
        start.createForAssemblyContext(occ),
    )


def drawn_axes(occ: adsk.fusion.Occurrence, key: str) -> Axes | None:
    """The frame drawn for ``key`` earlier (Z line, then X line); None if none."""
    found = _sketches(occ, key)
    if not found:
        return None
    curves = found[0][1].sketchCurves
    if curves.count != 2:
        return None
    z_line = adsk.fusion.SketchLine.cast(curves.item(0))
    x_line = adsk.fusion.SketchLine.cast(curves.item(1))
    if z_line is None or x_line is None:
        return None
    return Axes(
        z_line.createForAssemblyContext(occ),
        x_line.createForAssemblyContext(occ),
        z_line.startSketchPoint.createForAssemblyContext(occ),
    )


# -- sheets of faces ------------------------------------------------------------------


def _bodies(occ: adsk.fusion.Occurrence) -> list[adsk.fusion.BRepBody]:
    """The bodies of ``occ`` and every occurrence under it, as ``occ`` sees them."""
    bodies = occ.bRepBodies
    out = [bodies.item(i) for i in range(bodies.count)]
    children = occ.childOccurrences
    for i in range(children.count):
        out.extend(_bodies(children.item(i)))
    return out


def sheet_occurrence(
    helper: adsk.fusion.Occurrence, entry: str
) -> adsk.fusion.Occurrence | None:
    """The sheet imported for ``entry``, as the root assembly sees it. Its mark
    is on that proxy: Fusion keeps an occurrence proxy's attributes apart from
    the native occurrence's (2706.1.17)."""
    children = helper.childOccurrences
    for i in range(children.count):
        child = children.item(i)
        mark = child.attributes.itemByName(ATTRIBUTE_GROUP, SHEET_KEY)
        if mark is not None and mark.value == entry:
            return child
    return None


def sheet_faces(occ: adsk.fusion.Occurrence) -> list[adsk.core.Base]:
    faces: list[adsk.core.Base] = []
    for body in _bodies(occ):
        fs = body.faces
        faces.extend(fs.item(i) for i in range(fs.count))
    return faces


def import_sheet(
    helper: adsk.fusion.Occurrence, entry: str, step_text: str
) -> adsk.fusion.Occurrence:
    """Import a sheet's STEP into the helper component, hidden and marked; the
    occurrence as the root assembly sees it. A file Fusion reads no body from is
    refused, leaving nothing behind."""
    folder = tempfile.mkdtemp(prefix="camkit-sheet-")
    try:
        path = os.path.join(folder, os.path.basename(entry) or "sheet.step")
        with open(path, "w", encoding="utf-8") as f:
            f.write(step_text)
        app = adsk.core.Application.get()
        manager = app.importManager
        options = manager.createSTEPImportOptions(path)
        made = manager.importToTarget2(options, helper.component)
    finally:
        # The customer's sheet must not stay in $TMPDIR; Fusion has read it.
        shutil.rmtree(folder, ignore_errors=True)
    occs = [adsk.fusion.Occurrence.cast(made.item(i)) for i in range(made.count)]
    found = [o for o in occs if o is not None]
    if len(found) != 1 or not _bodies(found[0]):
        for o in found:
            o.deleteMe()
        raise DrawError(f"Fusion read no body from sheet {entry}")
    # Imported into the helper's component, it comes back already as the root
    # sees it, through the helper occurrence (2706.1.17).
    made_occ = found[0]
    if made_occ.assemblyContext is None:
        made_occ = made_occ.createForAssemblyContext(helper)
    made_occ.component.name = f"{HELPER_NAME}: {entry}"
    _stamp(made_occ.attributes, {SHEET_KEY: entry})
    return made_occ


# -- the part's own faces -----------------------------------------------------------------


def part_cylinders(
    design: adsk.fusion.Design, target: Target, pts: Sequence[Vec], tolerance_mm: float
) -> list[adsk.core.Base]:
    """The target body's cylindrical faces within ``tolerance_mm`` of each part
    point, as the root assembly sees them: the one selection touching the part."""
    root = design.rootComponent
    native_body = target.body
    faces: list[adsk.core.Base] = []
    tokens: set[str] = set()
    for p in pts:
        world = point(p)
        if target.occurrence is not None:
            world.transformBy(target.occurrence.transform2)
        found = root.findBRepUsingPoint(
            world,
            adsk.fusion.BRepEntityTypes.BRepFaceEntityType,
            tolerance_mm * CM_PER_MM,
            False,
        )
        for i in range(found.count):
            face = adsk.fusion.BRepFace.cast(found.item(i))
            if face is None:
                continue
            native = face.nativeObject or face
            if native.body != native_body:
                continue
            if face.geometry.surfaceType != adsk.core.SurfaceTypes.CylinderSurfaceType:
                continue
            if face.entityToken not in tokens:
                tokens.add(face.entityToken)
                faces.append(face)
    return faces


# -- cleanup --------------------------------------------------------------------------------


def helper_component_of(entity: adsk.core.Base) -> adsk.fusion.Component | None:
    """The component a selected sketch entity or face natively lives in."""
    for kind in (adsk.fusion.SketchCurve, adsk.fusion.SketchPoint):
        e = kind.cast(entity)
        if e is not None:
            return e.parentSketch.parentComponent
    face = adsk.fusion.BRepFace.cast(entity)
    if face is not None:
        return (face.nativeObject or face).body.parentComponent
    return None
