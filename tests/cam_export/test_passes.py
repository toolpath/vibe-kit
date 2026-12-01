"""Reading an export's passes by their plan, and translating each family.

Ported from toolpath/f360-experiments ``tests/test_plan.py`` (the spec), with
dict passes replaced by the typed reader and ``OperationSpec``s.
"""

from __future__ import annotations

import math
from dataclasses import replace
from typing import ClassVar

import pytest

from camkit.cam_export.translate import operations as ops
from camkit.cam_export.translate import passes as plan
from camkit.cam_export.translate.operations import (
    CurveSelection,
    CylinderSelection,
    OperationSpec,
    ParamValue,
    PointSelection,
    SheetSelection,
    Unmapped,
    mm,
    translate_pass,
)
from camkit.cam_export.translate.passes import Arc, Chain, PassSpec, Polyline
from camkit.geometry import Frame, Vec3
from camkit.ids import ToolKey

from .export_fakes import (
    FACE_PASSES,
    RAMP,
    SQUARE_CCW,
    WCS,
    Job,
    build,
    drill_pass,
    job,
    milling_pass,
    passes_of,
    read_one,
    spec_of,
    tool_json,
    with_tool_kind,
)


def read_drill(cycle: dict[str, object]) -> PassSpec:
    [[p]] = passes_of([drill_pass(cycle)])
    return spec_of(p)


def one(spec: PassSpec, wcs: Frame = WCS) -> OperationSpec:
    [op] = translate_pass(spec, wcs)
    return op


def plan_turn(c: Chain) -> int:
    """+1 for a chain running counterclockwise seen from +Z, -1 clockwise."""
    return 1 if plan.signed_area(c, WCS) > 0 else -1


def lead_settings(op: OperationSpec) -> list[str]:
    prefixes = (
        "entry_",
        "exit_",
        "doLead",
        "leadIn",
        "leadOut",
        "leadDistance",
        "leadRadius",
        "verticalLeadRadius",
    )
    return [w.name for w in op.writes if w.name.startswith(prefixes)]


def plane_face(
    n: int,
    height: float,
    normal: str = "0.,0.,1.",
    sense: str = "T",
    wrapped: bool = False,
    surface: str = "PLANE",
) -> str:
    wrap = "\n" if wrapped else ""
    return (
        f"#{n}=ADVANCED_FACE('',(#{n + 9}),{wrap}#{n + 1},.{sense}.);\n"
        f"#{n + 1}={surface}('',#{n + 2});\n"
        f"#{n + 2}=AXIS2_PLACEMENT_3D('',#{n + 3},#{n + 4},#{n + 5});\n"
        f"#{n + 3}=CARTESIAN_POINT('',(1.,2.,{height}));\n"
        f"#{n + 4}=DIRECTION('',({normal}));\n"
        f"#{n + 5}=DIRECTION('',(1.,0.,0.));\n"
    )


def step_file(*faces: str, unit: str = "SI_UNIT(.MILLI.,.METRE.)") -> str:
    return (
        "ISO-10303-21;\nDATA;\n#7=(\nLENGTH_UNIT()\nNAMED_UNIT(*)\n"
        f"{unit}\n);\n" + "".join(faces) + "ENDSEC;\n"
    )


def arc(
    kind: str, radius: float, sweep_deg: float = 90.0, extension: float = 0.0
) -> Job:
    return {
        "kind": kind,
        "radius": radius,
        "sweep_deg": sweep_deg,
        "extension": extension,
    }


CONTOUR: Job = {
    "family": "Contour",
    "walls": [SQUARE_CCW],
    "containment": None,
    "axis_offset": None,
    "stepdown": 4.0,
    "feed_out_above": None,
}


# --------------------------------------------------------------- drill cycles


class TestDrillCycle:
    def test_a_pecked_drill_reads_as_the_drill_translator_takes_it(self) -> None:
        p = read_drill({"kind": "Drill", "peck": {"depth": 4.0, "retract": 0.5}})
        assert p.kind == "drill"
        assert p.hole_lines == (plan.HoleSpan(Vec3(1, 2, 10), Vec3(1, 2, -3)),)
        assert p.peck_depth == 4.0
        assert (p.z_range, p.clearance) == ((-3.0, 10.0), 20.0)
        assert p.feeds.ramp_feed_rate == 250.0

    def test_the_tool_feeds_from_each_lines_start_and_travels_its_hop(self) -> None:
        op = one(read_drill({"kind": "Drill", "peck": {"depth": 4.0, "retract": 0.5}}))
        o = op.optional
        assert (o["feedHeight_offset"], o["retractHeight_offset"]) == (
            "10.000000 mm",
            "14.500000 mm",
        )
        assert o["clearanceHeight_offset"] == "20.000000 mm"
        assert op.parameters["cycleType"] == "'deep-drilling'"
        assert op.parameters["peckingDepth"] == "4.000000 mm"
        assert op.parameters["minimumPeckingDepth"] == "4.000000 mm"
        assert "incrementalDepth" not in op.parameters
        assert "chipBreakDistance" not in op.optional
        unpecked = one(read_drill({"kind": "Drill"}))
        assert unpecked.parameters["cycleType"] == "'drilling'"
        assert "peckingDepth" not in unpecked.parameters

    def test_each_cycle_leaves_its_hole_its_own_way(self) -> None:
        ways = {}
        for kind in ("Spot", "Drill", "Countersink", "Tap"):
            op = one(read_drill({"kind": kind}))
            ways[kind] = (op.parameters["cycleType"], op.optional["allowRapidRetract"])
        assert ways == {
            "Spot": ("'drilling'", True),
            "Drill": ("'drilling'", True),
            "Countersink": ("'reaming'", False),
            "Tap": ("'tapping'", False),
        }

    def test_the_tip_stops_the_floor_stock_short_of_a_blind_holes_bottom(
        self,
    ) -> None:
        stops = []
        for through in (False, True):
            pass_ = drill_pass({"kind": "Drill"})
            pass_["axial_stock_to_leave"] = 0.5
            pass_["is_through"] = through
            [[p]] = passes_of([pass_])
            op = one(spec_of(p))
            stops.append(
                (spec_of(p).hole_lines[0].bottom, op.optional["bottomHeight_offset"])
            )
        assert stops[0] == (Vec3(1, 2, -2.5), "-2.500000 mm")
        assert stops[1] == (Vec3(1, 2, -3.0), "-3.000000 mm")
        # In a setup whose z axis is the part's -X, the stop stands 0.5 along -X.
        pass_ = drill_pass({"kind": "Drill"})
        pass_["axial_stock_to_leave"] = 0.5
        j = job([pass_])
        j["setups"] = [
            {
                "process": "Milling",
                "direction": [-1, 0, 0],
                "wcs": {"origin": [0, 0, 0], "x_axis": [0, 1, 0], "z_axis": [-1, 0, 0]},
            }
        ]
        [s] = plan.read_setups(build(j))
        assert spec_of(s.passes[0]).hole_lines[0].bottom == Vec3(0.5, 2, -3)

    def test_a_tap_is_a_tapping_pass_and_an_unpecked_drill_states_no_peck(
        self,
    ) -> None:
        [[tap, drill]] = passes_of(
            [drill_pass({"kind": "Tap"}), drill_pass({"kind": "Drill"})]
        )
        assert (spec_of(tap).kind, spec_of(drill).kind) == ("tap", "drill")
        assert spec_of(drill).peck_depth is None

    def test_passes_land_in_their_setups_numbered_within_each(self) -> None:
        setups = passes_of(
            [
                drill_pass({"kind": "Drill"}),
                drill_pass({"kind": "Spot"}, setup=1),
                drill_pass({"kind": "Drill"}, setup=1),
            ],
            setups=2,
        )
        assert [[p.name for p in s] for s in setups] == [
            ["1 Rough"],
            ["1 Rough", "2 Rough"],
        ]

    def test_a_turned_parts_lathe_setups_are_left_out_with_their_actions(
        self,
    ) -> None:
        j = job([drill_pass({"kind": "Drill"}, setup=2)], setups=3)
        lathe = {
            "process": "Turning",
            "op": 1,
            "chuck": "MinusZ",
            "grip": {"z_min": -10, "z_max": 0, "diameter": 25.4},
        }
        setups = j["setups"]
        assert isinstance(setups, list)
        setups[:2] = [lathe, dict(lathe, op=2, chuck="PlusZ")]
        turned = {
            "setup": 0,
            "operation": "OdRough",
            "turned_features": [],
            "tool": "t",
            "is_supported": False,
        }
        actions = j["actions"]
        assert isinstance(actions, list)
        actions[:0] = [turned, dict(turned, setup=1, operation="Face")]
        [s] = plan.read_setups(build(j))
        assert s.name == "1 +Z"
        assert [p.name for p in s.passes] == ["1 Rough"]

    def test_a_failed_pass_keeps_its_reason(self) -> None:
        p = drill_pass({"kind": "Drill"})
        for key in ("heights", "feeds", "tactic"):
            del p[key]
        p["failed"] = "refused"
        [[read]] = passes_of([p])
        assert read.failed == "refused"
        assert not read.is_planned
        assert read.spec is None

    def test_a_failed_pass_with_a_plan_reads_as_any_pass(self) -> None:
        p = drill_pass({"kind": "Drill"})
        [[calculated]] = passes_of([p])
        [[read]] = passes_of([dict(p, failed="refused")])
        assert read.failed == "refused"
        assert read.is_planned
        assert read.spec == calculated.spec


