"""Apply previewed passes to the live Fusion document through the executor.

``Workspace.apply(preview)`` (or ``preview.ready``, or a subset) returns an
:class:`ApplyResult` with one typed outcome per native operation: ``applied``,
``blocked``, ``failed``, ``indeterminate``, ``already_applied`` or
``conflict``. Generation is deferred (see ``generate_and_verify``).

For every write:

1. The document, body revision and placement, the used document tools and
   the dependencies are revalidated immediately before writing; the host
   re-checks the target revision, setup ownership, tool entry and name on its
   main thread.
2. The mutation record is persisted ``pending`` BEFORE sending: a mutation
   UUID, the logical identity (workspace, capture target, plan, setup index,
   pass key; unique), the plan's current action id (a mutable attribute), the
   approved proposal digest and a pre-write snapshot.
3. The setup is made with ``Fusion.prepare_setup`` (owned setup, hidden
   helper geometry, every selection drawn and every sheet imported up front);
   each operation with ``Fusion.execute_operation``, which creates, selects,
   stamps the ownership markers and reads back in one host call. A refusal of
   one operation leaves nothing of it behind and the others go on.
4. A partial failure reports exactly which steps landed. Nothing is ever
   deleted to simulate a rollback.

A second run on identical inputs creates nothing and reports
``already_applied``, also after the Engine re-minted the plan's action ids
(the record's action id is updated). An owned operation edited by hand is
preserved and reported as ``conflict`` with the observed delta. A different
plan for the same setup is a ``conflict`` listing the owned operations unless
``on_existing="additional_setup"`` is chosen. A pass of a kind never verified
live is applied only when its kind is in ``allow_untested``.
"""

from __future__ import annotations

import contextlib
import itertools
import os
import uuid
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Literal, Protocol

from camkit._json import JSONValue
from camkit.cam_export.translate import OperationSpec, ParameterWrite, SheetSelection
from camkit.engine import Records
from camkit.errors import FusionError, InvalidInput, WorkspaceError
from camkit.fusion.exec import (
    ExecTool,
    Note,
    NoteRow,
    OperationOutcome,
    Ownership,
    PreparedSetup,
    StockMode,
    box_in_wcs,
)
from camkit.fusion.records import (
    CaptureTarget,
    DocumentContext,
    OperationList,
    OperationRecord,
    OwnedList,
    SetupRecord,
    ToolImport,
    ToolLibrary,
)
from camkit.geometry import Frame, Vec3
from camkit.ids import ActionId, DocumentHandle, InstanceId, NativeOperationId

from . import reconcile
from ._readback import (
    edit_delta,
    last_edit,
    observed_operation,
    operation_delta,
    same_value,
    stored_operation,
)
from .passes import NOTE_SUFFIX, REFIT_VERSION, current_pass_key
from .preview import Preview, PreviewContext, ProposedOperation, SetupProposal
from .reconcile import Candidate
from .state import MutationKey, MutationRow, WorkspaceState
from .tools import LibrarySnapshot, identity_delta, library_json

type Outcome = Literal[
    "applied", "blocked", "failed", "indeterminate", "already_applied", "conflict"
]
type OnExisting = Literal["refuse", "additional_setup"]

POSITION_TOLERANCE_MM = 0.01
CONTINUE_EXPRESSIONS = (
    ("job_stockMode", "'previoussetup'"),
    ("job_continueMachining", "true"),
)
"""How a setup continuing from the stock of the one before it reads back."""
AXIS_TOLERANCE_DEG = 0.1


class Host(Protocol):
    """The Fusion calls apply and verify make. ``camkit.fusion.Fusion``
    satisfies it; upstream CAM tools (``cam_edit_operation``, ``cam_generate``,
    ``cam_get_status``) and ``kit_exec_toolpath_stats`` go through ``call``."""

    @property
    def instance_id(self) -> InstanceId: ...

    def call(
        self,
        tool: str,
        arguments: Mapping[str, JSONValue] | None = None,
        *,
        document: DocumentHandle | str | None = None,
        timeout_s: float | None = None,
    ) -> JSONValue: ...

    def context(self, *, max_targets: int = 200) -> DocumentContext: ...

    def document_tools(self) -> ToolLibrary: ...

    def import_tools(
        self, library_json: bytes | str, *, document: DocumentHandle | str
    ) -> ToolImport: ...

    def operations(
        self,
        operation_ids: Sequence[int],
        parameter_names: Sequence[str] = (),
        *,
        all_parameters: bool = False,
    ) -> OperationList: ...

    def find_owned(self) -> OwnedList: ...

    def setup(self, setup: int | str) -> SetupRecord: ...

    def mark_owned(
        self,
        operation_id: int,
        *,
        kind: str = "operation",
        workspace_id: str,
        logical_id: str,
        mutation_id: str,
        document: DocumentHandle | str | None = None,
    ) -> Mapping[str, str]: ...

    def prepare_setup(
        self,
        name: str,
        target: CaptureTarget,
        *,
        wcs: Frame,
        stock_lower: Vec3,
        stock_upper: Vec3,
        owner: Ownership,
        specs: Sequence[OperationSpec] = (),
        sheets: Mapping[str, bytes] | None = None,
        document: DocumentHandle | str,
        setup_id: int | None = None,
        stock_mode: StockMode = "box",
        previous_setup_id: int | None = None,
    ) -> PreparedSetup: ...

    def replace_notes(
        self,
        setup_id: int,
        notes: Sequence[Note],
        *,
        workspace_id: str,
        mutation_id: str,
        document: DocumentHandle | str,
    ) -> tuple[NoteRow, ...]: ...

    def execute_operation(
        self,
        setup_id: int,
        target: CaptureTarget,
        spec: OperationSpec,
        *,
        tool: ExecTool,
        owner: Ownership,
        preset: str | None = None,
        feeds: Sequence[ParameterWrite] = (),
        document: DocumentHandle | str,
        before: int | None = None,
    ) -> OperationOutcome: ...


def machine_notes(
    host: Host, setup_ids: Iterable[int], *, generated: bool
) -> tuple[str, ...]:
    """One line per setup that is not ready to post because no machine is
    selected (or its machine could not be read). A valid path is generation
    only; posting needs a machine."""
    notes: list[str] = []
    for sid in sorted(set(setup_ids)):
        try:
            rec = host.setup(sid)
        except FusionError as e:
            notes.append(
                f"setup {sid} is not in the document"
                if e.code == "not_found"
                else f"setup {sid}: machine selection unreadable ({e.code}); "
                "readiness to post unknown"
            )
            continue
        lead = "generated paths exist; " if generated else ""
        if rec.has_machine is False:
            notes.append(
                f"setup {rec.name!r} (id {sid}): {lead}setup has no machine "
                "selected, not ready to post"
            )
        elif rec.has_machine is None:
            notes.append(
                f"setup {rec.name!r} (id {sid}): {lead}machine selection not "
                "read; readiness to post unknown"
            )
    return tuple(notes)


# --------------------------------------------------------------------------
# Outcomes


def _empty() -> Mapping[str, JSONValue]:
    return MappingProxyType({})


@dataclass(frozen=True, slots=True)
class ApplyOutcome:
    """What happened to one requested operation (or, with ``pass_key == ""``,
    the setup). ``landed`` lists the steps that reached Fusion, in order."""

    pass_key: str
    action_id: ActionId | None
    kind: Literal["setup", "operation"]
    status: Outcome
    code: str
    message: str
    name: str = ""
    native_id: NativeOperationId | None = None
    mutation_id: str | None = None
    landed: tuple[str, ...] = ()
    delta: Mapping[str, JSONValue] = field(default_factory=_empty, repr=False)
    candidates: tuple[Candidate, ...] = ()
    proposal: ProposedOperation | None = field(default=None, repr=False)
    elapsed_s: float | None = None
    notes: tuple[str, ...] = ()
    """Facts that do not fail the operation: parameters the strategy lacks,
    disabled parameters that kept their own value, a re-matched action id."""

    @property
    def position(self) -> tuple[int, int]:
        p = self.proposal
        return (-1, 0) if p is None else (p.position, p.number)

    def line(self) -> str:
        what = (
            "setup"
            if self.kind == "setup"
            else (self.proposal.pass_name if self.proposal else self.pass_key)
        )
        nid = "" if self.native_id is None else f" native={self.native_id}"
        landed = f" landed={','.join(self.landed)}" if self.landed else ""
        delta = f" delta={sorted(self.delta)}" if self.delta else ""
        cands = (
            " candidates=" + "; ".join(c.line() for c in self.candidates)
            if self.candidates
            else ""
        )
        took = "" if self.elapsed_s is None else f" {self.elapsed_s:.2f}s"
        return (
            f"{what} {self.status} ({self.code}){nid}{took}{landed}{delta}{cands}: "
            f"{self.message}"
        )


