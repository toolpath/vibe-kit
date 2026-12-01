"""Bind Engine pocket features to the Fusion floor and wall faces that form them.

V1 binds closed, planar, constant-depth pockets with one outer boundary and no
islands. Everything is compared in part (component) space, in mm:

1. The Engine plan-view outline (one contour loop in the returned tool frame)
   is mapped through that tool frame into part space at the floor height
   ``z_min``.
2. Every planar face whose outward normal leans towards the machining direction
   is measured as a floor candidate: the normal angle to the direction, the
   depth deviation of its outer loop from ``z_min``, and the deviation of that
   loop (projected onto the floor plane) from the Engine outline.
3. The outline comparison follows the full contour. It allows any cyclic start
   and either traversal. Consecutive collinear lines and co-circular arcs are
   merged first, then lines are compared by their end points and arcs by
   centre, radius, end points and sweep. When the two loops do not pair up
   curve for curve, both are sampled (arc chord error at most ``chord_mm``) and
   the larger directed distance between them is the deviation.
4. The faces across the floor's outer edges must be walls: planes perpendicular
   to the direction or cylinders parallel to it (coaxial with the edge arc),
   each reaching up to ``z_max``.

A candidate that passes every check is a match. One match binds; a second
match yields ambiguity regardless of which is closer. These are engineering
match tolerances, kept separate from any feature machining tolerance.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from camkit.engine.records import (
    Contour,
    ContourArc,
    Datasheet,
    PocketFacts,
    Records,
    ToolFrame,
)
from camkit.errors import InvalidInput
from camkit.fusion.records import Edge, Face, FaceRef, FaceSet, Loop
from camkit.geometry import Vec3
from camkit.ids import FeatureId, FeatureTag
from camkit.workspace._binding_common import (
    ANGLE_TOL_DEG as ANGLE_TOL_DEG,
)
from camkit.workspace._binding_common import (
    POINT_TOL_MM as POINT_TOL_MM,
)
from camkit.workspace._binding_common import (
    line_angle_deg,
    line_distance,
    outward_normal,
)

RULES_VERSION = 1
"""Bump when a change could bind a different face set to the same inputs."""

CHORD_TOL_MM = 0.002
"""Largest chord error when sampling arcs for a contour comparison."""

CLOSED_POCKET_TYPES = ("pocket",)
OPEN_POCKET_TYPES = ("open_pocket", "filleted_open_pocket")
FILLETED_POCKET_TYPES = ("filleted_pocket",)

type Status = Literal["bound", "ambiguous", "missing", "unsupported", "missing_input"]
type Reason = Literal[
    "bound",
    "several_candidates",
    "no_candidates",
    "no_match",
    "missing_contours",
    "islands_unsupported",
    "open_pocket",
    "unsupported_curve",
    "nonplanar_floor",
    "floor_fillet_unsupported",
    "unsupported_feature_type",
    "invalid_contour",
]
type ContourMethod = Literal["analytic", "sampled"]

_TWO_PI = 2.0 * math.pi


@dataclass(frozen=True, slots=True)
class PocketTolerances:
    """Engineering match tolerances (not machining tolerances)."""

    point_mm: float = POINT_TOL_MM
    angle_deg: float = ANGLE_TOL_DEG
    chord_mm: float = CHORD_TOL_MM


@dataclass(frozen=True, slots=True)
class WallEvidence:
    """How the face across one outer floor edge measures as a pocket wall.

    ``orientation_deg`` is the departure from the required orientation
    (a plane's normal perpendicular to the direction, a cylinder's axis parallel
    to it). ``fit_mm`` is how far the wall sits from the floor edge (a cylinder's
    radius and axis offset against the edge arc, a plane's distance to the edge
    ends). ``top_deviation_mm`` is the wall's highest point minus ``z_max``.
    """

    face_index: int | None
    surface_type: str | None
    orientation_deg: float | None
    fit_mm: float | None
    top_deviation_mm: float | None
    problem: str | None

    @property
    def within_tolerance(self) -> bool:
        return self.problem is None


@dataclass(frozen=True, slots=True)
class FloorEvidence:
    """How one planar face measures as the floor of a pocket (mm, degrees).

    ``depth_deviation_mm`` is the signed largest departure of the face's outer
    loop and sample point from ``z_min`` along the direction.
    ``contour_deviation_mm`` is the plan-view deviation of the outer loop from
    the Engine outline, ``None`` when the loop could not be compared.
    ``problems`` names every failed check; it is empty for a match.
    """

    face_index: int
    normal_angle_deg: float
    depth_deviation_mm: float
    contour_deviation_mm: float | None
    contour_method: ContourMethod | None
    inner_loops: int
    walls: tuple[WallEvidence, ...]
    problems: tuple[str, ...]

    @property
    def within_tolerance(self) -> bool:
        return not self.problems

    @property
    def wall_face_indices(self) -> tuple[int, ...]:
        return tuple(
            sorted({w.face_index for w in self.walls if w.face_index is not None})
        )

    def line(self) -> str:
        dev = (
            "-"
            if self.contour_deviation_mm is None
            else f"{self.contour_deviation_mm:.4g}"
        )
        problems = ",".join(self.problems) or "ok"
        return (
            f"face {self.face_index}: contour {dev} mm, depth "
            f"{self.depth_deviation_mm:+.4g} mm, normal {self.normal_angle_deg:.4g} "
            f"deg ({problems})"
        )


@dataclass(frozen=True, slots=True)
class PocketBinding:
    """The outcome for one pocket feature.

    ``floor`` and ``walls`` are set only when ``status == "bound"``.
    ``evidence`` is the bound floor, the nearest candidate (``missing``) or the
    candidate that blocks the binding (``unsupported``). ``candidates`` holds
    every measured floor candidate, nearest first; for ``ambiguous`` the
    matching ones are :attr:`matches`.
    """

    feature_id: FeatureId
    tag: FeatureTag
    status: Status
    reason: Reason
    detail: str
    floor: FaceRef | None = None
    walls: tuple[FaceRef, ...] = ()
    evidence: FloorEvidence | None = None
    candidates: tuple[FloorEvidence, ...] = ()

    @property
    def matches(self) -> tuple[FloorEvidence, ...]:
        """Candidates that passed every check."""
        return tuple(c for c in self.candidates if c.within_tolerance)

    @property
    def max_contour_deviation_mm(self) -> float | None:
        return None if self.evidence is None else self.evidence.contour_deviation_mm

    @property
    def depth_deviation_mm(self) -> float | None:
        return None if self.evidence is None else self.evidence.depth_deviation_mm

    @property
    def normal_angle_deg(self) -> float | None:
        return None if self.evidence is None else self.evidence.normal_angle_deg

    def line(self) -> str:
        floor = "-" if self.floor is None else str(self.floor.face_index)
        walls = ",".join(str(w.face_index) for w in self.walls) or "-"
        return (
            f"{self.feature_id} {self.status} ({self.reason}) floor={floor} "
            f"walls={walls} candidates={len(self.candidates)}"
        )


class PocketBindings(Records[FeatureId, PocketBinding]):
    """Per-pocket outcomes by feature id."""

    def __init__(self, items: Iterable[PocketBinding]) -> None:
        super().__init__(items, key=lambda b: b.feature_id, label="pocket binding")

    def with_status(self, status: Status) -> tuple[PocketBinding, ...]:
        return tuple(b for b in self if b.status == status)

    @property
    def all_bound(self) -> bool:
        return all(b.status == "bound" for b in self)


# -- curves in part space ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Line:
    start: Vec3
    end: Vec3


@dataclass(frozen=True, slots=True)
class _Arc:
    """An arc about ``axis`` (unit), turning ``sweep_rad`` (signed) from ``start``."""

    center: Vec3
    axis: Vec3
    radius_mm: float
    start: Vec3
    sweep_rad: float

    @property
    def full(self) -> bool:
        return abs(abs(self.sweep_rad) - _TWO_PI) < 1e-9

    def point_at(self, angle_rad: float) -> Vec3:
        return self.center + _rotate(self.start - self.center, self.axis, angle_rad)

    @property
    def end(self) -> Vec3:
        return self.point_at(self.sweep_rad)


type _Curve = _Line | _Arc


def _rotate(v: Vec3, axis: Vec3, angle_rad: float) -> Vec3:
    """Rotate ``v`` about the unit ``axis`` (right hand)."""
    c, s = math.cos(angle_rad), math.sin(angle_rad)
    return v.scaled(c) + axis.cross(v).scaled(s) + axis.scaled(axis.dot(v) * (1 - c))


def _signed_angle(u: Vec3, w: Vec3, axis: Vec3) -> float:
    return math.atan2(axis.dot(u.cross(w)), u.dot(w))


def _reversed(c: _Curve) -> _Curve:
    if isinstance(c, _Line):
        return _Line(c.end, c.start)
    return _Arc(c.center, c.axis, c.radius_mm, c.end, -c.sweep_rad)


def _start(c: _Curve) -> Vec3:
    return c.start


def _end(c: _Curve) -> Vec3:
    return c.end


def snake(feature_type: str) -> str:
    """``FilletedPocket`` and ``filleted_pocket`` both read ``filleted_pocket``."""
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", feature_type).lower()


class _Plane:
    """The Engine floor plane: the tool frame, with heights along its axis."""

    def __init__(self, frame: ToolFrame, z_min_mm: float, z_max_mm: float) -> None:
        f = frame.as_frame()
        self.frame = frame
        self.origin = f.origin
        self.axis = f.z_axis
        self.x = f.x_axis
        self.y = f.y_axis
        self.z_min_mm = z_min_mm
        self.z_max_mm = z_max_mm

    def z(self, p: Vec3) -> float:
        return (p - self.origin).dot(self.axis)

    def flatten(self, p: Vec3) -> Vec3:
        """Project ``p`` along the axis onto the floor plane ``z = z_min``."""
        return p - self.axis.scaled(self.z(p) - self.z_min_mm)

    def uv(self, p: Vec3) -> tuple[float, float]:
        d = p - self.origin
        return d.dot(self.x), d.dot(self.y)


# -- the Engine outline -----------------------------------------------------------


def _engine_curves(
    contour: Contour, plane: _Plane, tol: PocketTolerances
) -> list[_Curve] | str:
    """The outline in part space at ``z_min``, or why it is unusable."""
    tf, z = plane.frame, plane.z_min_mm
    curves: list[_Curve] = []
    for c in contour:
        if isinstance(c, ContourArc):
            arc_values = (c.center.x, c.center.y, c.radius_mm, c.start_deg, c.sweep_deg)
            if not all(math.isfinite(v) for v in arc_values):
                return "an arc has a nonfinite value"
            if c.radius_mm <= 0 or c.sweep_deg == 0 or abs(c.sweep_deg) > 360 + 1e-9:
                return "an arc has a nonpositive radius or an invalid sweep"
            a0 = math.radians(c.start_deg)
            start = tf.to_part_point(
                c.center.x + c.radius_mm * math.cos(a0),
                c.center.y + c.radius_mm * math.sin(a0),
                z,
            )
            center = tf.to_part_point(c.center.x, c.center.y, z)
            sweep = math.radians(c.sweep_deg)
            if abs(abs(sweep) - _TWO_PI) < 1e-9:
                sweep = math.copysign(_TWO_PI, sweep)
            curves.append(_Arc(center, plane.axis, c.radius_mm, start, sweep))
        else:
            ends = (c.start.x, c.start.y, c.end.x, c.end.y)
            if not all(math.isfinite(v) for v in ends):
                return "a segment has a nonfinite value"
            s = tf.to_part_point(c.start.x, c.start.y, z)
            e = tf.to_part_point(c.end.x, c.end.y, z)
            if s.distance_to(e) > 1e-9:
                curves.append(_Line(s, e))
    if not curves:
        return "the outline is empty"
    gap = _chain_gap(curves)
    if gap > tol.point_mm:
        return f"the outline is not closed (gap {gap:.4g} mm)"
    return curves


def _chain_gap(curves: Sequence[_Curve]) -> float:
    """Largest distance between one curve's end and the next one's start."""
    n = len(curves)
    return max(
        _end(curves[i]).distance_to(_start(curves[(i + 1) % n])) for i in range(n)
    )


# -- a Fusion loop --------------------------------------------------------------------


def _fusion_arc(edge: Edge, plane: _Plane, tol: PocketTolerances) -> _Arc | str:
    """The edge's arc from its start vertex through its mid point to its end
    vertex, about the tool axis."""
    center, radius, normal = edge.center, edge.radius_mm, edge.normal
    start, mid, end = edge.start, edge.mid, edge.end
    if center is None or radius is None or normal is None or radius <= 0:
        return "arc_without_geometry"
    if start is None or mid is None or end is None:
        return "arc_without_geometry"
    if line_angle_deg(normal, plane.axis) > tol.angle_deg:
        return "arc_not_level"
    axis = plane.axis
    u = start - center

    def turn(p: Vec3) -> float:
        w = p - center
        return _signed_angle(u, w - axis.scaled(w.dot(axis)), axis) % _TWO_PI

    to_end, to_mid = turn(end), turn(mid)
    if to_end < 1e-12:
        return "arc_inconsistent"
    sweep = to_end if to_mid < to_end else to_end - _TWO_PI
    found = _Arc(center, axis, radius, start, sweep)
    if (
        found.end.distance_to(end) > tol.point_mm
        or found.point_at(sweep / 2).distance_to(mid) > tol.point_mm
        or abs(radius * abs(sweep) - edge.length_mm) > tol.point_mm
    ):
        return "arc_inconsistent"
    return found


def _fusion_curves(
    loop: Loop, plane: _Plane, tol: PocketTolerances
) -> list[_Curve] | str:
    """The loop as oriented curves projected onto the floor plane, or a problem."""
    curves: list[_Curve] = []
    for edge in loop.edges:
        curve: _Curve
        if edge.curve_type == "line":
            if edge.start is None or edge.end is None:
                return "line_without_geometry"
            curve = _Line(edge.start, edge.end)
        elif edge.curve_type == "arc":
            arc = _fusion_arc(edge, plane, tol)
            if isinstance(arc, str):
                return arc
            curve = arc
        elif edge.curve_type == "circle":
            if edge.center is None or edge.radius_mm is None or edge.normal is None:
                return "arc_without_geometry"
            if line_angle_deg(edge.normal, plane.axis) > tol.angle_deg:
                return "arc_not_level"
            ref = plane.x if abs(plane.x.dot(plane.axis)) < 0.5 else plane.y
            start = edge.center + ref.scaled(edge.radius_mm)
            curve = _Arc(edge.center, plane.axis, edge.radius_mm, start, _TWO_PI)
        else:
            return "unsupported_curve"
        curves.append(_reversed(curve) if edge.opposed_to_edge else curve)
    if not curves:
        return "empty_loop"
    flat = [_flatten(c, plane) for c in curves]
    if _chain_gap(flat) > tol.point_mm:
        return "loop_not_chained"
    return flat


def _flatten(c: _Curve, plane: _Plane) -> _Curve:
    if isinstance(c, _Line):
        return _Line(plane.flatten(c.start), plane.flatten(c.end))
    return _Arc(
        plane.flatten(c.center),
        c.axis,
        c.radius_mm,
        plane.flatten(c.start),
        c.sweep_rad,
    )


# -- outline comparison -------------------------------------------------------------


def _merge_pair(a: _Curve, b: _Curve, tol: PocketTolerances) -> _Curve | None:
    if isinstance(a, _Line) and isinstance(b, _Line):
        da, db = a.end - a.start, b.end - b.start
        if da.length() < 1e-12 or db.length() < 1e-12:
            return _Line(a.start, b.end)
        if da.angle_deg_to(db) > tol.angle_deg:
            return None
        if line_distance(a.end, a.start, b.end - a.start) > tol.point_mm / 10:
            return None
        return _Line(a.start, b.end)
    if isinstance(a, _Arc) and isinstance(b, _Arc):
        same_circle = (
            a.center.distance_to(b.center) <= tol.point_mm / 10
            and abs(a.radius_mm - b.radius_mm) <= tol.point_mm / 10
            and (a.sweep_rad > 0) == (b.sweep_rad > 0)
        )
        total = a.sweep_rad + b.sweep_rad
        if not same_circle or abs(total) > _TWO_PI + 1e-6:
            return None
        if abs(abs(total) - _TWO_PI) < 1e-6:
            total = math.copysign(_TWO_PI, total)
        return _Arc(a.center, a.axis, a.radius_mm, a.start, total)
    return None


def _canonical(curves: Sequence[_Curve], tol: PocketTolerances) -> list[_Curve]:
    """Merge consecutive collinear lines and co-circular arcs, cyclically."""
    out = list(curves)
    merged = True
    while merged and len(out) > 1:
        merged = False
        for i in range(len(out)):
            j = (i + 1) % len(out)
            m = _merge_pair(out[i], out[j], tol)
            if m is None:
                continue
            if j == 0:
                out = [m, *out[1:i]]
            else:
                out[i] = m
                del out[j]
            merged = True
            break
    return out


def _pair_deviation(a: _Curve, b: _Curve) -> float | None:
    """An upper bound on how far two like curves are apart, else None."""
    if isinstance(a, _Line) and isinstance(b, _Line):
        return max(a.start.distance_to(b.start), a.end.distance_to(b.end))
    if isinstance(a, _Arc) and isinstance(b, _Arc):
        radial = a.center.distance_to(b.center) + abs(a.radius_mm - b.radius_mm)
        if a.full and b.full:
            return radial
        if a.full or b.full:
            return None
        return max(
            radial,
            a.start.distance_to(b.start),
            a.end.distance_to(b.end),
            min(a.radius_mm, b.radius_mm) * abs(a.sweep_rad - b.sweep_rad),
        )
    return None


def _analytic(a: Sequence[_Curve], b: Sequence[_Curve]) -> float | None:
    """Best curve-for-curve deviation over cyclic starts and both directions."""
    n = len(a)
    if n != len(b):
        return None
    best: float | None = None
    backwards = [_reversed(c) for c in reversed(b)]
    for loop in (list(b), backwards):
        for k in range(n):
            worst = 0.0
            for i in range(n):
                d = _pair_deviation(a[i], loop[(i + k) % n])
                if d is None:
                    break
                worst = max(worst, d)
            else:
                best = worst if best is None else min(best, worst)
    return best


type _P2 = tuple[float, float]


def _polyline(curves: Sequence[_Curve], plane: _Plane, chord_mm: float) -> list[_P2]:
    """A closed polyline through the curves in plane coordinates.

    Arc chords depart from the arc by at most ``chord_mm``.
    """
    points: list[_P2] = []
    for c in curves:
        if isinstance(c, _Line):
            points.append(plane.uv(c.start))
            continue
        r = c.radius_mm
        step = 2 * math.acos(1 - chord_mm / r) if chord_mm < r else math.pi / 2
        n = max(math.ceil(abs(c.sweep_rad) / step), 8 if c.full else 1)
        points += [plane.uv(c.point_at(c.sweep_rad * k / n)) for k in range(n)]
    return points


def _segment_distance(p: _P2, a: _P2, b: _P2) -> float:
    ax, ay = b[0] - a[0], b[1] - a[1]
    px, py = p[0] - a[0], p[1] - a[1]
    den = ax * ax + ay * ay
    t = 0.0 if den == 0 else max(0.0, min(1.0, (px * ax + py * ay) / den))
    return math.hypot(px - t * ax, py - t * ay)


def _directed_mm(a: Sequence[_P2], b: Sequence[_P2], accuracy_mm: float) -> float:
    """An upper bound, within ``accuracy_mm``, on the farthest point of closed
    polyline ``a`` from closed polyline ``b``.

    The distance to one segment of ``b`` is convex along a segment of ``a``, so
    the larger end value bounds it in between; split where that bound is loose.
    """
    segs = [(b[i], b[(i + 1) % len(b)]) for i in range(len(b))]

    def dists(p: _P2) -> list[float]:
        return [_segment_distance(p, s, e) for s, e in segs]

    lower = upper = 0.0
    for i in range(len(a)):
        p, q = a[i], a[(i + 1) % len(a)]
        stack = [(p, q, dists(p), dists(q))]
        while stack:
            p, q, dp, dq = stack.pop()
            lower = max(lower, min(dp), min(dq))
            bound = min(max(x, y) for x, y in zip(dp, dq, strict=True))
            if bound - lower <= max(accuracy_mm, 0.01 * lower) or (
                math.dist(p, q) <= accuracy_mm
            ):
                upper = max(upper, bound)
                continue
            m = ((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)
            dm = dists(m)
            stack += [(p, m, dp, dm), (m, q, dm, dq)]
    return max(lower, upper)


def _sampled(
    a: Sequence[_Curve], b: Sequence[_Curve], plane: _Plane, tol: PocketTolerances
) -> float:
    pa = _polyline(a, plane, tol.chord_mm)
    pb = _polyline(b, plane, tol.chord_mm)
    return max(_directed_mm(pa, pb, tol.chord_mm), _directed_mm(pb, pa, tol.chord_mm))


def _compare(
    engine: Sequence[_Curve],
    fusion: Sequence[_Curve],
    plane: _Plane,
    tol: PocketTolerances,
    *,
    force_sampling: bool,
) -> tuple[float, ContourMethod]:
    if not force_sampling:
        dev = _analytic(_canonical(engine, tol), _canonical(fusion, tol))
        if dev is not None:
            return dev, "analytic"
    return _sampled(engine, fusion, plane, tol), "sampled"


# -- walls ----------------------------------------------------------------------------


def _wall_top_z(face: Face, plane: _Plane) -> float:
    points = [face.point]
    for loop in face.loops:
        for e in loop.edges:
            points += [p for p in (e.start, e.end, e.center) if p is not None]
    return max(plane.z(p) for p in points)


def _wall(
    edge: Edge, faces: FaceSet, plane: _Plane, tol: PocketTolerances
) -> WallEvidence:
    index = edge.adjacent_face_index
    try:
        face = None if index is None else faces[index]
    except KeyError:
        face = None
    if face is None:
        return WallEvidence(index, None, None, None, None, "wall_missing")
    top = _wall_top_z(face, plane) - plane.z_max_mm
    orientation: float | None = None
    fit: float | None = None
    problem: str | None = None
    arc_edge = edge.curve_type in ("arc", "circle")
    if face.surface_type == "plane" and not arc_edge:
        n = outward_normal(face)
        if n is None:
            problem = "wall_type"
        else:
            orientation = abs(90.0 - n.angle_deg_to(plane.axis))
            on = face.origin if face.origin is not None else face.point
            ends = [p for p in (edge.start, edge.end) if p is not None]
            fit = max((abs((p - on).dot(n)) for p in ends), default=0.0)
    elif face.surface_type == "cylinder" and arc_edge:
        if (
            face.axis is None
            or face.origin is None
            or face.radius_mm is None
            or edge.center is None
            or edge.radius_mm is None
        ):
            problem = "wall_type"
        else:
            orientation = line_angle_deg(face.axis, plane.axis)
            fit = max(
                abs(face.radius_mm - edge.radius_mm),
                line_distance(edge.center, face.origin, face.axis),
            )
    else:
        problem = "wall_type"
    if problem is None:
        if orientation is not None and orientation > tol.angle_deg:
            problem = "wall_orientation"
        elif fit is not None and fit > tol.point_mm:
            problem = "wall_fit"
        elif abs(top) > tol.point_mm:
            problem = "wall_height"
    return WallEvidence(index, face.surface_type, orientation, fit, top, problem)


# -- floor candidates -----------------------------------------------------------------


def _loop_points(loop: Loop) -> list[Vec3]:
    points: list[Vec3] = []
    for e in loop.edges:
        points += [p for p in (e.start, e.end) if p is not None]
        if e.start is None and e.center is not None:
            points.append(e.center)
    return points


def _measure_floor(
    face: Face,
    faces: FaceSet,
    plane: _Plane,
    outline: Sequence[_Curve],
    tol: PocketTolerances,
    *,
    force_sampling: bool,
) -> FloorEvidence | None:
    normal = outward_normal(face)
    if normal is None or normal.dot(plane.axis) <= 0:
        return None
    problems: list[str] = []
    angle = normal.angle_deg_to(plane.axis)
    if angle > tol.angle_deg:
        problems.append("normal")
    outer = face.outer_loop
    inner = sum(1 for loop in face.loops if not loop.is_outer)
    points = [face.point, *(_loop_points(outer) if outer is not None else [])]
    depth = max((plane.z(p) - plane.z_min_mm for p in points), key=abs)
    if abs(depth) > tol.point_mm:
        problems.append("depth")
    contour: float | None = None
    method: ContourMethod | None = None
    walls: tuple[WallEvidence, ...] = ()
    if outer is None:
        problems.append("no_outer_loop")
    else:
        curves = _fusion_curves(outer, plane, tol)
        if isinstance(curves, str):
            problems.append(
                curves if curves == "unsupported_curve" else "contour_unresolved"
            )
        else:
            contour, method = _compare(
                outline, curves, plane, tol, force_sampling=force_sampling
            )
            if contour > tol.point_mm:
                problems.append("contour")
        walls = tuple(_wall(e, faces, plane, tol) for e in outer.edges)
        problems += sorted({w.problem for w in walls if w.problem is not None})
    if inner:
        problems.append("inner_loops")
    return FloorEvidence(
        face_index=face.index,
        normal_angle_deg=angle,
        depth_deviation_mm=depth,
        contour_deviation_mm=contour,
        contour_method=method,
        inner_loops=inner,
        walls=walls,
        problems=tuple(problems),
    )


def _nearest_key(c: FloorEvidence) -> tuple[float, float, float]:
    contour = math.inf if c.contour_deviation_mm is None else c.contour_deviation_mm
    return (contour, abs(c.depth_deviation_mm), c.normal_angle_deg)


def _inside(p: _P2, polygon: Sequence[_P2]) -> bool:
    """Even-odd point-in-polygon test."""
    x, y = p
    inside = False
    for i in range(len(polygon)):
        (x1, y1), (x2, y2) = polygon[i], polygon[i - 1]
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def _nonplanar_floor(
    faces: FaceSet, plane: _Plane, outline: Sequence[_Curve], tol: PocketTolerances
) -> Face | None:
    """A non-planar face facing the tool at ``z_min`` inside the outline."""
    polygon = _polyline(outline, plane, tol.chord_mm)
    for face in faces:
        if face.surface_type == "plane" or face.normal_at_point is None:
            continue
        if face.normal_at_point.angle_deg_to(plane.axis) > tol.angle_deg:
            continue
        if abs(plane.z(face.point) - plane.z_min_mm) > tol.point_mm:
            continue
        if _inside(plane.uv(face.point), polygon):
            return face
    return None


def _plausible_unsupported(
    c: FloorEvidence,
    faces: FaceSet,
    plane: _Plane,
    outline: Sequence[_Curve],
    tol: PocketTolerances,
) -> bool:
    """A level floor at depth whose loop has curves this binder cannot compare,
    with every vertex on the Engine outline."""
    if "unsupported_curve" not in c.problems or {"normal", "depth"} & set(c.problems):
        return False
    outer = faces[c.face_index].outer_loop
    if outer is None:
        return False
    polygon = _polyline(outline, plane, tol.chord_mm)
    ring = [(polygon[i], polygon[(i + 1) % len(polygon)]) for i in range(len(polygon))]
    return all(
        min(_segment_distance(plane.uv(p), s, e) for s, e in ring)
        <= tol.point_mm + tol.chord_mm
        for p in _loop_points(outer)
    )


# -- binding --------------------------------------------------------------------------


def bind_pocket(
    sheet: Datasheet,
    faces: FaceSet,
    *,
    machining_direction: Vec3 | None = None,
    tolerances: PocketTolerances = PocketTolerances(),
    force_sampling: bool = False,
) -> PocketBinding:
    """Bind one pocket datasheet to the floor and walls of ``faces``.

    ``sheet`` must come from a datasheet request with contours (it carries the
    outline and tool frame). ``faces`` is the captured body in part space.
    Pass the report feature's ``machining_direction`` to cross-check the tool
    frame axis. ``force_sampling`` skips the analytic contour comparison.
    Raises ``InvalidInput`` when the tool frame is not orthonormal or disagrees
    with ``machining_direction``.
    """
    tol = tolerances

    def outcome(
        status: Status,
        reason: Reason,
        detail: str,
        evidence: FloorEvidence | None = None,
        candidates: Sequence[FloorEvidence] = (),
    ) -> PocketBinding:
        return PocketBinding(
            sheet.feature_id,
            sheet.tag,
            status,
            reason,
            detail,
            evidence=evidence,
            candidates=tuple(candidates),
        )

    kind = snake(sheet.feature_type)
    facts = sheet.facts
    if kind in OPEN_POCKET_TYPES or sheet.wall_contours:
        return outcome(
            "unsupported", "open_pocket", f"{sheet.feature_type} has open sides"
        )
    if kind in FILLETED_POCKET_TYPES or (
        isinstance(facts, PocketFacts) and facts.fillet_radius_mm > tol.point_mm
    ):
        return outcome(
            "unsupported",
            "floor_fillet_unsupported",
            "a floor fillet separates the floor from its walls",
        )
    if kind not in CLOSED_POCKET_TYPES or not isinstance(facts, PocketFacts):
        return outcome(
            "unsupported",
            "unsupported_feature_type",
            f"{sheet.feature_type} is not a closed pocket",
        )
    if not sheet.has_floor:
        return outcome(
            "unsupported", "unsupported_feature_type", "the pocket has no floor"
        )
    if not sheet.contours or sheet.tool_frame is None:
        return outcome(
            "missing_input",
            "missing_contours",
            "request the datasheet with contours (contours=True) to get the "
            "outline and tool frame",
        )
    if len(sheet.contours) > 1:
        return outcome(
            "unsupported",
            "islands_unsupported",
            f"the outline has {len(sheet.contours)} loops",
        )
    plane = _Plane(sheet.tool_frame, sheet.z_min_mm, sheet.z_max_mm)
    if (
        machining_direction is not None
        and machining_direction.angle_deg_to(plane.axis) > tol.angle_deg
    ):
        raise InvalidInput(
            "frame_mismatch",
            f"Tool frame axis of {sheet.feature_id} differs from its machining "
            "direction",
        )
    outline = _engine_curves(sheet.contours[0], plane, tol)
    if isinstance(outline, str):
        return outcome("unsupported", "invalid_contour", outline)

    measured = [
        m
        for f in faces.of_type("plane")
        if (
            m := _measure_floor(
                f, faces, plane, outline, tol, force_sampling=force_sampling
            )
        )
        is not None
    ]
    measured.sort(key=_nearest_key)
    matches = [m for m in measured if m.within_tolerance]
    if len(matches) == 1:
        found = matches[0]
        return PocketBinding(
            sheet.feature_id,
            sheet.tag,
            "bound",
            "bound",
            f"floor face {found.face_index}",
            floor=_ref(faces, found.face_index),
            walls=tuple(_ref(faces, i) for i in found.wall_face_indices),
            evidence=found,
            candidates=tuple(measured),
        )
    if matches:
        return outcome(
            "ambiguous",
            "several_candidates",
            f"{len(matches)} floors match within tolerance",
            candidates=measured,
        )
    islands = [m for m in measured if m.problems == ("inner_loops",)]
    if islands:
        return outcome(
            "unsupported",
            "islands_unsupported",
            f"floor face {islands[0].face_index} has {islands[0].inner_loops} "
            "inner loop(s)",
            islands[0],
            measured,
        )
    unverifiable = [
        m for m in measured if _plausible_unsupported(m, faces, plane, outline, tol)
    ]
    if unverifiable:
        return outcome(
            "unsupported",
            "unsupported_curve",
            f"floor face {unverifiable[0].face_index} is bounded by curves other "
            "than lines and arcs",
            unverifiable[0],
            measured,
        )
    curved = _nonplanar_floor(faces, plane, outline, tol)
    if curved is not None:
        return outcome(
            "unsupported",
            "nonplanar_floor",
            f"{curved.surface_type} face {curved.index} lies at the floor",
            candidates=measured,
        )
    if not measured:
        return outcome(
            "missing", "no_candidates", "no planar face faces the machining direction"
        )
    nearest = measured[0]
    return outcome(
        "missing",
        "no_match",
        f"nearest {nearest.line()}",
        nearest,
        measured,
    )


def _ref(faces: FaceSet, index: int) -> FaceRef:
    return FaceRef(faces.occurrence_path, faces.body_name, faces.body_revision, index)


def bind_pockets(
    sheets: Iterable[Datasheet],
    faces: FaceSet,
    *,
    tolerances: PocketTolerances = PocketTolerances(),
) -> PocketBindings:
    """Bind each pocket datasheet and return one outcome per feature."""
    return PocketBindings(bind_pocket(s, faces, tolerances=tolerances) for s in sheets)
