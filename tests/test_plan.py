"""Reading a format-2 export's passes by their plan, without Fusion.

    python3 -m unittest discover tests
"""

import math
import unittest

from tp_import import operations, plan


def reader(passes, setups=1, sheets=None, feature_type="Pocket"):
    job = {
        "tools": {"t": {"name": "drill d4", "kind": "DrillBit", "geometry": {"diameter": 4.0}}},
        "features": {"f": {"type": feature_type, "direction": [0, 0, 1]}},
        "setups": [
            {"process": "Milling", "direction": [0, 0, 1], "wcs": WCS}
        ]
        * setups,
        "actions": passes,
    }
    r = plan.Plan.__new__(plan.Plan)
    r.job = job
    r.entry = lambda name: (sheets or {}).get(name, "").encode()
    return r


def drill_pass(cycle, tactic_extra=None, setup=0):
    tactic = {
        "family": "DrillCycle",
        "cycle": cycle,
        "holes": [{"start": [1, 2, 10], "bottom": [1, 2, -3]}],
        "hop": 4.5,
    }
    tactic.update(tactic_extra or {})
    return {
        "setup": setup,
        "intent": "Rough",
        "features": ["f"],
        "tool": "t",
        "axial_stock_to_leave": 0.0,
        "is_through": False,
        "radial_stock_to_leave": 0.0,
        "heights": {"clearance": 20.0, "top": 10.0, "bottom": -3.0, "feed_distance": 0.5},
        "leads": {},
        "tolerance": 0.01,
        "feeds": {"spindle_rpm": 3000.0, "cutting_feed_rate": 250.0, "plunge_feed_rate": 250.0, "retract": {"kind": "Rapid"}},
        "tactic": tactic,
    }


def read_drill(cycle):
    [p] = reader([drill_pass(cycle)]).setups()[0]["passes"]
    return p


class DrillCycle(unittest.TestCase):
    def test_a_pecked_drill_reads_as_the_drill_translator_takes_it(self):
        [setup] = reader([drill_pass({"kind": "Drill", "peck": {"depth": 4.0, "retract": 0.5}})]).setups()
        [p] = setup["passes"]
        self.assertEqual(p["kind"], "drill")
        self.assertEqual(p["hole_lines"], [{"top": [1, 2, 10], "bottom": [1, 2, -3]}])
        self.assertEqual(p["peck_depth"], 4.0)
        self.assertEqual((p["z_range"], p["clearance"]), ([-3.0, 10.0], 20.0))
        self.assertEqual(p["feeds"]["ramp_feed_rate"], 250.0)

    def test_the_tool_feeds_from_each_lines_start_and_travels_its_hop_above_it(self):
        # The line starts at 10 with a 4.5 mm hop: Fusion's feed height at the start, its
        # retract height, which a posted cycle travels between holes at, 4.5 mm over it.
        [p] = reader([drill_pass({"kind": "Drill", "peck": {"depth": 4.0, "retract": 0.5}})]).setups()[0]["passes"]
        [fop] = operations.translate(p, WCS)
        self.assertEqual(
            (fop.optional["feedHeight_offset"], fop.optional["retractHeight_offset"], fop.optional["clearanceHeight_offset"]),
            ({"expression": "10.000000 mm"}, {"expression": "14.500000 mm"}, {"expression": "20.000000 mm"}),
        )
        # A peck retracts to the start, deep drilling's pecks a peck deep each; where it re-enters
        # is the control's, so no chip break distance is set.
        self.assertEqual(fop.parameters["cycleType"], {"expression": "'deep-drilling'"})
        self.assertEqual(fop.parameters["peckingDepth"], {"expression": "4.000000 mm"})
        self.assertEqual(fop.parameters["minimumPeckingDepth"], {"expression": "4.000000 mm"})
        self.assertNotIn("incrementalDepth", fop.parameters)
        self.assertNotIn("chipBreakDistance", fop.optional)
        [unpecked] = operations.translate(read_drill({"kind": "Drill"}), WCS)
        self.assertEqual(unpecked.parameters["cycleType"], {"expression": "'drilling'"})
        self.assertNotIn("peckingDepth", unpecked.parameters)

    def test_each_cycle_leaves_its_hole_its_own_way(self):
        # A spot and a drill leave at rapid, a countersink feeds back out of its seat as a
        # reaming cycle does, and a tap reverses out: whatever the pass's retract states.
        ways = {}
        for kind in ("Spot", "Drill", "Countersink", "Tap"):
            [fop] = operations.translate(read_drill({"kind": kind}), WCS)
            ways[kind] = (fop.parameters["cycleType"]["expression"], fop.optional["allowRapidRetract"])
        self.assertEqual(
            ways,
            {
                "Spot": ("'drilling'", True),
                "Drill": ("'drilling'", True),
                "Countersink": ("'reaming'", False),
                "Tap": ("'tapping'", False),
            },
        )

    def test_the_tip_stops_the_floor_stock_short_of_a_blind_holes_bottom(self):
        # tp-rs states each bottom leaving no stock; the axial stock stands on a blind hole's
        # floor, along the setup's direction, and a through hole has none.
        stops = []
        for through in (False, True):
            pass_ = drill_pass({"kind": "Drill"})
            pass_["axial_stock_to_leave"] = 0.5
            pass_["is_through"] = through
            [p] = reader([pass_]).setups()[0]["passes"]
            [fop] = operations.translate(p, WCS)
            stops.append((p["hole_lines"][0]["bottom"], fop.optional["bottomHeight_offset"]))
        self.assertEqual(stops[0], ([1, 2, -2.5], {"expression": "-2.500000 mm"}))
        self.assertEqual(stops[1], ([1, 2, -3.0], {"expression": "-3.000000 mm"}))
        # In a setup whose z axis is the part's -X, the stop stands 0.5 mm along -X.
        pass_ = drill_pass({"kind": "Drill"})
        pass_["axial_stock_to_leave"] = 0.5
        r = reader([pass_])
        r.job["setups"][0]["wcs"] = {"origin": [0, 0, 0], "x_axis": [0, 1, 0], "z_axis": [-1, 0, 0]}
        [p] = r.setups()[0]["passes"]
        self.assertEqual(p["hole_lines"][0]["bottom"], [0.5, 2, -3])

    def test_drill_selects_the_stops_of_unequal_depths_with_common_top(self):
        cycles = [{"kind": k} for k in ("Drill", "Spot", "Countersink", "Tap")]
        cycles.append({"kind": "Drill", "peck": {"depth": 2.0, "retract": 0.5}})
        for cycle in cycles:
            pass_ = drill_pass(cycle)
            pass_["axial_stock_to_leave"] = 0.5
            pass_["tactic"]["holes"].append({"start": [4, 2, 10], "bottom": [4, 2, -6]})
            [p] = reader([pass_]).setups()[0]["passes"]
            [op] = operations.translate(p, WCS)
            self.assertEqual(op.selection["points"], [[1, 2, -2.5], [4, 2, -5.5]])
            self.assertEqual(op.after_selection["bottomHeight_mode"], operations.choice("from hole bottom"))
            self.assertEqual(op.after_selection["bottomHeight_offset"], operations.mm(0))
            self.assertNotIn("bottomHeight_mode", op.optional)
            self.assertEqual(op.optional["feedHeight_offset"], operations.mm(10))

    def test_drills_with_different_starts_keep_separate_feed_heights(self):
        pass_ = drill_pass({"kind": "Drill"})
        pass_["tactic"]["holes"].append({"start": [4, 2, 8], "bottom": [4, 2, -6]})
        pass_["tactic"]["holes"].append({"start": [8, 2, 10], "bottom": [8, 2, -7]})
        [p] = reader([pass_]).setups()[0]["passes"]
        low, high = operations.translate(p, WCS)
        self.assertEqual(len(high.selection["points"]), 2)
        self.assertEqual(high.after_selection["bottomHeight_mode"], operations.choice("from hole bottom"))
        self.assertEqual(low.optional["feedHeight_offset"], operations.mm(8))
        self.assertEqual(high.optional["feedHeight_offset"], operations.mm(10))

    def test_a_tap_is_a_tapping_pass_and_an_unpecked_drill_states_no_peck(self):
        tap, drill = reader([drill_pass({"kind": "Tap"}), drill_pass({"kind": "Drill"})]).setups()[0]["passes"]
        self.assertEqual((tap["kind"], drill["kind"]), ("tap", "drill"))
        self.assertIsNone(drill["peck_depth"])

    def test_passes_land_in_their_setups_numbered_within_each(self):
        setups = reader(
            [drill_pass({"kind": "Drill"}), drill_pass({"kind": "Spot"}, setup=1), drill_pass({"kind": "Drill"}, setup=1)],
            setups=2,
        ).setups()
        self.assertEqual([[p["name"] for p in s["passes"]] for s in setups], [["1 Rough"], ["1 Rough", "2 Rough"]])

    def test_a_turned_part_s_lathe_setups_are_left_out_with_their_actions(self):
        r = reader([drill_pass({"kind": "Drill"}, setup=2)], setups=3)
        lathe = {"process": "Turning", "op": 1, "chuck": "MinusZ", "grip": {"z_min": -10, "z_max": 0, "diameter": 25.4}}
        r.job["setups"][:2] = [lathe, dict(lathe, op=2, chuck="PlusZ")]
        r.job["setups"][2]["process"] = "Milling"
        turned = {"setup": 0, "operation": "OdRough", "turned_features": [], "tool": "t", "is_supported": False}
        r.job["actions"][:0] = [turned, dict(turned, setup=1, operation="Face")]
        [setup] = r.setups()
        self.assertEqual(setup["name"], "1 +Z")
        self.assertEqual([p["name"] for p in setup["passes"]], ["1 Rough"])

    def test_a_failed_pass_keeps_its_reason(self):
        p = drill_pass({"kind": "Drill"})
        for key in ("heights", "feeds", "tactic"):
            del p[key]
        p["failed"] = "refused"
        [read] = reader([p]).setups()[0]["passes"]
        self.assertEqual(read["failed"], "refused")
        self.assertNotIn("is_planned", read)
        self.assertIsNone(read["kind"])

    def test_a_failed_pass_with_a_plan_reads_as_any_pass(self):
        p = drill_pass({"kind": "Drill"})
        [calculated] = reader([p]).setups()[0]["passes"]
        [read] = reader([dict(p, failed="refused")]).setups()[0]["passes"]
        self.assertEqual(read.pop("failed"), "refused")
        self.assertIs(read.pop("is_planned"), True)
        self.assertEqual(read, calculated)


class PlannedJob(unittest.TestCase):
    def test_a_job_states_whether_it_was_calculated(self):
        r = reader([drill_pass({"kind": "Drill"})])
        self.assertTrue(r.is_calculated, "an export from before the key was calculated")
        r.job["milling"] = {"is_calculated": True}
        self.assertTrue(r.is_calculated)
        r.job["milling"] = {"is_calculated": False}
        self.assertFalse(r.is_calculated)

    def test_a_planned_pass_reads_as_a_calculated_one(self):
        calculated = reader([drill_pass({"kind": "Drill"})])
        planned = reader([drill_pass({"kind": "Drill"})])
        planned.job["milling"] = {"is_calculated": False}
        [read] = planned.setups()[0]["passes"]
        self.assertEqual(read, calculated.setups()[0]["passes"][0])
        self.assertEqual(read["toolpath"], [])
        self.assertEqual(read["kind"], "drill")

    def test_a_failed_pass_with_a_plan_in_a_planned_job_says_it_was_planned(self):
        p = drill_pass({"kind": "Drill"})
        planned = reader([dict(p, failed="refused")])
        planned.job["milling"] = {"is_calculated": False}
        [read] = planned.setups()[0]["passes"]
        self.assertIs(read["is_planned"], True)
        self.assertNotIn("is_refused_plan", read)
        self.assertIn("did not calculate", plan.failure_note(read))

    def test_a_failure_says_what_failed_by_what_the_job_is(self):
        p = drill_pass({"kind": "Drill"})
        for key in ("heights", "feeds", "tactic"):
            del p[key]
        p["failed"] = "refused"
        planned = reader([p])
        planned.job["milling"] = {"is_calculated": False}
        [read] = planned.setups()[0]["passes"]
        self.assertEqual(plan.failure_note(read), f"tp-rs could not plan {read['name']}: refused")
        [read] = reader([p]).setups()[0]["passes"]
        note = f"tp-rs did not calculate {read['name']}, so no operation was made for it: refused"
        self.assertEqual(plan.failure_note(read), note)
        # A pass planned far enough to rebuild says the same: it is not rebuilt.
        self.assertEqual(plan.failure_note(dict(read, is_planned=True)), note)


