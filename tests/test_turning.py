"""Translating a format-2 export's lathe setups and turning actions, without Fusion.

    python3 -m unittest discover tests
"""

import unittest

from tp_import import plan, turning
from tp_import.operations import Unmapped

# A Ø40 bar along +x, its frame's radial along −y: z 0 at the origin.
TURNING = {
    "frame": {"location": [0, 0, 0], "direction": [1, 0, 0], "radial": [0, -1, 0]},
    "split": -20.0,
    "max_spindle_rpm": 4000.0,
}
INITIAL_STOCK = {"outline": [[[-60.0, 0.0], [1.0, 0.0], [1.0, 20.0], [-60.0, 20.0]]]}
OP1 = {"process": "Turning", "op": 1, "chuck": "MinusZ", "grip": {"z_min": -60, "z_max": -50, "diameter": 40}}
OP2 = {"process": "Turning", "op": 2, "chuck": "PlusZ", "grip": {"z_min": -15, "z_max": -5, "diameter": 30}}
CUTTING = {"purpose": "Roughing", "constant_surface_speed": True, "surface_speed_m_per_min": 250.0,
           "feed_per_rev": 0.3, "depth_of_cut": 2.0}


def job(features, tools=None):
    """The export's turning, its turned features each leaving the stocks it states or none."""
    stated = {tag: {"axial_stock_to_leave": 0.0, "radial_stock_to_leave": 0.0, **f} for tag, f in features.items()}
    return {
        "turning": TURNING,
        "turned_features": stated,
        "tools": tools or {"t": {"kind": "TurningTool"}, "d": {"kind": "DrillBit", "geometry": {"diameter": 12.0}}},
    }


def action(operation, features, tool="t", **extra):
    """A turning action as the export states it, a rough leaving no allowance of its own unless
    `extra` says otherwise."""
    rough = {"rough_axial_stock_to_leave": 0.0, "rough_radial_stock_to_leave": 0.0} if operation.endswith("Rough") else {}
    return {"name": operation, "operation": operation, "turned_features": features, "tool": tool,
            "is_supported": False, "cutting": dict(CUTTING), **rough, **extra}


def expr(value):
    return value["expression"]


class Setups(unittest.TestCase):
    def test_op1_s_z_runs_along_the_axis_and_op2_s_against_it(self):
        self.assertEqual(turning.wcs(TURNING, OP1)["z_axis"], [1, 0, 0])
        self.assertEqual(turning.wcs(TURNING, OP2)["z_axis"], [-1, 0, 0])
        self.assertEqual(turning.wcs(TURNING, OP2)["x_axis"], [0, -1, 0])

    def test_the_jaws_stand_at_the_grip_s_end_toward_the_part(self):
        self.assertEqual((turning.chuck_front(OP1), turning.chuck_front(OP2)), (-50, -15))

    def test_the_initial_stock_is_the_cylinder_round_its_outline(self):
        self.assertEqual(turning.stock_cylinder({"initial_stock": INITIAL_STOCK}), (-60.0, 1.0, 20.0))

    def test_lathe_setups_are_read_with_their_actions_named_within_each(self):
        r = plan.Plan.__new__(plan.Plan)
        r.job = {
            "setups": [OP1, OP2, {"process": "Milling", "direction": [0, 0, 1], "wcs": {}}],
            "actions": [action("Face", []) | {"setup": 0}, action("OdRough", []) | {"setup": 0},
                        action("Face", []) | {"setup": 1}, {"setup": 2, "intent": "Rough"}],
        }
        setups = r.lathe_setups()
        self.assertEqual([s["name"] for s in setups], ["Op1 lathe", "Op2 lathe"])
        self.assertEqual([[a["name"] for a in s["actions"]] for s in setups], [["1 Face", "2 OdRough"], ["1 Face"]])


