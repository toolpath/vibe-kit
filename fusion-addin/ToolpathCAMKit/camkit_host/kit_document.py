"""Kit document handlers: context, capture and face reads (mm, full precision)."""

from __future__ import annotations

import os
import time
from pathlib import Path

import adsk.core
import adsk.fusion

from . import discovery, targets
from . import faces as face_reads
from .results import (
    Refused,
    ToolResult,
    active_design,
    document_identity,
    ok,
    refuse,
    refused,
)

_SELECTION_ROWS = 20


def _selection(ui: adsk.core.UserInterface) -> tuple[dict[str, object], list[str]]:
    selections = ui.activeSelections
    rows: list[dict[str, object]] = []
    paths: list[str] = []
    for i in range(selections.count):
        entity = selections.item(i).entity
        path = targets.occurrence_path_of(entity)
        if path is not None and path not in paths:
            paths.append(path)
        if len(rows) < _SELECTION_ROWS:
            rows.append({"object_type": entity.objectType, "occurrence_path": path})
    summary = {
        "count": selections.count,
        "items": rows,
        "truncated": selections.count > len(rows),
    }
    return summary, paths


def _default(
    eligible: list[targets.Target], selected: list[str]
) -> tuple[str | None, str]:
    by_path = {t.path for t in eligible}
    chosen = [p for p in selected if p in by_path]
    if len(chosen) == 1:
        return chosen[0], "selected eligible occurrence"
    if len(chosen) > 1:
        return None, f"{len(chosen)} eligible occurrences are selected; choose one"
    if "" in by_path:
        return "", "single-solid root component"
    if not eligible:
        return None, "no eligible target: need a leaf occurrence or root with one solid"
    return (
        None,
        f"{len(eligible)} eligible occurrences; select one in Fusion or name it",
    )


def kit_context(max_targets: int = 200) -> ToolResult:
    """Active document identity, selection and eligible capture targets."""
    app = adsk.core.Application.get()
    doc = app.activeDocument
    if doc is None:
        return refuse("no_active_design", "No document is open in Fusion.")
    design = active_design()
    if isinstance(design, Refused):
        return design.result
    ui = app.userInterface
    workspace = ui.activeWorkspace
    selection, selected = _selection(ui)
    eligible, complete = targets.eligible(design)
    default, reason = _default(eligible, selected)
    limit = max(1, min(int(max_targets), 1000))
    # itemByProductType raises (not None) when the product is absent.
    products = doc.products
    has_cam = any(
        products.item(i).productType == "CAMProductType" for i in range(products.count)
    )
    return ok(
        {
            "document": document_identity(doc),
            "has_cam": has_cam,
            "workspace_id": workspace.id if workspace is not None else None,
            "selection": selection,
            "targets": [t.describe() for t in eligible[:limit]],
            "targets_total": len(eligible),
            "targets_truncated": len(eligible) > limit,
            "occurrence_walk_complete": complete,
            "default_target": default,
            "default_reason": reason,
        }
    )


def _snapshot(
    design: adsk.fusion.Design, path: str
) -> targets.Target | targets.Refusal:
    return targets.resolve(design, path)


WORKSPACES_DIR = "workspaces"


def capture_path(raw: str) -> Path | str:
    """The new STEP file ``raw`` names, or why not: an absolute ``.step``/``.stp``
    path that does not exist yet (not even as a link), in an existing folder
    named without links or '..', inside ``<kit root>/workspaces``. The host runs
    unsandboxed, so it writes nowhere else."""
    out = Path(raw)
    if not raw or not out.is_absolute():
        return "file_path must be an absolute path."
    if out.suffix.lower() not in (".step", ".stp"):
        return "file_path must end in .step or .stp."
    if os.path.lexists(out):
        return f"'{out}' already exists; pass a new path."
    try:
        folder = out.parent.resolve(strict=True)
    except OSError:
        return f"The folder '{out.parent}' does not exist."
    if folder != out.parent or not folder.is_dir():
        return "file_path must be in a folder named without links or '..'."
    try:
        allowed = (discovery.kit_root() / WORKSPACES_DIR).resolve(strict=True)
    except OSError:
        return "The kit's workspaces folder does not exist."
    if not folder.is_relative_to(allowed):
        return f"file_path must be inside the kit's workspaces folder ({allowed})."
    return out


def kit_capture(
    target: str = "", file_path: str = "", require_saved: bool = True
) -> ToolResult:
    """Export the target component's STEP in its own coordinates."""
    app = adsk.core.Application.get()
    doc = app.activeDocument
    design = active_design()
    if isinstance(design, Refused):
        return design.result
    if doc is None:
        return refuse("no_active_design", "No document is open in Fusion.")
    if require_saved and not doc.isSaved:
        return refuse(
            "save_required", "Save the design once so it has a durable identity."
        )
    out = capture_path(file_path)
    if isinstance(out, str):
        return refuse("invalid_input", out)
    before = _snapshot(design, target)
    if isinstance(before, targets.Refusal):
        return refused(before)
    if before.occurrence is None and targets.has_helper(design):
        # The root's STEP would carry the helper sheets and sketches with the part.
        return refuse(
            "helper_geometry_present",
            "The root component holds the executor's helper geometry; remove it "
            "(kit_exec_cleanup) before capturing the root body.",
        )
    revision, transform = before.body.revisionId, before.transform_mm()
    started = time.time()
    options = design.exportManager.createSTEPExportOptions(str(out), before.component)
    returned = design.exportManager.execute(options)
    written = (
        out.is_file()
        and out.stat().st_size > 0
        and out.stat().st_mtime >= started - 2.0
    )
    if not written:
        return refuse(
            "export_failed",
            "Fusion did not write the STEP file.",
            {"execute_returned": bool(returned), "file_path": str(out)},
        )
    after = _snapshot(design, target)
    if isinstance(after, targets.Refusal):
        return refused(after)
    if after.body.revisionId != revision or not targets.same_transform(
        transform, after.transform_mm()
    ):
        return refuse(
            "capture_changed",
            "The body or its placement changed during export; capture again.",
            {"revision_before": revision, "revision_after": after.body.revisionId},
        )
    box = after.body.boundingBox
    return ok(
        {
            "document": document_identity(doc),
            **after.describe(),
            "bounding_box_mm": {
                "min": targets.point_mm(box.minPoint),
                "max": targets.point_mm(box.maxPoint),
            },
            "export_frame": "component",
            "file_path": str(out),
            "size_bytes": os.path.getsize(out),
        }
    )


def kit_faces(
    target: str = "", revision: str = "", offset: int = 0, limit: int = 200
) -> ToolResult:
    """Faces of the target body in component space, paged."""
    design = active_design()
    if isinstance(design, Refused):
        return design.result
    found = targets.resolve(design, target)
    if isinstance(found, targets.Refusal):
        return refused(found)
    observed = found.body.revisionId
    if not revision or revision != observed:
        return refuse(
            "revision_changed",
            "The body revision differs from the expected one; capture again.",
            {"expected": revision, "observed": observed, "occurrence_path": target},
        )
    start = max(0, int(offset))
    count = max(1, min(int(limit), 1000))
    rows, total = face_reads.read_faces(found.body, start, count)
    return ok(
        {
            "occurrence_path": found.path,
            "body_name": found.body.name,
            "body_revision": observed,
            "total": total,
            "offset": start,
            "faces": rows,
        }
    )
