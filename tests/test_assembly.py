"""The open document as the loader reads it, without Fusion: which design a part is in, a changed
active document, part paths, and `look`'s capped picture.

    python3 -m unittest discover tests
"""

import unittest
from types import SimpleNamespace

from tp_import import assembly

ACTIVE = ("doc-a", "Fixture plate v3")
LINKED = ("doc-b", "11x11 frame")


class ForeignDesign(unittest.TestCase):
    def test_a_part_of_the_active_design_is_taken(self):
        self.assertIsNone(assembly.foreign_design("Rail", ACTIVE, ACTIVE, linked=True))
        self.assertIsNone(assembly.foreign_design("Rail", ACTIVE, ("doc-a", "renamed"), linked=False))

    def test_a_part_seen_through_a_linked_design_is_refused_naming_both(self):
        why = assembly.foreign_design("Rail_Bottom", ACTIVE, LINKED, linked=True)
        self.assertEqual(why, "'Rail_Bottom' is in the linked design '11x11 frame', not in 'Fixture plate v3'. "
                              "Copy it into this design first (loader.export_step and loader.load do not write "
                              "into a linked design): pass local_copy=True to copy it into this design.")

    def test_a_part_of_another_open_document_is_refused(self):
        why = assembly.foreign_design("Rail", ACTIVE, LINKED, linked=False)
        self.assertIn("not in the active document 'Fixture plate v3'", why)
        self.assertIn("does not switch documents", why)


class DocumentChange(unittest.TestCase):
    def test_one_document_at_another_version_is_the_same(self):
        self.assertTrue(assembly.same_document("Plate v3", "Plate v4"))
        self.assertTrue(assembly.same_document("Plate", "Plate v2"))
        self.assertFalse(assembly.same_document("Plate", "Frame"))
        self.assertIsNone(assembly.document_change("Plate v1", "Plate"))

    def test_a_change_carries_both_names_and_an_error(self):
        changed = assembly.document_change("Plate", "Frame")
        self.assertEqual(changed["documentChanged"], {"from": "Plate", "to": "Frame"})
        self.assertIn("from 'Plate' to 'Frame'", changed["error"])
        self.assertEqual(assembly.document_change("Plate", None)["documentChanged"], {"from": "Plate", "to": None})


def thing(name, children=(), bodies=(), solid=True):
    return SimpleNamespace(name=name, children=list(children), bodies=list(bodies), solid=solid)


def body(name):
    return SimpleNamespace(name=name)


def children(node):
    return node.children


def bodies(node, deep):
    found = list(node.bodies)
    if deep:
        for child in node.children:
            found += bodies(child, True)
    return found


# The root holds Stock body and two occurrences; Frame:1 holds Rail:1 with two bodies.
RAIL = thing("Rail:1", bodies=[body("Rail_Bottom"), body("Rail_Top")])
JAW = thing("Jaw:1", bodies=[body("Jaw")])
ROOT = thing("root", [thing("Frame:1", [RAIL]), thing("Vise:1", [JAW])], [body("Stock")])


