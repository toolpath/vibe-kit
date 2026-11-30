"""`tp_import.step`, and the part designs `tp_import.fusion` refuses, against Fusion itself,
each test in documents of its own:

    python3 devtools/fusion.py test fusion_tests/test_step.py

Lengths are Fusion's cm.
"""

import os
import re
import tempfile
import unittest

import adsk.core
import adsk.fusion

from fusion_tests.support import box, moved, new_design
from tp_import import fusion, step

app = adsk.core.Application.get()
INTENTS = adsk.fusion.DesignIntentTypes
TOL_CM = 1e-6
# How far a body's mass moves through STEP where its faces are NURBS, which Fusion writes
# approximately: 1.5e-5 cm and a 5.8e-6 share of the volume on the bottle opener of
# parametric_stock_in_setup_test; under 1e-11 cm on faces of planes, cylinders and cones.
NURBS_TOL_CM = 1e-4
NURBS_VOLUME_TOL = 1e-5
# Where the Julia add-in kept its test documents: hub, project, folder.
JULIA_DOCUMENTS = ("Toolpath - Main", "Toolpath", "Add-In Test Source - Do Not Edit")


def written(body):
    """The STEP file `step.export_body` writes for `body`."""
    path = os.path.join(tempfile.mkdtemp(prefix="tp-test-"), "part.step")
    step.export_body(body, path)
    return path


def solids(path):
    with open(path, encoding="utf-8") as f:
        return len(re.findall(r"\b(?:MANIFOLD_SOLID_BREP|BREP_WITH_VOIDS)\(", f.read()))


def read_back(test, path):
    """Every body in the STEP file at `path`, imported into a scratch document."""
    original = app.activeDocument
    occ = step.import_file(new_design(test, direct=True).rootComponent, path)
    original.activate()
    return step.occurrence_bodies(occ)


def julia_document(test, name):
    """One of the Julia add-in's test documents, open until `test` ends and closed unsaved.
    The test skips where this account cannot reach them. They live in another team's hub, where
    Fusion asks, in a modal dialog for every time such a design becomes active, whether to go on
    editing a design whose changes may not save; nothing in the API answers it, and the dialogs
    pile up and block every command. Open unseen, a design never becomes active."""
    hub, project, folder = JULIA_DOCUMENTS
    found = [
        f for h in app.data.dataHubs if h.name == hub for p in h.dataProjects if p.name == project
        for d in p.rootFolder.dataFolders if d.name == folder for f in d.dataFiles if f.name == name
    ]
    if not found:
        raise unittest.SkipTest(f"{name} is not in {hub}/{project}/{folder} for this account")
    doc = app.documents.open(found[0], False)
    test.addCleanup(doc.close, False)
    return adsk.fusion.Design.cast(doc.products.itemByProductType("DesignProductType"))


def bounds(body):
    bb = body.boundingBox
    return [bb.minPoint.x, bb.minPoint.y, bb.minPoint.z, bb.maxPoint.x, bb.maxPoint.y, bb.maxPoint.z]


