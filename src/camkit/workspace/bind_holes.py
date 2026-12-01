"""Bind Engine hole features to the Fusion cylinder faces that form them.

Everything is compared in part (component) space: Engine hole mouths are in
part space, and ``kit_faces`` reads faces in the target component's own
coordinates. The captured placement (component to world) only maps the
evidence to world space for setup and WCS checks.

For each plain cylindrical hole the binder looks for the cylinder faces (a
split cylinder may be several) whose axis is parallel to the feature's
machining direction within ``angle_deg``, whose axis line passes within
``distance_mm`` of the mouth centre, whose radius is within ``distance_mm`` of
half the diameter, which face the axis (a hole, not a boss) and which together
span exactly the feature's depth. The ends prove the topology: the mouth must
open to the outside; a through hole needs a second opening at the far end; a
blind hole needs a planar or coaxial conical floor. A coaxial step (counterbore,
countersink, second diameter) is unsupported in v1, and more candidate surface
than one hole can hold is ambiguous regardless of which candidate is closer.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from camkit.engine.records import Datasheet, HoleFacts, Records
from camkit.errors import InvalidInput
from camkit.fusion.records import Face, FaceRef, FaceSet
from camkit.geometry import RigidTransform, Vec3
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

SUPPORTED_TYPES = ("through_hole", "blind_hole")

type Status = Literal["bound", "ambiguous", "missing", "unsupported"]
type EndKind = Literal[
    "opening", "planar_floor", "conical_floor", "step", "none", "unknown"
]


@dataclass(frozen=True, slots=True)
class Tolerances:
    """Engineering match tolerances (not machining tolerances)."""

    distance_mm: float = POINT_TOL_MM
    angle_deg: float = ANGLE_TOL_DEG


@dataclass(frozen=True, slots=True)
class HoleTarget:
    """One Engine hole feature in part space.

    ``axis`` is the machining direction (from the floor or exit towards the
    mouth). ``z_min_mm``/``z_max_mm`` are measured along ``axis`` from
    ``frame_origin``; the mouth is at ``z_max_mm``.
    """

    feature_id: FeatureId
    tag: FeatureTag
    feature_type: str
    axis: Vec3
    frame_origin: Vec3
    mouth: Vec3 | None
    diameter_mm: float
    z_min_mm: float
    z_max_mm: float
    threaded: bool = False
    counterbore: bool = False

    @property
    def depth_mm(self) -> float:
        return self.z_max_mm - self.z_min_mm

    @classmethod
    def from_datasheet(
        cls, sheet: Datasheet, *, machining_direction: Vec3 | None = None
    ) -> HoleTarget:
        """Build from a hole datasheet. Its tool frame gives the axis; pass the
        report feature's ``machining_direction`` when the datasheet has none."""
        facts = sheet.facts
        if not isinstance(facts, HoleFacts):
            raise InvalidInput(
                "not_a_hole", f"Feature {sheet.feature_id} has no hole facts"
            )
        frame = sheet.tool_frame
        if frame is None and machining_direction is None:
            raise InvalidInput(
                "missing_frame",
                f"Datasheet {sheet.feature_id} has no tool frame; pass the "
                "feature's machining_direction",
            )
        axis = frame.axis if frame is not None else machining_direction
        assert axis is not None
        origin = frame.location if frame is not None else Vec3(0.0, 0.0, 0.0)
        return cls(
            feature_id=sheet.feature_id,
            tag=sheet.tag,
            feature_type=sheet.feature_type,
            axis=axis.normalized(),
            frame_origin=origin,
            mouth=facts.top_center,
            diameter_mm=facts.diameter_mm,
            z_min_mm=sheet.z_min_mm,
            z_max_mm=sheet.z_max_mm,
            threaded=facts.threaded,
            counterbore=facts.is_counterbore,
        )


@dataclass(frozen=True, slots=True)
class CylinderEvidence:
    """How one cylinder face measures against a hole (mm, degrees)."""

    face_index: int
    radius_error_mm: float
    axis_angle_deg: float
    axis_offset_mm: float
    """Distance from the mouth centre to the face's axis line."""
    z_from_mm: float
    z_to_mm: float
    area_mm2: float