class PartPath(unittest.TestCase):
    def test_segments_are_split_on_slashes_and_trimmed(self):
        self.assertEqual(assembly.parse_part("Frame:1/ Rail:1 /Rail_Bottom"), ["Frame:1", "Rail:1", "Rail_Bottom"])
        self.assertEqual(assembly.parse_part("Body1"), ["Body1"])
        for bad in ("", None, "  ", "Frame:1//Body", "/Body"):
            with self.assertRaises(ValueError):
                assembly.parse_part(bad)

    def resolve(self, text):
        return assembly.resolve_part(assembly.parse_part(text), ROOT, children, bodies)

    def test_a_body_by_its_occurrences_and_name(self):
        self.assertEqual(self.resolve("Frame:1/Rail:1/Rail_Top").name, "Rail_Top")
        self.assertEqual(self.resolve("Stock").name, "Stock")

    def test_an_occurrence_names_its_one_solid_body_its_children_included(self):
        self.assertEqual(self.resolve("Vise:1").name, "Jaw")
        self.assertEqual(self.resolve("Vise:1/Jaw:1").name, "Jaw")

    def test_an_occurrence_of_several_bodies_or_a_missing_name_is_refused_with_what_is_there(self):
        with self.assertRaises(ValueError) as caught:
            self.resolve("Frame:1")
        self.assertIn("2 solid bodies", str(caught.exception))
        self.assertIn("Rail_Bottom, Rail_Top", str(caught.exception))
        with self.assertRaises(ValueError) as caught:
            self.resolve("Frame:1/Rail:2/Rail_Top")
        self.assertIn("Frame:1 holds no occurrence named 'Rail:2'; it holds: Rail:1", str(caught.exception))
        with self.assertRaises(ValueError) as caught:
            self.resolve("Frame:1/Rail:1/Rail_Side")
        self.assertIn("no occurrence or solid body named 'Rail_Side'", str(caught.exception))

    def test_an_occurrence_by_its_path_and_none_where_the_path_ends_elsewhere(self):
        find = lambda text: assembly.find_occurrence(assembly.parse_part(text), ROOT, children)  # noqa: E731
        self.assertIs(find("Frame:1/Rail:1"), RAIL)
        self.assertIs(find("Vise:1/Jaw:1"), JAW)
        self.assertIsNone(find("Frame:1/Rail:1/Rail_Top"))
        self.assertIsNone(find("Stock"))
        self.assertIsNone(find("Vise:2"))

    def test_two_bodies_of_one_name_are_refused(self):
        root = thing("root", bodies=[body("Body1"), body("Body1")])
        with self.assertRaises(ValueError) as caught:
            assembly.resolve_part(["Body1"], root, children, bodies)
        self.assertIn("2 solid bodies named 'Body1'", str(caught.exception))

    def test_paths_from_the_occurrence_chain(self):
        frame = SimpleNamespace(name="Frame:1", assemblyContext=None)
        rail = SimpleNamespace(name="Rail:1", assemblyContext=frame)
        self.assertEqual(assembly.part_path(rail, "Rail_Top"), "Frame:1/Rail:1/Rail_Top")
        self.assertEqual(assembly.part_path(None, "Stock"), "Stock")
        self.assertEqual(assembly.part_path(rail), "Frame:1/Rail:1")

    def test_a_name_holding_plus_spaces_and_colons_round_trips(self):
        # Fusion's fullPathName would read "tp-rs geometry: 2 +Z:1+Sub + part:1": the chain is not split on "+".
        top = thing("tp-rs geometry: 2 +Z:1")
        top.assemblyContext = None
        sub = thing("Sub + part:1", bodies=[body("Body 1")])
        sub.assemblyContext = top
        top.children = [sub]
        root = thing("root", [top])
        self.assertEqual(assembly.part_path(top), "tp-rs geometry: 2 +Z:1")
        path = assembly.part_path(sub, "Body 1")
        self.assertEqual(path, "tp-rs geometry: 2 +Z:1/Sub + part:1/Body 1")
        for text in (path, assembly.part_path(top), assembly.part_path(sub)):
            self.assertIs(assembly.resolve_part(assembly.parse_part(text), root, children, bodies), sub.bodies[0])

    def test_a_text_parameter_loses_one_pair_of_matching_quotes(self):
        self.assertEqual(assembly.bare_value("'axesZX'"), "axesZX")
        self.assertEqual(assembly.bare_value('"axesZX"'), "axesZX")
        self.assertEqual(assembly.bare_value("''a''"), "'a'")
        self.assertEqual(assembly.bare_value("'axesZX\""), "'axesZX\"")
        self.assertEqual(assembly.bare_value("axesZX"), "axesZX")
        self.assertEqual(assembly.bare_value("'"), "'")
        self.assertIsNone(assembly.bare_value(None))


