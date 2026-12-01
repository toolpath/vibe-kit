"""A box part with a region per face, tools and motions for the verify tests.

A 20 x 20 x 10 box about the origin (z from -5 to 5); a 6 mm flat end mill
whose flutes span the box's height from a tip at its bottom, so a wall cut too
deep marks that wall alone. Ported from toolpath/vibe-kit
(``tests/test_verify_surface_check.py``), without trimesh.
"""

from __future__ import annotations

from array import array
from collections.abc import Sequence

import numpy as np
import numpy.typing as npt

from camkit.cam_export.records import (
    MillingTool,
    StockBox,
    ToolGeometry,
    ToolKind,
    ToolSegment,
)
from camkit.engine.mesh import AnalysisMesh
from camkit.engine.records import Region
from camkit.geometry import Frame, Vec3
from camkit.ids import RegionIndex, ReportId, ToolKey
from camkit.verify import OperationMotion, Path, sample_surface
from camkit.verify.check import CheckParameters, SurfaceCheck, check
from camkit.verify.motion import FEED, RAPID
from camkit.verify.surface import Surface

type F64 = npt.NDArray[np.float64]

TOP, TIP = 5.0, -5.0
ROUGH_STOCK = 0.127
HALF = np.array([10.0, 10.0, 5.0])
# Taller and wider than the box, its bottom on the box's: the bottom is bare.
STOCK = StockBox(
    Frame(Vec3(-11, -11, -5), Vec3(1, 0, 0), Vec3(0, 0, 1)),
    Vec3(0, 0, 0),
    Vec3(22, 22, 30),
)


def segments(*rows: tuple[float, float, float]) -> tuple[ToolSegment, ...]:
    return tuple(ToolSegment(t, b, top) for t, b, top in rows)


def tool(
    kind: ToolKind = "FlatEndmill",
    *,
    diameter: float = 6.0,
    flute_length: float = 10.0,
    length_below_holder: float | None = None,
    shaft: tuple[ToolSegment, ...] = (),
    holder: tuple[ToolSegment, ...] = (),
    corner_radius: float | None = None,
    full_cone_deg: float | None = None,
    bottom_diameter: float | None = None,
    taper_deg: float | None = None,
    rounding_radius: float | None = None,
) -> MillingTool:
    g = ToolGeometry(
        diameter=diameter,
        bottom_diameter=diameter if bottom_diameter is None else bottom_diameter,
        flute_length=flute_length,
        length_below_holder=(
            flute_length if length_below_holder is None else length_below_holder
        ),
        flutes=2,
        shaft=shaft,
        holder=holder,
        corner_radius=corner_radius,
        full_cone_deg=full_cone_deg,
        taper_deg=taper_deg,
        rounding_radius=rounding_radius,
        number_of_teeth=None,
        thread_tip=None,
        thread=None,
    )
    return MillingTool(ToolKey(kind), kind, kind, g)


TOOLS: dict[str, MillingTool] = {
    "t": tool(),
    "drill": tool(
        "DrillBit", flute_length=20.0, full_cone_deg=118.0, bottom_diameter=0.0
    ),
}

NORMALS = sorted([(-1, 0, 0), (0, -1, 0), (0, 0, -1), (0, 0, 1), (0, 1, 0), (1, 0, 0)])


def _face(normal: tuple[int, int, int]) -> F64:
    """The face's two triangles (2, 3, 3), counterclockwise seen from outside."""
    n = np.array(normal, dtype=float)
    corners = np.array(
        [[x, y, z] for x in (-1, 1) for y in (-1, 1) for z in (-1, 1)], dtype=float
    )
    face = corners[corners @ n > 0] * HALF
    centre = face.mean(axis=0)
    u = face[0] - centre
    v = np.cross(n, u)
    order = np.argsort(np.arctan2((face - centre) @ v, (face - centre) @ u))
    q = face[order]
    out: F64 = np.array([[q[0], q[1], q[2]], [q[0], q[2], q[3]]])
    return out


