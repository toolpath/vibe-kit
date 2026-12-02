"""``Workspace.check_motion`` wiring on plate A's recorded data: the plan's
export and mesh from the Engine (unmetered reads), the applied operations'
native ids from the workspace records, Fusion's posts, and the maps."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace

import pytest
from maps import plate

from camkit.cam_export import CamExport
from camkit.engine import Plan, Report
from camkit.engine.mesh import AnalysisMesh
from camkit.fusion import CamNode, CamTree
from camkit.geometry import RigidTransform
from camkit.ids import NativeOperationId, WorkspaceId
from camkit.workspace import Workspace

from .test_plate_a import RecordedHost

REVISION = "e2636301-fcd2-4ae9-93ab-11623110bfdb"


def node(
    oid: int,
    name: str,
    setup: int | None = 2,
    *,
    suppressed: bool = False,
    attributes: dict[str, str] | None = None,
) -> CamNode:
    return CamNode(
        kind="operation" if setup is not None else "setup",
        operation_id=NativeOperationId(oid),
        name=name,
        path=name,
        order=oid,
        setup_id=None if setup is None else NativeOperationId(setup),
        setup_name=None,
        strategy=None,
        tool=None,
        state={"is_suppressed": suppressed},
        attributes=attributes or {},
    )


class ListingHost(RecordedHost):
    """Also lists the CAM tree: setup 2 with plate A's applied operations
    (3 to 9) and ``extra``."""

    def __init__(self, *extra: CamNode) -> None:
        super().__init__()
        self.extra = extra

    def operation_list(self, *, document: str | None = None) -> CamTree:
        # The listing is a read like the others: it carries the document guard.
        assert document == "doc"
        applied = [node(n, f"op {n}") for n in range(3, 10)]
        return CamTree(None, (node(2, "Setup1", None), *applied, *self.extra))


class Engine:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def cam_export(self, plan: Plan, *, cache_dir: Path) -> CamExport:
        self.calls.append("cam_export")
        return plate.export()

    def analysis_mesh(self, report: Report, *, cache_dir: Path) -> AnalysisMesh:
        self.calls.append("analysis_mesh")
        return plate.mesh()


def row(native: int, *, setup: bool = False, state: str = "applied") -> object:
    return SimpleNamespace(
        key=SimpleNamespace(is_setup=setup), state=state, native_ids=(native,)
    )


class State:
    def __init__(self, rows: Sequence[object]) -> None:
        self.rows = rows
        self.asked: list[tuple[str, str]] = []

    def mutations(self, *, workspace_id: str, plan_id: str) -> Sequence[object]:
        self.asked.append((workspace_id, plan_id))
        return self.rows


def workspace(rows: Sequence[object], host: ListingHost) -> Workspace:
    ws = object.__new__(Workspace)
    ws.__dict__.update(
        _closed=False,
        _engine=Engine(),
        _fusion=host,
        state=State(rows),
        info=SimpleNamespace(
            workspace_id=WorkspaceId("w"), document=SimpleNamespace(handle="doc")
        ),
        artifacts=SimpleNamespace(root=Path("/unused/artifacts")),
        # Maps are optional to the check; their wiring is Workspace.maps' own.
        maps=lambda report, plan, *, source, cam_export: None,
    )
    return ws


SOURCE = SimpleNamespace(
    occurrence_path="", body_revision=REVISION, placement=RigidTransform.identity()
)


@pytest.mark.parametrize("fusion", [True, False])
def test_the_applied_operations_are_posted_and_checked(fusion: bool) -> None:
    host = ListingHost()
    rows = [row(2, setup=True), *(row(n) for n in (9, 3, 4, 5, 6, 7, 8))]
    rows.append(row(11, state="missing"))
    ws = workspace(rows, host)
    r = plate.report()
    result = ws.check_motion(r, plate.plan(r), source=SOURCE, fusion=fusion)  # type: ignore[arg-type]
    assert ws.engine.calls == ["cam_export", "analysis_mesh"]  # type: ignore[attr-defined]
    if fusion:
        [call] = host.calls
        assert call["operation_ids"] == [3, 4, 5, 6, 7, 8, 9]
        assert (call["workspace_id"], call["revision"]) == ("w", REVISION)
        assert result.sources == ("toolpath", "fusion")
        assert result.not_checked == ()
    else:
        assert host.calls == [] and result.sources == ("toolpath",)


def test_an_operation_the_kit_did_not_apply_is_not_checked() -> None:
    note = {"workspace_id": "w", "logical_id": "pass-1#note"}
    host = ListingHost(
        node(12, "My chamfer"),
        node(13, "Kit note", attributes=note),
        node(14, "Off", suppressed=True),
        node(21, "Other setup's", setup=20),
        node(15, "Kit copy", attributes={"workspace_id": "w", "logical_id": "pass-1"}),
    )
    rows = [row(2, setup=True), *(row(n) for n in range(3, 10))]
    ws = workspace(rows, host)
    r = plate.report()
    result = ws.check_motion(r, plate.plan(r), source=SOURCE)  # type: ignore[arg-type]
    [call] = host.calls
    assert call["operation_ids"] == [3, 4, 5, 6, 7, 8, 9]
    assert result.sources == ("toolpath", "fusion")
    # The kit's note, a suppressed operation and another setup's are left out.
    assert [(n.subject, n.source) for n in result.not_checked] == [
        ("My chamfer", "fusion"),
        ("Kit copy", "fusion"),
        ("coverage", "fusion"),
    ]
    assert result.not_checked[0].reason == (
        "not applied by the kit: its motion is not checked"
    )
    assert result.not_checked[1].reason == (
        "a kit operation that is not recorded as applied: its motion is not checked"
    )
    assert result.confidence.startswith("partial:")


def test_nothing_applied_is_said_not_skipped() -> None:
    host = ListingHost()
    ws = workspace([row(2, setup=True)], host)
    r = plate.report()
    result = ws.check_motion(r, plate.plan(r), source=SOURCE)  # type: ignore[arg-type]
    assert host.calls == []
    assert [(n.subject, n.source) for n in result.not_checked] == [
        ("Fusion operations", "fusion"),
        ("coverage", "fusion"),
    ]
    # Review r1: the row was added after the confidence was worked out, so a
    # Fusion check that checked nothing still read "high".
    assert result.confidence.startswith("partial:")
