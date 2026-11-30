"""The part's surface against the tools swept along their motion: gouges and unmachined surface.

The surface is sampled from the part's mesh, each sample keeping its triangle and so its region
(the part's `regions[].triangleStart/End`, a half-open range). Each operation's tool is swept along
its densified path; per sample, the least signed distance to the tool over the whole job says how
deep a tool went into the part there (a gouge, beyond the operation's own stock to leave) or how
close any tool came (unmachined where none came within the tolerance).
"""

from dataclasses import dataclass

import numpy as np
import trimesh
from scipy.spatial import cKDTree

from .motion import OperationMotion
from .tool_shape import NotChecked, tool_shape

SPACING_MM = 0.3
STEP_MM = 0.25
GOUGE_TOL_MM = 0.05
UNCUT_TOL_MM = 0.15
# How far from a tool a sample is still measured; farther reads as this far.
REACH_MM = 2.0
# Less unmachined area than this in a region is left out of the list, mm².
MIN_AREA_MM2 = 1.0
# How close to the initial stock's faces a sample counts as left bare by the stock.
STOCK_FACE_TOL_MM = 0.01
# Samples measured at once, to bound memory.
CHUNK = 20000


@dataclass
class Surface:
    points: np.ndarray  # (m, 3)
    region: np.ndarray  # (m,) region idx, or the triangle where no regions are given
    area: float  # mm², each sample standing for area / m of it
    region_area: dict[int, float]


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
        region_area = {int(t): float(a) for t, a in enumerate(mesh.area_faces)}
    return Surface(np.asarray(points), region, float(mesh.area), region_area)


def densify(m: OperationMotion, step: float = STEP_MM) -> tuple[np.ndarray, np.ndarray]:
    """Tool positions at most `step` apart along each polyline, and whether each is on a rapid."""
    points, rapid = [], []
    for p in m.polylines:
        seg = np.diff(p.points, axis=0)
        n = np.maximum(1, np.ceil(np.linalg.norm(seg, axis=1) / step)).astype(int)
        which = np.repeat(np.arange(len(seg)), n)
        t = (np.arange(n.sum()) - np.repeat(np.cumsum(n) - n, n)) / np.repeat(n, n)
        points += [p.points[which] + seg[which] * t[:, None], p.points[-1:]]
        rapid += [p.rapid[which], p.rapid[-1:]]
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
    """Per region, the deepest gouge beyond its operation's stock to leave and tolerance, and the
    farthest any sample stayed from every tool; then the gouges and unmachined regions over
    `gouge_tol` and `uncut_tol`. `tools` is `job.json` `tools`."""
    n = len(surface.points)
    gouge = np.full(n, -np.inf)
    gouge_op = np.full(n, -1)
    gouge_rapid = np.zeros(n, dtype=bool)
    uncut = np.full(n, reach)
    shank = np.full(n, -np.inf)
    shank_op = np.full(n, -1)
    not_checked = []
    for k, m in enumerate(motions):
        try:
            shape = tool_shape(tools[m.tool])
        except NotChecked as e:
            not_checked.append({"operation": m.name, "reason": str(e)})
            continue
        d = sweep(surface.points, m, shape, step, reach)
        # The least stock it leaves anywhere, less how far it may stray: deeper is a gouge.
        stock = min(m.radial_stock, m.axial_stock) - m.tolerance
        for key in ("fed", "rapid"):
            depth = stock - d[key]
            deeper = depth > gouge
            gouge[deeper], gouge_op[deeper], gouge_rapid[deeper] = depth[deeper], k, key == "rapid"
        uncut = np.minimum(uncut, np.minimum(d["fed"], d["rapid"]))
        deeper = -d["shank"] > shank
        shank[deeper], shank_op[deeper] = -d["shank"][deeper], k
    bare = on_stock_faces(surface.points, stock_box)
    per_sample = surface.area / n

    def name(k: int) -> str | None:
        return motions[k].name if k >= 0 else None

    regions = []
    for idx in np.unique(surface.region):
        s = np.flatnonzero(surface.region == idx)
        worst = s[np.argmax(gouge[s])]
        cut = s[~bare[s]]
        uncut_s = cut[uncut[cut] > uncut_tol]
        regions.append(
            {
                "region": int(idx),
                "area_mm2": surface.region_area.get(int(idx), len(s) * per_sample),
                "samples": int(len(s)),
                "gouge_depth_mm": round(float(max(gouge[worst], 0.0)), 4),
                "gouge_operation": name(int(gouge_op[worst])) if gouge[worst] > gouge_tol else None,
                "gouge_on_rapid": bool(gouge_rapid[worst]),
                "gouge_fraction": round(float(np.mean(gouge[s] > gouge_tol)), 4),
                "uncut_mm": round(float(uncut[cut].max()), 4) if len(cut) else 0.0,
                "uncut_fraction": round(len(uncut_s) / len(s), 4),
                "bare_fraction": round(float(np.mean(bare[s])), 4),
                "shank_depth_mm": round(float(max(shank[s].max(), 0.0)), 4),
                "shank_operation": name(int(shank_op[s[np.argmax(shank[s])]])) if shank[s].max() > gouge_tol else None,
            }
        )
    for r in regions:
        r["gouge_area_mm2"] = round(r["gouge_fraction"] * r["area_mm2"], 2)
        r["uncut_area_mm2"] = round(r["uncut_fraction"] * r["area_mm2"], 2)
    gouges = sorted(
        (r for r in regions if r["gouge_depth_mm"] > gouge_tol), key=lambda r: -r["gouge_depth_mm"]
    )
    unmachined = sorted(
        (r for r in regions if r["uncut_area_mm2"] >= min_area), key=lambda r: -r["uncut_area_mm2"]
    )
    shank_hits = [r for r in regions if r["shank_depth_mm"] > gouge_tol]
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
        "gouges": gouges,
        "unmachined": unmachined,
        "shank_hits": shank_hits,
        "not_checked": not_checked,
    }
