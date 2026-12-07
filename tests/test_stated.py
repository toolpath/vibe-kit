"""The setups a person states for a load, without Fusion: the statement checked whole, a setup's
WCS held against the one meant, the stock a setup selects, the frame a copied body is placed back
by, and what the kit marks as its own.

    python3 -m unittest discover tests
"""

import math
import os
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fusion_fakes import Attributes, Items, Operation, Parameter  # noqa: E402
from tp_import import stated  # noqa: E402

TOP = {"origin": [0.0, 0.0, 20.0], "x_axis": [1.0, 0.0, 0.0], "z_axis": [0.0, 0.0, 1.0]}
BOTTOM = {"origin": [0.0, 0.0, 0.0], "x_axis": [-1.0, 0.0, 0.0], "z_axis": [0.0, 0.0, -1.0]}
JOB = [
    {"process": "Turning", "op": 1},
    {"process": "Milling", "direction": [0.0, 0.0, 1.0], "wcs": TOP},
    {"process": "Milling", "direction": [0.0, 0.0, -1.0], "wcs": BOTTOM},
]


class Check(unittest.TestCase):
    def problems(self, entries, holds=None):
        with self.assertRaises(ValueError) as caught:
            stated.check(entries, JOB, holds)
        return str(caught.exception)

    def test_a_statement_is_matched_to_the_plan_by_direction(self):
        wcs = {"origin": [40, 0, 20], "x_axis": [0, 2, 0], "z_axis": [0, 0, 1]}
        out = stated.check([
            {"direction": [0, 0, -3], "name": "Op2", "stock": "previous", "fixtures": ["Vise:1"]},
            {"direction": [0, 0, 1], "name": " Op1 ", "wcs": wcs, "stock": "Stock:1/Stock"},
        ], JOB)
        self.assertEqual(out[0], {"index": 2, "planned": [0.0, 0.0, -1.0], "name": "Op2", "wcs": BOTTOM,
                                  "frame_stated": False, "check_wcs": None, "setup": None, "stock": "previous", "fixtures": ["Vise:1"]})
        self.assertEqual(out[1]["index"], 1)
        self.assertEqual(out[1]["name"], "Op1")
        # The axes stated are made unit.
        self.assertEqual(out[1]["wcs"], {"origin": [40.0, 0.0, 20.0], "x_axis": [0.0, 1.0, 0.0], "z_axis": [0.0, 0.0, 1.0]})

    def test_a_setup_filled_takes_its_name_and_keeps_its_own_frame_unless_one_is_stated(self):
        [filled] = stated.check([{"direction": [0, 0, 1], "setup": "Op1"}], JOB)
        self.assertEqual((filled["name"], filled["setup"], filled["wcs"], filled["check_wcs"]), ("Op1", "Op1", None, None))
        [checked] = stated.check([{"direction": [0, 0, 1], "setup": "Op1", "wcs": TOP}], JOB)
        self.assertEqual((checked["wcs"], checked["check_wcs"]), (None, TOP))

    def test_nothing_stated_is_nothing(self):
        self.assertEqual(stated.check([], JOB), [])

    def test_every_problem_is_said_at_once(self):
        why = self.problems([
            {"direction": [0, 0, 1], "name": "Op1", "colour": "red"},
            {"name": "no direction"},
            {"direction": [0, 0], "name": "short"},
            {"direction": [0, 0, 0], "name": "zero"},
            {"direction": [0, 1, 0], "name": "not planned"},
            {"direction": [0, 0, 1]},
            "Op3",
            {"direction": [0, 0, -1], "name": "", "setup": 3, "stock": 7, "fixtures": "Vise:1"},
        ])
        for said in (
            "setups[0] has unknown colour",
            "setups[1] has no direction",
            "setups[2]: direction is not three numbers: [0, 0]",
            "setups[3]: direction has no length",
            "setups[4]: the plan has no setup in direction [0, 1, 0]; its milling setups are +Z [0.0, 0.0, 1.0], "
            "−Z [0.0, 0.0, -1.0]",
            "setups[5] has no name",
            "setups[5] and setups[0] both state direction [0, 0, 1]",
            "setups[6] is not a {direction, name, ...} object: 'Op3'",
            "setups[7]: setup is not a name: 3",
            "setups[7]: name is not a name: ''",
            "setups[7]: stock is not a name: 7",
            "setups[7]: fixtures is not a list of occurrence paths: 'Vise:1'",
        ):
            self.assertIn(said, why)
        self.assertTrue(why.startswith("the setups stated have 12 problems: "))

    def test_a_setup_to_make_needs_a_name(self):
        self.assertIn("setups[0] has no name", self.problems([{"direction": [0, 0, 1], "setup": None}]))

    def test_a_wcs_must_be_a_frame_along_its_direction(self):
        why = self.problems([
            {"direction": [0, 0, 1], "name": "a", "wcs": {"origin": [0, 0, 0], "x_axis": [1, 0, 0]}},
            {"direction": [0, 0, -1], "name": "b", "wcs": {"origin": [0, 0, 0], "x_axis": [1, 0, 0],
                                                         "z_axis": [0, 0, 1]}},
        ])
        self.assertIn("setups[0]: wcs has no z_axis", why)
        self.assertIn("setups[1]: wcs z_axis [0, 0, 1] is not its direction [0, 0, -1]", why)
        why = self.problems([{"direction": [0, 0, 1], "name": "a", "wcs": {
            "origin": [0, "x", 0], "x_axis": [1, 0, 1], "z_axis": [0, 0, 1], "y_axis": [0, 1, 0]}}])
        self.assertIn("wcs has unknown y_axis", why)
        why = self.problems([{"direction": [0, 0, 1], "name": "a", "wcs": {
            "origin": [0, 0, math.nan], "x_axis": [1, 0, 0], "z_axis": [0, 0, 1]}}])
        self.assertIn("wcs origin is not three numbers", why)
        why = self.problems([{"direction": [0, 0, 1], "name": "a", "wcs": {
            "origin": [0, 0, 0], "x_axis": [1, 0, 1], "z_axis": [0, 0, 1]}}])
        self.assertIn("wcs x_axis [1, 0, 1] is not square to its z_axis [0, 0, 1]", why)
        self.assertIn("wcs is not", self.problems([{"direction": [0, 0, 1], "name": "a", "wcs": [0, 0, 1]}]))

    def test_a_list_is_needed(self):
        self.assertIn("setups is a list", self.problems({"direction": [0, 0, 1]}))

    def test_previous_on_the_first_setup_has_nothing_to_continue_from(self):
        job = JOB[1:]  # no turning before the first milling setup
        with self.assertRaises(ValueError) as caught:
            stated.check([{"direction": [0, 0, 1], "name": "Op1", "stock": "previous"}], job)
        self.assertIn("setups[0]: stock \"previous\" on the plan's first setup: there is no earlier setup to continue "
                      "from", str(caught.exception))
        self.assertEqual(stated.check([{"direction": [0, 0, -1], "name": "Op2", "stock": "previous"}], job)[0]["stock"],
                         "previous")
        # After a turning setup, the first milling setup continues from it.
        self.assertEqual(stated.check([{"direction": [0, 0, 1], "name": "Op1", "stock": "previous"}], JOB)[0]["stock"],
                         "previous")

    def test_a_stated_wcs_is_marked_as_the_persons(self):
        [entry] = stated.check([{"direction": [0, 0, 1], "name": "Op1", "wcs": TOP}], JOB)
        self.assertTrue(entry["frame_stated"])

    def test_holds_with_setups_are_the_importers_refusal(self):
        why = self.problems([{"direction": [0, 0, 1], "name": "Op1"}], holds=[{"setups": [1, 2]}])
        self.assertEqual(why, "holds cannot go into the setups you stated: import with one or the other")


