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
TOOLS["drill"] = {"kind": "DrillBit", "name": "drill", "geometry": {"diameter": 6.0, "flute_length": 20.0, "full_cone_deg": 118.0, "shaft": []}}
TOP, TIP = 5.0, -5.0
ROUGH_STOCK = 0.127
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


def operation(runs, name, axis=(0, 0, 1), tool="t", stock=0.0):
    return OperationMotion(
        name=name, setup=0, tool=tool, axis=np.array(axis, dtype=float), radial_stock=stock, axial_stock=stock,
        polylines=[Polyline(r, np.zeros(len(r) - 1, dtype=bool)) for r in runs],
    )


def check(mesh, regions, motions, stock=STOCK, **kwargs):
    surface = surface_check.sample_surface(mesh, regions)
    return surface_check.check(surface, motions, TOOLS, stock_box=stock, **kwargs)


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

    def row(self, r, normal):
        return next(x for x in r["regions"] if x["region"] == self.region(normal))

    def test_a_face_only_roughed_is_left_at_roughing_stock(self):
        rough = operation([facing() + [0, 0, ROUGH_STOCK]], "rough", stock=ROUGH_STOCK)
        r = check(self.mesh, self.regions, [rough, operation(walls(), "walls")])
        self.assertEqual(r["gouges"], [])
        self.assertEqual(r["unmachined"], [])
        self.assertEqual([x["region"] for x in r["left_at_stock"]], [self.region((0, 0, 1))])
        top = r["left_at_stock"][0]
        self.assertEqual((top["rough_operation"], top["rough_stock_mm"]), ("rough", ROUGH_STOCK))
        self.assertGreater(top["rough_fraction"], 0.9)

    def test_the_same_face_then_finished_is_clean(self):
        rough = operation([facing() + [0, 0, ROUGH_STOCK]], "rough", stock=ROUGH_STOCK)
        r = check(self.mesh, self.regions, [rough, operation([facing()], "finish"), operation(walls(), "walls")])
        self.assertEqual((r["gouges"], r["unmachined"], r["left_at_stock"]), ([], [], []))
        self.assertEqual(self.row(r, (0, 0, 1))["rough_fraction"], 0.0)

    def test_an_uncut_region_under_the_least_area_is_counted_not_listed(self):
        r = check(self.mesh, self.regions, [operation([facing()], "face"), operation(walls(skip="-y"), "walls")], min_area=1000.0)
        self.assertEqual(r["unmachined"], [])
        self.assertEqual(r["small_unmachined"], 1)
        self.assertGreater(self.row(r, (0, -1, 0))["uncut_fraction"], 0.9)

    def test_a_drill_tip_past_a_floor_gouges_it(self):
        # Plunged 0.15 past the top and retracted on a rapid: the bottom is fed.
        plunge = np.array([[0, 0, TOP + 5], [0, 0, TOP - 0.15], [0, 0, TOP + 5]])
        drill = OperationMotion("drill", 0, "drill", np.array([0.0, 0, 1]), polylines=[Polyline(plunge, np.array([False, True]))])
        r = check(self.mesh, self.regions, [drill])
        self.assertEqual([g["region"] for g in r["gouges"]], [self.region((0, 0, 1))])
        self.assertAlmostEqual(r["gouges"][0]["gouge_depth_mm"], 0.15, delta=0.005)
        self.assertEqual(r["gouges"][0]["gouge_measure"], "tool point in part")

    def test_a_finish_within_its_tolerance_of_the_surface_is_no_gouge(self):
        # Its tip on the top, as a finish runs: the points of a tool allowed 0.1 either way are
        # on the surface, not 0.1 into it.
        face = operation([facing()], "face")
        face.tolerance = 0.1
        r = check(self.mesh, self.regions, [face, operation(walls(), "walls")])
        self.assertEqual(r["gouges"], [])

    def test_a_tip_past_a_finishs_tolerance_gouges_by_what_is_past_it(self):
        plunge = np.array([[0, 0, TOP + 5], [0, 0, TOP - 0.25], [0, 0, TOP + 5]])
        drill = OperationMotion("drill", 0, "drill", np.array([0.0, 0, 1]), tolerance=0.1,
                                polylines=[Polyline(plunge, np.array([False, True]))])
        r = check(self.mesh, self.regions, [drill])
        self.assertAlmostEqual(r["gouges"][0]["gouge_depth_mm"], 0.15, delta=0.005)

    def test_a_roughing_tip_into_its_stock_to_leave_gouges_before_the_surface(self):
        # Leaving 0.5, its tip stops 0.1 above the top: 0.4 into the stock it should leave.
        plunge = np.array([[0, 0, TOP + 5], [0, 0, TOP + 0.1], [0, 0, TOP + 5]])
        drill = OperationMotion("drill", 0, "drill", np.array([0.0, 0, 1]), radial_stock=0.5, axial_stock=0.5,
                                polylines=[Polyline(plunge, np.array([False, True]))])
        r = check(self.mesh, self.regions, [drill])
        self.assertEqual([g["region"] for g in r["gouges"]], [self.region((0, 0, 1))])
        self.assertAlmostEqual(r["gouges"][0]["gouge_depth_mm"], 0.4, delta=0.01)

    def test_a_tilted_flat_end_mill_rim_into_a_face_gouges_it(self):
        # Tilted 30° about x: the rim's lowest point is 3 sin 30° = 1.5 below the tip.
        axis = (0, -0.5, np.sqrt(3) / 2)
        path = np.array([[-8, 0, TOP + 1.5 - 0.1], [8, 0, TOP + 1.5 - 0.1]])
        r = check(self.mesh, self.regions, [operation([path], "tilted", axis)])
        self.assertEqual([g["region"] for g in r["gouges"]], [self.region((0, 0, 1))])
        self.assertAlmostEqual(r["gouges"][0]["gouge_depth_mm"], 0.1, delta=0.005)
        self.assertEqual(r["gouges"][0]["gouge_measure"], "tool point in part")

    def test_a_region_without_samples_is_unsampled(self):
        regions = self.regions + [{"idx": 99, "triangleStart": 12, "triangleEnd": 12, "area": 0.0}]
        r = check(self.mesh, regions, [operation([facing()], "face")])
        self.assertEqual(r["unsampled"], [99])


