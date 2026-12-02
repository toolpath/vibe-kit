"""Preview: every CAM-export pass of one plan setup as proposed native
operations, without writing.

``Workspace.preview(source, setup)`` returns a :class:`Preview` with one
:class:`PassPreview` per export pass, in plan order:

- the maps evidence of its action (features, regions and faces with their
  confidence, from ``job.maps``);
- its Fusion operations (:class:`ProposedOperation`): strategy, every native
  parameter with its value, unit and origin (``export``, ``shop_policy`` or
  ``override``), the selection, and the tool bound through the verified path
  (library snapshot entry, GUID, drift-tolerant identity, document entry);
- its prerequisites (plan order: an earlier pass on the same features or
  regions), shop machine-limit findings (kept apart from DFM findings and
  kernel issues) and, when it cannot be applied, a reason code and the next
  query.

``preview.ready`` holds the operations of every pass whose whole dependency
chain passed. A pass whose kind was never verified live is ``untested``: it is
in ``ready`` (its chain passed) but apply builds it only when the caller lists
its kind in ``allow_untested``. A pass with no translation (or a turning
setup) is ``unsupported`` and stays listed.

``preview.edit(target, **overrides)`` returns a new preview with native
parameter overrides marked ``override``; an override that changes an export
value is listed as a divergence from Engine intent.

Codes: ``source_changed``, ``unsupported_strategy``, ``missing_tool``,
``tool_changed``, ``library_changed``, ``machine_limit``,
``missing_spindle_speed``, ``dependency_blocked``, ``independence_unproven``
and ``untested_strategy``.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Literal, Protocol

from camkit._json import JSONValue, fingerprint, sha256_hex
from camkit.cam_export import CamExport
from camkit.cam_export.records import MillingAction
from camkit.cam_export.translate import (
    CurveSelection,
    CylinderSelection,
    OperationSpec,
    ParameterWrite,
    PassKind,
    PointSelection,
    Selection,
    SheetSelection,
)
from camkit.cam_export.translate.holds import Hold, fusion_setups, group_of
from camkit.engine import Action, FusionToolSource, Plan, Records, Setup
from camkit.errors import InvalidInput
from camkit.fusion.exec import StockMode, encode_frame, encode_selection, feed_writes
from camkit.fusion.records import (
    DocumentContext,
    OperationList,
    OperationRecord,
    OwnedList,
    ToolLibrary,
)
from camkit.geometry import Frame, RigidTransform, Vec3
from camkit.ids import (
    ActionId,
    DataFileId,
    DocumentHandle,
    FeatureTag,
    PlanId,
    RegionIndex,
    ReportId,
    ToolKey,
    ToolLibraryId,
    WorkspaceId,
)
from camkit.maps import PartMaps
from camkit.maps.build import View
from camkit.verify.motion import toolpath_motion

from ._readback import edit_delta, observed_operation, stored_operation
from .checks import Finding, Findings, MachineLimitFinding, check_action
from .passes import (
    MAPPING_VERSION,
    TESTED_KINDS,
    ExportPass,
    ExportSetup,
    export_setups,
    held,
    purpose,
    tag_regions,
    turning_count,
)
from .reconcile import ForeignOperation, foreign_operations, foreign_warning
from .state import BindingRow, MutationKey, MutationRow, WorkspaceState, file_sha256
from .tools import (
    LibrarySnapshot,
    ToolBinding,
    ToolProblem,
    bind_tool,
    to_add,
    with_entries,
)

type ParamValue = bool | int | str
"""A native parameter value as written: a bool or int as is, or an expression."""
type Override = bool | int | float | str
"""An override value: a float takes the unit of the value it replaces."""
type Origin = Literal["export", "shop_policy", "override"]
type PassStatus = Literal["ready", "untested", "blocked", "unsupported"]
type Overrides = Mapping[str, Mapping[str, Override]]


def _vec(v: Vec3) -> list[JSONValue]:
    return [v.x, v.y, v.z]


def _fmt(v: Vec3) -> str:
    return "(" + ", ".join(f"{c:.4g}" for c in v) + ")"


def describe_selection(selection: Selection | None) -> str:
    """One line for what an operation selects."""
    match selection:
        case None:
            return "no selection"
        case CurveSelection():
            closed = sum(1 for c in selection.chains if c.chain.closed)
            pieces = sum(len(c.chain.pieces) for c in selection.chains)
            return (
                f"{selection.param}: {len(selection.chains)} chain(s) "
                f"({closed} closed, {pieces} pieces), drawn in helper geometry"
            )
        case PointSelection():
            return f"{selection.param}: {len(selection.points)} point(s)"
        case SheetSelection():
            what = "faces" if selection.as_faces else "face contours"
            return f"{selection.param}: {what} of export sheet {selection.step}"
        case CylinderSelection():
            return f"{selection.param}: {len(selection.points)} part cylinder(s)"


# --------------------------------------------------------------------------
# Records


@dataclass(frozen=True, slots=True)
class ProposedParameter:
    """One native parameter write: value, unit, stage and origin."""

    name: str
    value: ParamValue
    unit: str | None
    stage: Literal["input", "optional", "after_selection"]
    origin: Origin
    note: str = ""

    def line(self) -> str:
        note = f" ({self.note})" if self.note else ""
        return f"{self.name} = {self.value!r} [{self.origin}]{note}"

    def write(self) -> ParameterWrite:
        return ParameterWrite(self.name, self.value, self.unit, self.stage)


@dataclass(frozen=True, slots=True)
class SetupProposal:
    """The native setup to create: the export setup's WCS (or a 3+2 hold's
    frame) and the export's initial stock, both in part mm (the host places
    them through the target's transform).

    ``setup_idx`` is the plan setup the native setup is keyed by: its first
    member. ``members`` lists every plan setup it holds (a 3+2 hold; empty for
    one setup). ``stock`` is ``box`` for the first Fusion setup, ``continue``
    (what the setup before it left, ``previous_setup_idx``) for each later one,
    as tp-rs's in-process stock continues."""

    setup_idx: int
    name: str
    direction: Vec3
    wcs: Frame
    stock_lower: Vec3
    stock_upper: Vec3
    occurrence_path: str
    body_name: str
    body_revision: str
    reframed: bool = False
    """The shop frame replaced the export's WCS (same tool axis)."""
    members: tuple[int, ...] = ()
    hold: int | None = None
    stock: StockMode = "box"
    previous_setup_idx: int | None = None

    @property
    def member_idxs(self) -> tuple[int, ...]:
        """The plan setups this native setup holds."""
        return self.members or (self.setup_idx,)

    def line(self) -> str:
        w = self.wcs
        how = " (shop frame)" if self.reframed else " (export WCS)"
        if self.hold is not None:
            how = f" (hold {self.hold} of setups {list(self.member_idxs)})"
        stock = (
            f"stock {_fmt(self.stock_lower)}...{_fmt(self.stock_upper)} mm (part)"
            if self.stock == "box"
            else f"stock continued from setup {self.previous_setup_idx}"
        )
        return (
            f"{self.name!r}: WCS origin {_fmt(w.origin)} X {_fmt(w.x_axis)} "
            f"Z {_fmt(w.z_axis)}{how}; {stock}"
        )

    def to_json(self) -> dict[str, JSONValue]:
        out: dict[str, JSONValue] = {
            "setup_idx": self.setup_idx,
            "name": self.name,
            "wcs": {
                "origin_mm": _vec(self.wcs.origin),
                "x_axis": _vec(self.wcs.x_axis),
                "z_axis": _vec(self.wcs.z_axis),
            },
            "stock_part_lower_mm": _vec(self.stock_lower),
            "stock_part_upper_mm": _vec(self.stock_upper),
            "target": [self.occurrence_path, self.body_name, self.body_revision],
        }
        if self.hold is not None:
            out["members"] = list(self.member_idxs)
            out["hold"] = self.hold
        if self.stock != "box":
            out["stock"] = self.stock
            out["previous_setup_idx"] = self.previous_setup_idx
        return out

    def digest(self) -> str:
        return fingerprint(self.to_json())


