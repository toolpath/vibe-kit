"""A CAM export's milling actions as passes the translators take.

Each pass is read from its tactic alone: no meshes, and of a sheet's faces only
the levels of a floor pass's flats, which nothing else states. Points are part
coordinates (mm); heights, levels and bands are z in the setup's WCS, each also
stated from the part, the stock or a feature (``references``). A tactic's
geometry is the part's, never offset by the stocks: the translators leave them.

Ported from toolpath/f360-experiments (``tp_import/plan.py``), typed.
"""

from __future__ import annotations

import itertools
import math
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal

from camkit.cam_export.reader import CamExport
from camkit.cam_export.records import (
    BoreTactic,
    ChamferTactic,
    Collision,
    ContourTactic,
    Curve,
    CutDirection,
    DrillCycleKind,
    DrillCycleTactic,
    FaceTactic,
    FloorTactic,
    Heights,
    HoleLine,
    Links,
    MillingAction,
    Reference,
    RoughTactic,
    SlotTactic,
    SpiralCone,
    SurfaceFinishTactic,
    Tactic,
    ThreadMillTactic,
    ToolKind,
    TraceTactic,
    UndercutTactic,
    UnknownTactic,
)
from camkit.errors import InvalidInput
from camkit.geometry import Frame, Vec3
from camkit.ids import ToolKey

DEFAULT_RAMP_DEG = 2.0
"""The ramp angle a pass that states none takes: ModuleWorks' default."""
LEVEL_TOL_MM = 0.001
"""Heights closer than this are one level; also the slack a level's stepdown gets."""
SAME_AXIS_RAD = 1e-6
"""How far two WCS may turn their z and still be one tool axis: float noise."""
NOT_CALCULATED = (
    "tp-rs planned this job's milling and calculated none of it, so no pass is "
    "checked for shaft or holder contact or for reach, and heights read high where "
    "it could not know what was cut. Generate and simulate before trusting it."
)

type PassKind = Literal[
    "facing",
    "adaptive",
    "pocket_clearing",
    "wall",
    "corner_round",
    "helix",
    "hole_wall",
    "floor",
    "annular_floor",
    "surface",
    "spiral",
    "slot",
    "chamfer",
    "undercut",
    "drill",
    "tap",
    "thread_mill",
]


# ------------------------------------------------------------------ chains


@dataclass(frozen=True, slots=True)
class Polyline:
    points: tuple[Vec3, ...]


@dataclass(frozen=True, slots=True)
class Arc:
    """An arc by three points: its start, its point halfway round, its end."""

    start: Vec3
    mid: Vec3
    end: Vec3

    @property
    def points(self) -> tuple[Vec3, Vec3, Vec3]:
        return (self.start, self.mid, self.end)


type Piece = Polyline | Arc


@dataclass(frozen=True, slots=True)
class Chain:
    """Lines and arcs end to end, in part coordinates (mm)."""

    pieces: tuple[Piece, ...]
    closed: bool

    def first_point(self) -> Vec3:
        return self.pieces[0].points[0]

    def points(self) -> Iterator[Vec3]:
        for q in self.pieces:
            yield from q.points


# ----------------------------------------------------------------- records


@dataclass(frozen=True, slots=True)
class HeightRef:
    """What tp-rs measures a height from, at WCS ``z``; a feature's names a
    ``point`` of its faces at that height (part coordinates)."""

    reference: Reference
    z: float
    point: Vec3 | None


@dataclass(frozen=True, slots=True)
class PassFeeds:
    spindle_rpm: float
    cutting_feed_rate: float
    ramp_feed_rate: float
    retract_feed_rate: float | None
    """None where the tool leaves the material at rapid."""


@dataclass(frozen=True, slots=True)
class FacePasses:
    pass_angle_deg: float
    pass_extension: float
    side_extension: float


@dataclass(frozen=True, slots=True)
class HoleSpan:
    """A hole cycle's line from where it starts feeding to where the tip stops,
    the floor stock short of tp-rs's bottom (part coordinates)."""

    top: Vec3
    bottom: Vec3


@dataclass(frozen=True, slots=True)
class ThreadSpec:
    diameter: float
    height: float
    pitch: float
    handedness: Literal["Right", "Left"]
    side: Literal["Internal", "External"]
    radial_cuts: int


