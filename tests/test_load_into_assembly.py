"""`loader.load` into the person's own document, against a fake of Fusion's API: the part named by
its path, a linked part copied, the setups stated resolved, every refusal before anything
changes, the importer's own `populate` building setups and notes into a fake CAM, and what a later
load deletes. Fusion itself is never called. The fake is strict where the kit could misuse the
API: an attribute Fusion will not take, folders holding operations, a delete that fails, a
selection Fusion refuses or drops.

    python3 -m unittest discover tests
"""

import json
import os
import sys
import tempfile
import types
import unittest
import zipfile
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import loader  # noqa: E402
import tp_import  # noqa: E402
from fusion_fakes import Attributes, Items, Operation, Parameter  # noqa: E402
from tp_import import plan, stated  # noqa: E402

MILLING = "milling"
TOP = {"origin": [0.0, 0.0, 20.0], "x_axis": [1.0, 0.0, 0.0], "z_axis": [0.0, 0.0, 1.0]}
BOTTOM = {"origin": [0.0, 0.0, 0.0], "x_axis": [-1.0, 0.0, 0.0], "z_axis": [0.0, 0.0, -1.0]}
# What Fusion read back for a setup made by model orientation with Z flipped (Fusion 2707.1.23).
UNFLIPPED = dict(BOTTOM, z_axis=[0.0, 0.0, 1.0])


class Bodies(Items):
    """A component's bodies, which `add`s one as Fusion does."""

    def add(self, body, feature=None):
        self.append(SimpleNamespace(name="body", attributes=Attributes()))
        return self[-1]


class Doc:
    def __init__(self, creation_id, name):
        self.creationId, self.name = creation_id, name


class Design:
    def __init__(self, doc, cam=None):
        self.parentDocument = doc
        self.designIntent = "assembly"
        self.designType = "parametric"
        self.rootComponent = Component("root", self)
        products = {"DesignProductType": self, "CAMProductType": cam}
        doc.products = SimpleNamespace(itemByProductType=products.get)


class Occurrences(Items):
    """A component's occurrences, which makes new ones as Fusion does."""

    def __init__(self, design):
        super().__init__()
        self.design = design

    def addNewComponent(self, matrix):
        return Occurrence(None, Component("Component1", self.design), self)


class Component:
    def __init__(self, name, design):
        self.name, self.parentDesign = name, design
        self.entityToken = f"component-{id(self)}"
        self.bRepBodies = Bodies()
        self.occurrences = Occurrences(design)
        self.customGraphicsGroups = Items()
        self.sketches = mock.MagicMock()
        self.features = mock.MagicMock()
        self.xYConstructionPlane = object()

    @property
    def allOccurrences(self):
        found = Items()

        def walk(occurrences):
            for occ in occurrences:
                found.append(occ)
                walk(occ.childOccurrences)
        walk(self.occurrences)
        return found


class Body:
    def __init__(self, name, component, context=None):
        self.name, self.parentComponent, self.assemblyContext = name, component, context
        self.isSolid = True
        self.attributes = Attributes()
        self.nativeObject = None
        self.entityToken = name

    def createForAssemblyContext(self, occ):
        proxy = Body(self.name, self.parentComponent, occ)
        proxy.attributes = self.attributes
        return proxy


def vectors(frame):
    """A frame as `getAsCoordinateSystem` answers it: origin, x, y, z, each with `length`."""
    def vector(v):
        return SimpleNamespace(x=v[0], y=v[1], z=v[2], length=sum(c * c for c in v) ** 0.5)
    x, z = frame["x_axis"], frame["z_axis"]
    y = [z[1] * x[2] - z[2] * x[1], z[2] * x[0] - z[0] * x[2], z[0] * x[1] - z[1] * x[0]]
    return tuple(vector(v) for v in (frame["origin"], x, y, z))


class Occurrence:
    """An occurrence in `holder` (its parent's children, or the root's occurrences), named
    `name`, else after its component as Fusion names one."""

    def __init__(self, name, component, holder, parent=None, referenced=False, placed=None):
        self.given, self.component, self.assemblyContext = name, component, parent
        self.isReferencedComponent = referenced
        self.childOccurrences = Items()
        self.holder = holder
        origin, x, y, z = placed or ([0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1])
        self.transform2 = SimpleNamespace(getAsCoordinateSystem=lambda: vectors(
            {"origin": origin, "x_axis": x, "z_axis": z})[:1] + tuple(
            SimpleNamespace(x=v[0], y=v[1], z=v[2]) for v in (x, y, z)))
        holder.append(self)

    @property
    def name(self):
        return self.given or f"{self.component.name}:1"

    @property
    def fullPathName(self):
        return self.name

    @property
    def bRepBodies(self):
        return Items(b.createForAssemblyContext(self) for b in self.component.bRepBodies)

    def deleteMe(self):
        self.holder.remove(self)
        return True


def setup_parameters(mode, refuse):
    lists = ("wcs_orientation_axisZ", "wcs_orientation_axisX", "wcs_origin_point", "job_stockSolid", "job_fixture")
    params = {name: Parameter([], refuse=refuse.get(name)) for name in lists}
    params.update({name: Parameter(False) for name in (
        "wcs_orientation_flipX", "wcs_orientation_flipZ", "job_continueMachining", "job_fixtureGroup")})
    params["wcs_orientation_mode"] = Parameter(expression=mode)
    params["wcs_origin_mode"] = Parameter(expression="'modelOrigin'")
    params["job_stockMode"] = Parameter(expression="'default'")
    return params


class OperationInput:
    def __init__(self, strategy):
        self.strategy = strategy
        self.displayName = None
        params = {"manualType": Parameter(expression="'stop'"), "comment": Parameter(expression="")}
        self.parameters = SimpleNamespace(itemByName=params.get)


class Operations(Items):
    def __init__(self, setup):
        super().__init__()
        self.setup = setup

    def createInput(self, strategy):
        return OperationInput(strategy)

    def add(self, op_input):
        self.append(Operation(op_input.displayName, op_input.strategy, holder=self, cam=self.setup.cam))
        return self[-1]


class Setup:
    """A milling setup in `cam`; its WCS reads as `cam.frames` has its name, else TOP."""

    def __init__(self, name, cam, made=False, mode="'axesZX'", kind=MILLING):
        self.name, self.cam, self.operationType = name, cam, kind
        self.operationId = id(self)
        self.attributes = Attributes()
        if made:
            stated.mark(self)
        self.operations = Operations(self)
        self.folders = []
        self.params = setup_parameters(mode, cam.refuse)
        self.parameters = SimpleNamespace(itemByName=self.params.get)
        self.isSuppressed = False
        self.models = Items()
        self.deleted = False

    @property
    def children(self):
        return Items(list(self.operations) + self.folders)

    @property
    def allOperations(self):
        return Items(list(self.operations) + [op for f in self.folders for op in f.operations])

    @property
    def workCoordinateSystem(self):
        return SimpleNamespace(getAsCoordinateSystem=lambda: vectors(self.cam.frames.get(self.name, TOP)))

    def moveAfter(self, other):
        pass

    def moveBefore(self, other):
        pass

    def deleteMe(self):
        self.deleted = True
        self.cam.setups.remove(self)
        return True