class ExportBody(unittest.TestCase):
    def assertBounds(self, body, expected):
        actual = bounds(body)
        for a, e in zip(actual, expected):
            self.assertAlmostEqual(a, e, delta=TOL_CM, msg=f"{actual} != {expected}")

    def test_a_root_body_is_written_where_it_stands(self):
        body = box(new_design(self).rootComponent, (1, 2, 3), (2, 3, 4))
        path = written(body)
        self.assertEqual(solids(path), 1)
        [found] = read_back(self, path)
        self.assertBounds(found, [1, 2, 3, 3, 5, 7])

    def test_a_body_in_a_moved_occurrence_is_written_where_the_document_shows_it(self):
        root = new_design(self).rootComponent
        occ = root.occurrences.addNewComponent(moved(90, (10, 20, 30)))
        native = box(occ.component, (0, 0, 0), (2, 3, 4))
        # A quarter turn about z takes x to y and y to -x.
        [found] = read_back(self, written(native.createForAssemblyContext(occ)))
        self.assertBounds(found, [7, 20, 30, 10, 22, 34])

    def test_a_body_in_nested_moved_occurrences_takes_both_moves(self):
        root = new_design(self).rootComponent
        outer = root.occurrences.addNewComponent(moved(0, (10, 0, 0)))
        inner = outer.component.occurrences.addNewComponent(moved(0, (0, 5, 0)))
        box(inner.component, (0, 0, 0), (1, 1, 1))
        [body] = [b for o in root.allOccurrences for b in o.bRepBodies]
        [found] = read_back(self, written(body))
        self.assertBounds(found, [10, 5, 0, 11, 6, 1])

    def test_a_body_in_a_hidden_occurrence_is_written(self):
        root = new_design(self).rootComponent
        occ = root.occurrences.addNewComponent(moved(0, (0, 0, 10)))
        native = box(occ.component, (0, 0, 0), (1, 2, 1))
        occ.isLightBulbOn = False
        path = written(native.createForAssemblyContext(occ))
        self.assertEqual(solids(path), 1)
        [found] = read_back(self, path)
        self.assertBounds(found, [0, 0, 10, 1, 2, 11])

    def test_one_body_of_several_in_its_component_is_written_alone(self):
        root = new_design(self).rootComponent
        bodies = [box(root, (5 * i, 0, 0), (1 + i, 1, 1)) for i in range(3)]
        path = written(bodies[1])
        self.assertEqual(solids(path), 1)
        [found] = read_back(self, path)
        self.assertBounds(found, [5, 0, 0, 7, 1, 1])

    def test_a_body_of_a_direct_design_is_written(self):
        body = box(new_design(self, direct=True).rootComponent, (1, 1, 1), (2, 2, 2))
        [found] = read_back(self, written(body))
        self.assertBounds(found, [1, 1, 1, 3, 3, 3])

    def test_a_body_of_a_part_design_is_written(self):
        design = new_design(self)
        design.designIntent = INTENTS.PartDesignIntentType
        body = box(design.rootComponent, (0, 0, 0), (1, 2, 3))
        [found] = read_back(self, written(body))
        self.assertBounds(found, [0, 0, 0, 1, 2, 3])

    def test_a_body_of_an_assembly_design_is_written(self):
        design = new_design(self)
        design.designIntent = INTENTS.AssemblyDesignIntentType
        occ = design.rootComponent.occurrences.addNewComponent(moved(0, (0, 0, 5)))
        native = box(occ.component, (0, 0, 0), (1, 2, 3))
        [found] = read_back(self, written(native.createForAssemblyContext(occ)))
        self.assertBounds(found, [0, 0, 5, 1, 2, 8])

    def test_a_picture_of_the_body_alone_is_drawn_beside_it(self):
        body = box(new_design(self).rootComponent, (0, 0, 0), (1, 2, 3))
        folder = tempfile.mkdtemp(prefix="tp-test-")
        picture = os.path.join(folder, "part.png")
        step.export_body(body, os.path.join(folder, "part.step"), picture)
        with open(picture, "rb") as f:
            png = f.read()
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        # The header's width and height, big-endian, after its length and type.
        self.assertEqual((int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big")), (step.THUMBNAIL_PX,) * 2)

    def test_writing_leaves_the_document_as_it_was(self):
        design = new_design(self)
        root = design.rootComponent
        body = box(root, (0, 0, 0), (1, 1, 1))
        documents = app.documents.count
        step.export_body(body, os.path.join(tempfile.mkdtemp(prefix="tp-test-"), "part.step"))
        self.assertEqual(app.activeDocument, design.parentDocument)
        self.assertEqual(app.documents.count, documents)
        self.assertEqual((root.occurrences.count, root.bRepBodies.count), (0, 1))


class ExportJuliaDocuments(unittest.TestCase):
    """The documents whose bodies the Julia add-in's export needed its fallbacks for, which the
    scratch document needs none of. A turned body's box is the native box's corners turned, not
    the body's own, so where a body lands is judged by its center of mass instead."""

    def assertWrittenInPlace(self, body):
        path = written(body)
        self.assertEqual(solids(path), 1)
        [found] = read_back(self, path)
        # Fusion's own mass properties are a coarse estimate unless asked for more.
        accuracy = adsk.fusion.CalculationAccuracy.VeryHighCalculationAccuracy
        expected, actual = body.getPhysicalProperties(accuracy), found.getPhysicalProperties(accuracy)
        self.assertLess(expected.centerOfMass.distanceTo(actual.centerOfMass), NURBS_TOL_CM)
        self.assertAlmostEqual(actual.volume / expected.volume, 1, delta=NURBS_VOLUME_TOL)

    def test_the_part_stock_and_soft_jaws_of_a_parametric_setup_are_written_in_place(self):
        # Julia's copy into a component failed on the part, and its hidden soft jaws once wrote
        # empty files.
        design = julia_document(self, "parametric_stock_in_setup_test")
        bodies = [
            b for o in design.rootComponent.allOccurrences if o.fullPathName.startswith(("Part:", "Stock:", "Soft Jaws:"))
            for b in o.bRepBodies if b.isSolid
        ]
        self.assertEqual((len(bodies), sum(not b.isVisible for b in bodies)), (16, 9))
        for body in bodies:
            with self.subTest(body=f"{body.assemblyContext.fullPathName}/{body.name}"):
                self.assertWrittenInPlace(body)

    def test_a_body_turned_off_the_axes_is_written_in_place(self):
        design = julia_document(self, "SoftJawMaker_TestCase")
        [occ] = [o for o in design.rootComponent.allOccurrences if o.fullPathName == "Part:1"]
        self.assertWrittenInPlace(occ.bRepBodies.item(0))


class ImportFile(unittest.TestCase):
    def two_boxes(self):
        """A STEP file of two boxes, one at the origin and one 3 along x."""
        source = new_design(self, direct=True).rootComponent
        box(source, (0, 0, 0), (1, 1, 1))
        box(source, (3, 0, 0), (1, 1, 1))
        path = os.path.join(tempfile.mkdtemp(prefix="tp-test-"), "two.step")
        em = source.parentDesign.exportManager
        self.assertTrue(em.execute(em.createSTEPExportOptions(path, source)))
        return path

    def test_the_import_returns_its_occurrence_holding_the_files_bodies(self):
        path = self.two_boxes()
        root = new_design(self).rootComponent
        earlier = root.occurrences.addNewComponent(adsk.core.Matrix3D.create())
        occ = step.import_file(root, path)
        self.assertNotEqual(occ, earlier)
        self.assertEqual(root.occurrences.count, 2)
        self.assertEqual(sorted(round(bounds(b)[0], 6) for b in step.occurrence_bodies(occ)), [0, 3])

    def test_a_file_fusion_cannot_read_is_refused_and_leaves_nothing(self):
        path = os.path.join(tempfile.mkdtemp(prefix="tp-test-"), "broken.step")
        with open(path, "w", encoding="utf-8") as f:
            f.write("ISO-10303-21;\nnot a STEP file\n")
        root = new_design(self).rootComponent
        root.occurrences.addNewComponent(adsk.core.Matrix3D.create())
        with self.assertRaises(ValueError):
            step.import_file(root, path)
        self.assertEqual(root.occurrences.count, 1)

    def test_a_sheet_fusion_cannot_read_is_bad_input(self):
        # `create_operations` leaves a note for an operation whose selection raises ValueError,
        # and goes on with the rest of the job.
        class Export:
            def entry(self, name):
                return b"ISO-10303-21;\nnot a STEP file\n"

        design = new_design(self)
        with self.assertRaises(ValueError):
            fusion.Sheets(design, Export()).faces("sheets/1.step")
        self.assertEqual(design.rootComponent.occurrences.count, 0)

    def test_a_direct_design_takes_the_file_too(self):
        root = new_design(self, direct=True).rootComponent
        occ = step.import_file(root, self.two_boxes())
        self.assertEqual(len(step.occurrence_bodies(occ)), 2)

    def test_a_part_design_takes_the_file_only_once_made_hybrid(self):
        # Why `populate` refuses a part design, and `materialize` makes its direct one hybrid.
        path = self.two_boxes()
        for direct in (False, True):
            with self.subTest(direct=direct):
                design = new_design(self)
                design.designIntent = INTENTS.PartDesignIntentType
                if direct:
                    design.designType = adsk.fusion.DesignTypes.DirectDesignType
                self.assertTrue(fusion.is_part_design(design))
                root = design.rootComponent
                with self.assertRaises(RuntimeError):
                    step.import_file(root, path)
                with self.assertRaises(RuntimeError):
                    root.occurrences.addNewComponent(adsk.core.Matrix3D.create())
                design.designIntent = INTENTS.HybridDesignIntentType
                self.assertFalse(fusion.is_part_design(design))
                self.assertEqual(len(step.occurrence_bodies(step.import_file(root, path))), 2)

    def test_an_assembly_design_takes_the_file_as_it_is(self):
        design = new_design(self)
        design.designIntent = INTENTS.AssemblyDesignIntentType
        self.assertFalse(fusion.is_part_design(design))
        occ = step.import_file(design.rootComponent, self.two_boxes())
        self.assertEqual(len(step.occurrence_bodies(occ)), 2)
