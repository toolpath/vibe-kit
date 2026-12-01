"""The analysis mesh a report's region triangle ranges index.

``PartResponse.meshStlUrl``/``meshGlbUrl`` serve the mesh the analysis ran on,
in part coordinates (mm). ``Region.triangle_start``/``triangle_end`` index its
triangles "in the returned mesh ordering". This module decodes binary or ASCII
STL and glTF binary (GLB, triangle primitives) with the standard library only.
"""

from __future__ import annotations

import json
import math
import struct
from array import array
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Literal

from camkit.errors import EngineError
from camkit.geometry import Vec3
from camkit.ids import ReportId

from .records import Region, Report

type MeshFormat = Literal["stl", "glb"]
type Triangle = tuple[Vec3, Vec3, Vec3]

_GLB_MAGIC = b"glTF"
_CHUNK_JSON = 0x4E4F534A
_CHUNK_BIN = 0x004E4942
_COMPONENT = {5121: ("B", 1), 5123: ("H", 2), 5125: ("I", 4), 5126: ("f", 4)}
_TRIANGLES = 4


def _bad(message: str) -> EngineError:
    return EngineError("mesh_unreadable", f"The analysis mesh is unreadable: {message}")


def decode_stl(data: bytes) -> array[float]:
    """Flat corner coordinates (9 floats per triangle) of a binary or ASCII STL."""
    if len(data) >= 84:
        (count,) = struct.unpack_from("<I", data, 80)
        if 84 + 50 * count == len(data):
            out: array[float] = array("d")
            for i in range(count):
                out.extend(struct.unpack_from("<9f", data, 84 + 50 * i + 12))
            return out
    text = data.decode("ascii", "replace")
    if not text.lstrip().startswith("solid"):
        raise _bad("neither binary nor ASCII STL")
    out = array("d")
    for line in text.splitlines():
        words = line.split()
        if len(words) == 4 and words[0] == "vertex":
            try:
                out.extend(float(w) for w in words[1:])
            except ValueError as e:
                raise _bad(f"bad vertex {line.strip()!r}") from e
    if len(out) % 9:
        raise _bad("an ASCII facet does not have three vertices")
    return out


def _glb_chunks(data: bytes) -> tuple[dict[str, object], bytes]:
    if len(data) < 20 or data[:4] != _GLB_MAGIC:
        raise _bad("not a GLB")
    _, version, length = struct.unpack_from("<4sII", data, 0)
    if version != 2 or length > len(data):
        raise _bad(f"GLB version {version} or length {length} unsupported")
    doc: object = None
    binary = b""
    offset = 12
    while offset + 8 <= length:
        size, kind = struct.unpack_from("<II", data, offset)
        if offset + 8 + size > length:
            raise _bad("GLB chunk runs past the end of the file")
        body = data[offset + 8 : offset + 8 + size]
        if kind == _CHUNK_JSON:
            try:
                doc = json.loads(body)
            except (ValueError, RecursionError) as e:
                raise _bad(f"GLB JSON chunk is not JSON ({type(e).__name__})") from e
        elif kind == _CHUNK_BIN:
            binary = body
        offset += 8 + size + (-size % 4)
    if not isinstance(doc, dict):
        raise _bad("GLB has no JSON chunk")
    return {str(k): v for k, v in doc.items()}, binary


def _list(doc: dict[str, object], key: str) -> list[dict[str, object]]:
    raw = doc.get(key, [])
    if not isinstance(raw, list) or not all(isinstance(x, dict) for x in raw):
        raise _bad(f"GLB {key} is not a list of objects")
    return [{str(k): v for k, v in x.items()} for x in raw]


def _int(d: dict[str, object], key: str, default: int | None = None) -> int:
    v = d.get(key, default)
    if not isinstance(v, int) or isinstance(v, bool):
        raise _bad(f"GLB field {key!r} is not an integer")
    return v


def _accessor(
    doc: dict[str, object], binary: bytes, index: int
) -> tuple[tuple[float, ...], int]:
    """An accessor's values (flat) and its component count per element."""
    accessors, views = _list(doc, "accessors"), _list(doc, "bufferViews")
    if not 0 <= index < len(accessors):  # no negative (from the end) indexing
        raise _bad(f"GLB accessor {index} does not exist")
    acc = accessors[index]
    view_index = _int(acc, "bufferView")
    if not 0 <= view_index < len(views):
        raise _bad(f"GLB buffer view {view_index} does not exist")
    view = views[view_index]
    if _int(view, "buffer", 0) != 0:
        raise _bad("GLB data outside the binary chunk")
    code, size = _COMPONENT.get(_int(acc, "componentType"), ("", 0))
    if not code:
        raise _bad("GLB component type unsupported")
    width = {"SCALAR": 1, "VEC3": 3}.get(str(acc.get("type")), 0)
    if not width:
        raise _bad(f"GLB accessor type {acc.get('type')!r} unsupported")
    count = _int(acc, "count")
    start = _int(view, "byteOffset", 0) + _int(acc, "byteOffset", 0)
    stride = _int(view, "byteStride", 0) or size * width
    # Bounds up front: struct reads negative offsets from the END of the
    # buffer, so a bad offset or stride would decode other bytes silently.
    if (
        count < 0
        or start < 0
        or stride < size * width
        or (count and start + (count - 1) * stride + size * width > len(binary))
    ):
        raise _bad("GLB accessor reaches outside its binary data")
    values: list[float] = []
    fmt = f"<{width}{code}"
    for i in range(count):
        values.extend(
            float(v) for v in struct.unpack_from(fmt, binary, start + i * stride)
        )
    return tuple(values), width


