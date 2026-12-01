"""Analysis mesh decoding: malformed STL/GLB is refused, never misread."""

from __future__ import annotations

import json
import math
import random
import struct

import pytest

from camkit.engine.mesh import AnalysisMesh, decode_glb, decode_stl
from camkit.errors import EngineError
from camkit.ids import ReportId

TRI = ((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0))


def glb(
    *,
    indices: tuple[int, ...] = (0, 1, 2),
    accessor: dict[str, object] | None = None,
    view: dict[str, object] | None = None,
    json_chunk: bytes | None = None,
) -> bytes:
    """A one-primitive GLB: 3 float VEC3 positions, uint16 indices."""
    positions = b"".join(struct.pack("<3f", *p) for p in TRI)
    index_bytes = struct.pack(f"<{len(indices)}H", *indices)
    index_bytes += b"\0" * (-len(index_bytes) % 4)
    doc = {
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1}]}],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"}
            | (accessor or {}),
            {
                "bufferView": 1,
                "componentType": 5123,
                "count": len(indices),
                "type": "SCALAR",
            },
        ],
        "bufferViews": [
            {"buffer": 0, "byteOffset": 0, "byteLength": len(positions)} | (view or {}),
            {"buffer": 0, "byteOffset": len(positions), "byteLength": len(index_bytes)},
        ],
    }
    text = json_chunk if json_chunk is not None else json.dumps(doc).encode()
    text += b" " * (-len(text) % 4)
    binary = positions + index_bytes
    body = (
        struct.pack("<II", len(text), 0x4E4F534A)
        + text
        + struct.pack("<II", len(binary), 0x004E4942)
        + binary
    )
    return struct.pack("<4sII", b"glTF", 2, 12 + len(body)) + body


def stl(n: int = 2) -> bytes:
    facet = struct.pack("<3f", 0, 0, 1) + b"".join(struct.pack("<3f", *p) for p in TRI)
    return b"\0" * 80 + struct.pack("<I", n) + (facet + b"\0\0") * n


def test_wellformed_meshes_decode() -> None:
    assert list(decode_glb(glb())) == [c for p in TRI for c in p]
    assert len(decode_stl(stl(2))) == 18


@pytest.mark.parametrize(
    ("data", "why"),
    [
        (glb(indices=(0, 1, 7)), "index past the last vertex"),
        (glb(accessor={"byteOffset": -12}), "negative offset reads from the end"),
        (glb(view={"byteStride": -12}), "negative stride"),
        (glb(accessor={"count": 4}), "accessor longer than its data"),
        (glb(accessor={"bufferView": -1}), "negative view index"),
        (glb(json_chunk=b'{"meshes": ['), "truncated JSON chunk"),
        (glb(json_chunk=b"\xff\xfe"), "JSON chunk not UTF-8"),
        (glb()[:-8], "chunk runs past the file"),
    ],
    ids=lambda v: v if isinstance(v, str) else "",
)
def test_malformed_glb_is_refused(data: bytes, why: str) -> None:
    with pytest.raises(EngineError) as e:
        AnalysisMesh.decode(data, fmt="glb", report_id=ReportId("r"), sha256="x")
    assert e.value.code == "mesh_unreadable", why


def test_negative_primitive_index_is_refused() -> None:
    doc = json.loads(glb()[20 : 20 + struct.unpack_from("<I", glb(), 12)[0]])
    doc["meshes"][0]["primitives"][0]["indices"] = -1
    with pytest.raises(EngineError, match="mesh_unreadable"):
        decode_glb(glb(json_chunk=json.dumps(doc).encode()))


@pytest.mark.parametrize("fmt", ["stl", "glb"])
def test_random_corruption_decodes_cleanly_or_is_refused(fmt: str) -> None:
    """Property: any byte damage gives finite whole triangles or mesh_unreadable,
    never another exception."""
    rng = random.Random(20261130)
    good = stl(3) if fmt == "stl" else glb(indices=(0, 1, 2, 2, 1, 0))
    for _ in range(3000):
        data = bytearray(good)
        for _ in range(rng.randint(1, 6)):
            i = rng.randrange(len(data))
            data[i] = rng.randrange(256)
        if rng.random() < 0.2:
            data = data[: rng.randrange(len(data))]
        try:
            mesh = AnalysisMesh.decode(
                bytes(data),
                fmt="stl" if fmt == "stl" else "glb",
                report_id=ReportId("r"),
                sha256="x",
            )
        except EngineError as e:
            assert e.code == "mesh_unreadable"
            continue
        assert len(mesh.positions) % 9 == 0
        assert all(math.isfinite(v) for v in mesh.positions)
