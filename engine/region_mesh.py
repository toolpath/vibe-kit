"""Where each of a part's regions lies, from the analysis mesh (`toolpath.py mesh`): the part's
`regions[].triangleStart/End` index its triangles, a half-open range. Standard library only.
Lengths are mm, in the part's coordinates.
"""

from __future__ import annotations

import math
import struct
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

Point = Tuple[float, float, float]
Triangle = Tuple[Point, Point, Point]
Json = Dict[str, Any]


def read_stl(path: str) -> List[Triangle]:
    """The triangles of a binary STL, in file order."""
    with open(path, "rb") as f:
        data = f.read()
    (count,) = struct.unpack_from("<I", data, 80)
    if len(data) != 84 + 50 * count:
        raise ValueError(f"{path}: not a binary STL")
    triangles = []
    for i in range(count):
        v = struct.unpack_from("<9f", data, 84 + 50 * i + 12)
        triangles.append((v[0:3], v[3:6], v[6:9]))
    return triangles


def sub(a: Sequence[float], b: Sequence[float]) -> Point:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def dot(a: Sequence[float], b: Sequence[float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def cross(a: Sequence[float], b: Sequence[float]) -> Point:
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def geometry(triangles: Sequence[Triangle]) -> Json:
    """Of one region's triangles: the centroid of their area, their mean normal by area (short of
    unit length on a curved region, near zero on a whole cylinder), and their box."""
    area = 0.0
    centroid = [0.0, 0.0, 0.0]
    normal = [0.0, 0.0, 0.0]
    for a, b, c in triangles:
        n = cross(sub(b, a), sub(c, a))
        t = math.sqrt(dot(n, n)) / 2
        area += t
        for k in range(3):
            centroid[k] += t * (a[k] + b[k] + c[k]) / 3
            normal[k] += n[k] / 2
    points = [p for t in triangles for p in t]
    return {
        "centroid": [round(c / area, 3) for c in centroid] if area else None,
        "normal": [round(n / area, 3) for n in normal] if area else None,
        "lower": [round(min(p[k] for p in points), 3) for k in range(3)] if points else None,
        "upper": [round(max(p[k] for p in points), 3) for k in range(3)] if points else None,
    }


def region_triangles(part: Json, triangles: Sequence[Triangle]) -> Dict[int, Sequence[Triangle]]:
    return {r["idx"]: triangles[r["triangleStart"] : r["triangleEnd"]] for r in part.get("regions") or []}


def geometries(part: Json, triangles: Sequence[Triangle]) -> Dict[int, Json]:
    """`geometry` of every region of `part`, by region index."""
    return {idx: geometry(tris) for idx, tris in region_triangles(part, triangles).items()}


def direction_name(d: Optional[Mapping[str, float]]) -> Optional[str]:
    """A direction as "+Z" when it lies on an axis, else "(x, y, z)".
    ASCII for the CLI's JSON; the importer names Fusion setups with a true minus (`tp_import/plan.direction_name`)."""
    if not d:
        return None
    v = [d.get(a, 0) for a in "xyz"]
    for i, a in enumerate("XYZ"):
        if abs(abs(v[i]) - 1) < 1e-9 and all(abs(v[j]) < 1e-9 for j in range(3) if j != i):
            return ("+" if v[i] > 0 else "-") + a
    return "(" + ", ".join(f"{c:.3f}" for c in v) + ")"


def regions_words(regions: Sequence[int], limit: int = 6) -> str:
    """Region indices as a person reads them: "region 4", "regions 4, 6", or a count past `limit`."""
    if len(regions) == 1:
        return f"region {regions[0]}"
    return "regions " + ", ".join(map(str, regions)) if len(regions) <= limit else f"{len(regions)} regions"

