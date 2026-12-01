"""A local nearest-face probe on the faces' analytic surfaces.

The fallback when the add-in has no ``kit_probe``. Distances are to the
untrimmed plane, cylinder, cone, sphere or torus; a face counts only where the
point projects inside its loops (planes), its axial and angular span
(cylinders) or its loop bounding box (other kinds). Freeform faces are never
hit. Matches from it are capped at ``medium`` confidence.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from camkit.fusion.probe import DEFAULT_REACH_MM, ProbeHit
from camkit.fusion.records import Edge, Face, FaceSet
from camkit.geometry import Vec3

EDGE_TOLERANCE_MM = 0.05
"""A point this close outside a face's boundary still projects onto it."""
CIRCLE_POINTS = 96
ARC_POINTS = 24
FULL_TURN_GAP_DEG = 60.0
"""Loop points with no angular gap wider than this cover the whole turn."""

type Distance = Callable[[Vec3], float | None]


def _basis(n: Vec3) -> tuple[Vec3, Vec3]:
    helper = Vec3(1.0, 0.0, 0.0) if abs(n.x) < 0.9 else Vec3(0.0, 1.0, 0.0)
    u = n.cross(helper).normalized()
    return u, n.cross(u)


def _circle(e: Edge) -> list[Vec3]:
    if e.center is None or e.normal is None or e.radius_mm is None:
        return []
    u, v = _basis(e.normal.normalized())
    return [
        e.center
        + u.scaled(e.radius_mm * math.cos(2 * math.pi * k / CIRCLE_POINTS))
        + v.scaled(e.radius_mm * math.sin(2 * math.pi * k / CIRCLE_POINTS))
        for k in range(CIRCLE_POINTS)
    ]


def _arc_inner(e: Edge, a: Vec3, b: Vec3) -> list[Vec3]:
    """Points strictly inside an arc from ``a`` to ``b`` through ``e.mid``."""
    if e.center is None or e.normal is None or e.radius_mm is None or e.mid is None:
        return [] if e.mid is None else [e.mid]
    u, v = _basis(e.normal.normalized())
    c, r = e.center, e.radius_mm

    def ang(p: Vec3) -> float:
        return math.atan2((p - c).dot(v), (p - c).dot(u))

    t0, tm, t1 = ang(a), ang(e.mid), ang(b)
    sweep = (t1 - t0) % (2 * math.pi)
    if (tm - t0) % (2 * math.pi) > sweep:  # the mid is on the other side
        sweep -= 2 * math.pi
    n = ARC_POINTS
    return [
        c
        + u.scaled(r * math.cos(t0 + sweep * k / n))
        + v.scaled(r * math.sin(t0 + sweep * k / n))
        for k in range(1, n)
    ]


def _loop_points(face: Face) -> list[list[Vec3]]:
    loops: list[list[Vec3]] = []
    for loop in face.loops:
        pts: list[Vec3] = []
        for e in loop.edges:
            if e.curve_type == "circle":
                pts += _circle(e)
                continue
            ends = (e.end, e.start) if e.opposed_to_edge else (e.start, e.end)
            if ends[0] is not None:
                pts.append(ends[0])
            if e.curve_type == "arc" and ends[0] is not None and ends[1] is not None:
                pts += _arc_inner(e, ends[0], ends[1])
            elif e.mid is not None:
                pts.append(e.mid)
        if pts:
            loops.append(pts)
    return loops


def _segment_distance(
    px: float, py: float, a: tuple[float, float], b: tuple[float, float]
) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length2 = dx * dx + dy * dy
    t = (
        0.0
        if length2 == 0
        else max(0.0, min(1.0, ((px - a[0]) * dx + (py - a[1]) * dy) / length2))
    )
    return math.hypot(px - a[0] - t * dx, py - a[1] - t * dy)


def _plane(face: Face) -> Distance | None:
    if face.normal is None or face.origin is None:
        return None
    n, o = face.normal.normalized(), face.origin
    u, v = _basis(n)
    polys = [
        [((p - o).dot(u), (p - o).dot(v)) for p in loop] for loop in _loop_points(face)
    ]
    if not polys:
        return None

    def dist(p: Vec3) -> float | None:
        h = (p - o).dot(n)
        x, y = (p - o).dot(u), (p - o).dot(v)
        inside = False
        edge = math.inf
        for poly in polys:
            for a, b in zip(poly, poly[1:] + poly[:1], strict=True):
                if (a[1] > y) != (b[1] > y) and x < a[0] + (y - a[1]) * (
                    b[0] - a[0]
                ) / (b[1] - a[1]):
                    inside = not inside
                edge = min(edge, _segment_distance(x, y, a, b))
        if inside:
            return abs(h)
        return math.hypot(h, edge) if edge <= EDGE_TOLERANCE_MM else None

    return dist


def _angle(v: Vec3, u: Vec3, w: Vec3) -> float:
    return math.degrees(math.atan2(v.dot(w), v.dot(u))) % 360.0