class ApplyResult:
    """One outcome per requested operation, plus the setup's outcome.

    ``applied`` lists the operations that exist as proposed (``applied`` or
    ``already_applied``); pass the result to ``job.generate_and_verify``.
    Index it by pass key, pass signature or action id.
    """

    __slots__ = ("context", "notes", "outcomes", "setup")

    def __init__(
        self,
        context: PreviewContext,
        setup: ApplyOutcome,
        outcomes: Iterable[ApplyOutcome],
        notes: Sequence[str] = (),
    ) -> None:
        self.context = context
        self.setup = setup
        self.notes = tuple(notes)
        """Readiness notes, e.g. a setup with no machine is not ready to post."""
        self.outcomes: Records[str, ApplyOutcome] = Records(
            sorted(outcomes, key=lambda o: o.position),
            key=lambda o: o.pass_key,
            label="apply outcome",
        )

    def __len__(self) -> int:
        return len(self.outcomes)

    def __iter__(self) -> Iterator[ApplyOutcome]:
        return iter(self.outcomes)

    def __getitem__(self, target: str) -> ApplyOutcome:
        for o in self.outcomes:
            if target in (o.pass_key, o.pass_key.split("#")[0], o.action_id):
                return o
        raise KeyError(target)

    def key(self, pass_key: str = "") -> MutationKey:
        """The record key of one outcome (``""``: the setup); a held member's
        operation is keyed by its own plan setup."""
        if not pass_key:
            return self.context.key()
        o = self[pass_key]
        idx = None if o.proposal is None else o.proposal.setup_idx
        return self.context.key(o.pass_key, idx)

    @property
    def applied(self) -> tuple[ApplyOutcome, ...]:
        return tuple(
            o
            for o in self.outcomes
            if o.status in ("applied", "already_applied") and o.native_id is not None
        )

    def with_status(self, status: Outcome) -> tuple[ApplyOutcome, ...]:
        return tuple(o for o in self.outcomes if o.status == status)

    def __repr__(self) -> str:
        counts = ", ".join(
            f"{s}={len(self.with_status(s))}"
            for s in (
                "applied",
                "already_applied",
                "blocked",
                "failed",
                "indeterminate",
                "conflict",
            )
            if self.with_status(s)
        )
        return f"ApplyResult(plan={self.context.plan_id} {counts or 'empty'})"

    def summary(self, limit: int = 10) -> str:
        lines = [
            f"Apply of plan {self.context.plan_id} setup "
            f"{self.context.setup.setup_idx}: {len(self)} operation(s); generation "
            "deferred",
            "  " + self.setup.line(),
        ]
        rows = list(self.outcomes)
        for o in rows[: max(0, limit)]:
            lines.append("  " + o.line())
            lines += ["    note: " + n for n in o.notes]
        if len(rows) > limit:
            lines.append(f"  ... {len(rows) - limit} more (iterate the result)")
        lines += ["  " + n for n in self.notes]
        return "\n".join(lines)


# --------------------------------------------------------------------------
# Read-back snapshots


def _vec(v: Vec3) -> list[JSONValue]:
    return [v.x, v.y, v.z]


def expected_operation(o: ProposedOperation, setup_id: int) -> dict[str, JSONValue]:
    """The read-back identity fields an applied operation must hold (the tool
    by GUID: the host verified its document entry digest when it created it)."""
    return {
        "name": o.name,
        "strategy": o.strategy,
        "setup_id": setup_id,
        "tool.guid": o.tool.guid,
        "preset": o.tool.preset,
    }


def _identity_delta(
    o: ProposedOperation, setup_id: int, observed: Mapping[str, JSONValue]
) -> dict[str, JSONValue]:
    tool = _dict(observed.get("tool"))
    flat = {**observed, "tool.guid": tool.get("guid")}
    return operation_delta(expected_operation(o, setup_id), flat)


def setup_delta(
    proposal: SetupProposal, rec: SetupRecord, target: CaptureTarget
) -> dict[str, JSONValue]:
    """The setup's WCS (placed through the target) as read back, where it
    differs from the proposal."""
    to_world = target.transform
    origin = to_world.point(proposal.wcs.origin)
    x_axis = to_world.direction(proposal.wcs.x_axis)
    z_axis = to_world.direction(proposal.wcs.z_axis)
    delta: dict[str, JSONValue] = {}
    if origin.distance_to(rec.wcs_origin) > POSITION_TOLERANCE_MM:
        delta["wcs.origin_mm"] = [_vec(origin), _vec(rec.wcs_origin)]
    if x_axis.angle_deg_to(rec.wcs_x_axis) > AXIS_TOLERANCE_DEG:
        delta["wcs.x_axis"] = [_vec(x_axis), _vec(rec.wcs_x_axis)]
    if z_axis.angle_deg_to(rec.wcs_z_axis) > AXIS_TOLERANCE_DEG:
        delta["wcs.z_axis"] = [_vec(z_axis), _vec(rec.wcs_z_axis)]
    if proposal.stock == "continue":
        for name, want in CONTINUE_EXPRESSIONS:
            got = rec.expressions.get(name)
            if got != want:
                delta[f"stock.{name}"] = [want, got]
    elif rec.stock_wcs_lower is None or rec.stock_wcs_upper is None:
        delta["stock"] = ["box", None]
    return delta


def proposed_setup(
    proposal: SetupProposal, target: CaptureTarget
) -> dict[str, JSONValue]:
    """The proposal as a setup mutation records it: its WCS in world mm."""
    to_world = target.transform
    world: dict[str, JSONValue] = {
        "origin_mm": _vec(to_world.point(proposal.wcs.origin)),
        "x_axis": _vec(to_world.direction(proposal.wcs.x_axis)),
        "z_axis": _vec(to_world.direction(proposal.wcs.z_axis)),
    }
    return {**proposal.to_json(), "wcs": world}


def _vec_of(value: JSONValue) -> Vec3 | None:
    if not isinstance(value, list) or len(value) != 3:
        return None
    xyz = [float(c) for c in value if isinstance(c, int | float)]
    return Vec3(xyz[0], xyz[1], xyz[2]) if len(xyz) == 3 else None


def wcs_changes(
    recorded: Mapping[str, JSONValue], proposed: Mapping[str, JSONValue]
) -> dict[str, JSONValue]:
    """Where two recorded setup WCS (world mm) differ, within the read-back
    tolerances. A record without a WCS compares equal."""
    delta: dict[str, JSONValue] = {}
    got, want = _dict(recorded.get("wcs")), _dict(proposed.get("wcs"))
    for name, tol, measure in (
        ("origin_mm", POSITION_TOLERANCE_MM, Vec3.distance_to),
        ("x_axis", AXIS_TOLERANCE_DEG, Vec3.angle_deg_to),
        ("z_axis", AXIS_TOLERANCE_DEG, Vec3.angle_deg_to),
    ):
        a, b = _vec_of(got.get(name)), _vec_of(want.get(name))
        if a is not None and b is not None and measure(a, b) > tol:
            delta[f"wcs.{name}"] = [got.get(name), want.get(name)]
    return delta


def setup_changes(
    recorded: Mapping[str, JSONValue], proposed: Mapping[str, JSONValue]
) -> dict[str, JSONValue]:
    """Where the setup a mutation recorded differs from the one proposed now:
    name, WCS, stock (box bounds, or the setup it continues from) and the
    plan setups it holds. ``[recorded, proposed]`` per difference. A hold is
    its members, frame and name, not its place in the list of holds."""
    delta = wcs_changes(recorded, proposed)
    for name in ("name", "stock", "previous_setup_idx", "members"):
        a = recorded.get(name, "box" if name == "stock" else None)
        b = proposed.get(name, "box" if name == "stock" else None)
        if a != b:
            delta[name] = [a, b]
    if proposed.get("stock", "box") == "box":
        for name in ("stock_part_lower_mm", "stock_part_upper_mm"):
            lo, hi = _vec_of(recorded.get(name)), _vec_of(proposed.get(name))
            if (
                lo is not None
                and hi is not None
                and lo.distance_to(hi) > POSITION_TOLERANCE_MM
            ):
                delta[name] = [recorded.get(name), proposed.get(name)]
    return delta


def observed_setup(rec: SetupRecord) -> dict[str, JSONValue]:
    return {
        "name": rec.name,
        "wcs": {
            "origin_mm": _vec(rec.wcs_origin),
            "x_axis": _vec(rec.wcs_x_axis),
            "z_axis": _vec(rec.wcs_z_axis),
        },
        "stock": [
            None if rec.stock_wcs_lower is None else _vec(rec.stock_wcs_lower),
            None if rec.stock_wcs_upper is None else _vec(rec.stock_wcs_upper),
        ],
    }


def expression(value: JSONValue) -> str:
    """A written value as a parameter expression (``cam_edit_operation``)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


# --------------------------------------------------------------------------
# Apply


def _owner() -> str:
    return f"{os.getpid()}:{uuid.uuid4().hex[:12]}"


@dataclass
class _Run:
    host: Host
    state: WorkspaceState
    ctx: PreviewContext
    owner: str
    target: CaptureTarget | None = None
    owned: OwnedList | None = None
    tree: list[int] | None = None
    """The setup's operation ids in CAM tree order, once read."""

    def key(self, pass_key: str = "", setup_idx: int | None = None) -> MutationKey:
        return self.ctx.key(pass_key, setup_idx)

    def setup_tree(self, setup_id: int) -> list[int]:
        """The setup's operation ids in CAM tree order: read once a run, then
        kept up to date with the operations the run creates."""
        if self.tree is None:
            try:
                self.tree = list(self.host.setup(setup_id).operation_ids or ())
            except FusionError:
                return []
        return self.tree

    def owned_now(self) -> OwnedList:
        if self.owned is None:
            self.owned = self.host.find_owned()
        return self.owned

    def ownership(
        self, pass_key: str, mutation_id: str, setup_idx: int | None = None
    ) -> Ownership:
        return Ownership(
            self.ctx.workspace_id,
            self.ctx.logical_id(pass_key, setup_idx),
            mutation_id,
        )


