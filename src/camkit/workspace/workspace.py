"""``Workspace``: the active Fusion design's job, joining Fusion and Engine.

    from camkit import Workspace

    with Workspace.active() as job:
        source = job.capture_selected_component()
        shop = job.shop_inputs(source)
        report = job.engine.analyze(source.step)
        top = report.direction_along(source.to_part_direction(shop.frame.z_axis))
        plan = job.plan(report, shop=shop, only_directions=[top])
        print(plan.shortfalls.summary())

``Workspace.active()`` binds the document named by ``CAMKIT_DOCUMENT`` (set by
``camkit run --document``) or else the document active at entry, and keeps that
binding for its lifetime. Live calls re-read the active document first and stop
with ``stale_document`` if another one is active.
"""

from __future__ import annotations

import contextlib
import os
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType, TracebackType
from typing import Self

from camkit._json import JSONValue, sha256_hex
from camkit.cam_export import CamExport
from camkit.cam_export.translate.holds import Hold
from camkit.engine import (
    CacheStatus,
    Engine,
    LibraryRef,
    Plan,
    ReceiptStore,
    Records,
    Report,
    ReuseOnlyReceiptStore,
    Setup,
)
from camkit.errors import CamKitError, FusionError, InvalidInput, WorkspaceError
from camkit.fusion import (
    DocumentContext,
    Fusion,
    PythonResult,
    SetupRecord,
    ToolLibrary,
    post_operations,
    split_document_handle,
)
from camkit.fusion.pyexec import Mode, Setting
from camkit.geometry import Frame, RigidTransform, Vec3
from camkit.ids import DataFileId, DocumentHandle, WorkspaceId
from camkit.maps import PartMaps
from camkit.verify import CheckParameters, MotionReport, NotCheckedItem

from . import apply as apply_module
from . import catalog, motion_check, planning, recipes
from . import fixes as fixes_module
from . import part_maps as part_maps_module
from . import preview as preview_module
from . import reconcile as reconcile_module
from . import shop as shop_module
from . import verify as verify_module
from .apply import ApplyResult, OnExisting
from .catalog import RecordedPlan, RecordedSnapshot
from .fixes import FixReport
from .passes import NOTE_SUFFIX
from .preview import Preview, ProposedOperation
from .resolver import (
    HOST,
    DocumentIdentity,
    WorkspaceInfo,
    check_document,
    document_identity,
    resolve_active,
)
from .shop import (
    EffectiveShop,
    LibrarySource,
    MachineLimits,
    Material,
    PlacedStock,
    Purpose,
    ShopInputs,
    ShopOverrides,
    SourceScope,
    Workholding,
)
from .state import (
    Artifacts,
    CaptureRow,
    MutationKey,
    MutationRow,
    PythonCallRow,
    WorkspaceState,
    file_sha256,
    placement_text,
)
from .step_units import (
    LENGTH_UNITS,
    export_settings,
    settings_unit,
    step_length_unit,
)
from .tools import LibrarySnapshot
from .verify import GenerationReport, VerifyReport

DOCUMENT_ENV = "CAMKIT_DOCUMENT"
PLACEMENT_ROTATION_TOLERANCE = 1e-6
PLACEMENT_TRANSLATION_TOLERANCE_MM = 1e-4

type EngineFactory = Callable[[ReceiptStore], Engine]


def _default_engine(store: ReceiptStore) -> Engine:
    return Engine.open(store=store)


# --------------------------------------------------------------------------
# Capture


@dataclass(frozen=True, slots=True)
class Capture:
    """An archived STEP of one target component, in its own (part) coordinates.

    ``placement`` maps part space to Fusion world space (mm). ``reused`` is True
    when an unchanged earlier export was returned instead of exporting again.
    """

    capture_id: int
    document_id: DataFileId
    document_version: str
    occurrence_path: str
    body_name: str
    body_revision: str
    placement: RigidTransform = field(repr=False)
    step: Path
    digest: str
    document_modified: bool
    reused: bool
    seen_version: str | None = None
    """The newest document version this capture was reused in (provenance)."""

    @classmethod
    def of(cls, row: CaptureRow, *, reused: bool) -> Capture:
        return cls(
            capture_id=row.capture_id,
            document_id=row.document_id,
            document_version=row.document_version,
            occurrence_path=row.occurrence_path,
            body_name=row.body_name,
            body_revision=row.body_revision,
            placement=row.placement,
            step=row.artifact,
            digest=row.step_sha256,
            document_modified=row.document_modified,
            reused=reused,
            seen_version=row.seen_version,
        )

    def to_part_direction(self, world: Vec3) -> Vec3:
        """A Fusion world direction expressed in part space."""
        return self.placement.inverse().direction(world)

    def to_part_point(self, world: Vec3) -> Vec3:
        """A Fusion world point (mm) expressed in part space."""
        return self.placement.inverse().point(world)

    def to_world_direction(self, part: Vec3) -> Vec3:
        return self.placement.direction(part)

    def to_world_point(self, part: Vec3) -> Vec3:
        return self.placement.point(part)

    def to_part_frame(self, world: Frame) -> Frame:
        return world.transformed(self.placement.inverse())

    @property
    def scope(self) -> SourceScope:
        """The provenance shop measurements taken on this capture refer to."""
        return SourceScope(self.occurrence_path, self.body_revision, self.placement)

    def summary(self) -> str:
        where = self.occurrence_path or "<root>"
        how = "reused" if self.reused else "exported"
        dirty = " (unsaved changes)" if self.document_modified else ""

        def v(p: Vec3) -> str:
            return "(" + ", ".join(f"{c:.4g}" for c in p) + ")"

        t = self.placement
        return (
            f"capture {self.capture_id}: {where}/{self.body_name} rev "
            f"{self.body_revision} sha256={self.digest[:12]} {how}{dirty}\n"
            f"placement (part -> world mm): origin {v(t.point(Vec3(0, 0, 0)))}, "
            f"part X {v(t.direction(Vec3(1, 0, 0)))}, "
            f"part Z {v(t.direction(Vec3(0, 0, 1)))}"
        )


# --------------------------------------------------------------------------
# Shop inputs


_PHYSICAL = ("stock", "frame")
_PURPOSE_NEEDS: Mapping[str, frozenset[str]] = {
    "analysis": frozenset(),
    "plan": frozenset({"stock"}),
    "constrained_plan": frozenset({"stock", "frame"}),
    "apply": frozenset({"stock", "frame"}),
}


