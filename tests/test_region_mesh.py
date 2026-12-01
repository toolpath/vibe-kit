"""Region geometry from the analysis mesh: a unit-free cube, 10 mm on a side, two triangles a face."""

import os
import struct
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "engine"))

import region_mesh  # noqa: E402
import toolpath  # noqa: E402

S = 10.0
# Each face as four corners, counter-clockwise seen from outside: -Z, +Z, -Y, +Y, -X, +X.
FACES = [
    [(0, 0, 0), (0, S, 0), (S, S, 0), (S, 0, 0)],
    [(0, 0, S), (S, 0, S), (S, S, S), (0, S, S)],
    [(0, 0, 0), (S, 0, 0), (S, 0, S), (0, 0, S)],
    [(0, S, 0), (0, S, S), (S, S, S), (S, S, 0)],
    [(0, 0, 0), (0, 0, S), (0, S, S), (0, S, 0)],
    [(S, 0, 0), (S, S, 0), (S, S, S), (S, 0, S)],
]
TRIANGLES = [t for a, b, c, d in FACES for t in ((a, b, c), (a, c, d))]
PART = {
    "regions": [{"idx": k, "shapeKind": "Plane", "area": S * S, "triangleStart": 2 * k, "triangleEnd": 2 * k + 2} for k in range(6)],
    "features": [
        {"featureTag": "a1", "featureType": "face", "regionIdxs": [1]},
        {"featureTag": "b2", "featureType": "profile", "regionIdxs": [2, 3, 4, 5]},
        {"featureTag": "c3", "featureType": "chamfer", "regionIdxs": [5]},
    ],
}


def write_stl(path):
    with open(path, "wb") as f:
        f.write(b"\0" * 80 + struct.pack("<I", len(TRIANGLES)))
        for t in TRIANGLES:
            f.write(struct.pack("<12fH", 0, 0, 0, *[c for p in t for c in p], 0))