@dataclass(frozen=True, slots=True)
class PassNote:
    """Why a pass has no operation in Fusion (unsupported, or tp-rs failed
    it): apply writes it as a kit note in the setup."""

    setup_idx: int
    signature: str
    name: str
    text: str


@dataclass(frozen=True, slots=True)
class OperationSlot:
    """One operation a pass of the setup would make, by record key: apply
    notes the ones Fusion refused."""

    setup_idx: int
    pass_key: str
    name: str


@dataclass(frozen=True, slots=True)
class PreviewContext:
    """What a preview was made against; apply revalidates all of it."""

    workspace_id: WorkspaceId
    document: DocumentHandle
    document_name: str
    data_file_id: DataFileId
    document_version: str
    capture_id: int
    occurrence_path: str
    body_name: str
    body_revision: str
    placement: RigidTransform = field(repr=False)
    plan_id: PlanId
    report_id: ReportId
    setup: SetupProposal
    pass_notes: tuple[PassNote, ...] = ()
    slots: tuple[OperationSlot, ...] = ()
    kept_out: tuple[PassNote, ...] = ()
    """Passes the preview blocked or left untested, their text ``code:
    message``: apply notes their operations Fusion does not have."""

    @property
    def capture_target(self) -> str:
        """The target part of a mutation's logical identity."""
        return f"{self.occurrence_path or '<root>'}/{self.body_name}"

    def key(self, pass_key: str = "", setup_idx: int | None = None) -> MutationKey:
        """The durable logical identity of one native edit (``""``: the setup);
        an operation of a held member is keyed by its own plan setup."""
        return MutationKey(
            self.workspace_id,
            self.capture_target,
            self.plan_id,
            self.setup.setup_idx if setup_idx is None else setup_idx,
            pass_key,
        )

    def logical_id(self, pass_key: str = "", setup_idx: int | None = None) -> str:
        """The ownership marker stamped on the native object."""
        idx = self.setup.setup_idx if setup_idx is None else setup_idx
        base = f"{self.plan_id}/setup/{idx}"
        return f"{base}/{pass_key}" if pass_key else base


@dataclass(frozen=True, slots=True)
class ProposedOperation:
    """One native operation a pass would create (a pass may make several)."""

    context: PreviewContext = field(repr=False)
    pass_key: str
    signature: str
    number: int
    action_id: ActionId | None
    position: int
    setup_idx: int
    """The plan setup the pass belongs to (a held member's own)."""
    pass_name: str
    kind: PassKind
    intent: str
    strategy: str
    name: str
    spec: OperationSpec = field(repr=False)
    tool: ToolBinding
    parameters: tuple[ProposedParameter, ...] = field(repr=False)
    selection: str
    dependencies: tuple[str, ...] = ()
    """Signatures of the earlier passes this one needs."""
    divergence: tuple[str, ...] = ()
    untested: bool = False
    owned_native_id: int | None = None
    """The kit-owned operation this pass operation already has, if any."""
    observed_delta: Mapping[str, JSONValue] = field(
        default_factory=lambda: MappingProxyType({}), repr=False
    )
    """Edits made in Fusion since the last verified apply (``{field: [stored,
    observed]}``). Apply preserves them."""
    authorized: tuple[str, ...] = ()
    """Parameters this preview explicitly overrides: on an owned operation
    edited in Fusion, apply writes only these and keeps the manual edits."""
    sheet: bytes | None = field(default=None, repr=False, compare=False)
    """The export sheet STEP a sheet selection imports (with the setup)."""
    unfitted_selection_sha256: str | None = field(default=None, compare=False)
    """The selection digest as mapping 2 drew it, before the polyline refit:
    an operation applied then keeps its drawing (``apply._structural``)."""
    toolpath_cut_mm: float | None = field(default=None, compare=False)
    """How far Toolpath's own path for this pass cuts (fed, plunge and lead
    moves, mm), for a stock-aware rough on continued stock: an empty Fusion
    path beside a long Toolpath cut means their stock disagrees."""

    @property
    def key(self) -> MutationKey:
        """The durable logical identity of this operation."""
        return self.context.key(self.pass_key, self.setup_idx)

    @property
    def logical_id(self) -> str:
        return self.context.logical_id(self.pass_key, self.setup_idx)

    @property
    def address(self) -> str:
        """How upstream CAM tools address this operation (setup path)."""
        return f"{self.context.setup.name} / {self.name}"

    @property
    def overridden(self) -> bool:
        return any(p.origin == "override" for p in self.parameters)

    def parameter(self, name: str) -> ProposedParameter:
        for p in self.parameters:
            if p.name == name:
                return p
        raise KeyError(name)

    def host_spec(self) -> OperationSpec:
        """The spec the executor builds: native name, every write in order."""
        return OperationSpec(
            name=self.name,
            strategy=self.strategy,
            writes=tuple(p.write() for p in self.parameters),
            selection=self.spec.selection,
            shaft_and_holder_mode=self.spec.shaft_and_holder_mode,
            tool_orientation=self.spec.tool_orientation,
        )

    def to_json(self) -> dict[str, JSONValue]:
        """What the proposal is (no action id: that may be re-minted)."""
        selection = self.spec.selection
        orientation = self.spec.tool_orientation
        extra: dict[str, JSONValue] = {}
        if orientation is not None:
            extra["tool_orientation"] = encode_frame(orientation)
        return {
            **extra,
            "mapping_version": MAPPING_VERSION,
            "pass_key": self.pass_key,
            "kind": self.kind,
            "strategy": self.strategy,
            "name": self.name,
            # Drift-tolerant: the snapshot entry's identity, not the live
            # document entry digest Fusion rewrites on save and reopen.
            "tool": {
                "tool_key": self.tool.tool_key,
                "snapshot_entry": self.tool.snapshot_entry,
                "guid": self.tool.guid,
                "identity_sha256": self.tool.identity_sha256,
                "preset": self.tool.preset,
            },
            "selection": self.selection,
            "selection_sha256": None
            if selection is None
            else fingerprint(encode_selection(selection)),
            "shaft_and_holder_mode": self.spec.shaft_and_holder_mode,
            "parameters": {p.name: p.value for p in self.parameters},
            "origins": {p.name: p.origin for p in self.parameters},
            "dependencies": list(self.dependencies),
        }

    def digest(self) -> str:
        """The approved-proposal digest a mutation record stores."""
        return fingerprint(
            {"operation": self.to_json(), "setup": self.context.setup.digest()}
        )

    def line(self) -> str:
        deps = f" after {','.join(self.dependencies)}" if self.dependencies else ""
        edited = " (edited)" if self.overridden else ""
        untested = " UNTESTED" if self.untested else ""
        return (
            f"{self.pass_name} -> {self.strategy} {self.name!r} tool "
            f"[{self.tool.document_index}] {self.tool.description!r}; "
            f"{self.selection}{deps}{edited}{untested}"
        )


