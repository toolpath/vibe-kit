"""The reader against a real export (plate A, top-first plan 71dc3d2f, tp-rs
0.36.0, recorded 2026-11-30), its strictness, and the plan join."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from toolpath.generated.models import PlanResponse

from camkit._json import DecodeError
from camkit.cam_export import CamExport, CamExportError, MillingAction, read
from camkit.cam_export.records import (
    ContourTactic,
    DrillCycleTactic,
    FaceTactic,
    FloorTactic,
    RoughTactic,
)
from camkit.cam_export.translate import (
    CurveSelection,
    PointSelection,
    join_plan,
    translate_setups,
)
from camkit.cam_export.translate.passes import floor_levels
from camkit.cam_export.translate.tools import fusion_tool, tool_origins
from camkit.engine import Features, Records, Region, Report, _decode
from camkit.engine.records import FusionToolSource
from camkit.geometry import Vec3
from camkit.ids import JobId, PartId, RegionIndex, ReportId

FIXTURES = Path(__file__).parents[1] / "fixtures" / "plate" / "cam_export"
ZIP = FIXTURES / "plate_a_top.zip"


def report(*directions: Vec3) -> Report:
    return Report(
        part_id=PartId("2d9598ee-c31b-4529-bfcc-ac401c74045b"),
        report_id=ReportId("r"),
        job_id=JobId("j"),
        kernel_version="0.36.0",
        preparation_id="c21fdbd2887ebd6c",
        source_digest="d",
        filename=None,
        features=Features([]),
        regions=Records(
            [Region(RegionIndex(0), "Plane", 1.0, 0)],
            key=lambda g: g.idx,
            label="region",
        ),
        candidate_directions=directions,
        added_directions=(),
        discovered_directions=(),
        bounding_box_mm=None,
    )


@pytest.fixture(scope="module")
def export() -> CamExport:
    return read(ZIP)


def test_reads_the_real_plate_export(export: CamExport) -> None:
    assert (export.format_version, export.producer) == (2, "0.36.0")
    assert export.is_calculated
    assert export.part.step == "part.step"
    assert export.initial_stock.bounds_min == Vec3(-25, -20, -10)
    assert export.initial_stock.box is not None
    assert len(export.tools) == 3
    assert {f.type for f in export.features.values()} == {
        "BlindHole",
        "ThroughHole",
        "Face",
        "Pocket",
    }
    [setup] = export.milling_setups()
    assert setup.wcs.z_axis == Vec3(0, 0, 1)
    actions = export.milling_actions()
    assert [a.intent for a in actions] == [
        "FacingRough",
        "AdaptiveRough",
        "FinishFacing",
        "FinishFloor",
        "FinishWall",
        "Finish",
        "Finish",
    ]
    kinds = [type(a.plan.tactic) for a in actions if a.plan is not None]
    assert kinds == [
        FaceTactic,
        RoughTactic,
        FaceTactic,
        FloorTactic,
        ContourTactic,
        DrillCycleTactic,
        DrillCycleTactic,
    ]


def test_pocket_actions_share_one_sheet_of_nine_faces(export: CamExport) -> None:
    pocket = [a for a in export.milling_actions() if a.plan and a.plan.sheets]
    assert [a.intent for a in pocket] == ["AdaptiveRough", "FinishFloor", "FinishWall"]
    sheets = {export.sheet_step(a) for a in pocket}
    assert len(sheets) == 1
    [step] = sheets
    assert step is not None
    text = step.decode()
    assert text.count("ADVANCED_FACE") == 9
    assert "OPEN_SHELL" in text and "SI_UNIT(.MILLI.,.METRE.)" in text
    # The pocket floor at z -4, the one up-facing flat in the sheet.
    floor = next(a for a in pocket if a.intent == "FinishFloor")
    wcs = export.setup_of(floor).wcs
    assert floor_levels(text, wcs, -4.1, 0.0) == pytest.approx((-4.0,))


def test_toolpath_sidecars_decode(export: CamExport) -> None:
    for a in export.milling_actions():
        tp = export.toolpath(a)
        assert tp is not None
        assert len(tp.points) == len(tp.feed_rates) == len(tp.rapid)
        assert tp.sections[-1].end == len(tp.points)


def test_every_real_pass_translates(export: CamExport) -> None:
    [setup] = translate_setups(export)
    got = [
        (t.pass_.name, [op.strategy for op in t.operations], t.unmapped)
        for t in setup.passes
    ]
    assert got == [
        ("1 FacingRough", ["face"], None),
        ("2 AdaptiveRough", ["adaptive"], None),
        ("3 FinishFacing", ["face"], None),
        ("4 FinishFloor", ["flat"], None),
        ("5 FinishWall", ["contour2d"], None),
        ("6 Finish", ["drill"], None),
        ("7 Finish", ["drill"], None),
    ]
    by_name = {t.pass_.name: t.operations for t in setup.passes}
    [through] = by_name["6 Finish"]
    assert isinstance(through.selection, PointSelection)
    assert len(through.selection.points) == 2
    assert through.parameters["cycleType"] == "'deep-drilling'"
    [wall] = by_name["5 FinishWall"]
    assert isinstance(wall.selection, CurveSelection)
    assert all(c.reversed for c in wall.selection.chains)
    # Heights: all five, WCS z.
    for name in ("clearance", "retract", "feed", "top", "bottom"):
        assert wall.optional[f"{name}Height_mode"] == "'from wcs'"


def test_plan_join_and_tool_origins(export: CamExport) -> None:
    body = json.loads((FIXTURES / "plate_a_top_plan.json").read_text())
    plan = _decode.plan(PlanResponse.from_dict(body), report=report(Vec3(0, 0, 1)))
    joins = join_plan(export, plan)
    assert len(joins) == 7
    assert all(j.problem is None and j.action_id is not None for j in joins)
    origins = tool_origins(export, plan)
    entries = {
        k: o.library_source.entry
        for k, o in origins.items()
        if o.library_source is not None
    }
    assert entries == {
        "f16fc51603b85bc2": 4,
        "9febe7b3dc4b2837": 1,
        "2a98821ad5ece5d1": 2,
    }
    assert all(isinstance(o.library_source, FusionToolSource) for o in origins.values())
    drill = next(o.tool for o in origins.values() if o.tool.name == "Fixture drill 6mm")
    built = fusion_tool(drill, 1)
    assert built["type"] == "drill"
    geometry = built["geometry"]
    assert isinstance(geometry, dict) and geometry["SIG"] == 118.0


# --------------------------------------------------------------- strictness


def _rezip(edit: dict[str, bytes | None]) -> bytes:
    src = zipfile.ZipFile(ZIP)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as out:
        for info in src.infolist():
            data = edit.get(info.filename, src.read(info))
            if data is not None:
                out.writestr(info.filename, data)
        for name, data in edit.items():
            if name not in src.namelist() and data is not None:
                out.writestr(name, data)
    return buf.getvalue()


def _job_edit(change: object) -> bytes:
    job = json.loads(zipfile.ZipFile(ZIP).read("job.json"))
    assert callable(change)
    change(job)
    return _rezip({"job.json": json.dumps(job).encode()})


def test_a_missing_field_names_its_path() -> None:
    def drop(job: dict[str, list[dict[str, dict[str, object]]]]) -> None:
        del job["actions"][3]["heights"]["top"]

    with pytest.raises(DecodeError, match=r"job\.actions\[3\]\.heights\.top"):
        read(_job_edit(drop))


def test_an_unknown_enum_value_is_refused() -> None:
    def bad(job: dict[str, list[dict[str, object]]]) -> None:
        job["actions"][1]["cut_direction"] = "Sideways"

    with pytest.raises(
        DecodeError, match=r"cut_direction: expected one of Climb, Both"
    ):
        read(_job_edit(bad))


def test_extra_fields_and_unknown_families_are_tolerated() -> None:
    def extra(job: dict[str, object]) -> None:
        job["future"] = {"anything": 1}
        actions = job["actions"]
        assert isinstance(actions, list)
        actions[0]["new_field"] = True
        actions[0]["tactic"] = {"family": "Engrave", "glyphs": []}

    e = read(_job_edit(extra))
    first = e.actions[0]
    assert isinstance(first, MillingAction) and first.plan is not None
    assert type(first.plan.tactic).__name__ == "UnknownTactic"


def test_wrong_artifact_format_or_missing_entries_are_refused() -> None:
    with pytest.raises(CamExportError, match="Not a zip"):
        read(b"not a zip")
    manifest = json.dumps({"artifact": "cam_export", "format_version": 3}).encode()
    with pytest.raises(CamExportError, match="format 2"):
        read(_rezip({"manifest.json": manifest}))
    with pytest.raises(CamExportError, match=r"surfaces/1\.step"):
        read(_rezip({"surfaces/1.step": None}))


# ------------------------------------------------- zip and sidecar hardening


def test_an_entry_inflating_past_its_stated_size_is_refused() -> None:
    """A zip bomb states a small size; zipfile stops there and fails the CRC,
    which must surface as the reader's own error, not ``BadZipFile``."""
    data = bytearray(_rezip({"toolpaths/0.bin": bytes(4096)}))
    name = b"toolpaths/0.bin"
    pos = data.find(b"PK\x01\x02")
    while data[pos + 46 : pos + 46 + len(name)] != name:
        pos = data.find(b"PK\x01\x02", pos + 4)
        assert pos > 0
    # The central directory's uncompressed size: 16 bytes, of 4096 stored.
    data[pos + 24 : pos + 28] = (16).to_bytes(4, "little")
    with pytest.raises(CamExportError, match=r"toolpaths/0\.bin"):
        read(bytes(data))


