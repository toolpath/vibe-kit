"""Where each of a part's regions lies, from the analysis mesh (`toolpath.py mesh`): the part's
`regions[].triangleStart/End` index its triangles, a half-open range. Standard library only, as
Fusion's Python runs it too (`loader.color_features`). Lengths are mm, in the part's coordinates.
"""

from __future__ import annotations

import colorsys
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


def lifted(triangles: Sequence[Triangle], lift: float) -> Tuple[List[float], List[float]]:
    """The triangles as flat coordinate and normal lists, three vertices each, every triangle moved
    `lift` along its own normal; a sliver without one is left out."""
    coordinates: List[float] = []
    normals: List[float] = []
    for a, b, c in triangles:
        n = cross(sub(b, a), sub(c, a))
        length = math.sqrt(dot(n, n))
        if length < 1e-12:
            continue
        n = (n[0] / length, n[1] / length, n[2] / length)
        for p in (a, b, c):
            coordinates += [p[0] + lift * n[0], p[1] + lift * n[1], p[2] + lift * n[2]]
            normals += n
    return coordinates, normals


def region_triangles(part: Json, triangles: Sequence[Triangle]) -> Dict[int, Sequence[Triangle]]:
    return {r["idx"]: triangles[r["triangleStart"] : r["triangleEnd"]] for r in part.get("regions") or []}


def geometries(part: Json, triangles: Sequence[Triangle]) -> Dict[int, Json]:
    """`geometry` of every region of `part`, by region index."""
    return {idx: geometry(tris) for idx, tris in region_triangles(part, triangles).items()}


def closest_on_triangle(p: Sequence[float], t: Triangle) -> Point:
    """The point of triangle `t` nearest `p` (Ericson, Real-Time Collision Detection 5.1.5)."""
    a, b, c = t
    ab, ac, ap = sub(b, a), sub(c, a), sub(p, a)
    d1, d2 = dot(ab, ap), dot(ac, ap)
    if d1 <= 0 and d2 <= 0:
        return a
    bp = sub(p, b)
    d3, d4 = dot(ab, bp), dot(ac, bp)
    if d3 >= 0 and d4 <= d3:
        return b
    vc = d1 * d4 - d3 * d2
    if vc <= 0 and d1 >= 0 and d3 <= 0:
        v = d1 / (d1 - d3)
        return (a[0] + v * ab[0], a[1] + v * ab[1], a[2] + v * ab[2])
    cp = sub(p, c)
    d5, d6 = dot(ab, cp), dot(ac, cp)
    if d6 >= 0 and d5 <= d6:
        return c
    vb = d5 * d2 - d1 * d6
    if vb <= 0 and d2 >= 0 and d6 <= 0:
        w = d2 / (d2 - d6)
        return (a[0] + w * ac[0], a[1] + w * ac[1], a[2] + w * ac[2])
    va = d3 * d6 - d5 * d4
    if va <= 0 and d4 - d3 >= 0 and d5 - d6 >= 0:
        w = (d4 - d3) / ((d4 - d3) + (d5 - d6))
        return (b[0] + w * (c[0] - b[0]), b[1] + w * (c[1] - b[1]), b[2] + w * (c[2] - b[2]))
    denom = va + vb + vc
    v, w = vb / denom, vc / denom
    return tuple(a[k] + v * ab[k] + w * ac[k] for k in range(3))  # type: ignore[return-value]


class Locator:
    """Finds the region a point of the part's surface lies on."""

    def __init__(self, part: Json, triangles: Sequence[Triangle]):
        self.regions = []
        for idx, tris in region_triangles(part, triangles).items():
            if tris:
                g = geometry(tris)
                self.regions.append((idx, g["lower"], g["upper"], tris))

    def nearest(self, point: Sequence[float]) -> Tuple[Optional[int], float]:
        """The region nearest `point` and its distance: the regions by how near their boxes come,
        searched until no box left can hold anything nearer."""

        def box_distance(lower: Sequence[float], upper: Sequence[float]) -> float:
            return math.sqrt(sum(max(lower[k] - point[k], 0.0, point[k] - upper[k]) ** 2 for k in range(3)))

        best: Tuple[Optional[int], float] = (None, math.inf)
        for bound, idx, tris in sorted((box_distance(lo, up), idx, tris) for idx, lo, up, tris in self.regions):
            if bound >= best[1]:
                break
            for t in tris:
                q = closest_on_triangle(point, t)
                d = math.dist(point, q)
                if d < best[1]:
                    best = (idx, d)
        return best


def tag(t: str) -> str:
    """A feature tag as the API writes it (see `toolpath.tag`)."""
    return t.lower().lstrip("0") or "0"


def direction_name(d: Optional[Mapping[str, float]]) -> Optional[str]:
    """A direction as "+Z" when it lies on an axis, else "(x, y, z)"."""
    if not d:
        return None
    v = [d.get(a, 0) for a in "xyz"]
    for i, a in enumerate("XYZ"):
        if abs(abs(v[i]) - 1) < 1e-9 and all(abs(v[j]) < 1e-9 for j in range(3) if j != i):
            return ("+" if v[i] > 0 else "-") + a
    return "(" + ", ".join(f"{c:.3f}" for c in v) + ")"