@dataclass(frozen=True, slots=True)
class HoleEnd:
    """What closes one end of the hole, and the adjacent faces that say so."""

    kind: EndKind
    z_mm: float
    adjacent_faces: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class HoleBinding:
    """The outcome for one hole feature.

    ``faces`` is set only when ``status == "bound"``; ``candidates`` holds the
    measured cylinder faces considered, for every status.
    """

    feature_id: FeatureId
    tag: FeatureTag
    status: Status
    reason: str
    faces: tuple[FaceRef, ...]
    candidates: tuple[CylinderEvidence, ...]
    through: bool | None = None
    mouth_end: HoleEnd | None = None
    far_end: HoleEnd | None = None
    measured_depth_mm: float | None = None
    world_mouth: Vec3 | None = None
    world_axis: Vec3 | None = None

    @property
    def face_indices(self) -> tuple[int, ...]:
        return tuple(f.face_index for f in self.faces if f.face_index is not None)

    def line(self) -> str:
        faces = ",".join(str(i) for i in self.face_indices) or "-"
        kind = (
            "" if self.through is None else (" through" if self.through else " blind")
        )
        return (
            f"{self.feature_id} {self.status} ({self.reason}){kind} faces={faces} "
            f"candidates={len(self.candidates)}"
        )


class HoleBindings(Records[FeatureId, HoleBinding]):
    """Per-hole outcomes by feature id."""

    def __init__(self, items: Iterable[HoleBinding]) -> None:
        super().__init__(items, key=lambda b: b.feature_id, label="hole binding")

    def with_status(self, status: Status) -> tuple[HoleBinding, ...]:
        return tuple(b for b in self if b.status == status)

    @property
    def all_bound(self) -> bool:
        return all(b.status == "bound" for b in self)


# -- geometry helpers ------------------------------------------------------------


def _face_points(face: Face) -> list[Vec3]:
    """Points that bound a face along an axis: edge ends and circle centres."""
    points: list[Vec3] = []
    for loop in face.loops:
        for edge in loop.edges:
            points += [p for p in (edge.start, edge.end, edge.center) if p is not None]
    return points


def _faces_axis(face: Face, axis_origin: Vec3, axis: Vec3) -> bool:
    """A hole wall's outward normal points towards its axis."""
    n = face.normal_at_point
    if n is None:
        return False
    rel = face.point - axis_origin
    radial = rel - axis.scaled(rel.dot(axis))
    return radial.length() > 0 and n.dot(radial) < 0


class _Frame:
    def __init__(self, target: HoleTarget) -> None:
        self.origin = target.frame_origin
        self.axis = target.axis

    def z(self, p: Vec3) -> float:
        return (p - self.origin).dot(self.axis)


def _measure(
    face: Face, target: HoleTarget, frame: _Frame, tol: Tolerances
) -> CylinderEvidence | None:
    """Evidence for a cylinder face that matches the hole's line and radius."""
    mouth = target.mouth
    if (
        face.surface_type != "cylinder"
        or face.axis is None
        or face.origin is None
        or face.radius_mm is None
        or mouth is None
    ):
        return None
    angle = line_angle_deg(face.axis, target.axis)
    offset = line_distance(mouth, face.origin, face.axis)
    radius_error = face.radius_mm - target.diameter_mm / 2
    if angle > tol.angle_deg or offset > tol.distance_mm:
        return None
    if abs(radius_error) > tol.distance_mm:
        return None
    if not _faces_axis(face, face.origin, face.axis.normalized()):
        return None
    zs = [frame.z(p) for p in _face_points(face)]
    if not zs:
        return None
    return CylinderEvidence(
        face_index=face.index,
        radius_error_mm=radius_error,
        axis_angle_deg=angle,
        axis_offset_mm=offset,
        z_from_mm=min(zs),
        z_to_mm=max(zs),
        area_mm2=face.area_mm2,
    )


def _covers(
    spans: Sequence[tuple[float, float]], lo: float, hi: float, tol: float
) -> bool:
    """Whether the union of ``spans`` is exactly ``[lo, hi]`` without gaps."""
    reach = lo
    for a, b in sorted(spans):
        if a > reach + tol:
            return False
        reach = max(reach, b)
    return abs(reach - hi) <= tol and min(a for a, _ in spans) >= lo - tol


def _end_edges(
    faces: FaceSet, chosen: set[int], frame: _Frame, z: float, tol: float
) -> set[int]:
    """Faces across the circle/arc edges of the chosen faces at height ``z``."""
    adjacent: set[int] = set()
    for index in chosen:
        for loop in faces[index].loops:
            for edge in loop.edges:
                if edge.curve_type not in ("circle", "arc") or edge.center is None:
                    continue
                if abs(frame.z(edge.center) - z) > tol:
                    continue
                other = edge.adjacent_face_index
                if other is not None and other not in chosen:
                    adjacent.add(other)
    return adjacent