class TestPlannedJob:
    def test_a_job_states_whether_it_was_calculated(self) -> None:
        j = job([drill_pass({"kind": "Drill"})])
        assert build(j).is_calculated, "an export from before the key was calculated"
        milling = {
            "rapid_feed_rate": 5000.0,
            "fixture_clearance": {"axial": 0, "radial": 0},
        }
        j["milling"] = dict(milling, is_calculated=True)
        assert build(j).is_calculated
        j["milling"] = dict(milling, is_calculated=False)
        assert not build(j).is_calculated

    def _planned(self, passes: list[Job]) -> list[plan.Pass]:
        j = job(passes)
        j["milling"] = {
            "rapid_feed_rate": 5000.0,
            "fixture_clearance": {"axial": 0, "radial": 0},
            "is_calculated": False,
        }
        [s] = plan.read_setups(build(j))
        return list(s.passes)

    def test_a_planned_pass_reads_as_a_calculated_one(self) -> None:
        [[calculated]] = passes_of([drill_pass({"kind": "Drill"})])
        [read] = self._planned([drill_pass({"kind": "Drill"})])
        assert read == calculated
        assert spec_of(read).kind == "drill"

    def test_a_failed_pass_with_a_plan_in_a_planned_job_says_it_was_planned(
        self,
    ) -> None:
        [read] = self._planned([dict(drill_pass({"kind": "Drill"}), failed="refused")])
        assert read.is_planned
        assert not read.is_refused_plan
        assert "did not calculate" in plan.failure_note(read)

    def test_a_failure_says_what_failed_by_what_the_job_is(self) -> None:
        p = drill_pass({"kind": "Drill"})
        for key in ("heights", "feeds", "tactic"):
            del p[key]
        p["failed"] = "refused"
        [read] = self._planned([p])
        assert plan.failure_note(read) == f"tp-rs could not plan {read.name}: refused"
        [[read]] = passes_of([p])
        assert (
            plan.failure_note(read) == f"tp-rs did not calculate {read.name}: refused"
        )
        planned = replace(read, is_planned=True)
        assert plan.failure_note(planned) == (
            "tp-rs did not calculate 1 Rough, and the operations after this note "
            "are unchecked: refused"
        )


# ---------------------------------------------------------------- heights


class TestTipStop:
    def test_the_axial_stock_stands_on_a_floor_and_a_through_feature_has_none(
        self,
    ) -> None:
        stops = []
        for kind, through in (("Pocket", False), ("ThroughPocket", True)):
            pass_ = milling_pass(CONTOUR)
            pass_["axial_stock_to_leave"] = 0.5
            pass_["is_through"] = through
            [[p]] = passes_of([pass_], feature_type=kind)
            s = spec_of(p)
            stops.append((s.tip_stop, s.band, s.z_range))
        assert stops[0] == (0.5, (10.0, 0.5), (0.0, 10.0))
        assert stops[1] == (0.0, (10.0, 0.0), (0.0, 10.0))

    def test_a_roughs_last_level_stands_the_axial_stock_over_its_floor(self) -> None:
        rough = {
            "family": "AdaptiveRough",
            "containment": {"curves": [SQUARE_CCW]},
            "stepdown": 10.0,
            "stepover": 1.0,
            "ramp": RAMP,
        }
        bottoms = []
        for kind, through in (("OpenPocket", False), ("ThroughPocket", True)):
            pass_ = milling_pass(rough, "AdaptiveRough")
            pass_["axial_stock_to_leave"] = 0.5
            pass_["is_through"] = through
            [[p]] = passes_of([pass_], feature_type=kind)
            op = one(spec_of(p))
            bottoms.append(
                (
                    op.optional["bottomHeight_offset"],
                    op.parameters["verticalStockToLeave"],
                )
            )
        assert bottoms[0] == (mm(0.5), mm(0.5))
        assert bottoms[1] == (mm(0.0), mm(0.5))


class TestReferences:
    def test_each_height_reads_from_its_reference_at_the_z_it_stands(self) -> None:
        pass_ = milling_pass(CONTOUR, band=(2.0254, 2.0))
        floor = {"from": "FeatureBottom", "offset": 0.0, "point": [1.0, 2.0, 2.0]}
        pass_["heights"] = {
            "clearance": 7.85,
            "top": 2.0254,
            "bottom": 2.0,
            "feed_distance": 0.5,
            "relative": {
                "clearance": {"from": "StockTop", "offset": 1.5},
                "top": dict(floor, offset=0.0254),
                "bottom": floor,
            },
        }
        [[p]] = passes_of([pass_])
        refs = spec_of(p).references
        assert refs["clearance"] == plan.HeightRef("StockTop", 7.85 - 1.5, None)
        assert refs["top"] == plan.HeightRef(
            "FeatureBottom", 2.0254 - 0.0254, Vec3(1.0, 2.0, 2.0)
        )
        assert refs["bottom"] == plan.HeightRef(
            "FeatureBottom", 2.0, Vec3(1.0, 2.0, 2.0)
        )

    def test_an_export_stating_no_references_leaves_every_height_wcs_z(self) -> None:
        assert read_drill({"kind": "Drill"}).references == {}


# ---------------------------------------------------------------- families


