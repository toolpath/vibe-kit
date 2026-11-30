"""What the Fusion tests build their documents from. Lengths are Fusion's cm."""

import math

import adsk.core
import adsk.fusion

app = adsk.core.Application.get()


def new_design(test, direct=False):
    """A fresh design document, closed when `test` ends."""
    doc = app.documents.add(adsk.core.DocumentTypes.FusionDesignDocumentType)
    test.addCleanup(doc.close, False)
    design = adsk.fusion.Design.cast(doc.products.itemByProductType("DesignProductType"))
    if direct:
        design.designType = adsk.fusion.DesignTypes.DirectDesignType
    return design


def box(component, lower, size):
    """A box body in `component`, from its corner `lower`, the way the design's type takes one."""
    center = adsk.core.Point3D.create(*(l + s / 2 for l, s in zip(lower, size)))
    obb = adsk.core.OrientedBoundingBox3D.create(
        center, adsk.core.Vector3D.create(1, 0, 0), adsk.core.Vector3D.create(0, 1, 0), *size
    )
    temp = adsk.fusion.TemporaryBRepManager.get().createBox(obb)
    if component.parentDesign.designType == adsk.fusion.DesignTypes.DirectDesignType:
        return component.bRepBodies.add(temp)
    feature = component.features.baseFeatures.add()
    feature.startEdit()
    try:
        component.bRepBodies.add(temp, feature)
    finally:
        feature.finishEdit()
    return feature.bodies.item(0)


def moved(rotation_deg, translation):
    """A turn about z through the origin, then a translation."""
    m = adsk.core.Matrix3D.create()
    m.setToRotation(math.radians(rotation_deg), adsk.core.Vector3D.create(0, 0, 1), adsk.core.Point3D.create(0, 0, 0))
    m.translation = adsk.core.Vector3D.create(*translation)
    return m
