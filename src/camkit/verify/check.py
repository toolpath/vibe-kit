"""The part's surface against every operation's tool swept along its motion.

Per surface sample and operation, the least signed distance from the sample to
the tool's cutting part, shank and holder, separately for each move kind. From
those, per sample:

- **gouge**: how far the tool went deeper than the operation's own stock to
  leave *at that surface* (its axial stock on faces facing the tool axis, its
  radial stock on walls, the ellipse between), less its tolerance; and, as a
  second measure, how deep each fed position's tip and lowest full-radius rim
  went inside the part past that allowance (catches a pointed or tilted
  tool's overrun the surface samples read shallow);
- **uncut**: how far beyond its stock the nearest *cutting* move (feed or
  plunge) stayed; rapids and leads never count as machining;
- **left at stock**: reached only by passes that leave stock there;
- **shank / holder contact** on fed moves, and **rapid collision**: any part of
  the tool inside the part on a rapid.

Samples on the initial stock box's faces are bare stock and need no machining.
Distances are measured out to ``reach_mm``; farther reads as that far.

Ported from toolpath/vibe-kit (``verify/surface_check.py``), typed; the
per-surface allowance, move kinds, holder, rapid collisions and the tip
measure's allowance sign are fixes (see ``camkit.verify`` docs).
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Final, Literal

import numpy as np
from scipy.spatial import cKDTree

from camkit.cam_export.records import MillingTool, StockBox

from ._array import F64, I64, Bool
from .motion import (
    CUTTING_CODES,
    FEED,
    LEAD,
    MOVE_KINDS,
    PLUNGE,
    RAPID,
    MoveKind,
    OperationMotion,
    Path,
)
from .surface import PartSide, Surface
from .tool_shape import NotChecked, Part, ToolShape, tool_shape

CHUNK: Final = 20000
_RANK: Final = {RAPID: 0, LEAD: 1, FEED: 2, PLUNGE: 2}
"""Which move a programmed point shared by two moves belongs to."""

type Measure = Literal["surface in tool", "tool point in part"]


@dataclass(frozen=True, slots=True)
class CheckParameters:
    """Thresholds and sampling of one check (mm, mm²)."""

    gouge_tol_mm: float = 0.05
    uncut_tol_mm: float = 0.08
    """Must stay below the least non-zero stock to leave (0.127 mm on plate
    A), or material a pass left at that stock reads as machined."""
    step_mm: float = 0.25
    rapid_step_mm: float = 0.5
    reach_mm: float = 2.0
    finish_stock_mm: float = 0.01
    stock_face_tol_mm: float = 0.01
    rim_points: int = 16
    min_area_mm2: float = 1.0
    """Less area than this in a region is counted, not listed."""


@dataclass(frozen=True, slots=True)
class RegionResult:
    """One region's measures over every checked operation (index into the
    motions given to :func:`check`; None for none)."""

    region: int
    shape: str
    area_mm2: float
    samples: int
    bare_fraction: float
    gouge_mm: float
    """Deepest past the operation's stock to leave there and its tolerance."""
    gouge_into_part_mm: float
    """Deepest past the part's own surface (less tolerance)."""
    gouge_area_mm2: float
    gouge_operation: int | None
    gouge_measure: Measure
    gouge_move: MoveKind | None
    uncut_mm: float
    uncut_area_mm2: float
    uncut_operation: int | None
    rough_area_mm2: float
    rough_operation: int | None
    rough_stock_mm: float
    shank_mm: float
    shank_clearance_mm: float
    shank_operation: int | None
    holder_mm: float
    holder_clearance_mm: float
    holder_operation: int | None
    rapid_mm: float
    rapid_area_mm2: float
    rapid_operation: int | None


@dataclass(frozen=True, slots=True)
class SkippedOperation:
    operation: int
    reason: str


@dataclass(frozen=True, slots=True)
class SurfaceCheck:
    """A check's region rows, the operations it could not check, its
    parameters and the sampling it ran at."""

    parameters: CheckParameters
    regions: tuple[RegionResult, ...]
    unsampled: tuple[int, ...]
    skipped: tuple[SkippedOperation, ...]
    samples: int
    spacing_mm: float
    seconds: float
    assumed_shanks: tuple[int, ...] = ()
    no_holders: tuple[int, ...] = ()
    """Checked motions whose tool states no holder: no holder contact is
    measured for them."""

    def region(self, idx: int) -> RegionResult | None:
        return next((r for r in self.regions if r.region == idx), None)