class TestFamilies:
    def test_a_layered_face_steps_down_by_its_layer_spacing(self) -> None:
        p = read_one(
            {
                "family": "Face",
                "outlines": [],
                "layers": 3,
                "stepover": 6.0,
                **FACE_PASSES,
            },
            band=(4.5, 0.0),
        )
        assert (p.kind, p.stepdown, p.stepover) == ("facing", 1.5, 6.0)
        op = one(p)
        assert op.parameters["useEvenStepdowns"] is True
        assert op.parameters["maximumStepdown"] == "1.501000 mm"
        # No outlines: Fusion faces its setup's stock.
        assert op.selection is None
        assert "useStockContours" not in op.parameters

    def test_a_pocket_clear_keeps_its_containment(self) -> None:
        p = read_one(
            {
                "family": "TraditionalRough",
                "containment": {"curves": [SQUARE_CCW]},
                "stepdown": 2.0,
                "stepover": 3.0,
                "ramp": RAMP,
            },
            "TraditionalRough",
        )
        assert p.kind == "pocket_clearing"
        assert p.containment is not None and p.containment[0].closed

    def test_a_rough_ramps_on_tp_rs_helix_and_an_adaptive_turns_as_tightly(
        self,
    ) -> None:
        ramp = {"angle_deg": 3.0, "length_ratio": 0.95, "min_diameter_ratio": 0.1}
        rough: Job = {
            "containment": {"curves": [SQUARE_CCW]},
            "stepdown": 2.0,
            "stepover": 1.0,
            "ramp": ramp,
        }
        adaptive = read_one(
            {"family": "AdaptiveRough", "min_trochoid_radius": 0.1, **rough},
            "AdaptiveRough",
        )
        op = one(adaptive)
        assert adaptive.ramp_deg == 3.0
        assert op.parameters["helicalRampDiameter"] == "3.800000 mm"
        assert op.parameters["minimumRampDiameter"] == "0.400000 mm"
        assert op.parameters["minimumCuttingRadius"] == "0.100000 mm"
        pocket = one(
            read_one({"family": "TraditionalRough", **rough}, "TraditionalRough")
        )
        assert pocket.parameters["minimumRampDiameter"] == "0.400000 mm"
        assert "minimumCuttingRadius" not in pocket.parameters
        wide = read_one(
            {
                "family": "TraditionalRough",
                **rough,
                "ramp": dict(ramp, min_diameter_ratio=1.0),
            },
            "TraditionalRough",
        )
        assert wide.ramp_diameters == pytest.approx((3.8, 3.8))

    def test_a_rough_aims_at_tp_rs_engagement_and_slices_as_it_does(self) -> None:
        rough: Job = {
            "family": "AdaptiveRough",
            "containment": None,
            "stepdown": 2.0,
            "stepover": 1.0,
            "target_stepover": 0.8,
            "min_trochoid_radius": 0.1,
            "conventional_feed_rate": 900.0,
            "ramp": RAMP,
            "fine_step": 0.25,
            "min_fine_step": 0.1,
            "ignore_thinner_than": 0.2,
            "machines_flats": True,
        }
        op = one(read_one(rough, "AdaptiveRough"))
        assert op.parameters["optimalLoad"] == "0.800000 mm"
        assert op.optional["fineStepdown"] == "0.250000 mm"
        assert op.optional["minimumStepdown"] == "0.100000 mm"
        assert op.optional["ignoreStockLessThan"] == "0.200000 mm"
        assert op.optional["flatAreaMachining"] is True
        # In a band 0.45 deep, Fusion takes a threshold under half of it: a third.
        shallow = one(
            read_one(
                dict(rough, machines_flats=False), "AdaptiveRough", band=(0.45, 0.0)
            )
        )
        assert shallow.optional["ignoreStockLessThan"] == "0.150000 mm"
        assert shallow.optional["flatAreaMachining"] is False
        assert op.parameters["loadDeviation"] == "0.200000 mm"
        assert (op.parameters["leadRadius"], op.parameters["verticalLeadRadius"]) == (
            "0.000000 mm",
            "0.000000 mm",
        )
        assert op.parameters["rampClearanceHeight"] == "0.500000 mm"
        plain = one(
            read_one(
                dict(
                    rough, fine_step=None, min_fine_step=None, ignore_thinner_than=None
                ),
                "AdaptiveRough",
            )
        )
        assert plain.optional["fineStepdown"] == "2.000000 mm"
        assert "minimumStepdown" not in plain.optional
        assert "ignoreStockLessThan" not in plain.optional
        traditional = {
            k: v
            for k, v in rough.items()
            if k
            not in ("target_stepover", "min_trochoid_radius", "conventional_feed_rate")
        }
        pocket = one(
            read_one(
                dict(traditional, family="TraditionalRough", lead_out_radius=0.3),
                "TraditionalRough",
            )
        )
        assert pocket.parameters["maximumStepover"] == "1.000000 mm"
        assert "optimalLoad" not in pocket.parameters
        assert {
            k: pocket.parameters[k]
            for k in (
                "spiralCircularPockets",
                "restMaterialShadow",
                "smoothingDeviation",
            )
        } == {
            "spiralCircularPockets": False,
            "restMaterialShadow": False,
            "smoothingDeviation": "0.250000 mm",
        }
        assert lead_settings(pocket) == []
        assert "loadDeviation" not in pocket.parameters

    def test_a_rough_keeps_the_radial_stock_inside_its_features_outline(self) -> None:
        rough: Job = {
            "family": "TraditionalRough",
            "containment": {"curves": [SQUARE_CCW]},
            "stepdown": 2.0,
            "stepover": 1.0,
            "ramp": RAMP,
        }
        pass_ = milling_pass(rough, "TraditionalRough")
        pass_["radial_stock_to_leave"] = 0.3
        [[p]] = passes_of([pass_])
        op = one(spec_of(p))
        assert op.after_selection["boundaryContainment"] == "'inside'"
        assert op.after_selection["boundaryOffset"] == "-0.300000 mm"
        assert op.parameters["stockToLeave"] == "0.300000 mm"
        bare = one(read_one(rough, "TraditionalRough"))
        assert "boundaryOffset" not in bare.after_selection

    def test_a_contour_takes_its_walls_as_wound_with_the_tool_on_their_right(
        self,
    ) -> None:
        p = read_one(CONTOUR)
        assert p.kind == "wall"
        assert plan_turn(p.drive_chains[0]) == 1
        assert p.levels == (6.0, 2.0, 0.0)

    def test_a_corner_round_stands_its_axis_where_tp_rs_states(self) -> None:
        contour = dict(CONTOUR, feed_out_above=4.1, axis_offset=1.8)
        tool = tool_json("CornerRoundingMill", 4.2, bottom_diameter=3.0)
        p = read_one(contour, "Finish", tool=tool)
        assert p.axis_offset == 1.8
        # 1.8 off the edge, 0.3 inside the 2.1 radius Fusion compensates by.
        assert one(p).parameters["stockToLeave"] == "-0.300000 mm"

    def test_a_surface_finish_names_the_sheet_of_its_faces(self) -> None:
        sheet = "surfaces/3.step"
        silhouette = {"kind": "Scallop", "bound": {"kind": "Silhouette", "margin": 0.6}}
        p = read_one(
            {
                "family": "SurfaceFinish",
                "surfaces": "Blends",
                "pattern": silhouette,
                "stepover": 0.4,
            },
            "FinishFillet",
            sheets=sheet,
        )
        assert (p.kind, p.surfaces_step, p.stepover) == ("surface", sheet, 0.4)
        bare = read_one(
            {"family": "SurfaceFinish", "pattern": silhouette, "stepover": 0.4},
            "Finish",
        )
        assert bare.unmapped_reason is not None and "no faces" in bare.unmapped_reason

    def test_a_scallop_is_held_by_its_containment_or_its_grown_silhouette(
        self,
    ) -> None:
        sheet = "surfaces/3.step"

        def scallop(bound: Job) -> OperationSpec:
            return one(
                read_one(
                    {
                        "family": "SurfaceFinish",
                        "pattern": {"kind": "Scallop", "bound": bound},
                        "stepover": 0.4,
                    },
                    "Finish",
                    sheets=sheet,
                )
            )

        contained = scallop({"kind": "Containment", "curves": [SQUARE_CCW]})
        assert isinstance(contained.selection, CurveSelection)
        assert (
            contained.after_selection["boundaryContainment"],
            contained.after_selection["boundaryConfineTool"],
        ) == ("'inside'", False)
        grown = scallop({"kind": "Silhouette", "margin": 0.6})
        assert grown.selection == SheetSelection(
            "machiningBoundarySel", sheet, as_faces=False
        )
        assert grown.after_selection["boundaryContainment"] == "'center'"
        assert grown.after_selection["boundaryOffset"] == "0.600000 mm"

    def test_a_geodesic_finish_drives_fusions_geodesic_on_its_sheet(self) -> None:
        sheet = "surfaces/3.step"
        for morph, mode in [(False, "'scallop'"), (True, "'blend'")]:
            p = with_tool_kind(
                read_one(
                    {
                        "family": "SurfaceFinish",
                        "pattern": {"kind": "Geodesic", "morphs": morph},
                        "stepover": 0.4,
                    },
                    "Finish",
                    sheets=sheet,
                ),
                "BallEndmill",
            )
            assert p.geodesic_morphs is morph
            op = one(p)
            assert op.strategy == "geodesic"
            assert op.parameters["geodesicMode"] == mode
            assert op.parameters["stepover"] == "0.400000 mm"
            assert op.selection == SheetSelection("driveSurfaces", sheet, as_faces=True)
        geodesic = read_one(
            {
                "family": "SurfaceFinish",
                "pattern": {"kind": "Geodesic", "morphs": True},
                "stepover": 0.4,
            },
            "Finish",
            sheets=sheet,
        )
        with pytest.raises(Unmapped, match="ball end mill"):
            translate_pass(with_tool_kind(geodesic, "RadiusEndmill"), WCS)
        scallop = read_one(
            {
                "family": "SurfaceFinish",
                "pattern": {
                    "kind": "Scallop",
                    "bound": {"kind": "Silhouette", "margin": 0.6},
                },
                "stepover": 0.4,
            },
            "Finish",
            sheets=sheet,
        )
        assert scallop.geodesic_morphs is None
        assert one(scallop).strategy == "scallop"

    def test_a_geodesic_leaves_its_leads_to_fusion_and_travels_at_tp_rs_heights(
        self,
    ) -> None:
        tactic = {
            "family": "SurfaceFinish",
            "pattern": {"kind": "Geodesic", "morphs": False},
            "stepover": 0.4,
        }
        leads = {
            "in": arc("VerticalArc", 1.0),
            "out": arc("VerticalArc", 1.0, extension=0.5),
        }
        p = with_tool_kind(
            read_one(tactic, "Finish", leads=leads, sheets="surfaces/3.step"),
            "BallEndmill",
        )
        o = one(p).optional
        assert lead_settings(one(p)) == []
        assert (o["clearanceAreaHeight_mode"], o["clearanceAreaHeight_offset"]) == (
            "'from wcs'",
            mm(20.0),
        )
        assert [
            o[k] for k in ("rapidDistance", "entryFeedDistance", "exitFeedDistance")
        ] == [mm(0.5)] * 3

    def test_a_surface_finish_climbs_one_way_where_tp_rs_does(self) -> None:
        sheet = "surfaces/3.step"
        bound = {"kind": "Silhouette", "margin": 0.6}
        for pattern, way in [
            ({"kind": "Scallop", "bound": bound}, "'one way'"),
            ({"kind": "Geodesic", "morphs": False}, "'other way'"),
        ]:
            tactic = {"family": "SurfaceFinish", "pattern": pattern, "stepover": 0.4}
            pass_ = milling_pass(tactic, "Finish", sheets=sheet)
            pass_["cut_direction"] = "Climb"
            [[p]] = passes_of([pass_])
            op = one(with_tool_kind(spec_of(p), "BallEndmill"))
            assert op.optional["direction"] == way, op.strategy
            plain = one(
                with_tool_kind(read_one(tactic, "Finish", sheets=sheet), "BallEndmill")
            )
            assert "direction" not in plain.optional

    def test_a_contained_scallop_offsets_its_curves_no_further(self) -> None:
        tactic = {
            "family": "SurfaceFinish",
            "pattern": {
                "kind": "Scallop",
                "bound": {"kind": "Containment", "curves": [SQUARE_CCW]},
            },
            "stepover": 0.4,
        }
        op = one(read_one(tactic, "Finish", sheets="surfaces/3.step"))
        assert op.after_selection["boundaryOffset"] == mm(0)

    def test_a_spiral_runs_from_its_cones_axis_out_to_the_rim(self) -> None:
        cone = {
            "center": [10.0, 0.0],
            "top_radius": 6.0,
            "top": 2.0,
            "bottom_radius": 4.0,
            "bottom": 0.0,
        }
        p = read_one(
            {
                "family": "SurfaceFinish",
                "pattern": {"kind": "Spiral", "cones": [cone]},
                "stepover": 0.4,
            },
            "CountersinkSpiral",
        )
        assert p.kind == "spiral" and p.spiral is not None
        assert p.spiral.rim_radius == 6.0
        assert p.stepover == pytest.approx(0.4 * math.sqrt(0.5))
        assert p.spiral.centers == (Vec3(10.0, 0.0, 2.0),)
        op = one(p)
        assert op.strategy == "spiral"
        assert op.parameters["outerRadius"] == "6.000000 mm"
        assert p.spiral.inner_radius == pytest.approx(4 - 2 * math.sqrt(0.5))
        assert op.parameters["innerRadius"] == mm(4 - 2 * math.sqrt(0.5))
        assert op.parameters["useStockToLeave"] is True
        assert isinstance(op.selection, PointSelection)
        bare = read_one(
            {
                "family": "SurfaceFinish",
                "pattern": {"kind": "Spiral", "cones": []},
                "stepover": 0.4,
            },
            "CountersinkSpiral",
        )
        assert bare.unmapped_reason is not None and "no cones" in bare.unmapped_reason

    def test_an_undercut_runs_its_walls_at_its_levels(self) -> None:
        left = {"vertexes": [[0, 0, 0], [0, 10, 0]], "is_closed": False, "z": 1.0}
        right = {"vertexes": [[5, 10, 0], [5, 0, 0]], "is_closed": False, "z": 1.0}
        p = read_one(
            {
                "family": "Undercut",
                "walls": [left, right],
                "levels": [1.0, 1.5],
                "tip_top": 1.5,
            },
            "Finish",
        )
        assert p.kind == "undercut"
        assert p.levels == (1.5, 1.0)
        op = one(p)
        assert op.strategy == "contour2d"
        assert isinstance(op.selection, CurveSelection)
        assert all(c.reversed for c in op.selection.chains)
        # The reader's 4 mm tool: radius 2 plus 1 mm clear.
        assert op.parameters["tangentialFragmentExtensionDistance"] == "3.000000 mm"
        bare = read_one(
            {"family": "Undercut", "walls": [], "levels": [1.0], "tip_top": 1.0},
            "Finish",
        )
        assert bare.unmapped_reason is not None and "no walls" in bare.unmapped_reason

    def test_a_dovetail_stands_further_off_its_leaning_walls_at_each_level(
        self,
    ) -> None:
        wall = {"vertexes": [[0, 0, 0], [0, 10, 0]], "is_closed": False, "z": 1.0}
        p = read_one(
            {
                "family": "Undercut",
                "walls": [wall],
                "levels": [1.0, 2.0, 3.0],
                "tip_top": 3.0,
            },
            "Finish",
        )
        p = replace(p, tool_taper_deg=30.0, radial_stock_to_leave=0.1)
        fops = translate_pass(p, WCS)
        lean = math.tan(math.radians(30))
        assert [
            (f.optional["bottomHeight_offset"], f.parameters["stockToLeave"])
            for f in fops
        ] == [(mm(z), mm(0.1 + (z - 1.0) * lean)) for z in (1.0, 2.0, 3.0)]
        assert [f.optional["topHeight_offset"] for f in fops] == [
            mm(z) for z in (2.0, 3.0, 4.0)
        ]
        assert all("doMultipleDepths" not in f.parameters for f in fops)
        single = one(replace(p, tool_taper_deg=0.0))
        assert (
            single.parameters["doMultipleDepths"],
            single.parameters["useEvenStepdowns"],
            single.parameters["maximumStepdown"],
        ) == (True, True, "1.001000 mm")
        assert "numberOfFinishingStepdowns" not in single.parameters

    def test_a_helical_bore_ramps_at_the_angle_its_pitch_makes(self) -> None:
        cw = {"vertexes": [[5, 0, -1], [-5, 0, -1]], "is_closed": True, "z": 0.0}
        helix = read_one(
            {"family": "Bore", "walls": [cw], "stepdown": 1.0, "is_helical": True}
        )
        levels = read_one(
            {"family": "Bore", "walls": [cw], "stepdown": 5.0, "is_helical": False}
        )
        assert (helix.kind, helix.helix_pitch) == ("helix", 1.0)
        assert helix.ramp_deg == pytest.approx(
            math.degrees(math.atan(1.0 / (6 * math.pi))), abs=1e-12
        )
        assert plan_turn(helix.drive_chains[0]) == 1
        assert (levels.kind, levels.levels) == ("hole_wall", (5.0, 0.0))
        wall = one(levels)
        assert wall.strategy == "contour2d"
        assert isinstance(wall.selection, CurveSelection)
        assert wall.selection.param == "contours"
        [circle] = wall.selection.chains
        assert not circle.reversed
        assert plan_turn(circle.chain) == 1
        assert (
            wall.parameters["doMultipleDepths"],
            wall.parameters["useEvenStepdowns"],
            wall.parameters["maximumStepdown"],
        ) == (True, True, "5.001000 mm")
        assert "numberOfFinishingStepdowns" not in wall.parameters
        # A wall cut to its floor, then again the axial stock lower.
        deep = read_one(
            {"family": "Bore", "walls": [cw], "stepdown": 6.35, "is_helical": False}
        )
        deep = replace(
            deep,
            band=(0.0, -6.477),
            z_range=(-6.604, 0.0),
            tip_stop=-6.477,
            levels=plan.stepped_levels(0.0, -6.477, 6.35),
        )
        assert deep.levels is not None and len(deep.levels) == 2
        deep_wall = one(deep)
        assert deep_wall.parameters["maximumStepdown"] == "6.351000 mm"
        assert deep_wall.parameters["numberOfFinishingStepdowns"] == 1
        assert deep_wall.parameters["finishingStepdown"] == "0.127000 mm"
        assert deep_wall.optional["bottomHeight_offset"] == "-6.477000 mm"
        # Radial stock stands the tool's center 0.5 further in: a steeper helix.
        pass_ = milling_pass(
            {"family": "Bore", "walls": [cw], "stepdown": 1.0, "is_helical": True}
        )
        pass_["radial_stock_to_leave"] = 0.5
        [[rough_pass]] = passes_of([pass_])
        rough = spec_of(rough_pass)
        assert rough.ramp_deg == pytest.approx(
            math.degrees(math.atan(1.0 / (5 * math.pi))), abs=1e-12
        )
        contour = one(rough)
        assert (
            contour.parameters["useStockToLeave"],
            contour.parameters["stockToLeave"],
        ) == (
            True,
            "0.500000 mm",
        )
        assert rough.levels == (rough.tip_stop,)
        assert "doMultipleDepths" not in contour.parameters
        pass_ = milling_pass(
            {"family": "Bore", "walls": [cw], "stepdown": 5.0, "is_helical": False}
        )
        pass_["radial_stock_to_leave"] = 0.5
        [[stocked]] = passes_of([pass_])
        stocked_wall = one(spec_of(stocked))
        assert isinstance(stocked_wall.selection, CurveSelection)
        for q in stocked_wall.selection.chains[0].chain.pieces:
            assert isinstance(q, Arc)
            for point in q.points:
                assert math.hypot(point.x, point.y) == pytest.approx(5.0)
        assert stocked_wall.parameters["stockToLeave"] == "0.500000 mm"
        square = read_one(
            {
                "family": "Bore",
                "walls": [SQUARE_CCW],
                "stepdown": 1.0,
                "is_helical": True,
            }
        )
        assert (
            square.unmapped_reason is not None
            and "not a circle" in square.unmapped_reason
        )

    def test_a_slot_takes_its_outline_and_a_chamfer_its_edges(self) -> None:
        line = {"vertexes": [[0, 0, 0], [20, 0, 0]], "is_closed": False, "z": 5.0}
        slot = read_one(
            {"family": "Slot", "outlines": [SQUARE_CCW], "stepdown": 2.0},
            "RoughSlot",
            band=(10.0, 5.0),
        )
        chamfer = read_one(
            {"family": "Chamfer", "edges": [line], "width": 1.0, "axial_shift": 0.2},
            "Chamfer",
        )
        assert (slot.kind, len(slot.slot_outlines), slot.levels) == (
            "slot",
            1,
            (8.0, 6.0, 5.0),
        )
        assert slot.slot_outlines[0].closed
        assert (chamfer.kind, chamfer.chamfer_axial_shift) == ("chamfer", 0.2)
        op = one(chamfer)
        o = op.optional
        assert (
            o["clearanceHeight_offset"],
            o["retractHeight_offset"],
            o["feedHeight_offset"],
        ) == (
            mm(20.0),
            mm(20.0),
            mm(10.5),
        )
        assert (o["topHeight_mode"], o["topHeight_offset"]) == ("'from wcs'", mm(10.0))
        assert "bottomHeight_offset" not in o

    def test_every_family_leaves_its_leads_to_fusion(self) -> None:
        line = {"vertexes": [[0, 0, 0], [20, 0, 0]], "is_closed": False, "z": 5.0}
        circle = {"vertexes": [[5, 0, 1], [-5, 0, 1]], "is_closed": True, "z": 0.0}
        sweep = {"kind": "Sweep", "containment": {"curves": [SQUARE_CCW]}}
        cases: list[tuple[Job, str]] = [
            (CONTOUR, "FinishWall"),
            (
                {
                    "family": "Bore",
                    "walls": [circle],
                    "stepdown": 1.0,
                    "is_helical": True,
                },
                "Rough",
            ),
            ({"family": "Floor", "stepover": 2.0, "pattern": sweep}, "FinishFloor"),
            (
                {
                    "family": "Chamfer",
                    "edges": [line],
                    "width": 1.0,
                    "axial_shift": 0.2,
                },
                "Chamfer",
            ),
        ]
        stated = arc("HorizontalArc", 4.5, extension=2.54)
        for tactic, intent in cases:
            op = one(read_one(tactic, intent, leads={"in": stated, "out": stated}))
            assert lead_settings(op) == [], tactic["family"]

    def test_arc_fit_maps_to_fusions_smoothing_tolerance(self) -> None:
        assert ops.fusion_smoothing(0.00254) == {
            "smoothingFilter": True,
            "legacySmoothingFilterTolerance": "0.002540 mm",
        }
        assert ops.fusion_smoothing(None) == {"smoothingFilter": False}

    def test_links_map_to_fusions_stay_down(self) -> None:
        from camkit.cam_export.records import Links

        within = ops.fusion_links(Links(25.4, True))
        assert within == {"keepToolDown": True, "stayDownDistance": "25.400000 mm"}
        anywhere = ops.fusion_links(Links(None, False))
        assert anywhere["stayDownDistance"] == "10000.000000 mm"
        assert ops.fusion_links(Links(0.0, True))["keepToolDown"] is False
        assert ops.fusion_links(None) == {}

    def test_a_contour_feeding_out_over_its_first_level_feeds_in_from_there(
        self,
    ) -> None:
        op = one(read_one(dict(CONTOUR, feed_out_above=5.0)))
        assert op.optional["feedHeight_offset"] == "11.000000 mm"
        low = one(read_one(dict(CONTOUR, feed_out_above=4.1)))
        assert low.optional["feedHeight_offset"] == "10.500000 mm"

    def test_a_face_sweeps_the_outlines_tp_rs_states(self) -> None:
        p = read_one(
            {
                "family": "Face",
                "outlines": [SQUARE_CCW],
                "layers": 1,
                "stepover": 6.0,
                **FACE_PASSES,
            },
            "FacingRough",
            band=(4.5, 0.0),
        )
        op = one(p)
        assert op.parameters["useStockContours"] is True
        assert isinstance(op.selection, CurveSelection)
        assert op.selection.param == "stockContours"
        [outline] = op.selection.chains
        assert outline.chain.closed
        piece = outline.chain.pieces[0]
        assert isinstance(piece, Polyline)
        assert piece.points[:4] == (
            Vec3(0, 0, 0),
            Vec3(10, 0, 0),
            Vec3(10, 10, 0),
            Vec3(0, 10, 0),
        )

    def test_a_face_runs_its_passes_at_the_angle_and_overrun_tp_rs_states(
        self,
    ) -> None:
        face = {
            "family": "Face",
            "outlines": [SQUARE_CCW],
            "layers": 1,
            "stepover": 6.0,
            "pass_angle_deg": 90.0,
            "pass_extension": 6.858,
            "side_extension": 0.0,
        }
        op = one(read_one(face, "FinishFacing", band=(0.5, 0.0)))
        assert {
            k: op.parameters[k] for k in ("passAngle", "passExtension", "stockOffset")
        } == {
            "passAngle": "90.0 deg",
            "passExtension": "6.858000 mm",
            "stockOffset": "0.000000 mm",
        }
        assert next(w for w in op.writes if w.name == "passAngle").unit == "deg"

    FLOOR: ClassVar[Job] = {
        "family": "Floor",
        "stepover": 3.0,
        "pattern": {"kind": "Sweep", "containment": {"curves": [SQUARE_CCW]}},
    }

    def test_a_floor_is_bounded_by_its_outline_through_its_window(self) -> None:
        p = read_one(self.FLOOR, "FinishFloor", band=(1.03, 1.0))
        assert (p.kind, p.z_range, p.stepover) == ("floor", (1.0, 1.03), 3.0)
        assert p.containment is not None and p.containment[0].closed

    def test_a_floor_without_an_outline_is_bounded_by_its_sheet(self) -> None:
        floor = {"family": "Floor", "stepover": 3.0, "pattern": {"kind": "Sweep"}}
        p = read_one(floor, "FinishFloor", sheets="surfaces/7.step")
        assert p.kind == "floor"
        op = one(p)
        assert op.strategy == "flat"
        assert op.selection == SheetSelection(
            "machiningBoundarySel", "surfaces/7.step", as_faces=False
        )
        assert (
            op.parameters["minimumSilhouetteArea"],
            op.parameters["removeSmallSegments"],
        ) == (
            "0",
            False,
        )
        bare = read_one(floor, "FinishFloor")
        assert bare.kind is None
        assert bare.unmapped_reason is not None
        assert "neither an outline nor faces" in bare.unmapped_reason

    def test_a_floor_over_faces_keeps_the_tool_inside_its_outline(self) -> None:
        unbounded: Job = {
            "family": "Floor",
            "stepover": 3.0,
            "pattern": {"kind": "Sweep"},
        }
        for feature_type, floor, containment in (
            ("Face", self.FLOOR, "inside"),
            ("Pocket", self.FLOOR, "outside"),
            ("Face", unbounded, "outside"),
        ):
            p = read_one(
                floor,
                "FinishFloor",
                band=(1.03, 1.0),
                sheets="surfaces/7.step",
                feature_type=feature_type,
            )
            assert p.feature_types == (feature_type,)
            assert one(p).after_selection["boundaryContainment"] == f"'{containment}'"

    def test_a_floor_over_several_heights_cuts_each_in_a_window_of_its_own(
        self,
    ) -> None:
        sheet = step_file(plane_face(100, -2.0), plane_face(120, -9.0, wrapped=True))
        p = read_one(self.FLOOR, "FinishFloor", band=(-1.975, -9.0), sheet_text=sheet)
        assert p.levels == (-2.0, -9.0)
        high, low = translate_pass(p, WCS)
        assert (high.name, low.name) == (f"{p.name} (1/2)", f"{p.name} (2/2)")
        assert (high.strategy, low.strategy) == ("flat", "flat")
        assert (
            high.optional["bottomHeight_offset"],
            high.optional["topHeight_offset"],
        ) == (
            "-2.000000 mm",
            "-1.975000 mm",
        )
        assert (
            low.optional["bottomHeight_offset"],
            low.optional["topHeight_offset"],
        ) == (
            "-9.000000 mm",
            "-8.975000 mm",
        )
        assert high.selection == low.selection

    def test_a_floor_at_one_level_or_none_keeps_the_passs_window(self) -> None:
        one_level = read_one(
            self.FLOOR,
            "FinishFloor",
            band=(1.025, 1.0),
            sheet_text=step_file(plane_face(100, 1.0)),
        )
        none = read_one(
            self.FLOOR, "FinishFloor", band=(5.0, 1.0), sheet_text=step_file()
        )
        for p, levels, top in (
            (one_level, (1.0,), "1.025000 mm"),
            (none, (), "5.000000 mm"),
        ):
            assert p.levels == levels
            op = one(p)
            assert op.name == p.name
            assert op.optional["topHeight_offset"] == top

    def test_a_top_no_higher_than_the_highest_level_keeps_the_passs_window(
        self,
    ) -> None:
        sheet = step_file(plane_face(100, -2.0), plane_face(120, -9.0))
        p = read_one(self.FLOOR, "FinishFloor", band=(-2.0005, -9.0), sheet_text=sheet)
        assert p.levels == (-2.0, -9.0)
        assert one(p).name == p.name

    def test_a_floor_with_no_sheet_states_no_levels(self) -> None:
        p = read_one(self.FLOOR, "FinishFloor", band=(1.025, 1.0))
        assert p.levels is None
        assert len(translate_pass(p, WCS)) == 1

    def test_floor_levels_are_the_up_facing_planes_inside_the_window(self) -> None:
        s = "0.707106781186548"
        sheet = step_file(
            plane_face(100, 3.0),
            plane_face(120, 3.0),
            plane_face(140, 3.0005),
            plane_face(160, 2.0, normal="0.,0.,-1."),
            plane_face(180, 2.5, sense="F"),
            plane_face(200, 1.0, normal="0.,0.,-1.", sense="F"),
            plane_face(220, 1.5, normal="1.,0.,0."),
            plane_face(240, 1.5, normal=f"{s},0.,{s}"),
            plane_face(260, 9.0),
            plane_face(280, -9.0),
            plane_face(300, 1.5, surface="CYLINDRICAL_SURFACE"),
        )
        assert plan.floor_levels(sheet, WCS, 0.0, 5.0) == (3.0005, 1.0)

    def test_floor_levels_read_the_files_unit_and_the_setups_frame(self) -> None:
        sheet = step_file(
            plane_face(100, 0.0, normal="0.,-1.,0."), unit="SI_UNIT($,.METRE.)"
        )
        wcs = Frame(Vec3(10.0, 5.0, 0.0), Vec3(1.0, 0.0, 0.0), Vec3(0.0, -1.0, 0.0))
        assert plan.floor_levels(sheet, wcs, -2000.0, 0.0)[0] == pytest.approx(-1995.0)

    def test_floor_levels_of_nothing(self) -> None:
        assert plan.floor_levels("", WCS, 0.0, 5.0) == ()
        assert plan.floor_levels(step_file(), WCS, 0.0, 5.0) == ()

    def test_an_annular_floor_is_lapped_round_its_rings_outer_edge(self) -> None:
        ring = {
            "center": [3.0, 0.0],
            "inner_radius": 1.0,
            "outer_radius": 2.5,
            "z": 0.0,
        }
        pass_ = milling_pass(
            {
                "family": "Floor",
                "stepover": 3.0,
                "pattern": {"kind": "Annular", "floors": [ring]},
            },
            "FinishFloor",
        )
        pass_["radial_stock_to_leave"] = 0.2
        [[p]] = passes_of([pass_])
        s = spec_of(p)
        assert (s.kind, s.levels) == ("annular_floor", (0.0,))
        op = one(s)
        assert op.strategy == "contour2d"
        assert isinstance(op.selection, CurveSelection)
        [circle] = op.selection.chains
        assert plan_turn(circle.chain) == 1
        for q in circle.chain.pieces:
            assert isinstance(q, Arc)
            for point in q.points:
                assert math.hypot(point.x - 3.0, point.y) == pytest.approx(2.5)
        assert op.parameters["stockToLeave"] == "0.200000 mm"
        assert "doMultipleDepths" not in op.parameters
        assert op.optional["bottomHeight_offset"] == "0.000000 mm"

    def test_a_trace_and_an_unknown_family_are_not_translated(self) -> None:
        trace = read_one(
            {"family": "Trace", "laps": [{"points": [[0, 0, 0]], "is_closed": False}]}
        )
        assert trace.unmapped_reason == "no translation of a Trace tactic"
        future = read_one({"family": "Engrave", "glyphs": []})
        assert future.unmapped_reason == "no translation of a Engrave tactic"
        with pytest.raises(Unmapped):
            translate_pass(future, WCS)