def machined_by(part: Json, machining: Json) -> Dict[int, Json]:
    """The feature each region is machined as in a run: that of the last action to cut it, the
    finish where there is one, as `{tag, type, direction, setup, setupDirection, regions}`.
    Regions no action cuts are left out. `machining` is the run's plan.json, which is there
    whether or not its toolpaths were calculated (machining-time.json has the same setups and
    actions, without the setups' directions). A plan's own features are among them: one a plan
    spec stated by its regions, and what is left of a part feature that lost regions to one, which
    the plan lists as `trimmedFeatures` under tags the part does not have."""
    features = {tag(f["featureTag"]): f for f in [*(part.get("features") or []), *(machining.get("trimmedFeatures") or [])]}
    found: Dict[int, Json] = {}
    for setup in machining.get("setups") or []:
        for action in setup.get("actions") or []:
            for t in action.get("featureTags") or []:
                f = features.get(tag(t))
                if f and f.get("featureType"):
                    feature = {"tag": tag(t), "type": f["featureType"], "direction": f.get("machiningDirection"),
                               "setup": setup.get("idx"), "setupDirection": setup.get("direction"),
                               "regions": f.get("regionIdxs") or []}
                    for idx in feature["regions"]:
                        found[idx] = feature
    return found


def machined_as(part: Json, machining: Json) -> Dict[int, str]:
    """The feature type each region is machined as in a run; see `machined_by`."""
    return {idx: f["type"] for idx, f in machined_by(part, machining).items()}


def feature_names(found: Mapping[int, Json]) -> Dict[str, str]:
    """A name a person can say for each feature of `machined_by`, by tag: its type and a number,
    counted per type in region order ("pocket 3")."""
    names: Dict[str, str] = {}
    counts: Dict[str, int] = {}
    for idx in sorted(found):
        f = found[idx]
        if f["tag"] not in names:
            counts[f["type"]] = counts.get(f["type"], 0) + 1
            names[f["tag"]] = f"{f['type']} {counts[f['type']]}"
    return names


OVERLAY_UNITS = ("region", "face", "feature")


def regions_words(regions: Sequence[int], limit: int = 6) -> str:
    """Region indices as a person reads them: "region 4", "regions 4, 6", or a count past `limit`."""
    if len(regions) == 1:
        return f"region {regions[0]}"
    return "regions " + ", ".join(map(str, regions)) if len(regions) <= limit else f"{len(regions)} regions"


def overlay_groups(part: Json, found: Mapping[int, Json], unit: str) -> List[Json]:
    """What each body of a region overlay holds, as `{name, regions, tag}`: by `unit` one region,
    one face (every region split from one face of the part, by `splitOrigin`), or one feature
    (the regions a feature of `machined_by` machines; a region nothing machines stays alone).
    As the quoting planner's Region, Face and Feature selection. Every region with triangles is
    in exactly one group, and a name says which regions it holds, or how many."""
    if unit not in OVERLAY_UNITS:
        raise ValueError(f"unit is one of {OVERLAY_UNITS}")
    names = feature_names(found)
    regions = [r for r in part.get("regions") or [] if r["triangleEnd"] > r["triangleStart"]]
    groups: Dict[Any, Json] = {}
    for r in regions:
        idx, cut_by = r["idx"], found.get(r["idx"])
        if unit == "face":
            key: Any = ("face", r["splitOrigin"])
        elif unit == "feature" and cut_by:
            key = ("feature", cut_by["tag"])
        else:
            key = ("region", idx)
        groups.setdefault(key, {"regions": [], "tags": []})
        groups[key]["regions"].append(idx)
        if cut_by and cut_by["tag"] not in groups[key]["tags"]:
            groups[key]["tags"].append(cut_by["tag"])
    out = []
    for (kind, ref), group in groups.items():
        held, tags = sorted(group["regions"]), group["tags"]
        what = (names[tags[0]] if len(tags) == 1 else f"{len(tags)} features") if tags else ("uncut" if found else "")
        if kind == "face":
            name = f"face {ref} {regions_words(held)}" + (f" {what}" if what else "")
        elif kind == "feature":
            name = f"{names[ref]} {regions_words(held)}"
        else:
            name = f"region {ref}" + (f" {what}" if what else "")
        out.append({"name": name, "regions": held, "tags": tags})
    return out


def distinct_colors(count: int) -> List[Tuple[int, int, int]]:
    """`count` colours, each far in hue from the ones before and after it: the hue steps by the
    golden ratio, and saturation and brightness alternate so that near hues still differ."""
    colors = []
    for i in range(count):
        s, v = ((0.85, 0.95), (0.55, 0.80), (0.90, 0.65))[i % 3]
        r, g, b = colorsys.hsv_to_rgb((i * 0.61803398875) % 1.0, s, v)
        colors.append((round(r * 255), round(g * 255), round(b * 255)))
    return colors