# --------------------------------------------------------------- geometry


def frame(axis: F64) -> F64:
    """Rows: two unit vectors normal to ``axis``, then the axis."""
    helper = np.eye(3)[int(np.argmin(np.abs(axis)))]
    u = np.cross(axis, helper)
    u /= np.linalg.norm(u)
    out: F64 = np.stack([u, np.cross(axis, u), axis])
    return out


def densify(path: Path, step: float, rapid_step: float) -> tuple[F64, I64]:
    """Tool positions at most ``step`` apart (``rapid_step`` on rapids) along
    a path, each with its move's kind; a programmed point between two moves
    takes the one closer to cutting (feed/plunge, then lead, then rapid)."""
    seg = np.diff(path.points, axis=0)
    if len(seg) == 0:
        return path.points.copy(), np.zeros(len(path.points), dtype=np.int64)
    steps = np.where(path.kinds == RAPID, rapid_step, step)
    n = np.maximum(1, np.ceil(np.linalg.norm(seg, axis=1) / steps)).astype(np.int64)
    which = np.repeat(np.arange(len(seg), dtype=np.int64), n)
    t = (np.arange(int(n.sum())) - np.repeat(np.cumsum(n) - n, n)) / np.repeat(n, n)
    pos = path.points[:-1][which] + seg[which] * t[:, None]
    kind = path.kinds[which].copy()
    starts = np.flatnonzero(t == 0)
    seg_of = which[starts]
    prev = np.where(
        seg_of > 0, path.kinds[np.maximum(seg_of - 1, 0)], path.kinds[seg_of]
    )
    rank = np.vectorize(_RANK.__getitem__, otypes=[np.int64])
    better = rank(prev) > rank(kind[starts])
    kind[starts[better]] = prev[better]
    out_pos: F64 = np.vstack([pos, path.points[-1:]])
    out_kind: I64 = np.concatenate([kind, path.kinds[-1:]]).astype(np.int64)
    return out_pos, out_kind


def on_stock_faces(points: F64, box: StockBox | None, tol: float) -> Bool:
    """Samples on a face of the initial stock box, which the stock leaves bare."""
    if box is None:
        return np.zeros(len(points), dtype=bool)
    o = np.array(box.frame.origin.as_tuple())
    x = np.array(box.frame.x_axis.as_tuple())
    z = np.array(box.frame.z_axis.as_tuple())
    local = (points - o) @ np.stack([x, np.cross(z, x), z]).T
    lower, upper = np.array(box.lower.as_tuple()), np.array(box.upper.as_tuple())
    inside = np.all((local > lower - tol) & (local < upper + tol), axis=1)
    face = np.any((np.abs(local - lower) < tol) | (np.abs(local - upper) < tol), axis=1)
    out: Bool = inside & face
    return out


def allowance(normals: F64, axis: F64, axial: float, radial: float) -> F64:
    """The stock a pass leaves on a surface of each normal: ``axial`` facing
    the tool axis, ``radial`` on a wall, between them the support distance of
    the ellipse with those half-axes."""
    c = np.abs(normals @ axis)
    s2 = np.clip(1.0 - c * c, 0.0, 1.0)
    out: F64 = np.sqrt((axial * c) ** 2 + radial * radial * s2)
    return out


# ------------------------------------------------------------------ sweep


_PARTS: Final[tuple[Part, ...]] = ("cutting", "shank", "holder")