# The identity WCS: part coordinates as they are.
WCS = {"origin": [0, 0, 0], "x_axis": [1, 0, 0], "z_axis": [0, 0, 1]}
SQUARE_CCW = {"vertexes": [[0, 0, 0], [10, 0, 0], [10, 10, 0], [0, 10, 0]], "is_closed": True, "z": 0.0}
# A rough's ramp as tp-rs states it: its angle, and its helix's diameters as fractions of the
# tool's.
RAMP = {"angle_deg": 2.0, "length_ratio": 0.95, "min_diameter_ratio": 0.1}
# A face's passes along the setup's x, run their own stepover past the outline at each end.
FACE_PASSES = {"pass_angle_deg": 0.0, "pass_extension": 6.0, "side_extension": 0.0}


def milling_pass(tactic, intent="FinishWall", band=(10.0, 0.0), sheets=None):
    """A milling pass running `tactic`, naming as its faces the sheet at `sheets` where given."""
    p = drill_pass({"kind": "Drill"})
    p["intent"] = intent
    p["tactic"] = tactic
    p["heights"] = {"clearance": 20.0, "top": band[0], "bottom": band[1], "feed_distance": 0.5}
    if sheets is not None:
        p["sheets"] = {"step": sheets}
    return p


def read(tactic, intent="FinishWall", band=(10.0, 0.0), leads=None, sheets=None, sheet_text=None, feature_type="Pocket"):
    """The pass read from `tactic`, over a feature of `feature_type`; with `sheet_text`, its sheet
    holds that STEP text."""
    if sheet_text is not None:
        sheets = sheets or "surfaces/1.step"
    pass_ = milling_pass(tactic, intent, band, sheets)
    if leads is not None:
        pass_["leads"] = leads
    [p] = reader([pass_], sheets={sheets: sheet_text or ""}, feature_type=feature_type).setups()[0]["passes"]
    return p


def plane_face(n, height, normal="0.,0.,1.", sense="T", wrapped=False, surface="PLANE", point=None):
    """A STEP face of entities numbered from `n`, on a plane at `height` in the file's unit, or
    through `point`."""
    wrap = "\n" if wrapped else ""
    return f"""#{n}=ADVANCED_FACE('',(#{n + 9}),{wrap}#{n + 1},.{sense}.);
#{n + 1}={surface}('',#{n + 2});
#{n + 2}=AXIS2_PLACEMENT_3D('',#{n + 3},#{n + 4},#{n + 5});
#{n + 3}=CARTESIAN_POINT('',({point or f"1.,2.,{height}"}));
#{n + 4}=DIRECTION('',({normal}));
#{n + 5}=DIRECTION('',(1.,0.,0.));
"""


def step_file(*faces, unit="SI_UNIT(.MILLI.,.METRE.)"):
    return f"ISO-10303-21;\nDATA;\n#7=(\nLENGTH_UNIT()\nNAMED_UNIT(*)\n{unit}\n);\n" + "".join(faces) + "ENDSEC;\n"


def arc(kind, radius, sweep_deg=90.0, extension=0.0):
    return {"kind": kind, "radius": radius, "sweep_deg": sweep_deg, "extension": extension}


def lead_settings(fop):
    """The parameters of `fop` that set a lead, on either end."""
    prefixes = ("entry_", "exit_", "doLead", "leadIn", "leadOut", "leadDistance", "leadRadius", "verticalLeadRadius")
    return [k for k in {**fop.parameters, **fop.optional} if k.startswith(prefixes)]


def plan_turn(chain):
    """+1 for a chain running counterclockwise seen from +Z, -1 for clockwise."""
    return 1 if plan.signed_area(chain, {"x_axis": [1, 0, 0], "z_axis": [0, 0, 1]}) > 0 else -1


class TipStop(unittest.TestCase):
    def test_the_axial_stock_stands_on_a_floor_and_a_through_feature_has_none(self):
        contour = {
            "family": "Contour", "walls": [SQUARE_CCW], "containment": None, "axis_offset": None, "stepdown": 4.0,
            "feed_out_above": None,
        }
        stops = []
        for kind, through in (("Pocket", False), ("ThroughPocket", True)):
            pass_ = milling_pass(contour)
            pass_["axial_stock_to_leave"] = 0.5
            pass_["is_through"] = through
            [p] = reader([pass_], feature_type=kind).setups()[0]["passes"]
            stops.append((p["tip_stop"], p["band"], p["z_range"]))
        self.assertEqual(stops[0], (0.5, (10.0, 0.5), [0.0, 10.0]))
        self.assertEqual(stops[1], (0.0, (10.0, 0.0), [0.0, 10.0]))

    def test_a_rough_s_last_level_stands_the_axial_stock_over_its_floor(self):
        # One level, the whole band: at the floor itself Fusion's adaptive would cut nothing over
        # it (the bike clamp's −Y window), so it stops where ModuleWorks' level does.
        rough = {
            "family": "AdaptiveRough", "containment": {"curves": [SQUARE_CCW]}, "stepdown": 10.0,
            "stepover": 1.0, "ramp": RAMP, "fine_step": None,
        }
        bottoms = []
        for kind, through in (("OpenPocket", False), ("ThroughPocket", True)):
            pass_ = milling_pass(rough, "AdaptiveRough")
            pass_["axial_stock_to_leave"] = 0.5
            pass_["is_through"] = through
            [p] = reader([pass_], feature_type=kind).setups()[0]["passes"]
            [fop] = operations.translate(p, WCS)
            bottoms.append((fop.optional["bottomHeight_offset"], fop.parameters["verticalStockToLeave"]))
        self.assertEqual(bottoms[0], (operations.mm(0.5), operations.mm(0.5)))
        self.assertEqual(bottoms[1], (operations.mm(0.0), operations.mm(0.5)))


class References(unittest.TestCase):
    def test_each_height_reads_from_its_reference_at_the_z_it_stands(self):
        # A floor finish 2 mm into a plate: the clearance 1.5 over the stock's top at 6.35, the
        # top 0.0254 over the floor, a feature's bottom at 2, and the bottom on it.
        contour = {
            "family": "Contour", "walls": [SQUARE_CCW], "containment": None, "axis_offset": None, "stepdown": 4.0,
            "feed_out_above": None,
        }
        pass_ = milling_pass(contour, band=(2.0254, 2.0))
        floor = {"from": "FeatureBottom", "offset": 0.0, "point": [1.0, 2.0, 2.0]}
        pass_["heights"] = {
            "clearance": 7.85, "top": 2.0254, "bottom": 2.0, "feed_distance": 0.5,
            "relative": {
                "clearance": {"from": "StockTop", "offset": 1.5},
                "top": dict(floor, offset=0.0254),
                "bottom": floor,
            },
        }
        [p] = reader([pass_]).setups()[0]["passes"]
        self.assertEqual(p["references"]["clearance"], {"from": "StockTop", "z": 7.85 - 1.5, "point": None})
        self.assertEqual(p["references"]["top"], {"from": "FeatureBottom", "z": 2.0254 - 0.0254, "point": [1.0, 2.0, 2.0]})
        self.assertEqual(p["references"]["bottom"], {"from": "FeatureBottom", "z": 2.0, "point": [1.0, 2.0, 2.0]})

    def test_an_export_stating_no_references_leaves_every_height_wcs_z(self):
        [p] = reader([drill_pass({"kind": "Drill"})]).setups()[0]["passes"]
        self.assertEqual(p["references"], {})