@dataclass(frozen=True, slots=True)
class SpiralSpec:
    centers: tuple[Vec3, ...]
    rim_radius: float
    inner_radius: float


@dataclass(frozen=True, slots=True)
class PassSpec:
    """A planned milling pass, everything a translator reads.

    ``z_range`` is ``(bottom, top)``; ``band`` is ``(top, tip_stop)``, the tip
    stopping the floor stock above the bottom. Family fields are None (or
    empty) where the pass's ``kind`` does not use them.
    """

    name: str
    intent: str
    tool: ToolKey
    tool_name: str
    tool_kind: ToolKind
    tool_diameter: float
    tool_taper_deg: float | None
    axial_stock_to_leave: float
    radial_stock_to_leave: float
    feature_types: tuple[str, ...]
    floor_stock: float
    tip_stop: float
    z_range: tuple[float, float]
    band: tuple[float, float]
    clearance: float | None
    feed_distance: float
    references: Mapping[str, HeightRef]
    collision: Collision | None
    cut_direction: CutDirection | None
    links: Links | None
    arc_fit_tolerance: float | None
    sheets_step: str | None
    tolerance: float
    feeds: PassFeeds
    ramp_deg: float = DEFAULT_RAMP_DEG
    kind: PassKind | None = None
    unmapped_reason: str | None = None
    stepover: float | None = None
    stepdown: float | None = None
    levels: tuple[float, ...] | None = None
    drive_chains: tuple[Chain, ...] = ()
    containment: tuple[Chain, ...] | None = None
    surfaces_step: str | None = None
    face_outlines: tuple[Chain, ...] = ()
    face_passes: FacePasses | None = None
    ramp_diameters: tuple[float, float] | None = None
    target_stepover: float | None = None
    min_trochoid_radius: float | None = None
    fine_step: float | None = None
    min_fine_step: float | None = None
    ignore_thinner_than: float | None = None
    machines_flats: bool | None = None
    feed_out_above: float | None = None
    axis_offset: float | None = None
    helix_pitch: float | None = None
    slot_outlines: tuple[Chain, ...] = ()
    chamfer_axial_shift: float | None = None
    hole_lines: tuple[HoleSpan, ...] = ()
    hop: float | None = None
    peck_depth: float | None = None
    cycle: DrillCycleKind | None = None
    thread: ThreadSpec | None = None
    silhouette_margin: float | None = None
    geodesic_morphs: bool | None = None
    """Set for a geodesic finish only: whether it blends between edges."""
    spiral: SpiralSpec | None = None


@dataclass(frozen=True, slots=True)
class Pass:
    """A milling action read: its identity, any failure, and its plan.

    ``spec`` is None for an action refused before it was planned. A failed
    action planned far enough has a ``spec`` (``is_planned``) that a receiver
    may rebuild anyway, unchecked.
    """

    index: int
    name: str
    intent: str
    tool: ToolKey
    failed: str | None
    is_planned: bool
    is_refused_plan: bool
    spec: PassSpec | None


@dataclass(frozen=True, slots=True)
class SetupPasses:
    """A milling setup, named ``"<n> <direction>"``, with its passes in order."""

    index: int
    name: str
    direction: Vec3
    wcs: Frame
    passes: tuple[Pass, ...]


# ------------------------------------------------------------------ reading


def read_setups(export: CamExport) -> tuple[SetupPasses, ...]:
    """Every milling setup with its passes, numbered within it. Lathe setups,
    which a turned part's export holds first, are left out with their actions."""
    setups = export.milling_setups()
    grouped: dict[int, list[Pass]] = {s.index: [] for s in setups}
    for action in export.milling_actions():
        passes = grouped.get(action.setup)
        if passes is not None:
            passes.append(read_pass(export, action, len(passes) + 1))
    return tuple(
        SetupPasses(
            index=s.index,
            name=f"{n} {direction_name(s.direction)}",
            direction=s.direction,
            wcs=s.wcs,
            passes=tuple(grouped[s.index]),
        )
        for n, s in enumerate(setups, start=1)
    )


