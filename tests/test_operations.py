"""Translators that need no export file: open walls, heights, threads and tools.

    python3 -m unittest discover tests
"""

import unittest

from tp_import import operations

WCS = {"origin": [0, 0, 0], "z_axis": [0, 0, 1], "x_axis": [1, 0, 0]}


def polyline(points):
    return {"pieces": [{"polyline": points}], "closed": False}


def travel(clearance, feed_distance=2.0):
    """How a pass travels as the export states it: its clearance plane, its feed distance over
    the material, and a retract at rapid."""
    return {"clearance": clearance, "feed_distance": feed_distance, "feeds": {"retract_feed_rate": None}}


def wall_pass(chains, radius=3.0, stock=0.0):
    return {
        "tool_diameter": 2 * radius,
        "radial_stock_to_leave": stock,
        "drive_chains": chains,
        **travel(None),
    }


class OpenWall(unittest.TestCase):
    """An open wall runs along tp-rs's runs as they are, the tool a radius off to their right."""

    def wall(self, chains):
        p = dict(
            wall_pass(chains),
            name="1 FinishWall", z_range=[0.0, 5.0],
            axial_stock_to_leave=0.0, tip_stop=0.0, levels=[0.0], clearance=1.0,
        )
        [fop] = operations.wall(p, WCS)
        return fop

    def test_an_open_run_is_followed_as_tp_rs_states_it(self):
        # Carried on 3 mm past its free start and cut back 1 mm short of its blocked end.
        chain = polyline([[-3, 0, 0], [0, 0, 0], [19, 0, 0]])
        fop = self.wall([chain])
        [c] = fop.selection["chains"]
        self.assertEqual(c["pieces"], chain["pieces"])
        self.assertTrue(c["reversed"])
        self.assertNotIn("tangentialFragmentExtensionDistance", fop.parameters)

    def test_runs_at_two_heights_are_two_bands_each_with_its_own_levels(self):
        # tp-rs cut the run back at the levels below 4 and carried it on above, levels 9, 6, 3,
        # 0 down from a top of 12: one contour from 0 up to the upper band's lowest level, 6,
        # and one from 6 to the top.
        low = polyline([[-3, 0, 0], [0, 0, 0], [7, 0, 0]])
        high = polyline([[-3, 0, 6], [0, 0, 6], [13, 0, 6]])
        p = dict(
            wall_pass([low, high]),
            name="1 FinishWall", z_range=[0.0, 12.0],
            axial_stock_to_leave=0.0, tip_stop=0.0, levels=[9.0, 6.0, 3.0, 0.0], clearance=15.0,
        )
        upper, lower = operations.wall(p, WCS)
        self.assertEqual([c["pieces"] for c in lower.selection["chains"]], [low["pieces"]])
        self.assertEqual([c["pieces"] for c in upper.selection["chains"]], [high["pieces"]])
        heights = lambda fop: (fop.optional["bottomHeight_offset"], fop.optional["topHeight_offset"])
        self.assertEqual(heights(lower), (operations.mm(0.0), operations.mm(6.0)))
        self.assertEqual(heights(upper), (operations.mm(6.0), operations.mm(12.0)))
        for fop in (lower, upper):
            self.assertEqual(fop.parameters["maximumStepdown"], operations.mm(3.0 + operations.LEVEL_TOL_MM))
        self.assertEqual((upper.name, lower.name), ("1 FinishWall (1/2)", "1 FinishWall (2/2)"))

    def test_a_closed_wall_keeps_its_leads(self):
        loop = {"pieces": [{"polyline": [[0, 0, 0], [10, 0, 0], [10, 10, 0], [0, 10, 0], [0, 0, 0]]}], "closed": True}
        fop = self.wall([loop])
        [c] = fop.selection["chains"]
        self.assertEqual(c["pieces"], loop["pieces"])
        self.assertNotIn("doLeadIn", fop.parameters)
        self.assertNotIn("doLeadOut", fop.parameters)


class Heights(unittest.TestCase):
    def test_links_retract_to_the_clearance_plane_not_above_the_pass_top(self):
        # A floor deep in the part: a link to another floor crosses metal standing up to the
        # clearance plane's gap below it, so a retract reckoned from the floor would cut through.
        h = operations.heights(-18.923, -18.8976, travel(0.508))
        self.assertEqual(h["retractHeight_offset"], operations.mm(0.508))
        self.assertEqual(h["clearanceHeight_offset"], operations.mm(0.508))
        self.assertEqual(h["feedHeight_offset"], operations.mm(-18.8976 + 2.0))

    def test_the_feed_height_stays_under_a_clearance_plane_close_over_the_top(self):
        h = operations.heights(-3.0, 10.0, travel(11.0))
        self.assertEqual(h["retractHeight_offset"], operations.mm(11.0))
        self.assertEqual(h["feedHeight_offset"], operations.mm(11.0))

    def test_without_a_clearance_plane_the_retract_stands_a_fixed_gap_over_the_top(self):
        h = operations.heights(-3.0, 10.0, travel(None))
        self.assertEqual(h["retractHeight_offset"], operations.mm(15.0))
        self.assertEqual(h["clearanceHeight_mode"], operations.choice("from retract height"))