class Families(unittest.TestCase):
    def test_a_layered_face_steps_down_by_its_layer_spacing(self):
        p = read({"family": "Face", "outlines": [], "layers": 3, "stepover": 6.0, **FACE_PASSES}, band=(4.5, 0.0))
        self.assertEqual((p["kind"], p["stepdown"], p["stepover"]), ("facing", 1.5, 6.0))
        # Equal layers, a hair over the spacing so the rounded expression adds no fourth.
        [fop] = operations.translate(p, WCS)
        self.assertTrue(fop.parameters["useEvenStepdowns"])
        self.assertEqual(fop.parameters["maximumStepdown"], {"expression": "1.501000 mm"})
        # No outlines: Fusion faces its setup's stock.
        self.assertIsNone(fop.selection)
        self.assertNotIn("useStockContours", fop.parameters)

    def test_a_pocket_clear_keeps_its_containment(self):
        p = read(
            {
                "family": "TraditionalRough",
                "containment": {"curves": [SQUARE_CCW]},
                "stepdown": 2.0, "stepover": 3.0, "ramp": RAMP, "fine_step": None,
            },
            "TraditionalRough",
        )
        self.assertEqual(p["kind"], "pocket_clearing")
        self.assertTrue(p["containment"]["chains"][0]["closed"])

    def test_a_rough_ramps_on_tp_rs_s_helix_and_an_adaptive_turns_as_tightly(self):
        ramp = {"angle_deg": 3.0, "length_ratio": 0.95, "min_diameter_ratio": 0.1}
        rough = {
            "containment": {"curves": [SQUARE_CCW]}, "stepdown": 2.0, "stepover": 1.0,
            "ramp": ramp, "fine_step": None,
        }
        adaptive = read({"family": "AdaptiveRough", "min_trochoid_radius": 0.1, **rough}, "AdaptiveRough")
        [fop] = operations.translate(adaptive, WCS)
        # The reader's tool is 4 mm.
        self.assertEqual(adaptive["ramp_deg"], 3.0)
        self.assertEqual(fop.parameters["helicalRampDiameter"], {"expression": "3.800000 mm"})
        self.assertEqual(fop.parameters["minimumRampDiameter"], {"expression": "0.400000 mm"})
        self.assertEqual(fop.parameters["minimumCuttingRadius"], {"expression": "0.100000 mm"})
        pocket = read({"family": "TraditionalRough", **rough}, "TraditionalRough")
        [fop] = operations.translate(pocket, WCS)
        self.assertEqual(fop.parameters["minimumRampDiameter"], {"expression": "0.400000 mm"})
        self.assertNotIn("minimumCuttingRadius", fop.parameters)
        # A minimum wider than the helix is one ModuleWorks does not enforce; Fusion gets the helix.
        wide = read({"family": "TraditionalRough", **rough, "ramp": dict(ramp, min_diameter_ratio=1.0)}, "TraditionalRough")
        self.assertEqual(wide["ramp_diameters"], (3.8, 3.8))

    def test_a_rough_aims_at_tp_rs_s_engagement_and_slices_cleans_and_skips_as_it_does(self):
        rough = {
            "family": "AdaptiveRough", "containment": None, "stepdown": 2.0, "stepover": 1.0,
            "target_stepover": 0.8, "min_trochoid_radius": 0.1, "conventional_feed_rate": 900.0,
            "ramp": RAMP, "fine_step": 0.25, "min_fine_step": 0.1, "ignore_thinner_than": 0.2,
            "machines_flats": True,
        }
        [fop] = operations.translate(read(rough, "AdaptiveRough"), WCS)
        # The engagement it aims at, not the most it lets a pass take.
        self.assertEqual(fop.parameters["optimalLoad"], {"expression": "0.800000 mm"})
        self.assertEqual(fop.optional["fineStepdown"], {"expression": "0.250000 mm"})
        self.assertEqual(fop.optional["minimumStepdown"], {"expression": "0.100000 mm"})
        self.assertEqual(fop.optional["ignoreStockLessThan"], {"expression": "0.200000 mm"})
        self.assertTrue(fop.optional["flatAreaMachining"])
        # In a band 0.45 mm deep, Fusion takes a threshold under half of it: a third, 0.15 mm.
        [shallow] = operations.translate(read(dict(rough, machines_flats=False), "AdaptiveRough", band=(0.45, 0.0)), WCS)
        self.assertEqual(shallow.optional["ignoreStockLessThan"], {"expression": "0.150000 mm"})
        self.assertFalse(shallow.optional["flatAreaMachining"])
        # Up to the stepover, the most it lets a pass take, past the engagement it aims at; fed
        # straight out; ramping from the feed distance above each level.
        self.assertEqual(fop.parameters["loadDeviation"], {"expression": "0.200000 mm"})
        self.assertEqual(
            (fop.parameters["leadRadius"], fop.parameters["verticalLeadRadius"]),
            ({"expression": "0.000000 mm"}, {"expression": "0.000000 mm"}),
        )
        self.assertEqual(fop.parameters["rampClearanceHeight"], {"expression": "0.500000 mm"})
        # Where it states no fine step, it slices at its levels alone: Fusion's fine step is the
        # stepdown. Where it states no threshold, Fusion keeps its own.
        [plain] = operations.translate(
            read(dict(rough, fine_step=None, min_fine_step=None, ignore_thinner_than=None), "AdaptiveRough"), WCS
        )
        self.assertEqual(plain.optional["fineStepdown"], {"expression": "2.000000 mm"})
        self.assertNotIn("minimumStepdown", plain.optional)
        self.assertNotIn("ignoreStockLessThan", plain.optional)
        # A traditional rough states its stepover as the most a pass takes, offsets round
        # pockets too, cuts every offset, rounds corners off by a quarter stepover, and leaves
        # its leads to Fusion.
        traditional = {k: v for k, v in rough.items() if k not in ("target_stepover", "min_trochoid_radius", "conventional_feed_rate")}
        [pocket] = operations.translate(
            read(dict(traditional, family="TraditionalRough", lead_out_radius=0.3), "TraditionalRough"), WCS
        )
        self.assertEqual(pocket.parameters["maximumStepover"], {"expression": "1.000000 mm"})
        self.assertNotIn("optimalLoad", pocket.parameters)
        self.assertEqual(
            {k: pocket.parameters[k] for k in ("spiralCircularPockets", "restMaterialShadow", "smoothingDeviation")},
            {"spiralCircularPockets": False, "restMaterialShadow": False, "smoothingDeviation": {"expression": "0.250000 mm"}},
        )
        self.assertEqual(lead_settings(pocket), [])
        self.assertNotIn("loadDeviation", pocket.parameters)

    def test_a_rough_keeps_the_radial_stock_inside_its_features_outline(self):
        # The containment is the features' own outline: Fusion's boundary is offset inward by
        # the radial stock, as tp-rs keeps the tool's edge off the outline.
        rough = {
            "family": "TraditionalRough", "containment": {"curves": [SQUARE_CCW]}, "stepdown": 2.0,
            "stepover": 1.0, "ramp": RAMP,
        }
        pass_ = milling_pass(rough, "TraditionalRough")
        pass_["radial_stock_to_leave"] = 0.3
        [p] = reader([pass_]).setups()[0]["passes"]
        [fop] = operations.translate(p, WCS)
        self.assertEqual(fop.after_selection["boundaryContainment"], {"expression": "'inside'"})
        self.assertEqual(fop.after_selection["boundaryOffset"], {"expression": "-0.300000 mm"})
        self.assertEqual(fop.parameters["stockToLeave"], {"expression": "0.300000 mm"})
        [bare] = operations.translate(read(rough, "TraditionalRough"), WCS)
        self.assertNotIn("boundaryOffset", bare.after_selection)

    def test_a_contour_takes_its_walls_as_wound_with_the_tool_on_their_right(self):
        p = read(
            {
                "family": "Contour", "walls": [SQUARE_CCW], "containment": None, "axis_offset": None, "stepdown": 4.0,
                "feed_out_above": None,
            }
        )
        self.assertEqual(p["kind"], "wall")
        self.assertEqual(plan_turn(p["drive_chains"][0]), 1)
        self.assertEqual(p["levels"], [6.0, 2.0, 0.0])

    def test_a_corner_round_stands_its_axis_where_tp_rs_states(self):
        contour = {
            "family": "Contour", "walls": [SQUARE_CCW], "containment": None, "stepdown": 4.0,
            "feed_out_above": 4.1, "axis_offset": 1.8,
        }
        r = reader([milling_pass(contour, intent="Finish")])
        r.job["tools"]["t"].update(kind="CornerRoundingMill", geometry={"diameter": 4.2, "bottom_diameter": 3.0})
        [p] = r.setups()[0]["passes"]
        self.assertEqual(p["axis_offset"], 1.8)
        [fop] = operations.translate(p, r.job["setups"][0]["wcs"])
        # 1.8 mm off the edge, 0.3 mm inside the 2.1 mm radius Fusion compensates by.
        self.assertEqual(fop.parameters["stockToLeave"], {"expression": "-0.300000 mm"})

    def test_a_surface_finish_names_the_sheet_of_its_faces(self):
        sheet = "surfaces/3.step"
        silhouette = {"kind": "Scallop", "bound": {"kind": "Silhouette", "margin": 0.6}}
        p = read({"family": "SurfaceFinish", "surfaces": "Blends", "pattern": silhouette, "stepover": 0.4}, "FinishFillet", sheets=sheet)
        self.assertEqual((p["kind"], p["surfaces_step"], p["stepover"]), ("surface", sheet, 0.4))
        bare = read({"family": "SurfaceFinish", "surfaces": "Features", "pattern": silhouette, "stepover": 0.4}, "Finish")
        self.assertIn("no faces", bare["unmapped_reason"])

    def test_a_scallop_is_held_by_its_containment_or_its_grown_silhouette(self):
        sheet = "surfaces/3.step"

        def scallop(bound):
            p = read({"family": "SurfaceFinish", "surfaces": "Features", "pattern": {"kind": "Scallop", "bound": bound}, "stepover": 0.4}, "Finish", sheets=sheet)
            [fop] = operations.translate(p, WCS)
            return fop

        # Where the tool may stand: Fusion's 'inside', bounding the tool by the curves.
        contained = scallop({"kind": "Containment", "curves": [SQUARE_CCW]})
        self.assertEqual(contained.selection["kind"], "curves")
        self.assertEqual(
            (contained.after_selection["boundaryContainment"], contained.after_selection["boundaryConfineTool"]),
            ({"expression": "'inside'"}, False),
        )
        # The sheet's faces at the tool's contact, grown 0.6 mm past their edge.
        grown = scallop({"kind": "Silhouette", "margin": 0.6})
        self.assertEqual(grown.selection, {"param": "machiningBoundarySel", "kind": "sheet", "step": sheet})
        self.assertEqual(grown.after_selection["boundaryContainment"], {"expression": "'center'"})
        self.assertEqual(grown.after_selection["boundaryOffset"], {"expression": "0.600000 mm"})

    def test_a_geodesic_finish_drives_fusions_geodesic_on_its_sheet(self):
        sheet = "surfaces/3.step"
        for morph, mode in [(False, "'scallop'"), (True, "'blend'")]:
            p = dict(read({"family": "SurfaceFinish", "surfaces": "Features", "pattern": {"kind": "Geodesic", "morphs": morph}, "stepover": 0.4}, "Finish", sheets=sheet), tool_kind="BallEndmill")
            self.assertEqual(p["geodesic"], {"morphs": morph})
            [fop] = operations.translate(p, WCS)
            self.assertEqual(fop.strategy, "geodesic")
            self.assertEqual(fop.parameters["geodesicMode"], {"expression": mode})
            self.assertEqual(fop.parameters["stepover"], {"expression": "0.400000 mm"})
            self.assertEqual(fop.selection, {"param": "driveSurfaces", "kind": "sheet_faces", "step": sheet})
        radius_mill = dict(read({"family": "SurfaceFinish", "surfaces": "Features", "pattern": {"kind": "Geodesic", "morphs": True}, "stepover": 0.4}, "Finish", sheets=sheet), tool_kind="RadiusEndmill")
        with self.assertRaisesRegex(operations.Unmapped, "ball end mill"):
            operations.translate(radius_mill, WCS)
        scallop = read({"family": "SurfaceFinish", "surfaces": "Features", "pattern": {"kind": "Scallop", "bound": {"kind": "Silhouette", "margin": 0.6}}, "stepover": 0.4}, "Finish", sheets=sheet)
        self.assertIsNone(scallop["geodesic"])
        [fop] = operations.translate(scallop, WCS)
        self.assertEqual(fop.strategy, "scallop")
        # No overlap: Fusion will not combine one with the shaft and holder check.
        self.assertEqual(fop.optional["boundaryOverlap"], operations.mm(0))

    def test_a_geodesic_leaves_its_leads_to_fusion_and_travels_at_tp_rs_s_heights(self):
        # Its own names: the clearance plane as its clearance and the feed distance as its rapid
        # and feed distances.
        tactic = {"family": "SurfaceFinish", "surfaces": "Features", "pattern": {"kind": "Geodesic", "morphs": False}, "stepover": 0.4}
        leads = {"in": arc("VerticalArc", 1.0), "out": arc("VerticalArc", 1.0, extension=0.5)}
        p = dict(read(tactic, "Finish", leads=leads, sheets="surfaces/3.step"), tool_kind="BallEndmill")
        [fop] = operations.translate(p, WCS)
        o = fop.optional
        self.assertEqual(lead_settings(fop), [])
        self.assertEqual((o["clearanceAreaHeight_mode"], o["clearanceAreaHeight_offset"]), ({"expression": "'from wcs'"}, operations.mm(20.0)))
        self.assertEqual([o[k] for k in ("rapidDistance", "entryFeedDistance", "exitFeedDistance")], [operations.mm(0.5)] * 3)

    def test_a_surface_finish_climbs_one_way_where_tp_rs_does(self):
        sheet = "surfaces/3.step"
        bound = {"kind": "Silhouette", "margin": 0.6}
        for pattern, way in [({"kind": "Scallop", "bound": bound}, "'one way'"), ({"kind": "Geodesic", "morphs": False}, "'other way'")]:
            tactic = {"family": "SurfaceFinish", "surfaces": "Features", "pattern": pattern, "stepover": 0.4}
            pass_ = milling_pass(tactic, "Finish", sheets=sheet)
            pass_["cut_direction"] = "Climb"
            [p] = reader([pass_]).setups()[0]["passes"]
            [fop] = operations.translate(dict(p, tool_kind="BallEndmill"), WCS)
            # Each strategy's own word for the way tp-rs's climbing pass runs.
            self.assertEqual(fop.optional["direction"], {"expression": way}, fop.strategy)
            # Stating no direction leaves Fusion's own.
            [plain] = operations.translate(dict(read(tactic, "Finish", sheets=sheet), tool_kind="BallEndmill"), WCS)
            self.assertNotIn("direction", plain.optional)

    def test_a_contained_scallop_offsets_its_curves_no_further(self):
        tactic = {"family": "SurfaceFinish", "surfaces": "Features", "pattern": {"kind": "Scallop", "bound": {"kind": "Containment", "curves": [SQUARE_CCW]}}, "stepover": 0.4}
        [fop] = operations.translate(read(tactic, "Finish", sheets="surfaces/3.step"), WCS)
        self.assertEqual(fop.after_selection["boundaryOffset"], operations.mm(0))

    def test_a_spiral_runs_from_its_cones_axis_out_to_the_rim(self):
        # A 45° seat from r 4 at z 0 to r 6 at z 2: a 0.4 step down the slant is 0.4·cos 45°
        # across, and the spiral runs out to the rim's radius, the ball rolling over it.
        cone = {"center": [10.0, 0.0], "top_radius": 6.0, "top": 2.0, "bottom_radius": 4.0, "bottom": 0.0}
        p = read({"family": "SurfaceFinish", "surfaces": "Features", "pattern": {"kind": "Spiral", "cones": [cone]}, "stepover": 0.4}, "CountersinkSpiral")
        self.assertEqual(p["kind"], "spiral")
        self.assertEqual(p["spiral"]["rim_radius"], 6.0)
        self.assertAlmostEqual(p["stepover"], 0.4 * math.sqrt(0.5))
        self.assertEqual(p["spiral"]["centers"], [[10.0, 0.0, 2.0]])
        [fop] = operations.translate(p, WCS)
        self.assertEqual(fop.strategy, "spiral")
        self.assertEqual(fop.parameters["outerRadius"], {"expression": "6.000000 mm"})
        # It ends where the 4 mm ball's center stands touching the seat at the pilot circle,
        # its radius off the 45° slant: 4 − 2·sin 45°. It leaves the pass's stock.
        self.assertAlmostEqual(p["spiral"]["inner_radius"], 4 - 2 * math.sqrt(0.5))
        self.assertEqual(fop.parameters["innerRadius"], operations.mm(4 - 2 * math.sqrt(0.5)))
        self.assertTrue(fop.parameters["useStockToLeave"])
        self.assertEqual(fop.selection["kind"], "points")
        bare = read({"family": "SurfaceFinish", "surfaces": "Features", "pattern": {"kind": "Spiral", "cones": []}, "stepover": 0.4}, "CountersinkSpiral")
        self.assertIn("no cones", bare["unmapped_reason"])

    def test_an_undercut_runs_its_walls_at_its_levels(self):
        # Two open runs along a groove's walls, the metal on their left, cut at two levels.
        left = {"vertexes": [[0, 0, 0], [0, 10, 0]], "is_closed": False, "z": 1.0}
        right = {"vertexes": [[5, 10, 0], [5, 0, 0]], "is_closed": False, "z": 1.0}
        p = read({"family": "Undercut", "surfaces": "Features", "walls": [left, right], "levels": [1.0, 1.5], "tip_top": 1.5}, "Finish")
        self.assertEqual(p["kind"], "undercut")
        self.assertEqual(p["levels"], [1.5, 1.0])
        [fop] = operations.translate(p, WCS)
        self.assertEqual(fop.strategy, "contour2d")
        # The disc runs on the groove's side: right of the walls as tp-rs runs them.
        self.assertTrue(all(c["reversed"] for c in fop.selection["chains"]))
        # It plunges past the walls' open ends, the disc (the reader's 4 mm tool) 1 mm clear.
        self.assertEqual(fop.parameters["tangentialFragmentExtensionDistance"], {"expression": "3.000000 mm"})
        bare = read({"family": "Undercut", "surfaces": "Features", "walls": [], "levels": [1.0], "tip_top": 1.0}, "Finish")
        self.assertIn("no walls", bare["unmapped_reason"])

    def test_a_dovetail_stands_further_off_its_leaning_walls_at_each_higher_level(self):
        # A 30° dovetail cutter at levels 1, 2 and 3 over a floor at 1: one contour a level,
        # each tan 30° further off the walls per mm over the floor, cut at its level alone.
        wall = {"vertexes": [[0, 0, 0], [0, 10, 0]], "is_closed": False, "z": 1.0}
        p = read({"family": "Undercut", "surfaces": "Features", "walls": [wall], "levels": [1.0, 2.0, 3.0], "tip_top": 3.0}, "Finish")
        p["tool_taper_deg"] = 30.0
        p["radial_stock_to_leave"] = 0.1
        fops = operations.translate(p, WCS)
        lean = math.tan(math.radians(30))
        self.assertEqual(
            [(f.optional["bottomHeight_offset"], f.parameters["stockToLeave"]) for f in fops],
            [(operations.mm(z), operations.mm(0.1 + (z - 1.0) * lean)) for z in (1.0, 2.0, 3.0)],
        )
        self.assertEqual([f.optional["topHeight_offset"] for f in fops], [operations.mm(z) for z in (2.0, 3.0, 4.0)])
        self.assertTrue(all("doMultipleDepths" not in f.parameters for f in fops))
        # A keyseat cutter has no taper: one contour through every level.
        p["tool_taper_deg"] = 0.0
        [one] = operations.translate(p, WCS)
        self.assertEqual(
            (one.parameters["doMultipleDepths"], one.parameters["useEvenStepdowns"], one.parameters["maximumStepdown"]),
            (True, True, {"expression": "1.001000 mm"}),
        )
        self.assertNotIn("numberOfFinishingStepdowns", one.parameters)

    def test_a_helical_bore_ramps_at_the_angle_its_pitch_makes_on_the_tool_center(self):
        # A clockwise circle of radius 5 cut by the 4 mm tool: its center runs at radius 3.
        cw = {"vertexes": [[5, 0, -1], [-5, 0, -1]], "is_closed": True, "z": 0.0}
        helix = read({"family": "Bore", "walls": [cw], "stepdown": 1.0, "is_helical": True})
        levels = read({"family": "Bore", "walls": [cw], "stepdown": 5.0, "is_helical": False})
        self.assertEqual((helix["kind"], helix["helix_pitch"]), ("helix", 1.0))
        self.assertAlmostEqual(helix["ramp_deg"], math.degrees(math.atan(1.0 / (6 * math.pi))), places=12)
        self.assertEqual(plan_turn(helix["drive_chains"][0]), 1)
        self.assertEqual((levels["kind"], levels["levels"]), ("hole_wall", [5.0, 0.0]))
        # A level hole wall is a 2D contour round the wall circle at each level, the tool
        # inside, stepping down from the top at the stepdown as tp-rs's levels do.
        [wall] = operations.translate(levels, WCS)
        self.assertEqual(wall.strategy, "contour2d")
        self.assertEqual(wall.selection["param"], "contours")
        [circle] = wall.selection["chains"]
        self.assertFalse(circle["reversed"])
        self.assertEqual(plan_turn(circle), 1)
        self.assertEqual(
            (wall.parameters["doMultipleDepths"], wall.parameters["useEvenStepdowns"], wall.parameters["maximumStepdown"]),
            (True, True, {"expression": "5.001000 mm"}),
        )
        self.assertNotIn("numberOfFinishingStepdowns", wall.parameters)
        # A wall cut to its floor in one step, then again the axial stock lower: a stepdown and
        # a finishing stepdown after it, which Fusion's uneven stepdowns would even out.
        deep = read({"family": "Bore", "walls": [cw], "stepdown": 6.35, "is_helical": False})
        deep["band"], deep["z_range"], deep["tip_stop"] = (0.0, -6.477), [-6.604, 0.0], -6.477
        deep["levels"] = plan.stepped_levels(*deep["band"], 6.35)
        self.assertEqual(len(deep["levels"]), 2)
        [deep_wall] = operations.translate(deep, WCS)
        self.assertEqual(deep_wall.parameters["maximumStepdown"], {"expression": "6.351000 mm"})
        self.assertEqual(deep_wall.parameters["numberOfFinishingStepdowns"], 1)
        self.assertEqual(deep_wall.parameters["finishingStepdown"], {"expression": "0.127000 mm"})
        self.assertEqual(deep_wall.optional["bottomHeight_offset"], {"expression": "-6.477000 mm"})
        # The wall circle is the hole's own: leaving radial stock stands the tool's center 0.5 mm
        # further in, at radius 2.5, which steepens the helix, and the contour leaves the stock.
        pass_ = milling_pass({"family": "Bore", "walls": [cw], "stepdown": 1.0, "is_helical": True})
        pass_["radial_stock_to_leave"] = 0.5
        [rough] = reader([pass_]).setups()[0]["passes"]
        self.assertAlmostEqual(rough["ramp_deg"], math.degrees(math.atan(1.0 / (5 * math.pi))), places=12)
        [contour] = operations.translate(rough, WCS)
        self.assertEqual(
            (contour.parameters["useStockToLeave"], contour.parameters["stockToLeave"]),
            (True, {"expression": "0.500000 mm"}),
        )
        # The helix ramps the whole band in one go: one level, no multiple depths.
        self.assertEqual(rough["levels"], [rough["tip_stop"]])
        self.assertNotIn("doMultipleDepths", contour.parameters)
        # The level contour runs the wall circle itself, and leaves the stock on it.
        pass_ = milling_pass({"family": "Bore", "walls": [cw], "stepdown": 5.0, "is_helical": False})
        pass_["radial_stock_to_leave"] = 0.5
        [stocked] = reader([pass_]).setups()[0]["passes"]
        [stocked_wall] = operations.translate(stocked, WCS)
        for q in stocked_wall.selection["chains"][0]["pieces"]:
            for point in q["arc"]:
                self.assertAlmostEqual(math.hypot(*point[:2]), 5.0)
        self.assertEqual(stocked_wall.parameters["stockToLeave"], {"expression": "0.500000 mm"})
        # A wall of straight lines has no circle for the helix to ramp round.
        square = read({"family": "Bore", "walls": [SQUARE_CCW], "stepdown": 1.0, "is_helical": True})
        self.assertIn("not a circle", square["unmapped_reason"])

    def test_a_slot_takes_its_outline_and_a_chamfer_its_edges(self):
        line = {"vertexes": [[0, 0, 0], [20, 0, 0]], "is_closed": False, "z": 5.0}
        slot = read({"family": "Slot", "outlines": [SQUARE_CCW], "stepdown": 2.0}, "RoughSlot", band=(10.0, 5.0))
        chamfer = read({"family": "Chamfer", "edges": [line], "width": 1.0, "axial_shift": 0.2}, "Chamfer")
        self.assertEqual((slot["kind"], len(slot["slot_outlines"]), slot["levels"]), ("slot", 1, [8.0, 6.0, 5.0]))
        self.assertTrue(slot["slot_outlines"][0]["closed"])
        self.assertEqual((chamfer["kind"], chamfer["chamfer_axial_shift"]), ("chamfer", 0.2))
        # It travels at tp-rs's heights, its top among them, as Fusion's own top is the stock's
        # and refuses a feed height under it; its depth is Fusion's, placed from the edge.
        [fop] = operations.translate(chamfer, WCS)
        self.assertEqual(
            (fop.optional["clearanceHeight_offset"], fop.optional["retractHeight_offset"], fop.optional["feedHeight_offset"]),
            (operations.mm(20.0), operations.mm(20.0), operations.mm(10.5)),
        )
        self.assertEqual(
            (fop.optional["topHeight_mode"], fop.optional["topHeight_offset"]),
            (operations.choice("from wcs"), operations.mm(10.0)),
        )
        self.assertNotIn("bottomHeight_offset", fop.optional)
        self.assertEqual(fop.after_selection["bottomHeight_mode"], operations.choice("from contour"))
        self.assertEqual(fop.after_selection["bottomHeight_offset"], operations.mm(0))

    def test_every_family_leaves_its_leads_to_fusion(self):
        # tp-rs states an arc with a run; none of it reaches Fusion, whose defaults stand. Leads
        # are shortened after generation, only on the operations Fusion could not fit them to.
        line = {"vertexes": [[0, 0, 0], [20, 0, 0]], "is_closed": False, "z": 5.0}
        circle = {"vertexes": [[5, 0, 1], [-5, 0, 1]], "is_closed": True, "z": 0.0}
        sweep = {"kind": "Sweep", "containment": {"curves": [SQUARE_CCW]}}
        passes = [
            ({"family": "Contour", "walls": [SQUARE_CCW], "containment": None, "axis_offset": None, "stepdown": 4.0, "feed_out_above": None}, "FinishWall"),
            ({"family": "Bore", "walls": [circle], "stepdown": 1.0, "is_helical": True}, "Rough"),
            ({"family": "Floor", "surfaces": "Features", "stepover": 2.0, "pattern": sweep}, "FinishFloor"),
            ({"family": "Chamfer", "edges": [line], "width": 1.0, "axial_shift": 0.2}, "Chamfer"),
        ]
        stated = arc("HorizontalArc", 4.5, extension=2.54)
        for tactic, intent in passes:
            with self.subTest(tactic["family"]):
                [fop] = operations.translate(read(tactic, intent, leads={"in": stated, "out": stated}), WCS)
                self.assertEqual(lead_settings(fop), [])

    def test_arc_fit_maps_to_fusions_smoothing_tolerance(self):
        # A stated fit is Fusion's filter at that length; points left as cut switch it off.
        on = operations.fusion_smoothing({"tolerance": 0.0254, "arc_fit_tolerance": 0.00254})
        self.assertEqual(on, {"smoothingFilter": True, "legacySmoothingFilterTolerance": {"expression": "0.002540 mm"}})
        self.assertEqual(operations.fusion_smoothing({"tolerance": 0.0254, "arc_fit_tolerance": None}), {"smoothingFilter": False})

    def test_links_map_to_fusions_stay_down(self):
        # A distance stays down within it, none stays down anywhere, zero never stays down; an
        # export that states none leaves Fusion its own.
        within = operations.fusion_links({"stay_down_within": 25.4, "lifts_between_levels": True})
        self.assertEqual(within, {"keepToolDown": True, "stayDownDistance": {"expression": "25.400000 mm"}})
        anywhere = operations.fusion_links({"stay_down_within": None, "lifts_between_levels": False})
        self.assertEqual(anywhere["stayDownDistance"], {"expression": "10000.000000 mm"})
        self.assertFalse(operations.fusion_links({"stay_down_within": 0.0, "lifts_between_levels": True})["keepToolDown"])
        self.assertEqual(operations.fusion_links(None), {})

    def test_a_contour_feeding_out_over_its_first_level_feeds_in_from_there(self):
        # Levels 6, 2 and 0 under a top of 10, the feed distance 0.5: fed out 5 mm over the
        # first level stands at 11, above the 10.5 the feed distance gives.
        contour = {
            "family": "Contour", "walls": [SQUARE_CCW], "containment": None, "axis_offset": None, "stepdown": 4.0,
            "feed_out_above": 5.0,
        }
        [fop] = operations.translate(read(contour), WCS)
        self.assertEqual(fop.optional["feedHeight_offset"], {"expression": "11.000000 mm"})
        [low] = operations.translate(read(dict(contour, feed_out_above=4.1)), WCS)
        self.assertEqual(low.optional["feedHeight_offset"], {"expression": "10.500000 mm"})

    def test_a_face_sweeps_the_outlines_tp_rs_states(self):
        p = read({"family": "Face", "outlines": [SQUARE_CCW], "layers": 1, "stepover": 6.0, **FACE_PASSES}, "FacingRough", band=(4.5, 0.0))
        [fop] = operations.translate(p, WCS)
        self.assertTrue(fop.parameters["useStockContours"])
        self.assertEqual((fop.selection["param"], fop.selection["kind"]), ("stockContours", "curves"))
        [outline] = fop.selection["chains"]
        self.assertTrue(outline["closed"])
        self.assertEqual(outline["pieces"][0]["polyline"][:4], [[0, 0, 0.0], [10, 0, 0.0], [10, 10, 0.0], [0, 10, 0.0]])

    def test_a_face_runs_its_passes_at_the_angle_and_overrun_tp_rs_states(self):
        face = {
            "family": "Face", "outlines": [SQUARE_CCW], "layers": 1, "stepover": 6.0,
            "pass_angle_deg": 90.0, "pass_extension": 6.858, "side_extension": 0.0,
        }
        [fop] = operations.translate(read(face, "FinishFacing", band=(0.5, 0.0)), WCS)
        self.assertEqual(
            {k: fop.parameters[k] for k in ("passAngle", "passExtension", "stockOffset")},
            {
                "passAngle": {"expression": "90.0 deg"},
                "passExtension": {"expression": "6.858000 mm"},
                "stockOffset": {"expression": "0.000000 mm"},
            },
        )

    def test_a_floor_is_bounded_by_its_outline_through_its_window(self):
        p = read(
            {
                "family": "Floor", "stepover": 3.0,
                "pattern": {"kind": "Sweep", "containment": {"curves": [SQUARE_CCW]}},
            },
            "FinishFloor",
            band=(1.03, 1.0),
        )
        self.assertEqual((p["kind"], p["z_range"], p["stepover"]), ("floor", [1.0, 1.03], 3.0))
        self.assertTrue(p["containment"]["chains"][0]["closed"])

    def test_a_floor_without_an_outline_is_bounded_by_its_sheet(self):
        ring = {"center": [0.0, 0.0], "inner_radius": 1.0, "outer_radius": 2.5, "z": 0.0}
        floor = {"family": "Floor", "stepover": 3.0, "pattern": {"kind": "Sweep"}}
        p = read(floor, "FinishFloor", sheets="surfaces/7.step")
        self.assertEqual(p["kind"], "floor")
        [fop] = operations.translate(p, WCS)
        self.assertEqual(fop.strategy, "flat")
        self.assertEqual(fop.selection, {"param": "machiningBoundarySel", "kind": "sheet", "step": "surfaces/7.step"})
        # Every flat, however small.
        self.assertEqual((fop.parameters["minimumSilhouetteArea"], fop.parameters["removeSmallSegments"]), ({"expression": "0"}, False))
        # With no faces either, nothing bounds it.
        bare = read(floor, "FinishFloor")
        self.assertIsNone(bare["kind"])
        self.assertIn("neither an outline nor faces", bare["unmapped_reason"])

    FLOOR = {"family": "Floor", "stepover": 3.0, "pattern": {"kind": "Sweep", "containment": {"curves": [SQUARE_CCW]}}}

    def test_a_floor_over_faces_keeps_the_tool_inside_its_outline(self):
        # The outline leaves out every other floor in the pass's window. Over faces nothing else
        # keeps the tool off one level with theirs; a pocket's walls do, so its tool may range
        # past the outline, which clears the floor to an open edge. A face's own contours, not
        # grown, let it range past them too.
        unbounded = {"family": "Floor", "stepover": 3.0, "pattern": {"kind": "Sweep"}}
        for feature_type, floor, containment in (
            ("Face", self.FLOOR, "inside"),
            ("Pocket", self.FLOOR, "outside"),
            ("Face", unbounded, "outside"),
        ):
            with self.subTest(feature_type=feature_type, has_outline=floor is self.FLOOR):
                p = read(floor, "FinishFloor", band=(1.03, 1.0), sheets="surfaces/7.step", feature_type=feature_type)
                self.assertEqual(p["feature_types"], [feature_type])
                [fop] = operations.translate(p, WCS)
                self.assertEqual(fop.after_selection["boundaryContainment"], {"expression": f"'{containment}'"})

    def test_a_floor_over_several_heights_is_one_flat_over_its_whole_window(self):
        sheet = step_file(plane_face(100, -2.0), plane_face(120, -9.0, wrapped=True))
        p = read(self.FLOOR, "FinishFloor", band=(-1.975, -9.0), sheet_text=sheet)
        self.assertEqual(p["levels"], [-2.0, -9.0])
        [fop] = operations.translate(p, WCS)
        self.assertEqual((fop.name, fop.strategy), (p["name"], "flat"))
        self.assertEqual(
            (fop.optional["bottomHeight_offset"], fop.optional["topHeight_offset"]),
            ({"expression": "-9.000000 mm"}, {"expression": "-1.975000 mm"}),
        )

    def test_a_floor_at_one_level_or_none_keeps_the_passs_window(self):
        one = read(self.FLOOR, "FinishFloor", band=(1.025, 1.0), sheet_text=step_file(plane_face(100, 1.0)))
        none = read(self.FLOOR, "FinishFloor", band=(5.0, 1.0), sheet_text=step_file())
        for p, levels, top in ((one, [1.0], "1.025000 mm"), (none, [], "5.000000 mm")):
            self.assertEqual(p["levels"], levels)
            [fop] = operations.translate(p, WCS)
            self.assertEqual(fop.name, p["name"])
            self.assertEqual(fop.optional["topHeight_offset"], {"expression": top})

    def test_a_top_no_higher_than_the_highest_level_keeps_the_passs_window(self):
        sheet = step_file(plane_face(100, -2.0), plane_face(120, -9.0))
        # The highest level within the tolerance of the top, just over it.
        p = read(self.FLOOR, "FinishFloor", band=(-2.0005, -9.0), sheet_text=sheet)
        self.assertEqual(p["levels"], [-2.0, -9.0])
        [fop] = operations.translate(p, WCS)
        self.assertEqual(fop.name, p["name"])

    def test_a_floor_with_no_sheet_states_no_levels(self):
        p = read(self.FLOOR, "FinishFloor", band=(1.025, 1.0))
        self.assertNotIn("levels", p)
        self.assertEqual(len(operations.translate(p, WCS)), 1)

    def test_floor_levels_are_the_up_facing_planes_inside_the_window(self):
        s = "0.707106781186548"
        sheet = step_file(
            plane_face(100, 3.0),
            # The same level twice, and within the tolerance of it.
            plane_face(120, 3.0),
            plane_face(140, 3.0005),
            # A plane facing down: a ceiling, by either the axis or the face's sense.
            plane_face(160, 2.0, normal="0.,0.,-1."),
            plane_face(180, 2.5, sense="F"),
            # Facing up by being reversed twice.
            plane_face(200, 1.0, normal="0.,0.,-1.", sense="F"),
            # A wall, a slope, and a plane above the window and below it.
            plane_face(220, 1.5, normal="1.,0.,0."),
            plane_face(240, 1.5, normal=f"{s},0.,{s}"),
            plane_face(260, 9.0),
            plane_face(280, -9.0),
            # A round face at a level is no flat.
            plane_face(300, 1.5, surface="CYLINDRICAL_SURFACE"),
        )
        self.assertEqual(plan.floor_levels(sheet, WCS, 0.0, 5.0), [3.0005, 1.0])

    def test_floor_levels_read_the_files_unit_and_the_setups_frame(self):
        # Meters, as tp-rs writes its sheets, in a setup whose tool axis is part −y.
        sheet = step_file(plane_face(100, 0.0, normal="0.,-1.,0."), unit="SI_UNIT($,.METRE.)")
        wcs = {"origin": [10.0, 5.0, 0.0], "x_axis": [1.0, 0.0, 0.0], "z_axis": [0.0, -1.0, 0.0]}
        # The face's point (1, 2, 0) m stands 1995 mm from the origin along part y, against the axis.
        self.assertAlmostEqual(plan.floor_levels(sheet, wcs, -2000.0, 0.0)[0], -1995.0)

    def test_floor_levels_of_nothing(self):
        self.assertEqual(plan.floor_levels("", WCS, 0.0, 5.0), [])
        self.assertEqual(plan.floor_levels(step_file(), WCS, 0.0, 5.0), [])

    def test_an_annular_floor_is_lapped_round_its_rings_outer_edge(self):
        # A ring from r 1 to r 2.5 at z 0 round (3, 0): one lap at the floor, the tool inside
        # the outer edge, counterclockwise, leaving the radial stock on it.
        ring = {"center": [3.0, 0.0], "inner_radius": 1.0, "outer_radius": 2.5, "z": 0.0}
        pass_ = milling_pass({"family": "Floor", "stepover": 3.0, "pattern": {"kind": "Annular", "floors": [ring]}}, "FinishFloor")
        pass_["radial_stock_to_leave"] = 0.2
        [p] = reader([pass_]).setups()[0]["passes"]
        self.assertEqual((p["kind"], p["levels"]), ("annular_floor", [0.0]))
        [fop] = operations.translate(p, WCS)
        self.assertEqual(fop.strategy, "contour2d")
        [circle] = fop.selection["chains"]
        self.assertEqual(plan_turn(circle), 1)
        for q in circle["pieces"]:
            for point in q["arc"]:
                self.assertAlmostEqual(math.hypot(point[0] - 3.0, point[1]), 2.5)
        self.assertEqual(fop.parameters["stockToLeave"], {"expression": "0.200000 mm"})
        self.assertNotIn("doMultipleDepths", fop.parameters)
        self.assertEqual(fop.optional["bottomHeight_offset"], {"expression": "0.000000 mm"})