class SetupList(Items):
    def __init__(self, cam):
        super().__init__()
        self.cam = cam

    def createInput(self, kind):
        return SimpleNamespace(name=None, models=None, kind=kind)

    def add(self, setup_input):
        self.append(Setup(setup_input.name, self.cam))
        return self[-1]


class Cam:
    """A CAM product: its setups, the frame each reads as, and what Fusion refuses."""

    def __init__(self):
        self.setups = SetupList(self)
        self.frames = {}
        self.refuse = {}
        self.refuse_marks = False
        self.refuse_deletes = False
        self.generated = []

    @property
    def allOperations(self):
        return Items(op for s in self.setups for op in s.allOperations)

    def generateToolpath(self, operations):
        self.generated.append([op.name for op in operations])


def fake_adsk(app):
    """The `adsk` modules, as far as the loader and the importer read them here."""
    def caster(kind):
        return staticmethod(lambda x: x if isinstance(x, kind) else None)

    core = types.ModuleType("adsk.core")
    core.Application = SimpleNamespace(get=lambda: app)
    core.ActiveSelectionEventHandler = object
    core.Matrix3D = mock.MagicMock()
    matrix = core.Matrix3D.create.return_value
    matrix.getAsCoordinateSystem.return_value = (matrix, matrix, matrix, matrix)
    for name in ("Point3D", "Vector3D", "OrientedBoundingBox3D", "ObjectCollection", "DocumentTypes"):
        setattr(core, name, mock.MagicMock())
    fusion = types.ModuleType("adsk.fusion")
    fusion.BRepBody = type("BRepBody", (), {"cast": caster(Body)})
    fusion.Occurrence = type("Occurrence", (), {"cast": caster(Occurrence)})
    fusion.Design = type("Design", (), {"cast": staticmethod(lambda x: x)})
    fusion.DesignIntentTypes = SimpleNamespace(PartDesignIntentType="part", HybridDesignIntentType="hybrid")
    fusion.DesignTypes = SimpleNamespace(DirectDesignType="direct", ParametricDesignType="parametric")
    fusion.TemporaryBRepManager = mock.MagicMock()
    cam = types.ModuleType("adsk.cam")
    cam.CAM = type("CAM", (), {"cast": staticmethod(lambda x: x)})
    cam.OperationTypes = SimpleNamespace(MillingOperation=MILLING, TurningOperation="turning")
    adsk = types.ModuleType("adsk")
    adsk.core, adsk.fusion, adsk.cam = core, fusion, cam
    return {"adsk": adsk, "adsk.core": core, "adsk.fusion": fusion, "adsk.cam": cam}


JOB_SETUPS = [{"process": "Milling", "direction": [0.0, 0.0, 1.0], "wcs": TOP},
              {"process": "Milling", "direction": [0.0, 0.0, -1.0], "wcs": BOTTOM}]


# The tool every action of an export here cuts with.
TOOL = {"name": "6 mm flat", "kind": "FlatEndmill", "geometry": {"diameter": 6.0}}


def export(setups, actions=(), tool_frames=None, calculated=False):
    """A planned job of `setups` and `actions`, none by default, as an export: every setup a load
    makes gets its "Not calculated" note, an operation. With `tool_frames`, the export states them;
    `calculated`, a calculated job's, has no such note."""
    path = os.path.join(tempfile.mkdtemp(), "run-1", "cam-export.zip")
    os.makedirs(os.path.dirname(path))
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("manifest.json", json.dumps({"artifact": "cam_export", "format_version": 2}))
        z.writestr("job.json", json.dumps({
            "setups": setups, "tools": {a["tool"]: TOOL for a in actions}, "actions": list(actions), "part": {"step": "part.step"},
            "initial_stock": {"bounds": {"min": [0, 0, 0], "max": [40, 30, 21]}},
            "milling": {"is_calculated": calculated}, **({"tool_frames": tool_frames} if tool_frames else {})}))
    return path


class InFusion(unittest.TestCase):
    """A document: the root holds the body Stock; Part:1 holds Rail; Frame:1, a linked design's,
    holds Rail_Bottom; Vise:1, moved, holds Jaw. Op1 is the person's setup, by axes; Op9 by model
    orientation; "1 +Z" one an earlier load made."""

    def setUp(self):
        self.doc = Doc("doc-a", "Fixture plate v3")
        self.cam = Cam()
        self.setups = self.cam.setups
        self.setups.extend([Setup("Op1", self.cam), Setup("Op9", self.cam, mode="'modelOrientation'"),
                            Setup("1 +Z", self.cam, made=True)])
        self.design = Design(self.doc, self.cam)
        root = self.design.rootComponent
        root.bRepBodies.append(Body("Stock", root))
        part = Component("Part", self.design)
        part.bRepBodies.append(Body("Rail", part))
        self.part = Occurrence("Part:1", part, root.occurrences)
        linked = Design(Doc("doc-b", "11x11 frame"))
        frame = Component("Frame", linked)
        frame.bRepBodies.append(Body("Rail_Bottom", frame))
        self.frame = Occurrence("Frame:1", frame, root.occurrences, referenced=True)
        vise = Component("Vise", self.design)
        vise.bRepBodies.append(Body("Jaw", vise))
        self.vise = Occurrence("Vise:1", vise, root.occurrences, placed=([5, -2, 1.5], [0, 1, 0], [-1, 0, 0], [0, 0, 1]))
        self.app = SimpleNamespace(activeDocument=self.doc, userInterface=mock.MagicMock())
        modules = fake_adsk(self.app)
        for name in ("tp_import.fusion", "tp_import.step"):
            modules[name] = None
        patcher = mock.patch.dict(sys.modules, modules)
        patcher.start()
        for name in ("tp_import.fusion", "tp_import.step"):
            del sys.modules[name]
        self.addCleanup(patcher.stop)
        self.addCleanup(lambda: [tp_import.__dict__.pop(n, None) for n in ("fusion", "step")])
        self.addCleanup(lambda: sys.__dict__.pop("_tp_preview_follower", None))
        from tp_import import fusion
        self.fusion = fusion
        for patch in (mock.patch.object(loader, "active_design", lambda: self.design),
                      mock.patch.object(loader, "active_document_name", lambda: self.doc.name)):
            patch.start()
            self.addCleanup(patch.stop)
        self.export = export(JOB_SETUPS)
        self.result = os.path.join(os.path.dirname(self.export), "fusion", "import.json")
        self.job = SimpleNamespace(job={"setups": JOB_SETUPS})

    def prepare(self, part=None, local_copy=None, setups=None):
        return loader.prepare_load(self.job, part, local_copy, setups)

    def refused(self, **kwargs):
        with self.assertRaises(ValueError) as caught:
            self.prepare(**kwargs)
        return caught.exception

    def load(self, **kwargs):
        with mock.patch.object(loader, "open_part", lambda: self.part):
            return loader.load(self.export, "rail run-1", self.result, **kwargs)

    def setup(self, name):
        return next(s for s in self.setups if s.name == name)

    def names(self, setup):
        return [op.name for op in setup.allOperations]

    def written(self):
        with open(self.result, encoding="utf-8") as f:
            return json.load(f)