def wcs_heights(**zs):
    """An operation's optional parameters stating each of `zs`' heights as WCS z."""
    return {k: v for height, z in zs.items() for k, v in operations.from_wcs(height, z).items()}


def restated_from(zs, refs):
    """The reference each height of `zs` is restated from."""
    return {h: r for h, (_, r) in operations.restate_heights(wcs_heights(**zs), refs).items()}


class RestatedReferences(unittest.TestCase):
    """Which reference each of an operation's heights is restated from."""

    STOCK_TOP = {"from": "StockTop", "z": 6.35, "point": None}
    FLOOR = {"from": "FeatureBottom", "z": 2.0, "point": [1.0, 2.0, 2.0]}

    def test_each_height_reads_from_the_reference_of_the_height_it_is_reckoned_from(self):
        zs = {"clearanceHeight": 7.85, "retractHeight": 7.85, "feedHeight": 2.5254, "topHeight": 2.0254, "bottomHeight": 2.0}
        refs = {"clearance": self.STOCK_TOP, "top": self.FLOOR, "bottom": self.FLOOR}
        self.assertEqual(
            restated_from(zs, refs),
            {"clearanceHeight": self.STOCK_TOP, "retractHeight": self.STOCK_TOP, "feedHeight": self.FLOOR,
             "topHeight": self.FLOOR, "bottomHeight": self.FLOOR},
        )

    def test_a_feed_height_at_the_retract_height_reads_from_the_retract_heights_reference(self):
        # Offsets from the stock's top and the part's would round apart, and Fusion refuses a feed
        # height a hair over the retract height.
        part_top = {"from": "PartTop", "z": 4.0, "point": None}
        zs = {"retractHeight": 7.85, "feedHeight": 7.85, "topHeight": 4.0}
        refs = {"clearance": self.STOCK_TOP, "top": part_top, "bottom": self.FLOOR}
        self.assertEqual(
            restated_from(zs, refs),
            {"retractHeight": self.STOCK_TOP, "feedHeight": self.STOCK_TOP, "topHeight": part_top},
        )

    def test_a_height_level_with_one_that_stays_wcs_z_stays_wcs_z_with_it(self):
        unknown = {"from": "FixtureTop", "z": 7.0, "point": None}
        zs = {"retractHeight": 7.85, "feedHeight": 7.85, "bottomHeight": 2.0}
        refs = {"clearance": unknown, "bottom": self.FLOOR}
        self.assertEqual(restated_from(zs, refs), {"bottomHeight": self.FLOOR})

    def test_a_hole_cycles_retract_reads_from_the_nearer_of_the_clearance_planes_and_the_tops(self):
        # Holes topped at 10 with a 4.5 mm hop: the retract at 14.5 reads 4.5 over the hole's top
        # rather than 4.85 under the stock's; with the hop at 6, 0.35 under the stock's top.
        hole_top = {"from": "FeatureTop", "z": 10.0, "point": [1.0, 2.0, 10.0]}
        stock_top = {"from": "StockTop", "z": 19.35, "point": None}
        refs = {"clearance": stock_top, "top": hole_top}
        zs = {"clearanceHeight": 20.0, "retractHeight": 14.5, "feedHeight": 10.0, "topHeight": 10.0}
        restated = restated_from(zs, refs)
        self.assertEqual(restated["retractHeight"], hole_top)
        self.assertEqual((restated["clearanceHeight"], restated["feedHeight"], restated["topHeight"]), (stock_top, hole_top, hole_top))
        self.assertEqual(restated_from(dict(zs, retractHeight=19.0), refs)["retractHeight"], stock_top)

    def test_a_reference_whose_point_does_not_match_its_mode_is_not_read_from(self):
        pointless = {"from": "FeatureTop", "z": 10.0, "point": None}
        pointed = {"from": "PartTop", "z": 10.0, "point": [0.0, 0.0, 10.0]}
        for reference in (pointless, pointed):
            self.assertEqual(restated_from({"topHeight": 10.0}, {"top": reference}), {})


