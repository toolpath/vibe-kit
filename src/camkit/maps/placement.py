"""Where each region lies, from the report's analysis mesh, and which regions
lie nearest a point of the part.

    geometry = region_geometries(mesh, report.regions)
    for hit in nearest_regions(mesh, report.regions, Vec3(12.5, 40.0, 10.0)):
        print(hit.line())

Lengths are mm in the part's coordinates (the mesh's). Pure: no Engine or
Fusion calls. A point is ranked by its exact distance to each region's
triangles, so a split face or a ring, whose centroid lies off the surface,
is still found; the centroid distance is given beside it.

From toolpath/vibe-kit (``engine/region_mesh.py``), typed and on numpy.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

import numpy as np
import numpy.typing as npt

from camkit.engine.mesh import AnalysisMesh
from camkit.engine.records import Region
from camkit.errors import EngineError
from camkit.geometry import Vec3
from camkit.ids import RegionIndex
from camkit.triangles import closest_points

type _F64 = npt.NDArray[np.float64]

TIE_MM = 1e-6
"""Distances this close rank as equal, by region index."""


@dataclass(frozen=True, slots=True)
class RegionGeometry:
    """One region from its mesh triangles.

    ``normal`` is the direction of the area-weighted mean of its triangles'
    normals; ``flatness`` is that mean's length: 1 on a flat region, less on a
    curved one, near 0 on a whole cylinder (``normal`` is then (0, 0, 0)).
    ``lower``/``upper`` bound its triangles."""

    region: RegionIndex
    area_mm2: float
    centroid: Vec3
    normal: Vec3
    flatness: float
    lower: Vec3
    upper: Vec3

    def line(self) -> str:
        def v(p: Vec3) -> str:
            return f"({p.x:.3f}, {p.y:.3f}, {p.z:.3f})"

        return (
            f"region {self.region}: {self.area_mm2:.4g} mm² at {v(self.centroid)}, "
            f"normal {v(self.normal)} flatness {self.flatness:.3f}, box "
            f"{v(self.lower)}-{v(self.upper)}"
        )


@dataclass(frozen=True, slots=True)
class RegionHit:
    """A region near a point: its exact surface distance and its centroid's."""

    region: RegionIndex
    distance_mm: float
    centroid_distance_mm: float
    geometry: RegionGeometry

    def line(self) -> str:
        return (
            f"region {self.region}: {self.distance_mm:.3f} mm from its surface, "
            f"{self.centroid_distance_mm:.3f} mm from its centroid"
        )


def _triangles(mesh: AnalysisMesh) -> _F64:
    out: _F64 = np.asarray(mesh.positions, dtype=float).reshape(-1, 3, 3)
    return out


def _ranges(tri: _F64, regions: Iterable[Region]) -> list[tuple[RegionIndex, int, int]]:
    out: list[tuple[RegionIndex, int, int]] = []
    for r in regions:
        if not 0 <= r.triangle_start <= r.triangle_end <= len(tri):
            raise EngineError(
                "mesh_mismatch",
                f"Region {r.idx} triangles [{r.triangle_start}, {r.triangle_end}) "
                f"fall outside this mesh ({len(tri)} triangles)",
            )
        if r.triangle_end > r.triangle_start:
            out.append((r.idx, r.triangle_start, r.triangle_end))
    return out


def _vec(a: _F64) -> Vec3:
    return Vec3(float(a[0]), float(a[1]), float(a[2]))


def _geometry(region: RegionIndex, t: _F64) -> RegionGeometry | None:
    cross = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])
    doubled = np.linalg.norm(cross, axis=1)
    area = float(doubled.sum()) / 2
    if area <= 0:
        return None
    centroid = (doubled[:, None] * t.mean(axis=1)).sum(axis=0) / (2 * area)
    mean = cross.sum(axis=0) / (2 * area)
    flatness = float(np.linalg.norm(mean))
    normal = mean / flatness if flatness > 1e-9 else np.zeros(3)
    points = t.reshape(-1, 3)
    return RegionGeometry(
        region=region,
        area_mm2=area,
        centroid=_vec(centroid),
        normal=_vec(normal),
        flatness=min(flatness, 1.0),
        lower=_vec(points.min(axis=0)),
        upper=_vec(points.max(axis=0)),
    )


def region_geometries(
    mesh: AnalysisMesh, regions: Iterable[Region]
) -> Mapping[RegionIndex, RegionGeometry]:
    """Each region's geometry, by index. Regions with no triangles (or no
    area) are left out. Raises ``mesh_mismatch`` when a region's triangle
    range is not in ``mesh``."""
    tri = _triangles(mesh)
    out: dict[RegionIndex, RegionGeometry] = {}
    for idx, start, end in _ranges(tri, regions):
        g = _geometry(idx, tri[start:end])
        if g is not None:
            out[idx] = g
    return MappingProxyType(out)


def nearest_regions(
    mesh: AnalysisMesh, regions: Iterable[Region], point: Vec3, *, limit: int = 5
) -> tuple[RegionHit, ...]:
    """The ``limit`` regions whose triangles come nearest ``point``, nearest
    first; equal distances (within ``TIE_MM``) by region index."""
    listed = list(regions)
    geometry = region_geometries(mesh, listed)
    tri = _triangles(mesh)
    ranges = [r for r in _ranges(tri, listed) if r[0] in geometry]
    if not ranges or limit <= 0:
        return ()
    p = np.array(point.as_tuple(), dtype=float)
    which = np.concatenate([np.arange(s, e) for _, s, e in ranges])
    owner = np.concatenate([np.full(e - s, k) for k, (_, s, e) in enumerate(ranges)])
    closest = closest_points(tri[which], np.broadcast_to(p, (len(which), 3)))
    distance = np.linalg.norm(closest - p, axis=1)
    least = np.full(len(ranges), np.inf)
    np.minimum.at(least, owner, distance)
    hits = [
        RegionHit(
            region=idx,
            distance_mm=float(least[k]),
            centroid_distance_mm=geometry[idx].centroid.distance_to(point),
            geometry=geometry[idx],
        )
        for k, (idx, _, _) in enumerate(ranges)
    ]
    hits.sort(key=lambda h: (round(h.distance_mm / TIE_MM), h.region))
    return tuple(hits[:limit])


__all__ = [
    "RegionGeometry",
    "RegionHit",
    "nearest_regions",
    "region_geometries",
]
