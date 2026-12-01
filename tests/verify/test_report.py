"""Classifying findings on the box: the plan's (in Toolpath's motion) or the
import's (only, or worse, in Fusion's); what is not checked is listed, and
Fusion coverage is only judged with every operation's motion."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest
from cam_export.export_fakes import build, drill_pass, job, tool_json

from camkit.cam_export import CamExport
from camkit.geometry import Frame
from camkit.verify import (
    MotionReport,
    NotCheckedItem,
    OperationMotion,
    gcode,
    verify_motion,
)

from . import box
from .box import facing, operation, walls

MESH, REGIONS, NAMES = box.box()
PLUS_X, MINUS_Y = NAMES[(1, 0, 0)], NAMES[(0, -1, 0)]


def export() -> CamExport:
    j = job([drill_pass({"kind": "Drill"}), drill_pass({"kind": "Drill"})])
    j["tools"] = {
        "t": tool_json("FlatEndmill", 6.0, flute_length=10.0, length_below_holder=10.0),
        "tap": tool_json("CuttingTap", 5.0),
    }
    j["initial_stock"] = {
        "bounds": {"min": [-11, -11, -5], "max": [11, 11, 25]},
        "box": {
            "frame": {
                "origin": [-11, -11, -5],
                "x_axis": [1, 0, 0],
                "z_axis": [0, 0, 1],
            },
            "lower": [0, 0, 0],
            "upper": [22, 22, 30],
        },
    }
    return build(j)


def ops(
    walls_offset: float | None = None, skip: str | None = None, source: str = "toolpath"
) -> list[OperationMotion]:
    off = {} if walls_offset is None else {"+x": walls_offset}
    out = [
        replace(operation([facing()], "face"), action=0),
        replace(operation(walls(off, skip), "walls"), action=1),
    ]
    if source == "fusion":
        out = [replace(m, source="fusion", name=f"F {m.name}") for m in out]
    return out


def check(
    toolpath: list[OperationMotion],
    fusion: list[OperationMotion] | None = None,
    skipped: tuple[NotCheckedItem, ...] = (),
) -> MotionReport:
    return verify_motion(
        box.surface(MESH, REGIONS),
        export(),
        toolpath=toolpath,
        fusion=fusion,
        fusion_not_checked=skipped,
    )


def kinds(r: MotionReport, kind: str) -> list[tuple[str, str, int | None]]:
    return [(f.source, f.origin, f.region) for f in r.findings if f.kind == kind]


def test_a_gouge_only_in_fusion_is_the_imports() -> None:
    r = check(ops(), ops(walls_offset=2.0, source="fusion"))
    assert kinds(r, "gouge") == [("fusion", "import", PLUS_X)]
    g = next(f for f in r.findings if f.kind == "gouge")
    assert g.severity == "error" and g.operation == "F walls"
    assert g.depth_mm == pytest.approx(1.0, abs=0.05)
    assert r.max_gouge_mm("toolpath") == 0.0


def test_a_problem_in_both_is_the_plans_once() -> None:
    r = check(ops(skip="-y"), ops(skip="-y", source="fusion"))
    assert kinds(r, "uncut") == [("toolpath", "plan", MINUS_Y)]


def test_worse_in_fusion_is_kept_as_the_imports() -> None:
    r = check(ops(walls_offset=2.5), ops(walls_offset=2.0, source="fusion"))
    assert kinds(r, "gouge") == [
        ("toolpath", "plan", PLUS_X),
        ("fusion", "import", PLUS_X),
    ]
    worse = next(f for f in r.findings if f.kind == "gouge" and f.source == "fusion")
    assert worse.detail.startswith("worse in Fusion")


def test_an_unmatched_operation_is_not_checked_and_blocks_coverage() -> None:
    """(e) vibe-kit skipped operations it could not match (held 3+2 setups)
    without a word; here they are listed and Fusion coverage is not judged."""
    fusion = ops(skip="-y", source="fusion")
    fusion[1] = replace(fusion[1], action=None)
    r = check(ops(), fusion)
    subjects = [(n.source, n.subject) for n in r.not_checked]
    assert ("fusion", "F walls") in subjects
    assert ("fusion", "coverage") in subjects
    assert kinds(r, "uncut") == []  # the walls' Fusion motion is missing
    assert "partial" in r.confidence


def test_unposted_and_unreadable_operations_are_listed() -> None:
    fusion = ops(source="fusion")
    fusion[0] = replace(fusion[0], unread=("rotary axis positions at line 12",))
    skipped = (NotCheckedItem("F drill", "fusion", "not posted (no_toolpath)"),)
    r = check(ops(), fusion, skipped)
    reasons = {n.subject: n.reason for n in r.not_checked}
    assert "rotary axis" in reasons["F face"]
    assert reasons["F drill"] == "not posted (no_toolpath)"
    checked = {o.name: o.checked for o in r.operations}
    assert "F face" not in checked  # never measured
    assert checked["F walls"]


def test_a_tool_without_a_profile_is_listed() -> None:
    tap = replace(operation([facing()], "tap", tool="tap"), action=0)
    r = check([tap])
    assert [(n.subject, n.source) for n in r.not_checked] == [("tap", "toolpath")]
    assert not next(o for o in r.operations if o.name == "tap").checked


def test_no_cutting_move_is_a_no_motion_finding() -> None:
    empty = replace(operation([facing()], "air", kind=box.RAPID), action=0)
    r = check([empty])
    assert ("toolpath", "plan", None) in kinds(r, "no_motion")
    assert r.summary().count("not verified") == 1


def _posted(text: str, name: str) -> OperationMotion:
    return gcode.posted_motion(
        gcode.parse(text), Frame.world(), name=name, action=1, setup=0, tool="t",
        axial_stock=0.0, radial_stock=0.0, tolerance=0.0,
    )  # fmt: skip


def test_a_fusion_rapid_through_the_part_is_checked() -> None:
    """(b) vibe-kit dropped posted rapids; a G0 through the part is now a
    rapid collision on the import."""
    rapid = _posted("G90\nG0 X-15 Y0 Z0\nG0 X15\n", "F rapid")
    r = check(ops(), [*ops(source="fusion"), rapid])
    hits = [f for f in r.findings if f.kind == "rapid_collision"]
    assert hits and {(f.source, f.origin, f.operation) for f in hits} == {
        ("fusion", "import", "F rapid")
    }


def test_a_posted_3_plus_2_program_is_checked_on_its_tilted_axis() -> None:
    """(c) a G68.2 tilted plane (Euler 90, 90, 0: tool axis +X) plunging
    0.1 mm into the +X face reads as a 0.1 mm gouge there."""
    tilted = _posted(
        "G90\nG68.2 X0 Y0 Z0 I90 J90 K0\nG53.1\nG0 X0 Y0 Z15\nG1 Z9.9 F100\nG0 Z15\nG69\n",
        "F tilted",
    )
    np.testing.assert_allclose(tilted.paths[0].axis, [1, 0, 0], atol=1e-12)
    r = check(ops(), [*ops(source="fusion"), tilted])
    g = [f for f in r.findings if f.kind == "gouge"]
    assert [(f.region, f.operation, f.origin) for f in g] == [
        (PLUS_X, "F tilted", "import")
    ]
    assert g[0].depth_mm == pytest.approx(0.1, abs=0.01)