def _outcome(
    o: ProposedOperation | None,
    status: Outcome,
    code: str,
    message: str,
    *,
    name: str | None = None,
    native_id: int | None = None,
    mutation_id: str | None = None,
    landed: Sequence[str] = (),
    delta: Mapping[str, JSONValue] | None = None,
    candidates: Sequence[Candidate] = (),
    elapsed_s: float | None = None,
    notes: Sequence[str] = (),
) -> ApplyOutcome:
    return ApplyOutcome(
        pass_key="" if o is None else o.pass_key,
        action_id=None if o is None else o.action_id,
        kind="setup" if o is None else "operation",
        status=status,
        code=code,
        message=message,
        name=name if name is not None else ("" if o is None else o.name),
        native_id=None if native_id is None else NativeOperationId(native_id),
        mutation_id=mutation_id,
        landed=tuple(landed),
        delta=MappingProxyType(dict(delta or {})),
        candidates=tuple(candidates),
        proposal=o,
        elapsed_s=elapsed_s,
        notes=tuple(notes),
    )


def _dict(v: object) -> dict[str, JSONValue]:
    if not isinstance(v, dict):
        return {}
    out: dict[str, JSONValue] = {}
    for k, val in v.items():
        if isinstance(k, str) and (
            val is None or isinstance(val, bool | int | float | str | list | dict)
        ):
            out[k] = val
    return out


def _proposals(items: Preview | Iterable[ProposedOperation]) -> list[ProposedOperation]:
    ops = list(items.ready if isinstance(items, Preview) else items)
    if not ops:
        raise InvalidInput(
            "nothing_to_apply",
            "Nothing is ready to apply; see preview.summary() for blocked passes.",
        )
    if any(not isinstance(o, ProposedOperation) for o in ops):
        raise InvalidInput("invalid_input", "apply takes preview.ready (or a subset)")
    ctx = ops[0].context
    if any(o.context != ctx for o in ops):
        raise InvalidInput(
            "mixed_previews", "apply takes operations of one preview at a time"
        )
    keys = [o.pass_key for o in ops]
    if len(set(keys)) != len(keys):
        raise InvalidInput("duplicate_operation", "an operation is listed twice")
    return sorted(ops, key=lambda o: (o.position, o.number))


def _applied_passes(rows: Iterable[MutationRow]) -> set[str]:
    """Signatures whose every recorded operation is applied."""
    seen: dict[str, bool] = {}
    for r in rows:
        if not r.key.pass_key or r.key.pass_key.startswith("action:"):
            continue
        sig = r.key.pass_key.split("#")[0]
        seen[sig] = seen.get(sig, True) and r.state == "applied"
    return {s for s, ok in seen.items() if ok}


def apply_proposals(
    host: Host,
    state: WorkspaceState,
    items: Preview | Iterable[ProposedOperation],
    *,
    on_existing: OnExisting = "refuse",
    allow_untested: Collection[str] = (),
    owner: str | None = None,
    lock_timeout_s: float | None = None,
) -> ApplyResult:
    """Create the proposed operations (see the module docstring).

    The whole apply holds the workspace's write lock, so a second process
    applying the same preview waits (up to ``lock_timeout_s``) and then joins
    the records the first one wrote, instead of resolving its in-flight
    ``pending`` records as abandoned ones. A lock that stays held yields
    ``workspace_locked`` outcomes; nothing is written."""
    ops = _proposals(items)
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(state.write_lock(timeout_s=lock_timeout_s))
        except WorkspaceError as e:
            if e.code != "workspace_locked":
                raise
            return ApplyResult(
                ops[0].context,
                _outcome(None, "blocked", e.code, e.message),
                [_outcome(o, "blocked", e.code, e.message) for o in ops],
            )
        return _apply_locked(
            host, state, ops, on_existing, allow_untested, owner or _owner()
        )


def _apply_locked(
    host: Host,
    state: WorkspaceState,
    ops: list[ProposedOperation],
    on_existing: OnExisting,
    allow_untested: Collection[str],
    owner: str,
) -> ApplyResult:
    ctx = ops[0].context
    run = _Run(host, state, ctx, owner)
    members = ctx.setup.member_idxs
    plan_rows = [
        r
        for r in state.mutations(workspace_id=ctx.workspace_id, plan_id=ctx.plan_id)
        if r.key.capture_target == ctx.capture_target
    ]
    rows = [r for r in plan_rows if r.key.setup_idx in members]
    applied_before = _applied_passes(rows)
    requested = {o.signature for o in ops}
    outcomes: dict[str, ApplyOutcome] = {}
    allowed = frozenset(allow_untested)
    for o in ops:
        missing = [
            d for d in o.dependencies if d not in requested and d not in applied_before
        ]
        if missing:
            outcomes[o.pass_key] = _outcome(
                o,
                "blocked",
                "dependency_blocked",
                f"prerequisite {', '.join(missing)} is neither requested nor applied",
                delta={"missing_prerequisites": list(missing)},
            )
        elif o.untested and o.kind not in allowed:
            outcomes[o.pass_key] = _outcome(
                o,
                "blocked",
                "untested_strategy",
                f"{o.kind} ({o.strategy}) was never verified live; review it, then "
                f"apply with allow_untested=[{o.kind!r}]",
            )
    todo = [o for o in ops if o.pass_key not in outcomes]

    def finish(setup: ApplyOutcome) -> ApplyResult:
        notes: tuple[str, ...] = ()
        if setup.native_id is not None and setup.status in (
            "applied",
            "already_applied",
        ):
            notes = machine_notes(host, [setup.native_id], generated=False)
        return ApplyResult(ctx, setup, [*outcomes.values()], notes)

    def block_all(
        status: Outcome,
        code: str,
        message: str,
        delta: Mapping[str, JSONValue] | None = None,
    ) -> ApplyResult:
        setup = _outcome(None, status, code, message, delta=delta)
        for o in todo:
            outcomes[o.pass_key] = _outcome(o, status, code, message, delta=delta)
        return finish(setup)

    live = host.context()
    if live.handle != ctx.document:
        return block_all(
            "blocked",
            "stale_document",
            f"{live.document.name!r} is active, not {ctx.document_name!r}; nothing "
            "was written",
            delta={"observed_document": live.document.name},
        )
    target = next(
        (t for t in live.targets if t.occurrence_path == ctx.occurrence_path), None
    )
    if target is None:
        return block_all(
            "blocked", "source_changed", "the capture target is gone; capture again"
        )
    run.target = target
    rot, move = target.transform.max_difference(ctx.placement)
    changed: dict[str, JSONValue] = {}
    if target.body_revision != ctx.body_revision:
        changed["body_revision"] = [ctx.body_revision, target.body_revision]
    if rot > 1e-6 or move > 1e-4:
        changed["placement"] = {"translation_mm": move, "rotation_entry": rot}
    if changed:
        return block_all(
            "blocked",
            "source_changed",
            "the body or its placement changed since the preview; capture and "
            "preview again",
            delta=changed,
        )
    if not live.has_cam or any(o.tool.pending for o in todo):
        added = _add_tools(host, ctx.document, todo, live.has_cam)
        if isinstance(added, str):
            return block_all("failed", "tools_not_added", added)
        todo = added
    library = host.document_tools()
    for o in list(todo):
        idx = o.tool.document_index
        try:
            sha = library.entry_sha256(idx)
        except KeyError:
            sha = None
        if sha != o.tool.document_entry_sha256:
            outcomes[o.pass_key] = _outcome(
                o,
                "blocked",
                "tool_changed",
                f"document tool [{idx}] changed since the preview",
                delta={"entry_sha256": [o.tool.document_entry_sha256, sha]},
            )
            todo.remove(o)
    other_plans = [
        r
        for r in state.mutations(workspace_id=ctx.workspace_id)
        if r.key.capture_target == ctx.capture_target
        and r.key.setup_idx in members
        and r.key.plan_id != ctx.plan_id
        and r.state == "applied"
    ]
    if other_plans and on_existing == "refuse":
        plans = sorted({r.key.plan_id for r in other_plans})
        owned_names = [
            str(_dict(r.verified).get("name", r.key.pass_key or "setup"))
            for r in other_plans
        ]
        return block_all(
            "conflict",
            "different_plan",
            f"setup {ctx.setup.setup_idx} already holds kit operations of plan(s) "
            f"{', '.join(plans)}; pass on_existing='additional_setup' to add a "
            "separate setup for this plan (owned operations are kept)",
            delta={
                "owned_plans": list(plans),
                "owned": list(owned_names),
                "proposed": [o.name for o in todo],
            },
        )
    grouping = _grouping_conflict(plan_rows, ctx.setup, target)
    if grouping is not None:
        return block_all("conflict", "hold_changed", grouping[0], delta=grouping[1])
    setup_row = state.mutation(run.key())
    previous: int | None = None
    if ctx.setup.stock == "continue" and not (
        setup_row is not None and setup_row.state == "applied"
    ):
        previous = _previous_setup(state, run)
        if previous is None:
            return block_all(
                "blocked",
                "previous_setup_missing",
                f"this setup continues from the stock setup "
                f"{ctx.setup.previous_setup_idx} leaves, which is not applied; "
                "apply that setup first (Fusion continues from the setup before "
                "it in the CAM tree)",
                delta={"previous_setup_idx": ctx.setup.previous_setup_idx},
            )
    if setup_row is None or setup_row.state != "applied":
        later = _later_setup(plan_rows, ctx.setup)
        if later is not None:
            return block_all(
                "conflict",
                "later_setup_exists",
                f"plan setup {later} comes after this setup in the plan and is "
                "applied; this setup would be created after it in the CAM tree "
                "and cut after it. Delete the later setups in Fusion, "
                "job.release_missing(), and apply the setups in order",
                delta={"later_setup_idx": later},
            )
    if (
        setup_row is not None
        and setup_row.state == "applied"
        and _dict(setup_row.snapshot).get("executor") is not True
    ):
        return block_all(
            "conflict",
            "legacy_setup",
            f"setup {setup_row.native_ids[:1]} was made by the retired drill/pocket "
            "path and has no helper geometry; delete it in Fusion (its operations "
            "too), then job.release_missing() and apply again",
        )
    if not todo:
        return finish(
            _outcome(
                None, "blocked", "nothing_to_apply", "no requested operation passed"
            )
        )
    setup = _ensure_setup(run, target, todo, previous)
    if setup.status not in ("applied", "already_applied") or setup.native_id is None:
        for o in todo:
            outcomes[o.pass_key] = _outcome(
                o,
                "blocked",
                f"setup_{setup.status}",
                f"the setup is {setup.status} ({setup.code}); nothing else was written",
            )
        return finish(setup)
    # A requested prerequisite blocked before writing (untested, changed tool,
    # its own missing prerequisite) blocks its dependents unless it already
    # exists from an earlier apply.
    done: dict[str, bool] = {
        o.signature: False
        for o in ops
        if o.pass_key in outcomes and o.signature not in applied_before
    }
    for o in todo:
        failed_deps = [d for d in o.dependencies if done.get(d) is False]
        if failed_deps:
            result = _outcome(
                o,
                "blocked",
                "dependency_blocked",
                f"prerequisite {', '.join(failed_deps)} did not apply",
            )
        else:
            result = _apply_operation(run, o, int(setup.native_id))
        outcomes[o.pass_key] = result
        # A kept, hand-edited operation exists: its finishing passes may follow.
        ok = result.status in ("applied", "already_applied") or (
            result.code == "manual_edit" and result.native_id is not None
        )
        done[o.signature] = done.get(o.signature, True) and ok
    _supersede(run, rows, outcomes)
    note_rows = _write_notes(run, int(setup.native_id), ops, outcomes)
    drift = _order_drift(run, int(setup.native_id))
    return finish(replace(setup, notes=(*setup.notes, *note_rows, *drift)))