class FrameMismatch(unittest.TestCase):
    def test_a_frame_within_the_tolerances_is_the_one_meant(self):
        read = {"origin": [0.0, 0.0, 20.0009], "x_axis": [1.0, 5e-7, 0.0], "z_axis": [0.0, 0.0, 2.0]}
        self.assertIsNone(stated.frame_mismatch("Op1", read, TOP))

    def test_an_unflipped_z_or_a_moved_origin_is_said_with_both_frames(self):
        unflipped = dict(BOTTOM, z_axis=[0.0, 0.0, 1.0])
        why = stated.frame_mismatch("Op2", unflipped, BOTTOM)
        self.assertTrue(why.startswith("setup 'Op2': Fusion reads its WCS as origin [0.0, 0.0, 0.0], x [-1.0, 0.0, 0.0], "
                                       "z [0.0, 0.0, 1.0], not the origin [0.0, 0.0, 0.0], x [-1.0, 0.0, 0.0], "
                                       "z [0.0, 0.0, -1.0] it was meant to have"))
        self.assertIn("no operations were made in it", why)
        noted = stated.frame_mismatch("2 −Z", unflipped, BOTTOM, withheld=False)
        self.assertIn("its operations were made all the same", noted)
        self.assertIsNotNone(stated.frame_mismatch("Op1", dict(TOP, origin=[0.0, 0.0, 20.002]), TOP))
        self.assertIsNotNone(stated.frame_mismatch("Op1", dict(TOP, x_axis=[1.0, 2e-6, 0.0]), TOP))


