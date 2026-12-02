"""Classifying findings on the box: the plan's (in Toolpath's motion) or the
import's (only, or worse, in Fusion's); what is not checked is listed, and
Fusion coverage is only judged with every operation's motion."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest
from cam_export.export_fakes import build, drill_pass, job, tool_json
from maps import plate

from camkit.cam_export import CamExport
from camkit.engine import Feature, Features, Plan, Records, Region, Report
from camkit.engine.records import TrimmedFeature
from camkit.geometry import Frame, Vec3
from camkit.ids import (
    FeatureId,
    FeatureTag,
    JobId,
    PartId,
    PlanId,
    RegionIndex,
    ReportId,
)
from camkit.verify import (
    CheckParameters,
    Finding,
    MotionReport,
    NotCheckedItem,
    OperationMotion,
    gcode,
    verify_motion,
)
from camkit.verify.check import RegionResult
from camkit.verify.report import _against_toolpath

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


# ------------------------------------------- from vibe-kit's report tests

ABOVE = np.array([[0.0, 0.0, 30.0], [1.0, 0.0, 30.0]])


def box_report(*features: tuple[str, int]) -> Report:
    """The box's regions, and ``features`` as (tag, region) pairs."""
    return Report(
        part_id=PartId("box"),
        report_id=ReportId("box"),
        job_id=JobId("j"),
        kernel_version="0.36.0",
        preparation_id="p",
        source_digest="d",
        filename=None,
        features=Features(
            Feature(
                FeatureId(f"id-{tag}"),
                FeatureTag(tag),
                "Pocket",
                (RegionIndex(region),),
                Vec3(0, 0, 1),
            )
            for tag, region in features
        ),
        regions=Records(REGIONS, key=lambda g: g.idx, label="region"),
        candidate_directions=(Vec3(0, 0, 1),),
        added_directions=(),
        discovered_directions=(),
        bounding_box_mm=None,
    )


def test_an_uncut_region_names_the_operation_with_no_toolpath() -> None:
    """vibe-kit ``test_an_unmachined_region_names_the_action_without_a_toolpath``:
    the export's actions are both for feature ``f``, which is the -y wall; the
    walls skip it and ``0 Finish`` has no cutting move."""
    empty = replace(operation([ABOVE], "0 Finish", kind=box.RAPID), action=1)
    r = verify_motion(
        box.surface(MESH, REGIONS),
        export(),
        toolpath=[*ops(skip="-y"), empty],
        report=box_report(("f", MINUS_Y)),
    )
    [uncut] = [f for f in r.findings if f.kind == "uncut"]
    assert (uncut.region, uncut.operation, uncut.action) == (MINUS_Y, "0 Finish", 1)
    assert uncut.detail.endswith("; no toolpath: 0 Finish")
    assert ("toolpath", "plan", None) in kinds(r, "no_motion")


def _plan_trimming(report: Report, tag: str, region: int) -> Plan:
    """A plan that reads feature ``tag`` (on ``region``) as trimmed: the report
    does not list it."""
    return Plan(
        plan_id=PlanId("plan"),
        part_id=report.part_id,
        job_id=report.job_id,
        report=report,
        kernel_version=report.kernel_version,
        preparation_id=report.preparation_id,
        level="planned",
        material="Aluminum",
        workholding="thinAir",
        setups=Records([], key=lambda s: s.idx, label="setup"),
        tools=Records([], key=lambda t: t.key, label="tool"),
        unreadable_tool_keys=(),
        trimmed_features=Records(
            [
                TrimmedFeature(
                    FeatureTag(tag),
                    "Pocket",
                    Vec3(0, 0, 1),
                    (RegionIndex(region),),
                    None,
                )
            ],
            key=lambda t: t.tag,
            label="trimmed feature",
        ),
        trimmed_features_known=True,
        issues=Records([], key=lambda i: i.issue_id, label="issue"),
        skipped_regions=(),
        tool_library_ids=(),
    )


