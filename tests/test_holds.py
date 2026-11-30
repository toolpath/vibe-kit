"""Holds: several export setups in one Fusion setup, each pass in a tool orientation of its own
setup's WCS, without Fusion.

    python3 -m unittest discover tests
"""

import math
import unittest

from tp_import import plan

S = 1 / math.sqrt(5)


def milling(z, x, origin=(0.0, 0.0, 0.0)):
    wcs = {"origin": list(origin), "x_axis": list(x), "z_axis": list(z)}
    return {"process": "Milling", "direction": list(z), "wcs": wcs}


# The pyramid's: from its base, then its four slanted faces.
PYRAMID = [
    milling((0, -1, 0), (1, 0, 0)),
    milling((0, S, 2 * S), (1, 0, 0)),
    milling((-2 * S, S, 0), (S, 2 * S, 0)),
    milling((0, S, -2 * S), (1, 0, 0)),
    milling((2 * S, S, 0), (S, -2 * S, 0)),
]
# A box's, from +Z and from +X.
BOX = [milling((0, 0, 1), (1, 0, 0)), milling((1, 0, 0), (0, 1, 0), (40, 0, 0))]
TURNING = {"process": "Turning", "direction": [0, 0, 1], "wcs": BOX[0]["wcs"]}


class CheckHolds(unittest.TestCase):
    def refused(self, holds, setups=PYRAMID, **kwargs):
        with self.assertRaises(ValueError) as caught:
            plan.check_holds(holds, setups, **kwargs)
        return str(caught.exception)

    def test_holds_naming_milling_setups_once_are_taken(self):
        plan.check_holds(None, PYRAMID)
        holds = [{"setups": [1, 2, 3, 4], "direction": [0, 1, 0]}, {"setups": [0], "direction": None}]
        plan.check_holds(holds, PYRAMID)

    def test_a_setup_the_export_has_not_is_refused(self):
        self.assertIn("setup 5", self.refused([{"setups": [1, 5], "direction": None}]))
        self.assertIn("setup -1", self.refused([{"setups": [-1], "direction": None}]))
        self.assertIn("no setups", self.refused([{"setups": [], "direction": None}]))

    def test_a_setup_in_two_holds_is_refused(self):
        self.assertIn("in hold 0 and in hold 1", self.refused([{"setups": [1, 2]}, {"setups": [3, 2]}]))
        self.assertIn("in hold 0 and in hold 0", self.refused([{"setups": [1, 1]}]))

    def test_a_turning_setup_is_refused(self):
        self.assertIn("turning", self.refused([{"setups": [0, 1]}], [TURNING] + BOX))

    def test_a_direction_not_of_unit_length_is_refused(self):
        self.assertIn("unit length", self.refused([{"setups": [1], "direction": [0, 2, 0]}]))
        self.assertIn("unit length", self.refused([{"setups": [1], "direction": [0, 1]}]))
        plan.check_holds([{"setups": [1], "direction": [0, 1 + 1e-7, 0]}], PYRAMID)

    def test_holds_with_stated_setups_or_cld_are_refused(self):
        self.assertIn("stated", self.refused([{"setups": [1]}], stated=True))
        self.assertIn("cld", self.refused([{"setups": [1]}], cld=True))
        plan.check_holds(None, PYRAMID, stated=True, cld=True)


