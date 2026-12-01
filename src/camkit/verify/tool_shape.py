"""A tool as a solid of revolution about its axis, in ``(r, h)``: the radius from
the axis and the height above the programmed point, which for a tp-rs toolpath
and for posted G-code with length compensation (G43) is the tool's tip, the
lowest point on its axis.

The profile is a union of convex polygons and circles, each with an exact
signed distance; the union takes the least, which is exact outside and near the
surface and may read shallower than the truth deep inside where pieces overlap.
Three parts are kept apart: the cutting part (to ``flute_length``; for a keyseat
cutter, the disc), the shank (the export's ``shaft`` segments above it, up to
``length_below_holder``) and the holder (the export's ``holder`` segments from
``length_below_holder`` up). All lengths mm.

Ported from toolpath/vibe-kit (``verify/tool_shape.py``), typed; the holder is
new.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

import numpy as np

from camkit.cam_export.records import MillingTool, ToolSegment

from ._array import F64


class NotChecked(ValueError):
    """A tool this module has no profile for; the message says why."""


@dataclass(frozen=True, slots=True)
class Piece:
    """A convex counterclockwise polygon (``vertices``, rows ``(r, h)``), or a
    circle (``center``, ``radius``); with ``cut``, less that piece."""

    vertices: F64 | None = None
    center: tuple[float, float] = (0.0, 0.0)
    radius: float = 0.0
    cut: Piece | None = None

    def distance(self, r: F64, h: F64) -> F64:
        if self.vertices is None:
            d: F64 = np.hypot(r - self.center[0], h - self.center[1]) - self.radius
        else:
            d = polygon_distance(self.vertices, r, h)
        if self.cut is not None:
            d = np.maximum(d, -self.cut.distance(r, h))
        return d


type Part = Literal["cutting", "shank", "holder"]


@dataclass(frozen=True, slots=True)
class ToolShape:
    """A tool's profile.
    ``rim`` is ``(r, h)`` of the cutting part's lowest full-radius circle.
    ``radius`` and ``flute_length`` bound the cutting part, ``shank_*`` and
    ``holder_*`` the others (``*_top`` is a height above the tip)."""

    kind: str
    cutting: tuple[Piece, ...]
    shank: tuple[Piece, ...]
    holder: tuple[Piece, ...]
    radius: float
    flute_length: float
    shank_radius: float
    shank_top: float
    holder_radius: float
    holder_top: float
    rim: tuple[float, float]
    shank_assumed: bool = False
    """No shaft segments were stated: the shank is the cutter's diameter."""

    def pieces(self, part: Part) -> tuple[Piece, ...]:
        return {"cutting": self.cutting, "shank": self.shank, "holder": self.holder}[
            part
        ]

    def extent(self, part: Part) -> tuple[float, float, float]:
        """``(radius, lowest h, highest h)`` of one part."""
        if part == "cutting":
            return self.radius, 0.0, self.flute_length
        if part == "shank":
            return self.shank_radius, self.flute_length, self.shank_top
        return self.holder_radius, self.shank_top, self.holder_top

    def distance(self, r: F64, h: F64, part: Part = "cutting") -> F64:
        """Signed distance from points ``(r, h)`` to one part: negative inside."""
        pieces = self.pieces(part)
        if not pieces:
            return np.full(np.shape(r), np.inf)
        out = pieces[0].distance(r, h)
        for p in pieces[1:]:
            out = np.minimum(out, p.distance(r, h))
        return out


def polygon_distance(v: F64, r: F64, h: F64) -> F64:
    """Exact signed distance to a convex counterclockwise polygon, leaving out
    its edges on the axis: a solid of revolution has no surface there."""
    outside: F64 = np.full(np.shape(r), np.inf)
    inside: F64 = np.full(np.shape(r), -np.inf)
    for a, b in zip(v, np.roll(v, -1, axis=0), strict=True):
        if a[0] == 0.0 and b[0] == 0.0:
            continue
        e = b - a
        length2 = float(e @ e)
        n = np.array([e[1], -e[0]]) / math.sqrt(length2)
        dr, dh = r - a[0], h - a[1]
        inside = np.maximum(inside, dr * n[0] + dh * n[1])
        t = np.clip((dr * e[0] + dh * e[1]) / length2, 0.0, 1.0)
        outside = np.minimum(outside, np.hypot(dr - t * e[0], dh - t * e[1]))
    return np.where(inside > 0, outside, inside)


def frustum(r0: float, r1: float, h0: float, h1: float) -> list[Piece]:
    """From radius ``r0`` at ``h0`` to ``r1`` at ``h1``; nothing without area."""
    if h1 <= h0 or max(r0, r1) <= 0:
        return []
    points = [(0.0, h0), (r0, h0), (r1, h1), (0.0, h1)]
    # A point on the axis has no edge of its own.
    kept = [p for i, p in enumerate(points) if p != points[i - 1]]
    return [Piece(vertices=np.array(kept, dtype=float))]


