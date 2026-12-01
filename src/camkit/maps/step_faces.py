"""The faces of a STEP sheet or solid, read for matching (not for modelling).

Reads AP203/AP214 ``ADVANCED_FACE``s in shell order with their surface
(plane, cylinder, cone, sphere, torus; anything else is ``other``) and the
points of their edge loops (vertices and circle samples). Lengths come out in
mm. The CAM export writes the faces each action machines as such a sheet
(``surfaces/<i>.step``); matching them to Fusion faces is the support-geometry
evidence for an action.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass

from camkit.errors import CamKitError
from camkit.fusion.records import Face, FaceSet
from camkit.geometry import Vec3

from .analytic import AnalyticFaces

type Value = int | float | str | Ref | list[Value] | None
"""A parsed STEP parameter (an enumeration like ``.T.`` reads as ``"T"``)."""

_ENTITY = re.compile(r"#(\d+)\s*=\s*(.*?);\s*(?=#\d+\s*=|ENDSEC)", re.S)
_CIRCLE_POINTS = 16
MATCH_TOLERANCE_MM = 0.01
MATCH_ANGLE_DEG = 0.1


class StepReadError(CamKitError):
    """The STEP text could not be read."""


@dataclass(frozen=True, slots=True)
class Ref:
    id: int


def _parse_args(text: str) -> list[Value]:
    pos = 0

    def value() -> Value:
        nonlocal pos
        while text[pos] in " \r\n\t":
            pos += 1
        c = text[pos]
        if c == "(":
            pos += 1
            out: list[Value] = []
            while True:
                while text[pos] in " \r\n\t,":
                    pos += 1
                if text[pos] == ")":
                    pos += 1
                    return out
                out.append(value())
        if c == "'":
            end = pos + 1
            while True:
                end = text.index("'", end)
                if end + 1 < len(text) and text[end + 1] == "'":
                    end += 2
                    continue
                break
            s = text[pos + 1 : end]
            pos = end + 1
            return s
        if c == "#":
            m = re.compile(r"#(\d+)").match(text, pos)
            assert m is not None
            pos = m.end()
            return Ref(int(m.group(1)))
        if c in "$*":
            pos += 1
            return None
        if c == ".":
            end = text.index(".", pos + 1)
            name = text[pos + 1 : end]
            pos = end + 1
            return name
        m = re.compile(r"[-+0-9.Ee]+").match(text, pos)
        if m is not None and m.group(0):
            pos = m.end()
            raw = m.group(0)
            return float(raw) if any(ch in raw for ch in ".Ee") else int(raw)
        m = re.compile(r"[A-Z_0-9]+").match(text, pos)
        if m is not None:  # a typed value, e.g. LENGTH_MEASURE(1.E-5)
            pos = m.end()
            return value()
        raise StepReadError("step_unreadable", f"Unexpected {c!r} in STEP data")

    args = value()
    return args if isinstance(args, list) else [args]


@dataclass(frozen=True, slots=True)
class StepFace:
    """One face of a STEP shell, mm (``index`` is its position in the shell)."""

    index: int
    surface_type: str
    origin: Vec3 | None
    axis: Vec3 | None
    """Plane normal, or cylinder, cone or torus axis."""
    radius_mm: float | None
    minor_radius_mm: float | None
    half_angle_deg: float | None
    points: tuple[Vec3, ...]
    """Loop vertices and circle samples."""

    @property
    def bounds(self) -> tuple[Vec3, Vec3] | None:
        if not self.points:
            return None
        cols = list(zip(*(p.as_tuple() for p in self.points), strict=True))
        return Vec3(*(min(c) for c in cols)), Vec3(*(max(c) for c in cols))


class _Step:
    def __init__(self, text: str) -> None:
        start = text.find("DATA;")
        if start < 0:
            raise StepReadError("step_unreadable", "No DATA section")
        self.raw: dict[int, str] = {
            int(m.group(1)): m.group(2) for m in _ENTITY.finditer(text, start)
        }
        # A conversion-based unit names its SI base unit as well (an inch's
        # millimetre, a degree's radian), so the conversion is looked for first.
        squeezed = re.sub(r"\s+", "", text.upper())
        if "CONVERSION_BASED_UNIT('INCH'" in squeezed:
            self.scale = 25.4
        elif "SI_UNIT(.MILLI.,.METRE.)" in squeezed:
            self.scale = 1.0
        elif "SI_UNIT($,.METRE.)" in squeezed:
            self.scale = 1000.0
        else:
            self.scale = 1.0
        self.radians = (
            "CONVERSION_BASED_UNIT('DEGREE'" not in squeezed
            and "SI_UNIT($,.RADIAN.)" in squeezed
        )

    def entity(self, ref: Value) -> tuple[str, list[Value]]:
        if not isinstance(ref, Ref) or ref.id not in self.raw:
            raise StepReadError("step_unreadable", f"Missing STEP entity {ref!r}")
        body = self.raw[ref.id]
        paren = body.find("(")
        return body[:paren].strip(), _parse_args(body[paren:])

    def numbers(self, v: Value) -> tuple[float, ...]:
        if not isinstance(v, list):
            raise StepReadError("step_unreadable", "Expected a list of numbers")
        return tuple(float(x) for x in v if isinstance(x, int | float))

    def point(self, ref: Value) -> Vec3:
        _, args = self.entity(ref)
        x, y, z = self.numbers(args[1])
        return Vec3(x * self.scale, y * self.scale, z * self.scale)

    def direction(self, ref: Value) -> Vec3:
        _, args = self.entity(ref)
        return Vec3(*self.numbers(args[1])).normalized()

    def placement(self, ref: Value) -> tuple[Vec3, Vec3, Vec3 | None]:
        _, args = self.entity(ref)
        axis = Vec3(0.0, 0.0, 1.0) if args[2] is None else self.direction(args[2])
        ref_dir = None if len(args) < 4 or args[3] is None else self.direction(args[3])
        return self.point(args[1]), axis, ref_dir

    def length(self, v: Value) -> float:
        if not isinstance(v, int | float):
            raise StepReadError("step_unreadable", "Expected a length")
        return float(v) * self.scale

    def angle_deg(self, v: Value) -> float:
        if not isinstance(v, int | float):
            raise StepReadError("step_unreadable", "Expected an angle")
        return math.degrees(float(v)) if self.radians else float(v)


def _surface(step: _Step, ref: Value) -> dict[str, object]:
    kind, args = step.entity(ref)
    if kind == "PLANE":
        o, n, _ = step.placement(args[1])
        return {"surface_type": "plane", "origin": o, "axis": n}
    if kind == "CYLINDRICAL_SURFACE":
        o, a, _ = step.placement(args[1])
        return {
            "surface_type": "cylinder",
            "origin": o,
            "axis": a,
            "radius": step.length(args[2]),
        }
    if kind == "CONICAL_SURFACE":
        o, a, _ = step.placement(args[1])
        return {
            "surface_type": "cone",
            "origin": o,
            "axis": a,
            "radius": step.length(args[2]),
            "half_angle": step.angle_deg(args[3]),
        }
    if kind == "SPHERICAL_SURFACE":
        o, a, _ = step.placement(args[1])
        return {
            "surface_type": "sphere",
            "origin": o,
            "axis": a,
            "radius": step.length(args[2]),
        }
    if kind == "TOROIDAL_SURFACE":
        o, a, _ = step.placement(args[1])
        return {
            "surface_type": "torus",
            "origin": o,
            "axis": a,
            "radius": step.length(args[2]),
            "minor": step.length(args[3]),
        }
    return {"surface_type": "other"}


def _circle_points(step: _Step, ref: Value) -> list[Vec3]:
    kind, args = step.entity(ref)
    if kind != "CIRCLE":
        return []
    o, a, x = step.placement(args[1])
    r = step.length(args[2])
    helper = x or (Vec3(1.0, 0.0, 0.0) if abs(a.x) < 0.9 else Vec3(0.0, 1.0, 0.0))
    u = a.cross(helper).cross(a).normalized()
    v = a.cross(u)
    return [
        o
        + u.scaled(r * math.cos(2 * math.pi * k / _CIRCLE_POINTS))
        + v.scaled(r * math.sin(2 * math.pi * k / _CIRCLE_POINTS))
        for k in range(_CIRCLE_POINTS)
    ]


def _face(step: _Step, index: int, ref: Value) -> StepFace:
    _, args = step.entity(ref)
    bounds, surface_ref = args[1], args[2]
    points: list[Vec3] = []
    for b in bounds if isinstance(bounds, list) else []:
        _, bargs = step.entity(b)
        _, largs = step.entity(bargs[1])
        edges = largs[1]
        for oe in edges if isinstance(edges, list) else []:
            _, oargs = step.entity(oe)
            _, eargs = step.entity(oargs[3])
            ends = []
            for v in (eargs[1], eargs[2]):
                _, vargs = step.entity(v)
                ends.append(step.point(vargs[1]))
            points += ends
            if ends[0].distance_to(ends[1]) <= MATCH_TOLERANCE_MM:  # a full circle
                points += _circle_points(step, eargs[3])
    s = _surface(step, surface_ref)

    def vec(key: str) -> Vec3 | None:
        v = s.get(key)
        return v if isinstance(v, Vec3) else None

    def num(key: str) -> float | None:
        v = s.get(key)
        return float(v) if isinstance(v, float) else None

    return StepFace(
        index=index,
        surface_type=str(s["surface_type"]),
        origin=vec("origin"),
        axis=vec("axis"),
        radius_mm=num("radius"),
        minor_radius_mm=num("minor"),
        half_angle_deg=num("half_angle"),
        points=tuple(points),
    )


def read_step_faces(data: bytes | str) -> tuple[StepFace, ...]:
    """Every ``ADVANCED_FACE`` of the file's shells, in shell order."""
    text = data.decode("utf-8", "replace") if isinstance(data, bytes) else data
    step = _Step(text)
    order: list[int] = []
    for eid, body in step.raw.items():
        name = body[: body.find("(")].strip()
        if name in ("OPEN_SHELL", "CLOSED_SHELL"):
            _, args = step.entity(Ref(eid))
            faces = args[1]
            order += (
                [f.id for f in faces if isinstance(f, Ref)]
                if isinstance(faces, list)
                else []
            )
    if not order:  # no shell: every face in file order
        order = [
            eid for eid, body in step.raw.items() if body.startswith("ADVANCED_FACE")
        ]
    try:
        return tuple(_face(step, i, Ref(eid)) for i, eid in enumerate(order))
    except (IndexError, ValueError, KeyError) as e:
        raise StepReadError("step_unreadable", f"Unreadable face: {e}") from e


