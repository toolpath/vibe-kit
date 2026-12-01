"""Resolve unfinished native edits from native evidence, never by blind retry.

A mutation is persisted ``pending`` before anything is sent. After a timeout,
crash or restart it is resolved from the native markers (workspace id and
mutation id attributes), the recorded native id, the expected name and the
read-back:

- ``resume``: the native object is known (its id was recorded, or it carries
  this mutation's markers). The remaining steps are idempotent and continue
  on that object; a read-back that already matches confirms it.
- ``not_executed``: nothing was created (no recorded id, no marked object and
  no object with the expected name), or the recorded object no longer exists.
  The edit starts again from its first step.
- ``candidates``: an unmarked object with the expected name exists but its id
  was never recorded (a crash between native creation and stamping), or the
  host's listing could not establish anything. Candidates come from the
  host's id-bearing CAM tree listing (``kit_operation_list``), so each one
  carries its native id, path and evidence against the stored proposal
  (setup, strategy, tool, parameters, creation order). They are
  surfaced for explicit reconciliation (:func:`adopt` by id, checked with
  :func:`adoptable`, or :func:`release`); they never trigger a retry.
- ``conflict``: the recorded id now holds another workspace's or another
  mutation's object, or was renamed. Markers copied from another workspace (a
  copied design carries the original's attributes) are pre-existing, unowned
  content.
- ``stale_document``: another document is active; nothing was read.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal, Protocol

from camkit._json import JSONValue
from camkit.errors import FusionError, InvalidInput
from camkit.fusion.client import read_operation_list, read_setup
from camkit.fusion.records import (
    CamNode,
    CamTree,
    DocumentContext,
    OperationList,
    OwnedList,
    OwnedNode,
)
from camkit.ids import DocumentHandle, NativeOperationId, WorkspaceId

from .state import MutationKey, MutationRow, WorkspaceState

type NodeKind = Literal["setup", "operation"]
type ResolutionKind = Literal[
    "resume", "not_executed", "candidates", "conflict", "stale_document"
]

UNCERTAIN_CODES = frozenset({"host_timeout", "fusion_unavailable"})
"""Host failures after which a write may or may not have happened."""

MATCH_MM = 0.01
"""Point match tolerance for setup evidence, mm."""
MATCH_DEG = 0.1
"""Axis match tolerance for setup evidence, degrees."""


class ReconcileHost(Protocol):
    """The host reads reconciliation needs (``camkit.fusion.Fusion`` has them).

    The CAM tree listing and setup reads go through ``call``
    (``kit_operation_list``, ``kit_setup_read``)."""

    def context(self, *, max_targets: int = 200) -> DocumentContext: ...

    def operations(
        self,
        operation_ids: Sequence[int],
        parameter_names: Sequence[str] = (),
        *,
        all_parameters: bool = False,
    ) -> OperationList: ...

    def find_owned(self) -> OwnedList: ...

    def call(
        self,
        tool: str,
        arguments: Mapping[str, JSONValue] | None = None,
        *,
        document: DocumentHandle | str | None = None,
        timeout_s: float | None = None,
    ) -> JSONValue: ...


def _empty() -> Mapping[str, JSONValue]:
    return MappingProxyType({})


@dataclass(frozen=True, slots=True)
class Candidate:
    """A native object that may be the result of an unfinished edit.

    ``evidence`` compares it with the stored proposal; each entry has a
    ``match`` flag (``creation_order`` instead ranks same-named candidates by
    native id, which grows as Fusion creates objects)."""

    name: str
    setup_name: str | None
    operation_id: NativeOperationId | None
    marked: bool
    reason: str
    path: str = ""
    setup_id: NativeOperationId | None = None
    evidence: Mapping[str, JSONValue] = field(default_factory=_empty, repr=False)

    @property
    def matches(self) -> tuple[str, ...]:
        """Evidence entries that agree with the stored proposal."""
        return tuple(
            k
            for k, v in self.evidence.items()
            if isinstance(v, dict) and v.get("match") is True
        )

    @property
    def mismatches(self) -> tuple[str, ...]:
        return tuple(
            k
            for k, v in self.evidence.items()
            if isinstance(v, dict) and v.get("match") is False
        )

    def line(self) -> str:
        where = f" in {self.setup_name!r}" if self.setup_name else ""
        oid = "?" if self.operation_id is None else str(self.operation_id)
        checks = ""
        if self.evidence:
            checks = f" matches={','.join(self.matches) or '-'}"
            if self.mismatches:
                checks += f" differs={','.join(self.mismatches)}"
        return f"{self.name!r}{where} id={oid} ({self.reason}){checks}"

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "name": self.name,
            "setup_name": self.setup_name,
            "operation_id": None
            if self.operation_id is None
            else int(self.operation_id),
            "marked": self.marked,
            "reason": self.reason,
            "path": self.path,
            "setup_id": None if self.setup_id is None else int(self.setup_id),
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True, slots=True)
class Resolution:
    kind: ResolutionKind
    message: str
    native_id: NativeOperationId | None = None
    marked: bool = False
    candidates: tuple[Candidate, ...] = ()
    evidence: Mapping[str, JSONValue] = field(default_factory=_empty)


def is_ours(attributes: Mapping[str, str], workspace_id: WorkspaceId) -> bool:
    return attributes.get("workspace_id") == workspace_id


@dataclass(frozen=True, slots=True)
class ForeignOperation:
    """An operation carrying another workspace's kit markers, typically copied
    with the design (Save As). It is pre-existing and unowned here; ``overlaps``
    names this workspace's operations (or proposals) on the same faces."""

    native_id: NativeOperationId
    name: str
    setup_name: str | None
    workspace_id: str
    strategy: str | None
    tool_sha256: str | None
    faces: tuple[tuple[str, str, int], ...]
    overlaps: tuple[str, ...]

    def line(self) -> str:
        where = f"{self.setup_name} / " if self.setup_name else ""
        faces = ",".join(str(f[2]) for f in self.faces) or "none"
        hits = "; ".join(self.overlaps) or "no overlap with this workspace"
        return (
            f"operation {self.native_id} {where}{self.name!r} ({self.strategy}, "
            f"workspace {self.workspace_id[:8]}, faces {faces}): {hits}"
        )