class WcsModes(unittest.TestCase):
    def test_axes_and_coordinate_systems_are_trusted_model_orientation_is_not(self):
        for mode in ("axesZX", "axesXZ", "coordinateSystem"):
            self.assertTrue(stated.trusted_wcs_mode(mode), mode)
        for mode in ("modelOrientation", "", None, "something new"):
            self.assertFalse(stated.trusted_wcs_mode(mode), mode)


class StockSelection(unittest.TestCase):
    def test_a_body_alone_in_its_occurrence_is_selected_by_the_occurrence(self):
        self.assertEqual(stated.stock_selection("Stock+Box:1/Stock:1", 0), ("occurrence", None))

    def test_a_root_body_or_one_beside_others_is_selected_as_a_body_saying_why(self):
        how, why = stated.stock_selection(None, 0)
        self.assertEqual(how, "body")
        self.assertIn("it is in the root", why)
        how, why = stated.stock_selection("Stock+Box:1", 1)
        self.assertEqual(how, "body")
        self.assertIn("holds 1 solid body more", why)


def rotation_z(deg):
    c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    return [c, s, 0.0], [-s, c, 0.0], [0.0, 0.0, 1.0]


class InverseFrame(unittest.TestCase):
    def test_a_point_placed_back_through_a_moved_occurrence_lands_where_it_was(self):
        x, y, z = rotation_z(30)
        placement = ([5.0, -2.0, 1.5], x, y, z)
        inverse = stated.inverse_frame(*placement)
        for world in ([0.0, 0.0, 0.0], [4.0, 3.0, 2.0], [-7.5, 1.0, 10.0]):
            local = stated.apply_frame(inverse, world)
            for a, b in zip(stated.apply_frame(placement, local), world):
                self.assertAlmostEqual(a, b, places=12)
        # The occurrence's own origin is its component's origin.
        for a in stated.apply_frame(inverse, [5.0, -2.0, 1.5]):
            self.assertAlmostEqual(a, 0.0, places=12)

    def test_the_identity_places_nothing_elsewhere(self):
        identity = ([0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0])
        self.assertEqual(stated.apply_frame(stated.inverse_frame(*identity), [1.0, 2.0, 3.0]), [1.0, 2.0, 3.0])


