"""Geometry helpers and engineering match tolerances shared by the binders.

These tolerances decide whether two measurements are the same geometry. They are
separate from any feature machining tolerance.
"""

from __future__ import annotations

from camkit.fusion.records import Face
from camkit.geometry import Vec3

POINT_TOL_MM = 0.01
"""Point, surface and contour distance match tolerance."""
ANGLE_TOL_DEG = 0.1
"""Directed axis and normal match tolerance."""


def line_angle_deg(a: Vec3, b: Vec3) -> float:
    """Angle between two lines (direction sign ignored)."""
    angle = a.angle_deg_to(b)
    return min(angle, 180.0 - angle)


def line_distance(point: Vec3, origin: Vec3, direction: Vec3) -> float:
    """Distance from ``point`` to the line through ``origin`` along ``direction``."""
    rel = point - origin
    u = direction.normalized()
    return (rel - u.scaled(rel.dot(u))).length()


def outward_normal(face: Face) -> Vec3 | None:
    """The face normal pointing out of the material at its sample point."""
    if face.normal_at_point is not None:
        return face.normal_at_point.normalized()
    if face.normal is None:
        return None
    n = face.normal.normalized()
    return -n if face.is_param_reversed else n