FOREIGN_WARNING = (
    "{n} operation(s) in this document carry another workspace's markers{same}; "
    "they are treated as unowned; review for duplicates"
)


def foreign_warning(found: Sequence[ForeignOperation]) -> str | None:
    """The one-line warning for ``found`` (None when there is none)."""
    if not found:
        return None
    same = (
        " and drill/cut the same bound geometry"
        if any(f.overlaps for f in found)
        else ""
    )
    return FOREIGN_WARNING.format(n=len(found), same=same)


type FaceKey = tuple[str, str, int]
type OwnGeometry = tuple[str, str | None, frozenset[FaceKey]]
"""(label, tool entry sha256, faces) of one operation or proposal of this
workspace."""


class OwnedReader(Protocol):
    """The two reads :func:`foreign_operations` makes."""

    def operations(
        self,
        operation_ids: Sequence[int],
        parameter_names: Sequence[str] = (),
        *,
        all_parameters: bool = False,
    ) -> OperationList: ...

    def find_owned(self) -> OwnedList: ...


def foreign_operations(
    host: OwnedReader, workspace_id: WorkspaceId, ours: Sequence[OwnGeometry]
) -> tuple[ForeignOperation, ...]:
    """Operations marked by another workspace, with overlap evidence against
    ``ours`` (shared faces, and whether the tool is the same). Read only."""
    nodes = [
        n
        for n in host.find_owned()
        if n.kind == "operation"
        and n.attributes.get("workspace_id")
        and not is_ours(n.attributes, workspace_id)
    ]
    if not nodes:
        return ()
    recs = {
        op.operation_id: op for op in host.operations([n.operation_id for n in nodes])
    }
    out: list[ForeignOperation] = []
    for n in nodes:
        rec = recs.get(n.operation_id)
        faces = (
            frozenset(
                (f.occurrence_path, f.body_revision, f.face_index)
                for f in rec.selected_faces
                if f.face_index is not None
            )
            if rec is not None
            else frozenset()
        )
        sha = None if rec is None or rec.tool is None else rec.tool.json_sha256
        overlaps: list[str] = []
        for label, tool, own in ours:
            shared = sorted(faces & own, key=lambda k: k[2])
            if shared:
                same = ", same tool" if sha is not None and sha == tool else ""
                idx = ",".join(str(k[2]) for k in shared)
                overlaps.append(f"{label}: faces {idx}{same}")
        out.append(
            ForeignOperation(
                n.operation_id,
                n.name,
                n.setup_name,
                n.attributes.get("workspace_id", ""),
                None if rec is None else rec.strategy,
                sha,
                tuple(sorted(faces, key=lambda k: k[2])),
                tuple(overlaps),
            )
        )
    return tuple(out)