class SelectedBottoms(unittest.TestCase):
    def test_bores_follow_each_circle_with_the_floor_allowance(self):
        circles = [{"vertexes": [[x + 5, 0, -1], [x - 5, 0, -1]], "is_closed": True, "z": z}
                   for x, z in [(0, 4), (20, 0)]]
        for helix in (True, False):
            action = milling_pass({"family": "Bore", "walls": circles, "is_helical": helix, "stepdown": 3.0})
            action["axial_stock_to_leave"] = 0.1
            [p] = reader([action]).setups()[0]["passes"]
            [op] = operations.translate(p, WCS)
            self.assertEqual(op.after_selection["bottomHeight_mode"], operations.choice("from contour"))
            self.assertEqual(op.after_selection["bottomHeight_offset"], operations.mm(0.1))
            self.assertEqual(op.parameters["doMultipleDepths"], not helix)
            if helix:
                self.assertTrue(op.parameters["doRamp"])
            else:
                self.assertEqual(op.parameters["maximumStepdown"], operations.mm(3))
                self.assertEqual(op.parameters["numberOfFinishingStepdowns"], 0)

    def test_corner_rounds_follow_their_own_lower_edges_once(self):
        walls = [SQUARE_CCW, dict(SQUARE_CCW, z=4)]
        action = milling_pass({"family": "Contour", "walls": walls, "axis_offset": 1.8, "stepdown": 2,
                               "is_per_wall_level": True, "step_each_wall": True, "feed_out_above": 8})
        r = reader([action])
        r.job["tools"]["t"].update(kind="CornerRoundingMill", geometry={"diameter": 4.2})
        [p] = r.setups()[0]["passes"]
        [op] = operations.translate(p, WCS)
        self.assertEqual(op.after_selection["bottomHeight_mode"], operations.choice("from contour"))
        self.assertFalse(op.parameters["doMultipleDepths"])
        self.assertEqual(op.optional["feedHeight_offset"], operations.mm(12))

    def test_selected_walls_share_only_the_maximum_stepdown(self):
        walls = [{"is_closed": False, "vertexes": [[x, 0, 0], [x, 10, 0]], "z": z}
                 for x, z in [(0, 4), (20, 0)]]
        tactic = {"family": "Contour", "walls": walls, "stepdown": 3.0, "is_per_wall_level": True}
        [legacy] = operations.translate(read(tactic), WCS)
        self.assertFalse(legacy.parameters["doMultipleDepths"])
        self.assertTrue(legacy.parameters["preserveOrder"])
        stepped = dict(tactic, step_each_wall=True, walls=walls + [dict(walls[0], z=7, is_intermediate=True)])
        [op] = operations.translate(read(stepped), WCS)
        self.assertEqual(len(op.selection["chains"]), 2)
        self.assertEqual(op.after_selection["bottomHeight_mode"], operations.choice("from contour"))
        self.assertTrue(op.parameters["doMultipleDepths"])
        self.assertEqual(op.parameters["maximumStepdown"], operations.mm(3))
        self.assertTrue(op.parameters["useEvenStepdowns"])
        self.assertEqual(op.parameters["numberOfFinishingStepdowns"], 0)
        self.assertNotIn("finishingStepdown", op.parameters)

        # The same Z values can describe successive bands of one pass.
        bands = operations.translate(read(dict(tactic, is_per_wall_level=False)), WCS)
        self.assertEqual([len(b.selection["chains"]) for b in bands], [1, 1])

    def test_banded_walls_run_down_from_the_top_and_leave_floor_stock_once(self):
        wall = {"is_closed": False, "vertexes": [[0, 0, 0], [10, 0, 0]], "z": 0}
        tactic = {"family": "Contour", "walls": [wall, dict(wall, z=4)], "stepdown": 3}
        action = milling_pass(tactic)
        action["axial_stock_to_leave"] = 0.1
        [p] = reader([action]).setups()[0]["passes"]
        bands = operations.wall_bands(p, WCS)
        self.assertEqual([band["levels"] for band, _ in bands], [[7, 4], [1, 0.1]])
        high, low = operations.translate(p, WCS)
        for op, top, bottom in [(high, 10, 4), (low, 4, 0.1)]:
            self.assertEqual(op.optional["topHeight_offset"], operations.mm(top))
            self.assertEqual(op.optional["bottomHeight_offset"], operations.mm(bottom))

    def test_one_contour_at_each_selected_height_plus_floor_stock(self):
        wall = {"is_closed": False, "vertexes": [[0, 0, 0], [10, 0, 0]], "z": 0}
        ring = {"center": [0, 0], "inner_radius": 1.0, "outer_radius": 2.5, "z": 0}
        tactics = [
            {"family": "Contour", "walls": [wall, dict(wall, z=3)], "stepdown": 9.9, "is_per_wall_level": True},
            {"family": "Floor", "stepover": 1.0,
             "pattern": {"kind": "Annular", "floors": [ring, dict(ring, center=[10, 0], z=3)]}},
        ]
        for tactic in tactics:
            action = milling_pass(tactic)
            action["axial_stock_to_leave"] = 0.1
            r = reader([action])
            wcs = dict(WCS, z_axis=[0, -1, 0])
            r.job["setups"][0]["wcs"] = wcs
            [p] = r.setups()[0]["passes"]
            [op] = operations.translate(p, wcs)
            self.assertEqual([plan.wcs_z(wcs, operations.first_point(c)) for c in op.selection["chains"]], [0, 3])
            self.assertFalse(op.parameters["doMultipleDepths"])
            self.assertEqual(op.after_selection["bottomHeight_mode"], operations.choice("from contour"))
            self.assertEqual(op.after_selection["bottomHeight_offset"], operations.mm(0.1))
            self.assertNotIn("bottomHeight_mode", op.optional)


