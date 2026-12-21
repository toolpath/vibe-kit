"""A 3+2 setup against Fusion itself: one export setup whose second pass is tilted to a tool frame
of its own, made as one Fusion setup with that pass's operation in a tool orientation of the frame,
each test in a document of its own:

    python3 devtools/fusion.py test fusion_tests/test_tool_frames.py

Lengths are Fusion's cm, but where the export states mm.
"""

import unittest

from fusion_tests.support import box, new_design
from fusion_tests.test_setups import BLOCK_CM, cam, export_of, face_pass, operations_of
from tp_import import fusion

# The block's +X side: the frame on its bottom edge there, x along the part's y, y the part's z.
SIDE = {"origin": [40.0, 0.0, 0.0], "x_axis": [0.0, 1.0, 0.0], "z_axis": [1.0, 0.0, 0.0]}


def side_pass():
    """A face of the block's +X side from 1 mm off it, in SIDE's frame."""
    pass_ = face_pass(1)
    outline = {"is_closed": True, "z": 0.0, "vertexes": [[0, 0, 0], [30, 0, 0], [30, 20, 0], [0, 20, 0]]}
    pass_["tactic"] = dict(pass_["tactic"], outlines=[outline])
    return pass_


# Along the setup's +Z, 5 mm up it and turned 90°: x the part's y, y the part's -x.
RAISED = {"origin": [0.0, 0.0, 5.0], "x_axis": [0.0, 1.0, 0.0], "z_axis": [0.0, 0.0, 1.0]}


def raised_pass():
    """The block's top faced as `face_pass` does, stated in RAISED's frame."""
    pass_ = face_pass(0)
    pass_["heights"] = {"top": 16.0, "bottom": 15.0, "clearance": 21.0, "feed_distance": 0.5}
    outline = {"is_closed": True, "z": 15.0, "vertexes": [[0, 0, 0], [30, 0, 0], [30, -40, 0], [0, -40, 0]]}
    pass_["tactic"] = dict(pass_["tactic"], outlines=[outline])
    return pass_


def overrides(op):
    return op.parameters.itemByName("overrideToolView").value.value


class ToolFrames(unittest.TestCase):
    def setUp(self):
        self.design = new_design(self)
        self.body = box(self.design.rootComponent, *BLOCK_CM)

    def test_a_tilted_pass_is_in_its_setup_in_a_tool_orientation_of_its_frame(self):
        job = export_of(self, self.body, tilted=[(SIDE, side_pass())])
        summary = fusion.populate(self.body, job, generate=False)
        setups = cam(self.design).setups
        self.assertEqual(setups.count, 1)
        setup = setups.item(0)
        self.assertEqual([(s["setup"], s["fusion_setup"]) for s in summary], [("1 +Z", setup.name)])
        # The note a job nothing calculated leaves, then the top's face and the side's.
        ops = operations_of(setup)
        self.assertEqual([op.strategy for op in ops], ["manual", "face", "face"])
        self.assertEqual([overrides(op) for op in ops[1:]], [False, True])
        top, side = summary[0]["passes"][-2:]
        self.assertEqual((top.get("tool_direction"), side["tool_direction"]), (None, "+X"))
        self.assertNotIn("note", top["operations"][0])
        self.assertEqual(side["operations"][0]["note"], fusion.ORIENTED, side["operations"][0]["note"])

    def test_a_frame_along_the_setups_axis_but_not_its_wcs_takes_a_tool_orientation_too(self):
        job = export_of(self, self.body, tilted=[(RAISED, raised_pass())])
        summary = fusion.populate(self.body, job, generate=False)
        ops = operations_of(cam(self.design).setups.item(0))
        self.assertEqual([overrides(op) for op in ops[1:]], [False, True])
        self.assertEqual(summary[0]["passes"][-1]["tool_direction"], "+Z")

    def test_a_3_axis_export_is_oriented_nowhere(self):
        job = export_of(self, self.body, from_below=True)
        summary = fusion.populate(self.body, job, generate=False)
        setups = cam(self.design).setups
        self.assertEqual([setups.item(i).name for i in range(setups.count)], ["1 +Z", "2 −Z"])
        self.assertEqual([s["fusion_setup"] for s in summary], ["1 +Z", "2 −Z"])
        for i in range(setups.count):
            ops = operations_of(setups.item(i))
            self.assertEqual([op.strategy for op in ops], ["manual", "face"])
            self.assertFalse(overrides(ops[1]))


if __name__ == "__main__":
    unittest.main()