def listing(host: ReconcileHost, document: DocumentHandle) -> CamTree | None:
    """The document's CAM tree with native ids; None when it cannot be read
    whole (another document, a tree that changed while listed, a host error)."""
    try:
        return read_operation_list(host, document=document)
    except FusionError:
        return None


# --------------------------------------------------------------------------
# The stored proposal (the mutation's pre-write snapshot)


def _snap(row: MutationRow) -> Mapping[str, JSONValue]:
    return row.snapshot if isinstance(row.snapshot, dict) else {}


def _sub(value: JSONValue) -> Mapping[str, JSONValue]:
    return value if isinstance(value, dict) else {}


def _int(value: JSONValue) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def expected_name(row: MutationRow, kind: NodeKind) -> str | None:
    """The native name the stored proposal gave the object."""
    snap = _snap(row)
    name = snap.get("expected_name") if kind == "operation" else None
    if kind == "setup":
        name = _sub(snap.get("setup")).get("name")
    return name if isinstance(name, str) else None


def _check(expected: JSONValue, observed: JSONValue) -> dict[str, JSONValue]:
    return {"expected": expected, "observed": observed, "match": expected == observed}


def _operation_evidence(
    host: ReconcileHost,
    row: MutationRow,
    nodes: Sequence[CamNode],
    tree: CamTree,
) -> dict[int, dict[str, JSONValue]]:
    """Per candidate id: setup, strategy, tool and parameters against the
    stored proposal, and its creation order among the candidates."""
    snap = _snap(row)
    proposal = _sub(snap.get("proposal"))
    tool = _sub(proposal.get("tool"))
    wanted = _sub(proposal.get("parameters"))
    try:
        read = host.operations([int(n.operation_id) for n in nodes], list(wanted))
    except FusionError:
        read = None
    ranked = sorted(n.operation_id for n in nodes)
    out: dict[int, dict[str, JSONValue]] = {}
    for node in nodes:
        oid = int(node.operation_id)
        siblings = [int(n.operation_id) for n in tree.operations(node.setup_id)]
        observed_tool = node.tool
        evidence: dict[str, JSONValue] = {
            "setup": _check(
                _int(snap.get("setup_id")),
                None if node.setup_id is None else int(node.setup_id),
            ),
            "strategy": _check(proposal.get("strategy"), node.strategy),
            "tool": {
                "expected_guid": tool.get("guid"),
                "observed_guid": None if observed_tool is None else observed_tool.guid,
                "match": observed_tool is not None
                and observed_tool.guid is not None
                and observed_tool.guid == tool.get("guid"),
            },
            "creation_order": {
                "rank": ranked.index(node.operation_id),
                "of": len(ranked),
                "after_setup": node.setup_id is not None and oid > int(node.setup_id),
                "newest_in_setup": bool(siblings) and oid == max(siblings),
            },
        }
        rec = (
            None
            if read is None
            else next((r for r in read if r.operation_id == oid), None)
        )
        if rec is None:
            evidence["parameters"] = {"read": False, "match": False}
        else:
            same: list[JSONValue] = []
            differ: list[JSONValue] = []
            for name, value in wanted.items():
                got = rec.parameters.get(name)
                observed = None if got is None else got.expression
                want = (
                    ("true" if value else "false")
                    if isinstance(value, bool)
                    else str(value)
                )
                ok = observed is not None and (
                    observed.replace(" ", "") == want.replace(" ", "")
                )
                (same if ok else differ).append(name)
            evidence["parameters"] = {
                "matching": list(same),
                "differing": list(differ),
                "match": not differ,
            }
        out[oid] = evidence
    return out


def _close(a: Sequence[float], b: JSONValue, tol: float) -> bool:
    if not isinstance(b, list) or len(b) != 3:
        return False
    return all(
        isinstance(y, int | float) and abs(x - float(y)) <= tol
        for x, y in zip(a, b, strict=True)
    )


def _angle_ok(a: Sequence[float], b: JSONValue) -> bool:
    if not isinstance(b, list) or len(b) != 3:
        return False
    if not all(isinstance(y, int | float) for y in b):
        return False
    bb = [float(y) for y in b if isinstance(y, int | float)]
    n = math.hypot(*a) * math.hypot(*bb)
    if n == 0:
        return False
    cos = sum(x * y for x, y in zip(a, bb, strict=True)) / n
    return math.degrees(math.acos(max(-1.0, min(1.0, cos)))) <= MATCH_DEG


