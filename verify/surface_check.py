"""The part's surface against the tools swept along their motion: gouges, unmachined surface and
surface left at a roughing pass's stock.

The surface is sampled from the part's mesh, each sample keeping its triangle and so its normal and
its region (the part's `regions[].triangleStart/End`, a half-open range). Each operation's tool is
swept along its densified path; per sample, the least signed distance to the tool says how deep a
tool went into the part there (a gouge, beyond the operation's own stock to leave) or how close it
came, less the stock it leaves there: unmachined where no pass came within the tolerance, left at
roughing stock where only passes leaving stock did. Beside that, each fed tool position's tip and
the rim of its lowest full-radius circle are tested against the part, which catches a pointed or
tilted tool's overrun that the surface reads shallow.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import trimesh
from scipy.spatial import cKDTree

from .motion import OperationMotion
from .tool_shape import NotChecked, tool_shape

SPACING_MM = 0.3
STEP_MM = 0.25
GOUGE_TOL_MM = 0.05
# Must stay below the least non-zero stock to leave (0.127 mm): material a finishing pass left at
# that stock would otherwise read as machined.
UNCUT_TOL_MM = 0.08
# A pass leaving at most this much in a sample's direction finishes it.
FINISH_STOCK_MM = 0.01
# A sample whose normal is within this of the tool axis takes the axial stock to leave, else the
# radial.
AXIAL_WITHIN_DEG = 30.0
# How far from a tool a sample is still measured; farther reads as this far.
REACH_MM = 2.0
# Less unmachined area than this in a region is left out of the headline list, mm².
MIN_AREA_MM2 = 1.0
# How close to the initial stock's faces a sample counts as left bare by the stock.
STOCK_FACE_TOL_MM = 0.01
# Points on the rim tested against the part per fed tool position, beside its tip.
RIM_POINTS = 16
# How much farther than its nearest sample a point's nearest triangle is looked for, and how far
# apart the points along the triangles' edges that find it are, mm.
GAP_MM = 1.0
EDGE_STEP_MM = 0.5
# Samples measured, or tool positions tested, at once, to bound memory.
CHUNK = 20000


@dataclass
class Surface:
    points: np.ndarray  # (m, 3)
    normals: np.ndarray  # (m, 3) unit, outward: each sample's triangle's
    region: np.ndarray  # (m,) region idx, or the triangle where no regions are given
    area: float  # mm², each sample standing for area / m of it
    region_area: dict[int, float]  # every region, sampled or not
    mesh: trimesh.Trimesh
    triangle: np.ndarray  # (m,) each sample's


def sample_surface(mesh: trimesh.Trimesh, regions: list[dict] | None = None, spacing: float = SPACING_MM, seed: int = 0) -> Surface:
    """Area-weighted samples about `spacing` apart, deterministic for a `seed`."""
    count = max(1, int(np.ceil(mesh.area / spacing**2)))
    points, triangle = trimesh.sample.sample_surface(mesh, count, seed=seed)
    if regions:
        ordered = sorted(regions, key=lambda r: r["triangleStart"])
        starts = np.array([r["triangleStart"] for r in ordered])
        idx = np.array([r["idx"] for r in ordered])
        region = idx[np.searchsorted(starts, triangle, side="right") - 1]
        region_area = {r["idx"]: r["area"] for r in regions}
    else:
        region = np.asarray(triangle)
        region_area = {int(t): float(mesh.area_faces[t]) for t in np.unique(triangle)}
    triangle = np.asarray(triangle)
    return Surface(np.asarray(points), np.asarray(mesh.face_normals[triangle]), region, float(mesh.area), region_area, mesh, triangle)


def subdivide(starts: np.ndarray, seg: np.ndarray, step: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Points at most `step` apart along each segment from `starts`, its start included and its
    end not: the points, the segment of each, and how far along it."""
    n = np.maximum(1, np.ceil(np.linalg.norm(seg, axis=1) / step)).astype(int)
    which = np.repeat(np.arange(len(seg)), n)
    t = (np.arange(n.sum()) - np.repeat(np.cumsum(n) - n, n)) / np.repeat(n, n)
    return starts[which] + seg[which] * t[:, None], which, t