class RestateHeights(unittest.TestCase):
    """An operation's WCS heights restated from tp-rs's references, each keeping its z."""

    STOCK_TOP = {"from": "StockTop", "z": 25.399861267309, "point": None}
    FLOOR = {"from": "FeatureBottom", "z": 4.445, "point": [1.0, 2.0, 4.445]}

    def test_each_wcs_height_is_restated_from_its_reference_at_its_z(self):
        # A floor finish at Chronicle4's stock top, 25.399861: the clearance plane 3.508 over it,
        # the floor at a feature's bottom, the top 0.0254 over it.
        optional = {
            **operations.from_wcs("clearanceHeight", 28.907861),
            **operations.from_wcs("retractHeight", 28.907861),
            **operations.from_wcs("topHeight", 4.4704),
            **operations.from_wcs("bottomHeight", 4.445),
            "fineStepdown": operations.mm(1.0),
        }
        refs = {"clearance": self.STOCK_TOP, "top": self.FLOOR, "bottom": self.FLOOR}
        self.assertEqual(
            operations.restate_heights(optional, refs),
            {
                "clearanceHeight": (28.907861, self.STOCK_TOP),
                "retractHeight": (28.907861, self.STOCK_TOP),
                "topHeight": (4.4704, self.FLOOR),
                "bottomHeight": (4.445, self.FLOOR),
            },
        )

    def test_a_height_fusion_measures_its_own_way_is_left_as_it_is(self):
        # Fusion's own clearance over the retract height, as the export states no clearance plane.
        optional = {
            "clearanceHeight_mode": operations.choice("from retract height"),
            "clearanceHeight_offset": operations.mm(10),
            **operations.from_wcs("retractHeight", 15.0),
        }
        top = {"from": "PartTop", "z": 10.0, "point": None}
        self.assertEqual(
            operations.restate_heights(optional, {"clearance": top, "top": top}),
            {"retractHeight": (15.0, top)},
        )

    def test_an_export_stating_no_references_restates_nothing(self):
        self.assertEqual(operations.restate_heights(operations.from_wcs("topHeight", 4.0), {}), {})

    def test_a_height_reads_its_offset_from_tp_rs_s_z_of_its_reference(self):
        self.assertEqual(
            operations.from_reference("clearanceHeight", 28.907861, self.STOCK_TOP),
            {"clearanceHeight_mode": operations.choice("from stock top"), "clearanceHeight_offset": operations.mm(3.508)},
        )
        # A point is selected on the operation, which restates its height there.
        self.assertEqual(operations.from_reference("bottomHeight", 4.445, self.FLOOR), {})


class ReferenceOffset(unittest.TestCase):
    """The offset from a reference as Fusion places it, which keeps a height's z."""

    def test_the_offset_keeps_the_z_from_where_fusion_places_the_reference(self):
        # Chronicle4's part bottom, which Fusion placed 0.000139 below tp-rs's facets: a bottom on
        # those facets reads 0.000138 over Fusion's, at the z tp-rs states.
        self.assertEqual(operations.offset_from(-0.000139, -0.000277), 0.000138)
        self.assertEqual(operations.offset_from(28.907861, 25.39986126730924), 3.508)

    def test_an_offset_that_rounds_to_nothing_reads_zero(self):
        self.assertEqual(operations.mm(operations.offset_from(23.495, 23.4950000004)), {"expression": "0.000000 mm"})

    def test_a_height_lands_at_its_z_within_mm_s_rounding(self):
        self.assertTrue(operations.lands_at(28.90786126730924, 28.907861))
        self.assertFalse(operations.lands_at(6.858139 + 2 * operations.RESTATED_TOL_MM, 6.858139))

    def test_a_reference_fusion_places_elsewhere_is_not_tp_rs_s(self):
        top = {"from": "StockTop", "z": 6.35, "point": None}
        self.assertTrue(operations.places_alike(top, 6.35 + operations.REFERENCE_TOL_MM / 2))
        self.assertFalse(operations.places_alike(top, 6.35 + 2 * operations.REFERENCE_TOL_MM))


class InternalThread(unittest.TestCase):
    def test_threads_share_an_offset_only_when_both_cylinder_ends_are_known_and_agree(self):
        op = {
            "name": "Thread",
            "hole_lines": [{"top": [x, 0, 18], "bottom": [x, 0, z]} for x, z in [(15, 11), (45, 6)]],
            "thread": {"side": "Internal", "diameter": 11.6, "height": 0.8, "pitch": 1.5,
                       "handedness": "Right", "radial_cuts": 1},
            **travel(None),
        }
        [both] = operations.thread_mill(op, WCS, lambda p, tol: 10 if p[0] == 15 else 5)
        self.assertEqual(len(both.selection["points"]), 2)
        self.assertFalse(both.parameters["useHelicalLeads"])
        self.assertEqual(both.after_selection["bottomHeight_mode"], operations.choice("from hole bottom"))
        self.assertEqual(both.after_selection["bottomHeight_offset"], operations.mm(1))
        self.assertNotIn("bottomHeight_mode", both.optional)
        for floor in (None, 4):
            separate = operations.thread_mill(op, WCS, lambda p, tol: 10 if p[0] == 15 else floor)
            self.assertEqual([o.optional["bottomHeight_offset"] for o in separate],
                             [operations.mm(6), operations.mm(11)])