def _setup_evidence(
    host: ReconcileHost, row: MutationRow, nodes: Sequence[CamNode]
) -> dict[int, dict[str, JSONValue]]:
    """Per candidate setup id: WCS, stock and model against the stored
    proposal (``kit_setup_read``), and creation order."""
    want = _sub(_snap(row).get("setup"))
    wcs = _sub(want.get("wcs"))
    ranked = sorted(n.operation_id for n in nodes)
    out: dict[int, dict[str, JSONValue]] = {}
    for node in nodes:
        oid = int(node.operation_id)
        evidence: dict[str, JSONValue] = {
            "creation_order": {
                "rank": ranked.index(node.operation_id),
                "of": len(ranked),
            }
        }
        try:
            rec = read_setup(host, oid)
        except FusionError:
            rec = None
        if rec is None:
            evidence["wcs"] = {"read": False, "match": False}
        else:
            evidence["wcs"] = {
                "match": _close(
                    rec.wcs_origin.as_tuple(), wcs.get("origin_mm"), MATCH_MM
                )
                and _angle_ok(rec.wcs_x_axis.as_tuple(), wcs.get("x_axis"))
                and _angle_ok(rec.wcs_z_axis.as_tuple(), wcs.get("z_axis"))
            }
            evidence["stock"] = {
                "match": rec.stock_wcs_lower is not None
                and rec.stock_wcs_upper is not None
            }
            target = want.get("target")
            models: list[JSONValue] = [
                [m.occurrence_path, m.body_name, m.body_revision] for m in rec.models
            ]
            evidence["models"] = {
                "expected": [target] if isinstance(target, list) else None,
                "observed": models,
                "match": isinstance(target, list) and models == [target],
            }
        out[oid] = evidence
    return out


def _candidates(
    host: ReconcileHost,
    row: MutationRow,
    tree: CamTree,
    *,
    kind: NodeKind,
    name: str,
    setup_name: str | None,
) -> tuple[Candidate, ...]:
    """Unmarked nodes of ``kind`` named ``name``; operations only in the
    setup the proposal targeted (by id when the snapshot recorded it)."""
    setup_id = _int(_snap(row).get("setup_id")) if kind == "operation" else None

    def in_scope(n: CamNode) -> bool:
        if kind == "setup":
            return True
        if setup_id is not None:
            return n.setup_id == setup_id
        return setup_name is None or n.setup_name == setup_name

    nodes = [n for n in tree.named(name, kind=kind) if not n.marked and in_scope(n)]
    if not nodes:
        return ()
    evidence = (
        _operation_evidence(host, row, nodes, tree)
        if kind == "operation"
        else _setup_evidence(host, row, nodes)
    )
    return tuple(
        Candidate(
            n.name,
            n.setup_name,
            n.operation_id,
            False,
            "expected name, no markers",
            path=n.path,
            setup_id=n.setup_id,
            evidence=MappingProxyType(evidence[int(n.operation_id)]),
        )
        for n in sorted(nodes, key=lambda n: n.operation_id)
    )


def resolve(
    host: ReconcileHost,
    row: MutationRow,
    *,
    kind: NodeKind,
    expected_name: str,
    setup_name: str | None,
    workspace_id: WorkspaceId,
    document: DocumentHandle,
    owned: OwnedList | None = None,
) -> Resolution:
    """Resolve one ``pending`` or ``indeterminate`` mutation (no writes)."""
    live = host.context()
    if live.handle != document:
        return Resolution(
            "stale_document",
            f"{live.document.name!r} is active, not the previewed document",
            evidence={"observed": live.document.name, "handle": live.handle},
        )
    owned = owned if owned is not None else host.find_owned()
    mine = [
        n
        for n in owned
        if n.kind == kind
        and is_ours(n.attributes, workspace_id)
        and n.attributes.get("mutation_id") == row.mutation_id
    ]
    if row.native_ids:
        native = NativeOperationId(row.native_ids[0])
        return _known(
            host, row, native, kind, expected_name, workspace_id, owned, document
        )
    if len(mine) == 1:
        return Resolution(
            "resume",
            "found the object stamped with this mutation's markers",
            mine[0].operation_id,
            marked=True,
        )
    if len(mine) > 1:
        return Resolution(
            "candidates",
            f"{len(mine)} objects carry this mutation's markers",
            candidates=tuple(
                _owned_candidate(n, "same mutation markers") for n in mine
            ),
        )
    tree = listing(host, document)
    if tree is None:
        return Resolution(
            "candidates",
            "the host listing could not establish whether the edit ran",
        )
    found = _candidates(
        host, row, tree, kind=kind, name=expected_name, setup_name=setup_name
    )
    if found:
        ids = ", ".join(str(c.operation_id) for c in found)
        return Resolution(
            "candidates",
            f"{len(found)} unmarked object(s) named {expected_name!r} exist (ids "
            f"{ids}); the edit may have run without being stamped",
            candidates=found,
        )
    return Resolution("not_executed", "no native object of this edit exists")