class RegionMesh(unittest.TestCase):
    def test_a_binary_stl_reads_back_in_file_order(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "mesh.stl")
            write_stl(path)
            self.assertEqual(region_mesh.read_stl(path), [tuple(tuple(map(float, p)) for p in t) for t in TRIANGLES])
            with open(path, "ab") as f:
                f.write(b"x")
            with self.assertRaises(ValueError):
                region_mesh.read_stl(path)

    def test_each_region_has_its_centroid_normal_and_box(self):
        where = region_mesh.geometries(PART, TRIANGLES)
        self.assertEqual(where[1], {"centroid": [5.0, 5.0, 10.0], "normal": [0.0, 0.0, 1.0], "lower": [0.0, 0.0, 10.0], "upper": [10.0, 10.0, 10.0]})
        self.assertEqual(where[4]["normal"], [-1.0, 0.0, 0.0])

    def test_a_region_lifts_off_the_surface_along_its_normal(self):
        top = TRIANGLES[2:4] + [((0, 0, 0), (0, 0, 0), (1, 1, 1))]   # +Z face, and a sliver that is dropped
        coordinates, normals = region_mesh.lifted(top, 0.5)
        self.assertEqual((len(coordinates), len(normals)), (18, 18))
        self.assertEqual({coordinates[i] for i in range(2, 18, 3)}, {10.5})
        self.assertEqual(normals[:3], [0.0, 0.0, 1.0])

    def test_a_point_on_the_surface_finds_its_region(self):
        locator = region_mesh.Locator(PART, TRIANGLES)
        self.assertEqual(locator.nearest((9.0, 1.0, 10.0)), (1, 0.0))
        self.assertEqual(locator.nearest((10.0, 9.0, 0.5)), (5, 0.0))
        idx, distance = locator.nearest((5.0, 5.0, 12.0))
        self.assertEqual((idx, round(distance, 6)), (1, 2.0))

    def test_a_region_is_machined_as_the_last_action_to_cut_it(self):
        machining = {"setups": [{"actions": [{"featureTags": ["00B2"]}, {"featureTags": ["c3", "zz"]}]}]}
        self.assertEqual(region_mesh.machined_as(PART, machining), {2: "profile", 3: "profile", 4: "profile", 5: "chamfer"})

    def test_each_machined_feature_has_a_name_and_a_colour_of_its_own(self):
        machining = {"setups": [{"idx": 0, "actions": [{"featureTags": ["a1"]}]},
                                {"idx": 1, "actions": [{"featureTags": ["b2", "c3"]}]}]}
        by = region_mesh.machined_by(PART, machining)
        self.assertEqual((by[1]["tag"], by[1]["setup"], by[5]["type"], by[2]["regions"]), ("a1", 0, "chamfer", [2, 3, 4, 5]))
        self.assertEqual(region_mesh.feature_names(by), {"a1": "face 1", "b2": "profile 1", "c3": "chamfer 1"})
        # a feature the plan made itself, stated by its regions, is under a tag only the plan lists
        own = {"setups": [{"idx": 0, "actions": [{"featureTags": ["dd"]}]}],
               "trimmedFeatures": [{"featureTag": "dd", "featureType": "open_pocket", "regionIdxs": [0, 2]}]}
        self.assertEqual({i: f["type"] for i, f in region_mesh.machined_by(PART, own).items()}, {0: "open_pocket", 2: "open_pocket"})
        colors = region_mesh.distinct_colors(120)
        self.assertEqual(len(set(colors)), 120)
        self.assertTrue(all(0 <= c <= 255 for rgb in colors for c in rgb))
        # neighbours in the list are far apart
        self.assertGreater(min(sum(abs(a - b) for a, b in zip(colors[i], colors[i + 1])) for i in range(119)), 90)

    def test_an_overlay_body_is_a_region_a_face_or_a_feature(self):
        part = {"regions": [{"idx": i, "splitOrigin": o, "triangleStart": i, "triangleEnd": i + 1}
                            for i, o in enumerate([0, 0, 1, 2])] + [{"idx": 4, "splitOrigin": 3, "triangleStart": 4, "triangleEnd": 4}],
                "features": [{"featureTag": "a1", "featureType": "pocket", "regionIdxs": [0, 2]},
                             {"featureTag": "b2", "featureType": "face", "regionIdxs": [1]}]}
        found = region_mesh.machined_by(part, {"setups": [{"idx": 0, "actions": [{"featureTags": ["a1", "b2"]}]}]})

        def names(unit, cut=found):
            return [(g["name"], g["regions"]) for g in region_mesh.overlay_groups(part, cut, unit)]

        self.assertEqual(names("region"), [("region 0 pocket 1", [0]), ("region 1 face 1", [1]),
                                           ("region 2 pocket 1", [2]), ("region 3 uncut", [3])])
        self.assertEqual(names("face"), [("face 0 regions 0, 1 2 features", [0, 1]), ("face 1 region 2 pocket 1", [2]),
                                         ("face 2 region 3 uncut", [3])])
        self.assertEqual(names("feature"), [("pocket 1 regions 0, 2", [0, 2]), ("face 1 region 1", [1]),
                                            ("region 3 uncut", [3])])
        self.assertEqual(names("face", {})[0], ("face 0 regions 0, 1", [0, 1]))   # no run: no feature names
        self.assertEqual(region_mesh.regions_words(list(range(9))), "9 regions")
        with self.assertRaises(ValueError):
            region_mesh.overlay_groups(part, found, "body")

    def test_regions_lists_those_nearest_a_face_centroid(self):
        where = region_mesh.geometries(PART, TRIANGLES)
        found = toolpath.regions(PART, where=where, at=[5.0, 5.2, 10.0])
        self.assertEqual((found[0]["idx"], found[0]["distance"], len(found)), (1, 0.2, 5))
        self.assertNotIn("centroid", toolpath.regions(PART)[0])


if __name__ == "__main__":
    unittest.main()
