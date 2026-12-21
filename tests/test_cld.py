"""The Autodesk CLD text a pass's toolpath is imported through.

    python3 -m unittest discover tests
"""

import unittest

from tp_import import cld

# Tool axis along part -y, x along part x: part (x, y, z) is WCS (x - 10, z, -y).
WCS = {"origin": [10, 0, 0], "z_axis": [0, -1, 0], "x_axis": [1, 0, 0]}


def run(points, kind="Cutting", rapid=False, feed_rate=1000.0):
    return {"kind": kind, "rapid": rapid, "feed_rate": feed_rate, "slowest_feed_rate": feed_rate, "points": points}


def spec(runs):
    return {
        "tool_name": "flat 6",
        "tool_kind": "FlatEndmill",
        "feeds": {"spindle_rpm": 8000.0, "cutting_feed_rate": 900.0},
        "toolpath": runs,
        "frame": WCS,
    }


def moves(text):
    """Each MOVEMENT with the points it states."""
    out = []
    for line in text.splitlines():
        if line.startswith("MOVEMENT "):
            out.append((line.split()[1], []))
        elif line.startswith("LINE TO("):
            out[-1][1].append([float(c) for c in line[len("LINE TO(") : -1].split(",")])
    return out


class Write(unittest.TestCase):
    def test_runs_become_movements_in_the_wcs(self):
        p = spec(
            [
                run([[10, -50, 0], [10, -5, 0]], kind="Approach", rapid=True),
                run([[10, -5, 0], [10, 0, 0]], kind="Approach"),
                run([[10, 0, 0], [20, 0, 0], [20, 0, 5]]),
                run([[20, 0, 5], [20, -50, 5]], kind="Retract", rapid=True),
            ]
        )
        text = cld.write("1 Pass (MW)", p, WCS)
        self.assertEqual(
            moves(text),
            [
                ("RAPID", [[0, 0, 50], [0, 0, 5]]),
                ("PLUNGE", [[0, 0, 0]]),
                ("CUTTING", [[10, 0, 0], [10, 5, 0]]),
                ("RAPID", [[10, 5, 50]]),
            ],
        )
        self.assertIn('OPERATION NAME="1 Pass (MW)"', text)
        self.assertIn("WORKPLANE X_AXIS(1.000000,0.000000,0.000000) Z_AXIS(0.000000,-1.000000,0.000000) "
                      "ORIGIN(10.000000,0.000000,0.000000)", text)
        self.assertTrue(text.startswith("FILE TYPE=AutodeskCLD, VERSION=1.0\n"))
        self.assertTrue(text.endswith("OPERATION END\n"))

    def test_a_single_run_states_its_start(self):
        text = cld.write("p", spec([run([[10, 0, 0], [11, 0, 0]])]), WCS)
        self.assertEqual(moves(text), [("CUTTING", [[0, 0, 0], [1, 0, 0]])])

    def test_connections_and_fed_retracts_are_transitions(self):
        p = spec(
            [
                run([[0, 0, 0], [1, 0, 0]]),
                run([[1, 0, 0], [1, 0, 1]], kind="ConnectionNotClearanceArea"),
                run([[1, 0, 1], [2, 0, 1]], kind="ConnectionClearanceArea"),
                run([[2, 0, 1], [2, 0, 2]], kind="Retract"),
            ]
        )
        self.assertEqual(
            [m for m, _ in moves(cld.write("p", p, WCS))],
            ["CUTTING", "LINK_TRANSITION", "LINK_TRANSITION", "LINK_TRANSITION"],
        )


