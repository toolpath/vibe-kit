"""The user's own setups, against Fusion itself: which a calculation of a body states, what it
reads off each, and an import filling them in their WCS, each test in documents of its own:

    python3 devtools/fusion.py test fusion_tests/test_setups.py

Lengths are Fusion's cm, but where the export and the statements state mm.
"""

import json
import math
import os
import tempfile
import unittest
import zipfile

import adsk.cam
import adsk.core
import adsk.fusion

from fusion_tests.support import box, moved, new_design
from tp_import import fusion, plan, step

app = adsk.core.Application.get()
TOL = 1e-6
# A 40 × 30 × 20 mm block from the origin, faced from 21 mm down to its top at 20.
BLOCK_CM = ([0, 0, 0], [4, 3, 2])
PART_WCS = {"origin": [0.0, 0.0, 0.0], "x_axis": [1.0, 0.0, 0.0], "z_axis": [0.0, 0.0, 1.0]}
FACE_MILL = {
    "kind": "FlatEndmill",
    "name": "FlatSynth d19.0500 l42.8625",
    "geometry": {
        "diameter": 19.05, "bottom_diameter": 19.05, "flute_length": 42.8625, "flutes": 3,
        "length_below_holder": 42.8625, "shaft": [],
        "holder": [{"bottom_diameter": 25.4, "thickness": 50.8, "top_diameter": 25.4}],
    },
}


# The export's WCS from below: the part's own origin, its x the part's -x.
BOTTOM_WCS = {"origin": [0.0, 0.0, 0.0], "x_axis": [-1.0, 0.0, 0.0], "z_axis": [0.0, 0.0, -1.0]}


def face_pass(setup=0):
    """A face of the block's top from 21 mm, its passes along the part's x; or in setup 1, from
    below, of its bottom from 1 mm under it."""
    if setup == 0:
        outline = {"is_closed": True, "z": 20.0, "vertexes": [[0, 0, 0], [40, 0, 0], [40, 30, 0], [0, 30, 0]]}
        heights = {"top": 21.0, "bottom": 20.0, "clearance": 26.0, "feed_distance": 0.5}
    else:
        outline = {"is_closed": True, "z": 0.0, "vertexes": [[0, 0, 0], [-40, 0, 0], [-40, 30, 0], [0, 30, 0]]}
        heights = {"top": 1.0, "bottom": 0.0, "clearance": 6.0, "feed_distance": 0.5}
    return {
        "setup": setup, "intent": "FacingRough", "features": ["f"], "tool": "fm", "is_through": False,
        "axial_stock_to_leave": 0.0, "radial_stock_to_leave": 0.0, "tolerance": 0.0254,
        "heights": heights,
        "feeds": {"spindle_rpm": 5000.0, "cutting_feed_rate": 2900.0, "plunge_feed_rate": 2900.0, "retract": {"kind": "Rapid"}},
        "leads": {}, "cut_direction": "Both",
        "tactic": {
            "family": "Face", "layers": 1, "outlines": [outline], "pass_angle_deg": 0.0,
            "pass_extension": 10.0, "side_extension": 0.0, "stepover": 16.0,
        },
    }


def export_of(test, body, from_below=False, more=()):
    """A planned job facing the block in a setup along +Z, in the part's own WCS, and where
    `from_below`, then in one along -Z, then in each of `more`'s `(setup, pass)`, as a CAM export:
    the body written as its part."""
    folder = tempfile.mkdtemp(prefix="tp-test-")
    part = os.path.join(folder, "part.step")
    step.export_body(body, part)
    job = {
        "format": 2,
        "units": {"length": "mm", "angle": "deg"},
        "part": {"step": "part.step"},
        "initial_stock": {"bounds": {"min": [0, 0, 0], "max": [40, 30, 21]}},
        "milling": {"is_calculated": False, "rapid_feed_rate": 5000.0, "fixture_clearance": {"axial": 0.254, "radial": 1.27}},
        "tools": {"fm": FACE_MILL},
        "features": {"f": {"direction": [0, 0, 1], "type": "Face"}},
        "setups": [{"process": "Milling", "direction": [0.0, 0.0, 1.0], "wcs": PART_WCS}],
        "actions": [face_pass()],
    }
    if from_below:
        job["setups"].append({"process": "Milling", "direction": [0.0, 0.0, -1.0], "wcs": BOTTOM_WCS})
        job["actions"].append(face_pass(1))
    for setup, pass_ in more:
        job["setups"].append(setup)
        job["actions"].append(pass_)
    path = os.path.join(folder, "job.tp.artifact")
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("manifest.json", json.dumps({"artifact": "cam_export", "format_version": 2}))
        z.writestr("job.json", json.dumps(job))
        z.write(part, "part.step")
    job = plan.Plan(path)
    test.addCleanup(job.zip.close)
    return job


def cam(design):
    """The design's CAM product, made by showing Manufacture."""
    design.parentDocument.activate()
    app.userInterface.workspaces.itemById("CAMEnvironment").activate()
    return adsk.cam.CAM.cast(design.parentDocument.products.itemByProductType("CAMProductType"))