class Look(unittest.TestCase):
    def test_a_box_in_cm_is_stated_in_mm(self):
        p = lambda x, y, z: SimpleNamespace(x=x, y=y, z=z)  # noqa: E731
        box = SimpleNamespace(minPoint=p(-1, 0, 0.5), maxPoint=p(2, 3.25, 4))
        self.assertEqual(assembly.mm_box(box), {"lower": [-10, 0, 5], "upper": [20, 32.5, 40]})

    def test_capping_keeps_the_first_and_counts_the_rest(self):
        self.assertEqual(assembly.capped(iter(range(5)), 3), ([0, 1, 2], 2))
        self.assertEqual(assembly.capped([], 3), ([], 0))

    def test_the_tree_is_breadth_first_capped_and_says_what_it_left_out(self):
        describe = lambda o: {"name": o.name}  # noqa: E731
        tree, listed = assembly.occurrence_tree(ROOT.children, children, describe)
        self.assertEqual(listed, 4)
        self.assertEqual(tree, [{"name": "Frame:1", "children": [{"name": "Rail:1"}]},
                                {"name": "Vise:1", "children": [{"name": "Jaw:1"}]}])
        # Both top-level occurrences come before any child.
        tree, listed = assembly.occurrence_tree(ROOT.children, children, describe, max_nodes=2)
        self.assertEqual((listed, [n["name"] for n in tree]), (2, ["Frame:1", "Vise:1"]))
        tree, _ = assembly.occurrence_tree(ROOT.children, children, describe, max_depth=1)
        self.assertEqual(tree[0], {"name": "Frame:1", "childrenNotListed": 1})

    def test_names_are_hints_with_the_word_that_matched(self):
        hints = assembly.named_hints(
            [("Stock", "Stock+Box:1/Stock"), ("Body1", "Body1")],
            [("Op1:1", "Op1:1"), ("OP 2:1", "OP 2:1"), ("Top plate:1", "Top plate:1"), ("Vise Jaw:1", "Vise:1/Vise Jaw:1"),
             ("Fixture:1", "Fixture:1")])
        self.assertEqual(hints["named"], [
            {"kind": "stock", "body": "Stock+Box:1/Stock", "matched": "stock"},
            {"kind": "fixture", "occurrence": "Op1:1", "matched": "op"},
            {"kind": "fixture", "occurrence": "OP 2:1", "matched": "op"},
            {"kind": "fixture", "occurrence": "Vise:1/Vise Jaw:1", "matched": "vise"},
            {"kind": "fixture", "occurrence": "Fixture:1", "matched": "fixture"},
        ])
        self.assertEqual(hints["notListed"], 0)

    def test_what_open_part_would_pick(self):
        self.assertEqual(assembly.open_part_verdict(["Body1"]), {"picks": "Body1"})
        self.assertIn("no solid body", assembly.open_part_verdict([])["why"])
        why = assembly.open_part_verdict(["Stock", "Op1:1", "Part:1"])["why"]
        self.assertEqual(why, "the root holds 3 candidates, and open_part takes only one: Stock, Op1:1, Part:1")


class Document:
    """A document that logs what is done to it into `log`, failing where told to."""

    def __init__(self, name, log, fails=()):
        self.name, self.log, self.fails = name, log, fails

    def close(self, save):
        self.log.append(("close", self.name, save))
        if "close" in self.fails:
            raise RuntimeError("close failed")

    def activate(self):
        self.log.append(("activate", self.name))
        if "activate" in self.fails:
            raise RuntimeError("activate failed")


class InScratchDocument(unittest.TestCase):
    def run_in_scratch(self, work, original_fails=(), scratch_fails=()):
        log = []
        original, scratch = Document("Plate v2", log, original_fails), Document("scratch", log, scratch_fails)

        def logged():
            log.append(("work",))
            return work()
        try:
            return assembly.in_scratch_document(original, scratch, logged), log
        finally:
            self.assertEqual(log, [("work",), ("close", "scratch", False), ("activate", "Plate v2")])

    def test_work_then_close_then_activate(self):
        self.assertEqual(self.run_in_scratch(lambda: 7)[0], (7, None))

    def test_a_failed_close_still_activates_and_is_raised(self):
        with self.assertRaisesRegex(RuntimeError, "^close failed$"):
            self.run_in_scratch(lambda: 7, scratch_fails=("close",))

    def test_failed_work_still_closes_and_activates_and_is_raised(self):
        def work():
            raise ValueError("no STEP")
        with self.assertRaisesRegex(ValueError, "^no STEP$"):
            self.run_in_scratch(work, scratch_fails=("close",))

    def test_a_failed_activation_is_reported_not_swallowed(self):
        (value, error), _ = self.run_in_scratch(lambda: 7, original_fails=("activate",))
        self.assertEqual((value, error), (7, "Fusion did not make 'Plate v2' active again (activate failed). "
                                              "Make it active before going on."))

        def work():
            raise ValueError("no STEP")
        with self.assertRaisesRegex(RuntimeError, "^no STEP Fusion did not make 'Plate v2' active again"):
            self.run_in_scratch(work, original_fails=("activate",))


if __name__ == "__main__":
    unittest.main()
