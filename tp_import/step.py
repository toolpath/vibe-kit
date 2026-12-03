"""STEP files in and out of Fusion: the body the add-in uploads, and the part and sheets of faces
a CAM export brings back.

Fusion writes STEP for a whole component, never for one body, so a body is written from a
scratch document holding a copy of it alone. Copying a body as an occurrence sees it (a proxy)
keeps it where the document shows it, so the file is in the document's coordinates, whatever
occurrences the body sits in, hidden or not.
"""

import adsk.core
import adsk.fusion

from . import assembly

app = adsk.core.Application.get()
# A picture's side, in pixels: twice what the palette shows, for screens that scale.
THUMBNAIL_PX = 128


def export_body(body, path, thumbnail=None):
    """Write `body` alone to the STEP file `path`, where the document shows it, and given a
    `thumbnail` path, a PNG picture of it alone there, where Fusion can draw one. Fusion has no
    hidden document, so the scratch one shows until it is closed; the original is made active
    again whatever happens (`assembly.in_scratch_document`). Returns None, or why the original
    is not active again, in words."""
    original = app.activeDocument
    copy = adsk.fusion.TemporaryBRepManager.get().copy(body)
    doc = app.documents.add(adsk.core.DocumentTypes.FusionDesignDocumentType)

    def write():
        design = adsk.fusion.Design.cast(doc.products.itemByProductType("DesignProductType"))
        design.designType = adsk.fusion.DesignTypes.DirectDesignType
        design.rootComponent.bRepBodies.add(copy)
        em = design.exportManager
        if not em.execute(em.createSTEPExportOptions(path, design.rootComponent)):
            raise RuntimeError("Fusion did not write the part as STEP")
        if thumbnail:
            try:
                design.rootComponent.createThumbnail(THUMBNAIL_PX, THUMBNAIL_PX, "PNG").saveToFile(thumbnail)
            except RuntimeError:
                # A picture is for show: a part without one is calculated all the same.
                pass

    _, error = assembly.in_scratch_document(original, doc, write)
    return error


def import_file(component, path):
    """Import the STEP file at `path` into `component`; returns the occurrence it arrives as,
    which holds the file's bodies (`occurrence_bodies`). A file it reads no part from is refused
    as bad input, a `ValueError`, leaving nothing behind."""
    options = app.importManager.createSTEPImportOptions(path)
    occurrences = [adsk.fusion.Occurrence.cast(o) for o in app.importManager.importToTarget2(options, component)]
    # What Fusion cannot read as STEP arrives as an empty occurrence, not an error.
    if len(occurrences) != 1 or not occurrence_bodies(occurrences[0]):
        for occ in occurrences:
            occ.deleteMe()
        raise ValueError(f"Fusion read no part from {path}")
    return occurrences[0]


def occurrence_bodies(occ):
    """The bodies of `occ` and of every occurrence under it: a file in several pieces can
    arrive as an assembly, its bodies in child occurrences."""
    bodies = list(occ.bRepBodies)
    for child in occ.childOccurrences:
        bodies += occurrence_bodies(child)
    return bodies