def _sweep_part(
    out: F64,
    samples: F64,
    pos: F64,
    kind: I64,
    shape: ToolShape,
    part: Part,
    reach: float,
) -> None:
    """Lower ``out[k, i]`` (per move code k, sample i) to the signed distance
    from sample i to ``part`` at positions of kind k. Samples and positions
    are in the tool frame (z along the axis)."""
    if not shape.pieces(part) or len(pos) == 0 or len(samples) == 0:
        return
    radius, h0, h1 = shape.extent(part)
    smin, smax = float(samples[:, 2].min()), float(samples[:, 2].max())
    keep = (pos[:, 2] + h0 - reach < smax) & (pos[:, 2] + h1 + reach > smin)
    if not keep.any():
        return
    pos, kind = pos[keep], kind[keep]
    near = np.flatnonzero(
        (samples[:, 2] > pos[:, 2].min() + h0 - reach)
        & (samples[:, 2] < pos[:, 2].max() + h1 + reach)
    )
    tree = cKDTree(pos[:, :2])
    for lo in range(0, len(near), CHUNK):
        chunk = near[lo : lo + CHUNK]
        pairs = cKDTree(samples[chunk, :2]).sparse_distance_matrix(
            tree, radius + reach, output_type="ndarray"
        )
        i, j, r = pairs["i"], pairs["j"], pairs["v"]
        h = samples[chunk[i], 2] - pos[j, 2]
        ok = (h > h0 - reach) & (h < h1 + reach)
        i, j, r, h = i[ok], j[ok], r[ok], h[ok]
        if len(i) == 0:
            continue
        d = shape.distance(r.astype(np.float64), h.astype(np.float64), part)
        for code in range(len(MOVE_KINDS)):
            m = kind[j] == code
            if m.any():
                np.minimum.at(out[code], chunk[i[m]], d[m])


def sweep(
    surface: Surface, motion: OperationMotion, shape: ToolShape, p: CheckParameters
) -> dict[Part, F64]:
    """Per tool part, (4, m) least signed distances to each sample by move
    kind (``MOVE_KINDS`` order), ``reach`` where none came within it."""
    m = len(surface.points)
    out: dict[Part, F64] = {k: np.full((4, m), p.reach_mm) for k in _PARTS}
    groups: dict[tuple[float, ...], list[tuple[F64, I64]]] = {}
    for path in motion.paths:
        key = tuple(np.round(path.axis, 9).tolist())
        groups.setdefault(key, []).append(densify(path, p.step_mm, p.rapid_step_mm))
    for key, chunks in groups.items():
        f = frame(np.array(key))
        pos = np.vstack([c[0] for c in chunks]) @ f.T
        kind = np.concatenate([c[1] for c in chunks])
        s = surface.points @ f.T
        for part in _PARTS:
            _sweep_part(out[part], s, pos, kind, shape, part, p.reach_mm)
    return out


def _fed_points(
    motion: OperationMotion, shape: ToolShape, p: CheckParameters
) -> list[F64]:
    """Per axis, every fed position's tip and lowest full-radius rim points."""
    out: list[F64] = []
    for path in motion.paths:
        pos, kind = densify(path, p.step_mm, p.rapid_step_mm)
        fed = pos[kind != RAPID]
        if len(fed) == 0:
            continue
        u, v, axis = frame(path.axis)
        r, h = shape.rim
        a = np.linspace(0, 2 * math.pi, p.rim_points, endpoint=False)
        offsets = np.vstack(
            [
                np.zeros(3),
                h * axis + r * (np.outer(np.cos(a), u) + np.outer(np.sin(a), v)),
            ]
        )
        out.append((fed[:, None] + offsets).reshape(-1, 3))
    return out


# ------------------------------------------------------------------ check