def _closes_hole(face: Face, chosen: set[int]) -> bool:
    """A floor is bounded only by the hole: its outer loop touches only it."""
    outer = [loop for loop in face.loops if loop.is_outer]
    return (
        len(face.loops) == 1
        and len(outer) == 1
        and all(e.adjacent_face_index in chosen for e in outer[0].edges)
    )


def _coaxial_ring(
    face: Face, chosen: set[int], target: HoleTarget, tol: Tolerances
) -> bool:
    """A circle or arc on ``face``, not shared with the hole, around its axis.

    An end face with one (a counterbore floor, the shoulder of a smaller
    continuation) makes the hole stepped.
    """
    mouth = target.mouth
    if mouth is None:
        return False
    for loop in face.loops:
        for edge in loop.edges:
            if (
                edge.curve_type in ("circle", "arc")
                and edge.center is not None
                and edge.adjacent_face_index not in chosen
                and line_distance(edge.center, mouth, target.axis) <= tol.distance_mm
            ):
                return True
    return False


def _classify_end(
    faces: FaceSet,
    adjacent: set[int],
    chosen: set[int],
    target: HoleTarget,
    *,
    mouth_end: bool,
    tol: Tolerances,
) -> EndKind:
    """Classify the faces across one end of the hole."""
    if not adjacent:
        return "none"
    cos_tol = math.cos(math.radians(tol.angle_deg))
    kinds: set[EndKind] = set()
    mouth = target.mouth
    for index in adjacent:
        face = faces[index]
        if face.surface_type == "plane" and _coaxial_ring(face, chosen, target, tol):
            kinds.add("step")
        elif face.surface_type == "plane":
            n = outward_normal(face)
            if n is None:
                kinds.add("unknown")
                continue
            along = n.dot(target.axis)
            if mouth_end:
                kinds.add("opening" if along > 1e-9 else "unknown")
            elif along < -1e-9:
                kinds.add("opening")
            elif along >= cos_tol:
                kinds.add("planar_floor" if _closes_hole(face, chosen) else "step")
            else:
                kinds.add("unknown")
        elif face.surface_type in ("cone", "cylinder") and face.axis is not None:
            coaxial = (
                face.origin is not None
                and mouth is not None
                and line_angle_deg(face.axis, target.axis) <= tol.angle_deg
                and line_distance(mouth, face.origin, face.axis) <= tol.distance_mm
            )
            if not coaxial:
                kinds.add("unknown")
            elif face.surface_type == "cone" and not mouth_end:
                kinds.add("conical_floor" if _closes_hole(face, chosen) else "step")
            else:
                kinds.add("step")
        else:
            kinds.add("unknown")
    if len(kinds) == 1:
        return next(iter(kinds))
    return "step" if "step" in kinds else "unknown"


# -- binding -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Ends:
    mouth: HoleEnd | None = None
    far: HoleEnd | None = None


def _outcome(
    target: HoleTarget,
    placement: RigidTransform,
    status: Status,
    reason: str,
    candidates: Sequence[CylinderEvidence],
    ends: _Ends = _Ends(),
    *,
    through: bool | None = None,
) -> HoleBinding:
    far = ends.far
    return HoleBinding(
        feature_id=target.feature_id,
        tag=target.tag,
        status=status,
        reason=reason,
        faces=(),
        candidates=tuple(sorted(candidates, key=lambda m: m.face_index)),
        through=through,
        mouth_end=ends.mouth,
        far_end=far,
        measured_depth_mm=None if far is None else target.z_max_mm - far.z_mm,
        world_mouth=None if target.mouth is None else placement.point(target.mouth),
        world_axis=placement.direction(target.axis),
    )


