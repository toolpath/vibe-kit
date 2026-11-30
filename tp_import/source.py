"""Where a calculation's part came from, and whether it is still there to import into.

A source is the document and the body a calculation was made of, with the body's fingerprint
then, in Fusion's cm: its face count, area and volume, which an edit changes, and where it is,
which moving or turning it changes: its center of mass, its bounding box and its vertices. The
export places its setups where the body stood when it was written, so a calculation imports
into its own document only while that body is there, unedited and unmoved; anything else
imports into a new document. A body turned onto itself, filling the same space, is unmoved.
`change` compares fingerprints without Fusion; `describe` and `find` need it, and import it only
when called, as `tp_import.materialize` does.
"""

import hashlib
import math

# How far an unchanged body's fingerprint may read differently: far below any edit or move.
REL_TOL = 1e-6
POSITION_TOL_CM = 1e-5
# The grid vertices are hashed on, in cm: far finer than a move, far coarser than float noise.
VERTEX_GRID_CM = 1e-6


def change(recorded, current):
    """Why the body with the fingerprint `current` is not the one `recorded`, or None."""
    if recorded["faces"] != current["faces"] or not all(
        math.isclose(recorded[k], current[k], rel_tol=REL_TOL) for k in ("area", "volume")
    ):
        return "the body was edited since"
    if (
        math.dist(recorded["center"], current["center"]) > POSITION_TOL_CM
        or max(abs(a - b) for a, b in zip(recorded["box"], current["box"])) > POSITION_TOL_CM
        or recorded["vertices"] != current["vertices"]
    ):
        return "the body moved or turned since"
    return None


def fingerprint(body):
    """`body`'s fingerprint, where the root assembly sees it."""
    center = body.physicalProperties.centerOfMass
    box = body.boundingBox
    points = sorted(
        tuple(round(c / VERTEX_GRID_CM) for c in (v.geometry.x, v.geometry.y, v.geometry.z)) for v in body.vertices
    )
    return {
        "faces": body.faces.count,
        "area": body.area,
        "volume": body.volume,
        "center": [center.x, center.y, center.z],
        "box": [box.minPoint.x, box.minPoint.y, box.minPoint.z, box.maxPoint.x, box.maxPoint.y, box.maxPoint.z],
        "vertices": hashlib.sha256(repr(points).encode()).hexdigest(),
    }


def body_of(entities):
    """The one solid body `entities` are on: a body itself, or faces, edges or vertices of it,
    which a click in the canvas picks, or an occurrence holding just that body. Raises
    ValueError, saying what to select, for none or several."""
    import adsk.fusion

    from . import step

    bodies = {}
    for entity in entities:
        body = adsk.fusion.BRepBody.cast(entity)
        if body is None and isinstance(entity, (adsk.fusion.BRepFace, adsk.fusion.BRepEdge, adsk.fusion.BRepVertex)):
            body = entity.body
        occ = adsk.fusion.Occurrence.cast(entity)
        if occ:
            solids = [b for b in step.occurrence_bodies(occ) if b.isSolid]
            if len(solids) != 1:
                raise ValueError(f"Select a body: {occ.name} holds {len(solids)} solid bodies")
            body = solids[0]
        if body is None or not body.isSolid:
            raise ValueError("Select a solid body, or a face of one")
        bodies[body.entityToken] = body
    if not bodies:
        raise ValueError("Select a solid body, or a face of one, to calculate its toolpaths")
    if len(bodies) > 1:
        raise ValueError(f"Select one body: the selection is on {len(bodies)}")
    return next(iter(bodies.values()))


def describe(body):
    """The source a calculation of `body` records: its document and the body as the root
    assembly sees it."""
    doc = body.parentComponent.parentDesign.parentDocument
    return {
        # Every tab of a document, at whatever version, shares its creation id; the fingerprint
        # tells whether the body in one of them is still the one calculated.
        "document": {"id": doc.creationId, "name": doc.name},
        "body": {"token": body.entityToken, "name": body.name, "fingerprint": fingerprint(body)},
    }


def find(source):
    """`{body, reason, document}` for importing a calculation from `source` into the active
    document: the body, where it is there unchanged; else why not, and the open document holding
    the source's, where that is another one to switch to."""
    import adsk.core
    import adsk.fusion

    app = adsk.core.Application.get()
    active = app.activeDocument
    wanted = source["document"]
    if active is None or active.creationId != wanted["id"]:
        others = [d for d in app.documents if d.creationId == wanted["id"]]
        return {"body": None, "reason": f"made in {wanted['name']}", "document": others[0] if others else None}
    design = adsk.fusion.Design.cast(active.products.itemByProductType("DesignProductType"))
    bodies = [adsk.fusion.BRepBody.cast(e) for e in design.findEntityByToken(source["body"]["token"])]
    bodies = [b for b in bodies if b]
    if not bodies:
        return {"body": None, "reason": f"{source['body']['name']} is gone from this document", "document": None}
    reason = change(source["body"]["fingerprint"], fingerprint(bodies[0]))
    return {"body": None if reason else bodies[0], "reason": reason, "document": None}