def read_pass(export: CamExport, action: MillingAction, number: int) -> Pass:
    """``action`` as a pass, named ``"<number> <intent>"`` within its setup."""
    name = f"{number} {action.intent}"
    plan = action.plan
    if plan is None:
        return Pass(
            index=action.index,
            name=name,
            intent=action.intent,
            tool=action.tool,
            failed=action.failed,
            is_planned=False,
            is_refused_plan=action.failed is not None and not export.is_calculated,
            spec=None,
        )
    tool = export.tool_of(action)
    wcs = export.setup_of(action).wcs
    floor = 0.0 if plan.is_through else action.axial_stock_to_leave
    heights = plan.heights
    tip = heights.bottom + floor
    feeds = plan.feeds
    spec = PassSpec(
        name=name,
        intent=action.intent,
        tool=action.tool,
        tool_name=tool.name,
        tool_kind=tool.kind,
        tool_diameter=tool.geometry.diameter,
        tool_taper_deg=tool.geometry.taper_deg,
        axial_stock_to_leave=action.axial_stock_to_leave,
        radial_stock_to_leave=action.radial_stock_to_leave,
        feature_types=tuple(sorted({export.features[t].type for t in action.features})),
        floor_stock=floor,
        tip_stop=tip,
        z_range=(heights.bottom, heights.top),
        band=(heights.top, tip),
        clearance=heights.clearance,
        feed_distance=heights.feed_distance,
        references=references(heights),
        collision=plan.collision,
        cut_direction=plan.cut_direction,
        links=plan.links,
        arc_fit_tolerance=plan.arc_fit_tolerance,
        sheets_step=None if plan.sheets is None else plan.sheets.step,
        tolerance=plan.tolerance,
        feeds=PassFeeds(
            spindle_rpm=feeds.spindle_rpm,
            cutting_feed_rate=feeds.cutting_feed_rate,
            ramp_feed_rate=feeds.plunge_feed_rate,
            retract_feed_rate=feeds.retract_feed_rate,
        ),
    )
    spec = read_tactic(spec, plan.tactic, wcs)
    if spec.kind == "floor" and spec.sheets_step is not None:
        text = export.entry(spec.sheets_step).decode("utf-8", "replace")
        spec = replace(spec, levels=floor_levels(text, wcs, *spec.z_range))
    return Pass(
        index=action.index,
        name=name,
        intent=action.intent,
        tool=action.tool,
        failed=action.failed,
        is_planned=action.failed is not None,
        is_refused_plan=False,
        spec=spec,
    )


def references(heights: Heights) -> dict[str, HeightRef]:
    """What tp-rs measures the clearance, top and bottom from, by height name;
    empty for an export from before it stated them."""
    rel = heights.relative
    if rel is None:
        return {}
    return {
        name: HeightRef(r.reference, z - r.offset, r.point)
        for name, z, r in (
            ("clearance", heights.clearance, rel.clearance),
            ("top", heights.top, rel.top),
            ("bottom", heights.bottom, rel.bottom),
        )
    }


def read_tactic(p: PassSpec, tactic: Tactic, wcs: Frame) -> PassSpec:
    """``p`` with its family's fields and ``kind`` set, or ``unmapped_reason``."""
    match tactic:
        case FaceTactic():
            return _face(p, tactic, wcs)
        case RoughTactic():
            return _clear(p, tactic, wcs)
        case ContourTactic():
            return _contour(p, tactic, wcs)
        case BoreTactic():
            return _bore(p, tactic, wcs)
        case SlotTactic():
            return replace(
                p,
                slot_outlines=chains(tactic.outlines, wcs),
                levels=stepped_levels(*p.band, tactic.stepdown),
                kind="slot",
            )
        case ChamferTactic():
            return replace(
                p,
                drive_chains=chains(tactic.edges, wcs),
                chamfer_axial_shift=tactic.axial_shift,
                kind="chamfer",
            )
        case DrillCycleTactic():
            return replace(
                p,
                hole_lines=hole_spans(p, tactic.holes, wcs),
                hop=tactic.hop,
                peck_depth=None if tactic.peck is None else tactic.peck.depth,
                cycle=tactic.cycle,
                kind="tap" if tactic.cycle == "Tap" else "drill",
            )
        case ThreadMillTactic():
            return replace(
                p,
                hole_lines=hole_spans(p, tactic.holes, wcs),
                hop=tactic.hop,
                thread=ThreadSpec(
                    diameter=tactic.diameter,
                    height=tactic.height,
                    pitch=tactic.pitch,
                    handedness=tactic.handedness,
                    side=tactic.side,
                    radial_cuts=tactic.radial_cuts,
                ),
                kind="thread_mill",
            )
        case FloorTactic():
            return _floor(p, tactic, wcs)
        case SurfaceFinishTactic():
            return _surface_finish(p, tactic, wcs)
        case UndercutTactic():
            if not tactic.walls:
                return replace(p, unmapped_reason="an undercut naming no walls")
            return replace(
                p,
                drive_chains=chains(tactic.walls, wcs),
                levels=tuple(sorted(tactic.levels, reverse=True)),
                kind="undercut",
            )
        case TraceTactic():
            # The tool's own path with the stocks in it: no strategy rebuilds it.
            return replace(p, unmapped_reason="no translation of a Trace tactic")
        case UnknownTactic():
            return replace(
                p, unmapped_reason=f"no translation of a {tactic.family} tactic"
            )


