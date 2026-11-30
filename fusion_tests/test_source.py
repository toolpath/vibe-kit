"""`tp_import.source` against Fusion itself: a calculation's body found again in its document,
and not where it moved, turned, was edited, went, or another document is active.

    python3 devtools/fusion.py test fusion_tests/test_source.py
"""

import math
import unittest

import adsk.core
import adsk.fusion

from fusion_tests.support import box, moved, new_design
from tp_import import source

app = adsk.core.Application.get()


class Find(unittest.TestCase):
    def calculated(self, direct=False):
        """A body in an occurrence turned and moved off the origin, and its source."""
        self.design = new_design(self, direct=direct)
        self.occ = self.design.rootComponent.occurrences.addNewComponent(moved(30, (5, 0, 0)))
        self.native = box(self.occ.component, (0, 0, 0), (2, 3, 4))
        self.body = self.native.createForAssemblyContext(self.occ)
        return source.describe(self.body)

    def test_the_body_is_found_as_it_was(self):
        for direct in (False, True):
            with self.subTest(direct=direct):
                recorded = self.calculated(direct)
                self.assertEqual(recorded["document"]["id"], self.design.parentDocument.creationId)
                found = source.find(recorded)
                self.assertIsNone(found["reason"])
                self.assertEqual(found["body"].entityToken, self.body.entityToken)
                self.assertEqual(found["body"].assemblyContext.fullPathName, self.occ.fullPathName)

    def test_a_moved_body_is_not_imported_into(self):
        recorded = self.calculated()
        self.occ.transform2 = moved(30, (6, 0, 0))
        self.assertEqual(source.find(recorded), {"body": None, "reason": "the body moved or turned since", "document": None})

    def test_a_body_turned_about_its_center_is_not_imported_into(self):
        self.calculated()
        # An L, so no half turn maps it onto itself, turned half round z through its center.
        leg = box(self.occ.component, (0, 0, 0), (1, 6, 4))
        tools = adsk.core.ObjectCollection.create()
        tools.add(leg)
        combines = self.occ.component.features.combineFeatures
        combines.add(combines.createInput(self.native, tools))
        recorded = source.describe(self.body)
        center = self.body.physicalProperties.centerOfMass
        turn = adsk.core.Matrix3D.create()
        turn.setToRotation(math.pi, adsk.core.Vector3D.create(0, 0, 1), center)
        placed = self.occ.transform2
        placed.transformBy(turn)
        self.occ.transform2 = placed
        turned = source.fingerprint(self.body)
        self.assertLess(center.distanceTo(self.body.physicalProperties.centerOfMass), 1e-6)
        self.assertAlmostEqual(turned["volume"], recorded["body"]["fingerprint"]["volume"])
        self.assertEqual(source.find(recorded), {"body": None, "reason": "the body moved or turned since", "document": None})

    def test_an_edited_body_is_not_imported_into(self):
        recorded = self.calculated()
        tool = box(self.occ.component, (1, 1, 3), (2, 3, 4))
        tools = adsk.core.ObjectCollection.create()
        tools.add(tool)
        combines = self.occ.component.features.combineFeatures
        combines.add(combines.createInput(self.native, tools))
        self.assertEqual(source.find(recorded), {"body": None, "reason": "the body was edited since", "document": None})

    def test_a_deleted_body_is_gone(self):
        recorded = self.calculated()
        name = self.native.name
        self.native.deleteMe()
        self.assertEqual(source.find(recorded), {"body": None, "reason": f"{name} is gone from this document", "document": None})

    def test_from_another_document_its_own_is_offered(self):
        recorded = self.calculated()
        own = self.design.parentDocument
        new_design(self)
        found = source.find(recorded)
        self.assertEqual((found["body"], found["reason"]), (None, f"made in {own.name}"))
        self.assertEqual(found["document"], own)
        own.activate()
        self.assertIsNone(source.find(recorded)["reason"])


class BodyOf(unittest.TestCase):
    def setUp(self):
        root = new_design(self).rootComponent
        self.occ = root.occurrences.addNewComponent(moved(30, (5, 0, 0)))
        self.body = box(self.occ.component, (0, 0, 0), (2, 3, 4)).createForAssemblyContext(self.occ)
        self.other = box(root, (10, 0, 0), (1, 1, 1))

    def test_a_face_edge_or_vertex_names_its_body(self):
        for picked in ([self.body.faces.item(0)], [self.body.edges.item(3)], [self.body.vertices.item(5)], [self.body]):
            with self.subTest(picked=type(picked[0]).__name__):
                found = source.body_of(picked)
                self.assertEqual(found.entityToken, self.body.entityToken)
                self.assertEqual(found.assemblyContext.fullPathName, self.occ.fullPathName)

    def test_faces_of_one_body_name_it_once(self):
        found = source.body_of([self.body.faces.item(0), self.body.faces.item(1), self.body.edges.item(0)])
        self.assertEqual(found.entityToken, self.body.entityToken)

    def test_an_occurrence_of_one_body_names_it(self):
        self.assertEqual(source.body_of([self.occ]).entityToken, self.body.entityToken)

    def test_nothing_or_two_bodies_say_what_to_select(self):
        with self.assertRaisesRegex(ValueError, "Select a solid body, or a face of one, to calculate"):
            source.body_of([])
        with self.assertRaisesRegex(ValueError, "Select one body: the selection is on 2"):
            source.body_of([self.body.faces.item(0), self.other.faces.item(0)])