def check(
    surface: Surface,
    motions: tuple[OperationMotion, ...] | list[OperationMotion],
    tools: dict[str, MillingTool],
    *,
    stock_box: StockBox | None = None,
    parameters: CheckParameters | None = None,
) -> SurfaceCheck:
    """Measure every motion against the surface; one row per region.

    ``tools`` maps a motion's ``tool`` to its export tool. An operation with no
    profile for its tool, or no tool, is skipped with the reason."""
    p = parameters or CheckParameters()
    started = time.monotonic()
    n = len(surface.points)
    inf = np.full(n, -np.inf)
    gouge, gouge_op, gouge_kind = inf.copy(), np.full(n, -1), np.full(n, -1)
    into = inf.copy()
    point, point_op = inf.copy(), np.full(n, -1)
    uncut = np.full(n, p.reach_mm)
    near_op, near_stock = np.full(n, -1), np.zeros(n)
    finish = np.full(n, p.reach_mm)
    shank, shank_op, shank_near = inf.copy(), np.full(n, -1), np.full(n, p.reach_mm)
    holder, holder_op, holder_near = inf.copy(), np.full(n, -1), np.full(n, p.reach_mm)
    rapid, rapid_op = inf.copy(), np.full(n, -1)
    skipped: list[SkippedOperation] = []
    assumed: list[int] = []
    no_holder: list[int] = []
    side = PartSide(surface) if n else None
    for k, motion in enumerate(motions):
        tool = tools.get(motion.tool)
        if tool is None:
            skipped.append(SkippedOperation(k, f"no tool {motion.tool} to model"))
            continue
        try:
            shape = tool_shape(tool)
        except NotChecked as e:
            skipped.append(SkippedOperation(k, str(e)))
            continue
        if not motion.paths:
            skipped.append(SkippedOperation(k, "no motion"))
            continue
        if shape.shank_assumed:
            assumed.append(k)
        if not shape.pieces("holder"):
            no_holder.append(k)
        axis = motion.paths[0].axis
        d = sweep(surface, motion, shape, p)
        a = allowance(surface.normals, axis, motion.axial_stock, motion.radial_stock)
        cut, sh, ho = d["cutting"], d["shank"], d["holder"]
        fed_codes = [c for c in range(4) if c != RAPID]
        fed = cut[fed_codes].min(axis=0)
        fed_kind = np.array(fed_codes)[cut[fed_codes].argmin(axis=0)]
        depth = a - motion.tolerance - fed
        deeper = depth > gouge
        gouge[deeper], gouge_op[deeper], gouge_kind[deeper] = (
            depth[deeper],
            k,
            fed_kind[deeper],
        )
        into = np.maximum(into, -fed - motion.tolerance)
        if side is not None:
            amax = max(motion.axial_stock, motion.radial_stock)
            over = p.gouge_tol_mm + motion.tolerance - amax
            for pts in _fed_points(motion, shape, p):
                for lo in range(0, len(pts), CHUNK):
                    dep, at = side.depth(pts[lo : lo + CHUNK], over)
                    hit = at >= 0
                    beyond = a[at[hit]] - motion.tolerance + dep[hit]
                    at = at[hit]
                    better = beyond > point[at]
                    order = np.argsort(beyond[better])
                    point[at[better][order]] = beyond[better][order]
                    point_op[at[better][order]] = k
        cutting = cut[list(CUTTING_CODES)].min(axis=0)
        beyond = np.where(cutting < p.reach_mm, cutting - a, p.reach_mm)
        nearer = beyond < uncut
        uncut[nearer], near_op[nearer], near_stock[nearer] = (
            beyond[nearer],
            k,
            a[nearer],
        )
        finish = np.where(a <= p.finish_stock_mm, np.minimum(finish, beyond), finish)
        for arr, op, near_arr, dist in (
            (shank, shank_op, shank_near, sh[fed_codes].min(axis=0)),
            (holder, holder_op, holder_near, ho[fed_codes].min(axis=0)),
        ):
            hit = -dist > arr
            arr[hit], op[hit] = -dist[hit], k
            np.minimum(near_arr, dist, out=near_arr)
        r_all = np.minimum(np.minimum(cut[RAPID], sh[RAPID]), ho[RAPID])
        hit = -r_all > rapid
        rapid[hit], rapid_op[hit] = -r_all[hit], k
    bare = on_stock_faces(surface.points, stock_box, p.stock_face_tol_mm)
    unmachined = ~bare & (uncut > p.uncut_tol_mm)
    rough = ~bare & ~unmachined & (finish > p.uncut_tol_mm)
    rows = _rows(
        surface,
        p,
        bare,
        unmachined,
        rough,
        gouge,
        gouge_op,
        gouge_kind,
        into,
        point,
        point_op,
        uncut,
        near_op,
        near_stock,
        shank,
        shank_op,
        shank_near,
        holder,
        holder_op,
        holder_near,
        rapid,
        rapid_op,
    )
    return SurfaceCheck(
        parameters=p,
        regions=rows,
        unsampled=surface.unsampled,
        skipped=tuple(skipped),
        samples=n,
        spacing_mm=surface.spacing,
        seconds=round(time.monotonic() - started, 2),
        assumed_shanks=tuple(assumed),
        no_holders=tuple(no_holder),
    )