def _face(p: PassSpec, t: FaceTactic, wcs: Frame) -> PassSpec:
    top, bottom = p.band
    return replace(
        p,
        stepover=t.stepover,
        # Equal layers down the band.
        stepdown=(top - bottom) / t.layers if t.layers > 1 else None,
        face_outlines=chains(t.outlines, wcs),
        face_passes=FacePasses(t.pass_angle_deg, t.pass_extension, t.side_extension),
        kind="facing",
    )


def _clear(p: PassSpec, t: RoughTactic, wcs: Frame) -> PassSpec:
    d = p.tool_diameter
    ramp = t.ramp
    return replace(
        p,
        stepover=t.stepover,
        stepdown=t.stepdown,
        ramp_deg=ramp.angle_deg,
        # Fractions of the tool's diameter. ModuleWorks enforces the minimum only
        # where it is no wider than the ramp; Fusion always enforces one.
        ramp_diameters=(
            ramp.length_ratio * d,
            min(ramp.min_diameter_ratio, ramp.length_ratio) * d,
        ),
        target_stepover=t.target_stepover,
        min_trochoid_radius=t.min_trochoid_radius,
        fine_step=t.fine_step,
        min_fine_step=t.min_fine_step,
        ignore_thinner_than=t.ignore_thinner_than,
        machines_flats=t.machines_flats,
        containment=None if t.containment is None else chains(t.containment, wcs),
        kind="adaptive" if t.family == "AdaptiveRough" else "pocket_clearing",
    )


def _contour(p: PassSpec, t: ContourTactic, wcs: Frame) -> PassSpec:
    """Walls with the metal on their left, which the wall translator runs with
    the tool on their right."""
    return replace(
        p,
        levels=stepped_levels(*p.band, t.stepdown),
        drive_chains=chains(t.walls, wcs),
        feed_out_above=t.feed_out_above,
        axis_offset=t.axis_offset,
        # A corner round's walls are its outer fillets' lower edges.
        kind="corner_round" if p.tool_kind == "CornerRoundingMill" else "wall",
    )


def _bore(p: PassSpec, t: BoreTactic, wcs: Frame) -> PassSpec:
    """Each hole's own circle, the tool on its left, inside."""
    drive = tuple(oriented(chain(c, wcs), True, wcs) for c in t.walls)
    if not t.is_helical:
        return replace(
            p,
            drive_chains=drive,
            levels=stepped_levels(*p.band, t.stepdown),
            kind="hole_wall",
        )
    radii = [chain_radius(c) for c in drive]
    known = [r for r in radii if r is not None]
    if not known or len(known) != len(radii):
        return replace(
            p,
            drive_chains=drive,
            unmapped_reason="a helical bore whose wall is not a circle",
        )
    # tp-rs states the helix by its pitch; Fusion ramps by the angle the pitch
    # makes on the tightest tool-center circle.
    center = min(known) - p.tool_diameter / 2 - p.radial_stock_to_leave
    return replace(
        p,
        drive_chains=drive,
        helix_pitch=t.stepdown,
        # One level, the bottom: the helix ramps the whole band in one go.
        levels=(p.tip_stop,),
        ramp_deg=math.degrees(math.atan2(t.stepdown, 2 * math.pi * center)),
        kind="helix",
    )