def densify(m: OperationMotion, step: float = STEP_MM) -> tuple[np.ndarray, np.ndarray]:
    """Tool positions at most `step` apart along each polyline, and whether each is on a rapid: a
    programmed point only where every move touching it is."""
    points, rapid = [], []
    for p in m.polylines:
        along, which, t = subdivide(p.points[:-1], np.diff(p.points, axis=0), step)
        flag = p.rapid[which].copy()
        # Each segment's first point is a programmed point, also the previous segment's end.
        flag[t == 0] &= np.r_[True, p.rapid[:-1]]
        points += [along, p.points[-1:]]
        rapid += [flag, p.rapid[-1:]]
    if not points:
        return np.zeros((0, 3)), np.zeros(0, dtype=bool)
    return np.concatenate(points), np.concatenate(rapid).astype(bool)


def frame(axis: np.ndarray) -> np.ndarray:
    """Two unit vectors normal to `axis`, then the axis: rows of a rotation into the tool's frame."""
    helper = np.eye(3)[np.argmin(np.abs(axis))]
    u = np.cross(axis, helper)
    u /= np.linalg.norm(u)
    return np.stack([u, np.cross(axis, u), axis])


def sweep(points: np.ndarray, m: OperationMotion, shape, step: float, reach: float) -> dict[str, np.ndarray]:
    """Per sample, the least signed distance to the operation's cutting part on fed and on rapid
    motion, and to its shank; `reach` where none came within it."""
    big = np.full(len(points), reach)
    out = {"fed": big.copy(), "rapid": big.copy(), "shank": big.copy()}
    pos, rapid = densify(m, step)
    if len(pos) == 0:
        return out
    f = frame(m.axis)
    c, s = pos @ f.T, points @ f.T
    near = np.flatnonzero((s[:, 2] > c[:, 2].min() - reach) & (s[:, 2] < c[:, 2].max() + shape.length + reach))
    tree = cKDTree(c[:, :2])
    for lo in range(0, len(near), CHUNK):
        chunk = near[lo : lo + CHUNK]
        pairs = cKDTree(s[chunk, :2]).sparse_distance_matrix(tree, shape.radius + reach, output_type="ndarray")
        i, j, r = pairs["i"], pairs["j"], pairs["v"]
        h = s[chunk[i], 2] - c[j, 2]
        keep = (h > -reach) & (h < shape.length + reach)
        i, j, r, h = i[keep], j[keep], r[keep], h[keep]
        d = shape.distance(r, h)
        on_rapid = rapid[j]
        for key, mask in (("fed", ~on_rapid), ("rapid", on_rapid)):
            np.minimum.at(out[key], chunk[i[mask]], d[mask])
        if shape.shank:
            np.minimum.at(out["shank"], chunk[i], shape.distance(r, h, shank=True))
    return out


