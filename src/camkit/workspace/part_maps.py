"""Gather what the part maps need, reuse stored maps, build and store new ones.

``Workspace.maps`` calls :func:`build`. Reads only: Fusion faces, the
document tool library, the CAM tree and setups; the Engine part (mesh URLs),
the analysis mesh, datasheets and an already calculated CAM export (all
unmetered). ``Engine.toolpaths`` (metered) is never called here.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal, Protocol

from camkit._json import JSONValue, fingerprint, obj, string
from camkit.cam_export import CamExport
from camkit.engine import Engine, Plan, Report
from camkit.engine.mesh import AnalysisMesh
from camkit.engine.records import FusionToolSource
from camkit.errors import CamKitError, FusionError, InvalidInput
from camkit.fusion.client import HostCaller
from camkit.fusion.probe import probe
from camkit.fusion.records import (
    CamTree,
    CaptureTarget,
    FaceSet,
    SetupRecord,
    ToolLibrary,
)
from camkit.geometry import RigidTransform
from camkit.ids import DocumentHandle, ToolLibraryId
from camkit.maps import (
    FeatureFaces,
    MapKeys,
    NativeRecord,
    PartMaps,
    RegionMatches,
    ToolMatch,
    analytic_probe,
    build_part_maps,
    match_regions,
    sample_regions,
)
from camkit.maps.persist import from_json, regions_from_json, regions_to_json, to_json

from .bind_holes import SUPPORTED_TYPES, HoleTarget, bind_hole
from .bind_pockets import CLOSED_POCKET_TYPES, bind_pocket, snake
from .state import Artifacts, WorkspaceState
from .tools import LibrarySnapshot, ToolBinding, bind_tool

MAX_SETUP_READS = 20


class MapsHost(HostCaller, Protocol):
    """The Fusion reads the maps need (``Fusion`` is one)."""

    @property
    def capabilities(self) -> tuple[str, ...]: ...

    def operation_list(
        self, *, document: DocumentHandle | str | None = None
    ) -> CamTree: ...

    def document_tools(self) -> ToolLibrary: ...

    def faces(
        self, target: CaptureTarget | str, revision: str | None = None
    ) -> FaceSet: ...

    def setup(self, setup: int | str) -> SetupRecord: ...


type ExportChoice = CamExport | Literal["auto", "skip"]


@dataclass(frozen=True, slots=True)
class Source:
    """The capture the report was analyzed from (what ``Workspace`` passes)."""

    occurrence_path: str
    body_revision: str
    digest: str
    placement_text: str


def export_digest(export: CamExport) -> str:
    """A digest of an export's entries (names and bytes)."""
    h = hashlib.sha256()
    for name in sorted(export.entries):
        h.update(name.encode() + b"\0" + hashlib.sha256(export.entries[name]).digest())
    return h.hexdigest()


def plan_digest(plan: Plan) -> str:
    """A digest of the plan's content: setup, action id, tool key and tags."""
    return fingerprint(
        [
            [a.setup_idx, a.idx, str(a.action_id), a.tool_key, list(a.feature_tags)]
            for a in plan.actions
        ]
    )


def _operations_digest(
    tree: CamTree | None,
    natives: Sequence[NativeRecord],
    setups: Sequence[SetupRecord],
) -> str | None:
    if tree is None:
        return None
    rows: list[JSONValue] = [
        [
            n.operation_id,
            n.kind,
            n.path,
            dict(n.attributes),
            None if n.tool is None else n.tool.guid,
            None if n.tool is None else n.tool.json_sha256,
        ]
        for n in tree
    ]
    rows += [
        [r.setup_idx, r.action_id, list(r.native_ids), r.state, r.pass_key]
        for r in natives
    ]
    rows += [[str(s.setup_id), list(s.wcs_matrix_mm)] for s in setups]
    return fingerprint(rows)


def _mesh(
    engine: Engine, state: WorkspaceState, artifacts: Artifacts, report: Report
) -> AnalysisMesh:
    row = state.get_map("mesh", str(report.report_id))
    known = None
    if isinstance(row, dict):
        sha = row.get("sha256")
        known = sha if isinstance(sha, str) else None
    mesh = engine.analysis_mesh(report, cache_dir=artifacts.root, known_sha256=known)
    if mesh.sha256 != known:
        state.put_map(
            "mesh",
            str(report.report_id),
            {"report_id": str(report.report_id)},
            {"sha256": mesh.sha256, "format": mesh.format},
        )
    return mesh


