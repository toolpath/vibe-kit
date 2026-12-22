"""What Fusion will not make of one operation costs that operation alone, against Fusion itself:
a note in its place says why, and the rest of the job is made, each test in documents of its own:

    python3 devtools/fusion.py test fusion_tests/test_not_made.py
"""

import unittest
from unittest import mock

import adsk.cam

from fusion_tests.support import box, new_design
from fusion_tests.test_setups import BLOCK_CM, FACE_MILL, cam, export_of, operations_of
from tp_import import fusion, operations

# Ends in one point, its middle 2 mm off: Fusion draws no arc of it, nor does a line stand in.
REFUSED_ARC = {"closed": False, "pieces": [{"arc": [[0.0, 0.0, 20.0], [2.0, 0.0, 20.0], [0.0, 0.0, 20.0]]}]}


class NotMade(unittest.TestCase):
    def imported(self, change):
        """The block faced from above and from below, `change(op)` done to the face from above:
        the summary, and the operations of each setup by name."""
        design = new_design(self)
        body = box(design.rootComponent, *BLOCK_CM)
        job = export_of(self, body, from_below=True)
        translate = operations.translate

        def changed(spec, wcs, **kwargs):
            ops = translate(spec, wcs, **kwargs)
            if wcs["z_axis"] == [0.0, 0.0, 1.0]:
                change(ops[0])
            return ops

        with mock.patch.object(operations, "translate", changed):
            summary = fusion.populate(body, job, generate=False)
        setups = cam(design).setups
        names = [[op.name for op in operations_of(setups.item(i))] for i in range(setups.count)]
        return summary, names, design

    def assertNotMade(self, summary, names, reason):
        above, below = summary
        [row] = above["passes"]
        [noted] = row["operations"]
        self.assertEqual(noted["note"], f"{row['name']} was not made in Fusion: {reason}")
        self.assertEqual(names, [[f"{row['name']} (note)"], [below["passes"][0]["name"]]])

    def test_a_selection_fusion_will_not_draw_leaves_a_note_and_none_of_its_sketches(self):
        def refused(op):
            op.selection = {"param": "stockContours", "kind": "curves", "chains": [REFUSED_ARC]}

        summary, names, design = self.imported(refused)
        self.assertNotMade(summary, names, "3 : Some input argument is invalid.")
        name = summary[0]["passes"][0]["name"]
        sketches = [s.name for o in design.rootComponent.allOccurrences for s in o.component.sketches]
        self.assertNotIn(f"{name} 1", sketches)

    def test_a_parameter_fusion_lacks_leaves_a_note_in_the_operations_place(self):
        summary, names, _ = self.imported(lambda op: op.parameters.update(tp_no_such_parameter=1))
        self.assertNotMade(summary, names, "no parameter 'tp_no_such_parameter'")

    def test_an_operation_fusion_made_then_refused_goes_and_leaves_a_note(self):
        summary, names, _ = self.imported(lambda op: op.after_selection.update(tp_no_such_parameter=1))
        self.assertNotMade(summary, names, "no parameter 'tp_no_such_parameter'")

    def test_a_tool_fusion_refuses_leaves_a_note_for_each_pass_cutting_with_it(self):
        refused = mock.patch.object(
            adsk.cam.Tool, "createFromJson", side_effect=RuntimeError("3 : Some input argument is invalid.")
        )
        with refused:
            summary, names, _ = self.imported(lambda op: None)
        for setup in summary:
            [row] = setup["passes"]
            self.assertEqual(
                [op["note"] for op in row["operations"]],
                [f"{row['name']} has no Fusion operation: no Fusion tool for {FACE_MILL['name']!r}"],
            )
        self.assertEqual(names, [[f"{s['passes'][0]['name']} (note)"] for s in summary])