class HeightsAndFeeds(unittest.TestCase):
    slot = {"family": "Slot", "outlines": [SQUARE_CCW], "stepdown": 2.0}

    def test_the_tool_feeds_from_the_feed_distance_above_the_top_at_tp_rs_s_tolerance(self):
        pass_ = milling_pass(self.slot, "RoughSlot")
        pass_["heights"]["feed_distance"] = 0.75
        pass_["tolerance"] = 0.004
        [p] = reader([pass_]).setups()[0]["passes"]
        [fop] = operations.translate(p, WCS)
        self.assertEqual(fop.optional["feedHeight_offset"], {"expression": "10.750000 mm"})
        self.assertEqual(fop.optional["tolerance"], {"expression": "0.004000 mm"})
        # It leaves the material at rapid.
        self.assertIsNone(p["feeds"]["retract_feed_rate"])
        self.assertTrue(fop.optional["allowRapidRetract"])

    def test_a_pass_that_retracts_at_feed_feeds_the_whole_way_from_the_retract_height(self):
        pass_ = milling_pass(self.slot, "RoughSlot")
        pass_["feeds"]["retract"] = {"kind": "Feed", "feed_rate": 400.0}
        [p] = reader([pass_]).setups()[0]["passes"]
        self.assertEqual(p["feeds"]["retract_feed_rate"], 400.0)
        [fop] = operations.translate(p, WCS)
        self.assertEqual(fop.optional["feedHeight_offset"], fop.optional["retractHeight_offset"])
        self.assertEqual(fop.optional["retractHeight_offset"], {"expression": "20.000000 mm"})
        self.assertFalse(fop.optional["allowRapidRetract"])


