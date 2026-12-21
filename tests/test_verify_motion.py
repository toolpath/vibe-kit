"""Reading tool motion: a tiny tp-rs export round trip, and posted G-code into part coordinates."""

import json
import math
import os
import tempfile
import unittest
import zipfile

import numpy as np

from verify import motion

COLUMNS = lambda n: [  # noqa: E731
    {"name": "points", "type": "f64", "width": 3, "count": n},
    {"name": "feed_rate", "type": "f64", "width": 1, "count": n},
    {"name": "rapid", "type": "u32", "width": 1, "count": n},
]


def write_export(folder, points, feed, rapid, sections, z_axis):
    """A one-setup export with one action holding `points`, and one without a toolpath."""
    os.makedirs(os.path.join(folder, "toolpaths"))
    with open(os.path.join(folder, "toolpaths", "0.bin"), "wb") as f:
        f.write(np.asarray(points, "<f8").tobytes())
        f.write(np.asarray(feed, "<f8").tobytes())
        f.write(np.asarray(rapid, "<u4").tobytes())
    action = {"setup": 0, "intent": "Rough", "tool": "t", "radial_stock_to_leave": 0.2, "axial_stock_to_leave": 0.1}
    job = {
        "setups": [{"direction": z_axis, "process": "Milling", "wcs": {"origin": [0, 0, 0], "x_axis": [1, 0, 0], "z_axis": z_axis}}],
        "tools": {"t": {"kind": "FlatEndmill", "name": "t", "geometry": {}}},
        "actions": [
            dict(action, tolerance=0.01, toolpath={"file": "toolpaths/0.bin", "columns": COLUMNS(len(points)), "sections": sections}),
            dict(action, intent="Finish", toolpath={"file": "toolpaths/1.bin", "columns": COLUMNS(0), "sections": []}),
        ],
    }
    with open(os.path.join(folder, "job.json"), "w") as f:
        json.dump(job, f)


class TpRsMotion(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = os.path.join(self.tmp.name, "cam-export")
        self.points = [[0, 0, 10], [0, 0, 1], [0, 0, 0], [5, 0, 0], [5, 0, 10]]
        sections = [
            {"kind": "Approach", "points": [0, 3]},
            {"kind": "Cutting", "points": [2, 4]},
            {"kind": "Retract", "points": [3, 5]},
        ]
        s = math.sqrt(0.5)
        write_export(self.folder, self.points, [0, 500, 400, 800, 0], [0, 1, 0, 0, 1], sections, [-s, s, 0])

    def tearDown(self):
        self.tmp.cleanup()

    def check(self, path):
        ops = motion.tp_rs_motion(path)
        self.assertEqual([op.name for op in ops], ["0 Rough", "1 Finish"])
        op = ops[0]
        self.assertEqual((op.action, op.setup, op.tool), (0, 0, "t"))
        self.assertEqual((op.radial_stock, op.axial_stock, op.tolerance), (0.2, 0.1, 0.01))
        np.testing.assert_allclose(op.axis, [-math.sqrt(0.5), math.sqrt(0.5), 0])
        self.assertEqual([p.kind for p in op.polylines], ["Approach", "Cutting", "Retract"])
        np.testing.assert_array_equal(op.polylines[0].points, self.points[0:3])
        np.testing.assert_array_equal(op.polylines[1].points, self.points[2:4])
        # The move into a point is rapid where the point's flag is.
        self.assertEqual(op.polylines[0].rapid.tolist(), [True, False])
        self.assertEqual(op.polylines[1].rapid.tolist(), [False])
        self.assertEqual(op.polylines[2].rapid.tolist(), [True])
        self.assertEqual(ops[1].polylines, [])

    def test_unzipped(self):
        self.check(self.folder)

    def test_zipped(self):
        path = os.path.join(self.tmp.name, "cam-export.zip")
        with zipfile.ZipFile(path, "w") as z:
            for name in ("job.json", "toolpaths/0.bin"):
                z.write(os.path.join(self.folder, name), name)
        self.check(path)

    def test_a_tilted_actions_axis_is_its_tool_frames(self):
        # A 3+2 export: the setup along +Z, the first action tilted to its tool frame along -X.
        path = os.path.join(self.folder, "job.json")
        with open(path) as f:
            job = json.load(f)
        side = {"origin": [0, 0, 0], "x_axis": [0, 1, 0], "z_axis": [-1, 0, 0]}
        job["setups"][0]["wcs"]["z_axis"] = [0, 0, 1]
        job["tool_frames"] = [{"direction": [0, 0, 1], "frame": job["setups"][0]["wcs"]},
                              {"direction": [-1, 0, 0], "frame": side}]
        job["actions"][0]["tool_frame"] = 1
        job["actions"][1]["tool_frame"] = 0
        with open(path, "w") as f:
            json.dump(job, f)
        tilted, along = motion.tp_rs_motion(self.folder)
        np.testing.assert_allclose(tilted.axis, [-1, 0, 0])
        np.testing.assert_allclose(along.axis, [0, 0, 1])


class FusionMotion(unittest.TestCase):
    def test_posted_moves_land_in_part_coordinates(self):
        # A setup machining from +X: the WCS's y is z × x = +Z of the part.
        wcs = {"origin": [1.0, 2.0, 3.0], "x_axis": [0.0, 1.0, 0.0], "z_axis": [1.0, 0.0, 0.0]}
        with tempfile.NamedTemporaryFile("w", suffix=".nc", delete=False) as f:
            f.write("G90\nG0 X0 Y0 Z10\nG1 Z5 F100\nG1 X1\nG0 Z10\n")
        try:
            op = motion.fusion_motion(f.name, wcs, "1 Rough", 2, "t", radial_stock=0.1)
        finally:
            os.unlink(f.name)
        self.assertEqual((op.setup, op.tool, op.radial_stock), (2, "t", 0.1))
        np.testing.assert_allclose(op.axis, [1, 0, 0])
        self.assertEqual(len(op.polylines), 1)
        np.testing.assert_allclose(op.polylines[0].points, [[11, 2, 3], [6, 2, 3], [6, 3, 3]])
        self.assertFalse(op.polylines[0].rapid.any())


if __name__ == "__main__":
    unittest.main()