class Densify(unittest.TestCase):
    def test_a_point_is_rapid_only_where_every_move_touching_it_is(self):
        points = np.array([[0, 0, 10], [0, 0, 0], [0, 0, 10], [5, 0, 10]], dtype=float)
        m = OperationMotion("op", 0, "t", np.array([0.0, 0, 1]), polylines=[Polyline(points, np.array([False, True, True]))])
        pos, rapid = surface_check.densify(m, step=10.0)
        np.testing.assert_array_equal(pos, points)
        self.assertEqual(rapid.tolist(), [False, False, True, True])


class Sweep(unittest.TestCase):
    """One tool position at the origin, axis +z, against points at hand-checked distances."""

    def distances(self, kind, points, **geometry):
        tools = {"t": {"kind": kind, "name": kind, "geometry": dict({"diameter": 10.0, "flute_length": 20.0, "shaft": []}, **geometry)}}
        m = OperationMotion("op", 0, "t", np.array([0.0, 0, 1]), polylines=[Polyline(np.zeros((2, 3)), np.array([False]))])
        shape = surface_check.tool_shape(tools["t"])
        return surface_check.sweep(np.array(points, dtype=float), m, shape, 0.25, 2.0)["fed"]

    def test_ball(self):
        # Its center 5 above the tip.
        d = self.distances("BallEndmill", [[0, 0, -1], [0, 6, 5], [0, 0, 3], [4, 0, 2]])
        np.testing.assert_allclose(d, [1, 1, -3, 0], atol=1e-9)

    def test_bull_nose(self):
        # Corner radius 2: its round's center at r 3, h 2.
        d = self.distances("RadiusEndmill", [[0, 0, -0.5], [5, 0, 0], [0, 6, 10], [3, 0, -1]], corner_radius=2.0)
        np.testing.assert_allclose(d, [0.5, np.sqrt(8) - 2, 1, 1], atol=1e-9)

    def test_keyseat(self):
        # A disc 2 thick, both outer edges rounded 0.5; nothing above it is cutting.
        d = self.distances("KeyseatCutter", [[6, 0, 1], [0, 2, 3], [5, 0, 0], [0, 0, -0.25]], flute_length=2.0, corner_radius=0.5)
        np.testing.assert_allclose(d, [1, 1, np.sqrt(0.5) - 0.5, 0.25], atol=1e-9)


if __name__ == "__main__":
    unittest.main()