class StudThread(unittest.TestCase):
    """An M6 × 1 stud along y, its thread from y 0.826 to 5.588: the selection probes the stud's
    wall at the thread's major radius, 2.987, halfway up, and takes a cylinder within the
    thread's height of it, as the part models its stud at a diameter of its own."""

    def test_probes_the_wall_within_the_threads_height(self):
        op = {
            "name": "Thread",
            "hole_lines": [{"top": [0.0, 5.588, 0.0], "bottom": [0.0, 0.826, 0.0]}],
            "thread": {
                "side": "External", "diameter": 5.974, "height": 0.6135, "pitch": 1.0,
                "handedness": "Right", "radial_cuts": 2,
            },
            **travel(None),
        }
        wcs = {"origin": [0, 0, 0], "z_axis": [0, 1, 0], "x_axis": [1, 0, 0]}
        [fop] = operations.thread_mill(op, wcs)
        self.assertIs(fop.parameters["useHelicalLeads"], False)
        selection = fop.selection
        self.assertEqual((selection["kind"], selection["tolerance"]), ("cylinders", 0.6135))
        [p] = selection["points"]
        self.assertAlmostEqual(p[1], (5.588 + 0.826) / 2)
        self.assertAlmostEqual(abs(complex(p[0], p[2])), 5.974 / 2)


def tool_entry(kind, **geometry):
    g = {
        "diameter": 6.0, "bottom_diameter": 6.0, "flute_length": 12.0, "length_below_holder": 30.0,
        "flutes": 3, "shaft": [], "holder": [],
    }
    g.update(geometry)
    return {"name": f"a {kind}", "kind": kind, "geometry": g}


class Tools(unittest.TestCase):
    def test_a_tool_takes_the_number_it_is_given(self):
        entry = tool_entry("FlatEndmill")
        self.assertEqual(operations.fusion_tool("0123456789abcdef", entry, 3)["post-process"], {"number": 3})

    def test_a_radius_mill_is_ground_to_its_rounding_radius(self):
        entry = tool_entry("CornerRoundingMill", diameter=8.0, bottom_diameter=4.0, rounding_radius=2.0)
        self.assertEqual(operations.fusion_tool("0123456789abcdef", entry, 1)["geometry"]["RE"], 2.0)

    def test_a_thread_mill_states_its_teeth_form_and_tip(self):
        flat = tool_entry(
            "ThreadMill", thread={"pitch": 1.0, "profile_deg": 60.0, "taper_deg": 0.0}, number_of_teeth=4,
            thread_tip={"kind": "Flat", "width": 0.1},
        )
        g = operations.fusion_tool("0123456789abcdef", flat, 1)["geometry"]
        self.assertEqual(
            {k: g[k] for k in ("NT", "TP", "thread-profile-angle", "thread-tip-type", "thread-tip-width")},
            {"NT": 4, "TP": 1.0, "thread-profile-angle": 60.0, "thread-tip-type": "flat", "thread-tip-width": 0.1},
        )
        round_ = dict(flat, geometry=dict(flat["geometry"], thread_tip={"kind": "Round", "radius": 0.05}))
        g = operations.fusion_tool("0123456789abcdef", round_, 1)["geometry"]
        self.assertEqual((g["thread-tip-type"], g["thread-tip-radius"]), ("round", 0.05))
        self.assertNotIn("thread-tip-width", g)

    def test_a_left_hand_tap_turns_the_other_way(self):
        thread = {"pitch": 1.0, "profile_deg": 60.0, "taper_deg": 0.0}
        tap = tool_entry("CuttingTap", thread=dict(thread, handedness="Left"))
        tool = operations.fusion_tool("0123456789abcdef", tap, 1)
        self.assertEqual((tool["type"], tool["geometry"]["HAND"]), ("tap left hand", False))
        right = operations.fusion_tool("0123456789abcdef", dict(tap, geometry=dict(tap["geometry"], thread=dict(thread, handedness="Right"))), 1)
        self.assertEqual((right["type"], right["geometry"]["HAND"]), ("tap right hand", True))


class TextTest(unittest.TestCase):
    def test_text_escapes_what_ends_a_fusion_string(self):
        cases = {
            "plain": "'plain'",
            "with 'FlatSynth d7'": r"'with \'FlatSynth d7\''",
            "a\\b": r"'a\\b'",
            "ends\\": r"'ends\\'",
            "": "''",
        }
        for value, expression in cases.items():
            self.assertEqual(operations.text(value), {"expression": expression})


if __name__ == "__main__":
    unittest.main()