@dataclass(frozen=True, slots=True)
class PassPreview:
    """One export pass: what it would build, its evidence and its status."""

    setup_idx: int
    position: int
    name: str
    intent: str
    kind: PassKind | None
    signature: str
    action_id: ActionId | None
    tags: tuple[FeatureTag, ...]
    tool_key: ToolKey
    status: PassStatus
    code: str
    message: str
    operations: tuple[ProposedOperation, ...] = field(repr=False, default=())
    """The would-be operations; also kept for a blocked pass when complete."""
    tool: ToolBinding | None = field(repr=False, default=None)
    next_query: str = ""
    dependencies: tuple[str, ...] = ()
    findings: tuple[Finding, ...] = field(repr=False, default=())
    evidence: View | None = field(repr=False, default=None)
    """``job.maps`` for the action: features, regions, faces, tool, operations."""
    join_problem: str | None = None
    note: str | None = None
    regions: frozenset[RegionIndex] | None = field(repr=False, default=None)

    @property
    def ready(self) -> bool:
        return self.status in ("ready", "untested")

    def line(self) -> str:
        aid = "" if self.action_id is None else f" action {self.action_id[:8]}"
        strategies = ",".join(o.strategy for o in self.operations) or "-"
        nxt = f" -> {self.next_query}" if self.next_query else ""
        msg = f": {self.message}" if self.message else ""
        return (
            f"{self.name} [{self.kind or 'unmapped'}] {self.status} ({self.code}) "
            f"{strategies}{aid}{msg}{nxt}"
        )

    def summary(self, limit: int = 10) -> str:
        lines = [self.line()]
        lines += ["  " + o.line() for o in self.operations]
        lines += ["  finding " + f.line() for f in self.findings]
        if self.join_problem:
            lines.append(f"  join: {self.join_problem}")
        if self.note:
            lines.append(f"  note: {self.note}")
        if self.evidence is not None:
            lines += ["  " + x for x in self.evidence.summary(limit).splitlines()]
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class OwnedObservation:
    """An owned operation of a pass as read now, against its last verified
    values."""

    native_id: int
    present: bool
    delta: Mapping[str, JSONValue]


@dataclass(frozen=True, slots=True)
class InvalidatedBinding:
    """An earlier binding of an action that no longer holds, and why."""

    action_id: ActionId
    binding_id: int
    reasons: tuple[str, ...]

    def line(self) -> str:
        return f"{self.action_id} binding {self.binding_id}: {'; '.join(self.reasons)}"


@dataclass(frozen=True, slots=True)
class PriorPass:
    """A pass of an earlier setup of the same plan."""

    signature: str
    setup_idx: int
    regions: frozenset[RegionIndex] | None
    tags: tuple[FeatureTag, ...]
    applied: bool


type SetupProblem = tuple[str, str, Mapping[str, JSONValue], str]


@dataclass(frozen=True, slots=True)
class _Inputs:
    """What :meth:`Preview.edit` re-assembles from."""

    setup: ExportSetup
    tools: Mapping[tuple[ToolKey, str], ToolBinding | ToolProblem]
    max_rpm: int | None
    overrides: Mapping[str, Mapping[str, Override]]
    assume_independent: frozenset[str]
    prior: tuple[PriorPass, ...]
    setup_problem: SetupProblem | None
    evidence: Mapping[str, View]
    owned: Mapping[str, OwnedObservation]
    shop: Mapping[str, str]
    notes: tuple[str, ...] = ()
    invalidated: tuple[InvalidatedBinding, ...] = ()
    foreign: tuple[ForeignOperation, ...] = ()
    legacy: tuple[str, ...] = ()
    regions: Mapping[str, frozenset[RegionIndex] | None] = field(
        default_factory=lambda: MappingProxyType({})
    )
    sheets: Mapping[str, bytes] = field(
        default_factory=lambda: MappingProxyType({}), repr=False
    )
    toolpath_cut_mm: Mapping[str, float] = field(
        default_factory=lambda: MappingProxyType({})
    )
    tools_to_add: tuple[Mapping[str, JSONValue], ...] = ()
    cam_product: bool = True


STOCK_AWARE: frozenset[PassKind] = frozenset({"adaptive", "pocket_clearing"})
"""Roughs whose path Fusion computes from the setup's stock: on continued
stock, one an earlier setup cleared comes back empty."""