def _owned_candidate(n: OwnedNode, reason: str) -> Candidate:
    return Candidate(n.name, n.setup_name, n.operation_id, True, reason)


def _known(
    host: ReconcileHost,
    row: MutationRow,
    native: NativeOperationId,
    kind: NodeKind,
    expected_name: str,
    workspace_id: WorkspaceId,
    owned: OwnedList,
    document: DocumentHandle,
) -> Resolution:
    if kind == "setup":
        nodes = [n for n in owned if n.kind == "setup" and n.operation_id == native]
        if nodes:
            attrs = nodes[0].attributes
            if is_ours(attrs, workspace_id) and attrs.get("mutation_id") == (
                row.mutation_id
            ):
                return Resolution(
                    "resume", "the recorded setup is stamped", native, True
                )
            return Resolution(
                "conflict",
                f"setup {native} carries other markers",
                native,
                candidates=(_owned_candidate(nodes[0], "other markers"),),
            )
        tree = listing(host, document)
        if tree is None:
            return Resolution(
                "candidates", "the host listing could not be read", native
            )
        node = next((n for n in tree.setups if n.operation_id == native), None)
        if node is None:
            return Resolution("not_executed", f"setup {native} no longer exists")
        if node.name == expected_name:
            return Resolution(
                "resume", "the recorded setup exists without markers", native
            )
        return Resolution(
            "conflict",
            f"setup {native} is now {node.name!r}, not {expected_name!r}",
            native,
            candidates=(
                Candidate(node.name, None, native, False, "renamed", path=node.path),
            ),
        )
    found = host.operations([native])
    rec = next((op for op in found if op.operation_id == native), None)
    if rec is None:
        # A read by id has no document guard: confirm the absence in the
        # stamped listing before restarting the edit.
        tree = listing(host, document)
        if tree is None or tree.get(native) is not None:
            return Resolution(
                "candidates",
                f"whether operation {native} still exists could not be established",
                native,
            )
        return Resolution("not_executed", f"operation {native} no longer exists")
    attrs = rec.attributes
    if attrs:
        if is_ours(attrs, workspace_id) and attrs.get("mutation_id") == row.mutation_id:
            return Resolution(
                "resume", "the recorded operation is stamped", native, True
            )
        return Resolution(
            "conflict",
            f"operation {native} carries another workspace's or mutation's markers",
            native,
            candidates=(
                Candidate(rec.name, rec.setup_name, native, True, "other markers"),
            ),
            evidence={k: v for k, v in attrs.items()},
        )
    if rec.name == expected_name:
        return Resolution("resume", "the recorded operation exists unstamped", native)
    return Resolution(
        "conflict",
        f"operation {native} is now {rec.name!r}, not {expected_name!r}",
        native,
        candidates=(Candidate(rec.name, rec.setup_name, native, False, "renamed"),),
    )


def adoptable(
    host: ReconcileHost,
    row: MutationRow,
    native_id: int,
    *,
    kind: NodeKind,
    workspace_id: WorkspaceId,
    document: DocumentHandle,
    setup_name: str | None = None,
) -> Candidate:
    """The listed candidate ``native_id`` of an unresolved edit, with its
    evidence. Raises ``InvalidInput`` (``not_a_candidate``) unless a fresh
    resolution lists that id as a candidate: adoption is by id from the
    listing, never by name."""
    name = expected_name(row, kind)
    if name is None:
        raise InvalidInput(
            "not_a_candidate", f"Mutation {row.mutation_id} records no expected name"
        )
    res = resolve(
        host,
        row,
        kind=kind,
        expected_name=name,
        setup_name=setup_name,
        workspace_id=workspace_id,
        document=document,
    )
    hit = next((c for c in res.candidates if c.operation_id == native_id), None)
    if res.kind != "candidates" or hit is None:
        listed = [int(c.operation_id) for c in res.candidates if c.operation_id]
        raise InvalidInput(
            "not_a_candidate",
            f"{native_id} is not a candidate of this edit ({res.kind}: {res.message}; "
            f"candidates {listed or 'none'})",
        )
    return hit


