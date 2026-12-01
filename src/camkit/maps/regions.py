"""Region -> Fusion face matching from analysis-mesh samples (interim).

The Engine names no B-rep face for a region. Until it returns one
(``Region.sourceFace``, see the Engine requests), each region's triangles are
sampled (area-weighted, bounded), the samples are probed against the Fusion
body, and the faces they land on are voted. Every match is checked against
the region's ``shapeKind``, the face area and the ``splitOrigin`` groups.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

from camkit.engine import Records, Region, Report
from camkit.engine.mesh import AnalysisMesh, triangle_area
from camkit.fusion.probe import ProbeHit
from camkit.fusion.records import Face, FaceSet
from camkit.geometry import Vec3
from camkit.ids import RegionIndex

from .evidence import Confidence, Evidence, Link, LinkMap, Method, cap, rank

SAMPLES_PER_REGION = 24
"""Samples per region at most (every triangle's centroid when it has fewer)."""
MAX_SAMPLES = 8000
"""Samples per part at most; regions get fewer (at least 3) above this."""
ON_FACE_MM = 0.1
"""A sample farther than this from its nearest face weakens the match (mesh
chord error on curved faces stays well under it on Engine meshes)."""
SINGLE_FACE_FRACTION = 0.98
MAJORITY_FRACTION = 0.8
AMBIGUOUS_FRACTION = 0.2
"""A second face holding this share of a region's area makes it ambiguous."""
MATCHED_FRACTION = 0.5
"""Below this share of a region's area on any face the region is unmatched."""
AREA_TOLERANCE = 0.02
"""Relative area agreement of a face and its regions (meshed areas of curved
faces and circular boundaries read slightly off the exact face area)."""

SHAPE_SURFACES: Mapping[str, frozenset[str]] = {
    "Plane": frozenset({"plane"}),
    "Cylinder": frozenset({"cylinder", "elliptical_cylinder"}),
    "Cone": frozenset({"cone", "elliptical_cone"}),
    "Sphere": frozenset({"sphere"}),
    "Torus": frozenset({"torus"}),
    "Freeform": frozenset({"nurbs"}),
}
"""Engine ``shapeKind`` -> Fusion surface types it agrees with. A kind the
Engine adds later is not checked."""


@dataclass(frozen=True, slots=True)
class RegionSample:
    """A point on a region's mesh (part space, mm) standing for ``weight_mm2``."""

    region: RegionIndex
    point: Vec3
    weight_mm2: float


def _centroid(t: tuple[Vec3, Vec3, Vec3]) -> Vec3:
    return (t[0] + t[1] + t[2]).scaled(1.0 / 3.0)


def sample_regions(
    report: Report,
    mesh: AnalysisMesh,
    *,
    per_region: int = SAMPLES_PER_REGION,
    max_total: int = MAX_SAMPLES,
) -> tuple[RegionSample, ...]:
    """Area-weighted, deterministic samples of every region's triangles.

    A region with at most ``per_region`` triangles gives each centroid; a
    larger one gives ``per_region`` centroids picked at even steps of its
    cumulative area. Raises ``mesh_mismatch`` for another report's mesh.
    """
    mesh.check(report)
    regions = list(report.regions)
    budget = per_region
    if regions and per_region * len(regions) > max_total:
        budget = max(3, max_total // len(regions))
    out: list[RegionSample] = []
    for region in regions:
        tris = [(t, triangle_area(t)) for t in mesh.triangles(region)]
        tris = [(t, a) for t, a in tris if a > 0.0]
        total = sum(a for _, a in tris)
        if not tris or total <= 0.0:
            continue
        if len(tris) <= budget:
            out += [RegionSample(region.idx, _centroid(t), a) for t, a in tris]
            continue
        step = total / budget
        picked: dict[int, float] = {}
        cumulative, i = 0.0, 0
        for k in range(budget):
            target = (k + 0.5) * step
            while i < len(tris) - 1 and cumulative + tris[i][1] < target:
                cumulative += tris[i][1]
                i += 1
            picked[i] = picked.get(i, 0.0) + step
        out += [
            RegionSample(region.idx, _centroid(tris[j][0]), w)
            for j, w in picked.items()
        ]
    return tuple(out)


@dataclass(frozen=True, slots=True)
class FaceVote:
    """How much of a region's sampled area landed on one face."""

    face_index: int
    fraction: float
    samples: int
    max_distance_mm: float
    mean_distance_mm: float


@dataclass(frozen=True, slots=True)
class RegionMatch:
    """A region's face votes, the faces it is linked to and how sure that is."""

    region: RegionIndex
    shape_kind: str
    area_mm2: float
    split_origin: int
    samples: int
    votes: tuple[FaceVote, ...]
    unmatched_fraction: float
    confidence: Confidence
    method: Method
    faces: tuple[int, ...]
    """The linked faces: one normally, several when ambiguous, none when
    unmatched."""
    notes: tuple[str, ...] = ()

    @property
    def face(self) -> int | None:
        """The single linked face, or None (ambiguous or unmatched)."""
        return self.faces[0] if len(self.faces) == 1 else None

    def line(self) -> str:
        votes = ", ".join(
            f"{v.face_index}:{v.fraction:.0%}@{v.max_distance_mm:.2g}mm"
            for v in self.votes[:3]
        )
        notes = f" ({'; '.join(self.notes)})" if self.notes else ""
        return (
            f"region {self.region} {self.shape_kind} -> faces "
            f"{list(self.faces) or '-'} {self.confidence} [{votes or 'no samples'}]"
            f"{notes}"
        )


class RegionMatches(Records[RegionIndex, RegionMatch]):
    """Per-region match detail, by region index."""

    def __init__(self, items: Iterable[RegionMatch]) -> None:
        super().__init__(items, key=lambda m: m.region, label="region match")

    def links(self) -> LinkMap[RegionIndex, int]:
        return LinkMap(
            (Link(m.region, f, (_evidence(m, f),)) for m in self for f in m.faces),
            label="region -> face",
            sources=(m.region for m in self),
        )


def _evidence(m: RegionMatch, face: int) -> Evidence:
    vote = next((v for v in m.votes if v.face_index == face), None)
    measures: dict[str, float] = {"samples": float(m.samples)}
    if vote is not None:
        measures.update(
            fraction=vote.fraction,
            max_distance_mm=vote.max_distance_mm,
            mean_distance_mm=vote.mean_distance_mm,
        )
    return Evidence.of(m.method, m.confidence, "; ".join(m.notes), **measures)


def shape_agrees(shape_kind: str, surface_type: str) -> bool | None:
    """True/False when the kind is known, None when it is not."""
    allowed = SHAPE_SURFACES.get(shape_kind)
    return None if allowed is None else surface_type in allowed


def match_regions(
    report: Report,
    samples: Sequence[RegionSample],
    hits: Sequence[ProbeHit],
    faces: FaceSet,
    *,
    method: Method = "mesh_probe",
    ceiling: Confidence = "high",
) -> RegionMatches:
    """Vote each region's samples onto faces and check the result.

    ``hits[i]`` answers ``samples[i]``. ``ceiling`` bounds every confidence
    (``high`` for Fusion's own closest-point probe; the analytic probe passes
    ``medium``). ``exact`` is reserved for a face the Engine names itself.
    """
    if len(samples) != len(hits):
        raise ValueError(f"{len(hits)} hits for {len(samples)} samples")
    by_region: dict[RegionIndex, list[tuple[RegionSample, ProbeHit]]] = {}
    for s, h in zip(samples, hits, strict=True):
        by_region.setdefault(s.region, []).append((s, h))
    first: list[RegionMatch] = []
    for region in report.regions:
        first.append(
            _match_one(region, by_region.get(region.idx, []), faces, method, ceiling)
        )
    return RegionMatches(_cross_check(first, faces))


def _match_one(
    region: Region,
    pairs: Sequence[tuple[RegionSample, ProbeHit]],
    faces: FaceSet,
    method: Method,
    ceiling: Confidence,
) -> RegionMatch:
    total = sum(s.weight_mm2 for s, _ in pairs)
    weight: dict[int, float] = {}
    count: dict[int, int] = {}
    dmax: dict[int, float] = {}
    dsum: dict[int, float] = {}
    unmatched = 0.0
    for s, h in pairs:
        if h.face_index is None or h.distance_mm is None:
            unmatched += s.weight_mm2
            continue
        f = h.face_index
        weight[f] = weight.get(f, 0.0) + s.weight_mm2
        count[f] = count.get(f, 0) + 1
        dmax[f] = max(dmax.get(f, 0.0), h.distance_mm)
        dsum[f] = dsum.get(f, 0.0) + h.distance_mm * s.weight_mm2
    votes = tuple(
        sorted(
            (
                FaceVote(f, w / total, count[f], dmax[f], dsum[f] / w if w else 0.0)
                for f, w in weight.items()
            ),
            key=lambda v: (-v.fraction, v.face_index),
        )
    )
    base = RegionMatch(
        region=region.idx,
        shape_kind=region.shape_kind,
        area_mm2=region.area_mm2,
        split_origin=region.split_origin,
        samples=len(pairs),
        votes=votes,
        unmatched_fraction=unmatched / total if total else 1.0,
        confidence="none",
        method=method,
        faces=(),
    )
    if not pairs or total <= 0.0:
        return replace(base, notes=("the region has no mesh triangles",))
    if 1.0 - base.unmatched_fraction < MATCHED_FRACTION or not votes:
        return replace(base, notes=("most samples are on no face of the body",))
    top = votes[0]
    rivals = [v for v in votes[1:] if v.fraction >= AMBIGUOUS_FRACTION]
    notes: list[str] = []
    confidence: Confidence
    linked: tuple[int, ...]
    if rivals:
        linked = (top.face_index, *(v.face_index for v in rivals))
        notes.append(
            f"samples split across faces {list(linked)}: Fusion may split a face "
            "the Engine keeps whole, or the geometry differs"
        )
        return replace(base, confidence="ambiguous", faces=linked, notes=tuple(notes))
    linked = (top.face_index,)
    if top.fraction >= SINGLE_FACE_FRACTION:
        confidence = "high"
    elif top.fraction >= MAJORITY_FRACTION:
        confidence = "medium"
        notes.append(f"{1 - top.fraction:.0%} of samples fell on other faces")
    else:
        confidence = "low"
        notes.append(f"only {top.fraction:.0%} of samples on the face")
    if top.max_distance_mm > ON_FACE_MM:
        confidence = cap(confidence, "medium")
        notes.append(f"samples up to {top.max_distance_mm:.3g} mm off the face")
    face = _face(faces, top.face_index)
    agrees = (
        None if face is None else shape_agrees(region.shape_kind, face.surface_type)
    )
    if face is None:
        # The probe named a face this face set lacks (another revision's):
        # neither its shape nor its area can be checked.
        confidence = cap(confidence, "low")
        notes.append(f"face {top.face_index} is not in the face set")
    elif agrees is False:
        confidence = cap(confidence, "low")
        notes.append(f"shape {region.shape_kind} but the face is a {face.surface_type}")
    return replace(
        base, confidence=cap(confidence, ceiling), faces=linked, notes=tuple(notes)
    )


def _face(faces: FaceSet, index: int) -> Face | None:
    try:
        return faces[index]
    except KeyError:
        return None


def _cross_check(matches: list[RegionMatch], faces: FaceSet) -> list[RegionMatch]:
    """Face area against its regions' areas; one face per ``splitOrigin``."""
    on_face: dict[int, list[RegionMatch]] = {}
    for m in matches:
        if m.face is not None:
            on_face.setdefault(m.face, []).append(m)
    by_origin: dict[int, set[int]] = {}
    for m in matches:
        if m.face is not None:
            by_origin.setdefault(m.split_origin, set()).add(m.face)
    extra: dict[RegionIndex, list[str]] = {}
    weak: set[RegionIndex] = set()
    for face_index, group in on_face.items():
        try:
            face = faces[face_index]
        except KeyError:
            continue
        summed = sum(m.area_mm2 for m in group)
        error = (summed - face.area_mm2) / face.area_mm2 if face.area_mm2 else math.inf
        origins = {m.split_origin for m in group}
        for m in group:
            if len(group) > 1:
                extra.setdefault(m.region, []).append(
                    f"face {face_index} holds {len(group)} regions"
                    + (
                        f" split from one face (splitOrigin {m.split_origin})"
                        if len(origins) == 1
                        else f" of {len(origins)} splitOrigins"
                    )
                )
            if len(origins) > 1:
                weak.add(m.region)
            if abs(error) > AREA_TOLERANCE:
                weak.add(m.region)
                extra.setdefault(m.region, []).append(
                    f"regions on face {face_index} sum to {summed:.4g} mm², the face "
                    f"is {face.area_mm2:.4g} mm² ({error:+.1%})"
                )
    for origin, targets in by_origin.items():
        if len(targets) > 1:
            for m in matches:
                if m.split_origin == origin and m.face is not None:
                    weak.add(m.region)
                    extra.setdefault(m.region, []).append(
                        f"splitOrigin {origin} spans faces {sorted(targets)}"
                    )
    out = []
    for m in matches:
        notes = (*m.notes, *extra.get(m.region, ()))
        confidence = m.confidence
        if m.region in weak and rank(confidence) < rank("ambiguous"):
            confidence = cap(confidence, "medium")
        out.append(replace(m, notes=notes, confidence=confidence))
    return out


__all__ = [
    "AREA_TOLERANCE",
    "MAX_SAMPLES",
    "ON_FACE_MM",
    "SAMPLES_PER_REGION",
    "SHAPE_SURFACES",
    "FaceVote",
    "RegionMatch",
    "RegionMatches",
    "RegionSample",
    "match_regions",
    "sample_regions",
    "shape_agrees",
]