class Preview:
    """Proposed native operations for one plan setup. Nothing was written.

    ``ready`` holds the operations of passes whose whole dependency chain
    passed; pass it (or the preview) to ``job.apply``. ``passes`` lists every
    export pass; ``summary(limit=10)`` prints the decision rows.
    """

    __slots__ = ("_inputs", "context", "findings", "passes")

    def __init__(
        self,
        context: PreviewContext,
        passes: Iterable[PassPreview],
        findings: Findings,
        inputs: _Inputs,
    ) -> None:
        self.context = context
        self.passes: Records[str, PassPreview] = Records(
            sorted(passes, key=lambda p: p.position),
            key=lambda p: p.signature,
            label="pass",
        )
        self.findings = findings
        self._inputs = inputs

    @property
    def ready(self) -> tuple[ProposedOperation, ...]:
        """Operations whose entire dependency chain passed, in plan order."""
        return tuple(o for p in self.passes if p.ready for o in p.operations)

    @property
    def untested(self) -> tuple[PassPreview, ...]:
        """Ready passes of kinds never verified live (``allow_untested``)."""
        return tuple(p for p in self.passes if p.status == "untested")

    @property
    def blocked(self) -> tuple[PassPreview, ...]:
        """Passes kept out of apply (blocked or unsupported), with why."""
        return tuple(p for p in self.passes if not p.ready)

    @property
    def setup(self) -> SetupProposal:
        return self.context.setup

    @property
    def shop(self) -> Mapping[str, str]:
        """Effective shop inputs and their sources."""
        return self._inputs.shop

    @property
    def notes(self) -> tuple[str, ...]:
        return self._inputs.notes

    @property
    def foreign(self) -> tuple[ForeignOperation, ...]:
        """Operations marked by another workspace (copied with the design):
        unowned here."""
        return self._inputs.foreign

    @property
    def invalidated(self) -> tuple[InvalidatedBinding, ...]:
        """Earlier bindings of these actions that changed capture, library
        snapshot or mapping rules."""
        return self._inputs.invalidated

    @property
    def tools_to_add(self) -> tuple[Mapping[str, JSONValue], ...]:
        """Tools of the plan's library this setup needs that the document does
        not hold yet (Fusion tool JSON): ``Workspace.apply`` adds them, by
        GUID, before it builds anything; it never edits or removes a tool."""
        return self._inputs.tools_to_add

    @property
    def cam_product(self) -> bool:
        """False when the design has no Manufacture data yet: apply creates it
        (Fusion opens the Manufacture workspace) before adding tools."""
        return self._inputs.cam_product

    @property
    def legacy(self) -> tuple[str, ...]:
        """Owned operations of this setup recorded under an action id (before
        schema 6, by the retired drill/pocket path): matched to no pass."""
        return self._inputs.legacy

    def pass_(self, target: str) -> PassPreview:
        """A pass by signature, action id (or its prefix) or name."""
        return self.passes[_resolve(self._inputs.setup, target)]

    def __len__(self) -> int:
        return len(self.passes)

    def __iter__(self) -> Iterator[PassPreview]:
        return iter(self.passes)

    def __repr__(self) -> str:
        return (
            f"Preview(plan={self.context.plan_id} setup={self.setup.setup_idx} "
            f"passes={len(self.passes)} ready={len(self.ready)} "
            f"blocked={len(self.blocked)})"
        )

    def summary(self, limit: int = 10) -> str:
        c = self.context
        where = f"{c.occurrence_path or '<root>'}/{c.body_name}"
        counts: dict[str, int] = {}
        for p in self.passes:
            counts[p.status] = counts.get(p.status, 0) + 1
        tally = ", ".join(f"{n} {s}" for s, n in counts.items())
        lines = [
            f"Preview of plan {c.plan_id} setup {c.setup.setup_idx} on "
            f"{c.document_name!r} ({where} rev {c.body_revision}): "
            f"{len(self.passes)} passes ({tally}), {len(self.ready)} operation(s) "
            "ready"
        ]
        lines.append("  setup " + c.setup.line())
        if not self.cam_product:
            lines.append(
                "  the design has no Manufacture data yet: apply creates it "
                "(Fusion opens the Manufacture workspace)"
            )
        if self.tools_to_add:
            names = ", ".join(
                f"{e.get('description')!r} ({e.get('type')})"
                for e in self.tools_to_add[:limit]
            )
            lines.append(
                f"  tools to add to the document library: {len(self.tools_to_add)} "
                f"from the plan's library ({names}); apply adds them first, by GUID, "
                "and changes no tool already there"
            )
        for p in list(self.passes)[: max(0, limit)]:
            lines.append("  " + p.line())
            lines += ["    " + o.line() for o in p.operations if p.ready]
            for o in p.operations:
                if o.observed_delta:
                    kept = ", ".join(sorted(o.observed_delta))
                    auth = ", ".join(o.authorized) or "nothing (apply: conflict)"
                    lines.append(
                        f"    edited in Fusion since apply: {kept}; this preview "
                        f"authorizes: {auth}"
                    )
        if len(self.passes) > limit:
            lines.append(f"  ... {len(self.passes) - limit} more passes")
        if self.untested:
            kinds = sorted({p.kind for p in self.untested if p.kind is not None})
            lines.append(
                f"  untested: {len(self.untested)} pass(es) of kinds {kinds}; "
                f"apply builds them only with allow_untested={kinds}"
            )
        lines.append("  " + self.findings.summary(limit).replace("\n", "\n  "))
        shop = ", ".join(f"{k}={v}" for k, v in self.shop.items())
        lines.append(f"  shop: {shop}")
        lines += ["  note: " + n for n in self.notes]
        lines += [f"  invalidated {b.line()}" for b in self.invalidated[:limit]]
        lines += ["  legacy " + x for x in self.legacy[:limit]]
        warning = foreign_warning(self.foreign)
        if warning is not None:
            lines.append("  warning: " + warning)
            lines += ["    " + f.line() for f in self.foreign[:limit]]
        if not self.ready:
            lines.append("  nothing is ready: apply would refuse")
        return "\n".join(lines)

    def edit(self, target: str, **overrides: Override) -> Preview:
        """A new preview with native parameter ``overrides`` on one pass's
        operations (``target``: its signature, action id or name).

        Values are native parameter ids: a bool, an int, an expression string
        (``"2.5 mm"``), or a float in the unit of the value it replaces. The
        new preview rechecks the machine limit and dependencies, marks them
        ``override`` and lists divergences from Engine intent."""
        sig = _resolve(self._inputs.setup, target)
        merged = {k: dict(v) for k, v in self._inputs.overrides.items()}
        merged.setdefault(sig, {}).update(overrides)
        inputs = replace(
            self._inputs,
            overrides=MappingProxyType(
                {k: MappingProxyType(v) for k, v in merged.items()}
            ),
        )
        return assemble(self.context, inputs)


def _resolve(setup: ExportSetup, target: str) -> str:
    """A pass signature from a signature, operation key, action id (or a
    prefix of 8+ characters) or pass name."""
    for p in setup.passes:
        aid = p.action_id or ""
        if (
            target in (p.signature, p.name)
            or target.split("#")[0] == p.signature
            or (
                aid and (target == aid or (len(target) >= 8 and aid.startswith(target)))
            )
        ):
            return p.signature
    raise InvalidInput("unknown_pass", f"{target!r} is no pass of this preview")


# --------------------------------------------------------------------------
# Assembly (pure)


def _coerce(raw: Override, before: ProposedParameter | None, where: str) -> ParamValue:
    if isinstance(raw, bool | str):
        return raw
    unit = None if before is None else before.unit
    if isinstance(raw, int) and unit is None:
        return raw
    if unit is None:
        raise InvalidInput(
            "invalid_override",
            f"{where}: a float needs a unit; pass an expression such as '2.5 mm'",
        )
    return f"{float(raw):.6f} {unit}"


def _rpm(params: Sequence[ProposedParameter]) -> float | None:
    p = next((x for x in params if x.name == "tool_spindleSpeed"), None)
    if p is None or not isinstance(p.value, str):
        return None
    try:
        return float(p.value.split()[0])
    except (ValueError, IndexError):
        return None