def disc(
    r: float, h0: float, h1: float, corner: float = 0.0, top: bool = False
) -> list[Piece]:
    """A disc from ``h0`` to ``h1``, its outer bottom edge rounded by
    ``corner``, and its top one too where ``top``."""
    c = min(corner, r, (h1 - h0) / (2 if top else 1))
    if c <= 0:
        return frustum(r, r, h0, h1)
    pieces = frustum(r - c, r - c, h0, h1) + frustum(
        r, r, h0 + c, h1 - c if top else h1
    )
    pieces.append(Piece(center=(r - c, h0 + c), radius=c))
    if top:
        pieces.append(Piece(center=(r - c, h1 - c), radius=c))
    return pieces


def _stack(
    segments: Sequence[ToolSegment], h: float
) -> tuple[list[Piece], float, float]:
    """Segments stacked from ``h`` up: pieces, top, widest radius."""
    pieces: list[Piece] = []
    radius = 0.0
    for s in segments:
        pieces += frustum(s.bottom_diameter / 2, s.top_diameter / 2, h, h + s.thickness)
        h += s.thickness
        radius = max(radius, s.bottom_diameter / 2, s.top_diameter / 2)
    return pieces, h, radius


def tool_shape(tool: MillingTool) -> ToolShape:
    """The profile of an export tool (``job.json`` ``tools[key]``); raises
    :class:`NotChecked` for a kind there is no profile for."""
    kind, g = tool.kind, tool.geometry
    big_r, length = g.diameter / 2, g.flute_length
    if big_r <= 0 or length <= 0:
        raise NotChecked(f"a {kind} with diameter {g.diameter} and flutes {length}")
    corner = min(g.corner_radius or 0.0, big_r, length)
    rim = (big_r, corner)
    if kind in ("FlatEndmill", "FaceEndmill", "RadiusEndmill"):
        cutting = disc(big_r, 0.0, length, corner)
    elif kind == "BallEndmill":
        cutting = [
            Piece(center=(0.0, big_r), radius=big_r),
            *frustum(big_r, big_r, big_r, length),
        ]
        rim = (big_r, big_r)
    elif kind in ("ChamferEndmill", "Countersink", "DrillBit"):
        if g.full_cone_deg is None or not 0 < g.full_cone_deg < 180:
            raise NotChecked(f"a {kind} without a cone angle")
        slope = math.tan(math.radians(g.full_cone_deg / 2))
        r0 = min(g.bottom_diameter / 2, big_r)
        rise = min((big_r - r0) / slope, length)
        cutting = frustum(r0, r0 + rise * slope, 0.0, rise) + frustum(
            big_r, big_r, rise, length
        )
        rim = (r0 + rise * slope, rise)
    elif kind == "KeyseatCutter":
        cutting = disc(big_r, 0.0, length, g.corner_radius or 0.0, top=True)
        rim = (big_r, min(corner, length / 2))
    elif kind == "DovetailCutter":
        if g.taper_deg is None:
            raise NotChecked("a dovetail cutter without a taper")
        # Widest at the tip, narrowing upward by its taper.
        top_r = big_r - length * math.tan(math.radians(g.taper_deg))
        cutting = frustum(big_r, max(top_r, 0.0), 0.0, length)
        rim = (big_r, 0.0)
    elif kind == "CornerRoundingMill":
        if g.rounding_radius is None:
            raise NotChecked("a corner rounding mill without its radius")
        rho, r0 = g.rounding_radius, g.bottom_diameter / 2
        outer = max(big_r, r0 + rho)
        body = frustum(outer, outer, 0.0, length)
        cutting = [
            Piece(
                vertices=body[0].vertices,
                cut=Piece(center=(r0 + rho, 0.0), radius=rho),
            )
        ]
        rim = (outer, min(rho, length))
        big_r = outer
    elif kind in ("CuttingTap", "FormingTap", "ThreadMill"):
        raise NotChecked(
            f"a {kind} cuts a thread past the diameter the part models its hole at"
        )
    else:
        raise NotChecked(f"no profile for a {kind}")
    shank, shank_top, shank_r = _stack(g.shaft, length)
    shank_assumed = False
    if not shank and g.length_below_holder > length:
        # No shaft stated: the shank is taken as the cutter's own diameter.
        shank = frustum(big_r, big_r, length, g.length_below_holder)
        shank_top, shank_r, shank_assumed = g.length_below_holder, big_r, True
    holder_from = max(g.length_below_holder, shank_top)
    holder, holder_top, holder_r = _stack(g.holder, holder_from)
    return ToolShape(
        kind=kind,
        cutting=tuple(cutting),
        shank=tuple(shank),
        holder=tuple(holder),
        radius=big_r,
        flute_length=length,
        shank_radius=shank_r,
        shank_top=shank_top,
        holder_radius=holder_r,
        holder_top=holder_top,
        rim=rim,
        shank_assumed=shank_assumed,
    )


__all__ = ["NotChecked", "Part", "Piece", "ToolShape", "disc", "frustum", "tool_shape"]