def adopt(state: WorkspaceState, row: MutationRow, native_id: int) -> MutationRow:
    """Record ``native_id`` as the object of an unresolved edit (explicit).

    The next apply stamps it, finishes the remaining steps and verifies it.
    Check the id first with :func:`adoptable` (``Workspace.reconcile`` does).
    """
    if row.state not in ("pending", "indeterminate"):
        raise InvalidInput(
            "not_unresolved", f"Mutation {row.mutation_id} is {row.state}, not pending"
        )
    return state.update_mutation(
        row.key,
        mutation_id=row.mutation_id,
        state="pending",
        native_ids=(int(native_id),),
    )


def native_present(
    host: ReconcileHost,
    row: MutationRow,
    kind: NodeKind,
    document: DocumentHandle,
) -> bool | None:
    """Whether a record's native object exists now; None if it cannot be read.

    Read from the document-stamped CAM tree listing: a read by native id has
    no document guard, so after a tab switch it would call every object of
    ``document`` gone."""
    if not row.native_ids:
        return False
    native = row.native_ids[0]
    tree = listing(host, document)
    if tree is None:
        return None
    return any(
        n.operation_id == native
        for n in (tree.setups if kind == "setup" else tree.operations())
    )


def release(
    state: WorkspaceState,
    row: MutationRow,
    *,
    host: ReconcileHost | None = None,
    document: DocumentHandle | None = None,
) -> MutationRow:
    """Release a record explicitly so the next apply creates its object anew.

    - ``pending``/``indeterminate``/``failed``/``blocked``: give up the
      unresolved edit; its candidates stay in the document as the user's
      content. Rename or delete a same-named candidate first: names address
      operations.
    - ``applied``: only when the native object is verifiably gone (Fusion
      closed without saving, or an older version reopened); pass ``host`` and
      ``document``.

    Nothing in Fusion is ever deleted. The record keeps its logical identity
    (so a new apply joins it, never duplicates it) and the released
    generation is kept in the history.
    """
    kind: NodeKind = "setup" if row.key.is_setup else "operation"
    if row.state in ("pending", "indeterminate", "failed", "blocked"):
        return state.release_mutation(
            row.key,
            mutation_id=row.mutation_id,
            reason=f"released by the user while {row.state}",
        )
    if row.state != "applied":
        raise InvalidInput(
            "not_releasable", f"Mutation {row.mutation_id} is already {row.state}"
        )
    if host is None or document is None:
        raise InvalidInput(
            "host_required", "Releasing an applied record needs the host to check it"
        )
    present = native_present(host, row, kind, document)
    if present is None:
        raise InvalidInput(
            "cannot_establish",
            f"Whether {kind} {row.native_ids[0]} still exists could not be read",
        )
    if present:
        raise InvalidInput(
            "still_present",
            f"{kind} {row.native_ids[0]} is still in the document; nothing was "
            "released (delete it in Fusion first if it should be recreated)",
        )
    return state.release_mutation(
        row.key,
        mutation_id=row.mutation_id,
        reason=f"{kind} {row.native_ids[0]} is missing from the document",
    )


def release_missing(
    host: ReconcileHost,
    state: WorkspaceState,
    *,
    workspace_id: WorkspaceId,
    document: DocumentHandle,
    plan_id: str | None = None,
) -> tuple[MutationKey, ...]:
    """Release every applied record, or failed record that kept its object
    (a read-back mismatch), whose native object is verifiably gone.

    Objects that still exist, or whose presence cannot be read, are left
    alone; nothing in Fusion is deleted. Returns the released keys."""
    released: list[MutationKey] = []
    for row in state.mutations(workspace_id=workspace_id, plan_id=plan_id):
        if row.state not in ("applied", "failed") or not row.native_ids:
            continue
        kind: NodeKind = "setup" if row.key.is_setup else "operation"
        if native_present(host, row, kind, document) is False:
            release(state, row, host=host, document=document)
            released.append(row.key)
    return tuple(released)


__all__ = [
    "FOREIGN_WARNING",
    "UNCERTAIN_CODES",
    "Candidate",
    "ForeignOperation",
    "NodeKind",
    "OwnedReader",
    "ReconcileHost",
    "Resolution",
    "ResolutionKind",
    "adopt",
    "adoptable",
    "expected_name",
    "foreign_operations",
    "foreign_warning",
    "is_ours",
    "listing",
    "release",
    "resolve",
]
