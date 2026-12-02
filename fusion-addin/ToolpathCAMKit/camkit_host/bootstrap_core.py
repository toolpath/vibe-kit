"""First-start setup from the add-in folder: what to do, as data. No I/O.

The add-in folder carries ``kit/bundle.json``, the kit wheel and the locked
project. This module decides from that record and ``<kit root>/installed.json``
whether the kit needs installing, and spells out the same steps the setup
launcher (``packaging/launchers``) runs, with the same uv environment. The
shell in ``bootstrap`` downloads uv and runs them.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import PurePath, PurePosixPath
from typing import Literal

Platform = Literal["macos-arm64", "windows-x64"]
StateName = Literal[
    "ready", "needed", "upgrade", "other_copy", "folder_outdated", "unsupported"
]
Mode = Literal["addin", "plugin"]
"""``addin``: the add-in folder sets the kit up and is used in place.
``plugin``: the Claude Code plugin sets it up, the add-in is copied into
Fusion's add-ins folder and Claude Code's skills come from the plugin."""

KIT_DIR = "kit"
PACKAGE = "toolpath-cam-kit"
_VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]*")
_PYTHON_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_DROPPED = ("VIRTUAL_ENV", "CONDA_PREFIX", "PYTHONHOME", "PYTHONPATH", "CAMKIT_HOME")


def platform_key(sys_platform: str, machine: str) -> Platform | None:
    """The bundle's platform name for this machine, or None when unsupported."""
    if sys_platform == "darwin" and machine == "arm64":
        return "macos-arm64"
    if sys_platform == "win32" and machine.upper() in ("AMD64", "X86_64"):
        return "windows-x64"
    return None


# -- kit/bundle.json ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class UvTarget:
    archive: str
    sha256: str
    binary: str
    """Path of the uv executable inside the archive."""


@dataclass(frozen=True, slots=True)
class Bundle:
    """The parts of ``kit/bundle.json`` setup uses."""

    version: str
    python_version: str
    wheel_file: str
    """Relative to the ``kit`` folder: ``wheel/<name>.whl``."""
    wheel_sha256: str
    uv_version: str
    uv_base_url: str
    uv_platforms: Mapping[str, UvTarget]


def _obj(value: object, where: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{where} is not an object")
    return value


def _str(
    d: Mapping[str, object],
    key: str,
    where: str,
    pattern: re.Pattern[str] | None = None,
) -> str:
    value = d.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"{where}.{key} is not a non-empty string")
    if pattern is not None and not pattern.fullmatch(value):
        raise ValueError(f"{where}.{key} is malformed: {value!r}")
    return value


def safe_relative(name: str) -> bool:
    """A relative POSIX path that stays inside its folder."""
    path = PurePosixPath(name)
    return (
        bool(name)
        and "\\" not in name
        and ":" not in name
        and not path.is_absolute()
        and ".." not in path.parts
    )


def parse_bundle(raw: object) -> Bundle:
    """Read the folder build's ``kit/bundle.json``. Raises ValueError."""
    d = _obj(raw, "bundle")
    version = _str(d, "version", "bundle", _VERSION)
    if ".." in version:
        raise ValueError(f"bundle.version is malformed: {version!r}")
    wheel = _obj(d.get("wheel"), "bundle.wheel")
    wheel_file = _str(wheel, "file", "bundle.wheel")
    parts = PurePosixPath(wheel_file).parts
    if not (
        safe_relative(wheel_file)
        and len(parts) == 2
        and parts[0] == "wheel"
        and parts[1].endswith(".whl")
    ):
        raise ValueError(f"bundle.wheel.file is malformed: {wheel_file!r}")
    uv = _obj(d.get("uv"), "bundle.uv")
    base_url = _str(uv, "base_url", "bundle.uv")
    if not base_url.startswith("https://"):
        raise ValueError("bundle.uv.base_url is not https")
    platforms: dict[str, UvTarget] = {}
    for name, value in _obj(uv.get("platforms"), "bundle.uv.platforms").items():
        where = f"bundle.uv.platforms.{name}"
        t = _obj(value, where)
        target = UvTarget(
            _str(t, "archive", where),
            _str(t, "sha256", where, _SHA256),
            _str(t, "binary", where),
        )
        if not safe_relative(target.binary) or "/" in target.archive:
            raise ValueError(f"{where} names an unsafe path")
        platforms[name] = target
    return Bundle(
        version=version,
        python_version=_str(d, "python_version", "bundle", _PYTHON_VERSION),
        wheel_file=wheel_file,
        wheel_sha256=_str(wheel, "sha256", "bundle.wheel", _SHA256),
        uv_version=_str(uv, "version", "bundle.uv", _VERSION),
        uv_base_url=base_url.rstrip("/"),
        uv_platforms=platforms,
    )


# -- install state --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class State:
    name: StateName
    message: str