def _op(v: int) -> int | None:
    return int(v) if v >= 0 else None


def _rows(
    s: Surface,
    p: CheckParameters,
    bare: Bool,
    unmachined: Bool,
    rough: Bool,
    gouge: F64,
    gouge_op: I64,
    gouge_kind: I64,
    into: F64,
    point: F64,
    point_op: I64,
    uncut: F64,
    near_op: I64,
    near_stock: F64,
    shank: F64,
    shank_op: I64,
    shank_near: F64,
    holder: F64,
    holder_op: I64,
    holder_near: F64,
    rapid: F64,
    rapid_op: I64,
) -> tuple[RegionResult, ...]:
    rows: list[RegionResult] = []
    tol = p.gouge_tol_mm
    worst = np.maximum(gouge, point)
    for idx in np.unique(s.region):
        at = np.flatnonzero(s.region == idx)
        w = s.weight[at]
        by_surface, by_point = at[np.argmax(gouge[at])], at[np.argmax(point[at])]
        tip = bool(point[by_point] > gouge[by_surface])
        depth = float(point[by_point] if tip else gouge[by_surface])
        op = int(point_op[by_point] if tip else gouge_op[by_surface])
        move: MoveKind | None = None
        if not tip and gouge_kind[by_surface] >= 0:
            move = MOVE_KINDS[int(gouge_kind[by_surface])]
        cut = at[~bare[at]]
        rough_at = at[rough[at]]
        rough_op: int | None = None
        rough_stock = 0.0
        if len(rough_at):
            ops, counts = np.unique(near_op[rough_at], return_counts=True)
            chosen = int(ops[np.argmax(counts)])
            rough_op = _op(chosen)
            rough_stock = float(near_stock[rough_at][near_op[rough_at] == chosen].max())
        sh_i = at[np.argmax(shank[at])]
        ho_i = at[np.argmax(holder[at])]
        ra_i = at[np.argmax(rapid[at])]
        un_i = cut[np.argmax(uncut[cut])] if len(cut) else -1
        rows.append(
            RegionResult(
                region=int(idx),
                shape=s.region_kind.get(int(idx), ""),
                area_mm2=float(s.region_area.get(int(idx), float(w.sum()))),
                samples=len(at),
                bare_fraction=round(float(np.mean(bare[at])), 4),
                gouge_mm=round(max(depth, 0.0), 4),
                gouge_into_part_mm=round(max(float(into[at].max()), 0.0), 4),
                gouge_area_mm2=round(float(w[worst[at] > tol].sum()), 3),
                gouge_operation=_op(op) if depth > tol else None,
                gouge_measure="tool point in part" if tip else "surface in tool",
                gouge_move=move if depth > tol else None,
                uncut_mm=round(float(uncut[un_i]), 4) if un_i >= 0 else 0.0,
                uncut_area_mm2=round(float(w[unmachined[at]].sum()), 3),
                uncut_operation=_op(int(near_op[un_i])) if un_i >= 0 else None,
                rough_area_mm2=round(float(w[rough[at]].sum()), 3),
                rough_operation=rough_op,
                rough_stock_mm=round(rough_stock, 4),
                shank_mm=round(max(float(shank[sh_i]), 0.0), 4),
                shank_clearance_mm=round(float(shank_near[at].min()), 4),
                shank_operation=_op(int(shank_op[sh_i])) if shank[sh_i] > tol else None,
                holder_mm=round(max(float(holder[ho_i]), 0.0), 4),
                holder_clearance_mm=round(float(holder_near[at].min()), 4),
                holder_operation=(
                    _op(int(holder_op[ho_i])) if holder[ho_i] > tol else None
                ),
                rapid_mm=round(max(float(rapid[ra_i]), 0.0), 4),
                rapid_area_mm2=round(float(w[rapid[at] > tol].sum()), 3),
                rapid_operation=_op(int(rapid_op[ra_i])) if rapid[ra_i] > tol else None,
            )
        )
    return tuple(rows)


__all__ = [
    "CheckParameters",
    "RegionResult",
    "SkippedOperation",
    "SurfaceCheck",
    "allowance",
    "check",
    "densify",
    "frame",
    "on_stock_faces",
    "sweep",
]
