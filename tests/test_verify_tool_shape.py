"""Tool profiles of revolution and their signed distances, at points checkable by hand."""

import math
import unittest

import numpy as np

from verify.tool_shape import NotChecked, tool_shape


def tool(kind, **geometry):
    g = {"diameter": 10.0, "flute_length": 20.0, "shaft": []}
    g.update(geometry)
    return tool_shape({"kind": kind, "name": kind, "geometry": g})


def distance(shape, r, h, shank=False):
    return float(shape.distance(np.array([r], float), np.array([h], float), shank=shank)[0])


class Distances(unittest.TestCase):
    def assertDistance(self, shape, r, h, expected, shank=False):
        self.assertAlmostEqual(distance(shape, r, h, shank), expected, places=6, msg=f"({r}, {h})")

    def test_flat(self):
        flat = tool("FlatEndmill")
        self.assertDistance(flat, 0, -1, 1)
        self.assertDistance(flat, 6, 5, 1)
        self.assertDistance(flat, 4, 5, -1)
        self.assertDistance(flat, 0, 5, -5)
        # The axis is no surface: a point beside it is as deep as its nearest flank.
        self.assertDistance(flat, 0.1, 10, -4.9)
        self.assertDistance(flat, 5, 0, 0)

    def test_face_mill_is_flat(self):
        self.assertDistance(tool("FaceEndmill", diameter=50.0, flute_length=12.7), 26, 1, 1)

    def test_bull_nose(self):
        bull = tool("RadiusEndmill", corner_radius=2.0)
        self.assertDistance(bull, 5, 0, math.sqrt(8) - 2)
        self.assertDistance(bull, 3, -1, 1)
        self.assertDistance(bull, 6, 5, 1)
        self.assertDistance(bull, 3, 1, -1)

    def test_ball(self):
        ball = tool("BallEndmill", corner_radius=5.0)
        self.assertDistance(ball, 0, -1, 1)
        self.assertDistance(ball, 5, 0, math.sqrt(50) - 5)
        self.assertDistance(ball, 0, 5, -5)
        self.assertDistance(ball, 6, 10, 1)

    def test_chamfer(self):
        chamfer = tool("ChamferEndmill", full_cone_deg=90.0, bottom_diameter=0.0, flute_length=5.0)
        self.assertDistance(chamfer, 5, 0, 5 / math.sqrt(2))
        self.assertDistance(chamfer, 1, 3, -math.sqrt(2))
        self.assertDistance(chamfer, 0, -1, 1)
        # A tip flat 2 wide.
        tipped = tool("ChamferEndmill", full_cone_deg=90.0, bottom_diameter=2.0, flute_length=4.0)
        self.assertDistance(tipped, 0.5, -1, 1)

    def test_drill(self):
        drill = tool("DrillBit", diameter=4.0, full_cone_deg=140.0, flute_length=30.0)
        self.assertDistance(drill, 0, -1, 1)
        rise = 2 / math.tan(math.radians(70))
        self.assertDistance(drill, 3, 10, 1)
        self.assertDistance(drill, 2, rise, 0)

    def test_keyseat_and_its_shank(self):
        keyseat = tool(
            "KeyseatCutter", diameter=20.0, flute_length=3.0,
            shaft=[{"bottom_diameter": 8.0, "top_diameter": 8.0, "thickness": 10.0}],
        )
        self.assertDistance(keyseat, 5, 5, 2)
        self.assertDistance(keyseat, 11, 1.5, 1)
        self.assertDistance(keyseat, 5, 5, 1, shank=True)
        self.assertDistance(keyseat, 3, 5, -1, shank=True)
        self.assertAlmostEqual(keyseat.radius, 10.0)
        self.assertAlmostEqual(keyseat.length, 13.0)

    def test_keyseat_rounded_both_edges(self):
        keyseat = tool("KeyseatCutter", diameter=20.0, flute_length=3.0, corner_radius=0.5)
        corner = math.sqrt(0.5) - 0.5
        self.assertDistance(keyseat, 10, 0, corner)
        self.assertDistance(keyseat, 10, 3, corner)

    def test_dovetail(self):
        dovetail = tool("DovetailCutter", diameter=20.0, flute_length=5.0, taper_deg=45.0)
        self.assertDistance(dovetail, 12, 0, 2)
        # Its flank is the line r + h = 10.
        self.assertDistance(dovetail, 6, 5, 1 / math.sqrt(2))

    def test_corner_rounding(self):
        rounding = tool("CornerRoundingMill", diameter=10.0, bottom_diameter=4.0, rounding_radius=3.0)
        self.assertDistance(rounding, 1, 1, -1)
        self.assertGreater(distance(rounding, 4.5, 0.2), 0)

    def test_threads_and_unknown_kinds_are_not_checked(self):
        for kind in ("CuttingTap", "ThreadMill", "Saw"):
            with self.assertRaises(NotChecked):
                tool(kind)


if __name__ == "__main__":
    unittest.main()