class ThreadCylinders(InFusion):
    def test_a_missing_or_ambiguous_probe_refuses_the_selection(self):
        cylinder = SimpleNamespace(geometry=SimpleNamespace(surfaceType="cylinder"))
        selection = {"kind": "cylinders", "param": "circularFaces", "points": [[0, 0, 0], [1, 0, 0]]}
        with mock.patch.object(self.fusion.adsk.core, "SurfaceTypes", create=True,
                               new=SimpleNamespace(CylinderSurfaceType="cylinder")):
            for candidates in ([], [cylinder, cylinder]):
                op = mock.MagicMock()
                with mock.patch.object(self.fusion, "part_faces", side_effect=[[cylinder], candidates]):
                    with self.assertRaisesRegex(ValueError, "expected one cylinder"):
                        self.fusion.select(op, selection, None, self.part, None)

    def test_thread_bottom_is_the_lower_circular_rim_in_the_tool_frame(self):
        frame = {"origin": [0, 0, 20], "z_axis": [0, 0, -1]}
        axis = self.fusion.adsk.core.Vector3D.create.return_value
        axis.normalize.return_value = True
        normal = SimpleNamespace(dotProduct=lambda v: -1 if v is axis else 0)
        def rim(z_cm):
            return SimpleNamespace(geometry=SimpleNamespace(
                normal=normal, center=SimpleNamespace(asArray=lambda: [0, 0, z_cm])))
        face = SimpleNamespace(edges=[rim(0.5), rim(1.5)])
        circle = SimpleNamespace(cast=lambda g: g)
        with mock.patch.object(self.fusion, "cylinder_at", return_value=face), \
                mock.patch.object(self.fusion.adsk.core, "Circle3D", circle, create=True):
            self.assertEqual(self.fusion.cylinder_bottom(self.part, frame, [0, 0, 0], 0.1), 5)
            axis.normalize.assert_called_once_with()
            face.edges.pop()
            self.assertIsNone(self.fusion.cylinder_bottom(self.part, frame, [0, 0, 0], 0.1))

    def test_an_unavailable_rim_keeps_programmed_heights(self):
        with mock.patch.object(self.fusion, "cylinder_at", side_effect=RuntimeError("unavailable")):
            self.assertIsNone(self.fusion.cylinder_bottom(self.part, TOP, [0, 0, 0], 0.1))


class FailedPasses(InFusion):
    """A pass tp-rs failed or refused leaves its note and no operation, however far it was planned."""

    def test_a_refused_pass_planned_far_enough_to_rebuild_is_not_drawn_or_made(self):
        spec = {"name": "31 Finish", "failed": "refused_pass: shaft contacts material", "is_planned": True, "tool": "t"}
        translate = mock.Mock(side_effect=AssertionError("a failed pass is not translated"))
        self.assertEqual(self.fusion.prepare(spec, translate, {"t": object()}, "T", mock.Mock()), ([], None))
        setup = mock.MagicMock()
        row = {}
        with mock.patch.object(self.fusion, "note") as note:
            self.fusion.create_operations(setup, spec, ([], None), {"t": object()}, None, None, [], row)
        note.assert_called_once()
        self.assertIn("no operation was made for it", note.call_args.args[2])
        setup.operations.createInput.assert_not_called()

class SketchBatches(InFusion):
    """Helper sketches go into one base feature per component while a batch is open."""

    class Feature:
        def __init__(self, log):
            self.editing, self.log = False, log

        def startEdit(self):
            assert not any(f.editing for f in self.log), "two base features edited at once"
            self.editing = True

        def finishEdit(self):
            self.editing = False

    def component(self, design_type="parametric"):
        features, added = [], []
        design = SimpleNamespace(designType=design_type)

        def base_feature():
            features.append(self.Feature(features))
            return features[-1]

        def in_feature(plane, feature, include):
            assert feature.editing, "a base feature takes a sketch only while it is edited"
            added.append(("feature", features.index(feature)))
            return object()

        def plain(plane):
            added.append(("plain", None))
            return object()

        component = SimpleNamespace(
            parentDesign=design, entityToken=f"c{id(design)}", xYConstructionPlane=object(),
            features=SimpleNamespace(baseFeatures=SimpleNamespace(add=base_feature)),
            sketches=SimpleNamespace(add=plain, addToBaseOrFormFeature=in_feature),
        )
        return component, features, added

    def test_a_parametric_design_gets_one_base_feature_per_component(self):
        a, a_features, a_added = self.component()
        b, b_features, b_added = self.component()
        with self.fusion.SketchBatch():
            self.fusion.new_sketch(a)
            self.fusion.new_sketch(a)
            self.fusion.new_sketch(b)
            self.fusion.new_sketch(a)
        self.assertEqual(a_added, [("feature", 0)] * 3)
        self.assertEqual((len(a_features), len(b_features)), (1, 1))
        self.assertFalse(a_features[0].editing or b_features[0].editing)
        self.assertIsNone(self.fusion.SketchBatch.current)

    def test_a_pause_closes_the_edit_and_the_next_sketch_reopens_it(self):
        a, features, added = self.component()
        with self.fusion.SketchBatch():
            self.fusion.new_sketch(a)
            self.fusion.pause_sketch_batch()
            self.assertFalse(features[0].editing)
            self.fusion.new_sketch(a)
            self.assertTrue(features[0].editing)
        self.assertEqual(len(features), 1)

    def test_no_batch_or_a_direct_design_adds_the_sketch_plainly(self):
        a, _, added = self.component()
        self.fusion.new_sketch(a)
        direct, _, direct_added = self.component("direct")
        with self.fusion.SketchBatch():
            self.fusion.new_sketch(direct)
        self.assertEqual((added, direct_added), ([("plain", None)], [("plain", None)]))

class Part(InFusion):
    def test_a_body_in_a_sub_component_is_programmed_where_it_stands(self):
        prepared = self.prepare(part="Part:1/Rail")
        self.assertEqual((prepared["part"].name, prepared["part"].assemblyContext), ("Rail", self.part))
        self.assertIsNone(prepared["copy"])
        self.assertIs(self.prepare(part="Part:1")["part"], self.part)

    def test_a_path_that_names_nothing_is_refused_with_the_bodies_to_choose_from(self):
        refusal = self.refused(part="Part:1/Rial")
        self.assertIn("Part:1 holds no occurrence or solid body named 'Rial'", str(refusal))
        self.assertEqual(refusal.details["choices"], ["Stock", "Part:1/Rail", "Frame:1/Rail_Bottom", "Vise:1/Jaw"])

    def test_with_no_part_named_an_assembly_is_refused_not_loaded_into_a_new_document(self):
        refusal = self.refused(setups=[{"direction": [0, 0, 1], "name": "Op1 top"}])
        self.assertTrue(str(refusal).startswith("Name the part: the root holds 4 candidates"))

    def test_a_linked_part_is_refused_saying_how_to_copy_it(self):
        self.assertIn("pass local_copy=True to copy it into this design", str(self.refused(part="Frame:1/Rail_Bottom")))

    def test_a_linked_part_is_copied_when_asked(self):
        body, source, target = self.prepare(part="Frame:1/Rail_Bottom", local_copy=True)["copy"]
        self.assertEqual((body.name, source, target), ("Rail_Bottom", "Frame:1/Rail_Bottom", True))
        _, _, target = self.prepare(part="Frame:1/Rail_Bottom", local_copy="Vise:1")["copy"]
        self.assertIs(target, self.vise)

    def test_a_copy_goes_only_into_an_occurrence_of_this_design(self):
        self.assertIn("in the linked design '11x11 frame'",
                      str(self.refused(part="Frame:1/Rail_Bottom", local_copy="Frame:1")))
        refusal = self.refused(part="Frame:1/Rail_Bottom", local_copy="Vise:2")
        self.assertIn("local_copy names no occurrence", str(refusal))
        self.assertEqual(refusal.details["choices"], ["Part:1", "Frame:1", "Vise:1"])