class Marks(unittest.TestCase):
    def test_clearing_deletes_what_imports_made_at_any_depth_and_leaves_the_persons_own(self):
        mine, made = Operation("my chamfer"), Operation("1 Face", made=True)
        note, in_folder = Operation("Not calculated (note)", made=True), Operation("3 Contour", made=True)
        folder = SimpleNamespace(name="My folder", deleteMe=lambda: self.fail("a person's folder is never deleted"))
        # A folder is a child of the setup, not an operation; its operations are in allOperations.
        setup = SimpleNamespace(name="Op1", children=Items([made, mine, folder, note]),
                                allOperations=Items([made, mine, in_folder, note]))
        self.assertEqual(stated.clear_made(setup), ["1 Face", "3 Contour", "Not calculated (note)"])
        self.assertEqual((made.gone, in_folder.gone, note.gone, mine.gone), (True, True, True, False))

    def test_the_operations_the_kit_did_not_make_are_named_at_any_depth(self):
        ops = [Operation("1 Face", made=True), Operation("my chamfer"), Operation("agent drill")]
        self.assertEqual(stated.own_operations(SimpleNamespace(allOperations=Items(ops))), ["my chamfer", "agent drill"])
        self.assertEqual(stated.own_operations(SimpleNamespace(allOperations=Items(ops[:1]))), [])

    def test_a_delete_fusion_refuses_is_raised(self):
        op = Operation("1 Face", made=True, cam=SimpleNamespace(refuse_marks=False, refuse_deletes=True))
        setup = SimpleNamespace(name="Op1", allOperations=Items([op]))
        with self.assertRaisesRegex(RuntimeError, "Fusion did not delete 1 Face from Op1"):
            stated.clear_made(setup)

    def test_marking_makes_an_entity_the_kits_and_a_refusal_is_answered_not_raised(self):
        op = Operation("x")
        self.assertFalse(stated.is_made(op))
        self.assertTrue(stated.mark(op))
        self.assertTrue(stated.is_made(op))
        for refuse in (True, "raise"):
            op = SimpleNamespace(attributes=Attributes(refuse=refuse))
            self.assertFalse(stated.mark(op))
            self.assertFalse(stated.is_made(op))

    def test_an_agents_mark_is_the_kits_too(self):
        op = Operation("agent drill")
        self.assertTrue(stated.mark(op, stated.BY_AGENT))
        self.assertTrue(stated.is_made(op))
        self.assertEqual(stated.attribute(op, stated.MADE), "agent")
        self.assertEqual(stated.attribute(Operation("1 Face", made=True), stated.MADE), "import")

    def test_operations_left_unmarked_are_counted(self):
        summary = [{"passes": [{"operations": [{"name": "a"}, {"name": "b", "unmarked": True}]},
                               {"operations": [{"name": "c", "unmarked": True}]}]}]
        self.assertEqual(stated.unmarked(summary), 2)
        self.assertEqual(stated.UNMARKED.format(2), "Fusion did not accept the kit's mark on 2 operations; a later "
                                                    "load cannot tell them from yours.")

    def test_a_copy_is_found_by_its_source(self):
        bodies = [SimpleNamespace(name="Body1", attributes=Attributes()),
                  SimpleNamespace(name="Rail", attributes=Attributes(copyOf="Frame:1/Rail"))]
        self.assertIs(stated.copy_of(bodies, "Frame:1/Rail"), bodies[1])
        self.assertIsNone(stated.copy_of(bodies, "Frame:1/Other"))


def setup_with(**params):
    return SimpleNamespace(name="Op1", parameters=SimpleNamespace(itemByName=params.get)), params


class Fixtures(unittest.TestCase):
    def test_fixtures_are_turned_on_and_selected(self):
        setup, params = setup_with(job_fixtureGroup=Parameter(False), job_fixture=Parameter([]))
        self.assertIsNone(stated.set_fixtures(setup, ("vise", "jaw")))
        self.assertEqual((params["job_fixtureGroup"].value.value, params["job_fixture"].value.value),
                         (True, ["vise", "jaw"]))

    def test_a_fusion_without_the_parameters_sets_nothing_and_says_so(self):
        setup, params = setup_with(job_fixtureGroup=Parameter(False))
        self.assertEqual(stated.set_fixtures(setup, ["vise"]), "this Fusion's setup has no parameter job_fixture")
        self.assertFalse(params["job_fixtureGroup"].value.value)
        setup, _ = setup_with()
        self.assertIn("job_fixtureGroup or job_fixture", stated.set_fixtures(setup, ["vise"]))

    def test_a_selection_fusion_refuses_or_drops_puts_both_back(self):
        for refuse, said in (("raise", "3 : the selection is not valid"),
                             ("drop", "Fusion kept 0 of the 1 fixtures selected")):
            setup, params = setup_with(job_fixtureGroup=Parameter(False), job_fixture=Parameter(["old"], refuse=refuse))
            # A parameter the refusal left as it was is not written again, which Fusion would refuse too.
            self.assertEqual(stated.set_fixtures(setup, ["vise"]), said)
            self.assertFalse(params["job_fixtureGroup"].value.value)
            self.assertEqual(params["job_fixture"].value._value, [] if refuse == "drop" else ["old"])