class Feeds(unittest.TestCase):
    def test_each_movement_posts_its_fastest_feed(self):
        runs = [
            run([[0, 0, 0], [0, 0, 1]], kind="Approach", feed_rate=300.0),
            run([[0, 0, 0], [1, 0, 0]], feed_rate=800.0),
            run([[1, 0, 0], [2, 0, 0]], feed_rate=1200.0),
            run([[2, 0, 0], [2, 0, 9]], kind="Retract", rapid=True, feed_rate=0.0),
        ]
        rates, varied = cld.feeds(spec(runs))
        self.assertEqual(rates, {"PLUNGE": 300.0, "CUTTING": 1200.0})
        self.assertEqual(varied, ["CUTTING"])

    def test_a_feed_varying_inside_one_run_is_reported(self):
        slowed = dict(run([[0, 0, 0], [1, 0, 0], [2, 0, 0]], feed_rate=1000.0), slowest_feed_rate=100.0)
        rates, varied = cld.feeds(spec([slowed]))
        self.assertEqual((rates, varied), ({"CUTTING": 1000.0}, ["CUTTING"]))

    def test_an_inch_tools_quotes_do_not_end_its_description(self):
        p = dict(spec([run([[0, 0, 0], [1, 0, 0]])]), tool_name='1" indexable drill')
        [line] = [l for l in cld.write("1 Drill", p, WCS).splitlines() if l.startswith("TOOL ")]
        self.assertTrue(line.startswith('TOOL DESCRIPTION="1\'\' indexable drill", '), line)

    def test_feeds_within_tolerance_count_as_one(self):
        runs = [run([[0, 0, 0], [1, 0, 0]], feed_rate=1000.0), run([[1, 0, 0], [2, 0, 0]], feed_rate=1000.2)]
        self.assertEqual(cld.feeds(spec(runs))[1], [])

    def test_parameters_fill_missing_movements_with_the_cutting_feed(self):
        runs = [
            run([[0, 0, 0], [0, 0, 1]], kind="Approach", feed_rate=300.0),
            run([[0, 0, 0], [1, 0, 0]], feed_rate=1200.0),
        ]
        self.assertEqual(
            cld.feed_parameters(spec(runs)),
            {
                "tool_spindleSpeed": "8000.0 rpm",
                "tool_rampSpindleSpeed": "8000.0 rpm",
                "tool_feedPlunge": "300.0 mm/min",
                "tool_feedEntry": "1200.0 mm/min",
                "tool_feedCutting": "1200.0 mm/min",
                "tool_feedExit": "1200.0 mm/min",
                "tool_feedTransition": "1200.0 mm/min",
            },
        )

    def test_a_drills_fed_runs_all_post_as_plunges(self):
        # Fusion's drill enables only the plunge feed; a cutting move would post at F0.
        runs = [
            run([[0, 0, 5], [0, 0, 1]], kind="Approach", rapid=True),
            run([[0, 0, 1], [0, 0, 0]], kind="Approach", feed_rate=336.0),
            run([[0, 0, 0], [0, 0, -4]], feed_rate=336.0),
            run([[0, 0, -4], [0, 0, 5]], kind="Retract", rapid=True),
        ]
        p = dict(spec(runs), tool_kind="DrillBit")
        self.assertEqual([m for m, _ in moves(cld.write("p", p, WCS))], ["RAPID", "PLUNGE", "PLUNGE", "RAPID"])
        self.assertEqual(cld.feed_parameters(p)["tool_feedPlunge"], "336.0 mm/min")

    def test_a_tap_is_refused_and_a_drill_is_not(self):
        runs = [run([[0, 0, 1], [0, 0, -6]], feed_rate=300.0)]
        self.assertIn("tapping cycle", cld.refusal(dict(spec(runs), tool_kind="CuttingTap"), WCS))
        self.assertIn("tapping cycle", cld.refusal(dict(spec(runs), tool_kind="FormingTap"), WCS))
        self.assertIsNone(cld.refusal(dict(spec(runs), tool_kind="DrillBit"), WCS))

    def test_a_pass_in_a_frame_of_its_own_is_refused(self):
        # Tilted to part +X, or along the setup's axis from another origin: each takes a tool
        # orientation, and Fusion was never seen to place its import.
        side = {"origin": [40, 0, 0], "x_axis": [0, 1, 0], "z_axis": [1, 0, 0]}
        runs = [run([[0, 0, 1], [0, 0, -6]])]
        for frame in (side, dict(WCS, origin=[0, 0, 0])):
            self.assertEqual(cld.refusal(dict(spec(runs), frame=frame), WCS),
                             "CLD import is not available for a pass with a tool orientation")
        self.assertIsNone(cld.refusal(spec(runs), WCS))

    def test_a_pass_without_cutting_runs_takes_the_specs_feed(self):
        runs = [run([[0, 0, 0], [0, 0, 1]], kind="Approach", feed_rate=300.0)]
        self.assertEqual(cld.feed_parameters(spec(runs))["tool_feedCutting"], "900.0 mm/min")


if __name__ == "__main__":
    unittest.main()
