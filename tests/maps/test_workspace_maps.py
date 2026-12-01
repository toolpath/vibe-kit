"""``Workspace.maps`` plumbing (``camkit.workspace.part_maps.build``): reads, the
stored maps and their keys, the analytic fallback, and no metered calls."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from pathlib import Path

import pytest
from engine.conftest import FAST_RECONNECT
from engine.fake import API_KEY

from camkit._json import JSONValue
from camkit.engine import Engine, Plan, Report, _decode
from camkit.errors import CamKitError, FusionError
from camkit.fusion.records import (
    CamTree,
    CaptureTarget,
    FaceSet,
    SetupRecord,
    ToolLibrary,
)
from camkit.geometry import RigidTransform
from camkit.ids import DocumentHandle
from camkit.maps import analytic_probe
from camkit.workspace.part_maps import Source, build
from camkit.workspace.state import Artifacts, WorkspaceState

from . import plate
from .plate_engine import PlateEngine
from .test_build import cam_tree


class Host:
    """Plate A behind the reads the maps make; ``kit_probe`` answers analytically."""

    def __init__(self, *, probe: bool = True) -> None:
        self.faces_read = plate.kit_faces()
        self.revision = self.faces_read.body_revision
        self.calls: list[str] = []
        self.tree: CamTree | None = None
        self._caps = ("kit_faces", "kit_probe") if probe else ("kit_faces",)

    @property
    def capabilities(self) -> tuple[str, ...]:
        return self._caps

    def call(
        self,
        tool: str,
        arguments: Mapping[str, JSONValue] | None = None,
        *,
        document: DocumentHandle | str | None = None,
        timeout_s: float | None = None,
    ) -> JSONValue:
        self.calls.append(tool)
        assert tool == "kit_probe" and arguments is not None
        assert arguments["revision"] == self.revision
        raw = arguments["points"]
        assert isinstance(raw, list)
        from camkit.geometry import Vec3

        pts = [Vec3.of([float(c) for c in p]) for p in raw if isinstance(p, list)]  # type: ignore[arg-type]
        hits = analytic_probe(self.faces_read, pts)
        return {
            "occurrence_path": "",
            "body_revision": self.revision,
            "face_count": len(self.faces_read),
            "method": "test",
            "hits": [
                [h.face_index, h.distance_mm, h.second_face_index, h.second_distance_mm]
                for h in hits
            ],
        }

    def operation_list(
        self, *, document: DocumentHandle | str | None = None
    ) -> CamTree:
        self.calls.append("operation_list")
        if self.tree is None:
            raise FusionError("no_cam", "no CAM product")
        return self.tree

    def document_tools(self) -> ToolLibrary:
        self.calls.append("document_tools")
        return plate.document_library()

    def faces(
        self, target: CaptureTarget | str, revision: str | None = None
    ) -> FaceSet:
        self.calls.append("faces")
        assert revision == self.revision
        return self.faces_read

    def setup(self, setup: int | str) -> SetupRecord:
        raise FusionError("not_found", "no setup")


@pytest.fixture
def fake() -> PlateEngine:
    return PlateEngine()


@pytest.fixture
def engine(fake: PlateEngine) -> Iterator[Engine]:
    e = Engine.open(
        api_key=API_KEY,
        base_url="https://api.example.test",
        timeout_s=5.0,
        _transport=fake.transport,
        _reconnect=FAST_RECONNECT,
    )
    yield e
    e.close()


@pytest.fixture
def analyzed(engine: Engine, tmp_path: Path) -> tuple[Report, Plan, Source]:
    src = tmp_path / "plate.step"
    src.write_bytes(b"ISO-10303-21;\n/* plate A */\nEND-ISO-10303-21;\n")
    report = engine.analyze(src)
    import json

    from toolpath.generated.models import PlanResponse

    raw = json.loads((plate.PLATE / "cam_export" / "plate_a_top_plan.json").read_text())
    plan = _decode.plan(PlanResponse.from_dict(raw), report=report)
    source = Source(
        "", plate.kit_faces().body_revision, report.source_digest, "identity"
    )
    return report, plan, source


def run(
    host: Host,
    engine: Engine,
    tmp_path: Path,
    analyzed: tuple[Report, Plan, Source],
    **kw: object,
) -> object:
    report, plan, source = analyzed
    state = WorkspaceState.open(tmp_path / "ws")
    return build(
        fusion=host,
        engine=engine,
        state=state,
        artifacts=Artifacts(tmp_path / "ws" / "artifacts"),
        workspace_id="w",
        document="doc",
        source=source,
        placement=RigidTransform.identity(),
        report=report,
        plan=plan,
        binders=False,  # the fake Engine has no datasheets for plate A
        **kw,  # type: ignore[arg-type]
    )


def test_build_store_and_reuse(
    engine: Engine,
    fake: PlateEngine,
    tmp_path: Path,
    analyzed: tuple[Report, Plan, Source],
) -> None:
    host = Host()
    maps = run(host, engine, tmp_path, analyzed)
    from camkit.maps import PartMaps

    assert isinstance(maps, PartMaps)
    assert {m.region: m.face for m in maps.regions} == plate.EXPECTED_FACE
    assert {m.confidence for m in maps.regions} == {"high"}
    assert host.calls.count("kit_probe") == 1
    assert fake.mesh_downloads == 1
    assert any("cam_export" in m for m in maps.missing)
    assert any("CAM tree" in m for m in maps.missing)
    assert fake.count("create_toolpaths") == 0  # never metered
    # unchanged keys: served from the workspace, no probe, no mesh download
    again = run(host, engine, tmp_path, analyzed)
    assert isinstance(again, PartMaps)
    assert again.summary() == maps.summary()
    assert host.calls.count("kit_probe") == 1 and host.calls.count("faces") == 1
    assert fake.mesh_downloads == 1
    # the CAM tree changed: maps are rebuilt, the region layer is reused
    host.tree = cam_tree(analyzed[1])
    third = run(host, engine, tmp_path, analyzed)
    assert isinstance(third, PartMaps)
    assert third.keys.operations_sha256 is not None
    assert third.keys.digest() != maps.keys.digest()
    assert host.calls.count("kit_probe") == 1
    assert third.action_operations
    # refresh recomputes everything
    run(host, engine, tmp_path, analyzed, refresh=True)
    assert host.calls.count("kit_probe") == 2


def test_analytic_fallback_without_kit_probe(
    engine: Engine, tmp_path: Path, analyzed: tuple[Report, Plan, Source]
) -> None:
    host = Host(probe=False)
    maps = run(host, engine, tmp_path, analyzed, cam_export="skip")
    from camkit.maps import PartMaps

    assert isinstance(maps, PartMaps)
    assert "kit_probe" not in host.calls
    assert {m.confidence for m in maps.regions} == {"medium"}
    assert any("no kit_probe" in n for n in maps.notes)


def test_another_capture_is_stale(
    engine: Engine, tmp_path: Path, analyzed: tuple[Report, Plan, Source]
) -> None:
    report, plan, source = analyzed
    other = Source(source.occurrence_path, source.body_revision, "f" * 64, "identity")
    with pytest.raises(CamKitError) as e:
        run(Host(), engine, tmp_path, (report, plan, other))
    assert e.value.code == "stale_map"


def _reminted(report: Report) -> Plan:
    import json
    import uuid

    from toolpath.generated.models import PlanResponse

    raw = json.loads((plate.PLATE / "cam_export" / "plate_a_top_plan.json").read_text())
    for s in raw["setups"]:
        for a in s["actions"]:
            a["actionId"] = str(uuid.uuid4())
    return _decode.plan(PlanResponse.from_dict(raw), report=report)


def test_a_reminted_plan_under_the_same_id_gets_fresh_maps(
    engine: Engine, tmp_path: Path, analyzed: tuple[Report, Plan, Source]
) -> None:
    # Review 2026-11-30: the Engine re-mints action ids under the same plan id
    # (request #11); stored maps keyed by plan id served the old action ids.
    from camkit.maps import PartMaps

    report, plan, source = analyzed
    host = Host()
    first = run(host, engine, tmp_path, analyzed, cam_export="skip")
    reminted = _reminted(report)
    assert reminted.plan_id == plan.plan_id
    second = run(host, engine, tmp_path, (report, reminted, source), cam_export="skip")
    assert isinstance(first, PartMaps) and isinstance(second, PartMaps)
    assert all(second.action_features.forward(a.action_id) for a in reminted.actions)
    assert not any(second.action_features.forward(a.action_id) for a in plan.actions)
    assert host.calls.count("kit_probe") == 1  # the region layer is reused


def test_analytic_regions_are_probed_again_once_kit_probe_is_there(
    engine: Engine, tmp_path: Path, analyzed: tuple[Report, Plan, Source]
) -> None:
    from camkit.maps import PartMaps

    analytic = run(Host(probe=False), engine, tmp_path, analyzed, cam_export="skip")
    host = Host()
    probed = run(host, engine, tmp_path, analyzed, cam_export="skip")
    assert isinstance(analytic, PartMaps) and isinstance(probed, PartMaps)
    assert {m.confidence for m in analytic.regions} == {"medium"}
    assert host.calls.count("kit_probe") == 1
    assert {m.confidence for m in probed.regions} == {"high"}


def test_the_operations_key_covers_pass_keys_and_setup_wcs(
    analyzed: tuple[Report, Plan, Source],
) -> None:
    import dataclasses
    import json

    from camkit.maps import NativeRecord
    from camkit.workspace.part_maps import _operations_digest

    plan = analyzed[1]
    tree = cam_tree(plan)
    raw = json.loads((plate.PLATE / "setup_read.json").read_text())
    setup = SetupRecord.decode(raw, "setup")
    moved = dataclasses.replace(
        setup, wcs_matrix_mm=(*setup.wcs_matrix_mm[:3], 9.0, *setup.wcs_matrix_mm[4:])
    )
    assert moved.wcs_matrix_mm != setup.wcs_matrix_mm
    record = NativeRecord(str(plan.plan_id), 0, "a", (7,), "applied", "drill.1.k#1")
    other = dataclasses.replace(record, pass_key="drill.2.k#1")
    base = _operations_digest(tree, [record], [setup])
    assert base != _operations_digest(tree, [other], [setup])
    assert base != _operations_digest(tree, [record], [moved])
    assert base == _operations_digest(tree, [record], [setup])
