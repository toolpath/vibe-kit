"""The part's surface as area-weighted samples of its analysis mesh, each
keeping its triangle, outward normal and region; and exact depths of points
inside the part, measured against the mesh triangles.

Every region with area gets at least ``min_per_region`` samples, so a small
face is never left out of the check for want of a sample (vibe-kit sampled the
whole mesh at once, so small regions could go unsampled).

Ported from toolpath/vibe-kit (``verify/surface_check.py`` ``sample_surface``
and ``PartSide``), typed, without trimesh.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Final

import numpy as np
from scipy.spatial import cKDTree

from camkit.engine.mesh import AnalysisMesh
from camkit.engine.records import Region
from camkit.errors import EngineError

from ._array import F64, I64

SPACING_MM: Final = 0.3
MIN_PER_REGION: Final = 8
GAP_MM: Final = 1.0
"""How much farther than its nearest sample a point's nearest triangle is
looked for."""
EDGE_STEP_MM: Final = 0.5
"""Spacing of the triangle-edge points that find thin triangles."""


@dataclass(frozen=True, slots=True, eq=False)
class Surface:
    """Samples of a part's surface (part mm). ``weight`` is the area each
    sample stands for (mm²); ``region`` the Engine region (or -1 where none
    was given). ``triangles`` (t, 3, 3) and ``normals`` per triangle are the
    mesh, for exact depths."""

    points: F64
    normals: F64
    region: I64
    triangle: I64
    weight: F64
    triangles: F64
    triangle_normals: F64
    spacing: float
    region_area: Mapping[int, float] = field(
        default_factory=lambda: MappingProxyType({})
    )
    region_kind: Mapping[int, str] = field(default_factory=lambda: MappingProxyType({}))
    unsampled: tuple[int, ...] = ()
    """Regions with no triangles (so no samples)."""

    def __len__(self) -> int:
        return len(self.points)

    @property
    def area(self) -> float:
        return float(self.weight.sum())


def _triangles(mesh: AnalysisMesh) -> F64:
    out: F64 = np.asarray(mesh.positions, dtype=float).reshape(-1, 3, 3)
    return out


def _normals(tri: F64) -> tuple[F64, F64]:
    cross = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    norm = np.linalg.norm(cross, axis=1)
    unit: F64 = cross / np.maximum(norm, 1e-300)[:, None]
    area: F64 = norm / 2
    return unit, area


def sample_surface(
    mesh: AnalysisMesh,
    regions: Sequence[Region] | None = None,
    *,
    spacing: float = SPACING_MM,
    min_per_region: int = MIN_PER_REGION,
    seed: int = 0,
) -> Surface:
    """Area-weighted samples about ``spacing`` apart, deterministic per
    ``seed``. With ``regions`` (a report's), each region's triangle range is
    sampled on its own; triangles outside every range are region -1."""
    if spacing <= 0:
        raise ValueError("spacing must be positive")
    tri = _triangles(mesh)
    normals, areas = _normals(tri)
    rng = np.random.default_rng(seed)
    ranges: list[tuple[int, int, int]] = []
    region_area: dict[int, float] = {}
    region_kind: dict[int, str] = {}
    unsampled: list[int] = []
    covered = np.zeros(len(tri), dtype=bool)
    for r in regions or ():
        if not 0 <= r.triangle_start <= r.triangle_end <= len(tri):
            raise EngineError(
                "mesh_mismatch",
                f"Region {r.idx} triangles [{r.triangle_start}, {r.triangle_end}) "
                f"fall outside this mesh ({len(tri)} triangles)",
            )
        region_area[int(r.idx)] = float(r.area_mm2)
        region_kind[int(r.idx)] = r.shape_kind
        if r.triangle_end == r.triangle_start:
            unsampled.append(int(r.idx))
            continue
        ranges.append((int(r.idx), r.triangle_start, r.triangle_end))
        covered[r.triangle_start : r.triangle_end] = True
    rest = np.flatnonzero(~covered)
    points: list[F64] = []
    tri_of: list[I64] = []
    region: list[I64] = []
    weight: list[F64] = []

    def take(idx: int, which: I64) -> None:
        a = areas[which]
        total = float(a.sum())
        if total <= 0:
            unsampled.append(idx)
            return
        n = max(min_per_region, math.ceil(total / spacing**2))
        pick = which[rng.choice(len(which), size=n, p=a / total)]
        u, v = rng.random(n), rng.random(n)
        flip = u + v > 1
        u[flip], v[flip] = 1 - u[flip], 1 - v[flip]
        t = tri[pick]
        points.append(
            t[:, 0]
            + (t[:, 1] - t[:, 0]) * u[:, None]
            + (t[:, 2] - t[:, 0]) * v[:, None]
        )
        tri_of.append(pick.astype(np.int64))
        region.append(np.full(n, idx, dtype=np.int64))
        weight.append(np.full(n, total / n))

    for idx, start, end in ranges:
        take(idx, np.arange(start, end, dtype=np.int64))
    if len(rest):
        take(-1, rest.astype(np.int64))
        region_area.setdefault(-1, float(areas[rest].sum()))
        region_kind.setdefault(-1, "unassigned")
    triangle = np.concatenate(tri_of) if tri_of else np.zeros(0, dtype=np.int64)
    return Surface(
        points=np.concatenate(points) if points else np.zeros((0, 3)),
        normals=normals[triangle],
        region=np.concatenate(region) if region else np.zeros(0, dtype=np.int64),
        triangle=triangle,
        weight=np.concatenate(weight) if weight else np.zeros(0),
        triangles=tri,
        triangle_normals=normals,
        spacing=spacing,
        region_area=MappingProxyType(region_area),
        region_kind=MappingProxyType(region_kind),
        unsampled=tuple(sorted(set(unsampled))),
    )


def closest_points(tri: F64, p: F64) -> F64:
    """The closest point of each triangle ``tri[i]`` (k, 3, 3) to ``p[i]``
    (Ericson, Real-Time Collision Detection 5.1.5), vectorised."""
    a, b, c = tri[:, 0], tri[:, 1], tri[:, 2]
    ab, ac, ap = b - a, c - a, p - a
    d1 = np.einsum("ij,ij->i", ab, ap)
    d2 = np.einsum("ij,ij->i", ac, ap)
    bp = p - b
    d3 = np.einsum("ij,ij->i", ab, bp)
    d4 = np.einsum("ij,ij->i", ac, bp)
    cp = p - c
    d5 = np.einsum("ij,ij->i", ab, cp)
    d6 = np.einsum("ij,ij->i", ac, cp)
    va = d3 * d6 - d5 * d4
    vb = d5 * d2 - d1 * d6
    vc = d1 * d4 - d3 * d2
    denom = va + vb + vc
    safe = np.where(np.abs(denom) < 1e-300, 1.0, denom)
    v = vb / safe
    w = vc / safe
    out: F64 = a + ab * v[:, None] + ac * w[:, None]
    done = np.zeros(len(p), dtype=bool)

    def put(mask: object, value: F64) -> None:
        m = np.asarray(mask, dtype=bool) & ~done
        out[m] = value[m]
        done[m] = True

    put((d1 <= 0) & (d2 <= 0), a)
    put((d3 >= 0) & (d4 <= d3), b)
    with np.errstate(divide="ignore", invalid="ignore"):
        t_ab = np.where(d1 - d3 != 0, d1 / (d1 - d3), 0.0)
        put((vc <= 0) & (d1 >= 0) & (d3 <= 0), a + ab * t_ab[:, None])
        put((d6 >= 0) & (d5 <= d6), c)
        t_ac = np.where(d2 - d6 != 0, d2 / (d2 - d6), 0.0)
        put((vb <= 0) & (d2 >= 0) & (d6 <= 0), a + ac * t_ac[:, None])
        e = (d4 - d3) + (d5 - d6)
        t_bc = np.where(e != 0, (d4 - d3) / e, 0.0)
        put((va <= 0) & (d4 - d3 >= 0) & (d5 - d6 >= 0), b + (c - b) * t_bc[:, None])
    return out


def subdivide(starts: F64, seg: F64, step: float) -> tuple[F64, I64, F64]:
    """Points at most ``step`` apart along each segment from ``starts``, its
    start included and its end not: the points, the segment of each, and how
    far along it (0..1)."""
    n = np.maximum(1, np.ceil(np.linalg.norm(seg, axis=1) / step)).astype(np.int64)
    which = np.repeat(np.arange(len(seg), dtype=np.int64), n)
    t = (np.arange(int(n.sum())) - np.repeat(np.cumsum(n) - n, n)) / np.repeat(n, n)
    out: F64 = starts[which] + seg[which] * t[:, None]
    return out, which, t.astype(np.float64)


class PartSide:
    """How deep points are inside the part.

    The samples' tangent planes pick the points that may be deep enough (the
    nearest sample's plane puts them deeper than asked); each of those is then
    measured exactly against the mesh triangles near it: those holding a
    sample, or a point of their edges (``EDGE_STEP_MM`` apart), within the
    nearest sample's distance plus ``GAP_MM``. The sign is that of the nearest
    triangle facing the point most squarely. A point whose nearest sample's
    plane puts it outside, under a concave edge, is missed.
    """

    def __init__(self, surface: Surface) -> None:
        self.surface = surface
        self.tree = cKDTree(surface.points)
        corners = surface.triangles
        edges, which, _ = subdivide(
            corners.reshape(-1, 3),
            (np.roll(corners, -1, axis=1) - corners).reshape(-1, 3),
            EDGE_STEP_MM,
        )
        self.locator = cKDTree(np.vstack([surface.points, edges]))
        self.located = np.concatenate([surface.triangle, which // 3])
        self.lower = surface.points.min(axis=0)
        self.upper = surface.points.max(axis=0)

    def depth(self, p: F64, over: F64 | float) -> tuple[F64, I64]:
        """Per point, how deep inside the part (negative outside), and its
        nearest sample; -inf and -1 where the nearest sample's plane puts it no
        deeper than ``over`` (per point or one value)."""
        s = self.surface
        out = np.full(len(p), -np.inf)
        nearest = np.full(len(p), -1, dtype=np.int64)
        over_all = np.broadcast_to(np.asarray(over, dtype=float), (len(p),))
        inside = np.flatnonzero(
            np.all((p > self.lower - 1.0) & (p < self.upper + 1.0), axis=1)
        )
        if len(inside) == 0 or len(s.points) == 0:
            return out, nearest
        reach, i = self.tree.query(p[inside], workers=-1)
        plane = np.einsum("ij,ij->i", s.points[i] - p[inside], s.normals[i])
        keep = plane > over_all[inside]
        inside, i, reach = inside[keep], i[keep], reach[keep] + GAP_MM
        if len(inside) == 0:
            return out, nearest
        q = p[inside]
        point_list: list[I64] = []
        tri_list: list[I64] = []
        for k, near in enumerate(self.locator.query_ball_point(q, reach, workers=-1)):
            t = np.unique(self.located[np.asarray(near, dtype=np.int64)])
            point_list.append(np.full(len(t), k, dtype=np.int64))
            tri_list.append(t.astype(np.int64))
        point, triangle = np.concatenate(point_list), np.concatenate(tri_list)
        closest = closest_points(s.triangles[triangle], q[point])
        offset = q[point] - closest
        distance = np.linalg.norm(offset, axis=1)
        least = np.full(len(q), np.inf)
        np.minimum.at(least, point, distance)
        # Among the nearest (several where the closest point is on an edge or a
        # vertex), the one the point faces most squarely gives the side.
        facing = np.einsum("ij,ij->i", offset, s.triangle_normals[triangle])
        tied = distance <= least[point] + 1e-9
        score = np.where(tied, np.abs(facing), -1.0)
        best = np.full(len(q), -1.0)
        np.maximum.at(best, point, score)
        pick = np.flatnonzero(tied & (score >= best[point]))
        sign = np.zeros(len(q))
        sign[point[pick]] = -np.sign(facing[pick])
        out[inside], nearest[inside] = sign * least, i
        return out, nearest


__all__ = [
    "MIN_PER_REGION",
    "SPACING_MM",
    "PartSide",
    "Surface",
    "closest_points",
    "sample_surface",
    "subdivide",
]
