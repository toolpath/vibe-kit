"""The surface check on a box: a path that clears it, one 1 mm into a face, one that skips a face;
and the same turned off the axes."""

import unittest

import numpy as np
import trimesh

from verify import surface_check
from verify.motion import OperationMotion, Polyline

# A 20 x 20 x 10 box about the origin, from -5 to 5 in z; a 6 mm flat end mill whose flutes span
# the box's height from a tip at its bottom, so that a wall cut too deep marks that wall alone.
TOOLS = {"t": {"kind": "FlatEndmill", "name": "t", "geometry": {"diameter": 6.0, "flute_length": 10.0, "shaft": []}}}
TOP, TIP = 5.0, -5.0
# Taller and wider than the box, its bottom on the box's: the box's bottom is left bare.
STOCK = {"frame": {"origin": [-11, -11, -5], "x_axis": [1, 0, 0], "z_axis": [0, 0, 1]}, "lower": [0, 0, 0], "upper": [22, 22, 30]}


def box_with_regions():
    """The box, its triangles ordered face by face (two each), a region per face, and each
    region's idx by its outward normal."""
    mesh = trimesh.creation.box(extents=[20, 20, 10])
    keys = [tuple(int(c) for c in np.round(n)) for n in mesh.face_normals]
    order = sorted(range(len(keys)), key=lambda i: keys[i])
    mesh = trimesh.Trimesh(mesh.vertices, mesh.faces[order], process=False)
    normals = sorted(set(keys))
    regions = [
        {"idx": k, "triangleStart": 2 * k, "triangleEnd": 2 * k + 2, "area": float(mesh.area_faces[2 * k : 2 * k + 2].sum())}
        for k in range(len(normals))
    ]
    return mesh, regions, {n: k for k, n in enumerate(normals)}


def facing():
    """Zigzag over the top, its tip on it."""
    points = []
    for k, y in enumerate(np.arange(-12, 13, 4.0)):
        xs = [-13, 13] if k % 2 == 0 else [13, -13]
        points += [[xs[0], y, TOP], [xs[1], y, TOP]]
    return np.array(points, dtype=float)


def walls(offsets=None, skip=None):
    """Around the sides, the tool's center 3 off each wall (`offsets` by side), its tip at the
    bottom; `skip` leaves one side's run out."""
    offsets = {"+x": 3.0, **(offsets or {})}
    runs = []
    if skip != "-y":
        runs.append([[-13, -13], [13, -13]])
    if skip != "+x":
        o = 10 + offsets["+x"]
        runs.append([[13, -13], [13, -7], [o, -7], [o, 7], [13, 7], [13, 13]])
    if skip != "+y":
        runs.append([[13, 13], [-13, 13]])
    if skip != "-x":
        runs.append([[-13, 13], [-13, -13]])
    return [np.array([[x, y, TIP] for x, y in run], dtype=float) for run in runs]


def operation(runs, name, axis=(0, 0, 1)):
    return OperationMotion(
        name=name, setup=0, tool="t", axis=np.array(axis, dtype=float),
        polylines=[Polyline(r, np.zeros(len(r) - 1, dtype=bool)) for r in runs],
    )


def check(mesh, regions, motions, stock=STOCK):
    surface = surface_check.sample_surface(mesh, regions)
    return surface_check.check(surface, motions, TOOLS, stock_box=stock)


class Box(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mesh, cls.regions, cls.names = box_with_regions()

    def region(self, normal):
        return self.names[normal]

    def test_a_path_that_clears_the_box_is_clean(self):
        r = check(self.mesh, self.regions, [operation([facing()], "face"), operation(walls(), "walls")])
        self.assertEqual(r["gouges"], [])
        self.assertEqual(r["unmachined"], [])
        bottom = next(x for x in r["regions"] if x["region"] == self.region((0, 0, -1)))
        self.assertEqual(bottom["bare_fraction"], 1.0)

    def test_a_path_1mm_into_a_face_gouges_that_face_alone(self):
        r = check(self.mesh, self.regions, [operation([facing()], "face"), operation(walls({"+x": 2.0}), "walls")])
        self.assertEqual([g["region"] for g in r["gouges"]], [self.region((1, 0, 0))])
        self.assertAlmostEqual(r["gouges"][0]["gouge_depth_mm"], 1.0, delta=0.05)
        self.assertEqual(r["gouges"][0]["gouge_operation"], "walls")
        self.assertEqual(r["unmachined"], [])

    def test_a_path_that_skips_a_face_leaves_it_unmachined(self):
        r = check(self.mesh, self.regions, [operation([facing()], "face"), operation(walls(skip="-y"), "walls")])
        self.assertEqual(r["gouges"], [])
        self.assertEqual([u["region"] for u in r["unmachined"]], [self.region((0, -1, 0))])
        self.assertEqual(r["unmachined"][0]["uncut_mm"], surface_check.REACH_MM)

    def test_off_the_axes_reads_the_same(self):
        # Everything turned 45° about (1, 1, 0): the tool axis is no longer along any axis.
        turn = trimesh.transformations.rotation_matrix(np.pi / 4, [1, 1, 0])[:3, :3]
        mesh = self.mesh.copy()
        mesh.vertices = mesh.vertices @ turn.T
        f = STOCK["frame"]
        stock = dict(STOCK, frame={k: list(np.array(f[k], dtype=float) @ turn.T) for k in f})
        axis = turn @ [0, 0, 1]
        motions = [
            operation([facing() @ turn.T], "face", axis),
            operation([w @ turn.T for w in walls({"+x": 2.0})], "walls", axis),
        ]
        r = check(mesh, self.regions, motions, stock)
        self.assertEqual([g["region"] for g in r["gouges"]], [self.region((1, 0, 0))])
        self.assertAlmostEqual(r["gouges"][0]["gouge_depth_mm"], 1.0, delta=0.05)
        self.assertEqual(r["unmachined"], [])

    def test_a_tool_without_a_profile_is_not_checked(self):
        tools = dict(TOOLS, tap={"kind": "CuttingTap", "name": "tap", "geometry": {"diameter": 5.0, "flute_length": 5.0}})
        tapping = OperationMotion(name="tap", setup=0, tool="tap", axis=np.array([0.0, 0, 1]))
        surface = surface_check.sample_surface(self.mesh, self.regions)
        r = surface_check.check(surface, [tapping], tools)
        self.assertEqual([n["operation"] for n in r["not_checked"]], ["tap"])


if __name__ == "__main__":
    unittest.main()