def _floor(p: PassSpec, t: FloorTactic, wcs: Frame) -> PassSpec:
    if t.pattern == "Annular":
        # Rings lapped once round, the tool inside each ring's outer edge.
        rings = tuple(
            oriented(
                chain(
                    Curve(
                        vertexes=(
                            (f.center[0] + f.outer_radius, f.center[1], 1.0),
                            (f.center[0] - f.outer_radius, f.center[1], 1.0),
                        ),
                        is_closed=True,
                        z=f.z,
                    ),
                    wcs,
                ),
                True,
                wcs,
            )
            for f in t.floors
        )
        return replace(
            p,
            drive_chains=rings,
            levels=(p.tip_stop,),
            stepover=t.stepover,
            kind="annular_floor",
        )
    if t.containment is not None:
        return replace(
            p, containment=chains(t.containment, wcs), stepover=t.stepover, kind="floor"
        )
    # No outline tp-rs could read: the floors' faces, the sheet, bound it.
    if p.sheets_step is None:
        return replace(p, unmapped_reason="a floor with neither an outline nor faces")
    return replace(p, surfaces_step=p.sheets_step, stepover=t.stepover, kind="floor")


def _surface_finish(p: PassSpec, t: SurfaceFinishTactic, wcs: Frame) -> PassSpec:
    if t.pattern == "Spiral":
        return _spiral(p, t.cones, wcs, t.stepover)
    if p.sheets_step is None:
        return replace(p, unmapped_reason="a surface finish naming no faces")
    return replace(
        p,
        surfaces_step=p.sheets_step,
        stepover=t.stepover,
        containment=chains(t.bound_curves, wcs) if t.bound == "Containment" else None,
        silhouette_margin=t.silhouette_margin if t.bound == "Silhouette" else None,
        geodesic_morphs=t.morphs if t.pattern == "Geodesic" else None,
        kind="surface",
    )


def _spiral(
    p: PassSpec, cones: Sequence[SpiralCone], wcs: Frame, stepover: float
) -> PassSpec:
    """A spiral down each cone, centered on its axis at its top, out to its rim.
    The cones of one pass are one shape, so one rim radius serves them all."""
    if not cones:
        return replace(p, unmapped_reason="a spiral naming no cones")
    c = cones[0]
    run, rise = c.top_radius - c.bottom_radius, c.top - c.bottom
    slant = math.hypot(run, rise)
    return replace(
        p,
        spiral=SpiralSpec(
            centers=tuple(
                wcs.to_parent_point(Vec3(k.center[0], k.center[1], k.top))
                for k in cones
            ),
            rim_radius=c.top_radius,
            # Where the ball's center stands touching the cone at the pilot circle.
            inner_radius=max(0.0, c.bottom_radius - p.tool_diameter / 2 * rise / slant),
        ),
        # tp-rs steps down the slant; a planar spiral steps across its run.
        stepover=stepover * run / slant,
        kind="spiral",
    )


def hole_spans(
    p: PassSpec, holes: Iterable[HoleLine], wcs: Frame
) -> tuple[HoleSpan, ...]:
    """Hole lines with each bottom stopped the floor stock short along the
    setup's direction (tp-rs states each bottom leaving no stock)."""
    return tuple(
        HoleSpan(h.start, h.bottom + wcs.z_axis.scaled(p.floor_stock)) for h in holes
    )


# ------------------------------------------------------------------ levels


def stepped_levels(top: float, bottom: float, stepdown: float) -> tuple[float, ...]:
    """The levels from ``top`` down to ``bottom``: a stepdown apart from the top,
    the short remainder last, ``top`` itself never (tp-rs's and ModuleWorks' rule)."""
    if stepdown <= 0 or top <= bottom:
        return (bottom,)
    levels = []
    z = top - stepdown
    while z > bottom + 1e-6:
        levels.append(z)
        z -= stepdown
    return (*levels, bottom)


_ENTITY = re.compile(r"#(\d+)\s*=\s*([^;]*);")
_MM = re.compile(r"SI_UNIT\(\s*\.MILLI\.\s*,\s*\.METRE\.\s*\)")
_FACE = re.compile(r"ADVANCED_FACE\(.*,\s*#(\d+)\s*,\s*\.([TF])\.\s*\)", re.S)
_PLANE = re.compile(r"PLANE\(.*,\s*#(\d+)\s*\)", re.S)
_TUPLE = re.compile(r"\(([^()]*)\)\s*\)$")