def _parameters(
    spec: OperationSpec,
    feeds: Sequence[ParameterWrite],
    overrides: Mapping[str, Override],
    where: str,
) -> tuple[list[ProposedParameter], list[str]]:
    """(parameters in write order, divergences) for one operation: the spec's
    writes, then the pass's feeds and speeds (after the preset), then
    overrides."""
    params: dict[str, ProposedParameter] = {}
    for w in spec.writes:
        params[w.name] = ProposedParameter(w.name, w.value, w.unit, w.stage, "export")
    for w in feeds:
        params[w.name] = ProposedParameter(
            w.name, w.value, w.unit, w.stage, "export", "feeds and speeds"
        )
    divergence: list[str] = []
    for name, raw in overrides.items():
        before = params.get(name)
        value = _coerce(raw, before, f"{where}.{name}")
        if before is not None and before.value != value:
            divergence.append(f"{name}: export {before.value!r} -> {value!r}")
        params[name] = ProposedParameter(
            name,
            value,
            None if before is None else before.unit,
            "optional" if before is None else before.stage,
            "override",
            "edited in the preview",
        )
    return list(params.values()), divergence


def _related(
    a_regions: frozenset[RegionIndex] | None,
    a_tags: Sequence[FeatureTag],
    b_regions: frozenset[RegionIndex] | None,
    b_tags: Sequence[FeatureTag],
) -> Literal["yes", "no", "unknown"]:
    if set(a_tags) & set(b_tags):
        return "yes"
    if a_regions is None or b_regions is None:
        return "unknown"
    return "yes" if a_regions & b_regions else "no"


def _digest(selection: Selection | None) -> str | None:
    return None if selection is None else fingerprint(encode_selection(selection))


def _assumed(p: ExportPass, assumed: frozenset[str]) -> bool:
    return p.signature in assumed or (p.action_id or "") in assumed or p.name in assumed


def _pass_row(
    context: PreviewContext, p: ExportPass, inputs: _Inputs
) -> tuple[PassPreview, list[Finding]]:
    """A pass's preview before dependencies are closed."""
    sig = p.signature
    base = PassPreview(
        setup_idx=p.setup_idx,
        position=p.position,
        name=p.name,
        intent=p.intent,
        kind=p.kind,
        signature=sig,
        action_id=p.action_id,
        tags=p.tags,
        tool_key=p.tool_key,
        status="ready",
        code="ready",
        message="",
        evidence=inputs.evidence.get(sig),
        join_problem=p.join_problem,
        note=p.note,
        regions=inputs.regions.get(sig),
    )
    if inputs.setup_problem is not None:
        code, message, _evidence, nxt = inputs.setup_problem
        return replace(
            base, status="blocked", code=code, message=message, next_query=nxt
        ), []
    if p.kind is None or not p.specs:
        return replace(
            base,
            status="unsupported",
            code="unsupported_strategy",
            message=p.unmapped or "no Fusion translation",
            next_query="Program this pass by hand in Fusion; the kit lists it only.",
        ), []
    bound = inputs.tools.get((p.tool_key, purpose(p.kind, p.intent)))
    if bound is None or isinstance(bound, ToolProblem):
        return replace(
            base,
            status="blocked",
            code="missing_tool" if bound is None else bound.code,
            message=f"tool {p.tool_key} is not in the plan"
            if bound is None
            else bound.message,
            next_query="" if bound is None else bound.next_query,
        ), []
    overrides = inputs.overrides.get(sig, {})
    ops: list[ProposedOperation] = []
    findings: list[Finding] = []
    for n, spec in enumerate(p.specs, start=1):
        feeds = (
            () if p.feeds is None else feed_writes(p.feeds, p.ramp_deg, spec.strategy)
        )
        params, divergence = _parameters(spec, feeds, overrides, f"overrides[{sig}]")
        key = p.op_key(n)
        native_name = f"{spec.name} [{context.plan_id[:8]} s{p.setup_idx}]"
        op = ProposedOperation(
            context=context,
            pass_key=key,
            signature=sig,
            number=n,
            action_id=p.action_id,
            position=p.position,
            setup_idx=p.setup_idx,
            pass_name=p.name,
            kind=p.kind,
            intent=p.intent,
            strategy=spec.strategy,
            name=native_name,
            spec=spec,
            tool=bound,
            parameters=tuple(params),
            selection=describe_selection(spec.selection),
            divergence=tuple(divergence),
            untested=p.kind not in TESTED_KINDS,
            sheet=inputs.sheets.get(spec.selection.step)
            if isinstance(spec.selection, SheetSelection)
            else None,
            toolpath_cut_mm=inputs.toolpath_cut_mm.get(sig),
            unfitted_selection_sha256=_digest(p.unfitted[n - 1])
            if len(p.unfitted) >= n
            else None,
        )
        owned = inputs.owned.get(key)
        if owned is not None and owned.present:
            op = replace(
                op,
                owned_native_id=owned.native_id,
                observed_delta=owned.delta,
                authorized=tuple(sorted(overrides)),
            )
        ops.append(op)
        if n == 1:
            # The cap holds for a pass the plan join missed too: its spindle is
            # the export's (or an override). The finding then names the pass.
            action = p.action or Action(
                action_id=ActionId(f"pass:{sig}"),
                idx=p.position,
                setup_idx=p.setup_idx,
                intent=p.intent,
                tool_name="",
                feature_tags=p.tags,
                tool_key=p.tool_key,
                spindle_speed_rpm=None,
                cutting_feed_rate_mm_per_min=None,
                stepdown_mm=None,
                stepover_mm=None,
            )
            checked = check_action(
                replace(action, spindle_speed_rpm=_rpm(params)),
                inputs.max_rpm,
                plan_id=context.plan_id,
                source="explicit_parameter",
            )
            findings += list(checked)
    row = replace(base, operations=tuple(ops), tool=bound, findings=tuple(findings))
    if findings:
        f0 = findings[0]
        code = (
            "machine_limit"
            if isinstance(f0, MachineLimitFinding)
            else "missing_spindle_speed"
        )
        return replace(
            row,
            status="blocked",
            code=code,
            message=f0.line(),
            next_query=f"preview.edit({sig!r}, tool_spindleSpeed='<rpm> rpm') "
            "(the export's feeds were planned for this spindle; check them too)",
        ), findings
    if p.kind not in TESTED_KINDS:
        return replace(
            row,
            status="untested",
            code="untested_strategy",
            message=f"{p.kind} -> {','.join(o.strategy for o in ops)} was never "
            "verified live",
            next_query=f"job.apply(preview, allow_untested=[{p.kind!r}]) after "
            "reviewing it",
        ), findings
    return row, findings