class TestHeightsAndFeeds:
    slot: ClassVar[Job] = {"family": "Slot", "outlines": [SQUARE_CCW], "stepdown": 2.0}

    def test_the_tool_feeds_from_the_feed_distance_above_the_top(self) -> None:
        pass_ = milling_pass(self.slot, "RoughSlot")
        heights = pass_["heights"]
        assert isinstance(heights, dict)
        heights["feed_distance"] = 0.75
        pass_["tolerance"] = 0.004
        [[p]] = passes_of([pass_])
        op = one(spec_of(p))
        assert op.optional["feedHeight_offset"] == "10.750000 mm"
        assert op.optional["tolerance"] == "0.004000 mm"
        assert spec_of(p).feeds.retract_feed_rate is None
        assert op.optional["allowRapidRetract"] is True

    def test_a_pass_that_retracts_at_feed_feeds_from_the_retract_height(self) -> None:
        pass_ = milling_pass(self.slot, "RoughSlot")
        feeds = pass_["feeds"]
        assert isinstance(feeds, dict)
        feeds["retract"] = {"kind": "Feed", "feed_rate": 400.0}
        [[p]] = passes_of([pass_])
        assert spec_of(p).feeds.retract_feed_rate == 400.0
        op = one(spec_of(p))
        assert op.optional["feedHeight_offset"] == op.optional["retractHeight_offset"]
        assert op.optional["retractHeight_offset"] == "20.000000 mm"
        assert op.optional["allowRapidRetract"] is False