def setup_on(design, models, wcs=None, kind=adsk.cam.OperationTypes.MillingOperation, name=None):
    """A setup of `models` the way a user makes one, its WCS at `wcs` where given."""
    setups = cam(design).setups
    setup_input = setups.createInput(kind)
    setup_input.models = models
    if name:
        setup_input.name = name
    setup = setups.add(setup_input)
    if wcs is not None:
        fusion.set_wcs(setup, wcs, fusion.geometry_component(design, setup.name))
    return setup


def operations_of(setup):
    return [setup.operations.item(i) for i in range(setup.operations.count)]


class Statements(unittest.TestCase):
    def test_a_setup_states_its_wcs_in_part_mm_and_its_z_as_its_direction(self):
        design = new_design(self)
        body = box(design.rootComponent, *BLOCK_CM)
        wcs = {"origin": [10.0, 5.0, 20.0], "x_axis": [0.0, 1.0, 0.0], "z_axis": [0.0, 0.0, -1.0]}
        setup = setup_on(design, [body], wcs, name="Op2 bottom")
        stated = fusion.setup_statement(setup)
        self.assertEqual((stated["id"], stated["name"]), (setup.operationId, "Op2 bottom"))
        for key in ("origin", "x_axis", "z_axis"):
            for a, e in zip(stated["wcs"][key], wcs[key]):
                self.assertAlmostEqual(a, e, delta=TOL, msg=f"{key}: {stated['wcs'][key]} != {wcs[key]}")
        self.assertEqual(stated["direction"], stated["wcs"]["z_axis"])
        self.assertEqual(fusion.find_setup(design, stated).name, "Op2 bottom")
        # Gone, the setup is found by its name, as one an import made again in its place is.
        renamed = dict(stated, id=stated["id"] + 1000)
        self.assertEqual(fusion.find_setup(design, renamed).operationId, setup.operationId)
        self.assertIsNone(fusion.find_setup(design, dict(renamed, name="Op9")))

    def test_a_body_states_its_milling_setups_in_browser_order(self):
        design = new_design(self)
        root = design.rootComponent
        occ = root.occurrences.addNewComponent(moved(30, (5, 0, 0)))
        body = box(occ.component, *BLOCK_CM)
        other = box(root, [10, 0, 0], [1, 1, 1])
        held = body.createForAssemblyContext(occ)
        first = setup_on(design, [held], name="first")
        setup_on(design, [other], name="another body's")
        whole = setup_on(design, [occ], name="its occurrence")
        suppressed = setup_on(design, [held], name="suppressed")
        # Fusion suppresses no empty setup.
        fusion.note(suppressed, "kept", "kept", {"operations": []})
        suppressed.isSuppressed = True
        setup_on(design, [held], kind=adsk.cam.OperationTypes.TurningOperation, name="turning")
        last = setup_on(design, [held, other], name="with another")
        names = [s.name for s in fusion.body_setups(held)]
        self.assertEqual(names, [first.name, whole.name, last.name])
        self.assertEqual([s.name for s in fusion.body_setups(other)], ["another body's", "with another"])

    def test_each_occurrence_of_a_component_states_its_own_setups(self):
        design = new_design(self)
        root = design.rootComponent
        a = root.occurrences.addNewComponent(moved(0, (0, 0, 0)))
        body = box(a.component, *BLOCK_CM)
        b = root.occurrences.addExistingComponent(a.component, moved(0, (10, 0, 0)))
        in_a, in_b = body.createForAssemblyContext(a), body.createForAssemblyContext(b)
        setup_on(design, [in_a], name="A")
        setup_on(design, [b], name="B's occurrence")
        setup_on(design, [in_b], name="B")
        self.assertEqual([s.name for s in fusion.body_setups(in_a)], ["A"])
        self.assertEqual([s.name for s in fusion.body_setups(in_b)], ["B's occurrence", "B"])
        # The body as its component holds it, placed nowhere, is in neither.
        self.assertEqual(fusion.body_setups(body), [])

    def test_a_design_never_shown_in_manufacture_states_none(self):
        design = new_design(self)
        self.assertEqual(fusion.body_setups(box(design.rootComponent, *BLOCK_CM)), [])