def _plan_order(run: _Run) -> dict[int, tuple[int, str]]:
    """The kit operations of this Fusion setup's passes on record: native id
    -> (plan position, name)."""
    ctx = run.ctx
    order = {(s.setup_idx, s.pass_key): (i, s) for i, s in enumerate(ctx.slots)}
    out: dict[int, tuple[int, str]] = {}
    for r in run.state.mutations(workspace_id=ctx.workspace_id, plan_id=ctx.plan_id):
        hit = order.get((r.key.setup_idx, r.key.pass_key))
        if r.key.capture_target != ctx.capture_target or hit is None:
            continue
        rank, slot = hit
        name = _dict(r.verified).get("name")
        for native in r.native_ids[:1]:
            out[native] = (
                rank,
                name
                if isinstance(name, str)
                else f"{slot.name} [{ctx.plan_id[:8]} s{slot.setup_idx}]",
            )
    return out


def _anchor(run: _Run, o: ProposedOperation, setup_id: int) -> int | None:
    """The kit operation a new operation of ``o`` goes before: that of the
    nearest later pass of the plan in the setup. None when there is none:
    Fusion adds it last, after every earlier one (user operations are never
    moved, so one added after the last kit operation stays before it)."""
    slot = (o.setup_idx, o.pass_key)
    mine = next(
        (i for i, s in enumerate(run.ctx.slots) if (s.setup_idx, s.pass_key) == slot),
        None,
    )
    if mine is None:
        return None
    later = sorted(
        (rank, native) for native, (rank, _) in _plan_order(run).items() if rank > mine
    )
    if not later:
        return None
    tree = run.setup_tree(setup_id)
    return next((native for _, native in later if native in tree), None)


def _order_drift(run: _Run, setup_id: int) -> list[str]:
    """A line naming the kit operations whose CAM tree order differs from the
    plan's (a user's drag, or an older kit that added late passes last). The
    kit moves only the operations it creates, so it reports them."""
    known = _plan_order(run)
    if len(known) < 2:
        return []
    ranked = [known[i] for i in run.setup_tree(setup_id) if i in known]
    pairs = [
        f"'{b[1]}' comes before '{a[1]}'"
        for b, a in itertools.pairwise(ranked)
        if b[0] > a[0]
    ]
    if not pairs:
        return []
    more = f" and {len(pairs) - 5} more" if len(pairs) > 5 else ""
    return [
        "kit operations out of plan order in the setup: "
        + "; ".join(pairs[:5])
        + more
        + ". Apply moves only the operations it creates; drag these into plan "
        "order in Fusion's CAM tree unless you ordered them so"
    ]


def _supersede(
    run: _Run, rows: Iterable[MutationRow], outcomes: dict[str, ApplyOutcome]
) -> None:
    """Release the failed records of passes now applied under their current
    key (:func:`current_pass_key`): nothing of them is in Fusion, and the
    applied record is the same pass."""
    for r in rows:
        if r.state not in ("failed", "blocked") or r.native_ids:
            continue
        now = current_pass_key(r.key.pass_key)
        done = outcomes.get(now)
        if now == r.key.pass_key or done is None or done.proposal is None:
            continue
        if done.proposal.setup_idx != r.key.setup_idx or done.status not in (
            "applied",
            "already_applied",
        ):
            continue
        run.state.release_mutation(
            r.key,
            mutation_id=r.mutation_id,
            reason=f"superseded by {now}, applied",
        )
        outcomes[now] = replace(
            done,
            notes=(
                *done.notes,
                f"the failed record of this pass under its older key {r.key.pass_key} "
                "is superseded and was released",
            ),
        )


def _add_tools(
    host: Host,
    document: DocumentHandle,
    todo: Sequence[ProposedOperation],
    has_cam: bool,
) -> list[ProposedOperation] | str:
    """Make the design's Manufacture data if it has none, add the plan library
    tools the operations need that it lacks (by GUID: nothing already there is
    changed or removed), and bind those operations to them. Why not, as text."""
    if not has_cam:
        try:
            host.call(
                "view_switch_workspace", {"workspace": "manufacture"}, document=document
            )
        except FusionError as e:
            return f"the design has no Manufacture data, and opening the Manufacture workspace failed ({e.code}): {e.message}"
        if not host.context().has_cam:
            return "the design still has no Manufacture data after opening the Manufacture workspace"
    pending = [o for o in todo if o.tool.pending]
    if not pending:
        return list(todo)
    entries: dict[str, Mapping[str, JSONValue]] = {}
    for o in pending:
        if o.tool.entry is None or not o.tool.guid:
            return f"tool {o.tool.tool_key} has no library entry to add"
        entries.setdefault(o.tool.guid, o.tool.entry)
    # A tool an earlier apply added is bound, not imported again: Fusion
    # rewrites some fields on import, so the host refuses it as a conflict.
    library = host.document_tools()
    have = {e.get("guid") for e in LibrarySnapshot.of(library.json_bytes).entries}
    adding = [e for g, e in entries.items() if g not in have]
    if adding:
        try:
            host.import_tools(library_json(adding), document=document)
        except FusionError as e:
            return (
                f"adding {len(adding)} tool(s) of the plan's library to the document "
                f"failed ({e.code}): {e.message}"
            )
        library = host.document_tools()
    live = LibrarySnapshot.of(library.json_bytes).entries
    out: list[ProposedOperation] = []
    for o in todo:
        b = o.tool
        if not b.pending or b.entry is None:
            out.append(o)
            continue
        found = [i for i, e in enumerate(live) if e.get("guid") == b.guid]
        if len(found) != 1:
            return f"{len(found)} document tools have GUID {b.guid} after adding it"
        delta = identity_delta(b.entry, live[found[0]])
        if delta:
            return (
                f"the added tool {b.description!r} reads back differently: "
                f"{', '.join(sorted(delta))}"
            )
        bound = replace(
            b,
            document_index=found[0],
            document_entry_sha256=library.entry_sha256(found[0]),
            pending=False,
            entry=None,
        )
        out.append(replace(o, tool=bound))
    return out


def _snapshot(run: _Run, extra: Mapping[str, JSONValue]) -> dict[str, JSONValue]:
    """The pre-write snapshot stored with a mutation before it is sent."""
    c = run.ctx
    return {
        "document": c.document,
        "data_file_id": c.data_file_id,
        "document_version": c.document_version,
        "body_revision": c.body_revision,
        "placement": [v for v in c.placement.to_matrix4()],
        "executor": True,
        **extra,
    }


def _claim(
    run: _Run,
    key: MutationKey,
    digest: str,
    snapshot: Mapping[str, JSONValue],
    action_id: str = "",
) -> tuple[MutationRow, bool]:
    """The mutation to act under, and whether it may start from creation."""
    row = run.state.mutation(key)
    if row is None:
        row, created = run.state.claim_mutation(
            key,
            proposal_sha256=digest,
            snapshot=dict(snapshot),
            owner=run.owner,
            capture_id=run.ctx.capture_id,
            action_id=action_id,
        )
        if created:
            return row, True
    if row.state in ("failed", "blocked", "released") and not row.native_ids:
        return (
            run.state.restart_mutation(
                key,
                mutation_id=row.mutation_id,
                proposal_sha256=digest,
                snapshot=dict(snapshot),
                owner=run.owner,
            ),
            True,
        )
    return row, False


def _fusion_failure(
    run: _Run,
    key: MutationKey,
    row: MutationRow,
    o: ProposedOperation | None,
    e: FusionError,
    landed: Sequence[str],
    native: int | None,
) -> ApplyOutcome:
    status: Literal["indeterminate", "blocked", "failed"]
    if e.code in reconcile.UNCERTAIN_CODES:
        status = "indeterminate"
    elif not landed and e.code == "stale_document":
        status = "blocked"
    else:
        status = "failed"
    run.state.update_mutation(
        key,
        mutation_id=row.mutation_id,
        state=status,
        native_ids=None if native is None else (native,),
    )
    what = "nothing landed" if not landed else f"landed: {', '.join(landed)}"
    if status == "indeterminate":
        what = "whether it landed is unknown; the next apply resolves it from markers"
    return _outcome(
        o,
        status,
        e.code,
        f"{e.message} ({what}; nothing was deleted)",
        native_id=native,
        mutation_id=row.mutation_id,
        landed=tuple(landed),
    )