class Setups(InFusion):
    def test_setups_resolve_to_the_persons_setup_stock_and_fixtures(self):
        prepared = self.prepare(part="Part:1", setups=[
            {"direction": [0, 0, 1], "setup": "Op1", "stock": "Vise:1/Jaw", "fixtures": ["Vise:1"]},
            {"direction": [0, 0, -1], "name": "Op2", "stock": "Stock"},
        ])
        top, bottom = prepared["stated"]
        self.assertIs(top["setup"], self.setups[0])
        self.assertIs(top["stock"], self.vise)  # the body alone in its occurrence: by the occurrence
        self.assertEqual(top["fixtures"], [self.vise])
        self.assertEqual(bottom["stock"].name, "Stock")  # a root body: as a body
        self.assertEqual(prepared["said"][0], ([0.0, 0.0, 1.0], {"body": "Vise:1/Jaw", "selectedAs": "occurrence",
                                                             "occurrence": "Vise:1"}, ["Vise:1"]))
        self.assertEqual(prepared["said"][1][1]["selectedAs"], "body")
        self.assertIn("it is in the root", prepared["said"][1][1]["note"])

    def test_what_is_not_there_is_refused_all_at_once(self):
        why = str(self.refused(part="Part:1", setups=[
            {"direction": [0, 0, 1], "setup": "Op7", "stock": "Nothing", "fixtures": ["Vise:1/Jaw"]},
            {"direction": [0, 0, -1], "setup": "Op9"},
        ]))
        self.assertIn("setups[0]: no setup named 'Op7' (setups: Op1, Op9, 1 +Z)", why)
        self.assertIn("setups[0]: stock: the root holds no occurrence or solid body named 'Nothing'", why)
        self.assertIn("setups[0]: fixture 'Vise:1/Jaw' is no occurrence", why)
        self.assertIn("setups[1]: 'Op9': the setup's WCS is set by model orientation", why)

    def test_a_setup_an_earlier_load_made_is_stated_by_name_alone(self):
        why = str(self.refused(part="Part:1", setups=[{"direction": [0, 0, 1], "setup": "1 +Z"}]))
        self.assertIn("'1 +Z' carries the kit's mark, so this load replaces it", why)

    def test_a_named_setup_facing_elsewhere_or_off_its_stated_frame_is_refused_before_any_change(self):
        self.cam.frames["Op1"] = BOTTOM
        before = len(self.setups)
        value = self.load(part="Part:1", setups=[
            {"direction": [0, 0, 1], "setup": "Op1", "stock": "Stock", "fixtures": ["Vise:1"]}])
        self.assertIn("setups[0]: setup 'Op1' faces −Z [0.0, 0.0, -1.0], the plan's setup for it faces +Z "
                      "[0.0, 0.0, 1.0]; rename the entry or restate the setup", value["error"])
        op1 = self.setup("Op1")
        self.assertEqual((op1.params["job_stockMode"].expression, op1.params["job_fixtureGroup"].value.value),
                         ("'default'", False))
        self.assertEqual((len(self.setups), self.names(op1)), (before, []))
        self.cam.frames["Op1"] = dict(TOP, origin=[1.0, 0.0, 20.0])
        value = self.load(part="Part:1", setups=[{"direction": [0, 0, 1], "setup": "Op1", "wcs": TOP}])
        self.assertIn("setups[0]: setup 'Op1': Fusion reads its WCS as origin [1.0, 0.0, 20.0]", value["error"])
        self.assertIn("restate the setup or the wcs", value["error"])

    def test_previous_on_the_first_setup_is_refused_before_any_change(self):
        before = len(self.setups)
        value = self.load(part="Part:1", setups=[{"direction": [0, 0, 1], "name": "Op1 top", "stock": "previous"}])
        self.assertIn("there is no earlier setup to continue from", value["error"])
        self.assertEqual(len(self.setups), before)


class PlainLoad(InFusion):
    """The importer's own `populate`, run into the fake CAM."""

    def test_setups_are_made_and_marked_and_what_earlier_loads_put_in_the_persons_setup_is_cleared(self):
        op1 = self.setup("Op1")
        mine = op1.operations.add(OperationInput("contour"))
        mine.name = "my contour"
        folder = SimpleNamespace(name="My folder", operations=Items())
        kit = Operation("old 1 Face", "face", made=True, holder=folder.operations)
        folder.operations.append(kit)
        op1.folders.append(folder)
        value = self.load()
        made = [s for s in self.setups if s.name in ("1 +Z", "2 −Z")]
        self.assertEqual([s.name for s in made], ["1 +Z", "2 −Z"])
        self.assertTrue(all(stated.is_made(s) for s in made))
        for setup in made:
            [note] = setup.operations
            self.assertEqual(note.name, "Not calculated (note)")
            self.assertTrue(stated.is_made(note))
        # The person's own operation and folder stay; the kit's inside the folder is gone, and said.
        self.assertEqual((self.names(op1), op1.folders), (["my contour"], [folder]))
        self.assertEqual(value["cleared"], [{"setup": "Op1", "operations": ["old 1 Face"]}])
        self.assertEqual([(r["name"], r["made"], r["stock"]) for r in value["setups"]],
                         [("1 +Z", True, "box"), ("2 −Z", True, "previous")])
        self.assertNotIn("error", value)
        self.assertNotIn("unmarked", value)
        self.assertNotIn("removedOwn", value)
        self.assertEqual(value["part"], "Part:1")

    def test_a_plans_frame_read_otherwise_is_a_note_and_the_operations_are_made(self):
        self.cam.frames["2 −Z"] = UNFLIPPED
        value = self.load()
        [row] = [r for r in value["setups"] if r["name"] == "2 −Z"]
        self.assertIn("its operations were made all the same", row["frameNote"])
        self.assertNotIn("error", value)
        self.assertEqual(self.names(self.setup("2 −Z")), ["Not calculated (note)"])

    def test_a_fusion_that_will_not_take_the_mark_still_loads(self):
        self.cam.refuse_marks = True
        value = self.load()
        self.assertEqual(value["unmarked"], 2)
        self.assertEqual(value["unmarkedNote"], stated.UNMARKED.format(2))
        self.assertEqual(self.names(self.setup("2 −Z")), ["Not calculated (note)"])
        self.assertNotIn("error", value)

    def test_a_load_that_raises_leaves_a_result_saying_so(self):
        with mock.patch.object(self.fusion, "populate", side_effect=RuntimeError("3 : boom")):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                self.load()
        written = self.written()
        self.assertEqual(written["error"], "The load stopped before it finished: RuntimeError: 3 : boom")
        self.assertEqual(written["document"], "Fixture plate v3")
        self.assertIn("partial", written)