class Stock(unittest.TestCase):
    def params(self, refuse=None):
        return setup_with(job_stockMode=Parameter(expression="'default'"),
                          job_stockSolid=Parameter([], refuse=refuse), job_continueMachining=Parameter(False))

    def test_a_solid_is_selected(self):
        setup, params = self.params()
        self.assertIsNone(stated.choose_stock(setup, "Stock:1"))
        self.assertEqual((params["job_stockMode"].expression, params["job_stockSolid"].value.value),
                         ("'solid'", ["Stock:1"]))

    def test_previous_continues_from_the_setup_before(self):
        setup, params = self.params()
        self.assertIsNone(stated.choose_stock(setup, "previous"))
        self.assertEqual((params["job_stockMode"].expression, params["job_continueMachining"].value.value),
                         ("'previoussetup'", True))

    def test_a_refused_selection_puts_the_stock_back_as_it_was(self):
        for refuse, said in (("raise", "3 : the selection is not valid"), ("drop", "Fusion did not keep the stock selected")):
            setup, params = self.params(refuse)
            self.assertEqual(stated.choose_stock(setup, "Stock:1"), said)
            self.assertEqual(params["job_stockMode"].expression, "'default'")
            self.assertEqual(params["job_stockSolid"].value.value, [])

    def test_a_fusion_without_the_parameters_sets_nothing(self):
        setup, _ = setup_with(job_stockMode=Parameter(expression="'default'"))
        self.assertIn("no parameter job_stockSolid", stated.choose_stock(setup, "Stock:1"))


def cam_setup(name, ops=(), made=False, **params):
    """A setup as `look` reads it: its operations, the kit's mark where `made`, and `params`."""
    return SimpleNamespace(name=name, attributes=Attributes(**({stated.MADE: "import"} if made else {})),
                           allOperations=Items(ops), parameters=SimpleNamespace(itemByName=params.get),
                           isSuppressed=False)


def path(entity):
    return f"{entity}:1"


def frame_of(setup):
    return {"origin": [0.0, 0.0, 20.0000004], "x_axis": [1.0, 0.0, 0.0], "z_axis": [0.0, 0.0, 1.0]}


class MarkTargets(unittest.TestCase):
    def setUp(self):
        self.ops = [Operation("1 Face", made=True), Operation("My drill")]
        self.setups = [cam_setup("Op1", self.ops), cam_setup("Op2"), cam_setup("Twin"), cam_setup("Twin")]

    def test_named_setups_and_operations_are_resolved(self):
        out = stated.mark_targets(self.setups, ["Op2"], [["Op1", "My drill"]])
        self.assertEqual(out, [("setups", "Op2", self.setups[1]), ("operations", ["Op1", "My drill"], self.ops[1])])

    def test_every_unknown_or_ambiguous_name_is_refused_at_once(self):
        with self.assertRaises(ValueError) as caught:
            stated.mark_targets(self.setups, ["Op7", "Twin"], [["Op1", "Drill"], ["Op1"]])
        why = str(caught.exception)
        self.assertTrue(why.startswith("nothing was marked: "))
        self.assertIn("no setups named 'Op7' (setups: Op1, Op2, Twin, Twin)", why)
        self.assertIn("2 setups named 'Twin'", why)
        self.assertIn("no operations named 'Drill' in setup 'Op1' (operations: 1 Face, My drill)", why)
        self.assertIn("operations[1] is not [setup name, operation name]", why)

    def test_nothing_named_or_not_a_list_is_refused(self):
        for names, pairs in ((None, None), ([], []), ("Op1", None)):
            with self.assertRaises(ValueError):
                stated.mark_targets(self.setups, names, pairs)

    def test_names_are_matched_exactly_as_fusion_has_them(self):
        spaced = cam_setup(" Op1/a ", [Operation(" drill ")])
        out = stated.mark_targets(self.setups + [spaced], [" Op1/a "], [[" Op1/a ", " drill "]])
        self.assertEqual([said for _, said, _ in out], [" Op1/a ", [" Op1/a ", " drill "]])
        with self.assertRaisesRegex(ValueError, "^nothing was unmarked: no setups named 'Op1/a'"):
            stated.mark_targets(self.setups + [spaced], ["Op1/a"], None, doing="unmark")

    def test_who_made_it_and_an_agents_mark_taken_off(self):
        agent = Operation("agent drill")
        stated.mark(agent, stated.BY_AGENT)
        made = [stated.made_by(e) for e in (Operation("mine"), Operation("1 Face", made=True), agent)]
        self.assertEqual(made, ["person", "kit", "agent"])
        odd = SimpleNamespace(attributes=Attributes(made="other"))
        self.assertEqual(stated.made_by(odd), "kit")
        stated.unmark(agent)
        self.assertEqual(stated.made_by(agent), "person")