def floor_levels(step: str, wcs: Frame, bottom: float, top: float) -> tuple[float, ...]:
    """WCS heights of the flats facing up the tool axis in a sheet's STEP text,
    within ``bottom..top``, highest first: the floors a floor pass cuts."""
    entities = {k: v.strip() for k, v in _ENTITY.findall(step)}
    mm_per_unit = 1.0 if _MM.search(step) else 1000.0

    def numbers(entity: str) -> list[float]:
        m = _TUPLE.search(entities.get(entity, ""))
        if m is None:
            return []
        return [float(x) for x in m.group(1).split(",")]

    heights: list[float] = []
    for entity in entities.values():
        face = _FACE.fullmatch(entity)
        plane = face and _PLANE.fullmatch(entities.get(face.group(1), ""))
        if not face or not plane:
            continue
        refs = re.findall(r"#(\d+)", entities.get(plane.group(1), ""))
        if len(refs) < 2:
            continue
        location, axis = numbers(refs[0]), numbers(refs[1])
        if len(location) != 3 or len(axis) != 3:
            continue
        sense = 1.0 if face.group(2) == "T" else -1.0
        facing = Vec3(*axis).dot(wcs.z_axis) * sense
        height = wcs_z(wcs, Vec3(*location).scaled(mm_per_unit))
        if facing > 1 - 1e-6 and bottom - LEVEL_TOL_MM <= height <= top + LEVEL_TOL_MM:
            heights.append(height)
    levels: list[float] = []
    for height in sorted(heights, reverse=True):
        if not levels or levels[-1] - height > LEVEL_TOL_MM:
            levels.append(height)
    return tuple(levels)


# ------------------------------------------------------------------ curves


def segments(
    curve: Curve,
) -> Iterator[tuple[Vec3, Vec3, Vec3 | None]]:
    """A curve's lines and arcs in its setup's frame: ``(start, end, None)`` for
    a line, ``(start, end, mid)`` for an arc, ``mid`` its point halfway round."""
    z = curve.z
    vs = curve.vertexes
    count = len(vs) if curve.is_closed else len(vs) - 1
    for i in range(max(count, 0)):
        (ax, ay, bulge), (bx, by, _) = vs[i], vs[(i + 1) % len(vs)]
        a, b = Vec3(ax, ay, z), Vec3(bx, by, z)
        if bulge == 0:
            yield a, b, None
            continue
        # Off the chord's midpoint by the sagitta, right of the chord where the
        # arc runs counterclockwise.
        dx, dy = bx - ax, by - ay
        sagitta = bulge / 2
        yield a, b, Vec3((ax + bx) / 2 + sagitta * dy, (ay + by) / 2 - sagitta * dx, z)


def chain(curve: Curve, wcs: Frame) -> Chain:
    """An export curve as a chain in part coordinates: runs of lines as
    polylines, arcs by three points."""
    pieces: list[Piece] = []
    for a, b, mid in segments(curve):
        pa, pb = wcs.to_parent_point(a), wcs.to_parent_point(b)
        last = pieces[-1] if pieces else None
        if mid is not None:
            pieces.append(Arc(pa, wcs.to_parent_point(mid), pb))
        elif isinstance(last, Polyline):
            pieces[-1] = Polyline((*last.points, pb))
        else:
            pieces.append(Polyline((pa, pb)))
    return Chain(tuple(pieces), curve.is_closed)


def chains(curves: Iterable[Curve], wcs: Frame) -> tuple[Chain, ...]:
    return tuple(chain(c, wcs) for c in curves)


def signed_area(c: Chain, wcs: Frame) -> float:
    """Twice the area a closed chain encloses seen from the spindle, positive
    counterclockwise. An arc counts by its three points."""
    x, y = wcs.x_axis, wcs.y_axis
    plan = [(pt.dot(x), pt.dot(y)) for pt in c.points()]
    return sum(
        a[0] * b[1] - b[0] * a[1]
        for a, b in zip(plan, plan[1:] + plan[:1], strict=True)
    )


def oriented(c: Chain, ccw: bool | None, wcs: Frame) -> Chain:
    """``c`` turned counterclockwise seen from the spindle where ``ccw``,
    clockwise where not; as it is where ``ccw`` is None or the chain is open."""
    if ccw is None or not c.closed or (signed_area(c, wcs) > 0) == ccw:
        return c
    pieces: list[Piece] = [
        Polyline(q.points[::-1])
        if isinstance(q, Polyline)
        else Arc(q.end, q.mid, q.start)
        for q in reversed(c.pieces)
    ]
    return Chain(tuple(pieces), c.closed)


