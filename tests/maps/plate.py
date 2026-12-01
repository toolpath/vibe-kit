"""Recorded plate A fixtures for the map tests.

- ``maps/plate_a_part.json``: ``GET /v1/parts/{id}`` of plate A's analysis
  (report 93fde222, preparation c21fdbd2887ebd6c, kernel 0.36.0), URLs removed.
- ``maps/plate_a_analysis.{stl,glb}``: its analysis mesh (1822 triangles).
- ``maps/plate_a_probe_live.json``: the region samples, the live ``kit_probe``
  answers and the faces of the live body (revision 95d5e7ba), Fusion
  2706.1.17.
- ``kit_faces.json``: the same plate's faces (revision d8ea030d, same geometry).
- ``cam_export/plate_a_top*``: the top-first plan 71dc3d2f and its CAM export.
"""

from __future__ import annotations

import json
from pathlib import Path

from toolpath.generated.models import PartResponse, PlanResponse

from camkit.cam_export import CamExport
from camkit.cam_export import read as read_export
from camkit.engine import Plan, Report, _decode
from camkit.engine.mesh import AnalysisMesh
from camkit.fusion.probe import ProbeHit
from camkit.fusion.records import Face, FaceSet, ToolLibrary
from camkit.geometry import Vec3
from camkit.ids import RegionIndex
from camkit.maps import RegionSample

ROOT = Path(__file__).resolve().parents[2]
PLATE = ROOT / "tests" / "fixtures" / "plate"
MAPS = PLATE / "maps"
LIBRARY_BYTES = (ROOT / "examples" / "fixture" / "shop-library.json").read_bytes()
LIBRARY_ID = "92a58884-3d8b-4d7f-b0bc-d4967576a011"

POCKET = "95c4ad6e00e89c2e"
FACING = "8d551bf6db7931e8"
THROUGH_HOLES = ("dd36dbf383759577", "3d3c2feb2d3fd8e6")
BLIND_HOLE = "3c3886665135981c"

# Ground truth from the recorded data, independent of the probe:
# - region areas and shape kinds against the faces' (bottom 1767.6 vs 1767.45,
#   top 1569.9 vs 1569.55, sides 380/480/367.5/480, cylinders r=3 depth 10 ...);
# - the plan's planSpec: pocket regions 10..18, through holes 6 and 7, blind
#   hole 8 and 9, facing region 1;
# - the kit's live bindings of plate A (bindings.evidence): pocket floor 10
#   and walls 2..9, holes 11 (blind), 13 and 14 (through).
# Together they fix every region: plate A's regions number the faces in the
# reverse of Fusion's (and STEP's) face order.
EXPECTED_FACE = {RegionIndex(i): 20 - i for i in range(21)}


def part_dict() -> dict[str, object]:
    d = json.loads((MAPS / "plate_a_part.json").read_text())
    assert isinstance(d, dict)
    return d


def report() -> Report:
    return _decode.report(PartResponse.from_dict(part_dict()), source_digest="919ac91b")


def mesh(fmt: str = "stl") -> AnalysisMesh:
    data = (MAPS / f"plate_a_analysis.{fmt}").read_bytes()
    r = report()
    return AnalysisMesh.decode(
        data, fmt="stl" if fmt == "stl" else "glb", report_id=r.report_id, sha256="m"
    )


def faces_of(value: object) -> FaceSet:
    assert isinstance(value, dict)
    rows = value["faces"]
    assert isinstance(rows, list)
    return FaceSet(
        str(value["occurrence_path"]),
        str(value["body_name"]),
        str(value["body_revision"]),
        tuple(Face.decode(r, f"faces[{i}]") for i, r in enumerate(rows)),
    )


def kit_faces() -> FaceSet:
    return faces_of(json.loads((PLATE / "kit_faces.json").read_text()))


def live() -> tuple[tuple[RegionSample, ...], tuple[ProbeHit, ...], FaceSet]:
    d = json.loads((MAPS / "plate_a_probe_live.json").read_text())
    samples = tuple(
        RegionSample(RegionIndex(r), Vec3(*p), w) for r, p, w in d["samples"]
    )
    hits = tuple(ProbeHit.decode(h, "hits") for h in d["hits"])
    return samples, hits, faces_of(d["faces"])


def plan(r: Report | None = None) -> Plan:
    raw = json.loads((PLATE / "cam_export" / "plate_a_top_plan.json").read_text())
    return _decode.plan(PlanResponse.from_dict(raw), report=r or report())


def export() -> CamExport:
    return read_export(PLATE / "cam_export" / "plate_a_top.zip")


def document_library(data: bytes = LIBRARY_BYTES) -> ToolLibrary:
    import hashlib

    return ToolLibrary.decode(
        {
            "source": "document",
            "url": None,
            "json": data.decode(),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    )
