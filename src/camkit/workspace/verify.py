"""Verify kit-owned operations and generate the applied scope.

``verify`` only reads. For each applied mutation it reads the native operation
back and reports the delta against the values last verified at apply, and the
path state, separately: ``valid``, ``empty``, ``stale`` (out of date),
``invalid`` (error or non-finite motion), ``no_toolpath``, ``suppressed``,
``generating``, ``unreadable`` and ``missing``, with warnings as an overlay.
Objects carrying this workspace's markers that no record owns (a copy of an
owned operation) are listed as unowned copies.

``generate_and_verify(applied)`` generates only the applied operations. Each
launch returns a host generation handle; progress is polled from Python with a
bounded timeout (the host thread is never held). The handle is recorded in the
workspace before polling, so after a timeout the next call reads that handle
before launching again. Terminal results come from the operations' read-back.

A valid, nonempty path establishes that Fusion generated a toolpath, and only
that: it is not a simulation, a collision or fixture check, or a programmer's
review. An empty path is not a success.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

from camkit._json import JSONValue
from camkit.engine import Records
from camkit.errors import FusionError, InvalidInput
from camkit.fusion.exec import ToolpathStats, toolpath_stats
from camkit.ids import ActionId, NativeOperationId, WorkspaceId

from . import reconcile
from ._readback import edit_delta, last_edit, observed_operation, stored_operation
from .apply import ApplyOutcome, ApplyResult, Host, machine_notes
from .passes import MAPPING_VERSION, NOTE_SUFFIX
from .preview import (
    STOCK_AWARE,
    InvalidatedBinding,
    ProposedOperation,
    SetupProposal,
)
from .state import MutationKey, MutationRow, WorkspaceState

type PathState = Literal[
    "valid",
    "empty",
    "stale",
    "invalid",
    "no_toolpath",
    "suppressed",
    "generating",
    "unreadable",
    "missing",
]
PATH_STATES: tuple[PathState, ...] = (
    "valid",
    "empty",
    "stale",
    "invalid",
    "no_toolpath",
    "suppressed",
    "generating",
    "unreadable",
    "missing",
)

GENERATION_ONLY = (
    "A valid, nonempty path establishes generation only; simulation, fixturing "
    "and programmer review are separate evidence."
)


def classify(state: Mapping[str, JSONValue]) -> PathState:
    """The path state of an operation from its read-back state facts.

    Mirrors upstream ``op_primary_state`` and ``is_empty_toolpath``
    (``operation_state``: 0 valid, 1 invalid/out of date, 2 suppressed,
    3 no toolpath).
    """
    if state.get("is_suppressed") is True:
        return "suppressed"
    if state.get("has_error") is True:
        return "invalid"
    op_state = state.get("operation_state")
    has_path = state.get("has_toolpath")
    if state.get("is_generating") is True and not (op_state == 0 and has_path is True):
        return "generating"
    if op_state == 2:
        return "suppressed"
    if op_state == 3:
        return "no_toolpath"
    if op_state == 1:
        return "stale"
    if op_state != 0:
        return "unreadable"
    if state.get("nonfinite_toolpath") is True:
        return "invalid"
    if state.get("is_toolpath_valid") is not True:
        return "stale"
    if has_path is False:
        return "empty"
    if has_path is True and state.get("machining_time") == 0.0:
        return "empty"
    if has_path is not True:
        return "unreadable"
    return "valid"


@dataclass(frozen=True, slots=True)
class OperationCheck:
    """One owned operation as read now. ``delta`` is against the values last
    verified at apply (``{field: [stored, observed]}``). ``action_id`` is the
    plan action it was last matched to."""

    pass_key: str
    action_id: ActionId
    native_id: NativeOperationId | None
    name: str
    state: PathState
    warnings: bool = False
    machining_time_s: float | None = None
    delta: Mapping[str, JSONValue] = field(
        default_factory=lambda: MappingProxyType({}), repr=False
    )
    message: str = ""
    key: MutationKey | None = field(default=None, repr=False)
    """The record, for ``job.reconcile(check.key, release=True)``."""
    last_edit: Mapping[str, JSONValue] | None = field(default=None, repr=False)
    """The kit's last parameter edit that Fusion refused, or that could not be
    read or read back differently: ``code``, ``message``, ``expected`` and
    ``observed`` values. The operation itself stays applied."""

    @property
    def edited(self) -> bool:
        return bool(self.delta) and self.state != "missing"

    def line(self) -> str:
        warn = " +warnings" if self.warnings else ""
        delta = f" delta={sorted(self.delta)}" if self.delta else ""
        t = "" if self.machining_time_s is None else f" {self.machining_time_s:.3g} s"
        msg = f": {self.message}" if self.message else ""
        edit = ""
        if self.last_edit is not None:
            e = self.last_edit
            edit = (
                f"; last kit edit {e.get('code')}: expected {e.get('expected')}, "
                f"observed {e.get('observed')}"
            )
        return (
            f"{self.name!r} id={self.native_id} {self.state}{warn}{t}{delta}{msg}{edit}"
        )


class OperationChecks(Records[str, OperationCheck]):
    """Checked operations by pass key, with a state tally."""

    def __init__(self, items: Iterable[OperationCheck]) -> None:
        super().__init__(items, key=lambda c: c.pass_key, label="operation check")

    def with_state(self, state: PathState) -> tuple[OperationCheck, ...]:
        return tuple(c for c in self if c.state == state)

    def tally(self) -> dict[str, int]:
        out: dict[str, int] = {s: len(self.with_state(s)) for s in PATH_STATES}
        out["warnings"] = sum(1 for c in self if c.warnings)
        out["edited"] = sum(1 for c in self if c.edited)
        out["edit_not_applied"] = sum(1 for c in self if c.last_edit is not None)
        return {k: v for k, v in out.items() if v}


@dataclass(frozen=True, slots=True)
class Copy:
    """An object carrying this workspace's markers that no record owns."""

    native_id: NativeOperationId
    name: str
    kind: str
    logical_id: str | None

    def line(self) -> str:
        return f"{self.kind} {self.native_id} {self.name!r} copies {self.logical_id}"