def bind_hole(
    target: HoleTarget,
    faces: FaceSet,
    *,
    placement: RigidTransform,
    tolerances: Tolerances = Tolerances(),
) -> HoleBinding:
    """Bind one hole feature to faces of ``faces`` (see the module docstring)."""
    tol = tolerances
    if target.feature_type not in SUPPORTED_TYPES:
        return _outcome(target, placement, "unsupported", "feature_type", ())
    if target.threaded:
        return _outcome(target, placement, "unsupported", "threaded", ())
    if target.counterbore:
        return _outcome(target, placement, "unsupported", "stepped", ())
    if target.mouth is None:
        return _outcome(target, placement, "missing", "no_mouth_centre", ())
    frame = _Frame(target)
    if abs(frame.z(target.mouth) - target.z_max_mm) > tol.distance_mm:
        return _outcome(target, placement, "missing", "inconsistent_datasheet", ())
    measured = [m for f in faces if (m := _measure(f, target, frame, tol)) is not None]
    lo, hi = target.z_min_mm, target.z_max_mm
    candidates = [
        m
        for m in measured
        if m.z_to_mm > lo + tol.distance_mm and m.z_from_mm < hi - tol.distance_mm
    ]
    if not candidates:
        return _outcome(target, placement, "missing", "no_candidates", measured)
    if any(
        m.z_from_mm < lo - tol.distance_mm or m.z_to_mm > hi + tol.distance_mm
        for m in candidates
    ):
        return _outcome(target, placement, "missing", "extent_mismatch", candidates)
    radius = target.diameter_mm / 2
    expected = 2 * math.pi * radius * target.depth_mm
    slack = 2 * math.pi * (target.depth_mm + 2 * radius) * tol.distance_mm
    area = sum(m.area_mm2 for m in candidates)
    if area > expected + slack:
        return _outcome(
            target, placement, "ambiguous", "duplicate_candidates", candidates
        )
    spans = [(m.z_from_mm, m.z_to_mm) for m in candidates]
    if area < expected - slack or not _covers(spans, lo, hi, tol.distance_mm):
        floor = _far_floor_offset(faces, candidates, frame, target, tol)
        if floor is None or not _covers(spans, lo + floor, hi, tol.distance_mm):
            return _outcome(
                target, placement, "missing", "incomplete_coverage", candidates
            )
    chosen = {m.face_index for m in candidates}
    z_far = min(m.z_from_mm for m in candidates)
    mouth_adjacent = _end_edges(faces, chosen, frame, hi, tol.distance_mm)
    mouth = HoleEnd(
        _classify_end(faces, mouth_adjacent, chosen, target, mouth_end=True, tol=tol),
        hi,
        tuple(sorted(mouth_adjacent)),
    )
    far_adjacent = _end_edges(faces, chosen, frame, z_far, tol.distance_mm)
    far = HoleEnd(
        _classify_end(faces, far_adjacent, chosen, target, mouth_end=False, tol=tol),
        z_far,
        tuple(sorted(far_adjacent)),
    )
    ends = _Ends(mouth, far)
    if "step" in (mouth.kind, far.kind):
        return _outcome(target, placement, "unsupported", "stepped", candidates, ends)
    if mouth.kind != "opening":
        return _outcome(
            target, placement, "missing", "mouth_not_open", candidates, ends
        )
    through = far.kind == "opening"
    blind = far.kind in ("planar_floor", "conical_floor")
    wants_through = target.feature_type == "through_hole"
    if not (through or blind) or through != wants_through:
        return _outcome(
            target,
            placement,
            "missing",
            "topology_mismatch",
            candidates,
            ends,
            through=through if (through or blind) else None,
        )
    refs = tuple(
        FaceRef(faces.occurrence_path, faces.body_name, faces.body_revision, i)
        for i in sorted(chosen)
    )
    return HoleBinding(
        feature_id=target.feature_id,
        tag=target.tag,
        status="bound",
        reason="bound",
        faces=refs,
        candidates=tuple(sorted(candidates, key=lambda m: m.face_index)),
        through=through,
        mouth_end=mouth,
        far_end=far,
        measured_depth_mm=hi - z_far,
        world_mouth=placement.point(target.mouth),
        world_axis=placement.direction(target.axis),
    )


def _far_floor_offset(
    faces: FaceSet,
    candidates: Sequence[CylinderEvidence],
    frame: _Frame,
    target: HoleTarget,
    tol: Tolerances,
) -> float | None:
    """For a drill-point floor: how far above ``z_min`` the walls may end.

    Engine may measure a blind hole to its cone tip. Then the walls stop
    ``r / tan(half angle)`` above ``z_min`` at a coaxial cone that closes them.
    """
    chosen = {m.face_index for m in candidates}
    z_far = min(m.z_from_mm for m in candidates)
    for index in _end_edges(faces, chosen, frame, z_far, tol.distance_mm):
        face = faces[index]
        if face.surface_type == "cone" and face.half_angle_deg:
            rise = (target.diameter_mm / 2) / math.tan(
                math.radians(face.half_angle_deg)
            )
            if abs(z_far - target.z_min_mm - rise) <= tol.distance_mm:
                return rise
    return None


def bind_holes(
    targets: Iterable[HoleTarget],
    faces: FaceSet,
    *,
    placement: RigidTransform,
    tolerances: Tolerances = Tolerances(),
) -> HoleBindings:
    """Bind each hole and return one outcome per feature.

    Two features that bind the same faces (one hole seen from both sides) both
    keep their binding; the caller decides which feature an action targets.
    """
    return HoleBindings(
        bind_hole(t, faces, placement=placement, tolerances=tolerances) for t in targets
    )