def circumcircle(a: Vec3, b: Vec3, c: Vec3) -> tuple[Vec3, float, Vec3] | None:
    """The circle through three points: ``(center, radius, normal)``, the normal
    turning a to b to c counterclockwise; None where they lie in a line."""
    ab, ac = b - a, c - a
    n = ab.cross(ac)
    nn = n.dot(n)
    if nn <= 1e-24 * ab.dot(ab) * ac.dot(ac):
        return None
    u, w = n.cross(ab), ac.cross(n)
    center = a + (u.scaled(ac.dot(ac)) + w.scaled(ab.dot(ab))).scaled(1 / (2 * nn))
    return center, a.distance_to(center), n.scaled(1 / math.sqrt(nn))


def off_chord(arc: Arc) -> float:
    """How far an arc's middle point lies from its chord (mm)."""
    ab, am = arc.end - arc.start, arc.mid - arc.start
    length2 = ab.dot(ab)
    t = min(max(am.dot(ab) / length2, 0.0), 1.0) if length2 > 0 else 0.0
    return arc.mid.distance_to(arc.start + ab.scaled(t))


def chain_radius(c: Chain) -> float | None:
    """The circumradius of a chain's first arc; None without one."""
    arc = next((q for q in c.pieces if isinstance(q, Arc)), None)
    circle = None if arc is None else circumcircle(*arc.points)
    return None if circle is None else circle[1]


# ------------------------------------------------------------------ refit