class VerifyReport:
    """What ``verify`` observed; nothing was written."""

    __slots__ = ("checks", "copies", "foreign", "invalidated", "notes")

    def __init__(
        self,
        checks: Iterable[OperationCheck],
        copies: Iterable[Copy],
        invalidated: Iterable[InvalidatedBinding] = (),
        notes: Iterable[str] = (),
        foreign: Iterable[reconcile.ForeignOperation] = (),
    ):
        self.checks = OperationChecks(checks)
        self.copies = tuple(copies)
        self.invalidated = tuple(invalidated)
        self.notes = tuple(notes)
        self.foreign = tuple(foreign)
        """Operations marked by another workspace (copied with the design):
        unowned here, with the faces they share with this workspace's ones."""
        """Readiness notes, e.g. a setup with no machine is not ready to post."""

    @property
    def missing(self) -> tuple[OperationCheck, ...]:
        """Owned operations whose native object is gone."""
        return self.checks.with_state("missing")

    def __len__(self) -> int:
        return len(self.checks)

    def __iter__(self) -> Iterator[OperationCheck]:
        return iter(self.checks)

    @property
    def edited(self) -> tuple[OperationCheck, ...]:
        return tuple(c for c in self.checks if c.edited)

    def summary(self, limit: int = 10) -> str:
        tally = ", ".join(f"{k}={v}" for k, v in self.checks.tally().items())
        lines = [f"Verified {len(self)} owned operation(s): {tally or 'none'}"]
        lines += ["  " + c.line() for c in list(self.checks)[: max(0, limit)]]
        if len(self.checks) > limit:
            lines.append(f"  ... {len(self.checks) - limit} more")
        lines += ["  unowned copy " + c.line() for c in self.copies[:limit]]
        warning = reconcile.foreign_warning(self.foreign)
        if warning is not None:
            lines.append("  warning: " + warning)
            lines += ["    " + f.line() for f in self.foreign[:limit]]
        lines += [f"  invalidated {b.line()}" for b in self.invalidated[:limit]]
        if self.missing:
            lines.append(
                "  missing operations are not recreated until released: "
                "job.release_missing() or job.reconcile(check.key, release=True)"
            )
        lines += ["  " + n for n in self.notes]
        return "\n".join(lines)