def at_least(have: str, want: str) -> bool:
    """``have`` is ``want`` or newer. Dotted integers compare by number; any
    other version only equals itself."""
    if have == want:
        return True
    a, b = have.split("."), want.split(".")
    if not all(p.isdigit() for p in (*a, *b)):
        return False
    return [int(p) for p in a] >= [int(p) for p in b]


def _always(_path: PurePath) -> bool:
    return True


def install_state(
    folder: PurePath,
    bundle: Bundle,
    installed: object | None,
    platform: Platform | None,
    *,
    mode: Mode = "addin",
    addin_exists: Callable[[PurePath], bool] = _always,
) -> State:
    """Compare ``installed.json`` (parsed, or None) with this folder's kit.

    ``addin_exists`` says whether the recorded add-in folder is still on disk
    (the shell looks). A recorded add-in that is gone, or still pending,
    blocks nothing. Raises ValueError when ``installed`` does not have the
    recorded shape.
    """
    if platform is None or platform not in bundle.uv_platforms:
        return State(
            "unsupported",
            "Toolpath CAM Kit runs on macOS (Apple silicon) and Windows (x64) only.",
        )
    if installed is None:
        return State("needed", f"Toolpath CAM Kit {bundle.version} is not set up yet.")
    d = _obj(installed, "installed")
    addin = _obj(d.get("addin"), "installed.addin")
    version = _str(d, "version", "installed")
    path = type(folder)(_str(addin, "path", "installed.addin"))
    in_place, pending = addin.get("in_place", False), addin.get("pending", False)
    if not isinstance(in_place, bool) or not isinstance(pending, bool):
        raise ValueError("installed.addin.in_place or .pending is not a boolean")
    present = not pending and addin_exists(path)
    if mode == "plugin":
        if at_least(version, bundle.version):
            return State("ready", f"Toolpath CAM Kit {version} is set up.")
        kept = f" Fusion's add-in stays in {path}." if in_place and present else ""
        return State(
            "upgrade",
            f"Toolpath CAM Kit {version} is installed; this plugin has "
            f"{bundle.version}.{kept}",
        )
    if version == bundle.version and path == folder:
        return State("ready", f"Toolpath CAM Kit {version} is set up.")
    if not in_place and path != folder and present:
        return State(
            "other_copy",
            f"Toolpath CAM Kit is already installed for Fusion at {path}. This copy "
            "is not started. Remove one of the two from Scripts and Add-Ins.",
        )
    if version != bundle.version and at_least(version, bundle.version):
        return State(
            "folder_outdated",
            f"The kit on this computer is {version}, newer than this add-in folder "
            f"({bundle.version}). Replace the folder with the one from the {version} "
            "release; nothing was changed.",
        )
    if version != bundle.version:
        return State(
            "upgrade",
            f"Toolpath CAM Kit {version} is installed; this folder has "
            f"{bundle.version}.",
        )
    return State(
        "upgrade", f"Toolpath CAM Kit {version} is set up for another add-in folder."
    )


# -- plan -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Download:
    """Fetch the pinned uv archive, check it, and extract its one binary."""

    url: str
    sha256: str
    member: str
    dest: PurePath
    name: str = "download_uv"
    say: str = "Downloading uv"


@dataclass(frozen=True, slots=True)
class CopyProject:
    """Copy ``source`` to ``staging``, then swap it in as ``final``."""

    source: PurePath
    staging: PurePath
    final: PurePath
    name: str = "copy_project"
    say: str = "Copying the kit files"


@dataclass(frozen=True, slots=True)
class CheckWheel:
    path: PurePath
    sha256: str
    name: str = "check_wheel"
    say: str = "Checking the kit"


@dataclass(frozen=True, slots=True)
class Step:
    """One command, run without a shell."""

    name: str
    argv: tuple[str, ...]
    say: str


Action = Download | CopyProject | CheckWheel | Step


@dataclass(frozen=True, slots=True)
class SkillDirs:
    """Where the skills (and the plugin's copied add-in) go when the kit root
    is not the default one. A folder left None is not passed."""

    claude: PurePath | None
    codex: PurePath | None
    addins: PurePath | None = None
    """Fusion's add-ins folder: only the plugin copies the add-in there."""


