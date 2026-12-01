"""Install the personal skills without overwriting a user's edits.

A skill folder is kit-owned while every file the kit last wrote there still has
the recorded digest. Setup and repair update such copies. A copy whose files
differ, or a same-named folder the kit never wrote, is left alone and reported.
Files a user adds next to the kit's files are preserved.
"""

from __future__ import annotations

import enum
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from camkit.install._files import (
    atomic_write,
    is_link,
    matches,
    prune_empty_dirs,
    sha256_bytes,
    tree_files,
)
from camkit.install.state import OwnedTree

PLACEHOLDER_LAUNCHER = "{{CAMKIT}}"
"""The quoted launcher command for the client's shell (per client)."""
PLACEHOLDER_BASH = "{{CAMKIT_BASH}}"
"""The quoted launcher command for a POSIX shell (Git Bash on Windows)."""
PLACEHOLDER_PATH = "{{CAMKIT_PATH}}"
"""The launcher's bare absolute path."""
PLACEHOLDER_VERSION = "{{CAMKIT_VERSION}}"


class Outcome(enum.Enum):
    INSTALLED = "installed"
    UPDATED = "updated"
    UNCHANGED = "unchanged"
    KEPT_EDITED = "kept_edited"
    """The user changed the kit's copy; it is kept as is."""
    KEPT_UNMANAGED = "kept_unmanaged"
    """A same-named skill the kit did not write; it is kept as is."""
    REMOVED = "removed"


@dataclass(frozen=True, slots=True)
class Substitutions:
    launcher: str
    launcher_bash: str
    launcher_path: str
    version: str

    def apply(self, data: bytes) -> bytes:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return data
        if "{{CAMKIT" not in text:
            return data
        return (
            text.replace(PLACEHOLDER_BASH, self.launcher_bash)
            .replace(PLACEHOLDER_LAUNCHER, self.launcher)
            .replace(PLACEHOLDER_PATH, self.launcher_path)
            .replace(PLACEHOLDER_VERSION, self.version)
            .encode("utf-8")
        )


def skill_names(source: Path) -> tuple[str, ...]:
    """Skill folders (each with a SKILL.md) in a release's ``skills/``."""
    if not source.is_dir():
        return ()
    return tuple(sorted(p.name for p in source.iterdir() if (p / "SKILL.md").is_file()))


def render(source: Path, subs: Substitutions) -> dict[str, bytes]:
    return {rel: subs.apply((source / rel).read_bytes()) for rel in tree_files(source)}


def through_link(target: Path, rels: Iterable[str]) -> bool:
    """``target``, or a folder or file under it named in ``rels``, is a symlink
    or a Windows junction.

    The kit never adopts, writes or deletes through a link: it may point into
    a checkout or another tool's folder.
    """
    if is_link(target):
        return True
    for rel in rels:
        path = target
        for part in Path(rel).parts:
            path = path / part
            if is_link(path):
                return True
    return False


def is_owned_unmodified(record: OwnedTree) -> bool:
    return record.path.is_dir() and matches(record.path, dict(record.files))


def install(
    target: Path, rendered: Mapping[str, bytes], record: OwnedTree | None
) -> tuple[Outcome, OwnedTree | None]:
    """Install ``rendered`` at ``target``. Returns the outcome and the new record."""
    new = OwnedTree(target, {rel: sha256_bytes(b) for rel, b in rendered.items()})
    if through_link(target, rendered) or (
        record is not None and through_link(target, record.files)
    ):
        return Outcome.KEPT_UNMANAGED, None
    if not target.exists():
        _write(target, rendered, ())
        return Outcome.INSTALLED, new
    if record is None:
        if matches(target, dict(new.files)):
            return Outcome.UNCHANGED, new  # identical content: adopt it
        return Outcome.KEPT_UNMANAGED, None
    if not is_owned_unmodified(record):
        return Outcome.KEPT_EDITED, record
    if dict(record.files) == dict(new.files):
        return Outcome.UNCHANGED, new
    _write(target, rendered, tuple(set(record.files) - set(rendered)))
    return Outcome.UPDATED, new


def remove(record: OwnedTree) -> Outcome:
    """Remove the kit's files from an unmodified copy; keep an edited one, and
    one reached through a symlink (``KEPT_UNMANAGED``)."""
    if through_link(record.path, record.files):
        return Outcome.KEPT_UNMANAGED
    if not record.path.exists():
        return Outcome.REMOVED
    if not is_owned_unmodified(record):
        return Outcome.KEPT_EDITED
    for rel in record.files:
        (record.path / rel).unlink(missing_ok=True)
    prune_empty_dirs(record.path)
    return Outcome.REMOVED


def _write(target: Path, rendered: Mapping[str, bytes], stale: tuple[str, ...]) -> None:
    for rel, data in sorted(rendered.items()):
        atomic_write(target / rel, data)
    for rel in stale:
        (target / rel).unlink(missing_ok=True)
    if stale:
        prune_empty_dirs(target)