def _resolution_outcome(
    run: _Run,
    key: MutationKey,
    row: MutationRow,
    o: ProposedOperation | None,
    res: reconcile.Resolution,
) -> ApplyOutcome:
    """An unresolved edit that may not be retried: candidates, conflict or a
    stale document. Never retried blindly."""
    status: Outcome = (
        "conflict"
        if res.kind == "conflict"
        else ("blocked" if res.kind == "stale_document" else "indeterminate")
    )
    run.state.update_mutation(key, mutation_id=row.mutation_id, state="indeterminate")
    hint = (
        "; never retried: job.reconcile(result, key, adopt=<id>) or "
        "job.reconcile(result, key, release=True)"
        if res.kind == "candidates"
        else ""
    )
    return _outcome(
        o,
        status,
        res.kind,
        res.message + hint,
        native_id=res.native_id,
        mutation_id=row.mutation_id,
        candidates=res.candidates,
        delta=dict(res.evidence),
    )


def _ensure_setup(
    run: _Run,
    target: CaptureTarget,
    todo: Sequence[ProposedOperation],
    previous: int | None = None,
) -> ApplyOutcome:
    ctx, prop = run.ctx, run.ctx.setup
    key = run.key()
    digest = prop.digest()
    # Reconciliation compares a candidate setup's WCS in world mm.
    snapshot = _snapshot(run, {"setup": proposed_setup(prop, target)})
    row, fresh = _claim(run, key, digest, snapshot)
    if not fresh:
        if row.state == "applied" and row.native_ids:
            return _existing_setup(run, row)
        if row.state in ("failed", "blocked") and row.native_ids:
            return _outcome(
                None,
                "conflict",
                "kept_after_mismatch",
                f"setup {row.native_ids[0]} was kept after an earlier read-back "
                "mismatch; review it, delete it in Fusion and run "
                "job.release_missing() to build it again",
                native_id=row.native_ids[0],
                mutation_id=row.mutation_id,
            )
        if row.state in ("applied", "failed", "blocked"):
            return _outcome(
                None,
                "conflict",
                "setup_record_inconsistent",
                f"the setup mutation is {row.state} without a usable native id",
                mutation_id=row.mutation_id,
            )
        res = reconcile.resolve(
            run.host,
            row,
            kind="setup",
            expected_name=prop.name,
            setup_name=None,
            workspace_id=ctx.workspace_id,
            document=ctx.document,
            owned=run.owned_now(),
        )
        if res.kind == "not_executed":
            row = run.state.restart_mutation(
                key,
                mutation_id=row.mutation_id,
                proposal_sha256=digest,
                snapshot=row.snapshot,
                owner=run.owner,
            )
        elif res.kind == "resume" and res.native_id is not None and not res.marked:
            # Adopted by id, or recorded but never stamped.
            return _adopt_setup(run, key, row, target, todo, int(res.native_id))
        elif res.kind == "resume" and res.native_id is not None:
            native = int(res.native_id)
            run.state.update_mutation(
                key,
                mutation_id=row.mutation_id,
                state="applied",
                native_ids=(native,),
                verified={"name": prop.name, "setup_id": native},
            )
            return _outcome(
                None,
                "applied",
                "resumed",
                "found the setup stamped with this mutation's markers; operations "
                "draw their own selections (sheets were imported only if prepare "
                "finished)",
                native_id=native,
                mutation_id=row.mutation_id,
                landed=("created", "marked"),
                name=prop.name,
            )
        else:
            return _resolution_outcome(run, key, row, None, res)
    landed: list[str] = []
    try:
        prepared = run.host.prepare_setup(
            prop.name,
            target,
            wcs=prop.wcs,
            stock_lower=prop.stock_lower,
            stock_upper=prop.stock_upper,
            owner=run.ownership("", row.mutation_id),
            specs=[o.host_spec() for o in todo],
            sheets=_sheets(todo),
            document=ctx.document,
            stock_mode=prop.stock,
            previous_setup_id=previous,
        )
    except FusionError as e:
        return _fusion_failure(run, key, row, None, e, landed, None)
    native = prepared.setup_id
    landed += ["created", "marked", "helper"]
    failed = [d for d in prepared.drawings if d.status == "failed"]
    failed_sheets = [s for s in prepared.sheets if s.status == "failed"]
    notes = [f"drawing {d.key!r} failed: {d.message}" for d in failed]
    notes += [f"sheet {s.entry} failed: {s.message}" for s in failed_sheets]
    delta = setup_delta(prop, prepared.setup, target)
    if delta:
        run.state.update_mutation(
            key,
            mutation_id=row.mutation_id,
            state="failed",
            native_ids=(native,),
            verified=observed_setup(prepared.setup),
        )
        return _outcome(
            None,
            "failed",
            "readback_mismatch",
            "the setup's WCS or stock reads back differently; it was kept",
            native_id=native,
            mutation_id=row.mutation_id,
            landed=tuple(landed),
            delta=delta,
            name=prop.name,
        )
    run.state.update_mutation(
        key,
        mutation_id=row.mutation_id,
        state="applied",
        native_ids=(native,),
        verified={**observed_setup(prepared.setup), "setup_id": native},
    )
    run.owned = None
    return _outcome(
        None,
        "applied",
        "created",
        f"setup created and verified; helper geometry with "
        f"{len(prepared.drawings) - len(failed)} drawing(s) and "
        f"{len(prepared.sheets) - len(failed_sheets)} sheet(s)",
        native_id=native,
        mutation_id=row.mutation_id,
        landed=tuple(landed),
        name=prop.name,
        notes=notes,
    )


def _sheets(todo: Sequence[ProposedOperation]) -> dict[str, bytes]:
    return {
        o.spec.selection.step: o.sheet
        for o in todo
        if o.sheet is not None and isinstance(o.spec.selection, SheetSelection)
    }


def adopted_setup_delta(
    proposal: SetupProposal, rec: SetupRecord, target: CaptureTarget
) -> dict[str, JSONValue]:
    """Where a setup the kit did not create differs from the proposal: WCS,
    the stock box (WCS mm) and the model body. ``kit_setup_create`` checks the
    stock and model of the setups the kit creates; an adopted one is checked
    here."""
    delta = setup_delta(proposal, rec, target)
    lo, hi = box_in_wcs(proposal.wcs, proposal.stock_lower, proposal.stock_upper)
    got_lo, got_hi = rec.stock_wcs_lower, rec.stock_wcs_upper
    if (
        proposal.stock == "box"
        and got_lo is not None
        and got_hi is not None
        and (
            lo.distance_to(got_lo) > POSITION_TOLERANCE_MM
            or hi.distance_to(got_hi) > POSITION_TOLERANCE_MM
        )
    ):
        delta["stock.wcs_mm"] = [
            [_vec(lo), _vec(hi)],
            [_vec(got_lo), _vec(got_hi)],
        ]
    want: list[JSONValue] = [
        target.occurrence_path,
        proposal.body_name,
        target.body_revision,
    ]
    models: list[JSONValue] = [
        [m.occurrence_path, m.body_name, m.body_revision] for m in rec.models
    ]
    if models != [want]:
        delta["models"] = [[want], models]
    return delta


def _adopt_setup(
    run: _Run,
    key: MutationKey,
    row: MutationRow,
    target: CaptureTarget,
    todo: Sequence[ProposedOperation],
    native: int,
) -> ApplyOutcome:
    """Complete an adopted setup (or a recorded one never stamped): read it by
    id, verify its WCS, stock and model against the preview, then stamp it and
    make the helper geometry where absent (an idempotent prepare) and record
    it applied. Anything else leaves it ``indeterminate``, unstamped, with the
    reason and how to recover; the next apply checks it again."""
    prop = run.ctx.setup

    def unresolved(
        code: str,
        message: str,
        recovery: str,
        delta: Mapping[str, JSONValue] | None = None,
    ) -> ApplyOutcome:
        run.state.update_mutation(
            key,
            mutation_id=row.mutation_id,
            state="indeterminate",
            native_ids=(native,),
        )
        return _outcome(
            None,
            "indeterminate",
            code,
            f"{message}; {recovery}",
            native_id=native,
            mutation_id=row.mutation_id,
            delta=delta,
            name=prop.name,
        )

    retry = "it is checked again on the next apply"
    release = (
        f"correct setup {native} in Fusion and apply again, or rename or delete it "
        "in Fusion, then job.reconcile(result, key, release=True) and apply again "
        "to build a new setup"
    )
    try:
        rec = run.host.setup(native)
    except FusionError as e:
        return unresolved(
            e.code, f"adopted setup {native} could not be read ({e.message})", retry
        )
    delta = adopted_setup_delta(prop, rec, target)
    if delta:
        return unresolved(
            "adopted_differs",
            f"adopted setup {native} does not read back as the preview "
            f"({', '.join(sorted(delta))}); it was kept and not stamped",
            release,
            delta,
        )
    try:
        prepared = run.host.prepare_setup(
            prop.name,
            target,
            wcs=prop.wcs,
            stock_lower=prop.stock_lower,
            stock_upper=prop.stock_upper,
            owner=run.ownership("", row.mutation_id),
            specs=[o.host_spec() for o in todo],
            sheets=_sheets(todo),
            document=run.ctx.document,
            setup_id=native,
            stock_mode=prop.stock,
        )
    except FusionError as e:
        return unresolved(
            e.code,
            f"stamping adopted setup {native} or making its helper geometry "
            f"failed ({e.message})",
            f"{retry}; or {release}",
        )
    failed = [d for d in prepared.drawings if d.status == "failed"]
    failed_sheets = [s for s in prepared.sheets if s.status == "failed"]
    notes = [f"drawing {d.key!r} failed: {d.message}" for d in failed]
    notes += [f"sheet {s.entry} failed: {s.message}" for s in failed_sheets]
    run.state.update_mutation(
        key,
        mutation_id=row.mutation_id,
        state="applied",
        native_ids=(native,),
        verified={**observed_setup(prepared.setup), "setup_id": native},
    )
    run.owned = None
    return _outcome(
        None,
        "applied",
        "adopted",
        f"the adopted setup reads back as the preview (WCS, stock, model); "
        f"stamped, helper geometry with {len(prepared.drawings) - len(failed)} "
        f"drawing(s) and {len(prepared.sheets) - len(failed_sheets)} sheet(s)",
        native_id=native,
        mutation_id=row.mutation_id,
        landed=("adopted", "marked", "helper"),
        name=prop.name,
        notes=notes,
    )