def _dict(v: JSONValue) -> dict[str, JSONValue]:
    return dict(v) if isinstance(v, dict) else {}


def _time(state: Mapping[str, JSONValue]) -> float | None:
    t = state.get("machining_time")
    return float(t) if isinstance(t, int | float) and not isinstance(t, bool) else None


def _check_rows(
    host: Host, rows: Sequence[MutationRow], workspace_id: WorkspaceId
) -> list[OperationCheck]:
    ids = [r.native_ids[0] for r in rows if r.native_ids]
    found = {op.operation_id: op for op in host.operations(ids)} if ids else {}
    out: list[OperationCheck] = []
    for row in rows:
        stored = stored_operation(row.verified)
        name = str(stored.get("name", ""))
        aid = ActionId(row.action_id)
        pk = row.key.pass_key
        if not row.native_ids:
            out.append(
                OperationCheck(
                    pk, aid, None, name, "missing", message="no native id", key=row.key
                )
            )
            continue
        native = NativeOperationId(row.native_ids[0])
        rec = found.get(native)
        if rec is None:
            out.append(
                OperationCheck(
                    pk,
                    aid,
                    native,
                    name,
                    "missing",
                    delta=MappingProxyType({"native_id": [int(native), None]}),
                    message=f"operation {native} is not in the document (Fusion "
                    "closed without saving, or an older version was reopened); "
                    "nothing is recreated until the record is released",
                    key=row.key,
                )
            )
            continue
        names = list(_dict(stored.get("parameters")).keys())
        if names:
            full = host.operations([native], names)
            rec = next((op for op in full if op.operation_id == native), rec)
        observed = observed_operation(rec, names)
        delta = edit_delta(row.verified, observed)
        attrs = rec.attributes
        if not (
            reconcile.is_ours(attrs, workspace_id)
            and attrs.get("mutation_id") == row.mutation_id
        ):
            delta["attributes"] = [
                {"workspace_id": workspace_id, "mutation_id": row.mutation_id},
                dict(attrs),
            ]
        out.append(
            OperationCheck(
                pk,
                aid,
                native,
                rec.name,
                classify(rec.state),
                warnings=rec.state.get("has_warning") is True,
                machining_time_s=_time(rec.state),
                delta=MappingProxyType(delta),
                key=row.key,
                last_edit=last_edit(row.verified),
            )
        )
    return out


def _invalidated(
    host: Host, state: WorkspaceState, rows: Sequence[MutationRow]
) -> list[InvalidatedBinding]:
    """Bindings of applied operations that no longer hold: the body or its
    placement changed since the bound capture, the library snapshot is no
    longer recorded, or the mapping rules changed."""
    if not rows:
        return []
    targets = {t.occurrence_path: t for t in host.context().targets}
    digests = {s.digest for s in state.library_snapshots()}
    out: list[InvalidatedBinding] = []
    for row in rows:
        bound = [
            b
            for b in state.bindings(plan_id=row.key.plan_id)
            if b.action_id == row.action_id
        ]
        same = [b for b in bound if b.capture_id == row.capture_id]
        if not bound:
            continue
        binding = (same or bound)[-1]
        reasons: list[str] = []
        if binding.mapping_version != MAPPING_VERSION:
            reasons.append(
                f"mapping rules {binding.mapping_version} are now {MAPPING_VERSION}"
            )
        if binding.library_sha256 and binding.library_sha256 not in digests:
            reasons.append("its library snapshot is no longer recorded")
        capture = state.capture(binding.capture_id)
        live = targets.get(capture.occurrence_path)
        if live is None:
            reasons.append(f"target {capture.occurrence_path or '<root>'!r} is gone")
        else:
            if live.body_revision != capture.body_revision:
                reasons.append(
                    f"body revision {capture.body_revision} is now {live.body_revision}"
                )
            rot, move = live.transform.max_difference(capture.placement)
            if rot > 1e-6 or move > 1e-4:
                reasons.append("the occurrence moved")
        if reasons:
            out.append(
                InvalidatedBinding(
                    ActionId(row.action_id), binding.binding_id, tuple(reasons)
                )
            )
    return out