def assemble(context: PreviewContext, inputs: _Inputs) -> Preview:
    """Build a preview from the export passes, tool bindings and overrides."""
    known = {p.signature for p in inputs.setup.passes}
    for sig in inputs.overrides:
        if sig not in known:
            raise InvalidInput("unknown_pass", f"override for unknown pass {sig}")
    rows: dict[str, PassPreview] = {}
    finding_items: list[Finding] = []
    for p in inputs.setup.passes:
        row, found = _pass_row(context, p, inputs)
        rows[p.signature] = row
        finding_items += found
    ok: dict[str, bool] = {}
    ordered = sorted(inputs.setup.passes, key=lambda p: p.position)
    for i, p in enumerate(ordered):
        row = rows[p.signature]
        if not row.ready:
            ok[p.signature] = False
            continue
        regions = inputs.regions.get(p.signature)
        blocked: PassPreview | None = None
        deps: list[str] = []
        for prior in inputs.prior:
            rel = _related(regions, p.tags, prior.regions, prior.tags)
            if prior.applied or rel == "no":
                continue
            if rel == "unknown" and _assumed(p, inputs.assume_independent):
                continue
            blocked = replace(
                row,
                status="blocked",
                code="dependency_blocked" if rel == "yes" else "independence_unproven",
                message=f"earlier setup {prior.setup_idx} pass {prior.signature} "
                + ("works the same features" if rel == "yes" else "has unknown regions")
                + " and is not applied",
                next_query="Apply the earlier setup first, or preview with "
                "assume_independent=[...] for an independent pass.",
            )
            break
        for q in ordered[:i] if blocked is None else ():
            rel = _related(regions, p.tags, inputs.regions.get(q.signature), q.tags)
            if rel == "no":
                continue
            if rel == "unknown":
                if _assumed(p, inputs.assume_independent):
                    continue
                blocked = replace(
                    row,
                    status="blocked",
                    code="independence_unproven",
                    message=f"earlier pass {q.name} has unknown regions; "
                    "independence from it is not proven",
                    next_query=f"preview with assume_independent=[{p.signature!r}] if "
                    "the programmer confirms it",
                )
                break
            if not ok.get(q.signature, False):
                prior_row = rows[q.signature]
                blocked = replace(
                    row,
                    status="blocked",
                    code="dependency_blocked",
                    message=f"prerequisite {q.name} on the same features is "
                    f"{prior_row.status} ({prior_row.code})",
                    next_query=f"preview.pass_({q.signature!r})",
                )
                break
            deps.append(q.signature)
        if blocked is not None:
            rows[p.signature] = blocked
            ok[p.signature] = False
        else:
            rows[p.signature] = replace(
                row,
                dependencies=tuple(deps),
                operations=tuple(
                    replace(o, dependencies=tuple(deps)) for o in row.operations
                ),
            )
            ok[p.signature] = True
    # Known only now (dependency blocks included): carried to apply's notes.
    context = replace(
        context,
        kept_out=tuple(
            PassNote(r.setup_idx, r.signature, r.name, f"{r.code}: {r.message}")
            for r in rows.values()
            if r.status in ("blocked", "untested")
        ),
    )
    rows = {
        k: replace(
            r, operations=tuple(replace(o, context=context) for o in r.operations)
        )
        for k, r in rows.items()
    }
    return Preview(
        context,
        rows.values(),
        Findings(finding_items, allowed_rpm=inputs.max_rpm, plan_id=context.plan_id),
        inputs,
    )


# --------------------------------------------------------------------------
# Building a preview against the live host


class PreviewHost(Protocol):
    """The host reads a preview needs (``camkit.fusion.Fusion`` has them)."""

    def context(self, *, max_targets: int = 200) -> DocumentContext: ...

    def document_tools(self) -> ToolLibrary: ...

    def operations(
        self,
        operation_ids: Sequence[int],
        parameter_names: Sequence[str] = (),
        *,
        all_parameters: bool = False,
    ) -> OperationList: ...

    def find_owned(self) -> OwnedList: ...


class Source(Protocol):
    """A captured target (``Workspace.capture_selected_component()``)."""

    @property
    def capture_id(self) -> int: ...
    @property
    def document_id(self) -> DataFileId: ...
    @property
    def document_version(self) -> str: ...
    @property
    def occurrence_path(self) -> str: ...
    @property
    def body_name(self) -> str: ...
    @property
    def body_revision(self) -> str: ...
    @property
    def placement(self) -> RigidTransform: ...
    @property
    def digest(self) -> str: ...


@dataclass(frozen=True, slots=True)
class ShopView:
    """The shop inputs a preview uses, already resolved by the workspace:
    the machine's spindle cap, the preset names per purpose, and the source of
    every effective input."""

    max_rpm: int | None
    presets: Mapping[str, tuple[str, ...]]
    sources: Mapping[str, str]


def load_snapshot(
    state: WorkspaceState, tool_library_id: ToolLibraryId
) -> LibrarySnapshot | None:
    """The archived crib bytes recorded for an Engine tool library id."""
    row = state.library_snapshot(tool_library_id)
    if row is None or not Path(row.artifact).is_file():
        return None
    if file_sha256(row.artifact) != row.digest:
        return None
    return LibrarySnapshot.of(row.artifact.read_bytes(), tool_library_id)


