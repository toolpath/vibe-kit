"""B-rep face enumeration in component (part) space, full precision mm."""

from __future__ import annotations

import math

import adsk.core
import adsk.fusion

from .targets import MM_PER_CM, point_mm, vector

_SURFACES = {
    0: "plane",
    1: "cylinder",
    2: "cone",
    3: "sphere",
    4: "torus",
    5: "elliptical_cylinder",
    6: "elliptical_cone",
    7: "nurbs",
}
_CURVES = {
    0: "line",
    1: "arc",
    2: "circle",
    3: "ellipse",
    4: "elliptical_arc",
    5: "infinite_line",
    6: "nurbs",
    7: "polyline",
}
MM2_PER_CM2 = MM_PER_CM * MM_PER_CM


def face_index_map(body: adsk.fusion.BRepBody) -> dict[int, int]:
    """``tempId -> face index`` for the faces of a native body."""
    faces = body.faces
    return {faces.item(i).tempId: i for i in range(faces.count)}


def _surface(face: adsk.fusion.BRepFace) -> dict[str, object]:
    geometry = face.geometry
    kind = geometry.surfaceType
    row: dict[str, object] = {"surface_type": _SURFACES.get(kind, "unknown")}
    plane = adsk.core.Plane.cast(geometry) if kind == 0 else None
    cyl = adsk.core.Cylinder.cast(geometry) if kind == 1 else None
    cone = adsk.core.Cone.cast(geometry) if kind == 2 else None
    sphere = adsk.core.Sphere.cast(geometry) if kind == 3 else None
    torus = adsk.core.Torus.cast(geometry) if kind == 4 else None
    if plane is not None:
        row["plane"] = {
            "origin_mm": point_mm(plane.origin),
            "normal": vector(plane.normal),
        }
    if cyl is not None:
        row["cylinder"] = {
            "origin_mm": point_mm(cyl.origin),
            "axis": vector(cyl.axis),
            "radius_mm": cyl.radius * MM_PER_CM,
        }
    if cone is not None:
        row["cone"] = {
            "origin_mm": point_mm(cone.origin),
            "axis": vector(cone.axis),
            "radius_mm": cone.radius * MM_PER_CM,
            "half_angle_deg": math.degrees(cone.halfAngle),
        }
    if sphere is not None:
        row["sphere"] = {
            "origin_mm": point_mm(sphere.origin),
            "radius_mm": sphere.radius * MM_PER_CM,
        }
    if torus is not None:
        row["torus"] = {
            "origin_mm": point_mm(torus.origin),
            "axis": vector(torus.axis),
            "major_radius_mm": torus.majorRadius * MM_PER_CM,
            "minor_radius_mm": torus.minorRadius * MM_PER_CM,
        }
    return row


def _curve(edge: adsk.fusion.BRepEdge) -> dict[str, object]:
    geometry = edge.geometry
    kind = geometry.curveType
    row: dict[str, object] = {"curve_type": _CURVES.get(kind, "unknown")}
    start, end = edge.startVertex, edge.endVertex
    row["start_mm"] = point_mm(start.geometry) if start is not None else None
    row["end_mm"] = point_mm(end.geometry) if end is not None else None
    line = adsk.core.Line3D.cast(geometry) if kind == 0 else None
    arc = adsk.core.Arc3D.cast(geometry) if kind == 1 else None
    circle = adsk.core.Circle3D.cast(geometry) if kind == 2 else None
    if line is not None:
        row["line"] = {
            "start_mm": point_mm(line.startPoint),
            "end_mm": point_mm(line.endPoint),
        }
    if arc is not None:
        row["arc"] = {
            "center_mm": point_mm(arc.center),
            "normal": vector(arc.normal),
            "radius_mm": arc.radius * MM_PER_CM,
            "start_mm": point_mm(arc.startPoint),
            "end_mm": point_mm(arc.endPoint),
        }
    if circle is not None:
        row["circle"] = {
            "center_mm": point_mm(circle.center),
            "normal": vector(circle.normal),
            "radius_mm": circle.radius * MM_PER_CM,
        }
    if arc is not None or circle is not None:
        row["mid_mm"] = _mid_point_mm(edge)
    row["length_mm"] = edge.length * MM_PER_CM
    return row


def _mid_point_mm(edge: adsk.fusion.BRepEdge) -> list[float] | None:
    """The point halfway along the edge's own parameter range: with the end
    vertices it fixes which way an arc runs."""
    evaluator = edge.evaluator
    found, start, end = evaluator.getParameterExtents()
    if not found:
        return None
    found, point = evaluator.getPointAtParameter((start + end) / 2)
    return point_mm(point) if found else None


def _loops(
    face: adsk.fusion.BRepFace, index_of: dict[int, int]
) -> list[dict[str, object]]:
    own = face.tempId
    loops: list[dict[str, object]] = []
    for li in range(face.loops.count):
        loop = face.loops.item(li)
        edges: list[dict[str, object]] = []
        for ci in range(loop.coEdges.count):
            coedge = loop.coEdges.item(ci)
            edge = coedge.edge
            neighbours = [
                edge.faces.item(k).tempId
                for k in range(edge.faces.count)
                if edge.faces.item(k).tempId != own
            ]
            row = _curve(edge)
            row["opposed_to_edge"] = coedge.isOpposedToEdge
            row["adjacent_face_index"] = (
                index_of.get(neighbours[0]) if neighbours else index_of.get(own)
            )
            edges.append(row)
        loops.append({"is_outer": loop.isOuter, "edges": edges})
    return loops


def face_row(
    face: adsk.fusion.BRepFace, index: int, index_of: dict[int, int]
) -> dict[str, object]:
    point = face.pointOnFace
    found, normal = face.evaluator.getNormalAtPoint(point)
    return {
        "face_index": index,
        **_surface(face),
        "area_mm2": face.area * MM2_PER_CM2,
        "is_param_reversed": face.isParamReversed,
        "point_mm": point_mm(point),
        "normal_at_point": vector(normal) if found else None,
        "loops": _loops(face, index_of),
    }


def read_faces(
    body: adsk.fusion.BRepBody, offset: int, limit: int
) -> tuple[list[dict[str, object]], int]:
    faces = body.faces
    total = faces.count
    index_of = face_index_map(body)
    rows = [
        face_row(faces.item(i), i, index_of)
        for i in range(offset, min(total, offset + limit))
    ]
    return rows, total