def test_entries_together_past_the_total_budget_are_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from camkit.cam_export import reader

    stated = sum(i.file_size for i in zipfile.ZipFile(ZIP).infolist())
    monkeypatch.setattr(reader, "MAX_TOTAL_BYTES", stated + 1_000)
    read(_rezip({"pad/a": bytes(600)}))  # each entry, and the sum, within
    with pytest.raises(CamExportError, match="too large"):
        read(_rezip({"pad/a": bytes(600), "pad/b": bytes(600)}))


def test_a_name_twice_in_the_zip_is_refused() -> None:
    import warnings

    buf = io.BytesIO(_rezip({}))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with zipfile.ZipFile(buf, "a") as z:
            z.writestr("job.json", b"{}")
    with pytest.raises(CamExportError, match="twice"):
        read(buf.getvalue())


def test_a_manifest_that_is_not_utf8_is_refused() -> None:
    with pytest.raises(CamExportError, match="UTF-8"):
        read(_rezip({"manifest.json": b"\xff\xfe{}"}))


def _sidecar_edit(change: object) -> CamExport:
    def edit(job: dict[str, list[dict[str, dict[str, object]]]]) -> None:
        assert callable(change)
        change(job["actions"][0]["toolpath"])

    return read(_job_edit(edit))


def _first_toolpath(e: CamExport) -> object:
    return e.toolpath(e.milling_actions()[0])