# A 3+2 setup's tool frames: the top setup's own, and one tilted to machine from +X.
SIDE = {"origin": [40.0, 0.0, 0.0], "x_axis": [0.0, 1.0, 0.0], "z_axis": [1.0, 0.0, 0.0]}
TOOL_FRAMES = [{"direction": [0.0, 0.0, 1.0], "frame": TOP}, {"direction": [1.0, 0.0, 0.0], "frame": SIDE}]


def wall(tool_frame):
    """A planned wall pass of the first setup, machined along the tool frame `tool_frame`."""
    feeds = {"spindle_rpm": 8000.0, "cutting_feed_rate": 900.0, "plunge_feed_rate": 300.0, "retract": {"kind": "Rapid"}}
    return {"setup": 0, "tool_frame": tool_frame, "intent": "FinishWall", "features": [], "tool": "t",
            "axial_stock_to_leave": 0.0, "radial_stock_to_leave": 0.0, "is_through": False, "tolerance": 0.01,
            "heights": {"clearance": 20.0, "top": 10.0, "bottom": 0.0, "feed_distance": 0.5}, "feeds": feeds,
            "tactic": {"family": "Contour", "walls": [], "stepdown": 4.0}}


class ToolFrames(InFusion):
    """A 3+2 setup: one Fusion setup, each tilted pass's operations in a tool orientation of its
    tool frame, the rest as a 3-axis setup's."""

    def setUp(self):
        super().setUp()
        self.export = export(JOB_SETUPS[:1], [wall(0), wall(1)], TOOL_FRAMES)
        self.made = []
        real = self.fusion.create_operations
        unmade = mock.MagicMock(side_effect=self.fusion.operations.Unmapped("no tool in a fake"))
        patch = mock.patch.object(self.fusion.operations, "fusion_tool", unmade)
        patch.start()
        self.addCleanup(patch.stop)
        for name, value in (
            ("preview_toolpath", mock.MagicMock()),
            ("axis_lines", mock.MagicMock(wraps=self.fusion.axis_lines)),
            ("create_operations", lambda setup, spec, *a, orientation=None, **k: (
                self.made.append((setup.name, spec["frame"], orientation)), real(setup, spec, *a, **k))),
        ):
            patch = mock.patch.object(self.fusion, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def oriented(self):
        """The frames `axis_lines` drew a tool orientation along."""
        return [(c.args[1], c.args[2]) for c in self.fusion.axis_lines.call_args_list if c.args[2] != "WCS"]

    def test_only_the_tilted_pass_gets_a_tool_orientation_of_its_frame(self):
        value = self.load()
        self.assertEqual([r["fusion_setup"] for r in value["summary"]], ["1 +Z"])
        self.assertEqual([setup for setup, _, _ in self.made], ["1 +Z", "1 +Z"])
        [(_, along, none), (_, tilted, lines)] = self.made
        self.assertEqual((along, none), (TOP, None))
        self.assertEqual(tilted, SIDE)
        self.assertIsNotNone(lines)
        self.assertEqual(self.oriented(), [(SIDE, "+X tool orientation")])
        rows = value["summary"][0]["passes"][-2:]
        self.assertEqual([r.get("tool_direction") for r in rows], [None, "+X"])
        self.assertNotIn("error", value)

    def test_in_the_persons_setup_the_tilted_pass_keeps_its_frame(self):
        moved = dict(TOP, origin=[5.0, 5.0, 30.0])
        self.cam.frames["Op1"] = moved
        value = self.load(part="Part:1", setups=[{"direction": [0, 0, 1], "setup": "Op1"}])
        self.assertNotIn("error", value)
        [(_, along, none), (_, tilted, lines)] = self.made
        # The pass along the setup's axis is read in its WCS as it stands; the tilted one in its own.
        self.assertEqual((along, none), (moved, None))
        self.assertEqual(tilted, SIDE)
        self.assertIsNotNone(lines)
        self.assertEqual([setup for setup, _, _ in self.made], ["Op1", "Op1"])

    def test_a_frame_along_the_setups_axis_but_not_its_wcs_is_oriented_too(self):
        # From an origin 5 mm up the setup's axis, or with its x turned to the part's y.
        for frame in (dict(TOP, origin=[0.0, 0.0, 25.0]), dict(TOP, x_axis=[0.0, 1.0, 0.0])):
            with self.subTest(frame=frame):
                self.made.clear()
                self.fusion.axis_lines.reset_mock()
                self.export = export(JOB_SETUPS[:1], [wall(0), wall(1)], [TOOL_FRAMES[0], {"direction": [0, 0, 1], "frame": frame}])
                value = self.load()
                [(_, along, none), (_, own, lines)] = self.made
                self.assertEqual((along, none, own), (TOP, None, frame))
                self.assertIsNotNone(lines)
                self.assertEqual(self.oriented(), [(frame, "+Z tool orientation")])
                self.assertEqual([r.get("tool_direction") for r in value["summary"][0]["passes"][-2:]], [None, "+Z"])

    def test_a_pass_in_its_own_frame_says_its_tool_direction_without_operations(self):
        failed = dict(wall(1), failed="the shaft would touch")
        self.export = export(JOB_SETUPS[:1], [wall(0), failed], TOOL_FRAMES)
        rows = self.load()["summary"][0]["passes"][-2:]
        self.assertEqual([r.get("tool_direction") for r in rows], [None, "+X"])
        self.assertEqual(self.oriented(), [])
        # With no editable operations at all.
        self.export = export(JOB_SETUPS[:1], [wall(0), wall(1)], TOOL_FRAMES, calculated=True)
        job = plan.Plan(self.export)
        self.addCleanup(job.zip.close)
        summary = self.fusion.populate(self.part, job, generate=False, editable="off", delete_made=True)
        self.assertEqual([r.get("tool_direction") for r in summary[0]["passes"]], [None, "+X"])
        self.assertEqual(self.oriented(), [])

    def test_a_3_axis_export_is_oriented_nowhere(self):
        # From before tool frames, and with a tool frame per setup, its own.
        bare = [{k: v for k, v in wall(0).items() if k != "tool_frame"}, dict(wall(0), setup=1)]
        own = [{"direction": s["direction"], "frame": s["wcs"]} for s in JOB_SETUPS]
        for frames, actions in ((None, bare), (own, [wall(0), dict(wall(1), setup=1)])):
            with self.subTest(frames=frames is not None):
                self.made.clear()
                self.fusion.axis_lines.reset_mock()
                self.export = export(JOB_SETUPS, actions, frames)
                value = self.load()
                self.assertEqual([(setup, frame, orientation) for setup, frame, orientation in self.made],
                                 [("1 +Z", TOP, None), ("2 −Z", BOTTOM, None)])
                self.assertEqual(self.oriented(), [])
                self.assertNotIn("tool_direction", json.dumps(value["summary"]))


class Generation(InFusion):
    """`start_generation`, all at once or one setup's operations."""

    def setUp(self):
        super().setUp()
        for setup, names in (("Op1", ["1 Face", "2 Pocket"]), ("1 +Z", ["3 Drill"])):
            for name in names:
                op = self.setup(setup).operations.add(OperationInput("face"))
                op.name = name
        note = self.setup("Op1").operations.add(OperationInput("manual"))
        note.name = "4 Chamfer (note)"
        patch = mock.patch.object(self.fusion, "collection", list)
        patch.start()
        self.addCleanup(patch.stop)

    def test_with_no_setup_every_operation_starts_as_before(self):
        self.assertEqual(loader.start_generation(), {"generating": ["1 Face", "2 Pocket", "3 Drill"]})
        self.assertEqual(self.cam.generated, [["1 Face", "2 Pocket", "3 Drill"]])

    def test_a_setup_starts_only_its_own_and_writes_its_result_where_asked(self):
        path = os.path.join(os.path.dirname(self.result), "generate.json")
        self.assertEqual(loader.start_generation("1 +Z", path), {"generating": ["3 Drill"], "started": 1})
        self.assertEqual(self.cam.generated, [["3 Drill"]])
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"generating": ["3 Drill"], "started": 1})

    def test_a_setup_with_nothing_to_generate_starts_nothing(self):
        self.assertEqual(loader.start_generation("Op9"), {"generating": [], "started": 0})
        self.assertEqual(self.cam.generated, [])

    def test_a_setup_of_protected_operations_starts_none(self):
        for op in self.setup("1 +Z").operations:
            op.isProtected = True
        self.assertEqual(loader.start_generation("1 +Z"), {"generating": [], "started": 0})
        self.assertEqual(self.cam.generated, [])
        # The status says so: generation leaves it out (`fixes.generates`), the counts keep it (`fixes.counted`).
        self.assertEqual([r["isProtected"] for r in loader.rows()], [False, False, False, True])

    def test_an_unknown_setup_is_refused_with_the_names(self):
        self.assertEqual(loader.start_generation("Op7"),
                         {"error": "no setup is named 'Op7'", "setups": ["Op1", "Op9", "1 +Z"]})
        self.assertEqual(self.cam.generated, [])