class PartSide:
    """How deep points are inside the part. The surface samples' tangent planes pick the points
    that may be (the nearest sample's plane puts them deeper than asked); each of those is then
    measured exactly against the mesh triangles near it: those with a sample, or a point of their
    edges (`EDGE_STEP_MM` apart), within its nearest sample's distance and `GAP_MM` more. Every
    point of a triangle thinner than that gap is that near one of its edge points, and a wider
    one holds samples there. Its sign is that of the nearest triangle facing it most squarely,
    which settles points nearest an edge or a vertex. A point whose nearest sample's plane puts it
    outside, under a concave edge, is missed."""

    def __init__(self, surface: Surface):
        self.surface, self.mesh = surface, surface.mesh
        self.tree = cKDTree(surface.points)
        corners = self.mesh.triangles
        edges, which, _ = subdivide(corners.reshape(-1, 3), (np.roll(corners, -1, axis=1) - corners).reshape(-1, 3), EDGE_STEP_MM)
        self.locator = cKDTree(np.vstack([surface.points, edges]))
        self.located = np.concatenate([surface.triangle, which // 3])
        self.lower, self.upper = surface.points.min(axis=0), surface.points.max(axis=0)

    def depth(self, p: np.ndarray, over: float) -> tuple[np.ndarray, np.ndarray]:
        """Per point, how deep inside the part, and its nearest sample; -inf and -1 where its
        nearest sample's plane puts it no deeper than `over`."""
        s = self.surface
        out, nearest = np.full(len(p), -np.inf), np.full(len(p), -1)
        # A point outside the part by less than `-over` counts where `over` is negative.
        pad = max(0.0, -over)
        inside = np.flatnonzero(np.all((p > self.lower - pad) & (p < self.upper + pad), axis=1))
        if len(inside) == 0:
            return out, nearest
        reach, i = self.tree.query(p[inside], workers=-1)
        keep = np.einsum("ij,ij->i", s.points[i] - p[inside], s.normals[i]) > over
        inside, i, reach = inside[keep], i[keep], reach[keep] + GAP_MM
        if len(inside) == 0:
            return out, nearest
        q = p[inside]
        point, triangle = [], []
        for k, near in enumerate(self.locator.query_ball_point(q, reach, workers=-1)):
            t = np.unique(self.located[near])
            point.append(np.full(len(t), k))
            triangle.append(t)
        point, triangle = np.concatenate(point), np.concatenate(triangle)
        closest = trimesh.triangles.closest_point(self.mesh.triangles[triangle], q[point])
        offset = q[point] - closest
        distance = np.linalg.norm(offset, axis=1)
        least = np.full(len(q), np.inf)
        np.minimum.at(least, point, distance)
        # Among the nearest (several where the closest point is on an edge or a vertex), the one
        # the point faces most squarely says which side it is on.
        facing = np.einsum("ij,ij->i", offset, self.mesh.face_normals[triangle])
        tied = distance <= least[point] + 1e-9
        score = np.where(tied, np.abs(facing), -1.0)
        best = np.full(len(q), -1.0)
        np.maximum.at(best, point, score)
        pick = np.flatnonzero(tied & (score >= best[point]))
        sign = np.zeros(len(q))
        sign[point[pick]] = -np.sign(facing[pick])
        out[inside], nearest[inside] = sign * least, i
        return out, nearest


def tool_points(m: OperationMotion, shape, step: float) -> tuple[np.ndarray, np.ndarray]:
    """The fed tool positions, and the offsets from each of its points tested against the part:
    its tip, then the rim of its lowest full-radius circle."""
    pos, rapid = densify(m, step)
    u, v, axis = frame(m.axis)
    r, h = shape.rim
    a = np.linspace(0, 2 * math.pi, RIM_POINTS, endpoint=False)
    return pos[~rapid], np.vstack([np.zeros(3), h * axis + r * (np.outer(np.cos(a), u) + np.outer(np.sin(a), v))])


def on_stock_faces(points: np.ndarray, box: dict | None, tol: float = STOCK_FACE_TOL_MM) -> np.ndarray:
    """Which samples lie on a face of the initial stock box (`job.json` `initial_stock.box`), where
    the stock leaves the part bare."""
    if box is None:
        return np.zeros(len(points), dtype=bool)
    o, x, z = (np.asarray(box["frame"][k], dtype=float) for k in ("origin", "x_axis", "z_axis"))
    local = (points - o) @ np.stack([x, np.cross(z, x), z]).T
    lower, upper = np.asarray(box["lower"]), np.asarray(box["upper"])
    inside = np.all((local > lower - tol) & (local < upper + tol), axis=1)
    on_face = np.any((np.abs(local - lower) < tol) | (np.abs(local - upper) < tol), axis=1)
    return inside & on_face


def check(
    surface: Surface,
    motions: list[OperationMotion],
    tools: dict[str, dict],
    gouge_tol: float = GOUGE_TOL_MM,
    uncut_tol: float = UNCUT_TOL_MM,
    step: float = STEP_MM,
    reach: float = REACH_MM,
    min_area: float = MIN_AREA_MM2,
    stock_box: dict | None = None,
) -> dict:
    """Per region, the deepest gouge beyond its operation's stock to leave and tolerance, the
    farthest any sample stayed from every pass beyond its stock, and how much only passes leaving
    stock came near; then the gouges, unmachined regions and regions left at roughing stock over
    `gouge_tol` and `uncut_tol`. `tools` is `job.json` `tools`."""
    n = len(surface.points)
    # Deepest per sample: the surface inside a tool, and a tool point inside the part there.
    gouge, point = np.full(n, -np.inf), np.full(n, -np.inf)
    gouge_op, point_op = np.full(n, -1), np.full(n, -1)
    gouge_rapid = np.zeros(n, dtype=bool)
    # How far beyond its stock the nearest pass stayed, and its stock; the nearest finishing pass.
    uncut, near_op, near_stock = np.full(n, reach), np.full(n, -1), np.zeros(n)
    finish = np.full(n, reach)
    shank = np.full(n, -np.inf)
    shank_op = np.full(n, -1)
    not_checked = []
    side = PartSide(surface)
    for k, m in enumerate(motions):
        try:
            shape = tool_shape(tools[m.tool])
        except NotChecked as e:
            not_checked.append({"operation": m.name, "reason": str(e)})
            continue
        d = sweep(surface.points, m, shape, step, reach)
        # The least stock it leaves anywhere, less how far it may stray: deeper is a gouge.
        allowed = min(m.radial_stock, m.axial_stock) - m.tolerance
        for key in ("fed", "rapid"):
            depth = allowed - d[key]
            deeper = depth > gouge
            gouge[deeper], gouge_op[deeper], gouge_rapid[deeper] = depth[deeper], k, key == "rapid"
        fed, offsets = tool_points(m, shape, step)
        for lo in range(0, len(fed), CHUNK):
            # A point `depth` inside the part is `depth + allowed` beyond what it may leave: with
            # stock to leave it gouges before it reaches the surface, and within the tolerance of
            # a finish it does not. Only points that far in are measured.
            depth, at = side.depth((fed[lo : lo + CHUNK, None] + offsets).reshape(-1, 3), gouge_tol - allowed)
            hit = at >= 0
            depth, at = depth[hit] + allowed, at[hit]
            deeper = depth > point[at]
            # The deepest at each sample last, so that it is the one written.
            order = np.argsort(depth[deeper])
            point[at[deeper][order]], point_op[at[deeper][order]] = depth[deeper][order], k
        along = np.abs(surface.normals @ m.axis) >= math.cos(math.radians(AXIAL_WITHIN_DEG))
        stock = np.where(along, m.axial_stock, m.radial_stock)
        near = np.minimum(d["fed"], d["rapid"])
        # Out of reach stays the reach, whatever the stock.
        beyond = np.where(near < reach, near - stock, reach)
        nearer = beyond < uncut
        uncut[nearer], near_op[nearer], near_stock[nearer] = beyond[nearer], k, stock[nearer]
        finish = np.where(stock <= FINISH_STOCK_MM, np.minimum(finish, beyond), finish)
        deeper = -d["shank"] > shank
        shank[deeper], shank_op[deeper] = -d["shank"][deeper], k
    bare = on_stock_faces(surface.points, stock_box)
    unmachined = ~bare & (uncut > uncut_tol)
    rough = ~bare & ~unmachined & (finish > uncut_tol)
    per_sample = surface.area / n

    def name(k: int) -> str | None:
        return motions[k].name if k >= 0 else None

    regions = []
    for idx in np.unique(surface.region):
        s = np.flatnonzero(surface.region == idx)
        by_surface, by_point = s[np.argmax(gouge[s])], s[np.argmax(point[s])]
        # The deeper of the two measures, and which.
        tip = point[by_point] > gouge[by_surface]
        depth, op = (point[by_point], point_op[by_point]) if tip else (gouge[by_surface], gouge_op[by_surface])
        cut = s[~bare[s]]
        rough_s = s[rough[s]]
        row = {
            "region": int(idx),
            "area_mm2": surface.region_area.get(int(idx), len(s) * per_sample),
            "samples": int(len(s)),
            "gouge_depth_mm": round(float(max(depth, 0.0)), 4),
            "gouge_operation": name(int(op)) if depth > gouge_tol else None,
            "gouge_measure": "tool point in part" if tip else "surface in tool",
            "gouge_on_rapid": bool(not tip and gouge_rapid[by_surface]),
            "gouge_fraction": round(float(np.mean(np.maximum(gouge[s], point[s]) > gouge_tol)), 4),
            "uncut_mm": round(float(uncut[cut].max()), 4) if len(cut) else 0.0,
            "uncut_fraction": round(float(np.mean(unmachined[s])), 4),
            "rough_fraction": round(len(rough_s) / len(s), 4),
            "rough_operation": None,
            "rough_stock_mm": 0.0,
            "bare_fraction": round(float(np.mean(bare[s])), 4),
            "shank_depth_mm": round(float(max(shank[s].max(), 0.0)), 4),
            "shank_operation": name(int(shank_op[s[np.argmax(shank[s])]])) if shank[s].max() > gouge_tol else None,
        }
        if len(rough_s):
            # The roughing pass nearest most of what is left, and the most it leaves there.
            ops, counts = np.unique(near_op[rough_s], return_counts=True)
            op = ops[np.argmax(counts)]
            row["rough_operation"] = name(int(op))
            row["rough_stock_mm"] = round(float(near_stock[rough_s][near_op[rough_s] == op].max()), 4)
        regions.append(row)
    for r in regions:
        r["gouge_area_mm2"] = round(r["gouge_fraction"] * r["area_mm2"], 2)
        r["uncut_area_mm2"] = round(r["uncut_fraction"] * r["area_mm2"], 2)
        r["rough_area_mm2"] = round(r["rough_fraction"] * r["area_mm2"], 2)
    gouges = sorted(
        (r for r in regions if r["gouge_depth_mm"] > gouge_tol), key=lambda r: -r["gouge_depth_mm"]
    )

    def listed(key: str) -> tuple[list[dict], int]:
        """The regions with at least `min_area` of `key` area, largest first, and how many have
        less but some."""
        big = sorted((r for r in regions if r[key] >= min_area), key=lambda r: -r[key])
        return big, sum(1 for r in regions if 0 < r[key] < min_area)

    unmachined_rows, small_unmachined = listed("uncut_area_mm2")
    rough_rows, small_rough = listed("rough_area_mm2")
    shank_hits = [r for r in regions if r["shank_depth_mm"] > gouge_tol]
    sampled = {r["region"] for r in regions}
    return {
        "parameters": {
            "gouge_tol_mm": gouge_tol,
            "uncut_tol_mm": uncut_tol,
            "spacing_mm": round(float(np.sqrt(surface.area / n)), 3),
            "step_mm": step,
            "reach_mm": reach,
            "min_area_mm2": min_area,
        },
        "regions": regions,
        "unsampled": sorted(int(r) for r in surface.region_area if int(r) not in sampled),
        "gouges": gouges,
        "unmachined": unmachined_rows,
        "small_unmachined": small_unmachined,
        "left_at_stock": rough_rows,
        "small_left_at_stock": small_rough,
        "shank_hits": shank_hits,
        "not_checked": not_checked,
    }