def build(
    *,
    host: PreviewHost,
    state: WorkspaceState,
    workspace_id: WorkspaceId,
    live: DocumentContext,
    source: Source,
    plan: Plan,
    setup: Setup,
    export: CamExport,
    frame: Frame | None,
    shop: ShopView,
    maps: PartMaps | None = None,
    maps_problem: str | None = None,
    crib: ToolLibrary | bytes | None = None,
    overrides: Overrides | None = None,
    assume_independent: Collection[str] = (),
    holds: Sequence[Hold] = (),
) -> Preview:
    """Read the live host and build a preview of the Fusion setup holding
    ``setup`` (no Fusion writes; the bindings it made are recorded in the
    workspace). With ``holds`` (3+2), one Fusion setup holds several plan
    setups; without, each plan setup is its own."""
    problem: SetupProblem | None = None
    notes: list[str] = []

    def fail(code: str, message: str, next_query: str, **evidence: JSONValue) -> None:
        nonlocal problem
        if problem is None:
            problem = (code, message, MappingProxyType(evidence), next_query)

    target = next(
        (t for t in live.targets if t.occurrence_path == source.occurrence_path), None
    )
    if target is None:
        fail(
            "source_changed",
            f"capture target {source.occurrence_path or '<root>'!r} is gone",
            "job.capture_selected_component()",
        )
    else:
        rot, move = target.transform.max_difference(source.placement)
        if target.body_revision != source.body_revision or rot > 1e-6 or move > 1e-4:
            fail(
                "source_changed",
                "the body or its placement changed since capture",
                "job.capture_selected_component() and plan again",
                captured_revision=source.body_revision,
                observed_revision=target.body_revision,
            )
    if plan.report.source_digest != source.digest:
        fail(
            "source_changed",
            "the plan was made from another capture of this design",
            "job.engine.analyze(source.step) and plan again",
            plan_source=plan.report.source_digest,
            capture=source.digest,
        )
    frame_part = (
        None if frame is None else frame.transformed(source.placement.inverse())
    )
    setups = export_setups(export, plan, frame=frame_part)
    if not any(s.setup_idx == setup.idx for s in setups):
        raise InvalidInput(
            "unknown_setup",
            f"The CAM export has no milling setup at plan setup {setup.idx} "
            f"({len(setups)} milling setup(s))",
        )
    groups = fusion_setups([s.wcs for s in setups], holds)
    group = group_of(groups, setup.idx)
    order = groups.index(group)
    es = held(setups, group)
    members = group.members
    if frame is not None:
        # A hold's frame is its own (``held``); its members were reframed or not.
        kept = [
            s.setup_idx for s in setups if s.setup_idx in members and not s.reframed
        ]
        if group.wcs is None and kept:
            notes.append(
                "the shop frame is not along this setup's tool axis; the export's "
                "WCS is used"
            )
        elif kept:
            notes.append(
                f"the shop frame is not along the tool axis of setups {kept}; "
                "their export WCS is used for their tool orientations"
            )
    turning = turning_count(export)
    if turning:
        notes.append(
            f"{turning} turning setup(s)/action(s) in the export: turning is not "
            "supported (unsupported_strategy)"
        )
    if not export.is_calculated:
        notes.append("the export was planned, not calculated: generate and check")
    if maps_problem:
        notes.append(f"maps: {maps_problem}")
    if not plan.region_space_verified:
        notes.append(
            "regions unverified: the plan's kernel or preparation differs from "
            "the report's, so passes are not proven independent by region"
        )
    stock = export.initial_stock
    name = f"CAM Kit setup {es.setup_idx} {plan.plan_id[:8]}"
    if group.name is not None:
        name = f"CAM Kit {group.name} {plan.plan_id[:8]}"
        notes.append(
            f"3+2 hold {group.hold}: plan setups {list(members)} in one Fusion "
            f"setup; setups {list(group.oriented)} in a tool orientation of "
            "their own WCS"
        )
    if order > 0:
        notes.append(
            f"the stock continues from setup {groups[order - 1].members[0]} "
            "(Fusion's previous setup), as tp-rs's in-process stock does"
        )
    proposal = SetupProposal(
        setup_idx=es.setup_idx,
        name=name,
        direction=es.direction,
        wcs=es.wcs,
        stock_lower=stock.bounds_min,
        stock_upper=stock.bounds_max,
        occurrence_path=source.occurrence_path,
        body_name=source.body_name,
        body_revision=source.body_revision,
        reframed=es.reframed,
        members=members if group.hold is not None else (),
        hold=group.hold if group.name is not None else None,
        stock="continue" if order > 0 else "box",
        previous_setup_idx=groups[order - 1].members[0] if order > 0 else None,
    )
    pass_notes = tuple(
        PassNote(
            p.setup_idx,
            p.signature,
            p.name,
            f"{p.name} has no Fusion operation: {p.unmapped or 'no translation'}",
        )
        if not p.specs
        else PassNote(p.setup_idx, p.signature, p.name, f"{p.name}: {p.note}")
        for p in es.passes
        if not p.specs or (p.failed and p.note)
    )
    slots = tuple(
        OperationSlot(p.setup_idx, p.op_key(n), f"{spec.name}")
        for p in es.passes
        for n, spec in enumerate(p.specs, start=1)
    )
    context = PreviewContext(
        workspace_id=workspace_id,
        document=live.handle,
        document_name=live.document.name,
        data_file_id=source.document_id,
        document_version=source.document_version,
        capture_id=source.capture_id,
        occurrence_path=source.occurrence_path,
        body_name=source.body_name,
        body_revision=source.body_revision,
        placement=source.placement,
        plan_id=plan.plan_id,
        report_id=plan.report.report_id,
        setup=proposal,
        pass_notes=pass_notes,
        slots=slots,
    )
    snapshots: dict[ToolLibraryId, LibrarySnapshot] = {}
    for lib in plan.tool_library_ids:
        recorded = load_snapshot(state, lib)
        if crib is not None:
            data = crib if isinstance(crib, bytes) else crib.json_bytes
            if recorded is None or recorded.digest == sha256_hex(data):
                snapshots[lib] = LibrarySnapshot.of(data, lib)
        elif recorded is not None:
            snapshots[lib] = recorded
    # A part opened from STEP has no Manufacture data yet, so no document
    # library and no CAM tree: apply creates the first and adds the tools.
    document = host.document_tools() if live.has_cam else _EMPTY_LIBRARY
    needed = [
        t
        for p in es.passes
        if p.kind is not None and (t := plan.tools.get(p.tool_key)) is not None
    ]
    adding = to_add(needed, snapshots, document)
    simulated = with_entries(document, adding)
    tools: dict[tuple[ToolKey, str], ToolBinding | ToolProblem] = {}
    for p in es.passes:
        if p.kind is None:
            continue
        want = (p.tool_key, purpose(p.kind, p.intent))
        plan_tool = plan.tools.get(p.tool_key)
        if want in tools or plan_tool is None:
            continue
        src = plan_tool.source
        snap = (
            snapshots.get(src.tool_library_id)
            if isinstance(src, FusionToolSource)
            else None
        )
        got = bind_tool(
            plan_tool, snap, simulated, presets=shop.presets.get(want[1], ())
        )
        if isinstance(got, ToolBinding) and got.document_index >= len(document):
            added = adding[got.document_index - len(document)]
            got = replace(got, pending=True, entry=added)
        tools[want] = got
    regions = {p.signature: tag_regions(plan, p.tags) for p in es.passes}
    evidence: dict[str, View] = {}
    if maps is not None:
        for p in es.passes:
            if p.action_id is not None:
                evidence[p.signature] = maps.action(p.action_id)
    rows = [
        r
        for r in state.mutations(workspace_id=workspace_id, plan_id=plan.plan_id)
        if r.key.capture_target == context.capture_target
    ]
    applied = {(r.key.setup_idx, r.key.pass_key) for r in rows if r.state == "applied"}
    before = {m for g in groups[:order] for m in g.members}
    prior = tuple(
        PriorPass(
            q.signature,
            s.setup_idx,
            tag_regions(plan, q.tags),
            q.tags,
            bool(q.specs)
            and all(
                (s.setup_idx, q.op_key(n)) in applied
                for n in range(1, len(q.specs) + 1)
            ),
        )
        for s in setups
        if s.setup_idx in before
        for q in s.passes
    )
    legacy = tuple(
        f"operation {r.native_ids[0] if r.native_ids else '?'} "
        f"{_name_of(r.verified)!r} ({r.key.pass_key}): recorded by the retired "
        "drill/pocket path and matched to no export pass; review it in Fusion"
        for r in rows
        if r.key.setup_idx in members
        and r.key.pass_key.startswith("action:")
        and r.state == "applied"
    )
    owned = _observe_owned(host, rows, members) if live.has_cam else {}
    foreign = foreign_operations(host, workspace_id, []) if live.has_cam else ()
    invalidated = _record_bindings(state, context, plan, es, tools, snapshots)
    sheets = {
        spec.selection.step: export.entry(spec.selection.step)
        for p in es.passes
        for spec in p.specs
        if isinstance(spec.selection, SheetSelection)
    }
    inputs = _Inputs(
        setup=es,
        tools=MappingProxyType(tools),
        max_rpm=shop.max_rpm,
        overrides=MappingProxyType(
            {
                _resolve(es, k): MappingProxyType(dict(v))
                for k, v in (overrides or {}).items()
            }
        ),
        assume_independent=frozenset(assume_independent),
        prior=prior,
        setup_problem=problem,
        evidence=MappingProxyType(evidence),
        owned=MappingProxyType(owned),
        shop=MappingProxyType(dict(shop.sources)),
        notes=tuple(notes),
        invalidated=invalidated,
        foreign=foreign,
        legacy=legacy,
        regions=MappingProxyType(regions),
        sheets=MappingProxyType(sheets),
        toolpath_cut_mm=MappingProxyType(
            _toolpath_cuts(export, es) if proposal.stock == "continue" else {}
        ),
        tools_to_add=adding,
        cam_product=live.has_cam,
    )
    return assemble(context, inputs)