def box(
    turn: F64 | None = None,
) -> tuple[AnalysisMesh, list[Region], dict[tuple[int, int, int], int]]:
    """The box (turned by ``turn``), a region per face (two triangles each,
    ordered by outward normal), and each region's idx by its normal."""
    flat: list[float] = []
    regions: list[Region] = []
    for k, normal in enumerate(NORMALS):
        tris = _face(normal)
        if turn is not None:
            tris = tris @ turn.T
        area = sum(
            0.5 * float(np.linalg.norm(np.cross(t[1] - t[0], t[2] - t[0])))
            for t in tris
        )
        flat.extend(tris.reshape(-1).tolist())
        regions.append(Region(RegionIndex(k), "Plane", area, k, 2 * k, 2 * k + 2))
    mesh = AnalysisMesh(ReportId("box"), "stl", "0" * 64, array("d", flat))
    return mesh, regions, {n: k for k, n in enumerate(NORMALS)}


def rotation(angle: float, axis: Sequence[float]) -> F64:
    a = np.asarray(axis, dtype=float)
    a /= np.linalg.norm(a)
    k = np.array([[0, -a[2], a[1]], [a[2], 0, -a[0]], [-a[1], a[0], 0]])
    out: F64 = np.eye(3) + np.sin(angle) * k + (1 - np.cos(angle)) * (k @ k)
    return out


def facing() -> F64:
    """Zigzag over the top, its tip on it."""
    points: list[list[float]] = []
    for k, y in enumerate(np.arange(-12, 13, 4.0)):
        xs = [-13, 13] if k % 2 == 0 else [13, -13]
        points += [[xs[0], float(y), TOP], [xs[1], float(y), TOP]]
    return np.array(points, dtype=float)


def walls(
    offsets: dict[str, float] | None = None, skip: str | None = None
) -> list[F64]:
    """Around the sides, the tool's centre 3 off each wall (``offsets`` by
    side), its tip at the bottom; ``skip`` leaves one side's run out."""
    off = {"+x": 3.0, **(offsets or {})}
    runs: list[list[list[float]]] = []
    if skip != "-y":
        runs.append([[-13, -13], [13, -13]])
    if skip != "+x":
        o = 10 + off["+x"]
        runs.append([[13, -13], [13, -7], [o, -7], [o, 7], [13, 7], [13, 13]])
    if skip != "+y":
        runs.append([[13, 13], [-13, 13]])
    if skip != "-x":
        runs.append([[-13, 13], [-13, -13]])
    return [np.array([[x, y, TIP] for x, y in run], dtype=float) for run in runs]


def operation(
    runs: Sequence[F64],
    name: str,
    axis: Sequence[float] | F64 = (0.0, 0.0, 1.0),
    tool: str = "t",
    stock: float = 0.0,
    *,
    axial: float | None = None,
    radial: float | None = None,
    kind: int = FEED,
    tolerance: float = 0.0,
) -> OperationMotion:
    a = np.asarray(axis, dtype=float)
    a = a / np.linalg.norm(a)
    return OperationMotion(
        name=name,
        source="toolpath",
        action=0,
        setup=0,
        tool=tool,
        axial_stock=stock if axial is None else axial,
        radial_stock=stock if radial is None else radial,
        tolerance=tolerance,
        paths=tuple(
            Path(np.asarray(r, dtype=float), np.full(len(r) - 1, kind, np.int64), a)
            for r in runs
        ),
    )


def kinds_path(
    points: F64, kinds: Sequence[int], axis: Sequence[float] = (0, 0, 1)
) -> Path:
    return Path(points, np.array(kinds, dtype=np.int64), np.asarray(axis, dtype=float))


def surface(
    mesh: AnalysisMesh | None = None, regions: list[Region] | None = None
) -> Surface:
    if mesh is None or regions is None:
        mesh, regions, _ = box()
    return sample_surface(mesh, regions)


def run(
    motions: Sequence[OperationMotion],
    *,
    mesh: AnalysisMesh | None = None,
    regions: list[Region] | None = None,
    stock: StockBox | None = STOCK,
    tools: dict[str, MillingTool] | None = None,
    **parameters: float,
) -> SurfaceCheck:
    return check(
        surface(mesh, regions),
        list(motions),
        tools or TOOLS,
        stock_box=stock,
        parameters=CheckParameters(**parameters),  # type: ignore[arg-type]
    )


def gouged(r: SurfaceCheck) -> list[int]:
    tol = r.parameters.gouge_tol_mm
    return [
        g.region
        for g in sorted(r.regions, key=lambda g: -g.gouge_mm)
        if g.gouge_mm > tol
    ]


def unmachined(r: SurfaceCheck) -> list[int]:
    p = r.parameters
    return [g.region for g in r.regions if g.uncut_area_mm2 >= p.min_area_mm2]


__all__ = ["RAPID"]
