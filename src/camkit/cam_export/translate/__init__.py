"""Translate a CAM export's passes into Fusion operation specs (pure Python).

>>> export = engine.cam_export(plan)  # doctest: +SKIP
>>> for setup in translate_setups(export):  # doctest: +SKIP
...     for t in setup.passes:
...         print(t.pass_.name, t.unmapped or [op.strategy for op in t.operations])

``translate_pass(spec, wcs)`` is the per-pass function; ``join_plan`` ties
export actions (which carry no id) to the public plan's actions by setup and
order; ``tools.tool_origins`` ties export tools to the plan's library entries.
``quirks`` lists the Fusion rules a host must follow to apply a spec.

Ported from toolpath/f360-experiments.
"""

from __future__ import annotations

from dataclasses import dataclass

from camkit.cam_export.reader import CamExport
from camkit.cam_export.records import MillingAction
from camkit.engine.records import Plan, Setup
from camkit.geometry import Vec3
from camkit.ids import ActionId

from .operations import (
    STRATEGIES,
    CurveSelection,
    CylinderSelection,
    OperationSpec,
    ParameterWrite,
    ParamValue,
    PointSelection,
    SelectedChain,
    Selection,
    SheetSelection,
    Unmapped,
    translate_pass,
)
from .passes import (
    Chain,
    Pass,
    PassKind,
    PassSpec,
    SetupPasses,
    failure_note,
    read_setups,
    reframe,
    tool_numbers,
)


@dataclass(frozen=True, slots=True)
class PassTranslation:
    """One pass's outcome: its operations, or why it has none, and any note
    (a failed tp-rs action translated anyway, or an uncalculated job)."""

    pass_: Pass
    operations: tuple[OperationSpec, ...]
    unmapped: str | None
    note: str | None


@dataclass(frozen=True, slots=True)
class SetupTranslation:
    setup: SetupPasses
    passes: tuple[PassTranslation, ...]


def translate_setups(export: CamExport) -> tuple[SetupTranslation, ...]:
    """Every milling setup's passes, each translated or marked unmapped."""
    out = []
    for setup in read_setups(export):
        results = []
        for p in setup.passes:
            note = failure_note(p) if p.failed is not None else None
            if p.spec is None:
                results.append(
                    PassTranslation(p, (), "refused before it was planned", note)
                )
                continue
            try:
                ops = translate_pass(p.spec, setup.wcs)
            except Unmapped as e:
                results.append(PassTranslation(p, (), e.reason, note))
                continue
            results.append(PassTranslation(p, ops, None, note))
        out.append(SetupTranslation(setup, tuple(results)))
    return tuple(out)


@dataclass(frozen=True, slots=True)
class ActionJoin:
    """An export action and the plan action at the same setup and order.

    ``problem`` says why the join is doubtful: a different tool key or feature
    tags, or no plan action there. The export has no action ids. Where the
    export and the plan disagree on how many setups, or on how many actions a
    setup has, or on a setup's direction, order says nothing: every action of
    that setup has a ``problem`` and no ``action_id``."""

    export_index: int
    setup: int
    order: int
    action_id: ActionId | None
    problem: str | None


def join_plan(export: CamExport, plan: Plan) -> tuple[ActionJoin, ...]:
    """Join export milling actions to ``plan``'s actions by setup and order,
    checking tool key and feature tags agree."""
    setups = export.milling_setups()
    milling = [s.index for s in setups]
    by_setup: dict[int, list[MillingAction]] = {i: [] for i in milling}
    for a in export.milling_actions():
        by_setup.setdefault(a.setup, []).append(a)
    plan_setups = list(plan.setups)
    joins = []
    for n, export_setup in enumerate(milling):
        plan_actions = list(plan_setups[n].actions) if n < len(plan_setups) else []
        exported = by_setup[export_setup]
        refused = _misaligned(
            n, setups[n].direction, len(exported), plan_setups, len(milling)
        )
        for order, a in enumerate(exported):
            pa = plan_actions[order] if order < len(plan_actions) else None
            problem = None
            if refused is not None:
                problem, pa = refused, None
            elif pa is None:
                problem = "no plan action at this setup and order"
            elif pa.tool_key != a.tool:
                problem = f"tool {a.tool} != plan's {pa.tool_key}"
            elif set(pa.feature_tags) != set(a.features):
                problem = "feature tags differ from the plan action's"
            joins.append(
                ActionJoin(
                    export_index=a.index,
                    setup=n,
                    order=order,
                    action_id=None if pa is None else pa.action_id,
                    problem=problem,
                )
            )
    return tuple(joins)


SAME_DIRECTION_COS = 1 - 1e-6
"""Setup directions this close (float noise) are one direction."""


def _misaligned(
    n: int,
    direction: Vec3,
    count: int,
    plan_setups: list[Setup],
    setup_count: int,
) -> str | None:
    """Why the export's setup ``n`` (``direction``, ``count`` actions) cannot be
    joined by order to the plan's, or None. Actions sharing a tool and features
    (plate A's rough, floor and wall) would otherwise join to their neighbours
    without a problem once one is missing."""
    if setup_count != len(plan_setups):
        return (
            f"the export has {setup_count} milling setups, the plan "
            f"{len(plan_setups)}: order does not join them"
        )
    plan_setup = plan_setups[n]
    if (
        plan_setup.direction is not None
        and plan_setup.direction.normalized().dot(direction.normalized())
        < SAME_DIRECTION_COS
    ):
        return (
            f"setup {n} runs along {direction} in the export, "
            f"{plan_setup.direction} in the plan"
        )
    if count != len(plan_setup.actions):
        return (
            f"setup {n} has {count} actions in the export, "
            f"{len(plan_setup.actions)} in the plan: order does not join them"
        )
    return None


__all__ = [
    "STRATEGIES",
    "ActionJoin",
    "Chain",
    "CurveSelection",
    "CylinderSelection",
    "OperationSpec",
    "ParamValue",
    "ParameterWrite",
    "Pass",
    "PassKind",
    "PassSpec",
    "PassTranslation",
    "PointSelection",
    "SelectedChain",
    "Selection",
    "SetupPasses",
    "SetupTranslation",
    "SheetSelection",
    "Unmapped",
    "Vec3",
    "join_plan",
    "read_setups",
    "reframe",
    "tool_numbers",
    "translate_pass",
    "translate_setups",
]
