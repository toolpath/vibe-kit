"""Workspace state: schema versions, migrations, unique records and artifacts."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from camkit.engine import SqliteReceiptStore
from camkit.errors import WorkspaceError
from camkit.geometry import RigidTransform, Vec3
from camkit.ids import DataFileId, WorkspaceId
from camkit.workspace import state as state_module
from camkit.workspace.state import (
    Artifacts,
    BindingRow,
    CaptureRow,
    MutationConflict,
    MutationKey,
    WorkspaceState,
    schema_version,
)

DOC = DataFileId("urn:adsk.wipprod:dm.lineage:a")
WS = WorkspaceId("ws-1")


def _db(ws: Path) -> Path:
    return ws / ".camkit" / "state.sqlite3"


def _tables(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as conn:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        return {str(r[0]) for r in rows}


def _set_version(path: Path, version: int) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(version),)
        )
        conn.commit()


def test_open_creates_current_schema_in_wal(tmp_path: Path) -> None:
    state = WorkspaceState.open(tmp_path)
    assert state.path == _db(tmp_path)
    assert state.version() == schema_version()
    assert {
        "meta",
        "workspace",
        "captures",
        "mutations",
        "claims",
        "library_snapshots",
        "exemplar_profiles",
    } <= _tables(state.path)
    with closing(sqlite3.connect(state.path)) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    # Reopening is a no-op.
    assert WorkspaceState.open(tmp_path).migrate() == schema_version()


def test_schema_too_new_is_refused_before_any_write(tmp_path: Path) -> None:
    state = WorkspaceState.open(tmp_path)
    _set_version(state.path, schema_version() + 1)
    before = state.path.read_bytes()
    with pytest.raises(WorkspaceError) as e:
        WorkspaceState.open(tmp_path)
    assert e.value.code == "schema_too_new"
    assert state.path.read_bytes() == before


def test_receipts_created_first_are_kept_by_migration(tmp_path: Path) -> None:
    path = _db(tmp_path)
    store = SqliteReceiptStore(path)
    made, _ = store.claim(
        "fp", tenant="t", operation="analyze", request="{}", owner="o"
    )
    state = WorkspaceState.open(tmp_path)
    assert state.version() == schema_version()
    assert state.receipts().get("fp") == made


def test_migration_moves_forward_in_one_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = WorkspaceState.open(tmp_path)
    state.initialize(data_file_id=DOC, document_name="Plate")

    def add_notes(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, text TEXT)")

    def broken(conn: sqlite3.Connection) -> None:
        conn.execute("CREATE TABLE half (id INTEGER)")
        raise RuntimeError("migration step failed")

    monkeypatch.setattr(
        state_module, "MIGRATIONS", (*state_module.MIGRATIONS, add_notes, broken)
    )
    with pytest.raises(RuntimeError):
        WorkspaceState.open(tmp_path)
    current = len(state_module.MIGRATIONS) - 2
    assert state.version() == current
    assert "notes" not in _tables(state.path) and "half" not in _tables(state.path)

    monkeypatch.setattr(
        state_module, "MIGRATIONS", (*state_module.MIGRATIONS[:current], add_notes)
    )
    assert WorkspaceState.open(tmp_path).migrate() == current + 1
    assert state.version() == current + 1 and "notes" in _tables(state.path)
    identity = state.identity()
    assert identity is not None and identity.data_file_id == DOC


def test_identity_is_written_once_and_checked(tmp_path: Path) -> None:
    state = WorkspaceState.open(tmp_path)
    first, created = state.initialize(data_file_id=DOC, document_name="Plate v1")
    again, created_again = state.initialize(data_file_id=DOC, document_name="Renamed")
    assert created and not created_again
    assert again == first and again.first_document_name == "Plate v1"
    with pytest.raises(WorkspaceError) as e:
        state.initialize(data_file_id=DataFileId("urn:other"), document_name="Copy")
    assert e.value.code == "identity_mismatch"


def _find(state: WorkspaceState, placement: RigidTransform | None = None) -> object:
    found = state.find_captures(
        host="fusion",
        document_id=DOC,
        occurrence_path="Plate:1",
        body_name="Body1",
        body_revision="r1",
        placement=placement or RigidTransform.identity(),
        export_settings="{}",
    )
    return found[0] if found else None


def _add(
    state: WorkspaceState, digest: str, artifact: Path, *, modified: bool = False
) -> tuple[CaptureRow, bool]:
    return state.add_capture(
        host="fusion",
        document_id=DOC,
        document_version="v1",
        occurrence_path="Plate:1",
        body_name="Body1",
        body_revision="r1",
        placement=RigidTransform.identity(),
        export_settings="{}",
        step_sha256=digest,
        artifact=artifact,
        document_modified=modified,
    )


def test_capture_identity_is_unique(tmp_path: Path) -> None:
    state = WorkspaceState.open(tmp_path)
    artifact = tmp_path / "artifacts" / ("a" * 64 + ".step")
    a, created = _add(state, "a" * 64, artifact)
    b, created_b = _add(state, "b" * 64, artifact, modified=True)
    assert created and not created_b and b == a
    assert _find(state) == a
    moved = RigidTransform((Vec3(1, 0, 0), Vec3(0, 1, 0), Vec3(0, 0, 1)), Vec3(0, 0, 1))
    assert _find(state, moved) is None
    assert a.artifact == artifact and a.placement == RigidTransform.identity()
    fixed = state.repair_capture(a.capture_id, step_sha256="c" * 64, artifact=artifact)
    assert fixed.step_sha256 == "c" * 64 and fixed.capture_id == a.capture_id


def test_mutation_logical_identity_joins_and_compare_and_set(tmp_path: Path) -> None:
    state = WorkspaceState.open(tmp_path)
    key = MutationKey(WS, "Plate:1", "plan-1", 0, "action-1")
    first, created = state.claim_mutation(
        key, proposal_sha256="p1", snapshot={"ops": []}, owner="o1"
    )
    joined, created_again = state.claim_mutation(
        key, proposal_sha256="p2", snapshot={}, owner="o2"
    )
    assert created and not created_again
    assert joined.mutation_id == first.mutation_id and joined.proposal_sha256 == "p1"
    assert first.state == "pending" and first.snapshot == {"ops": []}
    applied = state.update_mutation(
        key, mutation_id=first.mutation_id, state="applied", native_ids=(41, 42)
    )
    assert applied.state == "applied" and applied.native_ids == (41, 42)
    with pytest.raises(MutationConflict):
        state.update_mutation(key, mutation_id="other", state="failed")
    setup = MutationKey(WS, "Plate:1", "plan-1", 0)
    _, setup_created = state.claim_mutation(
        setup, proposal_sha256="s", snapshot={}, owner="o"
    )
    assert setup_created and len(key.digest()) == 64 and key.digest() != setup.digest()


def test_claims_have_one_owner_until_abandoned(tmp_path: Path) -> None:
    state = WorkspaceState.open(tmp_path)
    _, held = state.claim("job:x", owner="a")
    other, held_other = state.claim("job:x", owner="b")
    assert held and not held_other and other.owner == "a"
    state.finish_claim("job:x", owner="a", state="abandoned")
    taken, held_now = state.claim("job:x", owner="b")
    assert held_now and taken.owner == "b"
    with pytest.raises(WorkspaceError):
        state.finish_claim("job:x", owner="a", state="done")


def test_bindings_upsert_evidence(tmp_path: Path) -> None:
    state = WorkspaceState.open(tmp_path)
    cap, _ = _add(state, "a" * 64, tmp_path / "artifacts" / "x.step")

    def bind(evidence: object) -> BindingRow:
        return state.put_binding(
            workspace_id=WS,
            capture_id=cap.capture_id,
            report_id="r",
            plan_id="p",
            action_id="a",
            document_id=DOC,
            occurrence_path="Plate:1",
            library_sha256="l",
            mapping_version=1,
            evidence=evidence,
        )

    one = bind({"distance_mm": 0.001})
    two = bind({"distance_mm": 0.002})
    assert one.binding_id == two.binding_id and two.evidence == {"distance_mm": 0.002}
    assert state.bindings(plan_id="p") == (two,)


def test_artifacts_are_content_addressed_and_atomic(tmp_path: Path) -> None:
    store = Artifacts(tmp_path / "artifacts")
    a = store.put(b"part", ".step")
    b = store.put(b"part", ".step")
    assert a == b and a.read_bytes() == b"part" and a.name.endswith(".step")
    incoming = store.scratch(".step")
    incoming.write_bytes(b"part")
    adopted, digest = store.adopt(incoming, ".step")
    assert adopted == a and not incoming.exists() and digest == a.stem
    assert [p.name for p in store.root.iterdir()] == [a.name]
    with pytest.raises(WorkspaceError):
        store.path_for("../escape")