def _existing_setup(run: _Run, row: MutationRow) -> ApplyOutcome:
    native = row.native_ids[0]
    nodes = [
        n for n in run.owned_now() if n.kind == "setup" and n.operation_id == native
    ]
    ours = [
        n
        for n in nodes
        if reconcile.is_ours(n.attributes, run.ctx.workspace_id)
        and n.attributes.get("mutation_id") == row.mutation_id
    ]
    if not ours:
        return _outcome(
            None,
            "conflict",
            "owned_setup_missing",
            f"kit setup {native} is gone or no longer carries its markers; "
            "reconcile explicitly before recreating it (job.release_missing())",
            native_id=native,
            mutation_id=row.mutation_id,
        )
    prop = run.ctx.setup
    if ours[0].name != prop.name:
        # Upstream CAM tools (generate, edit) find operations by their setup's
        # name: under another name they would not be found, or another's be.
        return _outcome(
            None,
            "conflict",
            "setup_renamed",
            f"kit setup {native} is named {ours[0].name!r} in Fusion, not "
            f"{prop.name!r}; the kit finds its operations by the setup name. "
            f"Rename it back to {prop.name!r} in Fusion and apply again",
            native_id=native,
            mutation_id=row.mutation_id,
            delta={"name": [prop.name, ours[0].name]},
        )
    recorded = _dict(_dict(row.snapshot).get("setup"))
    if run.target is not None and recorded:
        changed = setup_changes(recorded, proposed_setup(prop, run.target))
        if changed:
            return _outcome(
                None,
                "conflict",
                "setup_changed",
                f"kit setup {native} was applied from another proposal "
                f"({', '.join(changed)} differ); delete it in Fusion and "
                "job.release_missing() to build it again, or preview as then",
                native_id=native,
                mutation_id=row.mutation_id,
                delta=changed,
            )
    notes: list[str] = []
    if prop.stock == "continue":
        broken, notes = _chain_break(run, native)
        if broken:
            return _outcome(
                None,
                "conflict",
                "stock_chain_broken",
                f"kit setup {native} should continue from the stock of setup "
                f"{prop.previous_setup_idx}, the setup before it in the CAM tree, "
                "and does not; delete the setups from here on in Fusion, "
                "job.release_missing(), and apply them again in order",
                native_id=native,
                mutation_id=row.mutation_id,
                delta=broken,
            )
    return _outcome(
        None,
        "already_applied",
        "already_applied",
        "the setup exists",
        native_id=native,
        mutation_id=row.mutation_id,
        name=ours[0].name,
        notes=notes,
    )


def _read(run: _Run, native: int, names: Sequence[str]) -> OperationRecord | None:
    found = run.host.operations([native], list(names))
    return next((r for r in found if r.operation_id == native), None)


def _written(o: ProposedOperation, skipped: Collection[str] = ()) -> list[str]:
    return [p.name for p in o.parameters if p.name not in skipped]


def _apply_operation(run: _Run, o: ProposedOperation, setup_id: int) -> ApplyOutcome:
    ctx = run.ctx
    key = o.key
    digest = o.digest()
    snapshot = _snapshot(
        run,
        {
            "setup_id": setup_id,
            "proposal": o.to_json(),
            "expected_name": o.name,
            "action_id": o.action_id,
        },
    )
    row, fresh = _claim(run, key, digest, snapshot, o.action_id or "")
    notes: list[str] = []
    if not fresh and o.action_id is not None and row.action_id != o.action_id:
        notes.append(
            f"action id {row.action_id[:8] or '-'} is now {o.action_id[:8]} (the "
            "Engine re-minted it); the record was updated"
        )
        row = run.state.set_mutation_action(
            key, mutation_id=row.mutation_id, action_id=o.action_id
        )
    if not fresh:
        if row.state == "applied" and row.native_ids:
            return _existing_operation(run, row, o, setup_id, notes)
        if row.state == "applied":
            return _outcome(
                o,
                "conflict",
                "record_inconsistent",
                "the mutation is applied without a native id",
                mutation_id=row.mutation_id,
            )
        if row.state in ("failed", "blocked") and row.native_ids:
            return _outcome(
                o,
                "conflict",
                "kept_after_mismatch",
                f"operation {row.native_ids[0]} was kept after an earlier read-back "
                "mismatch; review it, delete it in Fusion and run "
                "job.release_missing() to build it again",
                native_id=row.native_ids[0],
                mutation_id=row.mutation_id,
                delta=_dict(_dict(row.verified).get("mismatches_by_name")),
            )
        res = reconcile.resolve(
            run.host,
            row,
            kind="operation",
            expected_name=o.name,
            setup_name=ctx.setup.name,
            workspace_id=ctx.workspace_id,
            document=ctx.document,
            owned=run.owned_now(),
        )
        if res.kind == "not_executed":
            row = run.state.restart_mutation(
                key,
                mutation_id=row.mutation_id,
                proposal_sha256=digest,
                snapshot=dict(snapshot),
                owner=run.owner,
            )
        elif res.kind == "resume" and res.native_id is not None:
            return _confirm(run, key, row, o, int(res.native_id), setup_id, res.marked)
        else:
            return _resolution_outcome(run, key, row, o, res)
    if run.target is None:  # pragma: no cover - set before any operation
        raise InvalidInput("invalid_state", "apply lost its capture target")
    before = _anchor(run, o, setup_id)
    try:
        made = run.host.execute_operation(
            setup_id,
            run.target,
            o.host_spec(),
            tool=ExecTool(o.tool.document_index, o.tool.document_entry_sha256),
            owner=run.ownership(o.pass_key, row.mutation_id, o.setup_idx),
            preset=o.tool.preset,
            document=ctx.document,
            before=before,
        )
    except FusionError as e:
        run.tree = None
        return _fusion_failure(run, key, row, o, e, [], None)
    if not made.ok or made.operation is None:
        run.state.update_mutation(
            key,
            mutation_id=row.mutation_id,
            state="failed",
            verified={"refused": {"code": made.code, "message": made.message}},
        )
        return _outcome(
            o,
            "failed",
            made.code or "refused",
            f"{made.message or 'refused'} (nothing of it was left in the document)",
            mutation_id=row.mutation_id,
            elapsed_s=made.elapsed_s,
            notes=notes,
        )
    rec = made.operation
    native = int(rec.operation_id)
    landed = ("created", "selected", "marked")
    if run.tree is not None:
        if before in run.tree and made.placement_error is None:
            run.tree.insert(run.tree.index(before), native)
        else:
            run.tree.append(native)
    if made.placement_error is not None:
        notes.append(
            f"not moved to its plan position before operation {before} "
            f"({made.placement_error}); it is last in the setup"
        )
    observed = observed_operation(rec, _written(o, made.skipped))
    editable = [m for m in made.mismatches if m.get("is_editable") is not False]
    disabled = [m for m in made.mismatches if m.get("is_editable") is False]
    if made.skipped:
        notes.append(
            f"the strategy lacks {', '.join(made.skipped)} (optional writes skipped)"
        )
    notes += [
        f"{m.get('name')} is disabled: written {m.get('written')!r}, reads "
        f"{m.get('read')!r} (Fusion keeps its own value)"
        for m in disabled
    ]
    if made.shaft_and_holder_mode not in (None, "set"):
        notes.append(f"shaft and holder mode {made.shaft_and_holder_mode}")
    identity = _identity_delta(o, setup_id, observed)
    verified: dict[str, JSONValue] = {
        **observed,
        "skipped": list(made.skipped),
        "disabled": [str(m.get("name")) for m in disabled],
        "selection": None if made.selection is None else dict(made.selection),
    }
    if editable or identity:
        bad: dict[str, JSONValue] = {
            str(m.get("name")): [m.get("written"), m.get("read")] for m in editable
        }
        run.state.update_mutation(
            key,
            mutation_id=row.mutation_id,
            state="failed",
            native_ids=(native,),
            verified={**verified, "mismatches_by_name": {**bad, **identity}},
        )
        return _outcome(
            o,
            "failed",
            "readback_mismatch",
            "the operation reads back differently from the proposal; it was kept as is",
            native_id=native,
            mutation_id=row.mutation_id,
            landed=landed,
            delta={**bad, **identity},
            elapsed_s=made.elapsed_s,
            notes=notes,
        )
    run.state.update_mutation(
        key,
        mutation_id=row.mutation_id,
        state="applied",
        native_ids=(native,),
        verified=verified,
    )
    return _outcome(
        o,
        "applied",
        "created",
        "created, selected, stamped and verified by read-back; generation deferred",
        native_id=native,
        mutation_id=row.mutation_id,
        landed=landed,
        elapsed_s=made.elapsed_s,
        notes=notes,
    )


