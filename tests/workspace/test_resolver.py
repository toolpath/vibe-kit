"""Workspace resolution: deterministic paths, racing creation, identity checks."""

from __future__ import annotations

import errno
import hashlib
import multiprocessing
import os
import shutil
from multiprocessing.queues import Queue
from multiprocessing.synchronize import Barrier
from pathlib import Path

import pytest

from camkit.errors import WorkspaceError
from camkit.ids import DataFileId
from camkit.workspace.resolver import (
    GITIGNORE,
    DocumentIdentity,
    resolve,
    workspace_dir,
)

DOC = DocumentIdentity(DataFileId("urn:adsk.wipprod:dm.lineage:A"), "v1", 1, "Plate")
COPY = DocumentIdentity(DataFileId("urn:adsk.wipprod:dm.lineage:B"), "v1", 1, "Plate")


def _race(root: str, barrier: Barrier, results: Queue[tuple[str, bool, str]]) -> None:
    barrier.wait(timeout=30)
    info, _ = resolve(DOC, root=Path(root))
    results.put((info.workspace_id, info.created, str(info.path)))


def test_directory_is_sha256_of_the_data_file_id(tmp_path: Path) -> None:
    digest = hashlib.sha256(DOC.data_file_id.encode("utf-8")).hexdigest()
    assert workspace_dir(DOC.data_file_id, tmp_path) == tmp_path / digest


def test_default_root_is_under_the_kit_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CAMKIT_HOME", str(tmp_path))
    info, _ = resolve(DOC)
    assert info.path.parent == tmp_path / "workspaces" / "fusion"


def test_first_creation_provisions_and_resume_keeps_identity(tmp_path: Path) -> None:
    info, state = resolve(DOC, root=tmp_path)
    assert info.created
    assert (info.path / ".camkit" / "state.sqlite3").is_file()
    assert (info.path / "recipes").is_dir() and (info.path / "artifacts").is_dir()
    assert (info.path / ".gitignore").read_text() == GITIGNORE
    assert not (info.path / "shop.toml").exists()
    (info.path / ".gitignore").write_text("# mine\n")

    renamed = DocumentIdentity(DOC.data_file_id, "v2", 2, "Plate renamed")
    again, _ = resolve(renamed, root=tmp_path)
    assert not again.created
    assert again.workspace_id == info.workspace_id and again.path == info.path
    assert (info.path / ".gitignore").read_text() == "# mine\n"
    identity = state.identity()
    assert identity is not None and identity.first_document_name == "Plate"


def test_a_filesystem_without_hard_links_still_gets_the_ignore_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_links(src: object, dst: object) -> None:
        raise OSError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "link", no_links)
    info, _ = resolve(DOC, root=tmp_path)
    assert (info.path / ".gitignore").read_text() == GITIGNORE
    assert sorted(p.name for p in info.path.iterdir() if p.name.startswith(".")) == [
        ".camkit",
        ".gitignore",
    ]
    (info.path / ".gitignore").write_text("# mine\n")
    resolve(DOC, root=tmp_path)
    assert (info.path / ".gitignore").read_text() == "# mine\n"


def test_concurrent_first_creation_converges(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    n = 4
    barrier = ctx.Barrier(n)
    results: Queue[tuple[str, bool, str]] = ctx.Queue()
    procs = [
        ctx.Process(target=_race, args=(str(tmp_path), barrier, results))
        for _ in range(n)
    ]
    for p in procs:
        p.start()
    got = [results.get(timeout=60) for _ in range(n)]
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0
    assert len({ws for ws, _, _ in got}) == 1
    assert len({path for _, _, path in got}) == 1
    assert sum(created for _, created, _ in got) == 1
    info, _ = resolve(DOC, root=tmp_path)
    assert info.workspace_id == got[0][0] and not info.created


def test_copied_folder_for_another_document_is_refused(tmp_path: Path) -> None:
    info, _ = resolve(DOC, root=tmp_path)
    shutil.copytree(info.path, workspace_dir(COPY.data_file_id, tmp_path))
    with pytest.raises(WorkspaceError) as e:
        resolve(COPY, root=tmp_path)
    assert e.value.code == "identity_mismatch"