class Operations(unittest.TestCase):
    def test_a_profile_is_held_to_its_feature_s_stretch_along_each_setup_s_z(self):
        od = {"type": "OdProfile", "approach": "MinusZ", "curves": [[[-50.0, 15.0], [-20.0, 15.0]]],
              "axial_stock_to_leave": 0.1, "radial_stock_to_leave": 0.2}
        rough = action("OdRough", ["f"], rough_axial_stock_to_leave=0.1, rough_radial_stock_to_leave=0.2)
        [op] = turning.translate(rough, job({"f": od}), OP2)
        self.assertEqual(op.strategy, "turning_profile_roughing")
        p = op.parameters
        # Op2's Z runs toward −z: the stretch's far end is its front.
        self.assertEqual((expr(p["frontHeight_offset"]), expr(p["backHeight_offset"])), ("50.000000 mm", "20.000000 mm"))
        self.assertEqual(expr(p["turningMode"]), "'outer'")
        # The feature's own stock and the rough's allowance on top.
        self.assertEqual((expr(p["xStockToLeave"]), expr(p["zStockToLeave"])), ("0.400000 mm", "0.200000 mm"))
        self.assertEqual(expr(p["tool_surfaceSpeed"]), "250.000000 m/min")
        self.assertEqual(expr(p["tool_feedCuttingRel"]), "0.300000 mm")
        self.assertEqual(expr(op.optional["depthOfCut"]), "2.000000 mm")

    def test_a_bore_is_turned_no_nearer_the_axis_than_its_drill_opened(self):
        bore = {"type": "IdProfile", "approach": "PlusZ", "curves": [[[0.0, 10.0], [-30.0, 10.0]]]}
        tools = {"t": {"kind": "TurningTool"}, "d": {"kind": "DrillBit", "geometry": {"diameter": 12.0}},
                 "small": {"kind": "DrillBit", "geometry": {"diameter": 2.0}}}
        finish = action("IdFinish", ["f"])
        # A failed drill, a drill of another feature and a drill after the finish open nothing
        # for it.
        failed = action("Drill", ["f"], tool="small", failed="refused")
        elsewhere = action("Drill", ["g"], tool="small")
        later = action("Drill", ["f"], tool="small")
        setup = dict(OP1, actions=[failed, elsewhere, action("Drill", ["f"], tool="d"), finish, later])
        [op] = turning.translate(finish, job({"f": bore}, tools), setup)
        self.assertEqual(expr(op.parameters["turningMode"]), "'inner'")
        after = op.after_selection
        self.assertEqual(expr(after["innerRadius_mode"]), "'from stock id'")
        self.assertEqual(expr(after["innerRadius_offset"]), "6.000000 mm")
        self.assertEqual(expr(after["innerClearance_offset"]), "3.000000 mm")
        self.assertEqual(op.parameters["useStockToLeave"], False)

    def test_a_bore_with_no_drill_before_it_is_held_at_its_narrowest(self):
        bore = {"type": "IdProfile", "approach": "PlusZ", "curves": [[[0.0, 10.0], [-30.0, 8.0]]]}
        finish = action("IdFinish", ["f"])
        [op] = turning.translate(finish, job({"f": bore}), dict(OP1, actions=[finish]))
        self.assertEqual(expr(op.after_selection["innerRadius_offset"]), "8.000000 mm")

    def test_a_face_with_no_stock_to_leave_says_so(self):
        face = {"type": "Face", "approach": "PlusZ", "z": 0.0, "curves": [[[0.0, 0.0], [0.0, 15.0]]]}
        [op] = turning.translate(action("Face", ["f"]), job({"f": face}), OP1)
        self.assertIs(op.parameters["useStockToLeave"], False)
        self.assertNotIn("verticalStockToLeave", op.optional)

    def test_a_drill_runs_from_the_mouth_to_the_tip_tp_rs_states(self):
        bore = {"type": "IdProfile", "approach": "PlusZ", "curves": [[[0.0, 10.0], [-30.0, 10.0]]]}
        drilling = action("Drill", ["f"], tool="d", drill_tips={"f": -33.6})
        drilling["cutting"] = {"purpose": "Drilling", "constant_surface_speed": False, "spindle_rpm": 800.0,
                               "feed_per_rev": 0.2}
        [op] = turning.translate(drilling, job({"f": bore}), OP1)
        p = op.parameters
        self.assertEqual((expr(p["topHeight_offset"]), expr(p["bottomHeight_offset"])), ("0.000000 mm", "-33.600000 mm"))
        self.assertNotIn("drillTipThroughBottom", p)
        self.assertEqual(expr(p["retractHeight_offset"]), "5.000000 mm")
        self.assertEqual(op.selection["points"], [[0.0, 0.0, 0.0]])
        self.assertEqual(expr(p["tool_feedPlunge"]), "160.000000 mmpm")

    def test_a_part_off_plunges_at_the_station_tp_rs_states(self):
        face = {"type": "Face", "approach": "MinusZ", "z": -40.0, "axial_stock_to_leave": 0.5,
                "curves": [[[-40.0, 0.0], [-40.0, 15.0]]]}
        blade = {"t": {"kind": "TurningTool", "insert": {"kind": "Grooving", "width": 3.0}}}
        part_off = action("PartOff", ["f"], parting_station=-41.5)
        [op] = turning.translate(part_off, job({"f": face}, blade), OP2)
        # The blade's side toward the part at z −41.5, beyond the −z face; its center, Fusion's
        # reference, at −43; op2's Z runs toward −z.
        self.assertEqual(expr(op.parameters["backHeight_offset"]), "43.000000 mm")

    def test_several_faces_of_one_action_are_faced_each(self):
        faces = {
            "f": {"type": "Face", "approach": "PlusZ", "z": 0.0, "curves": [[[0.0, 0.0], [0.0, 15.0]]]},
            "g": {"type": "Face", "approach": "PlusZ", "z": -5.0, "curves": [[[-5.0, 15.0], [-5.0, 20.0]]]},
        }
        ops = turning.translate(action("Face", ["f", "g"]), job(faces), OP1)
        self.assertEqual([op.name for op in ops], ["Face a", "Face b"])
        self.assertEqual([expr(op.parameters["frontHeight_offset"]) for op in ops], ["0.000000 mm", "-5.000000 mm"])

    def test_a_thread_states_its_pitch_depth_and_hand(self):
        t = {"type": "OdThread", "approach": "PlusZ", "pitch": 1.5, "depth": 0.92,
             "thread": {"handedness": "Left", "pitch": 1.5}, "curves": [[[0.0, 8.0], [-12.0, 8.0]]]}
        [op] = turning.translate(action("Thread", ["f"]), job({"f": t}), OP1)
        p = op.parameters
        self.assertEqual((expr(p["threadPitch"]), expr(p["threadDepth"])), ("1.500000 mm", "0.920000 mm"))
        self.assertEqual(expr(p["threadingHand"]), "'left'")

    def test_a_thread_turns_at_the_one_speed_tp_rs_states(self):
        t = {"type": "OdThread", "approach": "PlusZ", "pitch": 1.5, "depth": 0.92,
             "thread": {"handedness": "Right", "pitch": 1.5}, "curves": [[[0.0, 8.0], [-12.0, 8.0]]]}
        a = action("Thread", ["f"], thread_spindle_rpm={"f": 2984.155}, tolerance=0.01)
        a["cutting"] = {"purpose": "Threading", "constant_surface_speed": False,
                        "surface_speed_m_per_min": 150.0, "depth_of_cut": 0.25}
        [op] = turning.translate(a, job({"f": t}), OP1)
        p = op.parameters
        self.assertIs(p["tool_useConstantSurfaceSpeed"], False)
        self.assertEqual(expr(p["tool_spindleSpeed"]), "2984.155000 rpm")
        self.assertEqual(expr(p["tolerance"]), "0.010000 mm")

    def test_a_thread_machines_the_faces_of_its_sheet(self):
        t = {"type": "OdThread", "approach": "PlusZ", "pitch": 1.5, "depth": 0.92,
             "thread": {"handedness": "Right", "pitch": 1.5}, "curves": [[[0.0, 8.0], [-12.0, 8.0]]]}
        [op] = turning.translate(action("Thread", ["f"], sheets={"step": "sheets/3.step"}), job({"f": t}), OP1)
        self.assertEqual(op.selection, {"param": "threadFaces", "kind": "sheet_faces", "step": "sheets/3.step"})
        with self.assertRaises(Unmapped):
            turning.translate(action("Thread", ["f", "g"], sheets={"step": "sheets/3.step"}),
                              job({"f": t, "g": t}), OP1)

    def test_a_thread_infeeds_as_tp_rs_does_equal_area_along_the_flank(self):
        # A 0.92 mm deep thread whose first pass is 0.23 deep: k passes reach first·√k, so 16
        # reach the depth.
        t = {"type": "OdThread", "approach": "PlusZ", "pitch": 1.5, "depth": 0.92,
             "thread": {"handedness": "Right", "pitch": 1.5}, "curves": [[[0.0, 8.0], [-12.0, 8.0]]]}
        a = action("Thread", ["f"])
        a["cutting"]["depth_of_cut"] = 0.23
        [op] = turning.translate(a, job({"f": t}), OP1)
        p = op.parameters
        self.assertEqual((expr(p["infeedMode"]), p["numberOfStepdowns"], expr(p["infeedAngle"])), ("'reduced'", 16, "30.0 deg"))

    def test_a_face_is_faced_in_layers(self):
        face = {"type": "Face", "approach": "PlusZ", "z": 0.0, "curves": [[[0.0, 0.0], [0.0, 15.0]]]}
        [op] = turning.translate(action("Face", ["f"]), job({"f": face}), OP1)
        self.assertTrue(op.parameters["doMultiplePasses"])
        self.assertEqual(expr(op.parameters["stepover"]), "2.000000 mm")

    def test_a_finish_and_a_rough_keep_fusions_leads(self):
        od = {"type": "OdProfile", "approach": "PlusZ", "curves": [[[0.0, 10.0], [-30.0, 10.0]]]}
        for name in ("OdFinish", "OdRough"):
            [op] = turning.translate(action(name, ["f"]), job({"f": od}), OP1)
            self.assertFalse({"doLeadOut", "entry_distance"} & op.optional.keys(), name)

    def test_every_piece_of_its_stock_is_cut(self):
        od = {"type": "OdProfile", "approach": "PlusZ", "curves": [[[0.0, 10.0], [-30.0, 10.0]]]}
        [op] = turning.translate(action("OdRough", ["f"]), job({"f": od}), OP1)
        self.assertIs(op.optional["machineMultipleRegions"], True)

    def test_the_tailstock_is_used_where_the_action_says_it_supports_the_part(self):
        od = {"type": "OdProfile", "approach": "PlusZ", "curves": [[[0.0, 10.0], [-30.0, 10.0]]]}
        [held] = turning.translate(action("OdRough", ["f"], is_supported=True), job({"f": od}), OP1)
        [free] = turning.translate(action("OdRough", ["f"], is_supported=False), job({"f": od}), OP1)
        self.assertEqual((held.optional["useTailstock"], free.optional["useTailstock"]), (True, False))

    def test_a_groove_is_plunged_at_even_steps_with_no_cleanup(self):
        g = {"type": "OdGroove", "approach": "PlusZ", "curves": [[[-5.0, 10.0], [-5.0, 8.0], [-9.0, 8.0], [-9.0, 10.0]]]}
        [op] = turning.translate(action("Groove", ["f"]), job({"f": g}), OP1)
        p = op.parameters
        self.assertEqual((p["useEvenDepthOfCut"], expr(p["maximumGrooveStepover"]), expr(p["cuspCleanupMethod"])),
                         (True, "1.000000 mm", "'noCleanup'"))

    def test_a_part_off_runs_its_blade_corner_past_the_axis(self):
        face = {"type": "Face", "approach": "MinusZ", "z": -40.0, "curves": [[[-40.0, 0.0], [-40.0, 15.0]]]}
        blade = {"t": {"kind": "TurningTool", "insert": {"kind": "Grooving", "width": 3.0, "corner_radius": 0.2}}}
        part_off = action("PartOff", ["f"], parting_station=-41.0)
        [op] = turning.translate(part_off, job({"f": face}, blade), OP2)
        self.assertEqual(expr(op.parameters["belowInnerRadiusDistance"]), "0.700000 mm")

    def test_a_face_groove_is_unmapped(self):
        g = {"type": "FaceGroove", "approach": "PlusZ", "curves": [[[0.0, 8.0], [-2.0, 8.0]]]}
        with self.assertRaises(Unmapped):
            turning.translate(action("Groove", ["f"]), job({"f": g}), OP1)