def _confirm(
    run: _Run,
    key: MutationKey,
    row: MutationRow,
    o: ProposedOperation,
    native: int,
    setup_id: int,
    marked: bool,
) -> ApplyOutcome:
    """An earlier attempt's operation found after a timeout or crash (by its
    markers, or adopted by id from the listing): confirm it by read-back and
    stamp it if it is unmarked; never recreate it."""
    rec = _read(run, native, _written(o))
    if rec is None:
        run.state.update_mutation(key, mutation_id=row.mutation_id, state="failed")
        return _outcome(
            o,
            "failed",
            "readback_missing",
            f"operation {native} could not be read back",
            native_id=native,
            mutation_id=row.mutation_id,
        )
    observed = observed_operation(rec, _written(o))
    identity = _identity_delta(o, setup_id, observed)
    attrs = rec.attributes
    ours = reconcile.is_ours(attrs, run.ctx.workspace_id) and (
        attrs.get("mutation_id") == row.mutation_id
    )
    if identity or (attrs and not ours):
        run.state.update_mutation(
            key,
            mutation_id=row.mutation_id,
            state="indeterminate",
            native_ids=(native,),
        )
        return _outcome(
            o,
            "conflict",
            "adopted_differs",
            f"operation {native} does not read back as this proposal"
            + ("" if not attrs or ours else " and carries other markers")
            + "; it was kept",
            native_id=native,
            mutation_id=row.mutation_id,
            delta={**identity, "attributes": dict(attrs)},
        )
    landed = ["created"]
    if not attrs:
        try:
            run.host.mark_owned(
                native,
                workspace_id=run.ctx.workspace_id,
                logical_id=o.logical_id,
                mutation_id=row.mutation_id,
                document=run.ctx.document,
            )
        except FusionError as e:
            return _fusion_failure(run, key, row, o, e, landed, native)
        run.owned = None
    landed.append("marked")
    run.state.update_mutation(
        key,
        mutation_id=row.mutation_id,
        state="applied",
        native_ids=(native,),
        verified=observed,
    )
    return _outcome(
        o,
        "applied",
        "confirmed" if marked else "adopted",
        "an earlier attempt had completed; confirmed by its markers and read-back"
        if marked
        else "the adopted operation reads back as proposed; stamped and recorded",
        native_id=native,
        mutation_id=row.mutation_id,
        landed=tuple(landed),
    )


# --------------------------------------------------------------------------
# Holds, continued stock and notes


def _grouping_conflict(
    rows: Iterable[MutationRow], prop: SetupProposal, target: CaptureTarget
) -> tuple[str, dict[str, JSONValue]] | None:
    """Why a plan setup of this proposal was applied in another grouping (a
    hold added, changed or dropped since, its members in another order, or
    the hold turned to another frame); None where none was."""
    want = list(prop.member_idxs)
    proposed = proposed_setup(prop, target)
    for r in rows:
        if not r.key.is_setup or r.state != "applied":
            continue
        setup = _dict(_dict(r.snapshot).get("setup"))
        got = setup.get("members")
        recorded = (
            [int(x) for x in got if isinstance(x, int)]
            if isinstance(got, list)
            else [r.key.setup_idx]
        )
        if not set(recorded) & set(want):
            continue
        frame = (
            wcs_changes(setup, proposed)
            if recorded == want and (prop.hold is not None or len(recorded) > 1)
            else {}
        )
        if recorded == want and not frame:
            continue
        what = (
            f"faced another way ({', '.join(frame)})"
            if frame
            else f"holding {recorded}; this preview holds {want}"
        )
        return (
            f"plan setups {recorded} were applied as one Fusion setup "
            f"({setup.get('name', '?')!r}), {what}. Apply with the holds used "
            "then, or delete that setup in Fusion and job.release_missing() first",
            {"applied_as": list(recorded), "proposed": list(want), **frame},
        )
    return None


def _later_setup(rows: Iterable[MutationRow], prop: SetupProposal) -> int | None:
    """The first applied setup of the plan after this proposal's members: one
    created now would land after it in the CAM tree (every later setup
    continues the stock chain)."""
    last = max(prop.member_idxs)
    later = sorted(
        r.key.setup_idx
        for r in rows
        if r.key.is_setup and r.state == "applied" and r.key.setup_idx > last
    )
    return later[0] if later else None


def _chain_break(run: _Run, native: int) -> tuple[dict[str, JSONValue], list[str]]:
    """How a continued setup's stock chain reads in Fusion now, where it is
    broken: the setup before it in the CAM tree is not the applied setup it
    continues from, or its stock no longer continues. Notes say what could not
    be read."""
    delta: dict[str, JSONValue] = {}
    notes: list[str] = []
    previous = _previous_setup(run.state, run)
    tree = reconcile.listing(run.host, run.ctx.document)
    if tree is None:
        notes.append("the CAM tree could not be read; the setup order was not checked")
    else:
        order: list[int] = [n.operation_id for n in tree if n.kind == "setup"]
        at = order.index(native) if native in order else -1
        before = order[at - 1] if at > 0 else None
        if previous is None or before != previous:
            delta["previous_setup"] = [previous, before]
    rec = run.host.setup(native)
    for name, want in CONTINUE_EXPRESSIONS:
        got = rec.expressions.get(name)
        if got != want:
            delta[f"stock.{name}"] = [want, got]
    return delta, notes


def _previous_setup(state: WorkspaceState, run: _Run) -> int | None:
    """The native id of the applied setup this one continues from."""
    prev = run.ctx.setup.previous_setup_idx
    if prev is None:
        return None
    row = state.mutation(run.ctx.key("", prev))
    if row is None or row.state != "applied" or not row.native_ids:
        return None
    return row.native_ids[0]


def _write_notes(
    run: _Run,
    setup_id: int,
    ops: Sequence[ProposedOperation],
    outcomes: Mapping[str, ApplyOutcome],
) -> list[str]:
    """Replace the kit's notes in the setup: one per pass with no operation
    (unsupported, or failed in tp-rs), one per operation Fusion refused (its
    record failed with nothing left) and one per operation Fusion does not have
    whose pass the preview blocked or left untested. Notes of passes that now
    apply go. Lines for the setup's outcome."""
    ctx = run.ctx
    notes: list[Note] = [
        Note(
            ctx.logical_id(f"{n.signature}{NOTE_SUFFIX}", n.setup_idx),
            _note_name(ctx, n.name, n.setup_idx),
            n.text,
        )
        for n in ctx.pass_notes
    ]
    kept_out = {n.signature: n.text for n in ctx.kept_out}
    for slot in ctx.slots:
        row = run.state.mutation(ctx.key(slot.pass_key, slot.setup_idx))
        refused = None if row is None else _dict(_dict(row.verified).get("refused"))
        if row is not None and row.state == "failed" and not row.native_ids and refused:
            why = f"{refused.get('code')}: {refused.get('message')}"
        elif (row is None or not row.native_ids) and (
            held := kept_out.get(slot.pass_key.partition("#")[0])
        ):
            why = held
        else:
            continue
        notes.append(
            Note(
                ctx.logical_id(f"{slot.pass_key}{NOTE_SUFFIX}", slot.setup_idx),
                _note_name(ctx, slot.name, slot.setup_idx),
                f"{slot.name} was not made in Fusion: {why}"[:2000],
            )
        )
    try:
        rows = run.host.replace_notes(
            setup_id,
            notes,
            workspace_id=ctx.workspace_id,
            mutation_id=f"notes:{run.owner}",
            document=ctx.document,
        )
    except (FusionError, InvalidInput) as e:
        # A refused note never stops the apply: the operations stand.
        return [f"notes not written ({e.code}): {e.message}"]
    counts: dict[str, int] = {}
    for r in rows:
        counts[r.status] = counts.get(r.status, 0) + 1
    lines = [
        f"{r.status} note {r.logical_id.rsplit('/', 1)[-1]}: {r.message}"
        for r in rows
        if r.status == "failed"
    ]
    if counts:
        tally = ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))
        lines.insert(0, f"kit notes in the setup: {tally}")
    return lines


def _note_name(ctx: PreviewContext, name: str, setup_idx: int) -> str:
    return f"{name} (note) [{ctx.plan_id[:8]} s{setup_idx}]"


STRUCTURAL = ("kind", "strategy", "name", "selection_sha256", "shaft_and_holder_mode")


def _structural(
    old: Mapping[str, JSONValue],
    new: Mapping[str, JSONValue],
    unfitted_sha256: str | None = None,
) -> list[str]:
    """What a new proposal changes beyond parameter values: the strategy,
    selection or tool (by GUID) of an owned operation. An operation applied
    before the polyline refit (mapping 2) keeps the selection it drew: its
    selection is unchanged where it is the new one's before the refit."""
    out = [k for k in STRUCTURAL if old.get(k) != new.get(k)]
    version = old.get("mapping_version")
    before_refit = not isinstance(version, int) or version < REFIT_VERSION
    if (
        "selection_sha256" in out
        and before_refit
        and unfitted_sha256 is not None
        and old.get("selection_sha256") == unfitted_sha256
    ):
        out.remove("selection_sha256")
    if old.get("tool_orientation") != new.get("tool_orientation"):
        out.append("tool_orientation")
    if _dict(old.get("tool")).get("guid") != _dict(new.get("tool")).get("guid"):
        out.append("tool")
    return out