def _cylinder(face: Face) -> Distance | None:
    if face.axis is None or face.origin is None or face.radius_mm is None:
        return None
    a, o, r = face.axis.normalized(), face.origin, face.radius_mm
    u, w = _basis(a)
    pts = [p for loop in _loop_points(face) for p in loop]
    if not pts:
        return None
    ts = [(p - o).dot(a) for p in pts]
    t0, t1 = min(ts) - EDGE_TOLERANCE_MM, max(ts) + EDGE_TOLERANCE_MM
    angles = sorted({round(_angle(p - o, u, w), 9) for p in pts})
    gaps = [
        ((angles[(i + 1) % len(angles)] - angles[i]) % 360.0, angles[i])
        for i in range(len(angles))
    ]
    widest, start = max(gaps) if len(angles) > 1 else (0.0, 0.0)
    slack = math.degrees(EDGE_TOLERANCE_MM / r) if r > 0 else 0.0
    full = widest <= FULL_TURN_GAP_DEG

    def dist(p: Vec3) -> float | None:
        v = p - o
        t = v.dot(a)
        if not t0 <= t <= t1:
            return None
        radial = v - a.scaled(t)
        if not full and radial.length() > 1e-9:
            into = (_angle(radial, u, w) - start) % 360.0
            if slack < into < widest - slack:
                return None
        return abs(radial.length() - r)

    return dist


def _boxed(face: Face, surface: Callable[[Vec3], float]) -> Distance | None:
    pts = [p for loop in _loop_points(face) for p in loop]
    if not pts:
        return None
    lo = [
        min(c) - EDGE_TOLERANCE_MM
        for c in zip(*(p.as_tuple() for p in pts), strict=True)
    ]
    hi = [
        max(c) + EDGE_TOLERANCE_MM
        for c in zip(*(p.as_tuple() for p in pts), strict=True)
    ]

    def dist(p: Vec3) -> float | None:
        if any(not lo[i] <= c <= hi[i] for i, c in enumerate(p.as_tuple())):
            return None
        return surface(p)

    return dist


def _surface(face: Face) -> Distance | None:
    o, a = face.origin, face.axis
    kind = face.surface_type
    if kind == "plane":
        return _plane(face)
    if kind == "cylinder":
        return _cylinder(face)
    if o is None:
        return None
    if kind == "sphere" and face.radius_mm is not None:
        r = face.radius_mm
        return _boxed(face, lambda p: abs(p.distance_to(o) - r))
    if (
        kind == "cone"
        and a is not None
        and face.radius_mm is not None
        and face.half_angle_deg is not None
    ):
        axis, r0 = a.normalized(), face.radius_mm
        half = math.radians(face.half_angle_deg)

        def cone(p: Vec3) -> float:
            v = p - o
            t = v.dot(axis)
            rho = (v - axis.scaled(t)).length()
            return abs(rho - (r0 + t * math.tan(half))) * math.cos(half)

        return _boxed(face, cone)
    if (
        kind == "torus"
        and a is not None
        and face.major_radius_mm is not None
        and face.minor_radius_mm is not None
    ):
        axis, big, small = a.normalized(), face.major_radius_mm, face.minor_radius_mm

        def torus(p: Vec3) -> float:
            v = p - o
            t = v.dot(axis)
            q = (v - axis.scaled(t)).length() - big
            return abs(math.hypot(q, t) - small)

        return _boxed(face, torus)
    return None


@dataclass(frozen=True, slots=True)
class AnalyticFaces:
    """Distance functions for the analytic faces of one face set."""

    faces: FaceSet
    distances: tuple[tuple[int, Distance], ...]

    @classmethod
    def of(cls, faces: FaceSet) -> AnalyticFaces:
        out: list[tuple[int, Distance]] = []
        for f in faces:
            d = _surface(f)
            if d is not None:
                out.append((f.index, d))
        return cls(faces, tuple(out))

    def probe(
        self, points: Sequence[Vec3], *, reach_mm: float = DEFAULT_REACH_MM
    ) -> tuple[ProbeHit, ...]:
        hits: list[ProbeHit] = []
        for p in points:
            found = sorted(
                (d, i)
                for i, fn in self.distances
                if (d := fn(p)) is not None and d <= reach_mm
            )
            if not found:
                hits.append(ProbeHit(None, None))
                continue
            second = found[1] if len(found) > 1 else None
            hits.append(
                ProbeHit(
                    found[0][1],
                    found[0][0],
                    None if second is None else second[1],
                    None if second is None else second[0],
                )
            )
        return tuple(hits)


def analytic_probe(
    faces: FaceSet, points: Sequence[Vec3], *, reach_mm: float = DEFAULT_REACH_MM
) -> tuple[ProbeHit, ...]:
    """The nearest analytic face to each point (part space, mm)."""
    return AnalyticFaces.of(faces).probe(points, reach_mm=reach_mm)


__all__ = ["AnalyticFaces", "analytic_probe"]