class Progress(InFusion):
    def test_a_load_writes_its_progress_beside_its_result(self):
        def populate(*args, progress, **kwargs):
            progress(1, 2, "Drawing 1 +Z, 1 Face")
            progress(2, 2, "Making 1 +Z, 1 Face")
            return []
        with mock.patch.object(self.fusion, "populate", populate):
            self.load()
        with open(os.path.join(os.path.dirname(self.result), "progress.json"), encoding="utf-8") as f:
            written = json.load(f)
        self.assertEqual((written["done"], written["total"], written["on"]), (2, 2, "Making 1 +Z, 1 Face"))

    def test_an_earlier_loads_file_is_replaced_before_anything_else(self):
        path = os.path.join(os.path.dirname(self.result), "progress.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"done": 9, "total": 9, "on": "the last load"}, f)
        with mock.patch.object(self.fusion, "populate", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.load()
        with open(path, encoding="utf-8") as f:
            self.assertEqual({k: v for k, v in json.load(f).items() if k != "updated"},
                             {"done": 0, "total": 0, "on": "Starting"})

    def test_a_journal_that_will_not_import_costs_only_the_progress_file(self):
        with mock.patch.dict(sys.modules, {"engine": None, "engine.journal": None}):
            value = self.load()
        self.assertNotIn("error", value)
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(self.result), "progress.json")))


class StatedLoad(InFusion):
    def test_a_stated_frame_read_otherwise_withholds_that_setups_operations(self):
        self.cam.frames["Op2"] = UNFLIPPED
        value = self.load(part="Part:1", setups=[{"direction": [0, 0, -1], "name": "Op2", "wcs": BOTTOM}])
        self.assertIn("setup 'Op2': Fusion reads its WCS as", value["error"])
        self.assertIn("no operations were made in it", value["error"])
        self.assertEqual(self.names(self.setup("Op2")), [])
        self.assertEqual(self.names(self.setup("1 +Z")), ["Not calculated (note)"])
        [row] = [r for r in value["summary"] if r["fusion_setup"] == "Op2"]
        self.assertEqual(row["passes"], [])

    def test_stock_fusion_refuses_is_put_back_reported_and_the_load_goes_on(self):
        self.cam.refuse["job_stockSolid"] = "drop"
        value = self.load(part="Part:1", setups=[{"direction": [0, 0, -1], "name": "Op2", "stock": "Stock"}])
        op2 = self.setup("Op2")
        self.assertEqual((op2.params["job_stockMode"].expression, op2.params["job_stockSolid"].value.value),
                         ("'default'", []))
        [row] = [r for r in value["setups"] if r["name"] == "Op2"]
        self.assertEqual(row["stock"], {"error": "Fusion did not keep the stock selected"})
        self.assertIn("setup 'Op2': its stock was not set", value["error"])
        self.assertEqual(self.names(op2), ["Not calculated (note)"])

    def test_fixtures_fusion_refuses_are_put_back_reported_and_the_load_goes_on(self):
        self.setup("Op1").params["job_fixture"].value.refuse = "raise"
        value = self.load(part="Part:1", setups=[{"direction": [0, 0, 1], "setup": "Op1", "fixtures": ["Vise:1"]}])
        op1 = self.setup("Op1")
        self.assertEqual((op1.params["job_fixtureGroup"].value.value, op1.params["job_fixture"].value.value),
                         (False, []))
        [row] = [r for r in value["setups"] if r["name"] == "Op1"]
        self.assertEqual(row["fixtures"], {"error": "3 : the selection is not valid"})
        self.assertNotIn("changed", row)
        self.assertIn("setup 'Op1': its fixtures was not set", value["error"])
        self.assertEqual(self.names(op1), ["Not calculated (note)"])

    def test_stock_and_fixtures_are_set_on_the_persons_setup_and_said(self):
        value = self.load(part="Part:1", setups=[
            {"direction": [0, 0, 1], "setup": "Op1", "stock": "Vise:1/Jaw", "fixtures": ["Vise:1"]}])
        op1 = self.setup("Op1")
        self.assertEqual((op1.params["job_stockMode"].expression, op1.params["job_stockSolid"].value.value,
                          op1.params["job_fixture"].value.value), ("'solid'", [self.vise], [self.vise]))
        [row] = [r for r in value["setups"] if r["name"] == "Op1"]
        self.assertEqual((row["filled"], row["changed"], row["fixtures"]), (True, ["stock", "fixtures"], ["Vise:1"]))
        self.assertNotIn("error", value)

    def test_an_unresolvable_part_is_a_result_with_the_choices(self):
        value = self.load(part="Nope")
        self.assertIn("the root holds no occurrence or solid body named 'Nope'", value["error"])
        self.assertIn("Part:1/Rail", value["choices"])


