"""A shop's tool library in an import, against Fusion itself: a tool the library holds is made as
the library states it, in documents of its own:

    python3 devtools/fusion.py test fusion_tests/test_tool_library.py
"""

import json
import unittest

import adsk.cam

from fusion_tests.support import box, new_design
from fusion_tests.test_setups import BLOCK_CM, FACE_MILL, cam, export_of, operations_of
from tp_import import fusion, operations


class LibraryTools(unittest.TestCase):
    def test_a_library_tool_is_made_as_its_library_states_it(self):
        design = new_design(self)
        body = box(design.rootComponent, *BLOCK_CM)
        job = export_of(self, body)
        # The face mill as a shop's library holds it: numbered, described and preset its own way.
        tool = adsk.cam.Tool.createFromJson(json.dumps(operations.fusion_tool("fm", FACE_MILL, 1)))
        tool.parameters.itemByName("tool_number").value.value = 17
        tool.parameters.itemByName("tool_description").value.value = "Shop face mill"
        tool.presets.add().name = "Shop roughing"
        fusion.populate(body, job, generate=False, library_tools={"fm": json.loads(tool.toJson())})
        [face] = [op for op in operations_of(cam(design).setups.item(0)) if op.strategy == "face"]
        made = face.tool
        self.assertEqual(made.parameters.itemByName("tool_number").value.value, 17)
        self.assertEqual(made.parameters.itemByName("tool_description").value.value, "Shop face mill")
        # The pass runs at the feeds the plan priced, beside the library's own preset.
        self.assertEqual([made.presets.item(i).name for i in range(made.presets.count)][-2:], ["Shop roughing", "tp-rs"])
        self.assertEqual(face.parameters.itemByName("tool_spindleSpeed").value.value, 5000.0)
