"""A tool as a solid of revolution about its axis, in `(r, h)`: radius from the axis and height
above the programmed point, which for a tp-rs toolpath is the tool's tip, the lowest point on its
axis (`tp_import/cld.py` writes tp-rs's points unchanged as Fusion cutter locations, which Fusion
posts as the tip; `devtools/compare.py` holds posted G-code against them as they are; and
`plan.tip_stop` and `hole_lines` read a pass's bottom as where the tip stops).

The profile is a union of convex polygons and circles, each with an exact signed distance; the
union takes the least, which is exact outside and near the surface, and may read shallower than the
truth deep inside where pieces overlap. The cutting part runs to `flute_length` (for a keyseat
cutter, the disc's thickness); the shaft segments above it are the shank, kept apart. The holder is
not modelled. All lengths mm.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np


class NotChecked(ValueError):
    """A tool this module has no profile for, with the reason."""


@dataclass
class Piece:
    """A convex counterclockwise polygon, or a circle (`center`, `radius`); with `cut`, less that
    piece."""

    vertices: np.ndarray | None = None
    center: tuple[float, float] = (0.0, 0.0)
    radius: float = 0.0
    cut: "Piece | None" = None

    def distance(self, r: np.ndarray, h: np.ndarray) -> np.ndarray:
        if self.vertices is None:
            d = np.hypot(r - self.center[0], h - self.center[1]) - self.radius
        else:
            d = polygon_distance(self.vertices, r, h)
        if self.cut is not None:
            d = np.maximum(d, -self.cut.distance(r, h))
        return d


@dataclass
class ToolShape:
    kind: str
    cutting: list[Piece]
    shank: list[Piece] = field(default_factory=list)
    # The widest the tool reaches from its axis, and how tall it stands above its tip.
    radius: float = 0.0
    length: float = 0.0
    # `(r, h)` of the lowest circle at the cutting part's full radius: its lowest cutting edge.
    rim: tuple[float, float] = (0.0, 0.0)

    def distance(self, r: np.ndarray, h: np.ndarray, shank: bool = False) -> np.ndarray:
        """Signed distance from points `(r, h)` to the cutting part, or to the shank: negative inside."""
        pieces = self.shank if shank else self.cutting
        if not pieces:
            return np.full(np.shape(r), np.inf)
        return np.minimum.reduce([p.distance(r, h) for p in pieces])


def polygon_distance(v: np.ndarray, r: np.ndarray, h: np.ndarray) -> np.ndarray:
    """Exact signed distance to a convex counterclockwise polygon, leaving out its edges on the
    axis: a solid of revolution has no surface there."""
    outside = np.full(np.shape(r), np.inf)
    inside = np.full(np.shape(r), -np.inf)
    for a, b in zip(v, np.roll(v, -1, axis=0)):
        if a[0] == 0.0 and b[0] == 0.0:
            continue
        e = b - a
        length2 = float(e @ e)
        # Outward normal of a counterclockwise edge.
        n = np.array([e[1], -e[0]]) / math.sqrt(length2)
        dr, dh = r - a[0], h - a[1]
        inside = np.maximum(inside, dr * n[0] + dh * n[1])
        t = np.clip((dr * e[0] + dh * e[1]) / length2, 0.0, 1.0)
        outside = np.minimum(outside, np.hypot(dr - t * e[0], dh - t * e[1]))
    return np.where(inside > 0, outside, inside)


def frustum(r0: float, r1: float, h0: float, h1: float) -> list[Piece]:
    """From radius `r0` at `h0` to `r1` at `h1`; nothing where it has no area."""
    if h1 <= h0 or max(r0, r1) <= 0:
        return []
    points = [(0.0, h0), (r0, h0), (r1, h1), (0.0, h1)]
    # A point at the axis has no edge of its own.
    points = [p for i, p in enumerate(points) if p != points[i - 1]]
    return [Piece(vertices=np.array(points, dtype=float))]


def disc(r: float, h0: float, h1: float, corner: float = 0.0, top: bool = False) -> list[Piece]:
    """A disc from `h0` to `h1`, its outer bottom edge rounded by `corner`, and its top one too
    where `top`."""
    c = min(corner, r, (h1 - h0) / (2 if top else 1))
    if c <= 0:
        return frustum(r, r, h0, h1)
    pieces = frustum(r - c, r - c, h0, h1) + frustum(r, r, h0 + c, h1 - c if top else h1)
    pieces.append(Piece(center=(r - c, h0 + c), radius=c))
    if top:
        pieces.append(Piece(center=(r - c, h1 - c), radius=c))
    return pieces


def tool_shape(entry: dict) -> ToolShape:
    """The profile of an export's tool entry (`job.json` `tools[key]`); raises `NotChecked` for a
    kind it has none for."""
    kind, g = entry["kind"], entry["geometry"]
    R, L = g["diameter"] / 2, g["flute_length"]
    corner = min(g.get("corner_radius", 0.0), R, L)
    rim = (R, corner)
    if kind in ("FlatEndmill", "FaceEndmill", "RadiusEndmill"):
        cutting = disc(R, 0.0, L, corner)
    elif kind == "BallEndmill":
        cutting = [Piece(center=(0.0, R), radius=R)] + frustum(R, R, R, L)
        rim = (R, R)
    elif kind in ("ChamferEndmill", "Countersink", "DrillBit"):
        slope = math.tan(math.radians(g["full_cone_deg"] / 2))
        r0 = g.get("bottom_diameter", 0.0) / 2
        rise = min((R - r0) / slope, L)
        cutting = frustum(r0, r0 + rise * slope, 0.0, rise) + frustum(R, R, rise, L)
        rim = (r0 + rise * slope, rise)
    elif kind == "KeyseatCutter":
        cutting = disc(R, 0.0, L, g.get("corner_radius", 0.0), top=True)
        rim = (R, min(corner, L / 2))
    elif kind == "DovetailCutter":
        # Widest at the tip, narrowing upward by its taper.
        cutting = frustum(R, R - L * math.tan(math.radians(g["taper_deg"])), 0.0, L)
        rim = (R, 0.0)
    elif kind == "CornerRoundingMill":
        # A body less the round it is ground to, centered at the tip's level outside the pilot.
        rho, r0 = g["rounding_radius"], g.get("bottom_diameter", 0.0) / 2
        cutting = frustum(max(R, r0 + rho), max(R, r0 + rho), 0.0, L)
        cutting[0].cut = Piece(center=(r0 + rho, 0.0), radius=rho)
        rim = (max(R, r0 + rho), min(rho, L))
    elif kind in ("CuttingTap", "FormingTap", "ThreadMill"):
        raise NotChecked(f"a {kind} cuts a thread past the diameter the part models its hole at")
    else:
        raise NotChecked(f"no profile for a {kind}")
    shank: list[Piece] = []
    h, radius = L, R
    for s in g.get("shaft", []):
        shank += frustum(s["bottom_diameter"] / 2, s["top_diameter"] / 2, h, h + s["thickness"])
        h += s["thickness"]
        radius = max(radius, s["bottom_diameter"] / 2, s["top_diameter"] / 2)
    return ToolShape(kind, cutting, shank, radius, h, rim)