_EMPTY_LIBRARY = ToolLibrary.decode(
    {
        "source": "document",
        "url": None,
        "json": '{"data": []}',
        "sha256": sha256_hex(b'{"data": []}'),
    }
)


def _toolpath_cuts(export: CamExport, setup: ExportSetup) -> dict[str, float]:
    """Toolpath's cutting length (fed, plunge, lead; mm) per stock-aware pass."""
    out: dict[str, float] = {}
    for p in setup.passes:
        action = export.actions[p.export_index]
        if p.kind in STOCK_AWARE and isinstance(action, MillingAction):
            lengths = toolpath_motion(export, action).lengths()
            out[p.signature] = lengths["feed"] + lengths["plunge"] + lengths["lead"]
    return out


def _name_of(verified: JSONValue) -> str:
    name = verified.get("name") if isinstance(verified, dict) else None
    return name if isinstance(name, str) else ""


def _observe_owned(
    host: PreviewHost, rows: Sequence[MutationRow], members: Collection[int]
) -> dict[str, OwnedObservation]:
    """The applied, kit-owned operations of this setup against their last
    verified values (read only)."""
    mine = [
        r
        for r in rows
        if r.state == "applied"
        and r.key.pass_key
        and r.native_ids
        and r.key.setup_idx in members
    ]
    if not mine:
        return {}
    names: set[str] = set()
    for r in mine:
        stored = r.verified.get("parameters") if isinstance(r.verified, dict) else None
        if isinstance(stored, dict):
            names.update(stored)
    found: dict[int, OperationRecord] = {
        int(op.operation_id): op
        for op in host.operations([r.native_ids[0] for r in mine], sorted(names))
    }
    out: dict[str, OwnedObservation] = {}
    for r in mine:
        native = r.native_ids[0]
        stored = stored_operation(r.verified)
        rec = found.get(native)
        if rec is None:
            out[r.key.pass_key] = OwnedObservation(
                native, False, MappingProxyType({"native_id": [native, None]})
            )
            continue
        raw = stored.get("parameters")
        observed = observed_operation(rec, list(raw) if isinstance(raw, dict) else [])
        delta = edit_delta(r.verified, observed)
        out[r.key.pass_key] = OwnedObservation(native, True, MappingProxyType(delta))
    return out


def _record_bindings(
    state: WorkspaceState,
    context: PreviewContext,
    plan: Plan,
    setup: ExportSetup,
    tools: Mapping[tuple[ToolKey, str], ToolBinding | ToolProblem],
    snapshots: Mapping[ToolLibraryId, LibrarySnapshot],
) -> tuple[InvalidatedBinding, ...]:
    """Persist one binding per bound pass (by its current action id) and
    report earlier bindings of the same actions made against another capture,
    library snapshot or mapping."""
    earlier = state.bindings(plan_id=plan.plan_id)
    invalid: list[InvalidatedBinding] = []
    for p in setup.passes:
        if p.kind is None or p.action_id is None or not p.specs:
            continue
        bound = tools.get((p.tool_key, purpose(p.kind, p.intent)))
        if not isinstance(bound, ToolBinding):
            continue
        plan_tool = plan.tools.get(p.tool_key)
        src = None if plan_tool is None else plan_tool.source
        library = (
            snapshots.get(src.tool_library_id)
            if isinstance(src, FusionToolSource)
            else None
        )
        digest = "" if library is None else library.digest
        last = next((b for b in reversed(earlier) if b.action_id == p.action_id), None)
        if last is not None:
            reasons = binding_changes(last, context.capture_id, digest, MAPPING_VERSION)
            if reasons:
                invalid.append(
                    InvalidatedBinding(p.action_id, last.binding_id, reasons)
                )
        state.put_binding(
            workspace_id=context.workspace_id,
            capture_id=context.capture_id,
            report_id=plan.report.report_id,
            plan_id=plan.plan_id,
            action_id=p.action_id,
            document_id=context.data_file_id,
            occurrence_path=context.occurrence_path,
            library_sha256=digest,
            mapping_version=MAPPING_VERSION,
            evidence={
                "pass": p.signature,
                "strategies": [s.strategy for s in p.specs],
                "tool": bound.to_json(),
                "body_revision": context.body_revision,
            },
        )
    return tuple(invalid)


def binding_changes(
    binding: BindingRow, capture_id: int, library_sha256: str, mapping_version: int
) -> tuple[str, ...]:
    """Why ``binding`` does not hold for the given capture, library and rules."""
    reasons: list[str] = []
    if binding.capture_id != capture_id:
        reasons.append(f"capture {binding.capture_id} is now {capture_id}")
    if binding.library_sha256 != library_sha256:
        reasons.append(
            f"library snapshot {binding.library_sha256[:12] or '-'} is now "
            f"{library_sha256[:12] or '-'}"
        )
    if binding.mapping_version != mapping_version:
        reasons.append(
            f"mapping rules {binding.mapping_version} are now {mapping_version}"
        )
    return tuple(reasons)


__all__ = [
    "STOCK_AWARE",
    "InvalidatedBinding",
    "OperationSlot",
    "Origin",
    "Override",
    "Overrides",
    "ParamValue",
    "PassNote",
    "PassPreview",
    "PassStatus",
    "Preview",
    "PreviewContext",
    "PreviewHost",
    "PriorPass",
    "ProposedOperation",
    "ProposedParameter",
    "SetupProposal",
    "ShopView",
    "Source",
    "assemble",
    "build",
    "describe_selection",
    "load_snapshot",
]