def verify(
    host: Host,
    state: WorkspaceState,
    workspace_id: WorkspaceId,
    *,
    plan_id: str | None = None,
) -> VerifyReport:
    """Inspect every applied, kit-owned operation (no writes)."""
    rows = [
        r
        for r in state.mutations(workspace_id=workspace_id, plan_id=plan_id)
        if not r.key.is_setup and r.state == "applied"
    ]
    checks = _check_rows(host, rows, workspace_id)
    recorded = {
        (r.key.is_setup, n)
        for r in state.mutations(workspace_id=workspace_id)
        for n in r.native_ids
    }
    owned = list(host.find_owned())
    kit_notes = [
        n
        for n in owned
        if reconcile.is_ours(n.attributes, workspace_id)
        and n.attributes.get("logical_id", "").endswith(NOTE_SUFFIX)
    ]
    copies = [
        Copy(n.operation_id, n.name, n.kind, n.attributes.get("logical_id"))
        for n in owned
        if reconcile.is_ours(n.attributes, workspace_id)
        and n not in kit_notes
        and (n.kind == "setup", int(n.operation_id)) not in recorded
    ]
    setups = [
        n
        for r in state.mutations(workspace_id=workspace_id, plan_id=plan_id)
        if r.key.is_setup and r.state == "applied"
        for n in r.native_ids
    ]
    notes = machine_notes(
        host, setups, generated=any(c.state == "valid" for c in checks)
    )
    if kit_notes:
        notes = (
            *notes,
            f"{len(kit_notes)} kit note(s) in the CAM tree say why a pass has no "
            "operation: " + "; ".join(n.name for n in kit_notes[:10]),
        )
    foreign = reconcile.foreign_operations(host, workspace_id, [])
    return VerifyReport(checks, copies, _invalidated(host, state, rows), notes, foreign)


# --------------------------------------------------------------------------
# Generation


@dataclass(frozen=True, slots=True)
class GenerationResult:
    """One generated operation's terminal (or last observed) state, with
    Fusion's own warning and error text (a warning is not an error: a valid
    path with a warning is still generated)."""

    pass_key: str
    action_id: ActionId | None
    native_id: NativeOperationId
    name: str
    state: PathState | Literal["timeout"]
    handle: str | None
    warnings: bool = False
    machining_time_s: float | None = None
    message: str = ""
    warning: str | None = None
    error: str | None = None
    feed_distance_mm: float | None = None
    stock_cleared: bool = False
    """Empty, as a stock-aware rough on continued stock: most likely an
    earlier setup cleared it. Still not ``ok``; ``check_motion`` confirms."""
    toolpath_cut_mm: float | None = None
    """Toolpath's own cutting length for the pass, beside ``stock_cleared``."""

    @property
    def ok(self) -> bool:
        """A current, nonempty path exists (generation only)."""
        return self.state == "valid"

    def line(self) -> str:
        warn = " +warnings" if self.warnings else ""
        t = "" if self.machining_time_s is None else f" {self.machining_time_s:.3g} s"
        msg = f": {self.message}" if self.message else ""
        text = "".join(
            f" [{label}: {v.strip()}]"
            for label, v in (("warning", self.warning), ("error", self.error))
            if v
        )
        return f"{self.name!r} id={self.native_id} {self.state}{warn}{t}{text}{msg}"