def fitted(points: Sequence[Vec3], tolerance: float) -> tuple[Piece, ...]:
    """A polyline's points as fewer lines and arcs within ``tolerance`` (mm).

    From each point on, the longer of the runs one line or one arc takes; an
    arc by three of its points, the line where they tie. An arc keeps within
    ``tolerance`` of the segments between its points as well as of the points,
    so a polygon's corners never pass for a circle's samples. Each piece starts
    and ends on a point of the polyline."""
    pieces: list[Piece] = []
    i, last = 0, len(points) - 1
    while i < last:
        # Two points always fit a line.
        line = farthest(points, i, 1, lambda run: on_line(run, tolerance)) or i + 1
        arc = farthest(points, i, 2, lambda run: on_arc(run, tolerance))
        if arc is not None and arc > line:
            run = points[i : arc + 1]
            pieces.append(Arc(run[0], run[len(run) // 2], run[-1]))
            i = arc
        else:
            pieces.append(Polyline((points[i], points[line])))
            i = line
    return tuple(pieces)


def farthest(
    points: Sequence[Vec3],
    i: int,
    least: int,
    fits: Callable[[Sequence[Vec3]], bool],
) -> int | None:
    """The farthest index past ``i``, at least ``least`` past it, whose run from
    ``i`` ``fits``; None where not even that one does. The run doubles while it
    fits, then the gap to the first run that did not is halved."""
    last = len(points) - 1
    good: int | None = None
    step = least
    while i + step <= last and fits(points[i : i + step + 1]):
        good, step = i + step, 2 * step
    if good is None:
        return None
    bad = min(i + step, last + 1)
    while bad - good > 1:
        mid = (good + bad) // 2
        if fits(points[i : mid + 1]):
            good = mid
        else:
            bad = mid
    return good


def on_line(run: Sequence[Vec3], tolerance: float) -> bool:
    """Whether ``run`` goes along the line from its first point to its last,
    onward, each point within ``tolerance`` of it. Two points always do."""
    if len(run) == 2:
        return True
    a, b = run[0], run[-1]
    length = a.distance_to(b)
    if length <= tolerance:
        return False
    u = (b - a).scaled(1 / length)
    along = 0.0
    for p in run[1:-1]:
        v = p - a
        t = v.dot(u)
        if t < along or t > length or (v - u.scaled(t)).length() > tolerance:
            return False
        along = t
    return True


def on_arc(run: Sequence[Vec3], tolerance: float) -> bool:
    """Whether ``run`` goes round the circle through its first, middle and last
    points, one way and less than a full turn, each point and the middle of
    each segment within ``tolerance`` of it."""
    circle = circumcircle(run[0], run[len(run) // 2], run[-1])
    if circle is None:
        return False
    center, r, normal = circle
    u = (run[0] - center).scaled(1 / r)
    turned = 0.0
    for p, q in itertools.pairwise(run):
        v = q - center
        if abs(v.dot(normal)) > tolerance or abs(q.distance_to(center) - r) > tolerance:
            return False
        half = p.distance_to(q) / 2
        if r - math.sqrt(max(r * r - half * half, 0.0)) > tolerance:
            return False
        angle = math.atan2(u.cross(v).dot(normal), u.dot(v)) % (2 * math.pi)
        if angle <= turned:
            return False
        turned = angle
    return True


def refit(c: Chain, tolerance: float) -> Chain:
    """``c`` with each polyline as the fewer lines and arcs it fits within
    ``tolerance`` (``fitted``), runs of lines joined again. A sketch entity
    costs more the more a design holds (0.84 ms in an empty one, 16.6 ms beside
    9000 others, Fusion 2706.1.17), so fewer go in. Not a degree-1 spline:
    Fusion machines that otherwise than the polyline it is."""
    pieces: list[Piece] = []
    for q in c.pieces:
        for f in fitted(q.points, tolerance) if isinstance(q, Polyline) else (q,):
            last = pieces[-1] if pieces else None
            if isinstance(f, Polyline) and isinstance(last, Polyline):
                pieces[-1] = Polyline((*last.points, *f.points[1:]))
            else:
                pieces.append(f)
    return Chain(tuple(pieces), c.closed)


def wcs_z(wcs: Frame, p: Vec3) -> float:
    """The WCS height of part point ``p``."""
    return (p - wcs.origin).dot(wcs.z_axis)


# ------------------------------------------------------------------ reframe


def same_axis(a: Vec3, b: Vec3) -> bool:
    """Whether unit directions ``a`` and ``b`` are one tool axis."""
    return a.dot(b) > 0 and a.cross(b).length() <= SAME_AXIS_RAD


def reframe(setup: SetupPasses, wcs: Frame) -> SetupPasses:
    """A setup as it reads in another WCS along the same tool axis (a user's
    own setup's): heights from the other origin, a face's passes turned to the
    other x. Everything else is in part coordinates already."""
    old = setup.wcs
    if not same_axis(old.z_axis, wcs.z_axis):
        raise InvalidInput(
            "wcs_axis_mismatch",
            f"The WCS z {wcs.z_axis} is not the setup's tool axis {old.z_axis}",
        )
    rise = wcs_z(wcs, old.origin)
    old_y = old.y_axis
    turn_deg = math.degrees(
        math.atan2(wcs.x_axis.dot(old_y), wcs.x_axis.dot(old.x_axis))
    )
    return replace(
        setup,
        wcs=wcs,
        passes=tuple(
            p
            if p.spec is None
            else replace(p, spec=reframe_pass(p.spec, rise, turn_deg))
            for p in setup.passes
        ),
    )


def reframe_pass(p: PassSpec, rise: float, turn_deg: float) -> PassSpec:
    """A pass with its WCS heights ``rise`` higher and its face passes turned
    ``turn_deg`` back."""

    def up(zs: tuple[float, ...] | None) -> tuple[float, ...] | None:
        return None if zs is None else tuple(z + rise for z in zs)

    face = p.face_passes
    if face is not None:
        angle = round(face.pass_angle_deg - turn_deg, 9) % 360
        face = replace(face, pass_angle_deg=angle)
    bottom, top = p.z_range
    return replace(
        p,
        tip_stop=p.tip_stop + rise,
        clearance=None if p.clearance is None else p.clearance + rise,
        z_range=(bottom + rise, top + rise),
        band=(p.band[0] + rise, p.band[1] + rise),
        levels=up(p.levels),
        references={k: replace(r, z=r.z + rise) for k, r in p.references.items()},
        face_passes=face,
    )


# ------------------------------------------------------------------ misc


def direction_name(direction: Vec3) -> str:
    for c, axis in zip(direction, "XYZ", strict=True):
        if abs(abs(c) - 1.0) < 1e-9:
            return ("+" if c > 0 else "-") + axis
    return "[" + ", ".join(f"{c:.3f}" for c in direction) + "]"


def failure_note(p: Pass) -> str:
    """What a pass that failed in tp-rs says of itself."""
    if p.is_refused_plan:
        return f"tp-rs could not plan {p.name}: {p.failed}"
    after = ", and the operations after this note are unchecked" if p.is_planned else ""
    return f"tp-rs did not calculate {p.name}{after}: {p.failed}"
