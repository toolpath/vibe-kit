"""Workspace.active(): document binding, capture reuse, shop provenance, plans."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from ws_fakes import (
    DATA_FILE,
    IDENTITY,
    LIBRARY_JSON,
    SHOP_TOML,
    FakeDocument,
    FakeEngine,
    FakeFusion,
    engine_factory,
    running,
)

from camkit import Workspace
from camkit.engine import Records, Setup
from camkit.engine import engine as engine_module
from camkit.errors import CamKitError, FusionError, InvalidInput, WorkspaceError
from camkit.geometry import Frame, Vec3
from camkit.ids import DataFileId
from camkit.workspace import DOCUMENT_ENV, workspace_dir
from camkit.workspace.shop import Material, ShopOverrides

TOP = Vec3(0.0, 0.0, 1.0)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "kit"
    monkeypatch.setenv("CAMKIT_HOME", str(root))
    monkeypatch.delenv(DOCUMENT_ENV, raising=False)
    monkeypatch.delenv("TOOLPATH_API_KEY", raising=False)
    monkeypatch.setattr(engine_module, "_keyring_get", lambda: None)
    return root


@pytest.fixture
def fusion(home: Path) -> Iterator[FakeFusion]:
    fake = FakeFusion()
    with running(home, fake):
        yield fake


@pytest.fixture
def engine() -> FakeEngine:
    return FakeEngine()


def _open(engine: FakeEngine, document: str | None = None) -> Workspace:
    return Workspace.active(document, engine_factory=engine_factory(engine))


def test_active_creates_then_resumes_from_another_directory(
    fusion: FakeFusion, home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Workspace.active() as job:
        first = job.info
        assert job.document == fusion.handle
    assert first.created
    assert first.path == workspace_dir(DATA_FILE, home / "workspaces" / "fusion")
    elsewhere = tmp_path / "unrelated"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    with Workspace.active() as job:
        assert not job.info.created
        assert job.workspace_id == first.workspace_id and job.path == first.path
    assert list(elsewhere.iterdir()) == []


def test_pinned_document_from_environment(
    fusion: FakeFusion, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(DOCUMENT_ENV, fusion.handle)
    with Workspace.active() as job:
        assert job.document == fusion.handle
    monkeypatch.setenv(DOCUMENT_ENV, f"{fusion.instance}/session:{'cd' * 16}")
    with pytest.raises(FusionError) as e:
        Workspace.active()
    assert e.value.code == "stale_document"
    assert e.value.choices[0]["document"] == fusion.handle


def test_unsaved_design_needs_a_save(fusion: FakeFusion) -> None:
    assert fusion.document is not None
    fusion.document.data_file_id = None
    with pytest.raises(FusionError) as e:
        Workspace.active()
    assert e.value.code == "save_required"


def test_tab_switch_stops_live_calls(fusion: FakeFusion, engine: FakeEngine) -> None:
    with _open(engine) as job:
        fusion.document = FakeDocument(name="Other", session="session:" + "ef" * 16)
        with pytest.raises(FusionError) as e:
            job.capture_selected_component()
    assert e.value.code == "stale_document"
    assert "Other" in e.value.message


def test_save_as_new_lineage_belongs_elsewhere(fusion: FakeFusion) -> None:
    with Workspace.active() as job:
        assert fusion.document is not None
        fusion.document.data_file_id = "urn:adsk.wipprod:dm.lineage:copy"
        with pytest.raises(WorkspaceError) as e:
            job.check_active()
    assert e.value.code == "identity_mismatch"


def test_capture_reuses_unchanged_export(
    fusion: FakeFusion, engine: FakeEngine
) -> None:
    doc = fusion.document
    assert doc is not None
    with _open(engine) as job:
        first = job.capture_selected_component()
        again = job.capture_selected_component()
        assert not first.reused and again.reused
        assert fusion.exports == 1
        assert again.step == first.step and again.digest == first.digest
        assert first.step.parent == job.path / "artifacts"
        assert first.step.name == f"{first.digest}.step"
        assert not [p for p in first.step.parent.iterdir() if p.name.startswith(".")]

        # A plain Save (new document version, same body revision and
        # placement) keeps the archived STEP, so Engine work is reused.
        doc.version_id, doc.version_number = "ver-4", 4
        new_version = job.capture_selected_component()
        assert new_version.reused and fusion.exports == 1
        assert new_version.capture_id == first.capture_id
        assert new_version.digest == first.digest
        assert new_version.document_version == "ver-3"
        assert new_version.seen_version == "ver-4"

        # Moving the occurrence is a new capture (bindings are invalidated)
        # but the part-space STEP of the unchanged revision is kept, so its
        # analysis is too. Live 2026-11-30: a re-export after a move differed
        # only in its header, which would have bought a new analysis and plan.
        doc.transform = list(IDENTITY)
        moved = job.capture_selected_component()
        assert moved.reused and moved.capture_id != new_version.capture_id
        assert moved.digest == first.digest and moved.step == first.step
        assert moved.placement != first.placement and fusion.exports == 1
        assert job.capture_selected_component().capture_id == moved.capture_id

        doc.body_revision = "rev-2"
        edited = job.capture_selected_component()
        assert not edited.reused and edited.body_revision == "rev-2"

        edited.step.unlink()
        repaired = job.capture_selected_component()
        assert not repaired.reused and repaired.capture_id == edited.capture_id
        assert repaired.step.is_file() and fusion.exports == 3

        repaired.step.write_bytes(b"tampered")
        assert not job.capture_selected_component().reused  # digest checked
        assert job.capture_selected_component().reused


INCH = b"#10=(CONVERSION_BASED_UNIT('INCH',#9)LENGTH_UNIT()NAMED_UNIT(#12));\n"
MM = b"#10=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));\n"
OLD_SETTINGS = '{"format":"step","frame":"component","units":"mm"}'


def _old_mm_row(job: Workspace, unit_statement: bytes) -> int:
    """A capture recorded before the unit was read: it says "mm" whatever the file."""
    context = job.check_active()
    target = context.targets["Plate:1"]
    scratch = job.artifacts.scratch(".step")
    scratch.write_bytes(b"ISO-10303-21;\n/* old */\n" + unit_statement)
    artifact, digest = job.artifacts.adopt(scratch, ".step")
    data_file = context.document.data_file
    assert data_file is not None
    row, created = job.state.add_capture(
        host="fusion",
        document_id=data_file.id,
        document_version=data_file.version_id,
        occurrence_path=target.occurrence_path,
        body_name=target.body_name,
        body_revision=target.body_revision,
        placement=target.transform,
        export_settings=OLD_SETTINGS,
        step_sha256=digest,
        artifact=artifact,
        document_modified=False,
    )
    assert created
    return row.capture_id


def _units(job: Workspace, capture_id: int) -> str:
    rows = job.state.find_captures(
        host="fusion",
        document_id=DataFileId(DATA_FILE),
        occurrence_path="Plate:1",
        body_name="Body1",
        body_revision="rev-1",
        placement=None,
        export_settings=OLD_SETTINGS.replace('"mm"', '"inch"'),
    )
    return "inch" if capture_id in {r.capture_id for r in rows} else "other"


def test_an_old_mm_row_for_an_inch_file_is_exported_once_more(
    fusion: FakeFusion, engine: FakeEngine
) -> None:
    fusion.unit_statement = INCH
    doc = fusion.document
    assert doc is not None
    with _open(engine) as job:
        old = _old_mm_row(job, INCH)
        fresh = job.capture_selected_component()
        assert not fresh.reused and fresh.capture_id != old and fusion.exports == 1
        assert _units(job, fresh.capture_id) == "inch"
        again = job.capture_selected_component()
        assert again.reused and again.capture_id == fresh.capture_id
        assert fusion.exports == 1
        # A placement-only move copies the row's own (true) settings.
        doc.transform = list(IDENTITY)
        moved = job.capture_selected_component()
        assert moved.reused and fusion.exports == 1
        assert _units(job, moved.capture_id) == "inch"


def test_an_old_mm_row_for_an_mm_file_is_still_reused(
    fusion: FakeFusion, engine: FakeEngine
) -> None:
    fusion.unit_statement = MM
    with _open(engine) as job:
        old = _old_mm_row(job, MM)
        reused = job.capture_selected_component()
        assert reused.reused and reused.capture_id == old and fusion.exports == 0


def test_capture_frames_and_targets(fusion: FakeFusion, engine: FakeEngine) -> None:
    doc = fusion.document
    assert doc is not None
    with _open(engine) as job:
        source = job.capture_selected_component()
        # The fixture rotates part X to world Y and translates by (10, 20, 5).
        assert source.to_part_direction(Vec3(0, 1, 0)) == Vec3(1, 0, 0)
        assert source.to_part_direction(TOP) == TOP
        assert source.to_part_point(Vec3(10, 21, 5)) == Vec3(1, 0, 0)
        assert source.to_world_point(Vec3(1, 0, 0)) == Vec3(10, 21, 5)
        assert "capture" in source.summary()
        doc.selected = False
        with pytest.raises(InvalidInput) as e:
            job.capture_selected_component()
        assert e.value.code == "choose_target"
        assert e.value.choices[0]["occurrence_path"] == "Plate:1"
        assert job.capture_selected_component("Plate:1").reused
        with pytest.raises(InvalidInput) as e:
            job.capture_selected_component("Nope:1")
        assert e.value.code == "unknown_target"


def test_shop_toml_without_source_is_pinned_on_first_use(
    fusion: FakeFusion, engine: FakeEngine
) -> None:
    # Live 2026-11-30: a frame in a shop.toml without [source] was reused after
    # the occurrence moved, unless the script happened to call pin_shop_source.
    doc = fusion.document
    assert doc is not None
    with _open(engine) as job:
        job.info.shop_file.write_text(SHOP_TOML)
        source = job.capture_selected_component()
        assert not job.shop_inputs(source).remeasure
        pinned = job.state.shop_provenance()
        assert set(pinned) == {"stock", "frame"}
        assert all(p.value_sha256 for p in pinned.values())
        assert job.info.shop_file.read_text() == SHOP_TOML  # never rewritten

        doc.transform = list(IDENTITY)  # the occurrence moved
        moved = job.capture_selected_component()
        assert set(job.shop_inputs(moved).remeasure) == {"frame"}
        assert set(job.shop_inputs(moved).remeasure) == {"frame"}  # stays flagged

        # The user measures again and edits the frame: pinned to this capture.
        job.info.shop_file.write_text(
            SHOP_TOML.replace("origin_mm = [0, 0, 2]", "origin_mm = [0, 0, 3]")
        )
        assert not job.shop_inputs(moved).remeasure
        doc.body_revision = "rev-2"
        edited = job.capture_selected_component()
        assert set(job.shop_inputs(edited).remeasure) == {"stock", "frame"}


def test_shop_inputs_report_fields_needing_remeasurement(
    fusion: FakeFusion, engine: FakeEngine
) -> None:
    doc = fusion.document
    assert doc is not None
    with _open(engine) as job:
        empty = job.shop_inputs()
        assert empty.missing_for("plan") == ("material", "stock", "workholding")
        with pytest.raises(InvalidInput) as e:
            _ = empty.frame
        assert e.value.code == "missing_shop_input"

        job.info.shop_file.write_text(SHOP_TOML)
        source = job.capture_selected_component()
        job.pin_shop_source(source)
        shop = job.shop_inputs(source)
        assert not shop.remeasure and shop.frame.z_axis == TOP
        assert shop.sources()["stock"] == "shop.toml"

        doc.transform = list(IDENTITY)
        moved = job.capture_selected_component()
        shop = job.shop_inputs(moved)
        assert (
            set(shop.remeasure) == {"frame"} and "placement" in shop.remeasure["frame"]
        )
        assert shop.stock.lower_mm == Vec3(-25, -20, -10)
        with pytest.raises(InvalidInput) as e:
            _ = shop.frame
        assert e.value.code == "remeasure_required"
        assert shop.missing_for("plan") == ()
        assert shop.missing_for("apply") == ("frame",)

        doc.body_revision = "rev-2"
        edited = job.capture_selected_component()
        assert set(job.shop_inputs(edited).remeasure) == {"stock", "frame"}
        measured = shop.effective.frame
        assert measured is not None
        explicit = job.shop_inputs(
            edited, explicit=ShopOverrides(stock=shop.stock, frame=measured.value)
        )
        assert not explicit.remeasure and explicit.sources()["frame"] == "argument"


def test_plan_reuses_receipts_across_processes_and_shop_changes(
    fusion: FakeFusion,
    engine: FakeEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _open(engine) as job:
        job.info.shop_file.write_text(SHOP_TOML)
        source = job.capture_selected_component()
        shop = job.shop_inputs(source)
        report = job.engine.analyze(source.step)
        top = report.direction_along(source.to_part_direction(shop.frame.z_axis))
        first = job.plan(report, shop=shop, only_directions=[top])
        assert [s.direction for s in first.setups] == [top]
    paid = {
        r: engine.count(r)
        for r in ("create_part", "update_part", "create_plan", "create_library")
    }
    assert paid == {
        "create_part": 1,
        "update_part": 1,
        "create_plan": 1,
        "create_library": 1,
    }
    plan_body = engine.of("create_plan")[0].json()
    assert isinstance(plan_body, dict)
    assert plan_body["stock"]["frame"] == {
        "location": {"x": 0.0, "y": 0.0, "z": 0.0},
        "axis": {"x": 0.0, "y": 0.0, "z": 1.0},
        "refDirection": {"x": 1.0, "y": 0.0, "z": 0.0},
    }
    assert plan_body["machine"] == {"maxRpm": 8000}
    assert plan_body["fallbackTools"] is False

    # A second process from an unrelated directory: new Engine session, same work.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    with _open(engine, fusion.handle) as job:
        assert not job.info.created
        source = job.capture_selected_component()
        assert source.reused
        shop = job.shop_inputs(source)
        report = job.engine.analyze(source.step)
        again = job.plan(report, shop=shop, only_directions=[top])
        assert again.plan_id == first.plan_id
        assert {r: engine.count(r) for r in paid} == paid

        # One changed shop input plans again without repeating the analysis.
        steel = job.shop_inputs(
            source, explicit=ShopOverrides(material=Material.STAINLESS_STEEL)
        )
        other = job.plan(report, shop=steel, only_directions=[top])
        assert other.plan_id != first.plan_id
    assert engine.count("create_plan") == 2
    assert engine.count("update_part") == 1 and engine.count("create_part") == 1
    assert engine.count("create_library") == 1
    assert fusion.exports == 1


def test_plan_names_missing_inputs(fusion: FakeFusion, engine: FakeEngine) -> None:
    with _open(engine) as job:
        source = job.capture_selected_component()
        report = job.engine.analyze(source.step)
        with pytest.raises(InvalidInput) as e:
            job.plan(report)
    assert e.value.code == "missing_shop_inputs"
    assert engine.count("create_plan") == 0


def test_preview_needs_a_setup_of_a_plan_made_here(
    fusion: FakeFusion, engine: FakeEngine
) -> None:
    with _open(engine) as job:
        source = job.capture_selected_component()
        foreign = Setup(0, TOP, Records([], key=lambda a: a.action_id, label="a"), ())
        with pytest.raises(InvalidInput) as e:
            job.preview(source, foreign, frame=Frame.world())
    assert e.value.code == "unknown_setup"


def test_recipes_are_stored_by_digest(fusion: FakeFusion, engine: FakeEngine) -> None:
    with _open(engine) as job:
        a = job.save_recipe(b"print('top')\n", "plan_top.py")
        b = job.save_recipe(b"print('top')\n", "plan_top.py")
        c = job.save_recipe(b"print('side')\n", "plan_top.py")
        assert a == b != c
        assert a.parent.parent == job.info.recipes and a.name == "plan_top.py"
        assert c.read_bytes() == b"print('side')\n"
        assert a.read_bytes() == b"print('top')\n"
        for bad in ("../x.py", "x.txt", ".hidden.py", "a/b.py", "py"):
            with pytest.raises(InvalidInput):
                job.save_recipe(b"", bad)


def test_closed_workspace_refuses_calls(fusion: FakeFusion, engine: FakeEngine) -> None:
    job = _open(engine)
    job.close()
    job.close()
    with pytest.raises(CamKitError) as e:
        _ = job.engine
    assert e.value.code == "workspace_closed"


def test_plan_defaults_to_the_document_library_and_archives_its_snapshot(
    fusion: FakeFusion, engine: FakeEngine
) -> None:
    without_library = SHOP_TOML.replace('[library]\nsource = "document"\n', "")
    with _open(engine) as job:
        job.info.shop_file.write_text(without_library)
        source = job.capture_selected_component()
        shop = job.shop_inputs(source)
        assert shop.effective.library is None
        report = job.engine.analyze(source.step)
        top = report.direction_along(source.to_part_direction(shop.frame.z_axis))
        plan = job.plan(report, shop=shop, only_directions=[top])
        (library_id,) = plan.tool_library_ids
        snapshot = job.state.library_snapshot(library_id)
        assert snapshot is not None and snapshot.artifact.is_file()
        assert snapshot.artifact.read_bytes() == LIBRARY_JSON.encode()
    assert fusion.count("kit_tool_library") == 1


def test_measured_setup_values_resolve_below_the_job_file(
    fusion: FakeFusion, engine: FakeEngine
) -> None:
    from camkit.workspace import ShopOverrides

    wcs = Frame(Vec3(1, 2, 3), Vec3(1, 0, 0), Vec3(0, 0, 1))
    with _open(engine) as job:
        source = job.capture_selected_component()
        shop = job.shop_inputs(source, measured=ShopOverrides(frame=wcs))
        assert shop.frame == wcs
        assert shop.sources()["frame"] == "fusion_setup"
        job.info.shop_file.write_text(SHOP_TOML)
        assert job.shop_inputs(source, measured=ShopOverrides(frame=wcs)).frame != wcs


def test_measure_setup_reads_an_existing_setup_wcs_and_stock(
    fusion: FakeFusion, engine: FakeEngine
) -> None:
    import json

    from fusion_fakes import ok

    recorded = Path(__file__).resolve().parents[1] / "fixtures" / "plate"
    payload = json.loads((recorded / "drill_operation_readback.json").read_text())
    fusion.host.tools["kit_operation_read"] = lambda args: ok(payload)
    with _open(engine) as job:
        source = job.capture_selected_component()
        measured = job.measure_setup(source, 3)
        assert measured.frame is not None and measured.stock is not None
        assert measured.frame.z_axis == Vec3(0.0, 0.0, 1.0)
        assert measured.frame.origin.distance_to(Vec3(0, 0, 2)) < 1e-9
        assert measured.stock.upper_mm.distance_to(Vec3(25, 20, 0)) < 1e-9
        world = source.placement.point(
            measured.stock.frame.to_parent_point(measured.stock.upper_mm)
        )
        assert world.distance_to(Vec3(25, 20, 2)) < 1e-9
        shop = job.shop_inputs(source, measured=measured)
        assert shop.sources()["stock"] == "fusion_setup"


def test_status_previews_analysis_and_plan_without_spending(
    fusion: FakeFusion, engine: FakeEngine
) -> None:
    with _open(engine) as job:
        job.info.shop_file.write_text(SHOP_TOML)
        source = job.capture_selected_component()
        shop = job.shop_inputs(source)

        assert job.analysis_status(source).state == "would_spend"
        assert job.engine.analysis_status(source.step).metered
        report = job.engine.analyze(source.step)
        top = report.direction_along(source.to_part_direction(shop.frame.z_axis))

        # The crib is not uploaded yet: it would be, unmetered, then a plan.
        not_yet = job.plan_status(report, shop=shop, only_directions=[top])
        assert (not_yet.state, not_yet.metered) == ("would_spend", True)
        assert "not uploaded" in not_yet.detail
        assert engine.count("create_library") == 0

        seen = len(engine.seen)
        assert job.analysis_status(source).state == "cached"
        assert job.analysis_status().state == "cached"  # the selected component
        assert (
            job.plan_status(report, shop=shop, only_directions=[top]).state
            == "would_spend"
        )
        # Only the key validation was sent; nothing was uploaded or queued.
        assert {s.route for s in engine.seen[seen:]} <= {"validate"}
        assert engine.count("create_library") == 0 and engine.count("create_plan") == 0

        plan = job.plan(report, shop=shop, only_directions=[top])
        cached = job.plan_status(report, shop=shop, only_directions=[top])
        assert (cached.state, cached.metered) == ("cached", False)
        assert cached.plan_id == str(plan.plan_id)
        steel = job.shop_inputs(
            source, explicit=ShopOverrides(material=Material.STAINLESS_STEEL)
        )
        changed = job.plan_status(report, shop=steel, only_directions=[top])
        assert (changed.state, changed.metered) == ("would_spend", True)
        assert job.analysis_status(source).state == "cached"
        assert job.plan_status(report, shop=shop, refresh=True).metered
    assert engine.count("create_plan") == 1 and engine.count("update_part") == 1


def test_plan_status_names_missing_inputs(
    fusion: FakeFusion, engine: FakeEngine
) -> None:
    with _open(engine) as job:
        source = job.capture_selected_component()
        report = job.engine.analyze(source.step)
        with pytest.raises(InvalidInput) as e:
            job.plan_status(report)
    assert e.value.code == "missing_shop_inputs"


def test_measure_setup_reads_a_setup_by_name_or_id(
    fusion: FakeFusion, engine: FakeEngine
) -> None:
    import json

    from fusion_fakes import ok

    from camkit.errors import InvalidInput

    recorded = Path(__file__).resolve().parents[1] / "fixtures" / "plate"
    payload = json.loads((recorded / "setup_read.json").read_text())
    asked: list[dict[str, object]] = []

    def read(args: dict[str, object]) -> dict[str, object]:
        asked.append({k: v for k, v in args.items() if k != "expect_document"})
        return ok(payload)

    fusion.host.tools["kit_setup_read"] = read
    with _open(engine) as job:
        source = job.capture_selected_component()
        by_name = job.measure_setup(source, setup="CAM Kit setup 0 (top)")
        by_id = job.measure_setup(source, setup=2)
        assert by_name == by_id
        assert by_name.frame is not None and by_name.stock is not None
        assert by_name.frame.origin.distance_to(Vec3(0, 0, 2)) < 1e-9
        assert by_name.stock.upper_mm.distance_to(Vec3(25, 20, 0)) < 1e-9
        for bad in ({}, {"operation_id": 3, "setup": 2}):
            with pytest.raises(InvalidInput):
                job.measure_setup(source, **bad)
    assert asked == [{"name": "CAM Kit setup 0 (top)"}, {"setup_id": 2}]


def test_planning_never_lists_the_library_as_missing(
    fusion: FakeFusion, engine: FakeEngine
) -> None:
    without_library = SHOP_TOML.replace('[library]\nsource = "document"\n', "")
    with _open(engine) as job:
        job.info.shop_file.write_text(without_library)
        source = job.capture_selected_component()
        shop = job.shop_inputs(source)
        assert shop.missing_for("plan") == ()
        assert shop.missing_for("constrained_plan") == ()
        job.info.shop_file.write_text("schema_version = 1\n")
        bare = job.shop_inputs(source)
        assert "library" not in bare.missing_for("plan")
        assert bare.missing_for("plan") == ("material", "stock", "workholding")


def test_recorded_plans_snapshots_and_reuse_only(
    fusion: FakeFusion, engine: FakeEngine
) -> None:
    with _open(engine) as job:
        job.info.shop_file.write_text(SHOP_TOML)
        source = job.capture_selected_component()
        shop = job.shop_inputs(source)
        report = job.engine.analyze(source.step)
        top = report.direction_along(source.to_part_direction(shop.frame.z_axis))
        plan = job.plan(report, shop=shop, only_directions=[top])
        (row,) = job.plans()
        assert row.plan_id == plan.plan_id and row.state == "succeeded"
        assert row.mode == "only_directions"
        assert row.report_id == report.report_id
        assert row.setups == len(plan.setups)
        assert row.library_ids == tuple(plan.tool_library_ids)
        assert plan.plan_id in job.plans().summary()
        (snap,) = job.library_snapshots()
        assert snap.tool_count == 1 and snap.archived
        assert snap.tool_library_id == plan.tool_library_ids[0]
    paid = engine.count("create_plan"), engine.count("update_part")
    with Workspace.active(
        engine_factory=engine_factory(engine), reuse_only=True
    ) as job:
        assert job.reuse_only
        source = job.capture_selected_component()
        shop = job.shop_inputs(source)
        report = job.engine.analyze(source.step)
        top = report.direction_along(source.to_part_direction(shop.frame.z_axis))
        again = job.plan(report, shop=shop, only_directions=[top])
        assert again.plan_id == plan.plan_id
        job.info.shop_file.write_text(SHOP_TOML.replace("8000", "9000"))
        changed = job.shop_inputs(source)
        with pytest.raises(CamKitError) as e:
            job.plan(report, shop=changed, only_directions=[top])
        assert e.value.code == "would_spend"
        assert "METERED" in e.value.message
    assert (engine.count("create_plan"), engine.count("update_part")) == paid


def test_preview_never_starts_a_toolpath_calculation(
    fusion: FakeFusion, engine: FakeEngine
) -> None:
    with _open(engine) as job:
        job.info.shop_file.write_text(SHOP_TOML)
        source = job.capture_selected_component()
        shop = job.shop_inputs(source)
        report = job.engine.analyze(source.step)
        top = report.direction_along(source.to_part_direction(shop.frame.z_axis))
        plan = job.plan(report, shop=shop, only_directions=[top])
        assert job.cam_export(plan) is None
        with pytest.raises(CamKitError) as e:
            job.preview(source, plan.setups[0], maps=False)
        assert e.value.code == "toolpaths_required"
        assert "needs a toolpath calculation: metered" in e.value.message
        assert "job.calculate_toolpaths(plan)" in e.value.message
    assert engine.count("create_toolpaths") == 0
    with Workspace.active(
        engine_factory=engine_factory(engine), reuse_only=True
    ) as job:
        with pytest.raises(CamKitError) as e:
            job.calculate_toolpaths(plan)
        assert e.value.code == "would_spend"
    assert engine.count("create_toolpaths") == 0
