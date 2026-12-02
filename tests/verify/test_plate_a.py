"""Plate A end to end: Toolpath's own motion from the recorded CAM export, and
Fusion's motion as posted live from "CAM Kit executor plate X" (Fusion
2706.1.17, generic FANUC post, ``fixtures/plate/verify``), against the
recorded analysis mesh. No Engine or Fusion calls."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import pytest
from maps import plate

from camkit._json import JSONValue
from camkit.fusion.post import PostRun, post_operations
from camkit.geometry import Vec3
from camkit.verify import MotionReport
from camkit.workspace.motion_check import check_motion

POSTS = plate.PLATE / "verify"
EXPECTED = {0, 2, 3, 4, 5, 19, 20}
"""Out of play: the four sides (ToolsRefused), and the issue's three
unattributed regions (bottom, side blind hole) inferred by count and area."""


class RecordedHost:
    """Answers ``kit_post`` with the live payload, files in the fixture."""

    def __init__(self) -> None:
        self.calls: list[Mapping[str, JSONValue]] = []

    def call(
        self,
        tool: str,
        arguments: Mapping[str, JSONValue] | None = None,
        *,
        document: str | None = None,
        timeout_s: float | None = None,
    ) -> JSONValue:
        assert tool == "kit_post" and arguments is not None
        self.calls.append(arguments)
        payload = json.loads((POSTS / "kit_post.json").read_text())["payload"]
        payload["out_dir"] = str(POSTS / "posts")
        for row in payload["operations"]:
            row["file"] = str(POSTS / "posts" / row["file"])
        out: JSONValue = payload
        return out


def posted() -> PostRun:
    return post_operations(
        RecordedHost(),
        [3, 4, 5, 6, 7, 8, 9],
        workspace_id="executor-live-plate-x",
        artifacts_dir=Path("/unused/artifacts"),
        target="",
        revision="e2636301-fcd2-4ae9-93ab-11623110bfdb",
    )


@pytest.fixture(scope="module")
def result() -> MotionReport:
    r = plate.report()
    return check_motion(plate.export(), r, plate.plan(r), plate.mesh(), posted=posted())


def test_both_motions_are_checked(result: MotionReport) -> None:
    assert result.sources == ("toolpath", "fusion")
    assert [o.checked for o in result.operations] == [True] * 14
    assert result.not_checked == ()
    assert result.confidence.startswith("high:")
    fusion = [o for o in result.operations if o.source == "fusion"]
    assert [o.action for o in fusion] == [0, 1, 2, 3, 4, 5, 6]


def test_no_gouge_contact_or_collision(result: MotionReport) -> None:
    bad = {"gouge", "shank_contact", "holder_contact", "rapid_collision"}
    assert [f for f in result.findings if f.kind in bad] == []
    assert result.errors == ()


def test_out_of_play_regions_are_expected_unmachined(result: MotionReport) -> None:
    assert {e.region for e in result.expected_unmachined} == EXPECTED
    stated = {e.region for e in result.expected_unmachined if e.confidence == "stated"}
    assert stated == {2, 3, 4, 5}
    assert all(not e.measured_machined for e in result.expected_unmachined)


def test_the_blind_hole_drill_point_is_the_plans_uncut(result: MotionReport) -> None:
    """The 5 mm drill (118 degrees) stops its tip at the hole's flat bottom
    (z -6): the bottom and the lowest ~1.5 mm of wall stay uncut, in
    Toolpath's motion and (so attributed to the plan) in Fusion's."""
    uncut = [f for f in result.findings if f.kind == "uncut"]
    assert {(f.region, f.origin, f.source) for f in uncut} == {
        (8, "plan", "toolpath"),
        (9, "plan", "toolpath"),
    }
    wall = next(f for f in uncut if f.region == 9)
    assert wall.area_mm2 == pytest.approx(2 * 3.14159 * 2.5 * 1.5, rel=0.1)
    assert wall.operation == "6 Finish"


def test_finishing_passes_agree_and_roughs_differ(result: MotionReport) -> None:
    verdicts = {d.action: d.verdict for d in result.deviations}
    assert verdicts == {
        0: "differ",  # Fusion lays out its own facing passes
        1: "differ",  # Fusion regenerates the adaptive
        2: "differ",
        3: "agree",
        4: "agree",
        5: "agree",
        6: "agree",
    }
    wall = next(d for d in result.deviations if d.action == 4)
    assert wall.toolpath_to_fusion is not None
    assert wall.toolpath_to_fusion.p95_mm < 0.03
    assert all(f.severity == "info" for f in result.findings if f.kind == "deviation")


def test_a_wall_pass_moved_1mm_is_the_imports_gouge() -> None:
    """The known case: Fusion's wall finish 1 mm off reads as a ~1 mm gouge
    on the import, with the plan's own motion still clean."""
    run = posted()
    rows = tuple(
        replace(o, wcs_world=replace(o.wcs_world, origin=Vec3(1.0, 0.0, 0.0)))
        if o.operation_id == 7 and o.wcs_world is not None
        else o
        for o in run.operations
    )
    r = plate.report()
    moved = check_motion(
        plate.export(),
        r,
        plate.plan(r),
        plate.mesh(),
        posted=replace(run, operations=rows),
    )
    gouges = [f for f in moved.findings if f.kind == "gouge"]
    assert gouges and all(f.origin == "import" for f in gouges)
    assert max(f.depth_mm or 0.0 for f in gouges) == pytest.approx(1.0, abs=0.05)
    assert {f.operation for f in gouges} == {"5 FinishWall"}


