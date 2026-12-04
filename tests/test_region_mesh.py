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

    def test_region_indices_read_as_words(self):
        self.assertEqual(region_mesh.regions_words(list(range(9))), "9 regions")

    def test_regions_lists_those_nearest_a_face_centroid(self):
        where = region_mesh.geometries(PART, TRIANGLES)
        found = toolpath.regions(PART, where=where, at=[5.0, 5.2, 10.0])
        self.assertEqual((found[0]["idx"], found[0]["distance"], len(found)), (1, 0.2, 5))
        self.assertNotIn("centroid", toolpath.regions(PART)[0])



class DirectionNames(unittest.TestCase):
    def test_the_engine_names_a_direction_as_the_importer_names_fusion_setups(self):
        sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        from tp_import import plan

        for v in ([0.0, 0.0, 1.0], [0.0, 0.0, -1.0], [-1.0, 0.0, 0.0], [0.0, 0.6, 0.8]):
            with self.subTest(v):
                self.assertEqual(region_mesh.direction_name(dict(zip("xyz", v))), plan.direction_name(v))
        self.assertEqual(region_mesh.direction_name({"x": 0, "y": -1, "z": 0}), "−Y")
        self.assertEqual(region_mesh.direction_name({"x": 0, "y": 0.6, "z": 0.8}), "[0.000, 0.600, 0.800]")
        self.assertIsNone(region_mesh.direction_name(None))


if __name__ == "__main__":
    unittest.main()