class Tools(unittest.TestCase):
    holder = {"hand": "Right", "style": "L", "shank": {"kind": "Square", "height": 25.0, "width": 25.0}}

    def test_a_general_insert_in_a_square_shank_is_a_general_tool(self):
        entry = {"name": "CNMG", "kind": "TurningTool", "holder": self.holder,
                 "mounting": {"angle_deg": 0.0, "compensation": "TipTangent"},
                 "insert": {"kind": "General", "shape": "C", "corner_radius": 0.8, "inscribed_circle": 12.7,
                            "thickness": 4.76, "clearance_deg": 0.0}}
        tool = turning.fusion_tool("0123456789abcdef", entry, 1)
        self.assertEqual(tool["type"], "turning general")
        g = tool["geometry"]
        self.assertEqual((g["SC"], g["INSD"], g["RE"], g["S"]), ("C", 12.7, 0.8, 4.76))
        self.assertEqual((tool["holder"]["THSC"], tool["holder"]["HAND"]), ("L", "R"))
        self.assertEqual(tool["setup"]["compensation"], "tip tangent")
        self.assertEqual(tool["post-process"], {"number": 1})

    def test_a_round_shank_is_a_boring_bar(self):
        entry = {"name": "CCMT", "kind": "TurningTool",
                 "holder": {"hand": "Right", "style": "L", "shank": {"kind": "Round", "diameter": 16.0}},
                 "mounting": {"angle_deg": 90.0, "compensation": "TipTangent"},
                 "insert": {"kind": "General", "shape": "C", "corner_radius": 0.4, "inscribed_circle": 9.525,
                            "thickness": 3.97, "clearance_deg": 7.0}}
        tool = turning.fusion_tool("0123456789abcdef", entry, 2)
        self.assertEqual((tool["type"], tool["holder"]["THSC"]), ("turning boring", "boring bar l"))
        self.assertTrue(tool["holder"]["tool_roundShank"])

    def test_grooving_and_threading_inserts(self):
        groove = {"name": "GROOVE", "kind": "TurningTool", "holder": self.holder,
                  "mounting": {"angle_deg": 0.0, "compensation": "Tip"},
                  "insert": {"kind": "Grooving", "width": 3.0, "corner_radius": 0.2}}
        tool = turning.fusion_tool("0123456789abcdef", groove, 3)
        self.assertEqual((tool["type"], tool["geometry"]["SC"], tool["geometry"]["tool_grooveWidth"]),
                         ("turning grooving", "groove square", 3.0))
        thread = {"name": "THREAD", "kind": "TurningTool", "holder": self.holder,
                  "mounting": {"angle_deg": 0.0, "compensation": "TipTangent"},
                  "insert": {"kind": "Threading", "profile_deg": 60.0, "pitch_min": 1.0, "pitch_max": 2.0,
                             "tip_radius": 0.1, "is_internal": False}}
        tool = turning.fusion_tool("0123456789abcdef", thread, 4)
        self.assertEqual((tool["type"], tool["geometry"]["TPN"], tool["geometry"]["TPX"]), ("turning threading", 1.0, 2.0))
