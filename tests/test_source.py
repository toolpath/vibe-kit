"""Whether a calculation's body is still the one calculated: `tp_import.source.change`, which
needs no Fusion.

    python3 -m unittest discover tests
"""

import unittest

from tp_import import source

BODY = {
    "faces": 25,
    "area": 17.311252,
    "volume": 3.638176,
    "center": [-2.8, 2.7, 1.2],
    "box": [-4.2, 0.9, 0.0, -0.5, 4.9, 2.7],
    "vertices": "3f2a",
}


class Change(unittest.TestCase):
    def test_the_same_body_has_not_changed(self):
        self.assertIsNone(source.change(BODY, dict(BODY)))

    def test_a_reading_differing_in_the_last_digits_has_not_changed(self):
        noisy = dict(BODY, area=BODY["area"] * (1 + 1e-9), center=[c + 1e-7 for c in BODY["center"]], box=[c - 1e-7 for c in BODY["box"]])
        self.assertIsNone(source.change(BODY, noisy))

    def test_a_body_with_another_face_or_area_or_volume_was_edited(self):
        for edit in ({"faces": 26}, {"area": 17.4}, {"volume": 3.5}):
            with self.subTest(edit=edit):
                self.assertEqual(source.change(BODY, dict(BODY, **edit)), "the body was edited since")

    def test_a_body_whose_center_box_or_vertices_went_elsewhere_moved(self):
        for move in ({"center": [-2.8, 2.7, 1.2001]}, {"box": [-4.2, 0.9, 0.0, -0.5, 4.9, 2.8]}, {"vertices": "77c1"}):
            with self.subTest(move=move):
                self.assertEqual(source.change(BODY, dict(BODY, **move)), "the body moved or turned since")


if __name__ == "__main__":
    unittest.main()