def _known_mesh(state: WorkspaceState, report: Report) -> str | None:
    row = state.get_map("mesh", str(report.report_id))
    if not isinstance(row, dict):
        return None
    try:
        return string(obj(row, "mesh").get("sha256"), "mesh.sha256")
    except CamKitError:
        return None


def _tool_matches(
    plan: Plan, document: ToolLibrary, snapshots: dict[ToolLibraryId, LibrarySnapshot]
) -> list[ToolMatch]:
    out: list[ToolMatch] = []
    for t in plan.tools:
        src = t.source
        snap = (
            snapshots.get(src.tool_library_id)
            if isinstance(src, FusionToolSource)
            else None
        )
        got = bind_tool(t, snap, document)
        if isinstance(got, ToolBinding):
            out.append(ToolMatch(t.key, got.document_index, None))
        else:
            out.append(ToolMatch(t.key, None, got.code, got.message))
    return out


def _binders(
    engine: Engine, report: Report, faces: FaceSet, placement: RigidTransform
) -> tuple[list[FeatureFaces], list[str]]:
    holes = [f for f in report.features if snake(f.feature_type) in SUPPORTED_TYPES]
    pockets = [
        f for f in report.features if snake(f.feature_type) in CLOSED_POCKET_TYPES
    ]
    if not holes and not pockets:
        return [], []
    sheets = engine.datasheets(
        report, [f.feature_id for f in (*holes, *pockets)], contours=bool(pockets)
    )
    out: list[FeatureFaces] = []
    notes: list[str] = []
    for f in holes:
        sheet = sheets.get(f.feature_id)
        if sheet is None:
            continue
        try:
            target = HoleTarget.from_datasheet(
                sheet, machining_direction=f.machining_direction
            )
        except InvalidInput as e:
            notes.append(f"hole {f.tag}: {e.message}")
            continue
        b = bind_hole(target, faces, placement=placement)
        out.append(FeatureFaces(f.tag, b.face_indices, b.status, "holes", b.reason))
    for f in pockets:
        sheet = sheets.get(f.feature_id)
        if sheet is None:
            continue
        try:
            p = bind_pocket(sheet, faces, machining_direction=f.machining_direction)
        except InvalidInput as e:
            notes.append(f"pocket {f.tag}: {e.message}")
            continue
        refs = ([] if p.floor is None else [p.floor]) + list(p.walls)
        idx = tuple(r.face_index for r in refs if r.face_index is not None)
        out.append(
            FeatureFaces(f.tag, idx, p.status, "pockets", f"{p.reason}: {p.detail}")
        )
    return out, notes


