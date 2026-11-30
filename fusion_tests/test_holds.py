"""Holds against Fusion itself: two export setups in one Fusion setup, the second's operations in
a tool orientation of its own WCS, each test in a document of its own:

    python3 devtools/fusion.py test fusion_tests/test_holds.py

Lengths are Fusion's cm, but where the export states mm.
"""

import unittest

from fusion_tests.support import box, new_design
from fusion_tests.test_setups import BLOCK_CM, cam, export_of, face_pass, operations_of
from tp_import import fusion

# The block's +X side, from 1 mm off it: the WCS on its bottom edge there, x along the part's y.
SIDE_WCS = {"origin": [40.0, 0.0, 0.0], "x_axis": [0.0, 1.0, 0.0], "z_axis": [1.0, 0.0, 0.0]}
SIDE = {"process": "Milling", "direction": [1.0, 0.0, 0.0], "wcs": SIDE_WCS}


def side_pass():
    pass_ = face_pass(1)
    outline = {"is_closed": True, "z": 0.0, "vertexes": [[0, 0, 0], [30, 0, 0], [30, 20, 0], [0, 20, 0]]}
    pass_["tactic"] = dict(pass_["tactic"], outlines=[outline])
    return pass_


def overrides(op):
    return op.parameters.itemByName("overrideToolView").value.value


class Holds(unittest.TestCase):
    def setUp(self):
        self.design = new_design(self)
        self.body = box(self.design.rootComponent, *BLOCK_CM)
        self.job = export_of(self, self.body, more=[(SIDE, side_pass())])

    def test_a_hold_puts_both_setups_into_one_the_side_in_its_own_tool_orientation(self):
        holds = [{"setups": [0, 1], "direction": [0.0, 0.0, 1.0]}]
        summary = fusion.populate(self.body, self.job, generate=False, holds=holds)
        setups = cam(self.design).setups
        self.assertEqual(setups.count, 1)
        setup = setups.item(0)
        self.assertEqual(setup.name, "1 +Z 3+2")
        self.assertEqual([(s["setup"], s["fusion_setup"], s["hold"]) for s in summary], [
            ("1 +Z", setup.name, 0), ("2 +X", setup.name, 0),
        ])
        # The note a job nothing calculated leaves, then each export setup's face, in order.
        ops = operations_of(setup)
        self.assertEqual([op.strategy for op in ops], ["manual", "face", "face"])
        self.assertEqual([overrides(op) for op in ops[1:]], [False, True])
        [top], [side] = (row["passes"][-1]["operations"] for row in summary)
        self.assertNotIn("note", top)
        self.assertEqual(side["note"], fusion.ORIENTED, side["note"])

    def test_without_holds_each_setup_is_its_own(self):
        summary = fusion.populate(self.body, self.job, generate=False)
        setups = cam(self.design).setups
        self.assertEqual([setups.item(i).name for i in range(setups.count)], ["1 +Z", "2 +X"])
        self.assertEqual([(s["fusion_setup"], s["hold"]) for s in summary], [("1 +Z", None), ("2 +X", None)])
        for i in range(setups.count):
            self.assertEqual([op.strategy for op in operations_of(setups.item(i))], ["manual", "face"])
            self.assertFalse(overrides(operations_of(setups.item(i))[1]))


if __name__ == "__main__":
    unittest.main()