class TestCollision:
    rough: ClassVar[Job] = {
        "family": "AdaptiveRough",
        "containment": None,
        "stepdown": 2.0,
        "stepover": 1.0,
        "ramp": RAMP,
    }

    def translated(
        self, tactic: Job, intent: str, collision: Job | None
    ) -> tuple[OperationSpec, ...]:
        pass_ = milling_pass(tactic, intent)
        if collision is not None:
            pass_["collision"] = collision
        [[p]] = passes_of([pass_])
        return translate_pass(spec_of(p), WCS)

    def test_a_pass_keeps_its_shaft_and_holder_off_by_tp_rs_clearances(self) -> None:
        collision = {
            "shaft_clearance": 0.2,
            "holder_clearance": 1.5,
            "response": "LeaveOut",
        }
        [op] = self.translated(self.rough, "AdaptiveRough", collision)
        keys = (
            "useShaftAndHolder",
            "useShaft",
            "shaftClearance",
            "useHolder",
            "holderClearance",
        )
        assert {k: op.optional[k] for k in keys} == {
            "useShaftAndHolder": True,
            "useShaft": True,
            "shaftClearance": "0.200000 mm",
            "useHolder": True,
            "holderClearance": "1.500000 mm",
        }
        assert op.shaft_and_holder_mode == "'trimmed'"
        assert op.optional["holderCollisionProtectionAgainstStock"] is True
        [unchecked] = self.translated(self.rough, "AdaptiveRough", None)
        assert "holderCollisionProtectionAgainstStock" not in unchecked.optional

    def test_a_chamfer_keeps_its_holder_off_alone_and_lifts(self) -> None:
        line = {"vertexes": [[0, 0, 0], [20, 0, 0]], "is_closed": False, "z": 5.0}
        collision = {"holder_clearance": 0.635, "response": "Lift"}
        [op] = self.translated(
            {"family": "Chamfer", "edges": [line], "width": 1.0, "axial_shift": 0.2},
            "Chamfer",
            collision,
        )
        assert (op.optional["useShaft"], op.optional["useHolder"]) == (False, True)
        assert "shaftClearance" not in op.optional
        assert op.shaft_and_holder_mode == "'non trimmed'"

    def test_a_pass_that_checks_neither_turns_the_check_off(self) -> None:
        [op] = self.translated(self.rough, "AdaptiveRough", None)
        assert op.optional["useShaftAndHolder"] is False
        assert op.shaft_and_holder_mode is None
        tap = one(read_drill({"kind": "Tap"}))
        assert tap.optional["useShaftAndHolder"] is False