def _no_reasons() -> Mapping[str, str]:
    return MappingProxyType({})


@dataclass(frozen=True, slots=True)
class JobShop:
    """Effective shop inputs for this job, with the source of every value.

    ``remeasure`` names physical inputs (``stock``, ``frame``) whose recorded
    source scope differs from the capture, with the reason. Reading such an
    input, or a missing one, raises ``InvalidInput`` naming the field.
    """

    effective: EffectiveShop
    path: Path
    remeasure: Mapping[str, str] = field(default_factory=_no_reasons)

    def _need[T](self, name: str, sourced: shop_module.Sourced[T] | None) -> T:
        if name in self.remeasure:
            raise InvalidInput(
                "remeasure_required",
                f"shop input {name} must be measured again: {self.remeasure[name]}. "
                f"Update [{name}] in {self.path} (and its [source]) or pass it "
                "explicitly.",
                details={"field": name},
            )
        if sourced is None:
            raise InvalidInput(
                "missing_shop_input",
                f"shop input {name} is not set. Add it to {self.path} or pass it "
                "explicitly.",
                details={"field": name},
            )
        return sourced.value

    @property
    def material(self) -> Material:
        return self._need("material", self.effective.material)

    @property
    def workholding(self) -> Workholding:
        return self._need("workholding", self.effective.workholding)

    @property
    def stock(self) -> PlacedStock:
        return self._need("stock", self.effective.stock)

    @property
    def frame(self) -> Frame:
        """The setup frame (WCS) in Fusion world space."""
        return self._need("frame", self.effective.frame)

    @property
    def library(self) -> LibrarySource:
        return self._need("library", self.effective.library)

    @property
    def machine(self) -> MachineLimits | None:
        m = self.effective.machine
        return None if m is None else m.value

    def sources(self) -> dict[str, shop_module.Source]:
        return self.effective.sources()

    def missing_for(self, purpose: Purpose) -> tuple[str, ...]:
        """Inputs ``purpose`` lacks or must remeasure, in a stable order.

        ``library`` is never missing for planning: without ``[library]`` the
        crib is the active document's tool library.
        """
        missing = [
            m
            for m in self.effective.missing_for(purpose)
            if not (m == "library" and purpose in ("plan", "constrained_plan"))
        ]
        needs = _PURPOSE_NEEDS.get(purpose, frozenset())
        missing += [f for f in _PHYSICAL if f in needs and f in self.remeasure]
        return tuple(dict.fromkeys(missing))

    def summary(self, limit: int = 10) -> str:
        rows = [f"{k}={v}" for k, v in self.sources().items()]
        rows += [f"{k}=remeasure" for k in self.remeasure]
        shown = rows[: max(0, limit)]
        more = f", ... {len(rows) - len(shown)} more" if len(rows) > len(shown) else ""
        return f"shop inputs ({self.path.name}): {len(rows)} [{', '.join(shown)}{more}]"


def _scope_changes(scope: SourceScope, source: Capture) -> tuple[list[str], set[str]]:
    """Reasons a recorded scope differs from ``source`` and the fields affected.

    A different occurrence or body revision affects stock and frame; a moved
    placement leaves part-space stock valid but invalidates the world frame.
    """
    reasons: list[str] = []
    affected: set[str] = set()
    if scope.occurrence_path != source.occurrence_path:
        reasons.append(
            f"occurrence {scope.occurrence_path or '<root>'!r} is now "
            f"{source.occurrence_path or '<root>'!r}"
        )
        affected |= {"stock", "frame"}
    if scope.body_revision != source.body_revision:
        reasons.append(
            f"body revision {scope.body_revision} is now {source.body_revision}"
        )
        affected |= {"stock", "frame"}
    rotation, translation = scope.placement.max_difference(source.placement)
    if (
        rotation > PLACEMENT_ROTATION_TOLERANCE
        or translation > PLACEMENT_TRANSLATION_TOLERANCE_MM
    ):
        reasons.append(
            f"placement moved ({translation:.4g} mm, rotation entries {rotation:.3g})"
        )
        affected.add("frame")
    return reasons, affected


PLAN_NAMES = ("top-only", "top-first", "free")
"""Plan requests ``Workspace.select_plan`` states again by name."""


def _plan_choice(
    report: Report, mine: Sequence[RecordedPlan], recorded: Iterable[RecordedPlan]
) -> InvalidInput:
    if mine:
        return InvalidInput(
            "choose_plan",
            f"{len(mine)} plans of the part's current analysis are recorded. Ask "
            "the user which one they approved and pass its id (--plan PLAN_ID).",
            choices=[
                {
                    "plan_id": p.plan_id,
                    "mode": p.mode,
                    "setups": "?" if p.setups is None else str(p.setups),
                    "shop": p.shop_fingerprint,
                    "requested": datetime.fromtimestamp(p.created_at, UTC)
                    .isoformat(timespec="seconds")
                    .replace("+00:00", "Z"),
                }
                for p in mine
            ],
        )
    older = [p for p in recorded if p.state == "succeeded"]
    why = (
        f" The {len(older)} recorded plan(s) were made from another analysis of "
        "the part (directions were added since): plan again."
        if older
        else ""
    )
    return InvalidInput(
        "no_recorded_plan",
        f"No plan of the part's current analysis {report.report_id} is recorded: "
        f"run plan_top_first.py (or plan by script) first.{why}",
    )


# --------------------------------------------------------------------------
# Workspace