class GenerationReport:
    """Results of ``generate_and_verify``; ``ok`` only if every path is valid
    and nonempty. See :data:`GENERATION_ONLY`."""

    __slots__ = ("notes", "results")

    def __init__(
        self, results: Iterable[GenerationResult], notes: Iterable[str] = ()
    ) -> None:
        self.results: Records[str, GenerationResult] = Records(
            results, key=lambda r: r.pass_key, label="generation result"
        )
        self.notes = tuple(notes)
        """Readiness notes, e.g. a setup with no machine is not ready to post."""

    def __len__(self) -> int:
        return len(self.results)

    def __iter__(self) -> Iterator[GenerationResult]:
        return iter(self.results)

    @property
    def ok(self) -> bool:
        return bool(self.results) and all(r.ok for r in self.results)

    @property
    def failures(self) -> tuple[GenerationResult, ...]:
        """Results that are not ``ok``, less the empty roughs on continued stock
        (``stock_cleared``): those are checked with ``check_motion``, not
        counted as translation failures."""
        return tuple(r for r in self.results if not r.ok and not r.stock_cleared)

    @property
    def warnings(self) -> tuple[GenerationResult, ...]:
        """Generated operations Fusion warned about (still generated)."""
        return tuple(r for r in self.results if r.warnings or r.warning)

    def summary(self, limit: int = 10) -> str:
        counts: dict[str, int] = {}
        for r in self.results:
            counts[r.state] = counts.get(r.state, 0) + 1
        tally = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        if self.warnings:
            tally += f", with warnings={len(self.warnings)}"
        lines = [f"Generated {len(self)} operation(s): {tally or 'none'}"]
        lines += ["  " + r.line() for r in list(self.results)[: max(0, limit)]]
        if len(self.results) > limit:
            lines.append(f"  ... {len(self.results) - limit} more")
        lines += ["  " + n for n in self.notes]
        lines.append("  " + GENERATION_ONLY)
        return "\n".join(lines)


def _claim_name(workspace_id: WorkspaceId, native: int) -> str:
    return f"generation/{workspace_id}/{native}"


def _handle_of(detail: str | None) -> str | None:
    if not detail:
        return None
    try:
        parsed = json.loads(detail)
    except ValueError:
        return None
    h = parsed.get("handle") if isinstance(parsed, dict) else None
    return h if isinstance(h, str) else None


def _completed(payload: JSONValue) -> bool | None:
    if isinstance(payload, dict):
        done = payload.get("completed")
        return done if isinstance(done, bool) else None
    return None


def _stats(host: Host, ids: list[int]) -> dict[int, ToolpathStats]:
    """The executor's toolpath statistics (warning and error text); empty
    when the add-in has none."""
    try:
        return {s.operation_id: s for s in toolpath_stats(host, ids)}
    except FusionError:
        return {}


DISAGREE_MM = 1.0
"""Toolpath cutting more than this where Fusion's continued stock left nothing:
the two stock models disagree."""


def _stock_cleared(
    setup: SetupProposal, proposal: ProposedOperation | None, state: PathState
) -> tuple[bool, str]:
    """Whether an empty path is a stock-aware rough on continued stock, and
    what to say about it."""
    if (
        state != "empty"
        or setup.stock != "continue"
        or proposal is None
        or proposal.kind not in STOCK_AWARE
    ):
        return False, ""
    note = (
        "empty on continued stock: most likely cleared by an earlier setup; "
        "check_motion confirms"
    )
    cut = proposal.toolpath_cut_mm
    if cut is not None:
        note += f"; Toolpath cuts {cut:.1f} mm here"
        if cut > DISAGREE_MM:
            note += ": Toolpath's and Fusion's stock disagree"
    return True, note


