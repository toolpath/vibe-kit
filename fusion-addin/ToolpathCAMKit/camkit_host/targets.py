"""Capture targets: a leaf occurrence with exactly one solid body, or a root
component with one solid and no child occurrences.

Fusion lengths are cm; everything returned here is mm, converted once.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

import adsk.core
import adsk.fusion

from . import upstream
from .constants import ATTRIBUTE_GROUP

MM_PER_CM = 10.0
ROLE_KEY = "role"
HELPER_ROLE = "helper_geometry"
"""The ``toolpath.camkit`` role of the executor's helper geometry occurrence: not
part of the model, so it never makes a root body ineligible nor is a target."""
IDENTITY = (
    1.0, 0.0, 0.0, 0.0,
    0.0, 1.0, 0.0, 0.0,
    0.0, 0.0, 1.0, 0.0,
    0.0, 0.0, 0.0, 1.0,
)  # fmt: skip


def point_mm(p: adsk.core.Point3D) -> list[float]:
    return [p.x * MM_PER_CM, p.y * MM_PER_CM, p.z * MM_PER_CM]


def vector(v: adsk.core.Vector3D) -> list[float]:
    return [v.x, v.y, v.z]


def matrix_mm(m: adsk.core.Matrix3D) -> list[float]:
    """Row-major 4x4 with the translation column converted to mm."""
    out: list[float] = []
    for row in range(4):
        for col in range(4):
            value = m.getCell(row, col)
            out.append(value * MM_PER_CM if col == 3 and row < 3 else value)
    return out


def solid_bodies(bodies: adsk.fusion.BRepBodies) -> list[adsk.fusion.BRepBody]:
    return [bodies.item(i) for i in range(bodies.count) if bodies.item(i).isSolid]


@dataclass(frozen=True, slots=True)
class Target:
    """One resolved capture target. ``body`` is native (component space)."""

    path: str
    occurrence: adsk.fusion.Occurrence | None
    component: adsk.fusion.Component
    body: adsk.fusion.BRepBody

    def transform_mm(self) -> list[float]:
        if self.occurrence is None:
            return list(IDENTITY)
        return matrix_mm(self.occurrence.transform2)

    def describe(self) -> dict[str, object]:
        return {
            "occurrence_path": self.path,
            "is_root": self.occurrence is None,
            "component_name": self.component.name,
            "body_name": self.body.name,
            "body_revision": self.body.revisionId,
            "transform_mm": self.transform_mm(),
        }


@dataclass(frozen=True, slots=True)
class Refusal:
    code: str
    message: str
    details: dict[str, object]


def _leaf_target(occ: adsk.fusion.Occurrence) -> Target | Refusal:
    path = occ.fullPathName
    if occ.childOccurrences.count:
        return Refusal(
            "target_not_eligible",
            f"Occurrence '{path}' has child occurrences; choose a leaf occurrence.",
            {"occurrence_path": path},
        )
    component = occ.component
    solids = solid_bodies(component.bRepBodies)
    if len(solids) != 1:
        return Refusal(
            "target_not_eligible",
            f"Occurrence '{path}' holds {len(solids)} solid bodies; exactly one is needed.",
            {"occurrence_path": path, "solid_count": len(solids)},
        )
    return Target(path, occ, component, solids[0])


def is_helper(occ: adsk.fusion.Occurrence) -> bool:
    """A top-level occurrence holding the executor's helper geometry."""
    role = occ.attributes.itemByName(ATTRIBUTE_GROUP, ROLE_KEY)
    return role is not None and role.value == HELPER_ROLE


def _helper_paths(design: adsk.fusion.Design) -> list[str]:
    occs = design.rootComponent.occurrences
    return [
        occs.item(i).fullPathName for i in range(occs.count) if is_helper(occs.item(i))
    ]


def _root_target(design: adsk.fusion.Design) -> Target | Refusal:
    root = design.rootComponent
    solids = solid_bodies(root.bRepBodies)
    others = root.occurrences.count - len(_helper_paths(design))
    if others or len(solids) != 1:
        return Refusal(
            "target_not_eligible",
            "The root component is a target only with exactly one solid body and no "
            f"child occurrences (it has {len(solids)} solids and "
            f"{others} occurrences).",
            {"occurrence_path": "", "solid_count": len(solids)},
        )
    return Target("", None, root, solids[0])


def occurrences(
    design: adsk.fusion.Design,
) -> tuple[list[adsk.fusion.Occurrence], bool]:
    """Every occurrence of the design but the helper geometry's."""
    walk = upstream.common().occurrence_walk(design)
    helpers = tuple(_helper_paths(design))
    return [
        o
        for o in walk.occurrences
        if o is not None
        and not any(
            o.fullPathName == h or o.fullPathName.startswith(h + "+") for h in helpers
        )
    ], bool(walk.complete)


def has_helper(design: adsk.fusion.Design) -> bool:
    return bool(_helper_paths(design))


def resolve(design: adsk.fusion.Design, path: str) -> Target | Refusal:
    """Resolve ``path`` ('' is the root) to an eligible target."""
    if not path:
        return _root_target(design)
    found = [o for o in occurrences(design)[0] if o.fullPathName == path]
    if len(found) != 1:
        return Refusal(
            "target_not_found",
            f"No unique occurrence has the path '{path}' ({len(found)} matched).",
            {"occurrence_path": path, "matches": len(found)},
        )
    return _leaf_target(found[0])


def eligible(design: adsk.fusion.Design) -> tuple[list[Target], bool]:
    """Every eligible target (root first) and whether the occurrence walk was complete."""
    out: list[Target] = []
    root = _root_target(design)
    if isinstance(root, Target):
        out.append(root)
    occs, complete = occurrences(design)
    for occ in occs:
        found = _leaf_target(occ) if not occ.childOccurrences.count else None
        if isinstance(found, Target):
            out.append(found)
    return out, complete


def occurrence_path_of(entity: adsk.core.Base) -> str | None:
    """The occurrence path a selected entity belongs to ('' for root), or None."""
    occ = adsk.fusion.Occurrence.cast(entity)
    if occ is not None:
        return occ.fullPathName
    context: adsk.fusion.Occurrence | None = None
    body = adsk.fusion.BRepBody.cast(entity)
    face = adsk.fusion.BRepFace.cast(entity)
    edge = adsk.fusion.BRepEdge.cast(entity)
    if body is not None:
        context = body.assemblyContext
    elif face is not None:
        context = face.assemblyContext
    elif edge is not None:
        context = edge.assemblyContext
    else:
        return None
    return context.fullPathName if context is not None else ""


def same_transform(a: Iterable[float], b: Iterable[float]) -> bool:
    return all(abs(x - y) <= 1e-9 for x, y in zip(a, b, strict=True))