class HoldFrame(unittest.TestCase):
    def assertFrame(self, frame, origin, x, z):
        for key, wanted in (("origin", origin), ("x_axis", x), ("z_axis", z)):
            for a, e in zip(frame[key], wanted):
                self.assertAlmostEqual(a, e, delta=1e-12, msg=f"{key}: {frame[key]} != {wanted}")

    def test_a_direction_no_setup_shares_takes_the_world_axis_least_along_it(self):
        frame = plan.hold_frame({"setups": [1, 2, 3, 4], "direction": [0, 1, 0]}, PYRAMID)
        self.assertFrame(frame, (0, 0, 0), (1, 0, 0), (0, 1, 0))
        tilted = [0, S, 2 * S]
        frame = plan.hold_frame({"setups": [1], "direction": tilted}, BOX)
        # Least along the world's x, which is square to it already.
        self.assertFrame(frame, (40, 0, 0), (1, 0, 0), tilted)
        frame = plan.hold_frame({"setups": [0], "direction": [S, 2 * S, 0]}, BOX)
        self.assertFrame(frame, (0, 0, 0), (0, 0, 1), (S, 2 * S, 0))
        frame = plan.hold_frame({"setups": [0], "direction": [S, 0, 2 * S]}, BOX)
        # Least along the world's y, square to it already.
        # Least along the world's z.
        self.assertFrame(frame, (0, 0, 0), (0, 1, 0), (S, 0, 2 * S))
        # Not square to it already: made so.
        d = [S, S * 0.5, math.sqrt(1 - 1.25 * S * S)]
        frame = plan.hold_frame({"setups": [0], "direction": d}, BOX)
        self.assertAlmostEqual(plan.dot(frame["x_axis"], d), 0.0, delta=1e-12)
        self.assertAlmostEqual(math.hypot(*frame["x_axis"]), 1.0, delta=1e-12)
        self.assertGreater(frame["x_axis"][1], 0.9)

    def test_a_direction_a_setup_shares_takes_that_setups_x(self):
        frame = plan.hold_frame({"setups": [0, 1], "direction": [1, 0, 0]}, BOX)
        # The first setup's origin, the second's axes.
        self.assertFrame(frame, (0, 0, 0), (0, 1, 0), (1, 0, 0))

    def test_no_direction_takes_the_first_setups_wcs(self):
        frame = plan.hold_frame({"setups": [1, 0], "direction": None}, BOX)
        self.assertFrame(frame, (40, 0, 0), (0, 1, 0), (1, 0, 0))


class FusionSetups(unittest.TestCase):
    def test_without_holds_each_milling_setup_is_its_own(self):
        out = plan.fusion_setups([TURNING] + BOX, None)
        self.assertEqual([s["members"] for s in out], [[1], [2]])
        self.assertTrue(all(s["name"] is None and s["wcs"] is None and s["hold"] is None for s in out))
        self.assertEqual([s["oriented"] for s in out], [[], []])

    def test_the_pyramids_slanted_faces_go_into_one_setup_from_its_base(self):
        out = plan.fusion_setups(PYRAMID, [{"setups": [1, 2, 3, 4], "direction": [0, 1, 0]}])
        self.assertEqual([s["members"] for s in out], [[0], [1, 2, 3, 4]])
        self.assertEqual([s["name"] for s in out], [None, "2 +Y 3+2"])
        self.assertEqual([s["hold"] for s in out], [None, 0])
        self.assertEqual(out[1]["oriented"], [1, 2, 3, 4])
        self.assertEqual(out[1]["wcs"]["z_axis"], [0, 1, 0])

    def test_setups_stand_in_the_order_of_their_first_members(self):
        holds = [{"setups": [3, 1], "direction": None}, {"setups": [2], "direction": None}]
        out = plan.fusion_setups(PYRAMID, holds)
        self.assertEqual([s["members"] for s in out], [[0], [2], [3, 1], [4]])
        self.assertEqual([s["hold"] for s in out], [None, 1, 0, None])
        # A hold of one in its own WCS is its setup as without holds.
        self.assertIsNone(out[1]["name"])
        self.assertEqual(out[2]["name"], "3 [0.000, 0.447, -0.894] 3+2")

    def test_only_members_off_the_setups_frame_get_a_tool_orientation(self):
        [setup] = plan.fusion_setups(BOX, [{"setups": [0, 1], "direction": [0, 0, 1]}])
        self.assertEqual((setup["name"], setup["oriented"]), ("1 +Z 3+2", [1]))
        # Along the setup's axes, but from another origin, its heights would read off.
        moved = [BOX[0], milling((0, 0, 1), (1, 0, 0), (0, 0, 5))]
        [setup] = plan.fusion_setups(moved, [{"setups": [0, 1]}])
        self.assertEqual(setup["oriented"], [1])
        same = [BOX[0], milling((0, 0, 1), (1, 0, 0))]
        [setup] = plan.fusion_setups(same, [{"setups": [0, 1]}])
        self.assertEqual((setup["name"], setup["oriented"]), ("1 +Z 3+2", []))

    def test_a_hold_of_one_turned_to_another_direction_is_oriented(self):
        [_, setup] = plan.fusion_setups(BOX, [{"setups": [1], "direction": [0, 0, 1]}])
        self.assertEqual((setup["name"], setup["oriented"]), ("2 +Z 3+2", [1]))


if __name__ == "__main__":
    unittest.main()