class LocalCopy(InFusion):
    def copies(self, target):
        added = []

        def add_body(component, temp):
            body = Body("temp", component)
            component.bRepBodies.append(body)
            added.append(body)
            return body
        with mock.patch.object(self.fusion, "add_body", add_body):
            seen, said = loader.copy_locally(self.frame.bRepBodies[0], "Frame:1/Rail_Bottom", target)
        return seen, said, added

    def test_a_second_load_takes_the_copy_the_first_made(self):
        seen, said, added = self.copies(True)
        self.assertEqual(said, {"component": "Toolpath part:1", "body": "Rail_Bottom",
                                "from": "Frame:1/Rail_Bottom", "reused": False})
        self.assertEqual((seen.name, seen.assemblyContext.name), ("Rail_Bottom", "Toolpath part:1"))
        self.assertEqual(stated.attribute(added[0], stated.COPY_OF), "Frame:1/Rail_Bottom")
        occurrences = len(self.design.rootComponent.occurrences)
        again, said, added = self.copies(True)
        self.assertEqual((said["reused"], added), (True, []))
        self.assertEqual(len(self.design.rootComponent.occurrences), occurrences)

    def test_a_copy_into_a_moved_occurrence_is_placed_back_through_its_transform(self):
        set_with = sys.modules["adsk.core"].Matrix3D.create.return_value.setWithCoordinateSystem
        _, said, added = self.copies(self.vise)
        self.assertEqual((said["component"], added[0].parentComponent.name), ("Vise:1", "Vise"))
        points = sys.modules["adsk.core"].Point3D.create.call_args_list
        # The vise turned 90° about z and moved to (5, -2, 1.5): its inverse takes the world origin
        # to (2, 5, -1.5) in the vise's frame.
        self.assertEqual(list(points[-1][0]), [2.0, 5.0, -1.5])
        set_with.assert_called()
        sys.modules["adsk.fusion"].TemporaryBRepManager.get.return_value.transform.assert_called_once()

    def test_after_a_copy_a_plain_load_programs_the_copy(self):
        self.assertIsNone(loader.open_part())  # four candidates
        self.copies(True)
        part = loader.open_part()
        self.assertEqual((part.name, part.assemblyContext.name), ("Rail_Bottom", "Toolpath part:1"))
        value = loader.load(self.export, "rail run-1", self.result)
        self.assertEqual((value["reused"], value["part"]), (True, "Toolpath part:1/Rail_Bottom"))

    def test_a_library_file_that_cannot_be_read_stops_the_load_before_the_copy(self):
        with self.assertRaisesRegex(ValueError, "plan.json"):
            loader.load(self.export, "rail run-1", self.result, library="lib.json",
                        part="Frame:1/Rail_Bottom", local_copy=True)
        self.assertNotIn("Toolpath part:1", [o.name for o in self.design.rootComponent.occurrences])
        self.assertIn("plan.json", self.written()["error"])


class ImportNew(InFusion):
    def test_a_new_documents_result_carries_its_setups_and_their_errors(self):
        def materialize(*args, report, **kwargs):
            report["setups"] = [stated.setup_row("1 +Z", [0.0, 0.0, 1.0], True, TOP, None, None, "frame off")]
            return []
        with mock.patch.object(self.fusion, "materialize", materialize):
            value = loader.import_new(self.export, "rail run-1", self.result)
        self.assertEqual((value["setups"][0]["name"], value["error"]), ("1 +Z", "frame off"))
        self.assertEqual(self.written()["error"], "frame off")


class Deleting(InFusion):
    def test_a_delete_fusion_refuses_stops_the_load_saying_so(self):
        op1 = self.setup("Op1")
        op1.operations.append(Operation("old 1 Face", "face", made=True, holder=op1.operations, cam=self.cam))
        self.cam.refuse_deletes = True
        with self.assertRaisesRegex(RuntimeError, "Fusion did not delete old 1 Face from Op1"):
            self.load()
        self.assertIn("Fusion did not delete old 1 Face", self.written()["error"])

    def own(self, setup, *names):
        """`names` added to `setup` as operations the kit did not make, as an agent adds its own."""
        for name in names:
            setup.operations.append(Operation(name, "drill", holder=setup.operations, cam=self.cam))

    def test_a_reload_names_the_operations_it_did_not_make_that_went_with_a_setup_it_made(self):
        made = self.setup("1 +Z")
        made.operations.append(Operation("old 1 Face", "face", made=True, holder=made.operations, cam=self.cam))
        self.own(made, "agent drill", "agent chamfer")
        self.own(self.setup("Op1"), "my contour")
        value = self.load()
        self.assertEqual(value["removedOwn"], [{"setup": "1 +Z", "operations": ["agent drill", "agent chamfer"]}])
        self.assertEqual(self.written()["removedOwn"], value["removedOwn"])
        self.assertEqual(self.names(self.setup("Op1")), ["my contour"])  # the person's setup keeps its own

    def test_a_setup_made_beside_the_stated_ones_names_what_it_took(self):
        beside = Setup("2 −Z", self.cam, made=True)
        self.setups.append(beside)
        self.own(beside, "agent bore")
        with mock.patch.object(self.fusion, "body_setups", lambda body: [beside]):
            value = self.load(part="Part:1", setups=[{"direction": [0, 0, 1], "setup": "Op1"}])
        self.assertTrue(beside.deleted)
        self.assertIn({"setup": "2 −Z", "operations": ["agent bore"]}, value["removedOwn"])

    def test_setups_made_beside_an_occurrence_part_are_found(self):
        made, users = Setup("2 −Z", self.cam, made=True), Setup("Op1", self.cam)
        with mock.patch.object(self.fusion, "body_setups", lambda body: [made, users]):
            self.assertEqual(self.fusion.made_beside(self.part, [users]), [made])