def test_summary_states_what_is_not_verified(result: MotionReport) -> None:
    text = result.summary()
    assert "collision-free" in text and "Fixtures" in text
    assert "Stock removal" in text and "kinematics" in text
    assert json.dumps(result.to_json())


def test_findings_name_their_fusion_faces_through_the_maps() -> None:
    """With the plate's maps (live probe, recorded), each region finding names
    the Fusion face it is on: plate A's region i is face 20 - i."""
    from maps.test_build import build

    r = plate.report()
    result = check_motion(plate.export(), r, plate.plan(r), plate.mesh(), maps=build())
    wall = next(f for f in result.findings if f.kind == "uncut" and f.region == 9)
    assert [(f.index, f.confidence) for f in wall.faces] == [(11, "high")]
    assert wall.features == ("3c3886665135981c",)
    assert "face 11:high" in wall.line()


class EmptyAdaptiveHost(RecordedHost):
    """The adaptive came back empty: Fusion has no path for it, so it is not
    posted (the add-in's ``no_toolpath``, with the state facts it read)."""

    def call(
        self,
        tool: str,
        arguments: Mapping[str, JSONValue] | None = None,
        *,
        document: str | None = None,
        timeout_s: float | None = None,
    ) -> JSONValue:
        payload = super().call(tool, arguments, document=document)
        assert isinstance(payload, dict)
        rows = payload["operations"]
        assert isinstance(rows, list)
        for row in rows:
            assert isinstance(row, dict)
            if row["operation_id"] == 4:
                for key in ("file", "sha256", "bytes"):
                    row.pop(key, None)
                row["status"] = "no_toolpath"
                row["state"] = {
                    "operation_state": 0,
                    "is_toolpath_valid": True,
                    "has_toolpath": False,
                }
        return payload


def test_an_empty_fusion_path_is_checked_as_no_motion() -> None:
    # Review r1: an empty path posted as no_toolpath went to not_checked, so a
    # rough Fusion found already cleared left Fusion's coverage unjudged.
    r = plate.report()
    run = post_operations(
        EmptyAdaptiveHost(),
        [3, 4, 5, 6, 7, 8, 9],
        workspace_id="executor-live-plate-x",
        artifacts_dir=Path("/unused/artifacts"),
        target="",
        revision="e2636301-fcd2-4ae9-93ab-11623110bfdb",
    )
    got = check_motion(plate.export(), r, plate.plan(r), plate.mesh(), posted=run)
    assert got.not_checked == ()
    fusion = [o for o in got.operations if o.source == "fusion"]
    assert [o.action for o in fusion] == [0, 1, 2, 3, 4, 5, 6]
    assert all(o.checked for o in fusion)
    [empty] = [
        f for f in got.findings if f.kind == "no_motion" and f.source == "fusion"
    ]
    assert (empty.operation_id, empty.action) == (4, 1)