class SetupFacts(unittest.TestCase):
    def test_a_persons_setup_with_fixtures_and_solid_stock(self):
        setup = cam_setup("Op1", [Operation("1 Face", made=True), Operation("my contour")],
                          wcs_orientation_mode=Parameter(expression="'axesZX'"),
                          job_stockMode=Parameter(expression="'solid'"), job_stockSolid=Parameter(["Stock"]),
                          job_fixtureGroup=Parameter(True), job_fixture=Parameter(["Vise", "Jaw"]))
        self.assertEqual(stated.setup_facts(setup, frame_of, path), {
            "name": "Op1", "operations": 2, "wcsMode": "axesZX", "madeBy": "person", "kitOperations": 1,
            "ownOperations": 1, "direction": [0.0, 0.0, 1.0],
            "frame": {"origin": [0.0, 0.0, 20.0], "x_axis": [1.0, 0.0, 0.0], "z_axis": [0.0, 0.0, 1.0]},
            "stock": {"mode": "solid", "body": "Stock:1"}, "fixtures": ["Vise:1", "Jaw:1"], "suppressed": False})

    def test_what_fusion_will_not_read_is_none_and_fixtures_off_are_none_selected(self):
        def no_frame(setup):
            raise RuntimeError("3 : no WCS")
        setup = cam_setup("1 +Z", made=True, job_stockMode=Parameter(expression="'default'"),
                          job_fixtureGroup=Parameter(False), job_fixture=Parameter(["Vise"]))
        row = stated.setup_facts(setup, no_frame, path)
        self.assertEqual((row["madeBy"], row["wcsMode"], row["direction"], row["frame"], row["frameNote"]),
                         ("kit", None, None, None, "Fusion did not read this setup's WCS: 3 : no WCS"))
        self.assertEqual((row["stock"], row["fixtures"]), ({"mode": "default", "body": None}, []))
        bare = stated.setup_facts(cam_setup("Op2"), frame_of, path)
        self.assertEqual((bare["stock"], bare["fixtures"]), (None, None))
        several = cam_setup("Op3", job_stockMode=Parameter(expression="'solid'"), job_stockSolid=Parameter(["A", "B"]))
        self.assertEqual(stated.setup_stock(several, path), {"mode": "solid", "body": ["A:1", "B:1"]})

    def test_a_fixture_whose_path_cannot_be_read_is_a_question_mark_and_still_warns(self):
        def some(entity):
            if entity == "Ghost":
                raise RuntimeError("3 : no path")
            return path(entity)
        setup = cam_setup("Op1", job_fixtureGroup=Parameter(True), job_fixture=Parameter(["Vise", "Ghost"]))
        self.assertEqual(stated.setup_fixtures(setup, some), ["Vise:1", "?"])
        unread = cam_setup("Op2", job_fixtureGroup=Parameter(True), job_fixture=Parameter(None))
        self.assertEqual(stated.setup_fixtures(unread, some), ["?"])
        held = stated.workholding([{"name": "Op2", "madeBy": "kit", "fixtures": ["?"]}])
        self.assertEqual(held["setupsWithFixtures"], ["Op2"])

    def test_a_setup_that_raises_is_listed_with_its_error_and_the_rest_are_read(self):
        class Broken:
            name = "Op1"
            attributes = Attributes()

            @property
            def allOperations(self):
                raise RuntimeError("3 : InternalValidationError\n  at line 2")
        rows = stated.all_setup_facts([Broken(), cam_setup("Op2")], frame_of, path)
        self.assertEqual(rows[0], {"name": "Op1", "error": "3 : InternalValidationError at line 2"})
        self.assertEqual((rows[1]["name"], rows[1]["madeBy"]), ("Op2", "person"))
        self.assertIsNone(stated.cam_note(rows[:1]))
        self.assertIsNone(stated.workholding(rows[:1]))

    def rows(self):
        return [{"name": "Op1", "madeBy": "person", "fixtures": ["Vise:1"]},
                {"name": "Op2", "madeBy": "person", "fixtures": []},
                {"name": "1 +Z", "madeBy": "kit", "fixtures": ["Clamp:1"]},
                {"name": "Agent rough", "madeBy": "agent", "fixtures": []}]

    def test_the_cam_note_names_the_persons_setups_and_their_fixtures(self):
        self.assertEqual(stated.cam_note(self.rows()),
                         "2 setups here are the person's own (Op1, Op2); 1 has fixtures (Op1). A load deletes or "
                         "changes none of them unless its setups name it, and removes from them only operations "
                         "the kit made.")
        self.assertIn("1 setup here is the person's own (Op2); none has fixtures selected", stated.cam_note(self.rows()[1:]))
        self.assertIsNone(stated.cam_note(self.rows()[2:]))  # a kit's or an agent's setup is not the person's

    def test_workholding_says_toolpath_did_not_consider_it(self):
        held = stated.workholding(self.rows())
        self.assertEqual({k: v for k, v in held.items() if k != "note"},
                         {"consideredByToolpath": False, "setupsWithFixtures": ["Op1", "1 +Z"],
                          "personSetups": ["Op1", "Op2"]})
        self.assertEqual(held["note"], "Toolpath planned this without the fixtures selected in Op1, 1 +Z: it plans "
                                       "with its own synthetic vise, a vacuum table or nothing, so the plan does not "
                                       "check clearance from them.")
        self.assertIn("without any workholding of the person's own setups (Op2)",
                      stated.workholding(self.rows()[1:2])["note"])
        self.assertIsNone(stated.workholding([{"name": "1 +Z", "madeBy": "kit", "fixtures": []}]))