def _existing_operation(
    run: _Run,
    row: MutationRow,
    o: ProposedOperation,
    setup_id: int,
    notes: Sequence[str],
) -> ApplyOutcome:
    native = row.native_ids[0]
    stored = stored_operation(row.verified)
    names = list(_dict(stored.get("parameters")))
    rec = _read(run, native, names)
    if rec is None:
        return _outcome(
            o,
            "conflict",
            "owned_operation_missing",
            f"kit operation {native} is gone; reconcile explicitly before recreating "
            "(job.release_missing())",
            native_id=native,
            mutation_id=row.mutation_id,
            delta={"operation": [native, None]},
            notes=notes,
        )
    attrs = rec.attributes
    if not (
        reconcile.is_ours(attrs, run.ctx.workspace_id)
        and attrs.get("mutation_id") == row.mutation_id
    ):
        return _outcome(
            o,
            "conflict",
            "ownership_mismatch",
            f"operation {native} no longer carries this mutation's markers",
            native_id=native,
            mutation_id=row.mutation_id,
            delta={"attributes": dict(attrs)},
            notes=notes,
        )
    observed = observed_operation(rec, names)
    manual = edit_delta(row.verified, observed)
    if manual:
        if not o.authorized:
            return _outcome(
                o,
                "conflict",
                "manual_edit",
                "the owned operation was edited in Fusion; the edit is preserved. "
                "To change specific parameters anyway, preview again with "
                "preview.edit(pass, name=value) and apply that preview",
                native_id=native,
                mutation_id=row.mutation_id,
                delta=manual,
                notes=notes,
            )
        return _authorized_edit(run, row, o, native, stored, manual, notes)
    # A last edit that was refused or read back differently is written again.
    pending = last_edit(row.verified)
    retry = _dict(pending.get("expected")) if pending is not None else {}
    if row.proposal_sha256 == o.digest() and not retry:
        return _outcome(
            o,
            "already_applied",
            "already_applied",
            "the operation exists as proposed; nothing was written",
            native_id=native,
            mutation_id=row.mutation_id,
            notes=notes,
        )
    old = _dict(_dict(row.snapshot).get("proposal"))
    new = o.to_json()
    structural = _structural(old, new, o.unfitted_selection_sha256)
    if structural:
        return _outcome(
            o,
            "conflict",
            "proposal_changed",
            f"the new proposal changes {', '.join(structural)} of an owned "
            "operation; delete it in Fusion and job.release_missing(), or keep it",
            native_id=native,
            mutation_id=row.mutation_id,
            delta={k: [old.get(k), new.get(k)] for k in structural},
            notes=notes,
        )
    # The values last written (an edit since apply), else the first proposal's.
    before = _dict(_dict(row.verified).get("written")) or _dict(old.get("parameters"))
    changed = {
        p.name: p.value
        for p in o.parameters
        if before.get(p.name) != p.value or p.name in retry
    }
    if not changed:
        run.state.set_mutation_proposal(
            o.key, mutation_id=row.mutation_id, proposal_sha256=o.digest()
        )
        return _outcome(
            o,
            "already_applied",
            "already_applied",
            "the operation exists as proposed (its record was refreshed); nothing "
            "was written",
            native_id=native,
            mutation_id=row.mutation_id,
            notes=notes,
        )
    return _write_parameters(
        run, row, o, native, changed, stored, "updated", notes, keep={}
    )


def _write_parameters(
    run: _Run,
    row: MutationRow,
    o: ProposedOperation,
    native: int,
    values: Mapping[str, JSONValue],
    stored: Mapping[str, JSONValue],
    code: str,
    notes: Sequence[str],
    *,
    keep: Mapping[str, JSONValue],
) -> ApplyOutcome:
    """Write ``values`` with ``cam_edit_operation``, read back, and record the
    new baseline (manual edits in ``keep`` stay reported as manual).

    The operation stays ``applied`` whatever the edit's outcome: a refused,
    unreadable or differently read-back edit is recorded as ``last_edit``
    (code, expected and observed values) and the baseline is what Fusion
    reads now, so the kit's own write is never reported as an edit made in
    Fusion. The proposal is not recorded as applied, so the next apply tries
    the edit again."""
    key = o.key
    names = sorted({*_dict(stored.get("parameters")), *values})
    expected: dict[str, JSONValue] = {n: expression(v) for n, v in values.items()}
    try:
        if values:
            run.host.call(
                "cam_edit_operation",
                {"operation": o.address, "parameters": expected},
                document=run.ctx.document,
            )
    except FusionError as e:
        return _edit_unverified(run, row, o, native, expected, e, notes)
    try:
        rec = _read(run, native, names)
    except FusionError as e:
        return _edit_unverified(run, row, o, native, expected, e, notes)
    if rec is None:
        missing = FusionError(
            "readback_missing", f"operation {native} could not be read back"
        )
        return _edit_unverified(run, row, o, native, expected, missing, notes)
    observed = observed_operation(rec, names)
    got = _dict(observed.get("parameters"))
    wrong: dict[str, JSONValue] = {
        n: [want, got.get(n)]
        for n, want in expected.items()
        if isinstance(want, str) and not same_value(want, got.get(n))
    }
    baseline = dict(observed)
    params = _dict(baseline.get("parameters"))
    for k, pair in keep.items():
        if isinstance(pair, list) and len(pair) == 2:
            if k.startswith("parameters."):
                params[k.removeprefix("parameters.")] = pair[0]
            else:
                baseline[k] = pair[0]
    baseline["parameters"] = params
    if wrong:
        baseline["last_edit"] = {
            "code": "readback_mismatch",
            "message": "the written parameters read back differently",
            "expected": expected,
            "observed": {n: got.get(n) for n in expected},
        }
        run.state.update_mutation(
            key, mutation_id=row.mutation_id, state="applied", verified=baseline
        )
        return _outcome(
            o,
            "failed",
            "readback_mismatch",
            "the written parameters read back differently; the operation stays "
            "applied with the values Fusion holds (recorded as the kit's own "
            "write, not an edit made in Fusion); nothing was deleted and the next "
            "apply tries the edit again",
            native_id=native,
            mutation_id=row.mutation_id,
            landed=("parameters",),
            delta=wrong,
            notes=notes,
        )
    baseline["written"] = {p.name: p.value for p in o.parameters}
    run.state.set_mutation_proposal(
        key, mutation_id=row.mutation_id, proposal_sha256=o.digest()
    )
    run.state.update_mutation(
        key, mutation_id=row.mutation_id, state="applied", verified=baseline
    )
    kept = sorted(keep)
    return _outcome(
        o,
        "applied",
        code,
        f"wrote {', '.join(values) or 'nothing'} and verified it"
        + (f"; kept the edits made in Fusion ({', '.join(kept)})" if kept else ""),
        native_id=native,
        mutation_id=row.mutation_id,
        landed=("parameters",),
        delta={
            **{f"parameters.{n}": [None, expression(v)] for n, v in values.items()},
            "preserved_manual_edits": list(kept),
        },
        notes=notes,
    )


def _edit_unverified(
    run: _Run,
    row: MutationRow,
    o: ProposedOperation,
    native: int,
    expected: Mapping[str, JSONValue],
    e: FusionError,
    notes: Sequence[str],
) -> ApplyOutcome:
    """A parameter edit Fusion refused, or whose result could not be read: the
    operation stays ``applied`` with its recorded baseline and the attempt as
    ``last_edit``. Never a reason to delete the operation."""
    uncertain = e.code in reconcile.UNCERTAIN_CODES or e.code == "readback_missing"
    verified = {
        **_dict(row.verified),
        "last_edit": {
            "code": e.code,
            "message": e.message,
            "expected": dict(expected),
            "observed": None,
        },
    }
    run.state.update_mutation(
        o.key,
        mutation_id=row.mutation_id,
        state="applied",
        verified=verified,
    )
    then = (
        "whether the edit landed is unknown; the next apply reads it back and "
        "tries it again if needed"
        if uncertain
        else "Fusion kept its values; the next apply tries the edit again"
    )
    return _outcome(
        o,
        "indeterminate" if uncertain else "failed",
        e.code,
        f"{e.message} (the operation stays applied as recorded and nothing was "
        f"deleted; {then})",
        native_id=native,
        mutation_id=row.mutation_id,
        delta={f"parameters.{n}": [v, None] for n, v in expected.items()},
        notes=notes,
    )


def _authorized_edit(
    run: _Run,
    row: MutationRow,
    o: ProposedOperation,
    native: int,
    stored: Mapping[str, JSONValue],
    manual: Mapping[str, JSONValue],
    notes: Sequence[str],
) -> ApplyOutcome:
    """Write only the parameters a preview explicitly overrides on an owned
    operation edited in Fusion; every other manual edit is kept."""
    values = {p.name: p.value for p in o.parameters if p.name in o.authorized}
    written = {f"parameters.{n}" for n in values}
    if row.proposal_sha256 == o.digest() and not written & set(manual):
        return _outcome(
            o,
            "already_applied",
            "already_applied",
            "the authorized edit is in place; the other edits made in Fusion are "
            f"kept ({', '.join(sorted(manual))}); nothing was written",
            native_id=native,
            mutation_id=row.mutation_id,
            delta=manual,
            notes=notes,
        )
    keep = {k: v for k, v in manual.items() if k not in written}
    return _write_parameters(
        run, row, o, native, values, stored, "authorized_edit", notes, keep=keep
    )


__all__ = [
    "ApplyOutcome",
    "ApplyResult",
    "Host",
    "OnExisting",
    "Outcome",
    "apply_proposals",
    "expected_operation",
    "expression",
    "machine_notes",
    "observed_setup",
    "setup_delta",
]