def generate_and_verify(
    host: Host,
    state: WorkspaceState,
    applied: ApplyResult,
    *,
    timeout_s: float = 600.0,
    poll_s: float = 1.0,
    owner: str = "camkit",
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> GenerationReport:
    """Generate the applied operations only and read their terminal results.

    Each launch (``cam_generate``) returns a handle on Fusion's generation
    future; ``cam_get_status`` follows it (``isGenerating`` is never polled).
    A launch is recorded before polling. A pending generation from an earlier
    call is polled first and not launched again.
    """
    targets = applied.applied
    if not targets:
        raise InvalidInput(
            "nothing_to_generate", "No operation of this apply exists as proposed."
        )
    ctx = applied.context
    live = host.context()
    if live.handle != ctx.document:
        raise FusionError(
            "stale_document",
            f"{live.document.name!r} is active, not {ctx.document_name!r}",
        )

    def address(o: ApplyOutcome) -> str:
        """Upstream addresses operations by name; a setup path keeps it unique."""
        return f"{ctx.setup.name} / {o.name}"

    handles: dict[str, str | None] = {}
    messages: dict[str, str] = {}
    for o in targets:
        assert o.native_id is not None
        name = _claim_name(ctx.workspace_id, o.native_id)
        claim = state.claim(name, owner=owner)[0]
        earlier = _handle_of(claim.detail)
        if claim.state == "claimed" and earlier is not None:
            handles[o.pass_key] = earlier
            messages[o.pass_key] = "resumed an earlier generation; "
            continue
        state.finish_claim(name, owner=claim.owner, state="abandoned")
        payload = host.call(
            "cam_generate",
            {"target": address(o), "skip_valid": False},
            document=ctx.document,
        )
        handle = payload.get("handle") if isinstance(payload, dict) else None
        handles[o.pass_key] = handle if isinstance(handle, str) else None
        state.claim(
            name,
            owner=owner,
            detail=json.dumps({"handle": handles[o.pass_key], "target": address(o)}),
        )
    pending = {k for k, h in handles.items() if h is not None}
    deadline = clock() + timeout_s
    names = {o.pass_key: address(o) for o in targets}
    while pending:
        for k in sorted(pending):
            done: bool | None
            try:
                done = _completed(
                    host.call(
                        "cam_get_status",
                        {"handle": handles[k], "include_operations": False},
                    )
                )
            except FusionError:
                # A finished handle is dropped by the host: read the live state.
                done = _completed(
                    host.call(
                        "cam_get_status",
                        {"target": names[k], "include_operations": False},
                    )
                )
            if done:
                pending.discard(k)
        if not pending or clock() >= deadline:
            break
        sleep(poll_s)
    ids = [int(o.native_id) for o in targets if o.native_id is not None]
    found = {op.operation_id: op for op in host.operations(ids)}
    stats = _stats(host, ids)
    results: list[GenerationResult] = []
    for o in targets:
        assert o.native_id is not None
        rec = found.get(o.native_id)
        st = stats.get(int(o.native_id))
        claim_name = _claim_name(ctx.workspace_id, o.native_id)
        if o.pass_key in pending:
            results.append(
                GenerationResult(
                    o.pass_key,
                    o.action_id,
                    o.native_id,
                    o.name,
                    "timeout",
                    handles[o.pass_key],
                    message="still generating; the next call polls this handle "
                    "before launching again",
                )
            )
            continue
        state_now: PathState = "missing" if rec is None else classify(rec.state)
        cleared, note = _stock_cleared(ctx.setup, o.proposal, state_now)
        results.append(
            GenerationResult(
                o.pass_key,
                o.action_id,
                o.native_id,
                o.name,
                state_now,
                handles[o.pass_key],
                warnings=(rec is not None and rec.state.get("has_warning") is True)
                or bool(st is not None and st.warning),
                machining_time_s=None if rec is None else _time(rec.state),
                message=messages.get(o.pass_key, "")
                + (
                    note
                    or ("empty path: not a success" if state_now == "empty" else "")
                ),
                warning=None if st is None else st.warning,
                error=None if st is None else st.error,
                feed_distance_mm=None if st is None else st.feed_distance_mm,
                stock_cleared=cleared,
                toolpath_cut_mm=None
                if not cleared or o.proposal is None
                else o.proposal.toolpath_cut_mm,
            )
        )
        claim = state.claim(claim_name, owner=owner)[0]
        state.finish_claim(claim_name, owner=claim.owner, state="done")
    setup_ids = [] if applied.setup.native_id is None else [applied.setup.native_id]
    notes = machine_notes(host, setup_ids, generated=any(r.ok for r in results))
    return GenerationReport(results, notes)


__all__ = [
    "GENERATION_ONLY",
    "PATH_STATES",
    "Copy",
    "GenerationReport",
    "GenerationResult",
    "OperationCheck",
    "OperationChecks",
    "PathState",
    "VerifyReport",
    "classify",
    "generate_and_verify",
    "verify",
]