class TestLevels:
    def test_levels_step_down_from_the_top_with_the_remainder_last(self) -> None:
        assert plan.stepped_levels(10.0, 0.0, 4.0) == (6.0, 2.0, 0.0)
        assert plan.stepped_levels(10.0, 0.0, 5.0) == (5.0, 0.0)
        assert plan.stepped_levels(10.0, 0.0, 12.0) == (0.0,)

    def test_stepped_levels_take_even_stepdowns_and_a_finishing_one(self) -> None:
        def finishing(step: float, last: float) -> dict[str, ParamValue]:
            return {
                "doMultipleDepths": True,
                "useEvenStepdowns": True,
                "numberOfFinishingStepdowns": 1,
                "finishingStepdown": f"{last:.6f} mm",
                "maximumStepdown": f"{step + 0.001:.6f} mm",
            }

        assert ops.stepdowns(10.0, [6.0, 2.0, 0.0]) == finishing(4.0, 2.0)
        assert ops.stepdowns(-0.635, [-6.985, -7.112]) == finishing(6.35, 0.127)

    def test_equal_gaps_take_no_finishing_stepdown(self) -> None:
        assert ops.stepdowns(10.0, [5.0, 0.0]) == {
            "doMultipleDepths": True,
            "useEvenStepdowns": True,
            "maximumStepdown": "5.001000 mm",
        }

    def test_a_last_gap_within_the_tolerance_takes_no_finishing_stepdown(self) -> None:
        for levels, step in (
            ([-3.1749, -6.3498, -6.35], "3.175900 mm"),
            ([-3.175, -6.35, -6.35], "3.176000 mm"),
        ):
            params = ops.stepdowns(0.0, levels)
            assert "numberOfFinishingStepdowns" not in params
            assert params["maximumStepdown"] == step

    def test_one_level_takes_no_multiple_depths(self) -> None:
        assert ops.stepdowns(10.0, [0.0]) == {}
        assert ops.stepdowns(10.0, []) == {}