def decode_glb(data: bytes) -> array[float]:
    """Flat corner coordinates of every triangle primitive, in mesh order."""
    doc, binary = _glb_chunks(data)
    out: array[float] = array("d")
    try:
        for mesh in _list(doc, "meshes"):
            prims = mesh.get("primitives", [])
            if not isinstance(prims, list):
                raise _bad("GLB primitives is not a list")
            for prim in prims:
                if not isinstance(prim, dict):
                    raise _bad("GLB primitive is not an object")
                p = {str(k): v for k, v in prim.items()}
                if _int(p, "mode", _TRIANGLES) != _TRIANGLES:
                    raise _bad("GLB primitive is not triangles")
                attrs = p.get("attributes")
                if not isinstance(attrs, dict):
                    raise _bad("GLB primitive has no attributes")
                positions, width = _accessor(
                    doc, binary, _int({str(k): v for k, v in attrs.items()}, "POSITION")
                )
                if width != 3:
                    raise _bad("GLB POSITION is not VEC3")
                if "indices" in p:
                    indices, _ = _accessor(doc, binary, _int(p, "indices"))
                    if not all(i.is_integer() for i in indices):
                        raise _bad("GLB indices are not integers")
                    order = [int(i) for i in indices]
                else:
                    order = list(range(len(positions) // 3))
                if len(order) % 3:
                    raise _bad("GLB index count is not a multiple of 3")
                vertices = len(positions) // 3
                if any(not 0 <= i < vertices for i in order):
                    raise _bad("a GLB index names a vertex that does not exist")
                for i in order:
                    out.extend(positions[3 * i : 3 * i + 3])
    except (IndexError, struct.error) as e:
        raise _bad(f"GLB data out of range ({type(e).__name__})") from e
    return out


@dataclass(frozen=True, slots=True)
class AnalysisMesh:
    """The triangles of one report's analysis mesh, part coordinates (mm).

    ``positions`` holds 9 floats per triangle (three corners). ``sha256`` is
    the digest of the downloaded bytes (the workspace cache key).
    """

    report_id: ReportId
    format: MeshFormat
    sha256: str
    positions: array[float] = field(repr=False, compare=False)

    @classmethod
    def decode(
        cls, data: bytes, *, fmt: MeshFormat, report_id: ReportId, sha256: str
    ) -> AnalysisMesh:
        positions = decode_stl(data) if fmt == "stl" else decode_glb(data)
        if not all(math.isfinite(v) for v in positions):
            raise _bad("a coordinate is not finite")
        return cls(report_id, fmt, sha256, positions)

    @property
    def triangle_count(self) -> int:
        return len(self.positions) // 9

    def triangle(self, index: int) -> Triangle:
        if not 0 <= index < self.triangle_count:
            raise IndexError(f"triangle {index} of {self.triangle_count}")
        p = self.positions[9 * index : 9 * index + 9]
        return (Vec3(p[0], p[1], p[2]), Vec3(p[3], p[4], p[5]), Vec3(p[6], p[7], p[8]))

    def triangles(self, region: Region) -> Iterator[Triangle]:
        """The region's triangles (its half-open range in this mesh)."""
        if (
            not 0
            <= region.triangle_start
            <= region.triangle_end
            <= (self.triangle_count)
        ):
            raise EngineError(
                "mesh_mismatch",
                f"Region {region.idx} triangles [{region.triangle_start}, "
                f"{region.triangle_end}) fall outside this mesh "
                f"({self.triangle_count} triangles)",
            )
        for i in range(region.triangle_start, region.triangle_end):
            yield self.triangle(i)

    def check(self, report: Report) -> None:
        """Raise ``mesh_mismatch`` unless this is ``report``'s mesh."""
        want = report.mesh_triangle_count
        if report.report_id != self.report_id or (
            want is not None and want != self.triangle_count
        ):
            raise EngineError(
                "mesh_mismatch",
                f"Mesh of report {self.report_id} ({self.triangle_count} triangles) "
                f"is not report {report.report_id}'s ({want} triangles)",
            )

    def summary(self) -> str:
        return (
            f"analysis mesh of report {self.report_id}: {self.triangle_count} "
            f"triangles ({self.format}, sha256={self.sha256[:12]})"
        )


def triangle_area(t: Triangle) -> float:
    return 0.5 * (t[1] - t[0]).cross(t[2] - t[0]).length()


__all__ = [
    "AnalysisMesh",
    "MeshFormat",
    "Triangle",
    "decode_glb",
    "decode_stl",
    "triangle_area",
]