def test_an_uncut_region_of_a_trimmed_feature_names_the_empty_operation() -> None:
    # Review r1: tags resolved through the report only, so a trimmed feature's
    # region did not name the operation that should have reached it.
    empty = replace(operation([ABOVE], "0 Finish", kind=box.RAPID), action=1)
    report = box_report()
    r = verify_motion(
        box.surface(MESH, REGIONS),
        export(),
        toolpath=[*ops(skip="-y"), empty],
        report=report,
        plan=_plan_trimming(report, "f", MINUS_Y),
    )
    [uncut] = [f for f in r.findings if f.kind == "uncut"]
    assert (uncut.region, uncut.operation, uncut.action) == (MINUS_Y, "0 Finish", 1)


def _sides(stock_on_plus_x: float) -> list[OperationMotion]:
    """+y and -x cut to size, +x by a pass leaving ``stock_on_plus_x``, -y not
    at all."""
    runs = walls(skip="-y")
    to_size = [runs[1], runs[2]]  # +y, -x
    plus_x = [runs[0]]
    return [
        replace(operation([facing()], "face"), action=0),
        replace(operation(to_size, "walls"), action=1),
        replace(operation(plus_x, "+x", radial=stock_on_plus_x, axial=0.0), action=1),
    ]


def test_measured_machined_only_where_nothing_is_uncut_or_left_at_stock() -> None:
    """vibe-kit ``test_machined_after_all_only_where_the_measurements_say_so``,
    and ``test_a_region_without_samples_is_unsampled``: a plan-skipped region
    with no triangles is not checked, never measured machined."""
    empty = Region(RegionIndex(6), "Plane", 1.0, 6, 12, 12)
    regions = [*REGIONS, empty]
    plus_y = NAMES[(0, 1, 0)]
    plan = replace(
        plate.plan(),
        setups=Records((), key=lambda s: s.idx, label="setup"),
        issues=Records((), key=lambda i: i.issue_id, label="issue"),
        skipped_regions=tuple(RegionIndex(i) for i in (plus_y, PLUS_X, MINUS_Y, 6)),
    )
    r = verify_motion(
        box.surface(MESH, regions),
        export(),
        toolpath=_sides(0.5),
        report=box_report(),
        plan=plan,
    )
    machined = {e.region: e.measured_machined for e in r.expected_unmachined}
    bottom = NAMES[(0, 0, -1)]  # bare stock: expected, never machined
    assert machined == {
        plus_y: True,
        PLUS_X: False,
        MINUS_Y: False,
        bottom: False,
        6: False,
    }
    assert ("region 6", "surface") in [(n.subject, n.source) for n in r.not_checked]
    assert not [f for f in r.findings if f.kind in ("uncut", "left_at_stock")]


def test_small_uncut_and_left_at_stock_are_counted_not_listed() -> None:
    r = verify_motion(
        box.surface(MESH, REGIONS),
        export(),
        toolpath=_sides(0.5),
        parameters=CheckParameters(min_area_mm2=1e4),
    )
    assert not [f for f in r.findings if f.kind in ("uncut", "left_at_stock")]
    # -y: uncut, and left at stock along the edge the +x pass grazes.
    assert (r.small_uncut_regions, r.small_left_at_stock_regions) == (1, 2)
    assert "2 regions left at stock under" in r.summary()
    big = verify_motion(box.surface(MESH, REGIONS), export(), toolpath=_sides(0.5))
    assert ("toolpath", "plan", PLUS_X) in kinds(big, "left_at_stock")


def _measured(region: int, uncut_area: float) -> RegionResult:
    """Toolpath's measures in ``region``: uncut at depth 0 over ``uncut_area``."""
    return RegionResult(
        region=region, shape="Plane", area_mm2=100.0, samples=8, bare_fraction=0.0,
        gouge_mm=0.0, gouge_into_part_mm=0.0, gouge_area_mm2=0.0,
        gouge_operation=None, gouge_measure="tool point in part", gouge_move=None,
        uncut_mm=0.0, uncut_area_mm2=uncut_area, uncut_operation=None,
        rough_area_mm2=0.0, rough_operation=None, rough_stock_mm=0.0,
        shank_mm=0.0, shank_clearance_mm=0.0, shank_operation=None,
        holder_mm=0.0, holder_clearance_mm=0.0, holder_operation=None,
        rapid_mm=0.0, rapid_area_mm2=0.0, rapid_operation=None,
    )  # fmt: skip