@dataclass(frozen=True, slots=True)
class SheetFaceMatch:
    """A sheet face and the Fusion faces that fit it (one, normally)."""

    sheet_face: int
    surface_type: str
    faces: tuple[int, ...]
    max_offset_mm: float | None
    """Largest distance from the sheet face's loop points to the matched face."""


def _parallel(a: Vec3, b: Vec3) -> bool:
    return abs(a.dot(b)) >= math.cos(math.radians(MATCH_ANGLE_DEG))


def _same_surface(s: StepFace, f: Face) -> bool:
    if s.surface_type != f.surface_type or s.origin is None:
        return False
    tol = MATCH_TOLERANCE_MM
    if s.surface_type == "plane":
        n = f.normal
        return (
            n is not None
            and s.axis is not None
            and f.origin is not None
            and _parallel(s.axis, n)
            and abs((s.origin - f.origin).dot(n.normalized())) <= tol
        )
    if f.origin is None:
        return False
    if (
        s.radius_mm is not None
        and f.radius_mm is not None
        and abs(s.radius_mm - f.radius_mm) > tol
    ):
        return False
    if s.surface_type in ("cylinder", "cone", "torus"):
        if s.axis is None or f.axis is None or not _parallel(s.axis, f.axis):
            return False
        d = s.origin - f.origin
        a = f.axis.normalized()
        off_axis = (d - a.scaled(d.dot(a))).length()
        if off_axis > tol:
            return False
        if s.surface_type == "torus":
            return abs(d.dot(a)) <= tol and (
                s.minor_radius_mm is None
                or f.minor_radius_mm is None
                or abs(s.minor_radius_mm - f.minor_radius_mm) <= tol
            )
        if s.surface_type == "cone":
            return (
                s.half_angle_deg is not None
                and f.half_angle_deg is not None
                and abs(abs(s.half_angle_deg) - abs(f.half_angle_deg))
                <= MATCH_ANGLE_DEG
            )
        return True
    if s.surface_type == "sphere":
        return s.origin.distance_to(f.origin) <= tol
    return False