class ExistingSetups(InFusion):
    """A document with the person's own setups and workholding: Op1 holds the vise as its fixture and
    its jaw as its stock; an agent made "Agent rough" and an operation in Op1."""

    def setUp(self):
        super().setUp()
        op1 = self.setup("Op1")
        op1.params["job_fixtureGroup"].value.value = True
        op1.params["job_fixture"].value.value = [self.vise]
        op1.params["job_stockMode"].expression = "'solid'"
        op1.params["job_stockSolid"].value.value = [self.vise]
        op1.operations.append(Operation("my contour", "contour2d", holder=op1.operations, cam=self.cam))
        op1.operations.append(Operation("agent drill", "drill", holder=op1.operations, cam=self.cam))
        self.agent = Setup("Agent rough", self.cam)
        self.agent.operations.append(Operation("agent adaptive", "adaptive", holder=self.agent.operations, cam=self.cam))
        self.setups.append(self.agent)
        self.out = os.path.join(os.path.dirname(self.result), "mark.json")

    def written_to(self, path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def state(self, setup):
        """Everything a load could change on `setup`: its operations and each parameter's value and expression."""
        return self.names(setup), {n: (p.expression, list(p.value.value) if isinstance(p.value.value, list)
                                       else p.value.value) for n, p in setup.params.items()}

    def test_look_says_whose_each_setup_is_which_way_it_faces_and_how_it_is_held(self):
        rows = {r["name"]: r for r in loader.setup_facts(self.cam)}
        op1 = rows["Op1"]
        self.assertEqual((op1["madeBy"], op1["kitOperations"], op1["ownOperations"], op1["direction"]),
                         ("person", 0, 2, [0.0, 0.0, 1.0]))
        self.assertEqual((op1["stock"], op1["fixtures"]), ({"mode": "solid", "body": "Vise:1"}, ["Vise:1"]))
        self.assertEqual((rows["1 +Z"]["madeBy"], rows["Op9"]["wcsMode"], rows["Agent rough"]["madeBy"]),
                         ("kit", "modelOrientation", "person"))
        self.assertIn("3 setups here are the person's own (Op1, Op9, Agent rough); 1 has fixtures (Op1)",
                      stated.cam_note(list(rows.values())))

    def test_only_what_is_named_is_marked_as_an_agents(self):
        value = loader.mark_made(self.out, setups=["Agent rough"], operations=[["Op1", "agent drill"]])
        self.assertEqual(value, {"marked": {"setups": ["Agent rough"], "operations": [["Op1", "agent drill"]]},
                                 "goesWith": [{"setup": "Agent rough", "operations": ["agent adaptive"]}],
                                 "note": loader.GOES_WITH, "document": "Fixture plate v3"})
        self.assertEqual(self.written_to(self.out), value)
        op1 = self.setup("Op1")
        self.assertEqual(stated.attribute(self.agent, stated.MADE), "agent")
        self.assertEqual([stated.is_made(o) for o in self.agent.operations + op1.operations], [False, False, True])
        self.assertFalse(stated.is_made(op1))
        again = loader.mark_made(self.out, setups=["1 +Z"])
        self.assertEqual((again["marked"]["setups"], again["alreadyMarked"]), (["1 +Z"], ["1 +Z"]))
        self.assertEqual(stated.attribute(self.setup("1 +Z"), stated.MADE), "import")
        rows = {r["name"]: r for r in loader.setup_facts(self.cam)}
        self.assertEqual((rows["Agent rough"]["madeBy"], rows["1 +Z"]["madeBy"]), ("agent", "kit"))

    def test_marking_that_fails_part_way_says_what_it_had_marked(self):
        with mock.patch.object(stated, "mark", side_effect=[True, RuntimeError("3 : boom")]):
            value = loader.mark_made(self.out, setups=["Agent rough"], operations=[["Op1", "agent drill"]])
        self.assertEqual(value["error"], "marking stopped before it finished: RuntimeError: 3 : boom")
        self.assertEqual(value["partial"], {"marked": {"setups": ["Agent rough"], "operations": []}})
        self.assertEqual(self.written_to(self.out), value)

    def test_an_agents_mark_can_be_taken_off_and_a_loads_cannot(self):
        loader.mark_made(self.out, setups=["Agent rough"])
        value = loader.unmark(self.out, setups=["Agent rough"], operations=[["Op1", "my contour"]])
        self.assertEqual(value, {"unmarked": {"setups": ["Agent rough"], "operations": []},
                                 "notMarked": [["Op1", "my contour"]], "document": "Fixture plate v3"})
        self.assertFalse(stated.is_made(self.agent))
        loader.mark_made(self.out, setups=["Agent rough"])
        refused = loader.unmark(self.out, setups=["Agent rough", "1 +Z"])
        self.assertEqual(refused["error"], "nothing was unmarked: a load made 1 +Z, and only an agent's mark can be "
                                           "taken off")
        self.assertTrue(stated.is_made(self.agent))

    def test_a_setup_that_cannot_be_read_is_listed_with_its_error(self):
        class Broken(Setup):
            @property
            def allOperations(self):
                raise RuntimeError("3 : InternalValidationError")
        self.setups.append(Broken("Broken", self.cam))
        rows = loader.setup_facts(self.cam)
        self.assertEqual(rows[-1], {"name": "Broken", "error": "3 : InternalValidationError"})
        self.assertEqual(rows[0]["name"], "Op1")

    def test_setups_that_cannot_be_read_after_a_load_do_not_fail_it(self):
        with mock.patch.object(loader, "setup_facts", side_effect=RuntimeError("3 : boom")):
            value = self.load()
        self.assertEqual(value["workholdingNote"], "the document's setups could not be read: 3 : boom")
        self.assertNotIn("workholding", value)
        self.assertNotIn("error", value)
        self.assertEqual([r["name"] for r in value["setups"]], ["1 +Z", "2 −Z"])
        self.assertIn("summary", value)

    def test_a_name_that_is_not_one_setups_or_operations_marks_nothing(self):
        self.setups.append(Setup("Op1", self.cam))
        value = loader.mark_made(self.out, setups=["Agent rough", "Op1"], operations=[["Agent rough", "nope"]])
        self.assertIn("2 setups named 'Op1'", value["error"])
        self.assertIn("no operations named 'nope' in setup 'Agent rough'", value["error"])
        self.assertNotIn("marked", value)
        self.assertFalse(stated.is_made(self.agent))

    def test_a_mark_fusion_refuses_is_said(self):
        self.agent.attributes.refuse = True
        value = loader.mark_made(self.out, setups=["Agent rough"])
        self.assertEqual(value["marked"]["setups"], [])
        self.assertIn("Fusion did not take the kit's mark on Agent rough", value["error"])

    def test_the_next_load_replaces_what_was_marked_and_leaves_the_persons_setup_as_it_was(self):
        loader.mark_made(self.out, setups=["Agent rough"], operations=[["Op1", "agent drill"]])
        op1 = self.setup("Op1")
        names, params = self.state(op1)
        value = self.load()
        self.assertTrue(self.agent.deleted)
        self.assertEqual(value["removedOwn"], [{"setup": "Agent rough", "operations": ["agent adaptive"]}])
        self.assertEqual(value["cleared"], [{"setup": "Op1", "operations": ["agent drill"]}])
        self.assertEqual(self.state(op1), ([n for n in names if n != "agent drill"], params))
        self.assertEqual(value["workholding"]["setupsWithFixtures"], ["Op1"])
        self.assertEqual(value["workholding"]["personSetups"], ["Op1", "Op9"])
        self.assertFalse(value["workholding"]["consideredByToolpath"])
        self.assertEqual(self.written()["workholding"], value["workholding"])

    def test_a_plain_load_leaves_an_unmarked_persons_setup_untouched(self):
        before = self.state(self.setup("Op1"))
        value = self.load()
        self.assertEqual(self.state(self.setup("Op1")), before)
        self.assertNotIn("cleared", value)
        self.assertIn("Agent rough", value["workholding"]["personSetups"])

    def test_a_persons_setup_filled_keeps_its_stock_and_fixtures(self):
        op1 = self.setup("Op1")
        _, params = self.state(op1)
        value = self.load(part="Part:1", setups=[{"direction": [0, 0, 1], "setup": "Op1"}])
        self.assertEqual(self.state(op1)[1], params)
        [row] = [r for r in value["setups"] if r["name"] == "Op1"]
        self.assertEqual((row["filled"], row["stock"], row["fixtures"], "changed" in row), (True, "kept", "kept", False))
        self.assertEqual(self.names(op1), ["my contour", "agent drill", "Not calculated (note)"])

    def test_no_person_setup_and_no_fixtures_is_no_workholding(self):
        for name in ("Op1", "Op9", "Agent rough"):
            self.setups.remove(self.setup(name))
        self.assertNotIn("workholding", self.load())


if __name__ == "__main__":
    unittest.main()
