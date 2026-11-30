"""An export's chains drawn into sketches, against Fusion itself, in documents of their own:

    python3 devtools/fusion.py test fusion_tests/test_sketch.py
"""

import math
import unittest

import adsk.fusion

from fusion_tests.support import new_design
from tp_import import fusion

# The fillet radius whose 5.8 µm piece Fusion refused in a scallop boundary of Chronicle4_Mallet.
RADIUS = 0.396875


def arc_on_circle(start_rad, end_rad):
    """Three points of the arc of `RADIUS` about the origin from `start_rad` to `end_rad`, in mm."""
    return [
        [RADIUS * math.cos(t), RADIUS * math.sin(t), 0.0] for t in (start_rad, (start_rad + end_rad) / 2, end_rad)
    ]


class Chains(unittest.TestCase):
    def test_an_arc_fusion_refuses_goes_in_as_its_chord_and_the_chain_runs_on(self):
        design = new_design(self)
        sketch = fusion.Sketcher(design.rootComponent, "chain")
        short_rad = 0.0058 / RADIUS
        short, longer = arc_on_circle(0.0, short_rad), arc_on_circle(short_rad, 1.0)
        curves = sketch.chain([{"arc": short}, {"arc": longer}], closed=False)
        sketch.done()
        line, arc = curves
        self.assertIsInstance(line, adsk.fusion.SketchLine)
        self.assertIsInstance(arc, adsk.fusion.SketchArc)
        self.assertAlmostEqual(line.length * 10, math.dist(short[0], short[2]), places=9)
        # The arc starts where the line ends, one sketch point between them.
        self.assertIn(line.endSketchPoint, [arc.startSketchPoint, arc.endSketchPoint])
        self.assertAlmostEqual(arc.radius * 10, RADIUS, places=9)

    def test_an_arc_fusion_refuses_far_from_its_chord_is_not_drawn_as_one(self):
        design = new_design(self)
        sketch = fusion.Sketcher(design.rootComponent, "chain")
        # Ends in one point, its middle a diameter away: no arc, and no line stands in for it.
        start, mid, _ = arc_on_circle(0.0, math.pi)
        with self.assertRaises(RuntimeError):
            sketch.chain([{"arc": [start, mid, start]}], closed=False)