def match_sheet_faces(
    sheet: Sequence[StepFace],
    faces: FaceSet,
    *,
    tolerance_mm: float = MATCH_TOLERANCE_MM,
) -> tuple[SheetFaceMatch, ...]:
    """Each sheet face's Fusion faces: the same surface (type, axis or normal,
    position, radii) whose analytic extent holds every loop point of the
    sheet face within ``tolerance_mm``."""
    analytic = dict(AnalyticFaces.of(faces).distances)
    out: list[SheetFaceMatch] = []
    for s in sheet:
        found: list[int] = []
        worst: float | None = None
        for f in faces:
            if not _same_surface(s, f):
                continue
            dist = analytic.get(f.index)
            offsets = [dist(p) for p in s.points] if dist is not None else []
            if dist is not None and (
                not offsets or any(d is None or d > tolerance_mm for d in offsets)
            ):
                continue
            found.append(f.index)
            known = [d for d in offsets if d is not None]
            if known:
                worst = max([*(known), *([] if worst is None else [worst])])
        out.append(SheetFaceMatch(s.index, s.surface_type, tuple(found), worst))
    return tuple(out)


__all__ = [
    "SheetFaceMatch",
    "StepFace",
    "StepReadError",
    "match_sheet_faces",
    "read_step_faces",
]