@dataclass(frozen=True, slots=True)
class Plan:
    version: str
    kit_root: PurePath
    windows: bool
    actions: tuple[Action, ...]
    """In order; the shell stops at the first failure."""
    log_path: PurePath

    @property
    def steps(self) -> tuple[Step, ...]:
        return tuple(a for a in self.actions if isinstance(a, Step))

    @property
    def download(self) -> Download:
        return next(a for a in self.actions if isinstance(a, Download))

    @property
    def python(self) -> PurePath:
        """The release venv's interpreter."""
        return _venv_python(self.kit_root / "releases" / self.version, self.windows)

    def environment(self, environ: Mapping[str, str]) -> dict[str, str]:
        """``environ`` with the launcher's uv settings: inherited uv and Python
        settings dropped, the kit's own set. ``CAMKIT_HOME`` is the plan's kit
        root, so every step works there (the installer compares its value with
        the default, so the default root needs no target folders)."""
        root = self.kit_root
        release = root / "releases" / self.version
        env = {
            k: v
            for k, v in environ.items()
            if not k.upper().startswith("UV_") and k.upper() not in _DROPPED
        }
        env |= {
            "UV_PYTHON_INSTALL_DIR": str(root / "python"),
            "UV_PYTHON_BIN_DIR": str(root / "python-bin"),
            "UV_PYTHON_INSTALL_BIN": "0",
            "UV_CACHE_DIR": str(root / "uv-cache"),
            "UV_PROJECT_ENVIRONMENT": str(release / "venv"),
            "UV_PYTHON_PREFERENCE": "only-managed",
            "UV_NO_MODIFY_PATH": "1",
            "UV_NO_CONFIG": "1",
            "UV_LINK_MODE": "copy",
            "CAMKIT_HOME": str(root),
        }
        if self.windows:
            env["UV_PYTHON_INSTALL_REGISTRY"] = "0"
        return env


def _venv_python(release: PurePath, windows: bool) -> PurePath:
    venv = release / "venv"
    return venv / "Scripts" / "python.exe" if windows else venv / "bin" / "python"


def skill_base(
    client: Literal["claude", "codex"], home: PurePath, environ: Mapping[str, str]
) -> PurePath:
    """A client's personal skills folder, as ``camkit.install.layout.skill_base``
    resolves it (the add-in can't import camkit). Raises ValueError for a
    relative ``CLAUDE_CONFIG_DIR``."""
    if client == "codex":
        return home / ".agents" / "skills"
    config = environ.get("CLAUDE_CONFIG_DIR", "")
    if not config:
        return home / ".claude" / "skills"
    if not type(home)(config).is_absolute():
        raise ValueError(
            f"CLAUDE_CONFIG_DIR={config!r} is not an absolute path. Set it to one, "
            "or pass --claude-skills-dir <folder>."
        )
    return type(home)(config) / "skills"


def custom_kit_root(kit_root: PurePath, default: PurePath) -> bool:
    """The kit root is not the platform's default (``CAMKIT_HOME`` or
    ``--root`` moved it): setup then needs explicit skill folders, as the
    installer's guard requires."""
    return kit_root != default


def make_plan(
    folder: PurePath,
    kit_root: PurePath,
    platform: Platform,
    bundle: Bundle,
    skill_dirs: SkillDirs | None = None,
    mode: Mode = "addin",
) -> Plan:
    """The launcher's steps for this folder. Paths keep the flavour of
    ``folder`` and ``kit_root`` (pass ``PureWindowsPath`` for Windows).

    ``addin`` uses ``folder`` in place; ``plugin`` copies it into Fusion's
    add-ins folder and writes no Claude Code skills."""
    windows = platform == "windows-x64"
    target = bundle.uv_platforms[platform]
    kit = folder / KIT_DIR
    release = kit_root / "releases" / bundle.version
    project = release / "project"
    uv_binary = kit_root / "uv" / bundle.uv_version / ("uv.exe" if windows else "uv")
    uv = str(uv_binary)
    python = str(_venv_python(release, windows))
    wheel = kit.joinpath(*PurePosixPath(bundle.wheel_file).parts)
    sync = [uv, "sync", "--locked", "--no-dev", "--no-install-project", "--inexact"]
    sync += ["--project", str(project)]
    pip = [uv, "pip", "install", "--offline", "--no-deps"]
    pip += ["--reinstall-package", PACKAGE, "--python", python, str(wheel)]
    setup = [python, "-I", "-m", "camkit.install", "setup", "--bundle", str(kit)]
    setup += ["--version", bundle.version, "--no-input"]
    plugin = mode == "plugin"
    if plugin:
        setup += ["--addin-source", str(folder), "--no-claude-skills"]
    else:
        setup += ["--addin-in-place", str(folder)]
    dirs = skill_dirs or SkillDirs(None, None)
    for flag, value in (
        ("--claude-skills-dir", None if plugin else dirs.claude),
        ("--codex-skills-dir", dirs.codex),
        ("--addins-dir", dirs.addins if plugin else None),
    ):
        if value is not None:
            setup += [flag, str(value)]
    actions: tuple[Action, ...] = (
        Download(
            f"{bundle.uv_base_url}/{target.archive}",
            target.sha256,
            target.binary,
            uv_binary,
        ),
        CopyProject(kit / "project", release / "project.incoming", project),
        Step(
            "python_install",
            (uv, "python", "install", bundle.python_version),
            "Installing Python",
        ),
        Step("sync", tuple(sync), "Installing packages"),
        CheckWheel(wheel, bundle.wheel_sha256),
        Step("install_wheel", tuple(pip), "Installing the kit"),
        Step("setup", tuple(setup), "Finishing setup"),
    )
    return Plan(
        bundle.version,
        kit_root,
        windows,
        actions,
        kit_root / "runtime" / "bootstrap.log",
    )