# ------------------------------------------------------------------ curves


class TestCurves:
    def test_an_arc_bulges_right_of_its_chord_ccw_and_left_cw(self) -> None:
        from camkit.cam_export.records import Curve

        curve = Curve(((10, 0, 1), (10, 4, -1)), True, 2.0)
        ccw, cw = plan.segments(curve)
        assert ccw == (Vec3(10, 0, 2.0), Vec3(10, 4, 2.0), Vec3(12.0, 2.0, 2.0))
        assert cw == (Vec3(10, 4, 2.0), Vec3(10, 0, 2.0), Vec3(12.0, 2.0, 2.0))

    def test_an_open_curve_has_no_closing_segment_and_lines_merge(self) -> None:
        from camkit.cam_export.records import Curve

        curve = Curve(((0, 0, 0), (1, 0, 0), (1, 1, 0)), False, 3.0)
        assert plan.chain(curve, WCS) == Chain(
            (Polyline((Vec3(0, 0, 3.0), Vec3(1, 0, 3.0), Vec3(1, 1, 3.0))),), False
        )

    def test_a_curve_is_carried_into_part_coordinates_by_its_setups_frame(
        self,
    ) -> None:
        wcs = Frame(Vec3(7, 0, 0), Vec3(0, 1, 0), Vec3(-1, 0, 0))
        assert wcs.to_parent_point(Vec3(2, 3, 4)) == Vec3(3, 2, -3)


class TestOffChord:
    def test_a_semicircles_middle_lies_its_radius_off_its_chord(self) -> None:
        a = Arc(Vec3(-5, 0, 0), Vec3(0, 5, 0), Vec3(5, 0, 0))
        assert plan.off_chord(a) == pytest.approx(5.0)

    def test_three_points_in_a_line_lie_on_it(self) -> None:
        assert plan.off_chord(Arc(Vec3(0, 0, 0), Vec3(1, 0, 0), Vec3(3, 0, 0))) == 0.0

    def test_a_middle_beyond_an_end_is_measured_from_that_end(self) -> None:
        a = Arc(Vec3(0, 0, 0), Vec3(4, 3, 0), Vec3(1, 0, 0))
        assert plan.off_chord(a) == pytest.approx(math.hypot(3, 3))

    def test_ends_in_one_point_measure_from_that_point(self) -> None:
        a = Arc(Vec3(1, 1, 1), Vec3(1, 1, 3), Vec3(1, 1, 1))
        assert plan.off_chord(a) == pytest.approx(2.0)


class TestToolNumbers:
    def test_tools_are_numbered_in_the_order_the_job_first_uses_them(self) -> None:
        j = job([])
        j["tools"] = {k: tool_json() for k in ("aa", "bb", "cc", "dd")}
        j["actions"] = [
            dict(drill_pass({"kind": "Drill"}), tool=k)
            for k in ("cc", "aa", "cc", "bb")
        ]
        export = build(j)
        assert plan.tool_numbers(export) == {"cc": 1, "aa": 2, "bb": 3, "dd": 4}
        fixed = {ToolKey("aa"): 12, ToolKey("bb"): 7}
        assert plan.tool_numbers(export, fixed) == {
            "aa": 12,
            "bb": 7,
            "cc": 13,
            "dd": 14,
        }


# ------------------------------------------------------------------ reframe


def turned(wcs: Frame, deg: float, origin: Vec3) -> Frame:
    """``wcs`` turned ``deg`` about its z and moved to ``origin``."""
    a = math.radians(deg)
    x = wcs.x_axis.scaled(math.cos(a)) + wcs.y_axis.scaled(math.sin(a))
    return Frame(origin, x.normalized(), wcs.z_axis)


type Stated = tuple[
    str,
    str,
    list[dict[str, object]],
    object,
    str | None,
    dict[str, tuple[float, str, float, Vec3 | None]],
]


def over_part(
    fops: tuple[OperationSpec, ...], refs: dict[str, plan.HeightRef], wcs: Frame
) -> list[Stated]:
    """Every WCS height as the part's height along the tool axis, every pass
    angle as a direction in the part: the same in any WCS along that axis."""
    base = wcs.origin.dot(wcs.z_axis)
    x, y = wcs.x_axis, wcs.y_axis
    out: list[Stated] = []
    for fop in fops:
        stated: list[dict[str, object]] = []
        for params in (fop.parameters, fop.optional, fop.after_selection):
            moved: dict[str, object] = dict(params)
            modes = [
                k for k in params if k.endswith("_mode") and params[k] == "'from wcs'"
            ]
            for mode in modes:
                offset = mode.removesuffix("_mode") + "_offset"
                moved[offset] = round(ops.mm_value(params[offset]) + base, 5)
            angle = params.get("passAngle")
            if isinstance(angle, str):
                a = math.radians(float(angle.removesuffix(" deg")))
                d = x.scaled(math.cos(a)) + y.scaled(math.sin(a))
                moved["passAngle"] = tuple(round(c, 9) for c in d)
            stated.append(moved)
        restated: dict[str, tuple[float, str, float, Vec3 | None]] = {
            h: (round(z + base, 5), r.reference, round(r.z + base, 5), r.point)
            for h, (z, r) in ops.restate_heights(fop.optional, refs).items()
        }
        out.append(
            (
                fop.name,
                fop.strategy,
                stated,
                fop.selection,
                fop.shaft_and_holder_mode,
                restated,
            )
        )
    return out