class Collision(unittest.TestCase):
    rough = {"family": "AdaptiveRough", "containment": None, "stepdown": 2.0, "stepover": 1.0, "ramp": RAMP}

    def translated(self, tactic, intent, collision):
        pass_ = milling_pass(tactic, intent)
        pass_["collision"] = collision
        [p] = reader([pass_]).setups()[0]["passes"]
        return operations.translate(p, WCS)

    def test_a_pass_keeps_its_shaft_and_holder_off_by_tp_rs_s_clearances(self):
        collision = {"shaft_clearance": 0.2, "holder_clearance": 1.5, "response": "LeaveOut"}
        [fop] = self.translated(self.rough, "AdaptiveRough", collision)
        self.assertEqual(
            {k: fop.optional[k] for k in ("useShaftAndHolder", "useShaft", "shaftClearance", "useHolder", "holderClearance")},
            {
                "useShaftAndHolder": True, "useShaft": True, "shaftClearance": {"expression": "0.200000 mm"},
                "useHolder": True, "holderClearance": {"expression": "1.500000 mm"},
            },
        )
        # A move that would collide is left out: Fusion trims it.
        self.assertEqual(fop.shaft_and_holder_mode, "'trimmed'")
        # A rough keeps them off the in-process stock too.
        self.assertTrue(fop.optional["holderCollisionProtectionAgainstStock"])
        [unchecked] = self.translated(self.rough, "AdaptiveRough", None)
        self.assertNotIn("holderCollisionProtectionAgainstStock", unchecked.optional)

    def test_a_chamfer_keeps_its_holder_off_alone_and_lifts(self):
        line = {"vertexes": [[0, 0, 0], [20, 0, 0]], "is_closed": False, "z": 5.0}
        collision = {"shaft_clearance": None, "holder_clearance": 0.635, "response": "Lift"}
        [fop] = self.translated({"family": "Chamfer", "edges": [line], "width": 1.0, "axial_shift": 0.2}, "Chamfer", collision)
        self.assertEqual((fop.optional["useShaft"], fop.optional["useHolder"]), (False, True))
        self.assertNotIn("shaftClearance", fop.optional)
        self.assertEqual(fop.shaft_and_holder_mode, "'non trimmed'")

    def test_a_pass_that_checks_neither_turns_the_check_off(self):
        [fop] = self.translated(self.rough, "AdaptiveRough", None)
        self.assertFalse(fop.optional["useShaftAndHolder"])
        self.assertIsNone(fop.shaft_and_holder_mode)
        # A hole cycle states none either.
        pass_ = drill_pass({"kind": "Tap"})
        [p] = reader([pass_]).setups()[0]["passes"]
        [fop] = operations.translate(p, WCS)
        self.assertFalse(fop.optional["useShaftAndHolder"])


class Levels(unittest.TestCase):
    def test_levels_step_down_from_the_top_with_the_remainder_last(self):
        self.assertEqual(plan.stepped_levels(10.0, 0.0, 4.0), [6.0, 2.0, 0.0])
        self.assertEqual(plan.stepped_levels(10.0, 0.0, 5.0), [5.0, 0.0])
        self.assertEqual(plan.stepped_levels(10.0, 0.0, 12.0), [0.0])

    def test_stepped_levels_take_even_stepdowns_and_a_finishing_one(self):
        from tp_import import operations

        finishing = lambda step, last: {
            "doMultipleDepths": True,
            "useEvenStepdowns": True,
            "numberOfFinishingStepdowns": 1,
            "finishingStepdown": {"expression": f"{last:.6f} mm"},
            "maximumStepdown": {"expression": f"{step + 0.001:.6f} mm"},
        }
        self.assertEqual(operations.stepdowns(10.0, [6.0, 2.0, 0.0]), finishing(4.0, 2.0))
        # The remainder Fusion's uneven stepdowns even out (mount sample −Z, 4 FinishWall).
        self.assertEqual(operations.stepdowns(-0.635, [-6.985, -7.112]), finishing(6.35, 0.127))

    def test_equal_gaps_take_no_finishing_stepdown(self):
        from tp_import import operations

        self.assertEqual(
            operations.stepdowns(10.0, [5.0, 0.0]),
            {"doMultipleDepths": True, "useEvenStepdowns": True, "maximumStepdown": {"expression": "5.001000 mm"}},
        )

    def test_a_last_gap_within_the_tolerance_takes_no_finishing_stepdown(self):
        from tp_import import operations

        for levels, step in (([-3.1749, -6.3498, -6.35], "3.175900 mm"), ([-3.175, -6.35, -6.35], "3.176000 mm")):
            params = operations.stepdowns(0.0, levels)
            self.assertNotIn("numberOfFinishingStepdowns", params)
            self.assertEqual(params["maximumStepdown"], {"expression": step})

    def test_one_level_takes_no_multiple_depths(self):
        from tp_import import operations

        self.assertEqual(operations.stepdowns(10.0, [0.0]), {})
        self.assertEqual(operations.stepdowns(10.0, []), {})


class Toolpath(unittest.TestCase):
    def read(self, sections, feed_rates, rapid):
        r = plan.Plan.__new__(plan.Plan)
        n = len(feed_rates)
        r.columns = lambda sidecar: {
            "points": [(float(i), 0.0, 0.0) for i in range(n)],
            "feed_rate": [(f,) for f in feed_rates],
            "rapid": [(x,) for x in rapid],
        }
        return r.toolpath({"sections": sections})

    def test_a_section_splits_where_its_moves_turn_rapid(self):
        runs = self.read([{"kind": "Cutting", "points": [0, 4]}], [0, 300, 300, 5000], [0, 0, 0, 1])
        self.assertEqual([(r["rapid"], r["feed_rate"], len(r["points"])) for r in runs], [(False, 300, 3), (True, 5000, 2)])
        self.assertEqual(runs[0]["points"][-1], runs[1]["points"][0])

    def test_a_lone_point_makes_no_run(self):
        runs = self.read(
            [{"kind": "Approach", "points": [0, 2]}, {"kind": "Cutting", "points": [2, 3]}],
            [0, 5000, 0],
            [0, 1, 0],
        )
        self.assertEqual([r["kind"] for r in runs], ["Approach"])


if __name__ == "__main__":
    unittest.main()


class Curves(unittest.TestCase):
    def test_an_arc_bulges_right_of_its_chord_counterclockwise_and_left_clockwise(self):
        curve = {"vertexes": [[10, 0, 1], [10, 4, -1]], "is_closed": True, "z": 2.0}
        ccw, cw = plan.segments(curve)
        self.assertEqual(ccw, ((10, 0, 2.0), (10, 4, 2.0), (12.0, 2.0, 2.0)))
        self.assertEqual(cw, ((10, 4, 2.0), (10, 0, 2.0), (12.0, 2.0, 2.0)))

    def test_an_open_curve_has_no_closing_segment_and_lines_merge_into_one_polyline(self):
        curve = {"vertexes": [[0, 0, 0], [1, 0, 0], [1, 1, 0]], "is_closed": False, "z": 3.0}
        self.assertEqual(
            plan.chain(curve, WCS),
            {"pieces": [{"polyline": [[0, 0, 3.0], [1, 0, 3.0], [1, 1, 3.0]]}], "closed": False},
        )

    def test_a_curve_is_carried_into_part_coordinates_by_its_setups_frame(self):
        # A setup looking along -X from x = 7: its x is the part's y, its y the part's -z.
        wcs = {"origin": [7, 0, 0], "x_axis": [0, 1, 0], "z_axis": [-1, 0, 0]}
        self.assertEqual(plan.to_part(wcs, (2, 3, 4)), [3, 2, -3])


def circle_points(r, step_deg, stop_deg, z=0.0):
    return [
        [r * math.cos(math.radians(a)), r * math.sin(math.radians(a)), z]
        for a in [i * step_deg for i in range(round(stop_deg / step_deg) + 1)]
    ]


