"""A plan's CAM-export passes, joined to its actions and keyed for apply.

The CAM export (``Engine.cam_export``) is the source of what to build: every
milling pass with its tactic, curves, heights, stocks and feeds. Each pass is
translated (``camkit.cam_export.translate.translate_pass``) into one or more
Fusion operation specs and joined to the public plan's action at the same
setup and order (tool key and feature tags checked, ``join_plan``).

A pass's logical identity is its **signature**: kind, ordinal among the
setup's passes of that kind, tool key and sorted feature tags. Each operation
it makes is ``<signature>#<n>``. The plan's action id is not part of it: the
Engine re-mints action ids when a plan's toolpaths are calculated (Engine
request 11), so an id-keyed operation would lose its action. The current
action id is kept beside the identity and updated when it changes.

Pure: no Fusion and no Engine calls here.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Final

from camkit.cam_export import CamExport
from camkit.cam_export.records import MillingAction, MillingSetup
from camkit.cam_export.translate import (
    ActionJoin,
    CurveSelection,
    OperationSpec,
    PassKind,
    Selection,
    Unmapped,
    join_plan,
    read_setups,
    reframe,
    translate_pass,
)
from camkit.cam_export.translate.holds import FusionSetupGroup
from camkit.cam_export.translate.passes import PassFeeds, same_axis
from camkit.engine import Action, Plan
from camkit.errors import EngineError, InvalidInput
from camkit.geometry import Frame, Vec3
from camkit.ids import ActionId, FeatureTag, RegionIndex, ToolKey

MAPPING_VERSION: Final = 3
"""Bump when the same export could translate to a different native operation
(2: translated from the CAM export through the executor; 3: boundary curve
selections refitted to lines and arcs within a quarter of the pass's arc fit)."""
NOTE_SUFFIX: Final = "#note"
"""A kit note's pass key and logical id end so (``Workspace.apply`` notes)."""
REFIT_VERSION: Final = 3
"""The first mapping version whose boundary curve selections are refitted."""

TESTED_KINDS: Final[frozenset[PassKind]] = frozenset(
    {"facing", "adaptive", "floor", "wall", "drill"}
)
"""Pass kinds whose translation was built, generated valid and read back live
(plate A, Fusion 2706.1.17). Every other kind translates but is untested:
apply builds it only when the caller lists it in ``allow_untested``."""

KIND_PURPOSE: Final[Mapping[PassKind, str]] = {
    "facing": "face",
    "adaptive": "adaptiveRough",
    "pocket_clearing": "traditionalRough",
    "wall": "wallFinish",
    "corner_round": "wallFinish",
    "helix": "holeRough",
    "hole_wall": "holeFinish",
    "floor": "floorFinish",
    "annular_floor": "floorFinish",
    "surface": "surface",
    "spiral": "surface",
    "slot": "slot",
    "chamfer": "chamfer",
    "undercut": "keyseat",
    "drill": "drill",
    "tap": "tap",
    "thread_mill": "threadMill",
}
"""The shop's ``[library.presets]`` purpose (SDK ``PresetMap`` wire name) a
pass kind takes its tool preset from. A rough facing pass uses ``faceRough``."""


def purpose(kind: PassKind, intent: str) -> str:
    """The preset purpose of a pass."""
    if kind == "facing" and "Rough" in intent:
        return "faceRough"
    return KIND_PURPOSE[kind]


MAX_TAGS_TEXT: Final = 67
"""The longest tag list a signature spells out (four 16-digit tags). Longer
lists are named by count and digest, so the ``logical_id`` marker stays under
the add-in's 200 characters."""


def signature(
    kind: PassKind | None, ordinal: int, tool: str, tags: tuple[str, ...]
) -> str:
    """``<kind>.<ordinal>.<tool key>.<tag+tag>``, or ``<n>tags-<sha256 prefix>``
    for a tag list longer than ``MAX_TAGS_TEXT``: no ``/`` (it sits in the
    ``logical_id`` marker) and no action id."""
    return f"{kind or 'unmapped'}.{ordinal}.{tool}.{_tags_text(sorted(tags))}"


def _tags_text(tags: Sequence[str]) -> str:
    text = "+".join(tags) or "none"
    if len(text) > MAX_TAGS_TEXT:
        text = f"{len(tags)}tags-{hashlib.sha256(text.encode()).hexdigest()[:16]}"
    return text


def current_pass_key(pass_key: str) -> str:
    """``pass_key`` with its tag list named as :func:`signature` names it now.
    A record made before long lists were named by digest spells every tag out;
    under either key it is the same pass."""
    sig, mark, number = pass_key.partition("#")
    head, dot, text = sig.rpartition(".")
    if not dot or len(text) <= MAX_TAGS_TEXT:
        return pass_key
    return f"{head}.{_tags_text(text.split('+'))}{mark}{number}"


@dataclass(frozen=True, slots=True)
class ExportPass:
    """One export pass of a plan setup, translated and joined.

    ``specs`` is empty when ``unmapped`` says why (no translation, or refused
    before it was planned). ``note`` carries the export's own caveat (a failed
    action translated anyway, or an uncalculated job)."""

    setup_idx: int
    position: int
    export_index: int
    name: str
    intent: str
    kind: PassKind | None
    tool_key: ToolKey
    tags: tuple[FeatureTag, ...]
    signature: str
    action: Action | None
    join_problem: str | None
    specs: tuple[OperationSpec, ...]
    feeds: PassFeeds | None
    ramp_deg: float
    unmapped: str | None
    note: str | None
    unfitted: tuple[Selection | None, ...] = ()
    """Each spec's selection as mapping 2 drew it (before the refit); empty
    where the refit changes none."""
    failed: bool = False
    """tp-rs reported the action failed."""

    @property
    def action_id(self) -> ActionId | None:
        return None if self.action is None else self.action.action_id

    def op_key(self, n: int) -> str:
        """The logical key of this pass's ``n``-th operation (1-based)."""
        return f"{self.signature}#{n}"


@dataclass(frozen=True, slots=True)
class ExportSetup:
    """A plan setup as the export states it: WCS (part mm) and its passes."""

    setup_idx: int
    name: str
    direction: Vec3
    wcs: Frame
    reframed: bool
    passes: tuple[ExportPass, ...]


def tag_regions(
    plan: Plan, tags: tuple[FeatureTag, ...]
) -> frozenset[RegionIndex] | None:
    """Regions the features of ``tags`` hold; None when a tag is unknown, there
    is none, or the plan's region numbering is not proven to be the report's
    (``plan.region_space_verified``): independence then cannot be proven."""
    if not tags or not plan.region_space_verified:
        return None
    out: set[RegionIndex] = set()
    for tag in tags:
        try:
            out.update(plan.feature(tag).region_idxs)
        except (KeyError, EngineError):
            return None
    return frozenset(out)


def export_setups(
    export: CamExport, plan: Plan, *, frame: Frame | None = None
) -> tuple[ExportSetup, ...]:
    """Every milling setup of ``export`` as the plan's setup at the same
    position, passes translated and joined to the plan's actions.

    ``frame`` (part mm) replaces a setup's WCS where it lies along the same
    tool axis (heights restated from its origin); other setups keep the
    export's WCS. Lathe setups and turning actions are left out (turning is
    not supported)."""
    joins: dict[int, ActionJoin] = {j.export_index: j for j in join_plan(export, plan)}
    actions = {a.action_id: a for a in plan.actions}
    out: list[ExportSetup] = []
    for n, setup in enumerate(read_setups(export)):
        reframed = frame is not None and same_axis(setup.wcs.z_axis, frame.z_axis)
        if frame is not None and reframed:
            setup = reframe(setup, frame)
        ordinals: dict[str, int] = {}
        passes: list[ExportPass] = []
        for position, p in enumerate(setup.passes):
            exported = export.actions[p.index]
            tags = tuple(
                sorted(exported.features if isinstance(exported, MillingAction) else ())
            )
            kind = None if p.spec is None else p.spec.kind
            label = kind or "unmapped"
            ordinals[label] = ordinals.get(label, 0) + 1
            join = joins.get(p.index)
            aid = None if join is None else join.action_id
            specs: tuple[OperationSpec, ...] = ()
            unfitted: tuple[Selection | None, ...] = ()
            unmapped: str | None = None
            if p.spec is None:
                unmapped = "refused before it was planned"
            else:
                try:
                    specs = translate_pass(p.spec, setup.wcs)
                except Unmapped as e:
                    unmapped = e.reason
                if specs and any(
                    isinstance(s.selection, CurveSelection) for s in specs
                ):
                    old = translate_pass(p.spec, setup.wcs, refit_curves=False)
                    if [o.selection for o in old] != [s.selection for s in specs]:
                        unfitted = tuple(o.selection for o in old)
            note = None
            if p.failed is not None:
                note = f"tp-rs reported this action failed: {p.failed}"
            elif not export.is_calculated:
                note = "the export was planned, not calculated"
            passes.append(
                ExportPass(
                    setup_idx=n,
                    position=position,
                    export_index=p.index,
                    name=p.name,
                    intent=p.intent,
                    kind=kind,
                    tool_key=p.tool,
                    tags=tags,
                    signature=signature(kind, ordinals[label], p.tool, tags),
                    action=None if aid is None else actions.get(aid),
                    join_problem="no join" if join is None else join.problem,
                    specs=specs,
                    feeds=None if p.spec is None else p.spec.feeds,
                    ramp_deg=2.0 if p.spec is None else p.spec.ramp_deg,
                    unmapped=unmapped,
                    note=note,
                    unfitted=unfitted,
                    failed=p.failed is not None,
                )
            )
        out.append(
            ExportSetup(
                setup_idx=n,
                name=setup.name,
                direction=setup.direction,
                wcs=setup.wcs,
                reframed=reframed,
                passes=tuple(passes),
            )
        )
    return tuple(out)


def held(setups: Sequence[ExportSetup], group: FusionSetupGroup) -> ExportSetup:
    """The passes of one Fusion setup: a lone plan setup's as they are; a 3+2
    hold's, member after member, each tilted member's operations in a tool
    orientation of its own WCS. A pass key repeated across members is refused
    (``hold_pass_clash``): one Fusion setup cannot tell them apart."""
    if group.wcs is None:
        return setups[group.members[0]]
    passes: list[ExportPass] = []
    seen: dict[str, int] = {}
    for m in group.members:
        member = setups[m]
        for q in member.passes:
            if q.signature in seen:
                raise InvalidInput(
                    "hold_pass_clash",
                    f"setups {seen[q.signature]} and {m} each have a pass "
                    f"{q.signature}; hold them in separate Fusion setups",
                )
            seen[q.signature] = m
            specs = q.specs
            if m in group.oriented:
                specs = tuple(replace(x, tool_orientation=member.wcs) for x in specs)
            passes.append(replace(q, position=len(passes), specs=specs))
    return ExportSetup(
        setup_idx=group.members[0],
        name=group.name or setups[group.members[0]].name,
        direction=group.wcs.z_axis,
        wcs=group.wcs,
        reframed=False,
        passes=tuple(passes),
    )


def turning_count(export: CamExport) -> int:
    """Turning setups and actions in the export (not supported)."""
    return sum(1 for s in export.setups if not isinstance(s, MillingSetup)) + sum(
        1 for a in export.actions if not isinstance(a, MillingAction)
    )


def renamed(spec: OperationSpec, name: str) -> OperationSpec:
    return replace(spec, name=name)


__all__ = [
    "KIND_PURPOSE",
    "MAPPING_VERSION",
    "NOTE_SUFFIX",
    "REFIT_VERSION",
    "TESTED_KINDS",
    "ExportPass",
    "ExportSetup",
    "current_pass_key",
    "export_setups",
    "held",
    "purpose",
    "renamed",
    "signature",
    "tag_regions",
    "turning_count",
]
