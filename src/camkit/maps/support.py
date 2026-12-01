"""Support geometry: what the Engine used to make each action, in Fusion world.

From the CAM export (when one is at hand): the machined-face sheet matched to
Fusion faces, the tactic's curves (containment, walls, outlines, edges,
bounds), hole lines, the setup WCS and the stock box. From the plan alone:
the setup's tool axis. Part coordinates go to world through the capture
placement.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from camkit.cam_export import CamExport, Curve, MillingAction
from camkit.cam_export.records import (
    BoreTactic,
    ChamferTactic,
    ContourTactic,
    DrillCycleTactic,
    FaceTactic,
    FloorTactic,
    RoughTactic,
    SlotTactic,
    SurfaceFinishTactic,
    ThreadMillTactic,
    TraceTactic,
    UndercutTactic,
)
from camkit.cam_export.translate.passes import chain
from camkit.engine import Plan, Records
from camkit.fusion.records import FaceSet
from camkit.geometry import Frame, RigidTransform, Vec3
from camkit.ids import ActionId

from .evidence import Confidence, Evidence
from .records import SupportGeometry, SupportKind
from .step_faces import (
    SheetFaceMatch,
    StepFace,
    StepReadError,
    match_sheet_faces,
    read_step_faces,
)


class SupportSet(Records[str, SupportGeometry]):
    """Support geometry by ``support_id``; :meth:`of` lists one action's."""

    def __init__(self, items: Iterable[SupportGeometry]) -> None:
        super().__init__(items, key=lambda s: s.support_id, label="support geometry")

    def of(self, action_id: str) -> tuple[SupportGeometry, ...]:
        return tuple(s for s in self if s.action_id == action_id)


def _curves(tactic: object) -> list[tuple[SupportKind, tuple[Curve, ...]]]:
    out: list[tuple[SupportKind, tuple[Curve, ...]]] = []
    if isinstance(tactic, FaceTactic | SlotTactic):
        out.append(("outlines", tactic.outlines))
    if isinstance(tactic, RoughTactic | FloorTactic) and tactic.containment:
        out.append(("containment", tactic.containment))
    if isinstance(tactic, ContourTactic):
        out.append(("walls", tactic.walls))
        if tactic.containment:
            out.append(("containment", tactic.containment))
    if isinstance(tactic, BoreTactic | UndercutTactic):
        out.append(("walls", tactic.walls))
    if isinstance(tactic, ChamferTactic):
        out.append(("edges", tactic.edges))
    if isinstance(tactic, SurfaceFinishTactic) and tactic.bound_curves:
        out.append(("bounds", tactic.bound_curves))
    return out


def _box(
    lower: Vec3, upper: Vec3, frame: Frame, to_world: RigidTransform
) -> tuple[Vec3, ...]:
    corners = [
        Vec3(x, y, z)
        for x in (lower.x, upper.x)
        for y in (lower.y, upper.y)
        for z in (lower.z, upper.z)
    ]
    return tuple(to_world.point(frame.to_parent_point(c)) for c in corners)