class SetupRows(unittest.TestCase):
    def test_a_setup_made_or_filled_says_what_was_set(self):
        made = stated.setup_row("Op1", [0, 0, 1], True, TOP, {"size": [1, 1, 1]}, None)
        self.assertEqual(made, {"name": "Op1", "planned": [0, 0, 1], "made": True, "frame": TOP,
                                "stock": "box", "fixtures": "none"})
        self.assertEqual(stated.setup_row("Op2", [0, 0, -1], True, BOTTOM, None, "selected")["stock"], "previous")
        filled = stated.setup_row("Op1", [0, 0, 1], False, TOP, object(), "selected", "off")
        self.assertEqual((filled["filled"], filled["stock"], filled["fixtures"], filled["changed"], filled["error"]),
                         (True, "selected", "selected", ["stock", "fixtures"], "off"))
        kept = stated.setup_row("Op1", [0, 0, 1], False, TOP, None, None)
        self.assertEqual((kept["stock"], kept["fixtures"], "changed" in kept), ("kept", "kept", False))
        self.assertEqual(stated.setup_row("Op1", [0, 0, 1], False, TOP, "previous", None)["stock"], "previous")

    def test_what_was_not_set_is_an_error_and_a_plans_frame_read_otherwise_a_note(self):
        row = stated.setup_row("Op1", [0, 0, 1], False, TOP, object(), "no job_fixture", frame_note="read otherwise",
                               stock_error="refused")
        self.assertEqual((row["stock"], row["fixtures"], row["frameNote"], "changed" in row, "error" in row),
                         ({"error": "refused"}, {"error": "no job_fixture"}, "read otherwise", False, False))
        errors = stated.row_errors([row, stated.setup_row("Op2", [0, 0, -1], True, BOTTOM, None, None, "frame off")])
        self.assertEqual(len(errors), 3)
        self.assertIn("setup 'Op1': its stock was not set and is as it was (refused)", errors[0])
        self.assertIn("setup 'Op1': its fixtures was not set", errors[1])
        self.assertEqual(errors[2], "frame off")

    def test_the_loader_names_what_was_selected(self):
        rows = [stated.setup_row("Op1", [0.0, 0.0, 1.0], True, TOP, object(), "selected"),
                stated.setup_row("2 −Z", [0.0, 0.0, -1.0], True, BOTTOM, None, None)]
        out = stated.described(rows, [([0.0, 0.0, 1.0], {"body": "Stock:1/Stock"}, ["Vise:1"])])
        self.assertEqual((out[0]["stock"], out[0]["fixtures"]), ({"body": "Stock:1/Stock"}, ["Vise:1"]))
        self.assertEqual(out[1], rows[1])


if __name__ == "__main__":
    unittest.main()
