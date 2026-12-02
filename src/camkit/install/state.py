"""``installed.json`` (kit-owned files) and the setup journal."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from camkit import _json as j
from camkit.install._files import atomic_write
from camkit.install.layout import check_version

SCHEMA = 1


def _digests(value: object, path: str) -> dict[str, str]:
    return {k: j.string(v, f"{path}.{k}") for k, v in j.obj(value, path).items()}


@dataclass(frozen=True, slots=True)
class OwnedTree:
    """A kit-owned folder and the digest of each file the kit wrote there."""

    path: Path
    files: Mapping[str, str]

    def encode(self) -> dict[str, object]:
        return {"path": str(self.path), "files": dict(sorted(self.files.items()))}

    @staticmethod
    def decode(value: object, path: str) -> OwnedTree:
        d = j.obj(value, path)
        return OwnedTree(
            Path(j.field(d, "path", path, j.string)),
            j.field(d, "files", path, _digests),
        )


@dataclass(frozen=True, slots=True)
class OwnedSkill:
    client: str
    name: str
    tree: OwnedTree

    def encode(self) -> dict[str, object]:
        return {"client": self.client, "name": self.name, **self.tree.encode()}

    @staticmethod
    def decode(value: object, path: str) -> OwnedSkill:
        d = j.obj(value, path)
        return OwnedSkill(
            j.field(d, "client", path, j.string),
            j.field(d, "name", path, j.string),
            OwnedTree.decode(value, path),
        )


@dataclass(frozen=True, slots=True)
class Installed:
    """What the active install owns, read back by repair, uninstall and status."""

    version: str
    previous_version: str | None
    pending_confirmation: bool
    """Set by setup; cleared by ``confirm`` after a Fusion handshake."""
    installed_at: str
    launcher: OwnedTree
    """``path`` is the bin folder; ``files`` the launcher's digest."""
    addin: OwnedTree
    addin_discovered: bool
    skills: tuple[OwnedSkill, ...] = field(default=())
    addin_in_place: bool = False
    """The add-in is the user's own folder (``--addin-in-place``), not a copy:
    repair and uninstall never change it. Older records lack it: a copy."""
    addin_pending: bool = False
    """Fusion's add-ins folder did not exist at setup: ``addin`` names the
    release's copy, and ``repair`` installs it once Fusion has run."""
    claude_skills_from_plugin: bool = False
    """Claude Code's skills come from the Claude Code plugin, not from setup."""

    def encode(self) -> dict[str, object]:
        return {
            "schema": SCHEMA,
            "version": self.version,
            "previous_version": self.previous_version,
            "pending_confirmation": self.pending_confirmation,
            "installed_at": self.installed_at,
            "launcher": self.launcher.encode(),
            "addin": {
                **self.addin.encode(),
                "discovered": self.addin_discovered,
                "in_place": self.addin_in_place,
                "pending": self.addin_pending,
            },
            "skills": [s.encode() for s in self.skills],
            "claude_skills_from_plugin": self.claude_skills_from_plugin,
        }

    @staticmethod
    def decode(value: object) -> Installed:
        p = "installed"
        d = j.obj(value, p)
        if j.field(d, "schema", p, j.integer) != SCHEMA:
            raise j.DecodeError(f"{p}.schema", f"schema {SCHEMA}")
        addin = j.field(d, "addin", p, j.obj)
        return Installed(
            version=check_version(j.field(d, "version", p, j.string)),
            previous_version=j.opt(d, "previous_version", p, j.string),
            pending_confirmation=j.field(d, "pending_confirmation", p, j.boolean),
            installed_at=j.field(d, "installed_at", p, j.string),
            launcher=j.field(d, "launcher", p, OwnedTree.decode),
            addin=OwnedTree.decode(addin, f"{p}.addin"),
            addin_discovered=j.field(addin, "discovered", f"{p}.addin", j.boolean),
            skills=j.items(d.get("skills", []), f"{p}.skills", OwnedSkill.decode),
            addin_in_place=bool(j.opt(addin, "in_place", f"{p}.addin", j.boolean)),
            addin_pending=bool(j.opt(addin, "pending", f"{p}.addin", j.boolean)),
            claude_skills_from_plugin=bool(
                j.opt(d, "claude_skills_from_plugin", p, j.boolean)
            ),
        )


def dump(value: Mapping[str, object]) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=False) + "\n").encode("utf-8")


def read_installed(path: Path) -> Installed | None:
    if not path.is_file():
        return None
    return Installed.decode(j.loads(path.read_bytes(), "installed"))


def write_installed(path: Path, installed: Installed) -> None:
    atomic_write(path, dump(installed.encode()))


def read_active(path: Path) -> str | None:
    if not path.is_file():
        return None
    d = j.obj(j.loads(path.read_bytes(), "active"), "active")
    return check_version(j.field(d, "version", "active", j.string))


# -- journal --------------------------------------------------------------------

PREPARED = "prepared"
"""Backups are being taken; nothing outside the backup folder changed yet."""
BACKED_UP = "backed_up"
"""Backups are complete; targets may be partly changed. Recovery rolls back."""
SWITCHED = "switched"
"""``active.json`` points at the new release. Recovery finishes the cleanup."""


@dataclass(frozen=True, slots=True)
class Backup:
    target: Path
    copy: Path | None
    """None when the target did not exist before setup, or is a link."""
    link: str | None = None
    """A link's own text (``os.readlink``): it is put back as that link."""
    junction: bool = False
    """The link is a Windows directory junction, not a symlink."""

    def encode(self) -> dict[str, object]:
        return {
            "target": str(self.target),
            "copy": None if self.copy is None else str(self.copy),
            "link": self.link,
            "junction": self.junction,
        }

    @staticmethod
    def decode(value: object, path: str) -> Backup:
        d = j.obj(value, path)
        copy = j.opt(d, "copy", path, j.string)
        return Backup(
            Path(j.field(d, "target", path, j.string)),
            None if copy is None else Path(copy),
            j.opt(d, "link", path, j.string),
            bool(j.opt(d, "junction", path, j.boolean) or False),
        )


@dataclass(frozen=True, slots=True)
class Journal:
    version: str
    phase: str
    keep_releases: tuple[str, ...]
    """Releases to keep when the setup commits; others are pruned."""
    backups: tuple[Backup, ...] = ()

    def encode(self) -> dict[str, object]:
        return {
            "schema": SCHEMA,
            "version": self.version,
            "phase": self.phase,
            "keep_releases": list(self.keep_releases),
            "backups": [b.encode() for b in self.backups],
        }

    @staticmethod
    def decode(value: object) -> Journal:
        p = "journal"
        d = j.obj(value, p)
        phase = j.field(d, "phase", p, j.string)
        if phase not in (PREPARED, BACKED_UP, SWITCHED):
            raise j.DecodeError(f"{p}.phase", "a known phase")
        return Journal(
            version=check_version(j.field(d, "version", p, j.string)),
            phase=phase,
            keep_releases=j.field(
                d, "keep_releases", p, lambda v, q: j.items(v, q, j.string)
            ),
            backups=j.items(d.get("backups", []), f"{p}.backups", Backup.decode),
        )


def read_journal(path: Path) -> Journal | None:
    if not path.is_file():
        return None
    return Journal.decode(j.loads(path.read_bytes(), "journal"))


def write_journal(path: Path, journal: Journal) -> None:
    atomic_write(path, dump(journal.encode()))