class Filling(unittest.TestCase):
    def setUp(self):
        self.design = new_design(self)
        self.body = box(self.design.rootComponent, *BLOCK_CM)
        self.job = export_of(self, self.body)

    def stated(self, setup, wcs=None):
        return [{"planned": [0.0, 0.0, 1.0], "name": "Op1", "wcs": wcs or PART_WCS, "setup": setup}]

    def test_the_users_setup_takes_the_operations_in_its_own_wcs(self):
        # The user's WCS on the block's top corner, its x along the part's y.
        wcs = {"origin": [40.0, 0.0, 20.0], "x_axis": [0.0, 1.0, 0.0], "z_axis": [0.0, 0.0, 1.0]}
        setup = setup_on(self.design, [self.body], wcs, name="Op1")
        stock_mode = setup.parameters.itemByName("job_stockMode").expression
        summary = fusion.populate(self.body, self.job, generate=False, stated=self.stated(setup))
        self.assertEqual([s["setup"] for s in summary], ["Op1"])
        self.assertEqual(cam(self.design).setups.count, 1)
        [_, face] = operations_of(setup)
        self.assertEqual(face.strategy, "face")
        # Faced from 1 mm over the user's origin down to it.
        heights = {h: face.parameters.itemByName(f"{h}_offset").value.value for h in ("topHeight", "bottomHeight")}
        self.assertAlmostEqual(heights["topHeight"], 0.1, delta=TOL)
        self.assertAlmostEqual(heights["bottomHeight"], 0.0, delta=TOL)
        # Along the part's x, which is the user's -y. Fusion's value is in degrees here, where its
        # heights' are in cm.
        angle = math.radians(face.parameters.itemByName("passAngle").value.value)
        self.assertAlmostEqual(math.cos(angle), 0.0, delta=TOL)
        self.assertAlmostEqual(math.sin(angle), -1.0, delta=TOL)
        # The user's setup keeps its own WCS and stock.
        frame = fusion.setup_frame(setup)
        for key in ("origin", "x_axis", "z_axis"):
            for a, e in zip(frame[key], wcs[key]):
                self.assertAlmostEqual(a, e, delta=TOL)
        self.assertEqual(setup.parameters.itemByName("job_stockMode").expression, stock_mode)

    def test_clearing_the_users_setup_deletes_what_it_held(self):
        setup = setup_on(self.design, [self.body], PART_WCS, name="Op1")
        fusion.populate(self.body, self.job, generate=False, stated=self.stated(setup))
        fusion.populate(self.body, self.job, generate=False, stated=self.stated(setup), clear_stated=True)
        self.assertEqual([op.strategy for op in operations_of(setup)], ["manual", "face"])

    def test_a_users_setup_turned_since_leaves_the_operations_a_setup_of_their_own(self):
        turned = {"origin": [0.0, 0.0, 0.0], "x_axis": [1.0, 0.0, 0.0], "z_axis": [0.0, 0.0, -1.0]}
        setup = setup_on(self.design, [self.body], turned, name="Op1")
        summary = fusion.populate(self.body, self.job, generate=False, stated=self.stated(setup))
        self.assertEqual(operations_of(setup), [])
        made = cam(self.design).setups.item(1)
        self.assertEqual(summary[0]["setup"], made.name)
        note = operations_of(made)[0]
        self.assertEqual(note.name, "Not in your setup (note)")
        self.assertIn("Op1 no longer machines from +Z", note.parameters.itemByName("comment").expression)

    def test_a_setup_made_again_stands_in_the_export_order_among_the_users(self):
        job = export_of(self, self.body, from_below=True)
        below = {"origin": [40.0, 0.0, 0.0], "x_axis": [-1.0, 0.0, 0.0], "z_axis": [0.0, 0.0, -1.0]}
        op2 = setup_on(self.design, [self.body], below, name="Op2")
        stated = self.stated(None) + [{"planned": [0.0, 0.0, -1.0], "name": "Op2", "wcs": below, "setup": op2}]
        fusion.populate(self.body, job, generate=False, stated=stated)
        setups = cam(self.design).setups
        self.assertEqual([setups.item(i).name for i in range(setups.count)], ["Op1", "Op2"])
        self.assertTrue(fusion.is_made(setups.item(0)))
        self.assertFalse(fusion.is_made(op2))

    def test_a_reimport_clearing_the_users_setups_deletes_what_imports_made_beside_them(self):
        job = export_of(self, self.body, from_below=True)
        op1 = setup_on(self.design, [self.body], PART_WCS, name="Op1")
        # Op1 alone stated, Toolpath adding the setup from below.
        fusion.populate(self.body, job, generate=False, stated=self.stated(op1))
        setups = cam(self.design).setups
        self.assertEqual(setups.count, 2)
        made = setups.item(1)
        self.assertEqual([s.name for s in fusion.made_beside(self.body, [op1])], [made.name])
        fusion.populate(self.body, job, generate=False, stated=self.stated(op1), clear_stated=True)
        self.assertEqual(setups.count, 2)
        self.assertEqual([op.strategy for op in operations_of(op1)], ["manual", "face"])
        self.assertEqual([op.strategy for op in operations_of(setups.item(1))], ["manual", "face"])

    def test_a_users_setup_that_is_gone_is_made_again_under_its_name_and_wcs(self):
        wcs = {"origin": [0.0, 30.0, 20.0], "x_axis": [-1.0, 0.0, 0.0], "z_axis": [0.0, 0.0, 1.0]}
        summary = fusion.populate(self.body, self.job, generate=False, stated=self.stated(None, wcs))
        made = cam(self.design).setups.item(0)
        self.assertEqual((summary[0]["setup"], made.name), ("Op1", "Op1"))
        frame = fusion.setup_frame(made)
        for key in ("origin", "x_axis", "z_axis"):
            for a, e in zip(frame[key], wcs[key]):
                self.assertAlmostEqual(a, e, delta=TOL)
        self.assertEqual([op.strategy for op in operations_of(made)], ["manual", "face"])