def test_fusion_is_held_against_toolpath_by_depth_into_part_and_area() -> None:
    """Small area differences are the same finding; a much larger area, a
    deeper one, or one further into the part is Fusion's."""

    def finding(kind: str, source: str, area: float, depth: float = 0.0) -> Finding:
        return Finding(
            kind="uncut" if kind == "uncut" else "gouge",
            severity="warning",
            source="fusion" if source == "fusion" else "toolpath",
            origin="import" if source == "fusion" else "plan",
            region=3,
            operation="op",
            action=0,
            operation_id=None,
            detail="d",
            depth_mm=depth,
            area_mm2=area,
        )

    p = CheckParameters()
    tp50, tp2 = [_measured(3, 50.0)], [_measured(3, 2.0)]
    assert _against_toolpath([finding("uncut", "fusion", 60.0)], [], tp50, p) == []
    [larger] = _against_toolpath([finding("uncut", "fusion", 150.0)], [], tp2, p)
    assert larger.detail == "larger in Fusion: d; Toolpath 2.0 mm²"
    [deeper] = _against_toolpath([finding("uncut", "fusion", 1.0, 0.5)], [], tp50, p)
    assert deeper.detail.startswith("worse in Fusion")
    # Nothing uncut there in Toolpath's motion: Fusion's is kept as it is.
    [alone] = _against_toolpath([finding("uncut", "fusion", 60.0)], [], [], p)
    assert alone.detail == "d"
    # Into the part where Toolpath's gouge only ate the pass's own stock.
    stock_only = replace(finding("gouge", "toolpath", 5.0, 0.2), into_part_mm=0.0)
    into = replace(finding("gouge", "fusion", 5.0, 0.21), into_part_mm=0.10)
    [kept] = _against_toolpath([into], [stock_only], [], p)
    assert kept.detail.startswith("worse in Fusion") and "into the part" in kept.detail
    same = replace(into, into_part_mm=None)
    assert _against_toolpath([same], [stock_only], [], p) == []


def _expecting(region: int) -> Plan:
    """A plan that skips ``region``: it is expected unmachined."""
    return replace(
        plate.plan(),
        setups=Records((), key=lambda s: s.idx, label="setup"),
        issues=Records((), key=lambda i: i.issue_id, label="issue"),
        skipped_regions=(RegionIndex(region),),
    )


def test_an_expected_region_fusion_leaves_uncut_is_held_against_toolpath() -> None:
    def run(fusion_skips: str | None) -> MotionReport:
        return verify_motion(
            box.surface(MESH, REGIONS),
            export(),
            toolpath=ops(),
            fusion=ops(skip=fusion_skips, source="fusion"),
            report=box_report(),
            plan=_expecting(MINUS_Y),
        )

    assert MINUS_Y in {e.region for e in run(None).expected_unmachined}
    assert kinds(run("-y"), "uncut") == [("fusion", "import", MINUS_Y)]
    # Left as Toolpath leaves it (the bare bottom too): nothing for Fusion.
    assert kinds(run(None), "uncut") == []


def test_regions_both_leave_alike_give_fusion_no_finding() -> None:
    r = verify_motion(
        box.surface(MESH, REGIONS),
        export(),
        toolpath=ops(skip="-y"),
        fusion=ops(skip="-y", source="fusion"),
        report=box_report(),
        plan=_expecting(MINUS_Y),
    )
    bottom = NAMES[(0, 0, -1)]
    assert {MINUS_Y, bottom} <= {e.region for e in r.expected_unmachined}
    assert [
        f for f in r.findings if f.source == "fusion" and f.region is not None
    ] == []


def test_confidence_is_partial_without_fusion_or_holders() -> None:
    alone = check(ops())
    assert alone.not_checked == ()
    assert alone.confidence.startswith("partial:")
    assert "; Fusion's motion not checked" in alone.confidence
    both = check(ops(), ops(source="fusion"))
    assert both.not_checked == ()
    assert both.confidence.startswith("partial:")
    assert both.confidence.endswith("; holders not measured")


def test_a_tool_with_no_holder_is_a_caveat() -> None:
    r = check(ops())
    assert any(c.startswith("no holder stated for face, walls") for c in r.caveats)
    assert any("concave edge is missed" in c for c in r.caveats)
