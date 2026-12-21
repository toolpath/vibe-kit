"""How `devtools/compare.py` holds Fusion's motion against a pass's own."""

import math
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "devtools"))
try:
    # A scipy built against another numpy raises ValueError. The README's `.venv` holds both.
    import numpy  # noqa: E402, F401
    import scipy.spatial  # noqa: E402, F401
except (ImportError, ValueError) as e:
    raise unittest.SkipTest(f"needs numpy and scipy: {e}")
import compare  # noqa: E402

FLAT = {"origin": [0.0, 0.0, 0.0], "x_axis": [1.0, 0.0, 0.0], "z_axis": [0.0, 0.0, 1.0]}


def length(stretches):
    return compare.sample(stretches)[1]


class AtOrBelow(unittest.TestCase):
    def test_a_move_crossing_the_top_is_cut_where_it_crosses(self):
        stretches = compare.at_or_below([[[0, 0, 10], [0, 0, -2]]], FLAT, 0.0)
        self.assertEqual(len(stretches), 1)
        self.assertAlmostEqual(stretches[0][0][2], compare.TOP_TOL_MM)
        self.assertAlmostEqual(stretches[0][-1][2], -2.0)

    def test_a_run_leaving_and_coming_back_makes_two_stretches(self):
        run = [[0, 0, -1], [5, 0, -1], [5, 0, 3], [9, 0, 3], [9, 0, -1], [12, 0, -1]]
        stretches = compare.at_or_below([run], FLAT, 0.0)
        self.assertEqual(len(stretches), 2)
        self.assertAlmostEqual(stretches[0][0][0], 0.0)
        self.assertAlmostEqual(stretches[0][-1][0], 5.0)
        self.assertAlmostEqual(stretches[1][0][0], 9.0)
        self.assertAlmostEqual(stretches[1][-1][0], 12.0)

    def test_a_level_on_the_top_stays_though_the_post_rounds_it_up(self):
        # A level at −6.1214 posts as Z−6.121.
        stretches = compare.at_or_below([[[0, 0, -6.121], [5, 0, -6.121]]], FLAT, -6.1214)
        self.assertAlmostEqual(length(stretches), 5.0)

    def test_a_tilted_setup_measures_height_along_its_own_axis(self):
        s = math.sqrt(0.5)
        wcs = {"origin": [0.0, 0.0, 10.0], "x_axis": [s, 0.0, -s], "z_axis": [s, 0.0, s]}
        # 3 along the axis over the origin is above a top of 1, −1 along it below.
        over = [3 * s, 0.0, 10 + 3 * s]
        under = [-s, 0.0, 10 - s]
        stretches = compare.at_or_below([[over, under]], wcs, 1.0)
        self.assertAlmostEqual(length(stretches), 2.0 + compare.TOP_TOL_MM, places=6)

    def test_degenerate_runs(self):
        self.assertEqual(compare.at_or_below([], FLAT, 0.0), [])
        self.assertEqual(compare.at_or_below([[]], FLAT, 0.0), [])
        self.assertEqual(compare.at_or_below([[[0, 0, -1]]], FLAT, 0.0), [])
        self.assertEqual(compare.at_or_below([[[0, 0, 5], [9, 0, 5]]], FLAT, 0.0), [])
        # A move that stands still counts for nothing, above the top or below it.
        self.assertEqual(compare.at_or_below([[[0, 0, 5], [0, 0, 5]]], FLAT, 0.0), [])
        self.assertAlmostEqual(length(compare.at_or_below([[[0, 0, -1], [0, 0, -1]]], FLAT, 0.0)), 0.0)


class OursColumn(unittest.TestCase):
    def test_a_split_pass_states_its_length_once(self):
        self.assertEqual(
            [compare.ours_column(row, 13.4) for row in range(3)],
            ["13", "", ""],
        )
        self.assertEqual(compare.ours_column(0, 0.0), "0")


class HeldAlike(unittest.TestCase):
    """A wall both systems feed the same way, from the clearance plane to its level and back."""

    NC = """
    G00 X10 Y0
    G43 Z22.098 H30
    G01 Z-34.745 F437
    X20
    G01 Z22.098
    """

    def op(self):
        section = lambda kind, points: {"kind": kind, "rapid": False, "points": points}
        return {
            "z_range": [-34.745, -33.5],
            "toolpath": [
                section("Approach", [[10.0, 0.0, 22.098], [10.0, 0.0, -34.745]]),
                section("Cutting", [[10.0, 0.0, -34.745], [20.0, 0.0, -34.745]]),
                section("Retract", [[20.0, 0.0, -34.745], [20.0, 0.0, 22.098]]),
                {"kind": "ConnectionClearanceArea", "rapid": True, "points": [[20.0, 0.0, 22.098], [0.0, 0.0, 22.098]]},
            ],
        }

    def test_the_same_motion_reads_the_same_length_and_no_stray(self):
        op = self.op()
        ours, ours_len = compare.sample(compare.at_or_below(compare.ours_fed(op), FLAT, op["z_range"][1]))
        runs = compare.to_pcs(compare.parse_gcode(self.NC), FLAT)
        fusion, fusion_len = compare.sample(compare.at_or_below(runs, FLAT, op["z_range"][1]))
        # The cut, and the band's height fed down and back up.
        expected = 10.0 + 2 * (1.245 + compare.TOP_TOL_MM)
        self.assertAlmostEqual(ours_len, expected, places=6)
        self.assertAlmostEqual(fusion_len, expected, places=6)
        self.assertAlmostEqual(compare.stray(fusion, ours)[1], 0.0, places=6)
        self.assertAlmostEqual(compare.stray(ours, fusion)[1], 0.0, places=6)

    def test_a_tilted_work_planes_origin_is_no_move(self):
        # As Fusion's FANUC post states a tool orientation of its own, after a fed retract.
        nc = ("G68.2 X0. Y0. Z0. I90. J90. K-90.\nG53.1\nG00 X5. Y5.\nG43 Z50. H03\nG01 Z2. F500.\nX9.\nZ50.\n"
              "G69\nG68.2 X0. Y0. Z0. I0. J0. K0.\nG53.1\n")
        self.assertEqual(compare.parse_gcode(nc), [[[5.0, 5.0, 50.0], [5.0, 5.0, 2.0], [9.0, 5.0, 2.0], [9.0, 5.0, 50.0]]])

    def test_a_rapid_link_stays_out_though_it_runs_within_the_band(self):
        op = self.op()
        op["toolpath"].append(
            {"kind": "ConnectionClearanceArea", "rapid": True, "points": [[0.0, 0.0, -34.7], [9.0, 0.0, -34.7]]}
        )
        self.assertEqual(compare.ours_fed(op), compare.ours_fed(self.op()))


if __name__ == "__main__":
    unittest.main()
