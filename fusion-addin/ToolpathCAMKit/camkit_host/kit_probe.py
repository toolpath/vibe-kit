"""Nearest faces of a target body to given points (component space, mm).

Fusion's ``MeasureManager.measureMinimumDistance(face, point)`` is exact for
every surface kind and respects trims (about 0.1 ms a call on 2706.1.17). A
face whose bounding box is farther than the reach is skipped.
"""

from __future__ import annotations

import math
import time

import adsk.core
import adsk.fusion

from . import targets
from .results import Refused, ToolResult, active_design, ok, refuse, refused
from .targets import MM_PER_CM

MAX_POINTS = 2000
MAX_REACH_MM = 100.0
BUDGET_S = 25.0
"""Stop before the host's 30 s main-thread limit and say so."""

type Box = tuple[float, float, float, float, float, float]


def _box(face: adsk.fusion.BRepFace) -> Box:
    b = face.boundingBox
    lo, hi = b.minPoint, b.maxPoint
    return (lo.x, lo.y, lo.z, hi.x, hi.y, hi.z)


def _gap(x: float, y: float, z: float, b: Box) -> float:
    dx = max(b[0] - x, 0.0, x - b[3])
    dy = max(b[1] - y, 0.0, y - b[4])
    dz = max(b[2] - z, 0.0, z - b[5])
    return math.sqrt(dx * dx + dy * dy + dz * dz)


def probe_body(
    body: adsk.fusion.BRepBody,
    points_mm: list[tuple[float, float, float]],
    reach_mm: float,
    *,
    deadline: float,
) -> list[list[object]] | None:
    """``[nearest face, distance mm, runner-up, distance mm]`` per point (None
    where no face is within the reach), or None past ``deadline``."""
    measure = adsk.core.Application.get().measureManager
    faces = [body.faces.item(i) for i in range(body.faces.count)]
    boxes = [_box(f) for f in faces]
    reach = reach_mm / MM_PER_CM
    rows: list[list[object]] = []
    for x, y, z in points_mm:
        # Every point: one point costs up to a measure per face, so on a body
        # with thousands of faces a coarser check overruns the main thread.
        if time.monotonic() > deadline:
            return None
        cx, cy, cz = x / MM_PER_CM, y / MM_PER_CM, z / MM_PER_CM
        point = adsk.core.Point3D.create(cx, cy, cz)
        found: list[tuple[float, int]] = []
        for i, box in enumerate(boxes):
            if _gap(cx, cy, cz, box) > reach:
                continue
            d = measure.measureMinimumDistance(faces[i], point).value
            if d <= reach:
                found.append((d, i))
        found.sort()
        first = found[0] if found else None
        second = found[1] if len(found) > 1 else None
        rows.append(
            [
                None if first is None else first[1],
                None if first is None else first[0] * MM_PER_CM,
                None if second is None else second[1],
                None if second is None else second[0] * MM_PER_CM,
            ]
        )
    return rows


def _points(raw: object) -> list[tuple[float, float, float]] | str:
    if not isinstance(raw, list):
        return "points must be a list of [x, y, z] in mm"
    if len(raw) > MAX_POINTS:
        return f"at most {MAX_POINTS} points a call"
    out: list[tuple[float, float, float]] = []
    for p in raw:
        if (
            not isinstance(p, list)
            or len(p) != 3
            or not all(
                isinstance(c, int | float)
                and not isinstance(c, bool)
                and math.isfinite(c)
                for c in p
            )
        ):
            return "every point must be three finite numbers (mm)"
        out.append((float(p[0]), float(p[1]), float(p[2])))
    return out


def kit_probe(
    target: str = "",
    revision: str = "",
    points: object = None,
    reach_mm: float = 1.0,
) -> ToolResult:
    """The nearest face (and runner-up) of the target body to each point."""
    started = time.monotonic()
    design = active_design()
    if isinstance(design, Refused):
        return design.result
    found = targets.resolve(design, target)
    if isinstance(found, targets.Refusal):
        return refused(found)
    observed = found.body.revisionId
    if not revision or revision != observed:
        return refuse(
            "revision_changed",
            "The body revision differs from the expected one; capture again.",
            {"expected": revision, "observed": observed, "occurrence_path": target},
        )
    pts = _points(points)
    if isinstance(pts, str):
        return refuse("invalid_input", pts)
    reach = float(reach_mm)
    if not 0.0 < reach <= MAX_REACH_MM:
        return refuse("invalid_input", f"reach_mm must be in (0, {MAX_REACH_MM}]")
    rows = probe_body(found.body, pts, reach, deadline=started + BUDGET_S)
    if rows is None:
        return refuse(
            "probe_timeout",
            f"Probing {len(pts)} points took over {BUDGET_S:.0f} s; send fewer.",
            {"points": len(pts)},
        )
    return ok(
        {
            "occurrence_path": found.path,
            "body_name": found.body.name,
            "body_revision": observed,
            "face_count": found.body.faces.count,
            "method": "fusion_measure_minimum_distance",
            "hits": rows,
        }
    )