@pytest.mark.parametrize(
    ("change", "match"),
    [
        # A zero width: the decoder's range step.
        (lambda t: t["columns"][2].update(width=0), "width 0"),
        # Points one wide (as many bytes): no Vec3 from them.
        (
            lambda t: t["columns"][0].update(
                width=1, count=3 * t["columns"][0]["count"]
            ),
            "widths",
        ),
        # Columns of different counts (as many bytes): points without feeds.
        (
            lambda t: (
                t["columns"][0].update(count=t["columns"][0]["count"] - 1),
                t["columns"][1].update(count=t["columns"][1]["count"] + 2),
                t["columns"][2].update(count=t["columns"][2]["count"] + 2),
            ),
            "counts",
        ),
        # A section past the points.
        (lambda t: t["sections"][-1]["points"].__setitem__(1, 10**6), "past its"),
        # Fewer points than the file holds: the layout is not the file's.
        (
            lambda t: [c.update(count=c["count"] - 1) for c in t["columns"]],
            "bytes of",
        ),
    ],
)
def test_a_sidecar_that_disagrees_with_its_columns_is_refused(
    change: object, match: str
) -> None:
    e = _sidecar_edit(change)
    with pytest.raises(CamExportError, match=match):
        _first_toolpath(e)


# ------------------------------------------------------------ plan join