class Fitted(unittest.TestCase):
    """A polyline drawn as fewer lines and arcs within a tolerance."""

    def assertFits(self, points, pieces, tolerance):
        """The pieces run end to end from the polyline's first point to its last, each starting
        and ending on a point of it, in its order, and every point between within `tolerance` of
        the piece it falls to."""
        ends = [points.index(q.get("polyline", q.get("arc"))[0]) for q in pieces]
        ends.append(points.index(pieces[-1].get("polyline", pieces[-1].get("arc"))[-1], ends[-1] + 1))
        self.assertEqual(ends[0], 0)
        self.assertEqual(ends[-1], len(points) - 1)
        self.assertEqual(ends, sorted(ends))
        for q, i, j in zip(pieces, ends, ends[1:]):
            if "arc" in q:
                center, r, normal = plan.circumcircle(*q["arc"])
                for p in points[i : j + 1]:
                    off = [p[k] - center[k] for k in range(3)]
                    self.assertLessEqual(abs(plan.dot(off, normal)), tolerance)
                    self.assertLessEqual(abs(math.dist(p, center) - r), tolerance)
            else:
                a, b = q["polyline"]
                for p in points[i : j + 1]:
                    self.assertLessEqual(plan.off_chord([a, p, b]), tolerance)

    def test_a_finely_sampled_semicircle_is_one_arc_through_its_samples(self):
        # Chords 0.157 mm long on a 5 mm radius sag 0.6 µm from the arc.
        points = circle_points(5, 1.8, 180)
        pieces = plan.fitted(points, 0.001)
        self.assertEqual(pieces, [{"arc": [points[0], points[50], points[100]]}])

    def test_an_arc_never_closes_on_itself(self):
        points = circle_points(5, 1.8, 360)
        points[-1] = points[0]
        pieces = plan.fitted(points, 0.001)
        self.assertEqual(pieces, [{"arc": [points[0], points[100], points[199]]}, {"polyline": points[199:]}])

    def test_a_coarsely_sampled_circle_whose_chords_sag_past_the_tolerance_stays_lines(self):
        # 10° chords on 5 mm sag 19 µm; a polygon's corners lie on a circle just the same.
        points = circle_points(5, 10, 90)
        pieces = plan.fitted(points, 0.001)
        self.assertEqual(pieces, [{"polyline": [a, b]} for a, b in zip(points, points[1:])])

    def test_collinear_points_are_one_line_and_a_turn_back_starts_another(self):
        points = [[0, 0, 0], [1, 0, 0], [2.5, 0.0004, 0], [4, 0, 0], [3, 0, 0]]
        self.assertEqual(
            plan.fitted(points, 0.001),
            [{"polyline": [[0, 0, 0], [4, 0, 0]]}, {"polyline": [[4, 0, 0], [3, 0, 0]]}],
        )

    def test_a_line_then_an_arc_tangent_to_it(self):
        line = [[x, -5.0, 0.0] for x in (-3.0, -2.0, -1.0)]
        arc = [[p[1], -p[0], 0.0] for p in circle_points(5, 1.8, 90)]  # from (0, -5) round to (5, 0)
        points = line + arc
        pieces = plan.fitted(points, 0.001)
        self.assertEqual(pieces[0], {"polyline": [line[0], arc[0]]})
        self.assertEqual([next(iter(q)) for q in pieces[1:]], ["arc"])
        self.assertFits(points, pieces, 0.001)

    def test_an_arc_in_a_tilted_plane_and_a_helix_in_pieces_within_the_tolerance(self):
        # The circle stood on edge in the xz plane, and the same climbing 1 mm a turn.
        flat = [[p[0], 2.0, p[1]] for p in circle_points(5, 1.8, 90)]
        self.assertEqual([next(iter(q)) for q in plan.fitted(flat, 0.001)], ["arc"])
        helix = [[p[0], p[1], i / 200] for i, p in enumerate(circle_points(5, 1.8, 360))]
        pieces = plan.fitted(helix, 0.001)
        self.assertGreater(len(pieces), 1)
        self.assertFits(helix, pieces, 0.001)

    def test_two_points_are_a_line_however_short_and_a_repeated_point_goes_into_its_line(self):
        self.assertEqual(plan.fitted([[0, 0, 0], [0, 0, 0]], 0.001), [{"polyline": [[0, 0, 0], [0, 0, 0]]}])
        points = [[0, 0, 0], [0, 0, 0], [1, 0, 0]]
        self.assertEqual(plan.fitted(points, 0.001), [{"polyline": [[0, 0, 0], [1, 0, 0]]}])


class OffChord(unittest.TestCase):
    def test_a_semicircles_middle_lies_its_radius_off_its_chord(self):
        self.assertAlmostEqual(plan.off_chord([[-5, 0, 0], [0, 5, 0], [5, 0, 0]]), 5.0)

    def test_three_points_in_a_line_lie_on_it(self):
        self.assertEqual(plan.off_chord([[0, 0, 0], [1, 0, 0], [3, 0, 0]]), 0.0)

    def test_a_middle_beyond_an_end_is_measured_from_that_end(self):
        self.assertAlmostEqual(plan.off_chord([[0, 0, 0], [4, 3, 0], [1, 0, 0]]), math.hypot(3, 3))

    def test_ends_in_one_point_measure_from_that_point(self):
        self.assertAlmostEqual(plan.off_chord([[1, 1, 1], [1, 1, 3], [1, 1, 1]]), 2.0)


class ToolNumbers(unittest.TestCase):
    def test_tools_are_numbered_in_the_order_the_job_first_uses_them(self):
        job = {
            "tools": {"aa": {}, "bb": {}, "cc": {}, "dd": {}},
            "actions": [{"tool": "cc"}, {"tool": "aa"}, {"tool": "cc"}, {"tool": "bb"}],
        }
        self.assertEqual(plan.tool_numbers(job), {"cc": 1, "aa": 2, "bb": 3, "dd": 4})
        # A library's tools keep its numbers, and the others come after the highest of them.
        self.assertEqual(plan.tool_numbers(job, {"aa": 12, "bb": 7}), {"aa": 12, "bb": 7, "cc": 13, "dd": 14})


def library_tool(number=None):
    return {"guid": "g", "post-process": {} if number is None else {"number": number, "comment": "c"}}


class LibraryNumbers(unittest.TestCase):
    JOB = {
        "tools": {"aa": {"name": "A"}, "bb": {"name": "B"}, "cc": {"name": "C"}, "dd": {"name": "D"}},
        "actions": [{"tool": "cc"}, {"tool": "aa"}, {"tool": "cc"}, {"tool": "bb"}],
    }

    def test_no_library(self):
        self.assertEqual(plan.library_numbers(self.JOB, {}), ({"cc": 1, "aa": 2, "bb": 3, "dd": 4}, []))

    def test_all_zeros_are_no_number(self):
        tools = {"aa": library_tool(0), "bb": library_tool(0)}
        self.assertEqual(plan.library_numbers(self.JOB, tools), ({"cc": 1, "aa": 2, "bb": 3, "dd": 4}, []))

    def test_mixed(self):
        # Only an int above 0 counts: not 0, a bool, a string, a negative or a missing one.
        tools = {"aa": library_tool(12), "bb": library_tool(True), "cc": library_tool("7"), "dd": library_tool(-3)}
        self.assertEqual(plan.library_numbers(self.JOB, tools), ({"aa": 12, "cc": 13, "bb": 14, "dd": 15}, []))
        self.assertEqual(plan.library_numbers(self.JOB, {"bb": library_tool()})[0], {"cc": 1, "aa": 2, "bb": 3, "dd": 4})

    def test_a_duplicate_keeps_its_number_first_in_action_order_only(self):
        tools = {"aa": library_tool(5), "bb": library_tool(5), "cc": library_tool(5)}
        numbers, renumbered = plan.library_numbers(self.JOB, tools)
        self.assertEqual(numbers, {"cc": 5, "aa": 6, "bb": 7, "dd": 8})
        self.assertEqual(renumbered, [{"tool": "A", "was": 5, "now": 6}, {"tool": "B", "was": 5, "now": 7}])

    def test_the_number_goes_into_a_copy(self):
        tool = library_tool(0)
        made = plan.with_number(tool, 4)
        self.assertEqual(made["post-process"], {"number": 4, "comment": "c"})
        self.assertEqual(tool, library_tool(0))
        self.assertEqual(plan.with_number({"guid": "g"}, 2), {"guid": "g", "post-process": {"number": 2}})


def turned(wcs, deg, origin):
    """`wcs` turned `deg` about its z and moved to `origin`: another WCS along the same tool axis."""
    a = math.radians(deg)
    x, y = wcs["x_axis"], plan.cross(wcs["z_axis"], wcs["x_axis"])
    return {"origin": origin, "x_axis": [math.cos(a) * x[k] + math.sin(a) * y[k] for k in range(3)], "z_axis": wcs["z_axis"]}


def over_part(fops, references, wcs):
    """What `fops` state, with every WCS height as the part's height along the tool axis, every
    pass angle as a direction in the part, and every height `restate_heights` restates likewise:
    the same in any WCS along that axis."""
    base = plan.dot(wcs["origin"], wcs["z_axis"])
    x, y = wcs["x_axis"], plan.cross(wcs["z_axis"], wcs["x_axis"])
    out = []
    for fop in fops:
        stated = []
        for params in (fop.parameters, fop.optional, fop.after_selection):
            params = dict(params)
            for mode in [k for k in params if k.endswith("_mode") and params[k] == operations.choice("from wcs")]:
                offset = mode.removesuffix("_mode") + "_offset"
                params[offset] = round(operations.mm_value(params[offset]) + base, 5)
            if "passAngle" in params:
                a = math.radians(float(params["passAngle"]["expression"].removesuffix(" deg")))
                params["passAngle"] = [round(math.cos(a) * x[k] + math.sin(a) * y[k], 9) for k in range(3)]
            stated.append(params)
        restated = {
            height: (round(z + base, 5), r["from"], round(r["z"] + base, 5), r["point"])
            for height, (z, r) in operations.restate_heights(fop.optional, references).items()
        }
        out.append((fop.name, fop.strategy, stated, fop.selection, fop.shaft_and_holder_mode, restated))
    return out


