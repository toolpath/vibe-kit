"""Resolve a saved Fusion design to its job workspace, creating it once.

The directory is ``<kit root>/workspaces/fusion/<sha256 of UTF-8 DataFile.id>/``.
Reopening, renaming or saving a new version keeps the same ``DataFile.id`` and
so the same workspace; a copy or Save As gets a new lineage and its own one.
Initialization is transactional and safe when several processes race: they
converge on one identity row, and every resume checks the stored ``DataFile.id``.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from camkit import paths
from camkit.errors import FusionError, InvalidInput
from camkit.fusion import DocumentContext, Fusion
from camkit.ids import DataFileId, DocumentHandle, WorkspaceId

from .state import ARTIFACTS_DIR, STATE_DIR, WorkspaceState

HOST = "fusion"
SHOP_FILE = "shop.toml"
RECIPES_DIR = "recipes"
GITIGNORE = """\
# Toolpath CAM Kit job: private state, captured CAD and trial evidence.
.camkit/
artifacts/
*.step
*.stp
evidence/
trials/
"""


@dataclass(frozen=True, slots=True)
class DocumentIdentity:
    """The saved design a workspace belongs to, as observed now."""

    data_file_id: DataFileId
    version_id: str
    version_number: int
    name: str
    handle: DocumentHandle | None = None


@dataclass(frozen=True, slots=True)
class WorkspaceInfo:
    """A resolved workspace. ``created`` is True only for the process that made it."""

    workspace_id: WorkspaceId
    path: Path
    document: DocumentIdentity
    created: bool

    @property
    def shop_file(self) -> Path:
        return self.path / SHOP_FILE

    @property
    def recipes(self) -> Path:
        return self.path / RECIPES_DIR

    def to_json(self) -> dict[str, object]:
        return {
            "workspace_id": self.workspace_id,
            "path": str(self.path),
            "created": self.created,
            "document_id": self.document.data_file_id,
            "document_name": self.document.name,
            "version_id": self.document.version_id,
            "version_number": self.document.version_number,
            "document": self.document.handle,
        }


def workspace_dir(data_file_id: str, root: Path | None = None) -> Path:
    """The deterministic directory for a ``DataFile.id``."""
    if not data_file_id:
        raise InvalidInput("invalid_document_id", "The DataFile id is empty")
    digest = hashlib.sha256(data_file_id.encode("utf-8")).hexdigest()
    return (root or paths.fusion_workspaces_dir()) / digest


def _provision(path: Path) -> None:
    """Create the job folders and ignore file. ``shop.toml`` is never created."""
    (path / RECIPES_DIR).mkdir(exist_ok=True)
    (path / ARTIFACTS_DIR).mkdir(exist_ok=True)
    ignore = path / ".gitignore"
    if ignore.exists():
        return
    tmp = path / f".gitignore.{os.getpid()}.tmp"
    tmp.write_text(GITIGNORE, encoding="utf-8")
    try:
        os.link(tmp, ignore)  # never replaces a file a person (or a peer) wrote
    except FileExistsError:
        pass
    except OSError:
        # No hard links on this filesystem: an exclusive create, which still
        # never replaces an existing file.
        with (
            contextlib.suppress(FileExistsError),
            ignore.open("x", encoding="utf-8") as f,
        ):
            f.write(GITIGNORE)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def resolve(
    document: DocumentIdentity, *, root: Path | None = None
) -> tuple[WorkspaceInfo, WorkspaceState]:
    """Create or resume the workspace of ``document``.

    Raises ``WorkspaceError`` with ``identity_mismatch`` when the directory
    holds another document, or ``schema_too_new`` for a newer kit's state.
    """
    path = workspace_dir(document.data_file_id, root)
    (path / STATE_DIR).mkdir(parents=True, exist_ok=True)
    state = WorkspaceState.open(path)
    identity, created = state.initialize(
        data_file_id=document.data_file_id, document_name=document.name, host=HOST
    )
    _provision(path)
    info = WorkspaceInfo(identity.workspace_id, path, document, created)
    return info, state


def document_identity(context: DocumentContext) -> DocumentIdentity:
    """The durable identity of the active document; ``save_required`` if unsaved."""
    data_file = context.document.data_file
    if data_file is None or not context.document.is_saved:
        raise FusionError(
            "save_required",
            f"{context.document.name!r} has never been saved. Save it once in Fusion "
            "so its job workspace has a durable identity, then ask again.",
            details={"document": context.handle},
        )
    return DocumentIdentity(
        data_file_id=data_file.id,
        version_id=data_file.version_id,
        version_number=data_file.version_number,
        name=context.document.name,
        handle=context.handle,
    )


def check_document(context: DocumentContext, expected: DocumentHandle | str) -> None:
    """Raise ``stale_document`` unless ``expected`` is still the active document."""
    if context.handle == expected:
        return
    raise FusionError(
        "stale_document",
        f"The document handle {expected} is no longer the active document; "
        f"{context.document.name!r} ({context.handle}) is active now. Re-run "
        "`camkit context` and confirm which design to use.",
        choices=[{"document": context.handle, "name": context.document.name}],
        details={"expected": str(expected), "observed": context.handle},
    )


def active_context(
    fusion: Fusion, expected: DocumentHandle | str | None = None
) -> DocumentContext:
    """Read the active document, checking it against ``expected`` when given."""
    context = fusion.context()
    if expected is not None:
        check_document(context, expected)
    return context


def resolve_active(
    fusion: Fusion,
    expected: DocumentHandle | str | None = None,
    *,
    root: Path | None = None,
) -> tuple[DocumentContext, WorkspaceInfo, WorkspaceState]:
    """Resolve the workspace of the active (or ``expected``) Fusion document."""
    context = active_context(fusion, expected)
    info, state = resolve(document_identity(context), root=root)
    return context, info, state


__all__ = [
    "GITIGNORE",
    "RECIPES_DIR",
    "SHOP_FILE",
    "DocumentIdentity",
    "WorkspaceInfo",
    "active_context",
    "check_document",
    "document_identity",
    "resolve",
    "resolve_active",
    "workspace_dir",
]