def build(
    *,
    fusion: MapsHost,
    engine: Engine,
    state: WorkspaceState,
    artifacts: Artifacts,
    workspace_id: str,
    document: str,
    source: Source,
    placement: RigidTransform,
    report: Report,
    plan: Plan,
    cam_export: ExportChoice = "auto",
    binders: bool = True,
    refresh: bool = False,
) -> PartMaps:
    """See ``Workspace.maps``."""
    if source.digest != report.source_digest:
        raise CamKitError(
            "stale_map",
            f"Report {report.report_id} was analyzed from another STEP than this "
            "capture; analyze the current capture first.",
        )
    if plan.report.report_id != report.report_id:
        raise InvalidInput(
            "report_mismatch",
            f"Plan {plan.plan_id} was read against report {plan.report.report_id}",
        )
    missing: list[str] = []
    notes: list[str] = []

    # Cheap reads first: they make the keys.
    natives = [
        NativeRecord(
            r.key.plan_id,
            r.key.setup_idx,
            r.action_id,
            r.native_ids,
            r.state,
            r.key.pass_key,
        )
        for r in state.mutations(plan_id=str(plan.plan_id))
    ]
    tree: CamTree | None = None
    try:
        tree = fusion.operation_list(document=document)
    except FusionError as e:
        missing.append(f"operations: CAM tree unreadable ({e.code})")
    doc_tools: ToolLibrary | None = None
    try:
        doc_tools = fusion.document_tools()
    except FusionError as e:
        missing.append(f"tools: document library unreadable ({e.code})")
    snapshots: dict[ToolLibraryId, LibrarySnapshot] = {}
    for lib in plan.tool_library_ids:
        row = state.library_snapshot(lib)
        if row is None:
            missing.append(f"tools: no snapshot of library {lib} in this workspace")
            continue
        try:
            snapshots[lib] = LibrarySnapshot.of(row.artifact.read_bytes(), lib)
        except OSError:
            missing.append(f"tools: snapshot of library {lib} is unreadable")
    export: CamExport | None = None
    if isinstance(cam_export, CamExport):
        export = cam_export
    elif cam_export == "auto":
        try:
            export = engine.cam_export(plan, cache_dir=artifacts.root)
        except CamKitError as e:
            missing.append(
                f"cam_export: unavailable ({e.code}); Engine.toolpaths(plan) is "
                "metered, call it explicitly to get one"
            )
    # Setup WCS feed the direction links, so they are read before the keys.
    setups: list[SetupRecord] = []
    if tree is not None:
        for node in tree.setups[:MAX_SETUP_READS]:
            try:
                setups.append(fusion.setup(int(node.operation_id)))
            except CamKitError as e:
                notes.append(f"setup {node.operation_id} unreadable ({e.code})")
    probed = "kit_probe" in fusion.capabilities
    mesh_sha = _known_mesh(state, report)
    mesh: AnalysisMesh | None = None
    if mesh_sha is None:
        mesh = _mesh(engine, state, artifacts, report)
        mesh_sha = mesh.sha256
    keys = MapKeys(
        occurrence_path=source.occurrence_path,
        body_revision=source.body_revision,
        placement=source.placement_text,
        report_id=str(report.report_id),
        preparation_id=report.preparation_id,
        kernel_version=report.kernel_version,
        plan_id=str(plan.plan_id),
        mesh_sha256=mesh_sha,
        library_sha256=fingerprint(sorted(s.digest for s in snapshots.values()))
        if snapshots
        else None,
        document_tools_sha256=None if doc_tools is None else doc_tools.sha256,
        cam_export_sha256=None if export is None else export_digest(export),
        operations_sha256=_operations_digest(tree, natives, setups),
        plan_sha256=plan_digest(plan),
        region_method="kit_probe" if probed else "analytic_probe",
    )
    if not refresh:
        stored = state.get_map("part_maps", keys.digest())
        if stored is not None:
            try:
                return from_json(stored).require_fresh(keys)
            except (CamKitError, ValueError, KeyError):
                pass  # unreadable or stale: compute again

    faces = fusion.faces(source.occurrence_path, source.body_revision)
    regions: RegionMatches | None = None
    stored_regions = (
        None if refresh else state.get_map("region_faces", keys.region_digest())
    )
    if stored_regions is not None:
        try:
            regions = regions_from_json(stored_regions)
        except (CamKitError, ValueError, KeyError):
            regions = None
    if regions is None:
        if mesh is None:
            mesh = _mesh(engine, state, artifacts, report)
        samples = sample_regions(report, mesh)
        points = [s.point for s in samples]
        if probed:
            hits = probe(
                fusion, points, source.occurrence_path, source.body_revision
            ).hits
            regions = match_regions(report, samples, hits, faces)
        else:
            notes.append(
                "the add-in has no kit_probe: regions matched on analytic surfaces "
                "(capped at medium; freeform faces never match)"
            )
            regions = match_regions(
                report,
                samples,
                analytic_probe(faces, points),
                faces,
                method="analytic_probe",
                ceiling="medium",
            )
        state.put_map(
            "region_faces",
            keys.region_digest(),
            keys.to_json(),
            regions_to_json(regions),
        )

    bindings: list[FeatureFaces] = []
    if binders:
        try:
            bindings, bind_notes = _binders(engine, report, faces, placement)
            notes += bind_notes
        except CamKitError as e:
            missing.append(f"binders: datasheets unavailable ({e.code})")
    maps = build_part_maps(
        keys=keys,
        report=report,
        plan=plan,
        faces=faces,
        regions=regions,
        placement=placement,
        export=export,
        bindings=bindings,
        tool_matches=[]
        if doc_tools is None
        else _tool_matches(plan, doc_tools, snapshots),
        document_tools=doc_tools,
        cam_tree=tree,
        fusion_setups=setups,
        natives=natives,
        workspace_id=workspace_id,
        missing=missing,
    )
    if notes:
        maps = replace(maps, notes=(*maps.notes, *notes))
    state.put_map("part_maps", keys.digest(), keys.to_json(), to_json(maps))
    return maps


__all__ = [
    "ExportChoice",
    "MapsHost",
    "Source",
    "build",
    "export_digest",
    "plan_digest",
]
