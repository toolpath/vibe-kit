"""Where the installed kit, the Fusion add-in and the personal skills live.

Kit root (``camkit.paths.kit_root()``)::

    active.json            {"version": "<v>"}: the one file the launcher reads
    installed.json         kit-owned files with SHA-256, and upgrade state
    bin/camkit[.cmd]       stable launcher
    releases/<v>/project   lock inputs, skills and job template of the release
    releases/<v>/venv      the release's Python environment
    releases/<v>/addin     copy of the release's Fusion add-in, for repair
    python/ python-bin/ uv-cache/   uv-managed CPython and uv's cache
    uv/<uv version>/       uv downloaded by the add-in folder's first start
    workspaces/            customer jobs; never touched by setup or uninstall
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from camkit.errors import InvalidInput

ADDIN_NAME = "ToolpathCAMKit"
ADDIN_ID = "5349e248-1896-5602-9d12-d0b135d87be8"
SKILL_CLIENTS = ("claude", "codex")
CLIENT_NAMES = {"claude": "Claude Code", "codex": "Codex"}

# Versions name directories and are read by the launchers without a JSON
# parser, so they stay within this character set.
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]*")


def check_version(version: str) -> str:
    if not _VERSION.fullmatch(version) or ".." in version:
        raise InvalidInput("invalid_version", f"not a kit version: {version!r}")
    return version


@dataclass(frozen=True, slots=True)
class Layout:
    """Paths under one kit root for one platform (a ``sys.platform`` value)."""

    root: Path
    platform: str

    @property
    def windows(self) -> bool:
        return self.platform == "win32"

    @property
    def releases(self) -> Path:
        return self.root / "releases"

    def release(self, version: str) -> Path:
        return self.releases / check_version(version)

    def project(self, version: str) -> Path:
        return self.release(version) / "project"

    def venv(self, version: str) -> Path:
        return self.release(version) / "venv"

    def venv_python(self, version: str) -> Path:
        venv = self.venv(version)
        return (
            venv / "Scripts" / "python.exe" if self.windows else venv / "bin" / "python"
        )

    def release_addin(self, version: str) -> Path:
        return self.release(version) / "addin" / ADDIN_NAME

    def skills_source(self, version: str) -> Path:
        return self.project(version) / "skills"

    @property
    def bin_dir(self) -> Path:
        return self.root / "bin"

    @property
    def launcher(self) -> Path:
        return self.bin_dir / ("camkit.cmd" if self.windows else "camkit")

    @property
    def active_file(self) -> Path:
        return self.root / "active.json"

    @property
    def installed_file(self) -> Path:
        return self.root / "installed.json"

    @property
    def journal_file(self) -> Path:
        return self.root / "setup-journal.json"

    @property
    def backup_dir(self) -> Path:
        return self.root / ".setup-backup"

    @property
    def runtime_dirs(self) -> tuple[Path, ...]:
        """uv-managed CPython, its bin links, uv's cache, add-in records and
        the uv the add-in folder's first start downloads."""
        return (
            self.root / "uv",
            self.root / "python",
            self.root / "python-bin",
            self.root / "uv-cache",
            self.root / "runtime",
        )

    @property
    def workspaces(self) -> Path:
        return self.root / "workspaces"


def fusion_addins_candidates(
    platform: str, home: Path, environ: Mapping[str, str]
) -> tuple[Path, ...]:
    """Per-user AddIns folders: current Fusion name first, then the legacy one."""
    if platform == "darwin":
        base = home / "Library" / "Application Support" / "Autodesk"
    elif platform == "win32":
        appdata = environ.get("APPDATA")
        base = Path(appdata) if appdata else home / "AppData" / "Roaming"
        base = base / "Autodesk"
    else:
        return ()
    return tuple(
        base / name / "API" / "AddIns"
        for name in ("Autodesk Fusion", "Autodesk Fusion 360")
    )


@dataclass(frozen=True, slots=True)
class AddinsDir:
    path: Path
    discovered: bool
    """Fusion already had this folder, so it scans it on its next start."""


def find_addins_dir(
    platform: str, home: Path, environ: Mapping[str, str]
) -> AddinsDir | None:
    """The existing AddIns folder, or one under an existing Fusion data root."""
    candidates = fusion_addins_candidates(platform, home, environ)
    for c in candidates:
        if c.is_dir():
            return AddinsDir(c, discovered=True)
    for c in candidates:
        if c.parent.parent.is_dir():  # .../Autodesk Fusion exists, API/AddIns not
            return AddinsDir(c, discovered=False)
    return None


def skill_base(client: str, home: Path, environ: Mapping[str, str]) -> tuple[Path, str]:
    """A client's personal skills folder and where that choice came from.

    Claude Code honors ``CLAUDE_CONFIG_DIR``. A relative or ``~`` value is
    refused rather than resolved against whatever folder setup runs in.
    """
    if client == "codex":
        return home / ".agents" / "skills", "default"
    config = environ.get("CLAUDE_CONFIG_DIR", "")
    if not config:
        return home / ".claude" / "skills", "default"
    if not Path(config).is_absolute():
        raise InvalidInput(
            "invalid_skills_dir",
            f"CLAUDE_CONFIG_DIR={config!r} is not an absolute path. Set it to one, "
            "or pass --claude-skills-dir <folder>.",
        )
    return Path(config) / "skills", "CLAUDE_CONFIG_DIR"
