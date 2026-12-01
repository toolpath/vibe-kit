"""Turning translated into Fusion's turning setups, operations and tools,
without Fusion. A 40 mm bar along +x, its frame's radial along -y, z 0 at the
origin. UNTESTED live: no lathe plan has been applied.

Ported from vibe-kit ``tests/test_turning.py``.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from camkit.cam_export.translate import turning as t
from camkit.cam_export.translate.operations import (
    OperationSpec,
    PointSelection,
    SheetSelection,
    Unmapped,
)
from camkit.cam_export.translate.turning import (
    Cutting,
    Grip,
    Holder,
    Insert,
    LatheDrill,
    LatheHold,
    LatheTool,
    TurnedFeature,
    TurningAction,
    TurningFrame,
    TurningJob,
)
from camkit.geometry import Vec3

FRAME = TurningFrame(Vec3(0, 0, 0), Vec3(1, 0, 0), Vec3(0, -1, 0))
OUTLINE = (((-60.0, 0.0), (1.0, 0.0), (1.0, 20.0), (-60.0, 20.0)),)
OP1 = LatheHold(1, "MinusZ", Grip(-60, -50, 40))
OP2 = LatheHold(2, "PlusZ", Grip(-15, -5, 30))
CUTTING = Cutting(
    True, surface_speed_m_per_min=250.0, feed_per_rev=0.3, depth_of_cut=2.0
)
INSERT = LatheTool("insert", Insert("General"))
DRILL = LatheDrill(12.0)


def job(
    features: dict[str, TurnedFeature],
    tools: dict[str, LatheTool | LatheDrill] | None = None,
) -> TurningJob:
    return TurningJob(
        FRAME,
        4000.0,
        features,
        tools if tools is not None else {"t": INSERT, "d": DRILL},
        OUTLINE,
    )


def action(operation: str, features: tuple[str, ...], **extra: object) -> TurningAction:
    fields: dict[str, object] = {"tool": "t", "cutting": CUTTING, **extra}
    return TurningAction(operation, operation, features, **fields)  # type: ignore[arg-type]


def one(a: TurningAction, j: TurningJob, setup: LatheHold = OP1) -> OperationSpec:
    [op] = t.translate(a, j, setup)
    return op


def od(*curve: tuple[float, float], **extra: object) -> TurnedFeature:
    return TurnedFeature("OdProfile", (tuple(curve),), "PlusZ", **extra)  # type: ignore[arg-type]


BORE = TurnedFeature("IdProfile", (((0.0, 10.0), (-30.0, 10.0)),), "PlusZ")
FACE = TurnedFeature("Face", (((0.0, 0.0), (0.0, 15.0)),), "PlusZ", z=0.0)
THREAD = TurnedFeature(
    "OdThread",
    (((0.0, 8.0), (-12.0, 8.0)),),
    "PlusZ",
    pitch=1.5,
    depth=0.92,
    handedness="Right",
)


class TestSetups:
    def test_op1_z_runs_along_the_axis_and_op2_z_against_it(self) -> None:
        j = job({})
        assert t.wcs(j, OP1).z_axis == Vec3(1, 0, 0)
        assert t.wcs(j, OP2).z_axis == Vec3(-1, 0, 0)
        assert t.wcs(j, OP2).x_axis == Vec3(0, -1, 0)

    def test_the_jaws_stand_at_the_grips_end_toward_the_part(self) -> None:
        assert (t.chuck_front(OP1), t.chuck_front(OP2)) == (-50, -15)

    def test_the_initial_stock_is_the_cylinder_round_its_outline(self) -> None:
        assert t.stock_cylinder(job({})) == (-60.0, 1.0, 20.0)


class TestOperations:
    def test_a_profile_is_held_to_its_features_stretch_along_each_setups_z(
        self,
    ) -> None:
        f = TurnedFeature(
            "OdProfile",
            (((-50.0, 15.0), (-20.0, 15.0)),),
            "MinusZ",
            axial_stock_to_leave=0.1,
            radial_stock_to_leave=0.2,
        )
        rough = action(
            "OdRough",
            ("f",),
            rough_axial_stock_to_leave=0.1,
            rough_radial_stock_to_leave=0.2,
        )
        op = one(rough, job({"f": f}), OP2)
        assert op.strategy == "turning_profile_roughing"
        p = op.parameters
        # Op2's Z runs toward -z: the stretch's far end is its front.
        assert (p["frontHeight_offset"], p["backHeight_offset"]) == (
            "50.000000 mm",
            "20.000000 mm",
        )
        assert p["turningMode"] == "'outer'"
        # The feature's own stock and the rough's allowance on top.
        assert (p["xStockToLeave"], p["zStockToLeave"]) == (
            "0.400000 mm",
            "0.200000 mm",
        )
        assert p["tool_surfaceSpeed"] == "250.000000 m/min"
        assert p["tool_feedCuttingRel"] == "0.300000 mm"
        assert op.optional["depthOfCut"] == "2.000000 mm"

    def test_a_bore_is_turned_no_nearer_the_axis_than_its_drill_opened(
        self,
    ) -> None:
        tools: dict[str, LatheTool | LatheDrill] = {
            "t": INSERT,
            "d": DRILL,
            "small": LatheDrill(2.0),
        }
        finish = action("IdFinish", ("f",))
        # A failed drill and a drill of another feature open nothing for it.
        failed = action("Drill", ("f",), tool="small", failed=True)
        elsewhere = action("Drill", ("g",), tool="small")
        before = (failed, elsewhere, action("Drill", ("f",), tool="d"))
        [op] = t.translate(finish, job({"f": BORE}, tools), OP1, before)
        assert op.parameters["turningMode"] == "'inner'"
        after = op.after_selection
        assert after["innerRadius_mode"] == "'from stock id'"
        assert after["innerRadius_offset"] == "6.000000 mm"
        assert after["innerClearance_offset"] == "3.000000 mm"
        assert op.parameters["useStockToLeave"] is False

    def test_a_bore_with_no_drill_before_it_is_held_at_its_narrowest(self) -> None:
        bore = replace(BORE, curves=(((0.0, 10.0), (-30.0, 8.0)),))
        op = one(action("IdFinish", ("f",)), job({"f": bore}))
        assert op.after_selection["innerRadius_offset"] == "8.000000 mm"

    def test_a_face_with_no_stock_to_leave_says_so(self) -> None:
        op = one(action("Face", ("f",)), job({"f": FACE}))
        assert op.parameters["useStockToLeave"] is False
        assert "verticalStockToLeave" not in op.optional

    def test_a_drill_runs_from_the_mouth_to_the_tip_tp_rs_states(self) -> None:
        drilling = action(
            "Drill",
            ("f",),
            tool="d",
            drill_tips={"f": -33.6},
            cutting=Cutting(False, spindle_rpm=800.0, feed_per_rev=0.2),
        )
        op = one(drilling, job({"f": BORE}))
        p = op.parameters
        assert (p["topHeight_offset"], p["bottomHeight_offset"]) == (
            "0.000000 mm",
            "-33.600000 mm",
        )
        assert "drillTipThroughBottom" not in p
        assert p["retractHeight_offset"] == "5.000000 mm"
        assert op.selection == PointSelection("holePoints", (Vec3(0, 0, 0),))
        assert p["tool_feedPlunge"] == "160.000000 mmpm"

    def test_a_part_off_plunges_at_the_station_tp_rs_states(self) -> None:
        face = TurnedFeature(
            "Face",
            (((-40.0, 0.0), (-40.0, 15.0)),),
            "MinusZ",
            z=-40.0,
            axial_stock_to_leave=0.5,
        )
        blade = LatheTool("blade", Insert("Grooving", width=3.0))
        part_off = action("PartOff", ("f",), parting_station=-41.5)
        op = one(part_off, job({"f": face}, {"t": blade}), OP2)
        # The blade's side toward the part at z -41.5, beyond the -z face; its
        # center, Fusion's reference, at -43; op2's Z runs toward -z.
        assert op.parameters["backHeight_offset"] == "43.000000 mm"

    def test_several_faces_of_one_action_are_faced_each(self) -> None:
        g = TurnedFeature("Face", (((-5.0, 15.0), (-5.0, 20.0)),), "PlusZ", z=-5.0)
        ops = t.translate(action("Face", ("f", "g")), job({"f": FACE, "g": g}), OP1)
        assert [op.name for op in ops] == ["Face a", "Face b"]
        assert [op.parameters["frontHeight_offset"] for op in ops] == [
            "0.000000 mm",
            "-5.000000 mm",
        ]

    def test_a_thread_states_its_pitch_depth_and_hand(self) -> None:
        left = replace(THREAD, handedness="Left")
        p = one(action("Thread", ("f",)), job({"f": left})).parameters
        assert (p["threadPitch"], p["threadDepth"]) == ("1.500000 mm", "0.920000 mm")
        assert p["threadingHand"] == "'left'"

    def test_a_thread_turns_at_the_one_speed_tp_rs_states(self) -> None:
        a = action(
            "Thread",
            ("f",),
            thread_spindle_rpm={"f": 2984.155},
            tolerance=0.01,
            cutting=Cutting(False, surface_speed_m_per_min=150.0, depth_of_cut=0.25),
        )
        p = one(a, job({"f": THREAD})).parameters
        assert p["tool_useConstantSurfaceSpeed"] is False
        assert p["tool_spindleSpeed"] == "2984.155000 rpm"
        assert p["tolerance"] == "0.010000 mm"

    def test_a_thread_machines_the_faces_of_its_sheet(self) -> None:
        a = action("Thread", ("f",), sheet_step="sheets/3.step")
        op = one(a, job({"f": THREAD}))
        assert op.selection == SheetSelection(
            "threadFaces", "sheets/3.step", as_faces=True
        )
        both = action("Thread", ("f", "g"), sheet_step="sheets/3.step")
        with pytest.raises(Unmapped):
            t.translate(both, job({"f": THREAD, "g": THREAD}), OP1)

    def test_a_thread_infeeds_as_tp_rs_does_equal_area_along_the_flank(
        self,
    ) -> None:
        # 0.92 mm deep, the first pass 0.23: k passes reach 0.23 sqrt(k), so 16.
        a = action("Thread", ("f",), cutting=replace(CUTTING, depth_of_cut=0.23))
        p = one(a, job({"f": THREAD})).parameters
        assert (p["infeedMode"], p["numberOfStepdowns"], p["infeedAngle"]) == (
            "'reduced'",
            16,
            "30.0 deg",
        )

    def test_a_face_is_faced_in_layers(self) -> None:
        op = one(action("Face", ("f",)), job({"f": FACE}))
        assert op.parameters["doMultiplePasses"] is True
        assert op.parameters["stepover"] == "2.000000 mm"

    def test_a_finish_and_a_rough_keep_fusions_leads(self) -> None:
        f = od((0.0, 10.0), (-30.0, 10.0))
        for name in ("OdFinish", "OdRough"):
            op = one(action(name, ("f",)), job({"f": f}))
            assert not {"doLeadOut", "entry_distance"} & op.optional.keys(), name

    def test_every_piece_of_its_stock_is_cut(self) -> None:
        op = one(action("OdRough", ("f",)), job({"f": od((0.0, 10.0), (-30.0, 10.0))}))
        assert op.optional["machineMultipleRegions"] is True

    def test_the_tailstock_is_used_where_the_action_says_it_supports_the_part(
        self,
    ) -> None:
        j = job({"f": od((0.0, 10.0), (-30.0, 10.0))})
        held = one(action("OdRough", ("f",), is_supported=True), j)
        free = one(action("OdRough", ("f",), is_supported=False), j)
        assert (held.optional["useTailstock"], free.optional["useTailstock"]) == (
            True,
            False,
        )

    def test_a_groove_is_plunged_at_even_steps_with_no_cleanup(self) -> None:
        g = TurnedFeature(
            "OdGroove",
            (((-5.0, 10.0), (-5.0, 8.0), (-9.0, 8.0), (-9.0, 10.0)),),
            "PlusZ",
        )
        p = one(action("Groove", ("f",)), job({"f": g})).parameters
        assert (
            p["useEvenDepthOfCut"],
            p["maximumGrooveStepover"],
            p["cuspCleanupMethod"],
        ) == (True, "1.000000 mm", "'noCleanup'")

    def test_a_part_off_runs_its_blade_corner_past_the_axis(self) -> None:
        face = TurnedFeature(
            "Face", (((-40.0, 0.0), (-40.0, 15.0)),), "MinusZ", z=-40.0
        )
        blade = LatheTool("blade", Insert("Grooving", width=3.0, corner_radius=0.2))
        part_off = action("PartOff", ("f",), parting_station=-41.0)
        op = one(part_off, job({"f": face}, {"t": blade}), OP2)
        assert op.parameters["belowInnerRadiusDistance"] == "0.700000 mm"

    def test_a_face_groove_is_unmapped(self) -> None:
        g = TurnedFeature("FaceGroove", (((0.0, 8.0), (-2.0, 8.0)),), "PlusZ")
        with pytest.raises(Unmapped):
            t.translate(action("Groove", ("f",)), job({"f": g}), OP1)


SQUARE = Holder("Right", "Square", 25.0, 25.0, style="L")


class TestTools:
    def test_a_general_insert_in_a_square_shank_is_a_general_tool(self) -> None:
        cnmg = LatheTool(
            "CNMG",
            Insert(
                "General",
                shape="C",
                corner_radius=0.8,
                inscribed_circle=12.7,
                thickness=4.76,
            ),
            SQUARE,
        )
        tool = t.fusion_tool("g", cnmg, 1)
        assert tool["type"] == "turning general"
        g = tool["geometry"]
        assert isinstance(g, dict)
        assert (g["SC"], g["INSD"], g["RE"], g["S"]) == ("C", 12.7, 0.8, 4.76)
        holder = tool["holder"]
        assert isinstance(holder, dict)
        assert (holder["THSC"], holder["HAND"]) == ("L", "R")
        setup = tool["setup"]
        assert isinstance(setup, dict) and setup["compensation"] == "tip tangent"
        assert tool["post-process"] == {"number": 1}

    def test_a_round_shank_is_a_boring_bar(self) -> None:
        ccmt = LatheTool(
            "CCMT",
            Insert("General", shape="C", corner_radius=0.4, clearance_deg=7.0),
            Holder("Right", "Round", 16.0, 16.0, style="L"),
            angle_deg=90.0,
        )
        tool = t.fusion_tool("g", ccmt, 2)
        holder = tool["holder"]
        assert isinstance(holder, dict)
        assert (tool["type"], holder["THSC"]) == ("turning boring", "boring bar l")
        assert holder["tool_roundShank"] is True

    def test_grooving_and_threading_inserts(self) -> None:
        groove = LatheTool(
            "GROOVE",
            Insert("Grooving", width=3.0, corner_radius=0.2),
            SQUARE,
            compensation="Tip",
        )
        tool = t.fusion_tool("g", groove, 3)
        g = tool["geometry"]
        assert isinstance(g, dict)
        assert (tool["type"], g["SC"], g["tool_grooveWidth"]) == (
            "turning grooving",
            "groove square",
            3.0,
        )
        threading = LatheTool(
            "THREAD",
            Insert("Threading", pitch_min=1.0, pitch_max=2.0, tip_radius=0.1),
            SQUARE,
        )
        tool = t.fusion_tool("g", threading, 4)
        g = tool["geometry"]
        assert isinstance(g, dict)
        assert (tool["type"], g["TPN"], g["TPX"]) == ("turning threading", 1.0, 2.0)
