"""Motion check of a plan and of the Fusion operations made from it.

    from camkit.workspace.motion_check import check_motion

    result = check_motion(export, report, plan, mesh, posted=run,
                          part_from_world=target.transform.inverse(), maps=maps)
    print(result.summary())

``export`` is the plan's CAM export (``Engine.cam_export``), ``mesh`` the
report's analysis mesh (``Engine.analysis_mesh``, unmetered), ``posted`` an
optional ``camkit.fusion.post_operations`` run of the workspace's operations.
Fusion operations are matched to export passes by their ownership marker only:
the ADR 0011 pass key (``<plan>/setup/<n>/<signature>#<k>``) or, for markers
naming the pass itself (``.../<pass name>``), the pass name within its setup.
Anything else is reported ``not_checked``, never skipped silently.

Pure: no Engine or Fusion calls here.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from camkit.cam_export import CamExport
from camkit.cam_export.records import MillingAction
from camkit.engine.mesh import AnalysisMesh
from camkit.engine.records import Plan, Report
from camkit.fusion.post import PostRun
from camkit.geometry import RigidTransform
from camkit.maps import PartMaps
from camkit.verify import (
    CheckParameters,
    MotionReport,
    NotCheckedItem,
    OperationMotion,
    sample_surface,
    verify_motion,
)
from camkit.verify.gcode import parse, posted_motion
from camkit.verify.surface import SPACING_MM

from .passes import ExportSetup, export_setups
from .verify import classify


@dataclass(frozen=True, slots=True)
class PassRef:
    """The export pass a Fusion operation realises, and by what evidence."""

    export_index: int
    setup_idx: int
    name: str
    evidence: str


def match_operation(
    logical_id: str | None, setups: tuple[ExportSetup, ...]
) -> PassRef | str:
    """The export pass an ownership marker names, or why none."""
    if not logical_id:
        return "the operation carries no ownership marker"
    parts = logical_id.split("/")
    if len(parts) >= 4 and parts[-3] == "setup" and parts[-2].isdigit():
        n, key = int(parts[-2]), parts[-1]
        signature = key.split("#", 1)[0]
        for s in setups:
            if s.setup_idx != n:
                continue
            for p in s.passes:
                if p.signature == signature:
                    return PassRef(p.export_index, n, p.name, f"pass key {key}")
        return f"no export pass of setup {n} has the key {key!r}"
    name = parts[-1]
    hits = [(s, p) for s in setups for p in s.passes if p.name == name]
    if len(hits) == 1:
        s, p = hits[0]
        return PassRef(p.export_index, s.setup_idx, p.name, f"pass name {name!r}")
    if hits:
        return f"the pass name {name!r} is in {len(hits)} setups"
    return f"no export pass matches the marker {logical_id!r}"


def fusion_motions(
    posted: PostRun,
    export: CamExport,
    plan: Plan,
    *,
    part_from_world: RigidTransform | None = None,
) -> tuple[list[OperationMotion], list[NotCheckedItem]]:
    """Each posted operation as motion in part coordinates, matched to its
    export action; and those that could not be, with why. An operation whose
    path is empty (current, with no toolpath: nothing to post) is checked as
    motion with no moves, so Fusion's coverage is still judged."""
    setups = export_setups(export, plan)
    to_part = part_from_world or RigidTransform.identity()
    motions: list[OperationMotion] = []
    skipped: list[NotCheckedItem] = []
    for row in posted.operations:
        label = row.name or f"operation {row.operation_id}"
        empty = (
            row.status == "no_toolpath"
            and row.state is not None
            and classify(row.state) == "empty"
        )
        if row.status != "posted" and not empty:
            why = row.status + (f": {row.error}" if row.error else "")
            skipped.append(NotCheckedItem(label, "fusion", f"not posted ({why})"))
            continue
        ref = match_operation(row.logical_id, setups)
        if isinstance(ref, str):
            skipped.append(NotCheckedItem(label, "fusion", ref))
            continue
        action = export.actions[ref.export_index]
        if not isinstance(action, MillingAction) or row.wcs_world is None:
            skipped.append(
                NotCheckedItem(label, "fusion", "no milling action or setup WCS")
            )
            continue
        if empty:
            motions.append(
                OperationMotion(
                    name=label,
                    source="fusion",
                    action=action.index,
                    setup=action.setup,
                    tool=str(action.tool),
                    axial_stock=action.axial_stock_to_leave,
                    radial_stock=action.radial_stock_to_leave,
                    tolerance=0.0 if action.plan is None else action.plan.tolerance,
                    paths=(),
                    operation_id=row.operation_id,
                    notes=("Fusion generated an empty path",),
                )
            )
            continue
        program = parse(row.gcode())
        top = None if action.plan is None else action.plan.heights.top
        motions.append(
            posted_motion(
                program,
                row.wcs_world.transformed(to_part),
                name=label,
                action=action.index,
                setup=action.setup,
                tool=str(action.tool),
                axial_stock=action.axial_stock_to_leave,
                radial_stock=action.radial_stock_to_leave,
                tolerance=0.0 if action.plan is None else action.plan.tolerance,
                operation_id=row.operation_id,
                top=top,
            )
        )
    return motions, skipped


def check_motion(
    export: CamExport,
    report: Report,
    plan: Plan,
    mesh: AnalysisMesh,
    *,
    posted: PostRun | None = None,
    part_from_world: RigidTransform | None = None,
    maps: PartMaps | None = None,
    parameters: CheckParameters | None = None,
    spacing_mm: float = SPACING_MM,
    fusion_not_checked: Sequence[NotCheckedItem] = (),
) -> MotionReport:
    """Check the plan's own motion and, with ``posted``, Fusion's, against
    the report's analysis mesh. ``part_from_world`` maps Fusion world to the
    part's (captured component's) coordinates; identity when omitted.
    ``fusion_not_checked`` names Fusion operations asked for but not posted:
    with them Fusion counts as checked in part, even when nothing posted.

    Raises ``mesh_mismatch`` when ``mesh`` is not ``report``'s."""
    mesh.check(report)
    surface = sample_surface(mesh, list(report.regions), spacing=spacing_mm)
    fusion: list[OperationMotion] | None = [] if fusion_not_checked else None
    skipped: list[NotCheckedItem] = list(fusion_not_checked)
    if posted is not None:
        fusion, unread = fusion_motions(
            posted, export, plan, part_from_world=part_from_world
        )
        skipped += unread
    return verify_motion(
        surface,
        export,
        fusion=fusion,
        fusion_not_checked=skipped,
        report=report,
        plan=plan,
        maps=maps,
        parameters=parameters,
    )


__all__ = ["PassRef", "check_motion", "fusion_motions", "match_operation"]