def _plate_plan() -> object:
    body = json.loads((FIXTURES / "plate_a_top_plan.json").read_text())
    return body


def test_a_missing_action_refuses_the_order_join_rather_than_shifting() -> None:
    """Plate A's rough, floor and wall share a tool and the pocket's tag: with
    the floor gone from the plan, order alone joined the export's floor to the
    plan's wall and the wall to nothing, the first without a problem."""
    export = read(ZIP)
    body = json.loads((FIXTURES / "plate_a_top_plan.json").read_text())
    actions = body["setups"][0]["actions"]
    assert [a["intent"] for a in actions][3] == "FinishFloor"
    del actions[3]
    plan = _decode.plan(PlanResponse.from_dict(body), report=report(Vec3(0, 0, 1)))
    joins = join_plan(export, plan)
    assert len(joins) == 7
    assert all(j.action_id is None for j in joins)
    assert all(j.problem is not None and "7 actions" in j.problem for j in joins)


def test_another_setup_direction_refuses_the_join() -> None:
    export = read(ZIP)
    body = json.loads((FIXTURES / "plate_a_top_plan.json").read_text())
    body["setups"][0]["direction"] = {"x": 0, "y": 0, "z": -1}
    plan = _decode.plan(
        PlanResponse.from_dict(body), report=report(Vec3(0, 0, 1), Vec3(0, 0, -1))
    )
    joins = join_plan(export, plan)
    assert all(j.action_id is None and j.problem for j in joins)


def test_a_tag_the_export_pads_with_zeros_joins_the_plans() -> None:
    """The export writes tags as 16 hex digits; the API serves them without
    leading zeros. A pocket tag with one leading zero joins all the same."""
    old, padded, served = "8d551bf6db7931e8", "0d551bf6db7931e8", "d551bf6db7931e8"

    def pad(job: dict[str, Any]) -> None:
        job["features"][padded] = job["features"].pop(old)
        for a in job["actions"]:
            a["features"] = [padded if t == old else t for t in a["features"]]

    export = read(_job_edit(pad))
    assert served in export.features
    milling = [a for a in export.actions if isinstance(a, MillingAction)]
    assert served in {t for a in milling for t in a.features}
    body = json.loads((FIXTURES / "plate_a_top_plan.json").read_text())
    for a in body["setups"][0]["actions"]:
        a["featureTags"] = [served if t == old else t for t in a["featureTags"]]
    plan = _decode.plan(PlanResponse.from_dict(body), report=report(Vec3(0, 0, 1)))
    assert [j.problem for j in join_plan(export, plan)] == [None] * 7


def test_a_toolpath_point_that_is_not_finite_is_refused() -> None:
    import struct

    data = bytearray(zipfile.ZipFile(ZIP).read("toolpaths/0.bin"))
    data[8:16] = struct.pack("<d", float("nan"))  # the first point's y
    e = read(_rezip({"toolpaths/0.bin": bytes(data)}))
    with pytest.raises(CamExportError, match="not finite"):
        _first_toolpath(e)