class TestReframe:
    LINE: ClassVar[Job] = {
        "vertexes": [[0, 0, 0], [20, 0, 0]],
        "is_closed": False,
        "z": 5.0,
    }
    CIRCLE_CW: ClassVar[Job] = {
        "vertexes": [[5, 0, -1], [-5, 0, -1]],
        "is_closed": True,
        "z": 0.0,
    }
    WALL: ClassVar[Job] = {
        "vertexes": [[0, 0, 0], [0, 10, 0]],
        "is_closed": False,
        "z": 1.0,
    }
    RING: ClassVar[Job] = {
        "center": [3.0, 0.0],
        "inner_radius": 1.0,
        "outer_radius": 2.5,
        "z": 0.0,
    }
    CONE: ClassVar[Job] = {
        "center": [10.0, 0.0],
        "top_radius": 6.0,
        "top": 2.0,
        "bottom_radius": 4.0,
        "bottom": 0.0,
    }
    THREAD: ClassVar[Job] = {
        "diameter": 6.0,
        "height": 0.5,
        "pitch": 1.0,
        "handedness": "Right",
        "side": "Internal",
        "radial_cuts": 2,
    }
    RELATIVE: ClassVar[Job] = {
        "clearance": {"from": "StockTop", "offset": 3.0},
        "top": {"from": "PartTop", "offset": 0.0},
        "bottom": {"from": "FeatureBottom", "offset": 0.0, "point": [1.0, 2.0, 0.0]},
    }
    SHEET = "surfaces/1.step"

    def passes(self) -> list[tuple[str, Job, str, float | None]]:
        """One pass of every family the translators take."""
        sheet = self.SHEET
        square = SQUARE_CCW
        tactics: list[tuple[str, Job, str, tuple[float, float]]] = [
            ("face", {"family": "Face", "outlines": [square], "layers": 2, "stepover": 6.0, "pass_angle_deg": 30.0, "pass_extension": 6.0, "side_extension": 1.0}, "FacingRough", (4.5, 0.0)),
            ("adaptive", {"family": "AdaptiveRough", "stepdown": 2.0, "stepover": 1.0, "ramp": RAMP, "min_trochoid_radius": 0.1}, "AdaptiveRough", (10.0, 0.0)),
            ("pocket", {"family": "TraditionalRough", "containment": {"curves": [square]}, "stepdown": 2.0, "stepover": 1.0, "ramp": RAMP}, "TraditionalRough", (10.0, 0.0)),
            ("wall", dict(CONTOUR, feed_out_above=1.0), "FinishWall", (10.0, 0.0)),
            ("helix", {"family": "Bore", "walls": [self.CIRCLE_CW], "stepdown": 1.0, "is_helical": True}, "Rough", (10.0, 0.0)),
            ("hole wall", {"family": "Bore", "walls": [self.CIRCLE_CW], "stepdown": 3.0, "is_helical": False}, "FinishWall", (10.0, 0.0)),
            ("slot", {"family": "Slot", "outlines": [square], "stepdown": 2.0}, "RoughSlot", (10.0, 5.0)),
            ("chamfer", {"family": "Chamfer", "edges": [self.LINE], "width": 1.0, "axial_shift": 0.2}, "Chamfer", (10.0, 0.0)),
            ("floors", {"family": "Floor", "stepover": 3.0, "pattern": {"kind": "Sweep", "containment": {"curves": [square]}}}, "FinishFloor", (-1.975, -9.0)),
            ("annular floor", {"family": "Floor", "stepover": 3.0, "pattern": {"kind": "Annular", "floors": [self.RING]}}, "FinishFloor", (10.0, 0.0)),
            ("scallop", {"family": "SurfaceFinish", "pattern": {"kind": "Scallop", "bound": {"kind": "Containment", "curves": [square]}}, "stepover": 0.4}, "Finish", (10.0, 0.0)),
            ("spiral", {"family": "SurfaceFinish", "pattern": {"kind": "Spiral", "cones": [self.CONE]}, "stepover": 0.4}, "CountersinkSpiral", (2.0, 0.0)),
            ("undercut", {"family": "Undercut", "walls": [self.WALL], "levels": [1.0, 2.0, 3.0], "tip_top": 3.0}, "Finish", (3.0, 1.0)),
            ("thread", {"family": "ThreadMill", "holes": [{"start": [1, 2, 10], "bottom": [1, 2, -3]}], "hop": 4.5, **self.THREAD}, "FinishThread", (10.0, -3.0)),
        ]  # fmt: skip
        out: list[tuple[str, Job, str, float | None]] = [
            (name, milling_pass(t, intent, band, sheets=sheet), "FlatEndmill", None)
            for name, t, intent, band in tactics
        ]
        geodesic = milling_pass(
            {
                "family": "SurfaceFinish",
                "pattern": {"kind": "Geodesic", "morphs": True},
                "stepover": 0.4,
            },
            "Finish",
            sheets=sheet,
        )
        out.append(("geodesic", geodesic, "BallEndmill", None))
        out.append(
            (
                "dovetail",
                milling_pass(tactics[12][1], "Finish", (3.0, 1.0)),
                "DovetailCutter",
                30.0,
            )
        )
        out.append(
            (
                "pecked drill",
                drill_pass({"kind": "Drill", "peck": {"depth": 4.0, "retract": 0.5}}),
                "DrillBit",
                None,
            )
        )
        out.append(("tap", drill_pass({"kind": "Tap"}), "CuttingTap", None))
        for _, p, _, _ in out:
            heights = p["heights"]
            assert isinstance(heights, dict)
            heights["relative"] = self.RELATIVE
            p["collision"] = {
                "shaft_clearance": 0.5,
                "holder_clearance": 1.0,
                "response": "LeaveOut",
            }
        return out

    def read_in(
        self, pass_: Job, kind: str, taper: float | None, wcs: Frame
    ) -> plan.SetupPasses:
        extra: dict[str, object] = {} if taper is None else {"taper_deg": taper}
        j = job([pass_], tool=tool_json(kind, 4.0, **extra))
        z, x = wcs.z_axis, wcs.x_axis
        j["setups"] = [
            {
                "process": "Milling",
                "direction": list(z),
                "wcs": {
                    "origin": list(wcs.origin),
                    "x_axis": list(x),
                    "z_axis": list(z),
                },
            }
        ]
        two_floors = step_file(
            plane_face(100, -2.0), plane_face(120, -9.0, wrapped=True)
        )
        [setup] = plan.read_setups(build(j, {self.SHEET: two_floors}))
        return setup

    def assert_alike(self, export_wcs: Frame, user_wcs: Frame) -> None:
        for name, pass_, kind, taper in self.passes():
            setup = self.read_in(pass_, kind, taper, export_wcs)
            moved = plan.reframe(setup, user_wcs)
            assert moved.wcs == user_wcs
            [p], [q] = setup.passes, moved.passes
            ps, qs = spec_of(p), spec_of(q)
            fops = translate_pass(ps, setup.wcs)
            assert fops, name
            assert over_part(
                translate_pass(qs, user_wcs), dict(qs.references), user_wcs
            ) == (over_part(fops, dict(ps.references), setup.wcs)), name

    def test_a_setup_reframed_about_its_axis_makes_the_same_operations(self) -> None:
        self.assert_alike(WCS, turned(WCS, 30.0, Vec3(3.0, -7.0, 12.5)))

    def test_a_tilted_setup_reframed_about_its_axis_makes_the_same_operations(
        self,
    ) -> None:
        tilted = Frame(Vec3(0.0, 0.0, 0.0), Vec3(1.0, 0.0, 0.0), Vec3(0.0, 0.6, 0.8))
        self.assert_alike(tilted, turned(tilted, -110.0, Vec3(4.0, -3.0, 20.0)))

    def test_the_heights_and_the_pass_angle_move_and_the_rest_stays(self) -> None:
        _, pass_, kind, taper = self.passes()[0]
        setup = self.read_in(pass_, kind, taper, WCS)
        [p] = setup.passes
        [q] = plan.reframe(setup, turned(WCS, 90.0, Vec3(5.0, 5.0, 4.5))).passes
        ps, qs = spec_of(p), spec_of(q)
        assert (qs.z_range, qs.band, qs.tip_stop, qs.clearance) == (
            (-4.5, 0.0),
            (0.0, -4.5),
            -4.5,
            15.5,
        )
        assert {k: r.z for k, r in qs.references.items()} == {
            "clearance": 12.5,
            "top": 0.0,
            "bottom": -4.5,
        }
        assert qs.face_passes is not None and qs.face_passes.pass_angle_deg == 300.0
        assert qs.face_outlines == ps.face_outlines
        assert ps.z_range == (0.0, 4.5)

    def test_a_wcs_along_another_axis_is_refused(self) -> None:
        setup = plan.SetupPasses(0, "1 +Z", Vec3(0, 0, 1), WCS, ())
        from camkit.errors import InvalidInput

        for z in (Vec3(0, 0, -1), Vec3(0, 0.6, 0.8), Vec3(0, 1e-5, 1).normalized()):
            x = Vec3(1, 0, 0)
            with pytest.raises(InvalidInput):
                plan.reframe(setup, Frame(Vec3(0, 0, 0), x, z))
        noisy = Frame(Vec3(0, 0, 0), Vec3(1, 0, 0), Vec3(1e-12, 0, 1).normalized())
        assert plan.reframe(setup, noisy).wcs == noisy

    def test_a_pass_refused_before_it_was_planned_reframes_as_it_is(self) -> None:
        p = drill_pass({"kind": "Drill"})
        for key in ("heights", "feeds", "tactic"):
            del p[key]
        p["failed"] = "refused"
        [setup] = plan.read_setups(build(job([p])))
        [q] = plan.reframe(setup, turned(WCS, 45.0, Vec3(1.0, 2.0, 3.0))).passes
        assert q == setup.passes[0]


def test_cylinder_selection_is_the_only_one_that_touches_the_part() -> None:
    p = read_one(
        {
            "family": "ThreadMill",
            "holes": [{"start": [1, 2, 10], "bottom": [1, 2, -3]}],
            "hop": 4.5,
            **TestReframe.THREAD,
        },
        "FinishThread",
        band=(10.0, -3.0),
    )
    assert isinstance(one(p).selection, CylinderSelection)