class Reframe(unittest.TestCase):
    """A setup's passes reframed into another WCS along its axis, as the user's own setup's,
    make the operations they make in the export's: the same heights over the part, the same
    selections, the passes running the same way."""

    LINE = {"vertexes": [[0, 0, 0], [20, 0, 0]], "is_closed": False, "z": 5.0}
    CIRCLE_CW = {"vertexes": [[5, 0, -1], [-5, 0, -1]], "is_closed": True, "z": 0.0}
    WALL = {"vertexes": [[0, 0, 0], [0, 10, 0]], "is_closed": False, "z": 1.0}
    RING = {"center": [3.0, 0.0], "inner_radius": 1.0, "outer_radius": 2.5, "z": 0.0}
    CONE = {"center": [10.0, 0.0], "top_radius": 6.0, "top": 2.0, "bottom_radius": 4.0, "bottom": 0.0}
    THREAD = {"diameter": 6.0, "height": 0.5, "pitch": 1.0, "handedness": "Right", "side": "Internal", "radial_cuts": 2}
    # The heights measured from the part, the stock and a feature, as tp-rs states them.
    RELATIVE = {
        "clearance": {"from": "StockTop", "offset": 3.0},
        "top": {"from": "PartTop", "offset": 0.0},
        "bottom": {"from": "FeatureBottom", "offset": 0.0, "point": [1.0, 2.0, 0.0]},
    }

    def passes(self):
        """One pass of every family the translators take, as `(name, pass, tool kind, taper)`."""
        sheet = "surfaces/1.step"
        two_floors = step_file(plane_face(100, -2.0), plane_face(120, -9.0, wrapped=True))
        tactics = [
            ("face", {"family": "Face", "outlines": [SQUARE_CCW], "layers": 2, "stepover": 6.0, "pass_angle_deg": 30.0, "pass_extension": 6.0, "side_extension": 1.0}, "FacingRough", (4.5, 0.0)),
            ("adaptive", {"family": "AdaptiveRough", "containment": None, "stepdown": 2.0, "stepover": 1.0, "ramp": RAMP, "min_trochoid_radius": 0.1}, "AdaptiveRough", (10.0, 0.0)),
            ("pocket", {"family": "TraditionalRough", "containment": {"curves": [SQUARE_CCW]}, "stepdown": 2.0, "stepover": 1.0, "ramp": RAMP}, "TraditionalRough", (10.0, 0.0)),
            ("wall", {"family": "Contour", "walls": [SQUARE_CCW], "containment": None, "axis_offset": None, "stepdown": 4.0, "feed_out_above": 1.0}, "FinishWall", (10.0, 0.0)),
            ("helix", {"family": "Bore", "walls": [self.CIRCLE_CW], "stepdown": 1.0, "is_helical": True}, "Rough", (10.0, 0.0)),
            ("hole wall", {"family": "Bore", "walls": [self.CIRCLE_CW], "stepdown": 3.0, "is_helical": False}, "FinishWall", (10.0, 0.0)),
            ("slot", {"family": "Slot", "outlines": [SQUARE_CCW], "stepdown": 2.0}, "RoughSlot", (10.0, 5.0)),
            ("chamfer", {"family": "Chamfer", "edges": [self.LINE], "width": 1.0, "axial_shift": 0.2}, "Chamfer", (10.0, 0.0)),
            ("floors", {"family": "Floor", "stepover": 3.0, "pattern": {"kind": "Sweep", "containment": {"curves": [SQUARE_CCW]}}}, "FinishFloor", (-1.975, -9.0)),
            ("annular floor", {"family": "Floor", "stepover": 3.0, "pattern": {"kind": "Annular", "floors": [self.RING]}}, "FinishFloor", (10.0, 0.0)),
            ("scallop", {"family": "SurfaceFinish", "surfaces": "Features", "pattern": {"kind": "Scallop", "bound": {"kind": "Containment", "curves": [SQUARE_CCW]}}, "stepover": 0.4}, "Finish", (10.0, 0.0)),
            ("spiral", {"family": "SurfaceFinish", "surfaces": "Features", "pattern": {"kind": "Spiral", "cones": [self.CONE]}, "stepover": 0.4}, "CountersinkSpiral", (2.0, 0.0)),
            ("undercut", {"family": "Undercut", "surfaces": "Features", "walls": [self.WALL], "levels": [1.0, 2.0, 3.0], "tip_top": 3.0}, "Finish", (3.0, 1.0)),
            ("thread", {"family": "ThreadMill", "holes": [{"start": [1, 2, 10], "bottom": [1, 2, -3]}], "hop": 4.5, **self.THREAD}, "FinishThread", (10.0, -3.0)),
        ]
        out = []
        for name, tactic, intent, band in tactics:
            p = milling_pass(tactic, intent, band, sheets=sheet)
            out.append((name, p, "FlatEndmill", None))
        geodesic = milling_pass({"family": "SurfaceFinish", "surfaces": "Features", "pattern": {"kind": "Geodesic", "morphs": True}, "stepover": 0.4}, "Finish", sheets=sheet)
        out.append(("geodesic", geodesic, "BallEndmill", None))
        dovetail = milling_pass(tactics[12][1], "Finish", (3.0, 1.0))
        out.append(("dovetail", dovetail, "DovetailCutter", 30.0))
        out.append(("pecked drill", drill_pass({"kind": "Drill", "peck": {"depth": 4.0, "retract": 0.5}}), "DrillBit", None))
        out.append(("tap", drill_pass({"kind": "Tap"}), "CuttingTap", None))
        for _, p, _, _ in out:
            p["heights"]["relative"] = self.RELATIVE
            p["collision"] = {"shaft_clearance": 0.5, "holder_clearance": 1.0, "response": "LeaveOut"}
        self.sheets = {sheet: two_floors}
        return out

    def read_in(self, pass_, tool_kind, taper, wcs):
        r = reader([pass_], sheets=self.sheets)
        r.job["tools"]["t"] = {"name": "t", "kind": tool_kind, "geometry": {"diameter": 4.0, "taper_deg": taper}}
        r.job["setups"][0]["wcs"] = wcs
        [setup] = r.setups()
        return setup

    def assert_alike(self, export_wcs, user_wcs):
        for name, pass_, tool_kind, taper in self.passes():
            with self.subTest(name):
                setup = self.read_in(pass_, tool_kind, taper, export_wcs)
                moved = plan.reframe(setup, user_wcs)
                self.assertEqual(moved["wcs"], user_wcs)
                [p], [q] = setup["passes"], moved["passes"]
                ops = operations.translate(p, export_wcs)
                self.assertTrue(ops)
                self.assertEqual(
                    over_part(operations.translate(q, user_wcs), q["references"], user_wcs),
                    over_part(ops, p["references"], export_wcs),
                )

    def test_a_setup_reframed_about_its_axis_makes_the_same_operations(self):
        # The export's WCS is the part's own; the user's stands 12.5 up, off to the side, turned
        # 30° on.
        self.assert_alike(WCS, turned(WCS, 30.0, [3.0, -7.0, 12.5]))

    def test_a_tilted_setup_reframed_about_its_axis_makes_the_same_operations(self):
        tilted = {"origin": [0.0, 0.0, 0.0], "x_axis": [1.0, 0.0, 0.0], "z_axis": [0.0, 0.6, 0.8]}
        self.assert_alike(tilted, turned(tilted, -110.0, [4.0, -3.0, 20.0]))

    def test_the_heights_and_the_pass_angle_move_and_the_rest_stays(self):
        name, pass_, tool_kind, taper = self.passes()[0]
        setup = self.read_in(pass_, tool_kind, taper, WCS)
        [p] = setup["passes"]
        [q] = plan.reframe(setup, turned(WCS, 90.0, [5.0, 5.0, 4.5]))["passes"]
        # The face's band, 4.5 to 0 over the part, from an origin 4.5 up; its passes at 30° from
        # the part's x, from an x turned 90° on.
        self.assertEqual((q["z_range"], q["band"], q["tip_stop"], q["clearance"]), ([-4.5, 0.0], (0.0, -4.5), -4.5, 15.5))
        self.assertEqual({k: r["z"] for k, r in q["references"].items()}, {"clearance": 12.5, "top": 0.0, "bottom": -4.5})
        self.assertEqual(q["face_passes"]["pass_angle_deg"], 300.0)
        self.assertEqual(q["face_outlines"], p["face_outlines"])
        # The pass itself is left as it was.
        self.assertEqual(p["z_range"], [0.0, 4.5])

    def test_a_wcs_along_another_axis_is_refused(self):
        setup = {"wcs": WCS, "passes": []}
        for z in ([0, 0, -1], [0, 0.6, 0.8], [0, 1e-5, 1]):
            with self.subTest(z):
                with self.assertRaises(ValueError):
                    plan.reframe(setup, {"origin": [0, 0, 0], "x_axis": [1, 0, 0], "z_axis": z})
        # Float noise is one axis.
        noisy = {"origin": [0, 0, 0], "x_axis": [1, 0, 0], "z_axis": [1e-12, 0, 1]}
        self.assertEqual(plan.reframe(setup, noisy)["wcs"], noisy)

    def test_a_pass_refused_before_it_was_planned_reframes_as_it_is(self):
        p = drill_pass({"kind": "Drill"})
        for key in ("heights", "feeds", "tactic"):
            del p[key]
        p["failed"] = "refused"
        setup = reader([p]).setups()[0]
        wcs = turned(WCS, 45.0, [1.0, 2.0, 3.0])
        [q] = plan.reframe(setup, wcs)["passes"]
        self.assertEqual(q, dict(setup["passes"][0], frame=wcs))


# A 3+2 setup's tool frames, as an export from tp-rs API 1.52.0 on states them: the setup's own,
# and one tilted to the part's -X, its x along the part's y.
SIDE = {"origin": [40.0, 0.0, 0.0], "x_axis": [0.0, 1.0, 0.0], "z_axis": [-1.0, 0.0, 0.0]}
TOOL_FRAMES = [{"direction": [0, 0, 1], "frame": WCS}, {"direction": [-1, 0, 0], "frame": SIDE}]


def framed(passes, frames=TOOL_FRAMES, sheets=None):
    """A reader of `passes` in one +Z setup whose export states `frames`."""
    r = reader(passes, sheets=sheets)
    r.job["tool_frames"] = frames
    return r


def on_frame(pass_, k):
    pass_["tool_frame"] = k
    return pass_


class ToolFrames(unittest.TestCase):
    """A pass is read in its action's tool frame, where the export states one."""

    def test_an_actions_frame_is_its_tool_frames_else_its_setups_wcs(self):
        job = framed([]).job
        self.assertEqual(plan.action_frame(job, {"setup": 0, "tool_frame": 1}), SIDE)
        self.assertEqual(plan.action_frame(job, {"setup": 0, "tool_frame": 0}), WCS)
        # An action naming none, and an export from before tool frames, take the setup's WCS.
        self.assertEqual(plan.action_frame(job, {"setup": 0}), WCS)
        self.assertEqual(plan.action_frame(reader([]).job, {"setup": 0, "tool_frame": 1}), WCS)

    def test_a_tilted_pass_is_read_in_its_tool_frame(self):
        wall = {"family": "Contour", "walls": [SQUARE_CCW], "stepdown": 4.0}
        top, side = framed([on_frame(milling_pass(wall), 0), on_frame(milling_pass(wall), 1)]).setups()[0]["passes"]
        self.assertEqual((top["frame"], side["frame"]), (WCS, SIDE))
        self.assertEqual((plan.has_own_frame(top, WCS), plan.has_own_frame(side, WCS)), (False, True))
        # The square's corners (10, 0) and (10, 10) at z 0 of the side's frame, whose x is the
        # part's y and whose y the part's -z, from its origin at x 40.
        self.assertEqual(side["drive_chains"][0]["pieces"][0]["polyline"][1], [40.0, 10.0, 0.0])
        self.assertEqual(side["drive_chains"][0]["pieces"][0]["polyline"][2], [40.0, 10.0, -10.0])
        # Its heights, levels and band are its frame's z, as the export states them.
        self.assertEqual((side["z_range"], side["levels"]), ([0.0, 10.0], [6.0, 2.0, 0.0]))

    def test_a_tilted_holes_tip_stops_short_along_its_tool_axis(self):
        pass_ = on_frame(drill_pass({"kind": "Drill"}), 1)
        pass_["axial_stock_to_leave"] = 0.5
        [p] = framed([pass_]).setups()[0]["passes"]
        self.assertEqual(p["hole_lines"][0]["bottom"], [0.5, 2, -3])

    def test_a_tilted_floors_levels_are_the_flats_facing_its_tool_axis(self):
        # Flats facing the part's -X, 2 and 9 mm in from the side frame's origin at x 40; and one
        # facing +Z, which the setup's own axis would count.
        sheet = step_file(
            plane_face(100, None, normal="-1.,0.,0.", point="38.,2.,1."),
            plane_face(120, None, normal="-1.,0.,0.", point="31.,2.,1."),
            plane_face(140, 5.0),
        )
        floor = {"family": "Floor", "stepover": 3.0, "pattern": {"kind": "Sweep", "containment": None}}
        pass_ = on_frame(milling_pass(floor, "FinishFloor", (10.0, 0.0), sheets="surfaces/1.step"), 1)
        [p] = framed([pass_], sheets={"surfaces/1.step": sheet}).setups()[0]["passes"]
        self.assertEqual(p["levels"], [9.0, 2.0])

    def test_reframing_moves_the_passes_along_its_axis_and_leaves_a_tilted_one(self):
        wall = {"family": "Contour", "walls": [SQUARE_CCW], "stepdown": 4.0}
        setup = framed([on_frame(milling_pass(wall), 0), on_frame(milling_pass(wall), 1)]).setups()[0]
        user = turned(WCS, 0.0, [0.0, 0.0, 5.0])
        top, side = plan.reframe(setup, user)["passes"]
        self.assertEqual((top["frame"], top["z_range"]), (user, [-5.0, 5.0]))
        self.assertIs(side, setup["passes"][1])

    def test_a_tool_frame_the_export_has_not_is_refused_naming_the_action(self):
        job = framed([]).job
        job["actions"] = [{"setup": 0}, {"setup": 0, "tool_frame": 2}, {"setup": 0, "tool_frame": -1}]
        for k, said in ((1, "action 1 names tool frame 2"), (2, "action 2 names tool frame -1")):
            with self.assertRaises(ValueError) as caught:
                plan.action_frame(job, job["actions"][k])
            self.assertEqual(str(caught.exception), f"{said}, and the export has tool frames 0 to 1")
        # No tool frames, or none stated, is the setup's WCS whatever the action names.
        job["tool_frames"] = []
        self.assertEqual(plan.action_frame(job, job["actions"][1]), WCS)


# Along the setup's own axis, but from an origin 5 mm up it, or with its x turned 90° to the part's y.
RAISED = dict(WCS, origin=[0, 0, 5])
TURNED = dict(WCS, x_axis=[0, 1, 0])


class OwnFrameAlongTheAxis(unittest.TestCase):
    """A pass whose frame lies along its setup's axis but is not its WCS is read, reframed and
    built in that frame, as a tilted one is."""

    def read_on(self, frame):
        wall = {"family": "Contour", "walls": [SQUARE_CCW], "stepdown": 4.0}
        return framed([on_frame(milling_pass(wall), 1)], [TOOL_FRAMES[0], {"direction": [0, 0, 1], "frame": frame}]).setups()[0]

    def test_a_frame_from_another_origin_is_its_own(self):
        setup = self.read_on(RAISED)
        [p] = setup["passes"]
        self.assertTrue(plan.has_own_frame(p, setup["wcs"]))
        # Its heights are the raised frame's z; its square 5 mm up the part.
        self.assertEqual(p["z_range"], [0.0, 10.0])
        self.assertEqual(p["drive_chains"][0]["pieces"][0]["polyline"][0], [0.0, 0.0, 5.0])
        [q] = plan.reframe(setup, turned(WCS, 0.0, [0.0, 0.0, 2.0]))["passes"]
        self.assertIs(q, p)

    def test_a_frame_turned_about_the_axis_is_its_own(self):
        setup = self.read_on(TURNED)
        [p] = setup["passes"]
        self.assertTrue(plan.has_own_frame(p, setup["wcs"]))
        # The square's corner (10, 0) of the turned frame lies along the part's y.
        self.assertEqual(p["drive_chains"][0]["pieces"][0]["polyline"][1], [0.0, 10.0, 0.0])
        [q] = plan.reframe(setup, turned(WCS, 30.0, [0.0, 0.0, 0.0]))["passes"]
        self.assertIs(q, p)

    def test_float_noise_is_one_frame(self):
        noisy = {"origin": [1e-9, 0, 0], "x_axis": [1, 1e-9, 0], "z_axis": [0, 1e-9, 1]}
        [p] = self.read_on(noisy)["passes"]
        self.assertFalse(plan.has_own_frame(p, WCS))

    def test_fusion_posts_a_tilted_frame_about_the_setups_origin_and_one_along_its_axis_in_its_wcs(self):
        side = {"origin": [40, 0, 0], "x_axis": [0, 1, 0], "z_axis": [1, 0, 0]}
        self.assertEqual(plan.posted_frame(side, RAISED), dict(side, origin=[0, 0, 5]))
        for frame in (RAISED, TURNED):
            self.assertEqual(plan.posted_frame(frame, WCS), WCS)