def support_geometry(
    plan: Plan,
    placement: RigidTransform,
    *,
    export: CamExport | None = None,
    joins: Mapping[int, ActionId] | None = None,
    join_problems: Mapping[int, str] | None = None,
    faces: FaceSet | None = None,
) -> tuple[SupportSet, Mapping[ActionId, tuple[SheetFaceMatch, ...]]]:
    """Every action's support geometry and its sheet face matches.

    ``joins`` maps export action index -> plan action id (from
    ``camkit.cam_export.translate.join_plan``); ``join_problems`` says which
    joins are doubtful.
    """
    out: list[SupportGeometry] = []
    sheets: dict[ActionId, tuple[SheetFaceMatch, ...]] = {}
    plan_id = plan.plan_id
    for setup in plan.setups:
        if setup.direction is None:
            continue
        axis = placement.direction(setup.direction)
        for action in setup.actions:
            out.append(
                SupportGeometry(
                    support_id=f"{plan_id}/{action.action_id}/tool_axis/0",
                    action_id=action.action_id,
                    kind="tool_axis",
                    source="plan:setup.direction",
                    points_world=(),
                    closed=False,
                    faces=(),
                    frame_world=None,
                    direction_world=axis,
                    evidence=Evidence.of(
                        "engine_ids", "exact", "the setup's direction"
                    ),
                )
            )
    if export is None or joins is None:
        return SupportSet(out), sheets
    problems = join_problems or {}
    by_index = {a.index: a for a in export.milling_actions()}
    parsed: dict[str, tuple[SheetFaceMatch, ...]] = {}
    read: dict[str, tuple[StepFace, ...] | str] = {}
    for index, action_id in joins.items():
        a = by_index.get(index)
        if a is None:
            continue
        note = problems.get(index, "")
        confidence: Confidence = "medium" if note else "exact"
        joined = Evidence.of(
            "engine_ids",
            confidence,
            f"export action {index} joined by setup and order"
            + (f" ({note})" if note else ""),
        )
        out += _from_action(plan_id, action_id, a, export, placement, joined)
        name = None if a.plan is None or a.plan.sheets is None else a.plan.sheets.step
        if name is None:
            continue
        if name not in read:
            try:
                read[name] = read_step_faces(export.entry(name))
            except StepReadError as e:
                # One sheet the reader cannot follow costs its own links only.
                read[name] = f"sheet unreadable ({e.message})"
        step = read[name]
        if name not in parsed:
            parsed[name] = (
                ()
                if faces is None or isinstance(step, str)
                else match_sheet_faces(step, faces)
            )
        matches = parsed[name]
        sheets[action_id] = matches
        matched = tuple(sorted({f for m in matches for f in m.faces}))
        exact = all(len(m.faces) == 1 for m in matches) and bool(matches)
        sheet_note = (
            step
            if isinstance(step, str)
            else f"{len(matches)} sheet faces, each on one Fusion face"
            if exact
            else f"{sum(1 for m in matches if not m.faces)} sheet faces unmatched, "
            f"{sum(1 for m in matches if len(m.faces) > 1)} on several faces"
            if faces is not None
            else "no Fusion faces to match"
        )
        points: list[Vec3] = []
        if faces is None and not isinstance(step, str):
            for f in step:
                points += [placement.point(p) for p in f.points]
        out.append(
            SupportGeometry(
                support_id=f"{plan_id}/{action_id}/machined_faces/0",
                action_id=action_id,
                kind="machined_faces",
                source=f"cam_export:{name}",
                points_world=tuple(points),
                closed=False,
                faces=matched,
                frame_world=None,
                direction_world=None,
                evidence=Evidence.of(
                    "sheet_geometry",
                    "high" if exact and not note else "medium" if matched else "none",
                    sheet_note,
                    sheet_faces=float(len(matches)),
                ),
            )
        )
    return SupportSet(out), sheets


def _from_action(
    plan_id: str,
    action_id: ActionId,
    a: MillingAction,
    export: CamExport,
    placement: RigidTransform,
    joined: Evidence,
) -> list[SupportGeometry]:
    out: list[SupportGeometry] = []
    setup = export.setup_of(a)
    wcs = setup.wcs

    def item(
        kind: SupportKind,
        n: int,
        source: str,
        points: tuple[Vec3, ...] = (),
        closed: bool = False,
        frame: Frame | None = None,
    ) -> SupportGeometry:
        return SupportGeometry(
            support_id=f"{plan_id}/{action_id}/{kind}/{n}",
            action_id=action_id,
            kind=kind,
            source=source,
            points_world=points,
            closed=closed,
            faces=(),
            frame_world=frame,
            direction_world=None,
            evidence=joined,
        )

    out.append(
        item(
            "wcs",
            0,
            f"cam_export:setups[{setup.index}].wcs",
            frame=wcs.transformed(placement),
        )
    )
    stock = export.initial_stock
    if stock.box is not None:
        corners = _box(stock.box.lower, stock.box.upper, stock.box.frame, placement)
    else:
        corners = _box(stock.bounds_min, stock.bounds_max, Frame.world(), placement)
    out.append(item("stock_box", 0, "cam_export:initial_stock", corners, closed=True))
    if a.plan is None:
        return out
    tactic = a.plan.tactic
    for kind, curves in _curves(tactic):
        for n, c in enumerate(curves):
            pts = tuple(placement.point(p) for p in chain(c, wcs).points())
            out.append(
                item(kind, n, f"cam_export:tactic.{kind}[{n}]", pts, c.is_closed)
            )
    if isinstance(tactic, DrillCycleTactic | ThreadMillTactic):
        for n, h in enumerate(tactic.holes):
            pts = (placement.point(h.start), placement.point(h.bottom))
            out.append(item("holes", n, f"cam_export:tactic.holes[{n}]", pts))
    if isinstance(tactic, TraceTactic):
        for n, lap in enumerate(tactic.laps):
            pts = tuple(placement.point(wcs.to_parent_point(p)) for p in lap.points)
            out.append(
                item("outlines", n, f"cam_export:tactic.laps[{n}]", pts, lap.is_closed)
            )
    return out


__all__ = ["SupportSet", "support_geometry"]