class Workspace:
    """The job workspace of one saved Fusion design. Use ``Workspace.active()``."""

    def __init__(
        self,
        *,
        fusion: Fusion,
        context: DocumentContext,
        info: WorkspaceInfo,
        state: WorkspaceState,
        stack: contextlib.ExitStack[bool | None] | None = None,
        engine_factory: EngineFactory | None = None,
        reuse_only: bool = False,
    ) -> None:
        self._fusion = fusion
        self._context = context
        self.info = info
        self.state = state
        self.artifacts = Artifacts(info.path / "artifacts")
        self._stack = stack or contextlib.ExitStack()
        self._engine_factory = engine_factory or _default_engine
        self._engine: Engine | None = None
        self._closed = False
        self._plans: list[Plan] = []
        self._owner = f"{os.getpid()}:{uuid.uuid4().hex[:12]}"
        self.reuse_only = reuse_only

    @classmethod
    def active(
        cls,
        document: DocumentHandle | str | None = None,
        *,
        instance: str | None = None,
        engine_factory: EngineFactory | None = None,
        reuse_only: bool = False,
    ) -> Workspace:
        """Create or resume the workspace of the active saved design.

        ``reuse_only=True`` serves only recorded Engine work: a call that would
        queue a metered job or upload anything new raises ``would_spend``
        (a ``CamKitError``) before any request is sent.

        ``document`` (default: ``$CAMKIT_DOCUMENT``) pins a handle from
        ``camkit context``; it must still be the active document. Without one,
        the document active now is bound. ``instance`` picks a Fusion session
        when several run. Raises ``FusionError`` (``fusion_unavailable``,
        ``choose_instance``, ``no_active_design``, ``save_required``,
        ``stale_document``) or ``WorkspaceError``.
        """
        handle = document or os.environ.get(DOCUMENT_ENV) or None
        target = split_document_handle(handle)[0] if handle else instance
        stack = contextlib.ExitStack()
        try:
            fusion = stack.enter_context(Fusion.connect(target))
            context, info, state = resolve_active(fusion, handle)
            return cls(
                fusion=fusion,
                context=context,
                info=info,
                state=state,
                stack=stack,
                engine_factory=engine_factory,
                reuse_only=reuse_only,
            )
        except BaseException:
            stack.close()
            raise

    def __repr__(self) -> str:
        return (
            f"Workspace({self.info.workspace_id} {self.info.document.name!r} "
            f"at {self.info.path})"
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """Close the Engine session (if one was opened) and the Fusion connection."""
        if self._closed:
            return
        self._closed = True
        engine, self._engine = self._engine, None
        try:
            if engine is not None:
                engine.close()
        finally:
            self._stack.close()

    # ------------------------------------------------------------ properties

    @property
    def workspace_id(self) -> WorkspaceId:
        return self.info.workspace_id

    @property
    def path(self) -> Path:
        return self.info.path

    @property
    def document(self) -> DocumentHandle:
        """The document handle bound at entry."""
        handle = self.info.document.handle
        return handle if handle is not None else self._context.handle

    @property
    def fusion(self) -> Fusion:
        """The connected Fusion session."""
        self._open()
        return self._fusion

    @property
    def engine(self) -> Engine:
        """The Engine session, created on first use, with this workspace's receipts."""
        self._open()
        if self._engine is None:
            store: ReceiptStore = self.state.receipts()
            if self.reuse_only:
                store = ReuseOnlyReceiptStore(store)
            self._engine = self._engine_factory(store)
        return self._engine

    # -------------------------------------------------------------- history

    def plans(self) -> Records[str, RecordedPlan]:
        """Plans this workspace requested (from its receipts; no request).

        Each row has the plan id, state, report and preparation ids, setup
        count, direction mode, crib library ids, a shop-input fingerprint and
        when it was requested. Use ``summary()``.
        """
        return catalog.recorded_plans(self.state.receipts().receipts("plan"))

    def library_snapshots(self) -> Records[str, RecordedSnapshot]:
        """Archived crib libraries: Engine id, digest, tool count, created."""
        return catalog.recorded_snapshots(self.state.library_snapshots())

    def _open(self) -> None:
        if self._closed:
            raise CamKitError("workspace_closed", "This Workspace is closed")

    # ---------------------------------------------------------- live checks

    def check_active(self) -> DocumentContext:
        """Re-read the active document; ``stale_document`` if it is not ours.

        Call before every live edit. A Save As that gave the open document a new
        lineage raises ``identity_mismatch``: it belongs to another workspace.
        """
        context = self.fusion.context()
        check_document(context, self.document)
        observed = document_identity(context)
        if observed.data_file_id != self.info.document.data_file_id:
            raise WorkspaceError(
                "identity_mismatch",
                f"{observed.name!r} is now saved as another design "
                f"({observed.data_file_id}); it has its own workspace.",
            )
        self._context = context
        return context

    # -------------------------------------------------------------- capture

    def capture_selected_component(self, target: str | None = None) -> Capture:
        """Capture the selected (or named) single-solid component as STEP.

        ``target`` is an occurrence path ('' for the root); by default the
        selected eligible occurrence or a single-solid root. An unchanged
        occurrence, body, body revision and placement reuse the archived STEP
        (after checking its digest) without exporting again, also after a Save:
        the document version is recorded as provenance, not compared, since
        exporter metadata would change the bytes and so the Engine work.
        A body that only moved gets a new capture with the new placement but
        the archived STEP of its unchanged revision.
        """
        context = self.check_active()
        document = document_identity(context)
        occurrence = target if target is not None else context.default_target
        choices = [
            {
                "occurrence_path": t.occurrence_path,
                "component": t.component_name,
                "body": t.body_name,
            }
            for t in context.targets
        ]
        if occurrence is None:
            raise InvalidInput(
                "choose_target",
                f"No capture target: {context.default_reason}. Select one "
                "component in Fusion or pass its occurrence path.",
                choices=choices,
            )
        try:
            chosen = context.targets[occurrence]
        except KeyError:
            raise InvalidInput(
                "unknown_target",
                f"{occurrence or '<root>'!r} is not an eligible single-solid target",
                choices=choices,
            ) from None
        known = self._find_captures(
            document,
            chosen.occurrence_path,
            chosen.body_name,
            chosen.body_revision,
            chosen.transform,
        )
        for row in known:
            if self._reusable(row):
                if row.document_version != document.version_id:
                    row = self.state.note_capture_version(
                        row.capture_id, document.version_id
                    )
                return Capture.of(row, reused=True)
        # Only the placement changed: the export is in the component's own
        # coordinates, so the archived STEP still holds this body revision
        # (live: a re-export differed only in its header name and time). A new
        # capture records the new placement, which invalidates bindings, and
        # the Engine analysis of the unchanged STEP is kept. The oldest archive
        # of the revision is the one every later placement shares.
        moved = self._find_captures(
            document,
            chosen.occurrence_path,
            chosen.body_name,
            chosen.body_revision,
            None,
        )
        for row in reversed(moved):
            if self._reusable(row):
                placed, _ = self.state.add_capture(
                    host=HOST,
                    document_id=document.data_file_id,
                    document_version=document.version_id,
                    occurrence_path=chosen.occurrence_path,
                    body_name=chosen.body_name,
                    body_revision=chosen.body_revision,
                    placement=chosen.transform,
                    export_settings=row.export_settings,
                    step_sha256=row.step_sha256,
                    artifact=row.artifact,
                    document_modified=context.document.is_modified,
                )
                if not self._artifact_ok(placed):  # an earlier row, damaged file
                    placed = self.state.repair_capture(
                        placed.capture_id,
                        step_sha256=row.step_sha256,
                        artifact=row.artifact,
                    )
                return Capture.of(placed, reused=True)
        return self._export(document, chosen.occurrence_path, context)

    def _find_captures(
        self,
        document: DocumentIdentity,
        occurrence_path: str,
        body_name: str,
        body_revision: str,
        placement: RigidTransform | None,
    ) -> tuple[CaptureRow, ...]:
        """Captures of this body state under any recorded length unit, newest first.

        Rows written before the unit was read from the file recorded "mm", which
        :func:`export_settings` still produces, so they are found too.
        """
        rows = [
            row
            for unit in LENGTH_UNITS
            for row in self.state.find_captures(
                host=HOST,
                document_id=document.data_file_id,
                occurrence_path=occurrence_path,
                body_name=body_name,
                body_revision=body_revision,
                placement=placement,
                export_settings=export_settings(unit),
            )
        ]
        return tuple(sorted(rows, key=lambda r: r.capture_id, reverse=True))

    @classmethod
    def _reusable(cls, row: CaptureRow) -> bool:
        """The archived file is intact and its recorded unit is the file's own.

        An older row that recorded "mm" for an inch file is not reused, so the
        body is exported once more and recorded under its true unit.
        """
        if not cls._artifact_ok(row):
            return False
        try:
            return settings_unit(row.export_settings) == step_length_unit(row.artifact)
        except OSError:
            return False

    @staticmethod
    def _artifact_ok(row: CaptureRow) -> bool:
        try:
            return (
                row.artifact.is_file() and file_sha256(row.artifact) == row.step_sha256
            )
        except OSError:
            return False

    def _export(
        self, document: DocumentIdentity, occurrence: str, context: DocumentContext
    ) -> Capture:
        scratch = self.artifacts.scratch(".step")
        try:
            exported = self.fusion.capture(occurrence, scratch, document=self.document)
            if exported.export_frame != "component":
                raise FusionError(
                    "host_error",
                    f"The host exported in the {exported.export_frame!r} frame",
                )
            artifact, digest = self.artifacts.adopt(scratch, ".step")
        finally:
            scratch.unlink(missing_ok=True)
        observed = exported.target
        row, created = self.state.add_capture(
            host=HOST,
            document_id=document.data_file_id,
            document_version=document.version_id,
            occurrence_path=observed.occurrence_path,
            body_name=observed.body_name,
            body_revision=observed.body_revision,
            placement=observed.transform,
            export_settings=export_settings(step_length_unit(artifact)),
            step_sha256=digest,
            artifact=artifact,
            document_modified=exported.document.is_modified,
        )
        if not created and not self._artifact_ok(row):
            row = self.state.repair_capture(
                row.capture_id, step_sha256=digest, artifact=artifact
            )
        return Capture.of(row, reused=False)

    # ---------------------------------------------------------- shop inputs

    def shop_inputs(
        self,
        source: Capture | None = None,
        *,
        explicit: ShopOverrides | None = None,
        measured: ShopOverrides | None = None,
    ) -> JobShop:
        """Load ``shop.toml`` (if present) and resolve it under ``explicit``.

        ``measured`` holds values read from a Fusion setup (see
        :meth:`measure_setup`); they apply where neither ``explicit`` nor the
        job file sets an input.

        With ``source``, stock and frame whose recorded source scope (the
        file's ``[source]`` or a :meth:`pin_shop_source` record) refers to a
        different occurrence, body revision or placement are reported in
        ``remeasure`` instead of being reused silently. A ``shop.toml`` without
        ``[source]`` is pinned to ``source`` the first time (in the workspace
        state; the file is not rewritten), and again whenever its stock or
        frame value changes.
        """
        path = self.info.shop_file
        job = shop_module.load(path) if path.is_file() else ShopInputs(path=path)
        effective = shop_module.resolve(explicit, job, measured)
        if source is None:
            return JobShop(effective, path)
        provenance = self.state.shop_provenance()
        remeasure: dict[str, str] = {}
        for name in _PHYSICAL:
            sourced = effective.stock if name == "stock" else effective.frame
            if sourced is None or sourced.source == "argument":
                continue
            scope: SourceScope | None = None
            if sourced.source == "shop.toml" and job.source is None:
                # No [source] in the file: the first resolution against a
                # capture pins it, and so does a later change of the value.
                digest = sha256_hex(repr(sourced.value).encode("utf-8"))
                pinned = provenance.get(name)
                if pinned is None or (
                    pinned.value_sha256 is not None and pinned.value_sha256 != digest
                ):
                    self._pin(source, name, value_sha256=digest)
                    continue
            if sourced.source == "shop.toml" and job.source is not None:
                scope = job.source
            elif name in provenance:
                p = provenance[name]
                scope = SourceScope(p.occurrence_path, p.body_revision, p.placement)
            if scope is None:
                continue
            reasons, affected = _scope_changes(scope, source)
            if name in affected:
                remeasure[name] = "; ".join(reasons)
        return JobShop(effective, path, MappingProxyType(remeasure))

    def pin_shop_source(
        self, source: Capture, fields: Sequence[str] = _PHYSICAL
    ) -> None:
        """Record that the current stock/frame inputs were measured on ``source``."""
        for name in fields:
            if name not in _PHYSICAL:
                raise InvalidInput(
                    "invalid_input", f"Only {', '.join(_PHYSICAL)} carry a source scope"
                )
            self._pin(source, name)

    def _pin(
        self, source: Capture, name: str, *, value_sha256: str | None = None
    ) -> None:
        self.state.record_shop_provenance(
            name,
            occurrence_path=source.occurrence_path,
            body_revision=source.body_revision,
            placement=source.placement,
            coordinates="part" if name == "stock" else "world",
            capture_id=source.capture_id,
            value_sha256=value_sha256,
        )

    def measure_setup(
        self,
        source: Capture,
        operation_id: int | None = None,
        *,
        setup: int | str | None = None,
    ) -> ShopOverrides:
        """Read an existing Fusion setup's WCS and stock as measured inputs.

        Name the setup by ``setup=`` (its native id, or its exact name; see
        ``Fusion.setup``), or pass ``operation_id`` of any operation in it.
        The WCS becomes ``frame`` (world mm) and the WCS-coordinate stock box
        becomes ``stock`` in part space through ``source``'s placement. Pass
        the result as ``shop_inputs(source, measured=...)``; each value's
        source is then ``fusion_setup``.
        """
        if (operation_id is None) == (setup is None):
            raise InvalidInput(
                "invalid_input", "Pass exactly one of operation_id or setup="
            )
        record: SetupRecord | None = None
        if setup is not None:
            record = self.fusion.setup(setup)
        elif operation_id is not None:
            found = self.fusion.operations([operation_id])
            op = next((o for o in found if o.operation_id == operation_id), None)
            record = None if op is None else op.setup
        if record is None:
            raise InvalidInput(
                "unknown_operation",
                f"Operation {operation_id} or its setup could not be read",
            )
        stock: PlacedStock | None = None
        if record.stock_wcs_lower is not None and record.stock_wcs_upper is not None:
            stock = PlacedStock(
                frame=source.to_part_frame(record.wcs),
                lower_mm=record.stock_wcs_lower,
                upper_mm=record.stock_wcs_upper,
            )
        return ShopOverrides(frame=record.wcs, stock=stock)

    # ----------------------------------------------------------------- plan

    def _crib_bytes(self, shop: JobShop, crib: ToolLibrary | None) -> tuple[bytes, str]:
        """The crib library's exact bytes and upload name (a local read)."""
        try:
            if crib is None and shop.effective.library is None:
                crib = self.fusion.document_tools()
                if not crib.tools:
                    raise self._choose_library(
                        shop, "The open document's tool library has no tools"
                    )
            if isinstance(crib, ToolLibrary):
                return crib.json_bytes, planning.library_name(crib)
            return planning.library_bytes(shop.library, self.fusion)
        except FusionError as e:
            if e.code != "no_cam_product":
                raise
            raise self._choose_library(
                shop,
                "The open document has no Manufacture data, so no tool library of "
                "its own (a part opened from STEP has none)",
            ) from e

    def _choose_library(self, shop: JobShop, why: str) -> InvalidInput:
        """``choose_library``, listing the libraries Fusion has (when it can)."""
        choices: list[dict[str, str]] = []
        with contextlib.suppress(CamKitError):
            listed = self.fusion.libraries(("local", "cloud", "fusion"), max_results=40)
            choices = [
                {"location": r.location, "name": r.name, "url": r.url} for r in listed
            ]
        return InvalidInput(
            "choose_library",
            f"{why}. Ask the user which tool library to plan with and set it in "
            f'{shop.path}: [library] source = "fusion_library" and url = "<url>" '
            "(the plan skill's tool_libraries.py lists them).",
            choices=choices,
        )

    def check_crib(self, shop: JobShop, crib: ToolLibrary | None = None) -> str:
        """Read the plan's tool library now (a Fusion or file read, free) and
        say what it is, so nothing metered runs before it is known usable.

        Raises ``InvalidInput``: ``choose_library`` (no ``[library]`` and the
        open document has no tools or no Manufacture data; ``choices`` lists
        the libraries Fusion has), ``empty_tool_library``,
        ``library_unreadable``; or ``FusionError`` ``library_not_found``.
        """
        data, name = self._crib_bytes(shop, crib)
        tools = LibrarySnapshot.of(data).entries
        if not tools:
            raise InvalidInput(
                "empty_tool_library", f"The tool library {name} has no tools."
            )
        return f"tool library: {name}, {len(tools)} tool(s), sha256 {sha256_hex(data)[:12]}"

    @staticmethod
    def _require_plan_inputs(shop: JobShop) -> None:
        missing = shop.missing_for("plan")
        if missing:
            raise InvalidInput(
                "missing_shop_inputs",
                f"Planning needs {', '.join(missing)}. Set them in {shop.path} or "
                "pass them explicitly.",
                details={"missing": ", ".join(missing)},
            )

    def crib(
        self, shop: JobShop, crib: ToolLibrary | LibraryRef | None = None
    ) -> LibraryRef:
        """Upload (once per content digest) the crib library for a plan.

        Without ``crib`` it is the library ``[library]`` names, else the
        active document's library (``job.fusion.document_tools()``).
        """
        if isinstance(crib, LibraryRef):
            return crib
        data, name = self._crib_bytes(shop, crib)
        ref = self.engine.upload_library(data, name=name)
        # Archive the exact bytes: apply binds plan tools to this snapshot.
        artifact = self.artifacts.put(data, ".json")
        self.state.record_library_snapshot(
            ref.tool_library_id, digest=ref.digest, artifact=artifact
        )
        return ref

    def plan(
        self,
        report: Report,
        *,
        shop: JobShop | None = None,
        crib: ToolLibrary | LibraryRef | None = None,
        only_directions: Sequence[Vec3] | None = None,
        start_directions: Sequence[Vec3] | None = None,
        refresh: bool = False,
    ) -> Plan:
        """Plan ``report`` with this job's shop inputs and tool crib.

        ``crib`` defaults to the library ``shop.toml`` names (``[library]``).
        ``only_directions`` restricts setups to those served directions;
        ``start_directions`` seeds them and lets the planner add more.
        Identical inputs reuse the recorded plan; changing one shop input plans
        again without repeating the analysis.
        """
        shop = shop if shop is not None else self.shop_inputs()
        self._require_plan_inputs(shop)
        library = self.crib(shop, crib)
        inputs = planning.plan_inputs(shop.effective, library)
        plan = self.engine.plan(
            report,
            inputs,
            only_directions=only_directions,
            start_directions=start_directions,
            refresh=refresh,
        )
        self._plans.append(plan)
        return plan

    def analysis_status(
        self,
        capture: Capture | None = None,
        *,
        directions: Sequence[Vec3] | None = None,
        refresh: bool = False,
    ) -> CacheStatus:
        """Would ``engine.analyze`` of ``capture`` spend? No analysis is started.

        ``capture`` defaults to :meth:`capture_selected_component` (a reused
        archive, else a local Fusion export). Without ``directions`` it answers
        for the part's current analysis, as ``engine.analyze`` does. The only
        request made is the unmetered key validation, once per session. A
        cached analysis in a new session is still re-read (unmetered) before
        it is returned.
        """
        source = capture if capture is not None else self.capture_selected_component()
        self.engine.identity()
        return self.engine.analysis_status(
            source.step, directions=directions, refresh=refresh
        )

    def plan_status(
        self,
        report: Report,
        *,
        shop: JobShop | None = None,
        crib: ToolLibrary | LibraryRef | None = None,
        only_directions: Sequence[Vec3] | None = None,
        start_directions: Sequence[Vec3] | None = None,
        refresh: bool = False,
    ) -> CacheStatus:
        """Would :meth:`plan` with these arguments spend? No plan is queued.

        Builds the same inputs as ``plan`` and reads receipts. A crib not yet
        uploaded is reported as ``would_spend`` (the upload is unmetered, the
        plan metered). Nothing is uploaded or archived; the only request made
        is the unmetered key validation, once per session.
        """
        shop = shop if shop is not None else self.shop_inputs()
        self._require_plan_inputs(shop)
        engine = self.engine
        engine.identity()
        if isinstance(crib, LibraryRef):
            library: LibraryRef | None = crib
        else:
            data, name = self._crib_bytes(shop, crib)
            library = engine.uploaded_library(data, name=name)
        if library is None:
            return CacheStatus(
                "plan",
                "would_spend",
                True,
                "The crib library is not uploaded yet: it would be uploaded "
                "(unmetered), then a metered plan queued.",
                part_id=str(report.part_id),
            )
        return engine.plan_status(
            report,
            planning.plan_inputs(shop.effective, library),
            only_directions=only_directions,
            start_directions=start_directions,
            refresh=refresh,
        )

    def select_plan(
        self,
        report: Report,
        choice: str | None = None,
        *,
        source: Capture,
        shop: JobShop | None = None,
        crib: LibraryRef | None = None,
    ) -> Plan:
        """The plan the user approved, never a new one by surprise.

        ``choice`` is a plan id from :meth:`plans` (or a unique prefix of 8 or
        more characters), read back unmetered; or a name, ``top-only``,
        ``top-first`` or ``free``, which states that request again from the
        current shop inputs (and ``crib``) and reuses its recorded plan
        (``reuse_only`` raises ``would_spend`` when none is). None takes the
        one recorded plan of ``report``. Raises ``InvalidInput``:
        ``choose_plan`` when several are recorded (``choices`` lists them),
        ``no_recorded_plan``, ``unknown_plan`` or ``plan_report_changed``
        (directions were added since that plan: plan again).
        """
        if choice in PLAN_NAMES:
            shop = shop if shop is not None else self.shop_inputs(source)
            if choice == "free":
                return self.plan(report, shop=shop, crib=crib)
            top = report.direction_along(source.to_part_direction(shop.frame.z_axis))
            if choice == "top-only":
                return self.plan(report, shop=shop, crib=crib, only_directions=[top])
            return self.plan(report, shop=shop, crib=crib, start_directions=[top])
        if choice is None:
            recorded = self.plans()
            mine = [
                p
                for p in recorded
                if p.state == "succeeded" and p.report_id == str(report.report_id)
            ]
            if len(mine) != 1:
                raise _plan_choice(report, mine, recorded)
            choice = mine[0].plan_id
        plan = self.engine.recorded_plan(report, choice)
        self._plans.append(plan)
        return plan

    # ---------------------------------------------------- preview and apply

    def _plan_of(self, setup: Setup) -> Plan:
        for plan in reversed(self._plans):
            if any(s is setup for s in plan.setups):
                return plan
        raise InvalidInput(
            "unknown_setup",
            "This setup is not from a plan made by this workspace; pass plan=...",
        )

    def cam_export(self, plan: Plan) -> CamExport | None:
        """The plan's CAM export if its toolpaths are already calculated (an
        unmetered read, cached in the workspace artifacts); None otherwise.
        Never starts a calculation: see :meth:`calculate_toolpaths`."""
        try:
            return self.engine.cam_export(plan, cache_dir=self.artifacts.root)
        except CamKitError as e:
            if e.code == "toolpaths_required":
                return None
            raise

    def calculate_toolpaths(self, plan: Plan, *, refresh: bool = False) -> CamExport:
        """Calculate ``plan``'s toolpaths and return its CAM export (METERED).

        Toolpaths already calculated (a receipt, or an unmetered read that
        finds them) are reused without a new calculation unless
        ``refresh=True``; check ``job.engine.toolpaths_status(plan)`` first.
        Honors ``reuse_only`` (raises ``would_spend`` before any request). The
        export is cached in the workspace artifacts. The Engine re-mints the
        plan's action ids on a calculation; the kit's ownership does not
        depend on them."""
        self.engine.toolpaths(plan, refresh=refresh)
        return self.engine.cam_export(plan, cache_dir=self.artifacts.root)

    def preview(
        self,
        source: Capture,
        setup: Setup,
        *,
        plan: Plan | None = None,
        cam_export: CamExport | None = None,
        frame: Frame | None = None,
        shop: JobShop | None = None,
        crib: ToolLibrary | bytes | None = None,
        maps: PartMaps | bool = True,
        overrides: preview_module.Overrides | None = None,
        assume_independent: Collection[str] = (),
        holds: Sequence[Hold] = (),
    ) -> Preview:
        """Every CAM-export pass of one Fusion setup as proposed native
        operations. Writes nothing to Fusion and starts no metered work.

        Each plan setup is a Fusion setup of its own, unless ``holds`` (3+2)
        put several in one: ``Hold((1, 2, 3, 4), Vec3(0, 1, 0))`` holds plan
        setups 1 to 4 in one setup facing +Y, each tilted setup's operations
        in a tool orientation of its own WCS. ``setup`` is any plan setup of
        the Fusion setup to preview. Every Fusion setup after the first
        continues from the stock the one before it left.

        The passes come from the plan's CAM export: ``cam_export`` or the one
        already calculated (an unmetered read). When none is calculated this
        raises ``toolpaths_required`` ("needs a toolpath calculation:
        metered"); call :meth:`calculate_toolpaths` explicitly first.
        ``frame`` (world mm; default the shop frame) replaces the export's
        WCS where it lies along the setup's tool axis. ``maps`` (default:
        built with :meth:`maps`, unmetered) gives each pass its evidence.
        ``overrides`` edits native parameters per pass (signature, action id
        or name; see ``Preview.edit``). ``crib`` is the library the plan was
        made with, when this workspace did not upload it.
        """
        plan = plan if plan is not None else self._plan_of(setup)
        export = cam_export if cam_export is not None else self.cam_export(plan)
        if export is None:
            raise CamKitError(
                "toolpaths_required",
                f"Plan {plan.plan_id} needs a toolpath calculation: metered. Check "
                "job.engine.toolpaths_status(plan), then call "
                "job.calculate_toolpaths(plan) with the user's go.",
            )
        shop = shop if shop is not None else self.shop_inputs(source)
        live = self.check_active()
        eff = shop.effective
        if frame is None and eff.frame is not None and "frame" not in shop.remeasure:
            frame = eff.frame.value
        sources = {k: str(v) for k, v in shop.sources().items()}
        sources.update({k: "remeasure" for k in shop.remeasure})
        view = preview_module.ShopView(
            max_rpm=None if shop.machine is None else shop.machine.max_rpm,
            presets=eff.library.value.presets if eff.library is not None else {},
            sources=sources,
        )
        built: PartMaps | None = maps if isinstance(maps, PartMaps) else None
        problem: str | None = None
        if maps is True:
            try:
                built = self.maps(plan.report, plan, source=source, cam_export=export)
            except CamKitError as e:
                problem = f"unavailable ({e.code}): {e.message}"
        return preview_module.build(
            host=self.fusion,
            state=self.state,
            workspace_id=self.workspace_id,
            live=live,
            source=source,
            plan=plan,
            setup=setup,
            export=export,
            frame=frame,
            shop=view,
            maps=built,
            maps_problem=problem,
            crib=crib,
            overrides=overrides,
            assume_independent=assume_independent,
            holds=holds,
        )

    def maps(
        self,
        report: Report,
        plan: Plan,
        *,
        source: Capture | None = None,
        cam_export: part_maps_module.ExportChoice = "auto",
        binders: bool = True,
        refresh: bool = False,
    ) -> PartMaps:
        """Forward and reverse maps of ``plan`` on the captured body. Writes
        nothing to Fusion.

        Joins regions, features, actions, setups and tools to Fusion faces,
        operations, setups and tools, each link with evidence and a confidence
        (``maps.face(10).summary()``, ``maps.action(id)``, ``maps.tool(guid)``).
        Region to face is matched geometrically from the analysis mesh until the
        Engine names each region's face. ``source`` defaults to the current
        capture, which must be the one ``report`` analyzed. ``cam_export``:
        ``"auto"`` reads an already calculated export (unmetered) and goes on
        without one otherwise; ``Engine.toolpaths`` (metered) is never called.
        Maps are stored in the workspace and reused while their keys (body
        revision, placement, report, plan, mesh, libraries, export, owned
        operations) are unchanged; ``refresh=True`` recomputes. Raises
        ``stale_map`` when the body changed since the report.
        """
        source = source if source is not None else self.capture_selected_component()
        live = self.check_active()
        target = next(
            (t for t in live.targets if t.occurrence_path == source.occurrence_path),
            None,
        )
        if target is None or target.body_revision != source.body_revision:
            raise CamKitError(
                "stale_map",
                f"The body at {source.occurrence_path or '<root>'} is no longer at "
                f"revision {source.body_revision}; capture and analyze it again.",
            )
        return part_maps_module.build(
            fusion=self.fusion,
            engine=self.engine,
            state=self.state,
            artifacts=self.artifacts,
            workspace_id=str(self.workspace_id),
            document=str(self.document),
            source=part_maps_module.Source(
                source.occurrence_path,
                source.body_revision,
                source.digest,
                placement_text(source.placement),
            ),
            placement=source.placement,
            report=report,
            plan=plan,
            cam_export=cam_export,
            binders=binders,
            refresh=refresh,
        )

    def apply(
        self,
        operations: Preview | Iterable[ProposedOperation],
        *,
        on_existing: OnExisting = "refuse",
        allow_untested: Collection[str] = (),
    ) -> ApplyResult:
        """Build ``preview.ready`` (or a subset) in Fusion through the
        executor; generation deferred.

        Returns one outcome per operation: applied, blocked, failed,
        indeterminate, already_applied or conflict; one refusal never stops
        the rest. ``allow_untested`` lists the pass kinds never verified live
        (``preview.untested``) the caller accepts to build. ``on_existing=
        "additional_setup"`` adds a setup when another plan already owns this
        setup's operations (they are kept).
        """
        self.check_active()
        return apply_module.apply_proposals(
            self.fusion,
            self.state,
            operations,
            on_existing=on_existing,
            allow_untested=allow_untested,
            owner=self._owner,
        )

    def generate_and_verify(
        self, applied: ApplyResult, *, timeout_s: float = 600.0, poll_s: float = 1.0
    ) -> GenerationReport:
        """Generate only the applied operations and read their results.

        A valid, nonempty path establishes generation only; an empty one is
        not a success. A timed-out generation is polled, not relaunched, by
        the next call.
        """
        return verify_module.generate_and_verify(
            self.fusion,
            self.state,
            applied,
            timeout_s=timeout_s,
            poll_s=poll_s,
            owner=self._owner,
        )

    def fix_flagged(
        self,
        report: GenerationReport,
        preview: Preview,
        *,
        timeout_s: float = 600.0,
        poll_s: float = 1.0,
    ) -> FixReport:
        """Write the known parameter fix on each operation ``report`` left
        empty or warned about, generate them once more, and write the old
        values back where the message stays (one round; see
        ``camkit.workspace.fixes``). Every change is reported with its old and
        new value. ``preview`` is the one the operations were applied from."""
        self.check_active()
        return fixes_module.fix_flagged(
            self.fusion,
            self.state,
            report,
            preview,
            owner=self._owner,
            timeout_s=timeout_s,
            poll_s=poll_s,
        )

    def verify(self, *, plan: Plan | None = None) -> VerifyReport:
        """Inspect kit-owned operations without writing: edits since apply and
        path states (valid, empty, stale, invalid, suppressed, ...), missing
        operations (with the key to release them) and invalidated bindings."""
        self.check_active()
        report = verify_module.verify(
            self.fusion,
            self.state,
            self.workspace_id,
            plan_id=None if plan is None else plan.plan_id,
        )
        unknown = [
            f"kit_python call #{c.call_id} ({c.mode} {c.sha256[:12]}) is "
            f"indeterminate ({c.error_code or 'no reply'}): check the document "
            "before running it again"
            for c in self.state.python_calls(limit=200)
            if c.status() == "indeterminate"
        ]
        if not unknown:
            return report
        return VerifyReport(
            report.checks,
            report.copies,
            report.invalidated,
            (*report.notes, *unknown),
            report.foreign,
        )

    # -------------------------------------------------------- fusion python

    def check_motion(
        self,
        report: Report,
        plan: Plan,
        *,
        source: Capture | None = None,
        fusion: bool = True,
        parameters: CheckParameters | None = None,
    ) -> MotionReport:
        """Check the plan's own motion (its CAM export) and, with ``fusion``,
        the motion Fusion posts for the operations this workspace applied from
        ``plan``, against ``report``'s analysis mesh: gouges, uncut surface,
        shank, holder and rapid contact, each finding with its regions' Fusion
        faces and features (:meth:`maps`).

        Unmetered: raises ``toolpaths_required`` when the plan's toolpaths are
        not calculated (:meth:`calculate_toolpaths` spends). Posting writes NC
        files under the workspace artifacts, nothing to the document. Read
        ``not_checked`` and ``not_verified``: no findings is never a claim the
        program is safe to run."""
        source = source if source is not None else self.capture_selected_component()
        export = self.engine.cam_export(plan, cache_dir=self.artifacts.root)
        mesh = self.engine.analysis_mesh(report, cache_dir=self.artifacts.root)
        maps = self.maps(report, plan, source=source, cam_export=export)
        posted = None
        missing: list[NotCheckedItem] = []
        if fusion:
            rows = self.state.mutations(
                workspace_id=self.workspace_id, plan_id=str(plan.plan_id)
            )
            ids = sorted(
                {
                    int(r.native_ids[0])
                    for r in rows
                    if not r.key.is_setup and r.state == "applied" and r.native_ids
                }
            )
            if ids:
                setups = {
                    int(n)
                    for r in rows
                    if r.key.is_setup and r.state == "applied"
                    for n in r.native_ids
                }
                missing += [
                    NotCheckedItem(
                        n.name,
                        "fusion",
                        "a kit operation that is not recorded as applied: "
                        "its motion is not checked"
                        if reconcile_module.is_ours(n.attributes, self.workspace_id)
                        else "not applied by the kit: its motion is not checked",
                    )
                    for n in self.fusion.operation_list(
                        document=self.document
                    ).operations()
                    if n.setup_id in setups
                    and n.operation_id not in ids
                    and not n.is_suppressed
                    and not (
                        reconcile_module.is_ours(n.attributes, self.workspace_id)
                        and n.attributes.get("logical_id", "").endswith(NOTE_SUFFIX)
                    )
                ]
                posted = post_operations(
                    self.fusion,
                    ids,
                    workspace_id=str(self.workspace_id),
                    artifacts_dir=self.artifacts.root,
                    target=source.occurrence_path,
                    revision=source.body_revision,
                )
            else:
                missing.append(
                    NotCheckedItem(
                        "Fusion operations",
                        "fusion",
                        "this workspace has applied none from this plan",
                    )
                )
        return motion_check.check_motion(
            export,
            report,
            plan,
            mesh,
            posted=posted,
            part_from_world=source.placement.inverse(),
            maps=maps,
            parameters=parameters,
            fusion_not_checked=missing,
        )

    def fusion_python(
        self,
        code: str,
        *,
        mode: Mode = "read",
        args: Mapping[str, JSONValue] | None = None,
        timeout_s: float = 30.0,
        preflight: Setting = "on",
    ) -> PythonResult:
        """Run ``code`` in this job's document with the full ``adsk`` API
        (:meth:`camkit.fusion.Fusion.python`), recorded in the workspace
        ledger: code, digest, mode, args, document, outcome and receipt. The
        row is written before the call is sent, so a call lost to a Fusion
        crash stays ``indeterminate`` (:meth:`python_ledger`, :meth:`verify`).
        The call is pinned to this job's document (``stale_document``
        otherwise)."""
        document = self.info.document
        ledger = self.state.python_ledger(
            document_name=document.name, data_file_id=str(document.data_file_id)
        )
        return self.fusion.python(
            code,
            mode=mode,
            args=args,
            timeout_s=timeout_s,
            document=self.document,
            preflight=preflight,
            ledger=ledger,
        )

    def python_ledger(self, limit: int = 50) -> Records[int, PythonCallRow]:
        """Recorded ``kit_python`` calls, newest first (``summary()``): status
        ``done``, ``indeterminate`` (crash or lost reply: check the document)
        or ``sent`` (in flight), outcome, error code and whether the receipt
        shows a change."""
        return Records(
            self.state.python_calls(limit=limit),
            key=lambda c: c.call_id,
            label="kit_python call",
        )

    def reconcile(
        self,
        target: ApplyResult | MutationKey,
        pass_key: str = "",
        *,
        adopt: int | None = None,
        release: bool = False,
    ) -> MutationRow:
        """Explicitly resolve one recorded edit: ``target`` is an apply result
        (with an outcome's ``pass_key``; ``""`` is the setup) or a record key
        (for example ``check.key`` from :meth:`verify`).

        ``adopt`` records a candidate's native id for an unresolved edit.
        ``release=True`` gives up an unresolved edit, or releases an applied
        record whose native object is verifiably gone, so the next apply
        recreates it. Nothing in Fusion is deleted.
        """
        if (adopt is None) != release:
            raise InvalidInput("invalid_input", "Pass exactly one of adopt or release")
        key = target if isinstance(target, MutationKey) else target.key(pass_key)
        with self.state.write_lock():
            row = self.state.mutation(key)
            if row is None:
                raise InvalidInput(
                    "unknown_operation",
                    f"No edit recorded for {key.pass_key or 'setup'!r}",
                )
            if adopt is not None:
                # Adoption is by id from a fresh listing, never by name.
                reconcile_module.adoptable(
                    self.fusion,
                    row,
                    adopt,
                    kind="setup" if key.is_setup else "operation",
                    workspace_id=self.workspace_id,
                    document=self.document,
                )
                return reconcile_module.adopt(self.state, row, adopt)
            return reconcile_module.release(
                self.state, row, host=self.fusion, document=self.document
            )

    def release_missing(self, *, plan: Plan | None = None) -> tuple[MutationKey, ...]:
        """Release every applied record whose native setup or operation is
        verifiably gone (after Fusion closed unsaved or an older version was
        reopened), so a new preview/apply recreates them. Objects that still
        exist, or cannot be read, are left alone. Returns the released keys."""
        self.check_active()
        with self.state.write_lock():
            return reconcile_module.release_missing(
                self.fusion,
                self.state,
                workspace_id=self.workspace_id,
                document=self.document,
                plan_id=None if plan is None else plan.plan_id,
            )

    # -------------------------------------------------------------- recipes

    def save_recipe(self, body: bytes, basename: str) -> Path:
        """Store a script as ``recipes/<sha256>/<basename>`` and return its path."""
        return recipes.save_recipe(self.info.recipes, body, basename)


__all__ = [
    "DOCUMENT_ENV",
    "Capture",
    "EngineFactory",
    "JobShop",
    "Workspace",
]
