"""First start from the add-in folder: the plan (bootstrap_core) and its shell
(bootstrap), with a fake downloader and a fake uv. No network, no real uv."""

from __future__ import annotations

import dataclasses
import functools
import gzip
import hashlib
import importlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from collections.abc import Iterator
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import ModuleType
from typing import TYPE_CHECKING

import pytest
from fusion_fakes import ADDIN_SOURCE, addin_package

if TYPE_CHECKING:  # the add-in's own module, loaded at run time as Fusion does
    from camkit_host.bootstrap_core import Plan

WHEEL = "toolpath_cam_kit-0.2.0-py3-none-any.whl"
WHEEL_BYTES = b"a wheel"
MAC_MEMBER = "uv-aarch64-apple-darwin/uv"
FAKE_UV = b"""#!/bin/sh
echo "fake uv $*"
if [ "$1" = "sync" ] && [ -n "$FAIL_SYNC" ]; then echo "no network" >&2; exit 3; fi
"""


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _tar(member: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as t,
    ):
        info = tarfile.TarInfo(member)
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


ARCHIVE = _tar(MAC_MEMBER, FAKE_UV)
MAC = {"sys_platform": "darwin", "machine": "arm64"}


def bundle_raw(archive: bytes = ARCHIVE) -> dict[str, object]:
    """``kit/bundle.json`` as ``build_dist --folder`` writes it."""
    return {
        "name": "toolpath-cam-kit",
        "version": "0.2.0",
        "platform": "any",
        "python_version": "3.13.16",
        "wheel": {"file": f"wheel/{WHEEL}", "sha256": _sha(WHEEL_BYTES)},
        "uv": {
            "version": "0.13.1",
            "base_url": "https://example.invalid/uv/0.13.1",
            "platforms": {
                "macos-arm64": {
                    "archive": "uv-aarch64-apple-darwin.tar.gz",
                    "sha256": _sha(archive),
                    "binary": MAC_MEMBER,
                },
                "windows-x64": {
                    "archive": "uv-x86_64-pc-windows-msvc.zip",
                    "sha256": "0" * 64,
                    "binary": "uv.exe",
                },
            },
        },
    }


@pytest.fixture
def mods(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[ModuleType, ModuleType]]:
    with addin_package(monkeypatch, ADDIN_SOURCE) as package:
        core = importlib.import_module(f"{package}.camkit_host.bootstrap_core")
        shell = importlib.import_module(f"{package}.camkit_host.bootstrap")
        yield core, shell


def _installed(version: str, path: object, in_place: bool | None) -> dict[str, object]:
    addin: dict[str, object] = {"path": str(path), "files": {}, "discovered": True}
    if in_place is not None:
        addin["in_place"] = in_place
    return {"schema": 1, "version": version, "addin": addin}


# -- core -------------------------------------------------------------------------


def test_platform_keys(mods: tuple[ModuleType, ModuleType]) -> None:
    core, _ = mods
    assert core.platform_key("darwin", "arm64") == "macos-arm64"
    assert core.platform_key("win32", "AMD64") == "windows-x64"
    assert core.platform_key("darwin", "x86_64") is None
    assert core.platform_key("linux", "x86_64") is None


def test_every_install_state(mods: tuple[ModuleType, ModuleType]) -> None:
    core, _ = mods
    folder = PurePosixPath("/Users/me/Downloads/ToolpathCAMKit")
    elsewhere = PurePosixPath("/Users/me/Desktop/ToolpathCAMKit")
    copied = PurePosixPath("/Users/me/Library/Autodesk/AddIns/ToolpathCAMKit")
    bundle = core.parse_bundle(bundle_raw())

    def state(installed: object, platform: str | None = "macos-arm64") -> str:
        result = core.install_state(folder, bundle, installed, platform)
        assert result.message
        return str(result.name)

    assert state(None) == "needed"
    assert state(_installed("0.2.0", folder, True)) == "ready"
    assert state(_installed("0.1.0", folder, True)) == "upgrade"
    assert state(_installed("0.2.0", elsewhere, True)) == "upgrade"
    assert state(_installed("0.1.0", elsewhere, True)) == "upgrade"
    # An installed.json from before the field existed records a copied add-in.
    assert state(_installed("0.2.0", copied, None)) == "other_copy"
    assert state(_installed("0.2.0", copied, False)) == "other_copy"
    other = core.install_state(
        folder, bundle, _installed("0.1.0", copied, None), "macos-arm64"
    )
    assert other.message == (
        f"Toolpath CAM Kit is already installed for Fusion at {copied}. This copy "
        "is not started. Remove one of the two from Scripts and Add-Ins."
    )
    assert state(None, None) == "unsupported"
    with pytest.raises(ValueError):
        state({"version": "0.2.0"})


def test_a_newer_kit_is_never_set_up_from_an_older_folder(
    mods: tuple[ModuleType, ModuleType],
) -> None:
    core, _ = mods
    folder = PurePosixPath("/Users/me/Downloads/ToolpathCAMKit")
    bundle = core.parse_bundle(bundle_raw())
    for path in (folder, PurePosixPath("/Users/me/Desktop/ToolpathCAMKit")):
        state = core.install_state(
            folder, bundle, _installed("0.10.0", path, True), "macos-arm64"
        )
        assert state == core.State(
            "folder_outdated",
            "The kit on this computer is 0.10.0, newer than this add-in folder "
            "(0.2.0). Replace the folder with the one from the 0.10.0 release; "
            "nothing was changed.",
        )
    # The plugin never downgrades either: an older plugin uses the newer kit.
    plugin = core.install_state(
        folder, bundle, _installed("0.10.0", folder, True), "macos-arm64", mode="plugin"
    )
    assert plugin.name == "ready"


def test_bundle_paths_must_stay_inside(mods: tuple[ModuleType, ModuleType]) -> None:
    core, _ = mods
    for where, key, value in (
        (("uv", "platforms", "macos-arm64"), "binary", "../uv"),
        (("uv", "platforms", "macos-arm64"), "binary", "/bin/uv"),
        (("uv",), "base_url", "http://example.invalid/uv"),
        (("wheel",), "file", "../../evil.whl"),
        ((), "version", "../0.2.0"),
    ):
        raw = bundle_raw()
        table = json.loads(json.dumps(raw))
        node = table
        for name in where:
            node = node[name]
        node[key] = value
        with pytest.raises(ValueError):
            core.parse_bundle(table)


def test_macos_plan_runs_the_launchers_commands(
    mods: tuple[ModuleType, ModuleType],
) -> None:
    core, _ = mods
    folder = PurePosixPath("/Users/me/Downloads/ToolpathCAMKit")
    root = PurePosixPath("/Users/me/Library/Application Support/Toolpath/CAMKit")
    plan = core.make_plan(folder, root, "macos-arm64", core.parse_bundle(bundle_raw()))
    uv = f"{root}/uv/0.13.1/uv"
    python = f"{root}/releases/0.2.0/venv/bin/python"
    wheel = f"{folder}/kit/wheel/{WHEEL}"
    assert str(plan.python) == python
    assert [a.name for a in plan.actions] == [
        "download_uv",
        "copy_project",
        "python_install",
        "sync",
        "check_wheel",
        "install_wheel",
        "setup",
    ]
    assert [s.argv for s in plan.steps] == [
        (uv, "python", "install", "3.13.16"),
        (uv, "sync", "--locked", "--no-dev", "--no-install-project", "--inexact",
         "--project", f"{root}/releases/0.2.0/project"),
        (uv, "pip", "install", "--offline", "--no-deps",
         "--reinstall-package", "toolpath-cam-kit", "--python", python, wheel),
        (python, "-I", "-m", "camkit.install", "setup", "--bundle", f"{folder}/kit",
         "--version", "0.2.0", "--no-input", "--addin-in-place", str(folder)),
    ]  # fmt: skip
    assert [s.say for s in plan.steps] == [
        "Installing Python",
        "Installing packages",
        "Installing the kit",
        "Finishing setup",
    ]
    download = plan.download
    assert download.url == (
        "https://example.invalid/uv/0.13.1/uv-aarch64-apple-darwin.tar.gz"
    )
    assert (download.sha256, download.member) == (_sha(ARCHIVE), MAC_MEMBER)
    assert str(download.dest) == uv
    copy = plan.actions[1]
    assert (str(copy.source), str(copy.staging), str(copy.final)) == (
        f"{folder}/kit/project",
        f"{root}/releases/0.2.0/project.incoming",
        f"{root}/releases/0.2.0/project",
    )
    check = plan.actions[4]
    assert (str(check.path), check.sha256) == (wheel, _sha(WHEEL_BYTES))
    assert str(plan.log_path) == f"{root}/runtime/bootstrap.log"

    environ = {
        "PATH": "/usr/bin",
        "HOME": "/Users/me",
        "UV_INDEX_URL": "https://elsewhere.invalid",
        "UV_PYTHON": "/opt/python",
        "VIRTUAL_ENV": "/x",
        "CONDA_PREFIX": "/y",
        "PYTHONHOME": "/z",
        "PYTHONPATH": "/w",
    }
    assert plan.environment(environ) == {
        "PATH": "/usr/bin",
        "HOME": "/Users/me",
        "UV_PYTHON_INSTALL_DIR": f"{root}/python",
        "UV_PYTHON_BIN_DIR": f"{root}/python-bin",
        "UV_PYTHON_INSTALL_BIN": "0",
        "UV_CACHE_DIR": f"{root}/uv-cache",
        "UV_PROJECT_ENVIRONMENT": f"{root}/releases/0.2.0/venv",
        "UV_PYTHON_PREFERENCE": "only-managed",
        "UV_NO_MODIFY_PATH": "1",
        "UV_NO_CONFIG": "1",
        "UV_LINK_MODE": "copy",
        "CAMKIT_HOME": str(root),
    }


def test_windows_plan_uses_windows_paths_and_no_registry(
    mods: tuple[ModuleType, ModuleType],
) -> None:
    core, _ = mods
    folder = PureWindowsPath(r"C:\Users\me\Downloads\ToolpathCAMKit")
    root = PureWindowsPath(r"C:\Users\me\AppData\Local\Toolpath\CAMKit")
    plan = core.make_plan(folder, root, "windows-x64", core.parse_bundle(bundle_raw()))
    uv = rf"{root}\uv\0.13.1\uv.exe"
    python = rf"{root}\releases\0.2.0\venv\Scripts\python.exe"
    wheel = rf"{folder}\kit\wheel\{WHEEL}"
    assert str(plan.python) == python
    assert [s.argv for s in plan.steps] == [
        (uv, "python", "install", "3.13.16"),
        (uv, "sync", "--locked", "--no-dev", "--no-install-project", "--inexact",
         "--project", rf"{root}\releases\0.2.0\project"),
        (uv, "pip", "install", "--offline", "--no-deps",
         "--reinstall-package", "toolpath-cam-kit", "--python", python, wheel),
        (python, "-I", "-m", "camkit.install", "setup", "--bundle", rf"{folder}\kit",
         "--version", "0.2.0", "--no-input", "--addin-in-place", str(folder)),
    ]  # fmt: skip
    assert plan.download.url.endswith("/uv-x86_64-pc-windows-msvc.zip")
    assert plan.download.member == "uv.exe"
    env = plan.environment(
        {"Path": r"C:\Windows", "uv_cache_dir": "x", "camkit_home": "elsewhere"}
    )
    assert env == {
        "Path": r"C:\Windows",
        "UV_PYTHON_INSTALL_DIR": rf"{root}\python",
        "UV_PYTHON_BIN_DIR": rf"{root}\python-bin",
        "UV_PYTHON_INSTALL_BIN": "0",
        "UV_PYTHON_INSTALL_REGISTRY": "0",
        "UV_CACHE_DIR": rf"{root}\uv-cache",
        "UV_PROJECT_ENVIRONMENT": rf"{root}\releases\0.2.0\venv",
        "UV_PYTHON_PREFERENCE": "only-managed",
        "UV_NO_MODIFY_PATH": "1",
        "UV_NO_CONFIG": "1",
        "UV_LINK_MODE": "copy",
        "CAMKIT_HOME": str(root),
    }


def test_a_custom_kit_root_passes_the_skill_folders(
    mods: tuple[ModuleType, ModuleType], tmp_path: Path
) -> None:
    core, shell = mods
    folder, home = _folder(tmp_path), tmp_path / "home"
    dirs = core.SkillDirs(tmp_path / "claude", tmp_path / "codex")
    # A root that is not the default one, with or without CAMKIT_HOME.
    for environ in ({"CAMKIT_HOME": str(tmp_path / "root")}, {}):
        refused = shell.prepare(
            folder, tmp_path / "root", environ=environ, home=home, **MAC
        )
        assert refused.code == "targets_required"
    prepared = shell.prepare(
        folder, tmp_path / "root", environ={}, skill_dirs=dirs, home=home, **MAC
    )
    assert prepared.state.name == "needed"
    assert prepared.plan.steps[-1].argv[-4:] == (
        "--claude-skills-dir",
        str(tmp_path / "claude"),
        "--codex-skills-dir",
        str(tmp_path / "codex"),
    )
    assert prepared.plan.environment({})["CAMKIT_HOME"] == str(tmp_path / "root")
    # The default root needs no folders, even with CAMKIT_HOME naming it.
    root = home / "Library" / "Application Support" / "Toolpath" / "CAMKit"
    for environ in ({}, {"CAMKIT_HOME": str(root)}):
        default = shell.prepare(folder, root, environ=environ, home=home, **MAC)
        assert default.plan.steps[-1].argv[-1] == str(folder)


def test_camkit_home_at_the_default_root_needs_no_target_folders(
    mods: tuple[ModuleType, ModuleType], tmp_path: Path
) -> None:
    # Plan.environment always sets CAMKIT_HOME; the installer's guard looks
    # at its value, so the default root stays the default one.
    from camkit.install.installer import Env, custom_root
    from camkit.install.layout import Layout

    core, _ = mods
    home = tmp_path / "home"
    root = home / "Library" / "Application Support" / "Toolpath" / "CAMKit"
    bundle = core.parse_bundle(bundle_raw())
    for kit_root, custom in ((root, False), (tmp_path / "scratch", True)):
        plan = core.make_plan(tmp_path / "f", kit_root, "macos-arm64", bundle)
        environ = plan.environment({})
        env = Env(
            layout=Layout(Path(environ["CAMKIT_HOME"]), "darwin"),
            home=home,
            environ=environ,
            out=print,
            self_check=lambda *_a: None,
        )
        assert custom_root(env) is custom


# -- shell ------------------------------------------------------------------------


def _folder(tmp_path: Path, raw: dict[str, object] | None = None) -> Path:
    folder = tmp_path / "Downloads" / "ToolpathCAMKit"
    kit = folder / "kit"
    (kit / "wheel").mkdir(parents=True)
    (kit / "wheel" / WHEEL).write_bytes(WHEEL_BYTES)
    (kit / "project" / "skills").mkdir(parents=True)
    (kit / "project" / "pyproject.toml").write_text("[project]\n")
    (kit / "bundle.json").write_text(json.dumps(raw or bundle_raw()))
    return folder


class Net:
    """Stands in for the https download."""

    def __init__(self, data: bytes = ARCHIVE, error: Exception | None = None) -> None:
        self.data, self.error = data, error
        self.urls: list[str] = []

    def __call__(self, url: str) -> bytes:
        self.urls.append(url)
        if self.error is not None:
            raise self.error
        return self.data


def _plan(shell: ModuleType, tmp_path: Path) -> Plan:
    dirs = shell.core.SkillDirs(tmp_path / "claude", tmp_path / "codex")
    prepared = shell.prepare(
        _folder(tmp_path), tmp_path / "root", environ={}, skill_dirs=dirs, **MAC
    )
    plan: Plan = prepared.plan
    return plan


def test_prepare_reports_a_broken_bundle_and_installed_record(
    mods: tuple[ModuleType, ModuleType], tmp_path: Path
) -> None:
    _, shell = mods
    folder = _folder(tmp_path)
    (folder / "kit" / "bundle.json").write_text("{")
    assert shell.prepare(folder, tmp_path / "root", **MAC).code == "bundle_invalid"
    (folder / "kit" / "bundle.json").write_text(json.dumps(bundle_raw()))
    (tmp_path / "root").mkdir()
    (tmp_path / "root" / "installed.json").write_text("[]")
    assert shell.prepare(folder, tmp_path / "root", **MAC).code == "installed_invalid"
    linux = shell.prepare(
        folder, tmp_path / "x", sys_platform="linux", machine="x86_64"
    )
    assert linux.state.name == "unsupported" and linux.plan is None


@pytest.mark.skipif(sys.platform == "win32", reason="the fake uv is a shell script")
def test_run_installs_uv_and_runs_every_step(
    mods: tuple[ModuleType, ModuleType], tmp_path: Path
) -> None:
    _, shell = mods
    plan = _plan(shell, tmp_path)
    python = tmp_path / "root" / "releases" / "0.2.0" / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\necho "fake python $*"\n')
    python.chmod(0o755)
    said: list[str] = []
    net = Net()
    log = tmp_path / "root" / "runtime" / "bootstrap.log"
    result = shell.run(plan, said.append, log, fetch=net, environ={"PATH": "/bin"})
    assert result.ok, result.message
    assert said == [
        "Downloading uv",
        "Copying the kit files",
        "Installing Python",
        "Installing packages",
        "Checking the kit",
        "Installing the kit",
        "Finishing setup",
    ]
    assert net.urls == [plan.download.url]
    uv = tmp_path / "root" / "uv" / "0.13.1" / "uv"
    assert uv.read_bytes() == FAKE_UV and os.access(uv, os.X_OK)
    project = tmp_path / "root" / "releases" / "0.2.0" / "project"
    assert (project / "pyproject.toml").read_text() == "[project]\n"
    assert not (project.parent / "project.incoming").exists()
    text = log.read_text()
    assert "fake uv python install 3.13.16" in text
    assert "fake uv sync --locked" in text
    assert "fake python -I -m camkit.install setup" in text


@pytest.mark.skipif(sys.platform == "win32", reason="the fake uv is a shell script")
def test_a_failing_step_stops_the_run_and_names_it(
    mods: tuple[ModuleType, ModuleType], tmp_path: Path
) -> None:
    _, shell = mods
    plan = _plan(shell, tmp_path)
    said: list[str] = []
    log = tmp_path / "bootstrap.log"
    result = shell.run(
        plan, said.append, log, fetch=Net(), environ={"PATH": "/bin", "FAIL_SYNC": "1"}
    )
    assert (result.code, result.step, result.exit_code) == ("step_failed", "sync", 3)
    assert result.log_path == log and str(log) in result.message
    assert said[-1] == "Installing packages" and "Installing the kit" not in said
    assert "no network" in log.read_text()


def test_a_digest_mismatch_stops_before_extracting(
    mods: tuple[ModuleType, ModuleType], tmp_path: Path
) -> None:
    _, shell = mods
    plan = _plan(shell, tmp_path)
    said: list[str] = []
    result = shell.run(plan, said.append, tmp_path / "log", fetch=Net(ARCHIVE + b"x"))
    assert (result.code, result.step) == ("digest_mismatch", "download_uv")
    assert said == ["Downloading uv"]
    assert not (tmp_path / "root" / "uv").exists()
    assert not (tmp_path / "root" / "releases").exists()


def test_a_download_failure_is_a_result(
    mods: tuple[ModuleType, ModuleType], tmp_path: Path
) -> None:
    _, shell = mods
    plan = _plan(shell, tmp_path)
    result = shell.run(
        plan, lambda _s: None, tmp_path / "log", fetch=Net(error=OSError("offline"))
    )
    assert result.code == "download_failed" and "offline" in result.message
    with pytest.raises(ValueError):
        shell.https_fetch("http://example.invalid/uv.tar.gz")


def test_an_archive_member_outside_its_folder_is_refused(
    mods: tuple[ModuleType, ModuleType], tmp_path: Path
) -> None:
    _, shell = mods
    evil = _tar("../uv", b"#!/bin/sh\n")
    plan = _plan(shell, tmp_path)
    download = dataclasses.replace(plan.download, member="../uv", sha256=_sha(evil))
    plan = dataclasses.replace(plan, actions=(download, *plan.actions[1:]))
    result = shell.run(plan, lambda _s: None, tmp_path / "log", fetch=Net(evil))
    assert (result.code, result.step) == ("extract_failed", "download_uv")
    assert not (tmp_path / "root" / "uv").exists()
    assert not (tmp_path / "root" / "uv" / "0.13.1").exists()


def test_a_wheel_that_does_not_match_is_not_installed(
    mods: tuple[ModuleType, ModuleType], tmp_path: Path
) -> None:
    _, shell = mods
    plan = _plan(shell, tmp_path)
    (tmp_path / "Downloads" / "ToolpathCAMKit" / "kit" / "wheel" / WHEEL).write_bytes(
        b"tampered"
    )
    said: list[str] = []
    steps = [a for a in plan.actions if a.name in ("check_wheel", "install_wheel")]
    plan = dataclasses.replace(plan, actions=tuple(steps))
    result = shell.run(plan, said.append, tmp_path / "log", fetch=Net())
    assert (result.code, result.step) == ("digest_mismatch", "check_wheel")
    assert said == ["Checking the kit"]


# -- the Claude Code plugin (mode="plugin") and the script entry -------------------


def test_a_copied_addin_is_ready_for_itself_and_a_missing_one_blocks_nothing(
    mods: tuple[ModuleType, ModuleType],
) -> None:
    core, _ = mods
    copied = PurePosixPath("/Users/me/Library/Autodesk/AddIns/ToolpathCAMKit")
    elsewhere = PurePosixPath("/Users/me/Downloads/ToolpathCAMKit")
    bundle = core.parse_bundle(bundle_raw())

    def state(folder: PurePosixPath, installed: object, exists: bool = True) -> str:
        result = core.install_state(
            folder, bundle, installed, "macos-arm64", addin_exists=lambda _p: exists
        )
        return str(result.name)

    # The plugin copied the add-in into AddIns; that copy starts in Fusion.
    assert state(copied, _installed("0.2.0", copied, False)) == "ready"
    assert state(elsewhere, _installed("0.2.0", copied, False)) == "other_copy"
    # The recorded copy was deleted: this folder may set the kit up.
    assert state(elsewhere, _installed("0.2.0", copied, False), False) == "upgrade"
    assert state(elsewhere, _installed("0.1.0", copied, False), False) == "upgrade"
    pending = _installed("0.2.0", copied, False)
    pending["addin"]["pending"] = True  # type: ignore[index]
    assert state(elsewhere, pending) == "upgrade"


def test_the_plugin_is_ready_at_its_version_or_newer_from_any_folder(
    mods: tuple[ModuleType, ModuleType],
) -> None:
    core, _ = mods
    plugin = PurePosixPath("/Users/me/.claude/plugins/cache/vibe-kit/vibe-kit/0.2.0")
    folder = plugin / "ToolpathCAMKit"
    in_place = PurePosixPath("/Users/me/Downloads/ToolpathCAMKit")
    bundle = core.parse_bundle(bundle_raw())

    def state(installed: object) -> tuple[str, str]:
        result = core.install_state(
            folder, bundle, installed, "macos-arm64", mode="plugin"
        )
        return str(result.name), str(result.message)

    assert state(None)[0] == "needed"
    assert state(_installed("0.2.0", in_place, True))[0] == "ready"
    assert state(_installed("0.10.0", in_place, False))[0] == "ready"
    name, message = state(_installed("0.1.0", in_place, True))
    assert name == "upgrade" and f"Fusion's add-in stays in {in_place}" in message
    assert state(_installed("0.1.9", in_place, False)) == (
        "upgrade",
        "Toolpath CAM Kit 0.1.9 is installed; this plugin has 0.2.0.",
    )
    assert core.at_least("1.10.0", "1.9.9") and not core.at_least("1.9", "1.9.1")
    assert core.at_least("0.2.0rc1", "0.2.0rc1")
    assert not core.at_least("0.3.0rc1", "0.2.0")


def test_the_plugin_plan_copies_the_addin_and_skips_claude_skills(
    mods: tuple[ModuleType, ModuleType],
) -> None:
    core, _ = mods
    folder = PurePosixPath("/plugins/vibe-kit/0.2.0/ToolpathCAMKit")
    root = PurePosixPath("/Users/me/Library/Application Support/Toolpath/CAMKit")
    bundle = core.parse_bundle(bundle_raw())
    plan = core.make_plan(folder, root, "macos-arm64", bundle, mode="plugin")
    python = f"{root}/releases/0.2.0/venv/bin/python"
    assert plan.steps[-1].argv == (
        python, "-I", "-m", "camkit.install", "setup", "--bundle", f"{folder}/kit",
        "--version", "0.2.0", "--no-input", "--addin-source", str(folder),
        "--no-claude-skills",
    )  # fmt: skip
    assert [a.name for a in plan.actions] == [
        a.name for a in core.make_plan(folder, root, "macos-arm64", bundle).actions
    ]
    dirs = core.SkillDirs(PurePosixPath("/c"), PurePosixPath("/x"), PurePosixPath("/a"))
    scratch = core.make_plan(folder, root, "macos-arm64", bundle, dirs, "plugin")
    assert scratch.steps[-1].argv[-4:] == (
        "--codex-skills-dir",
        "/x",
        "--addins-dir",
        "/a",
    )
    addin = core.make_plan(folder, root, "macos-arm64", bundle, dirs)
    assert addin.steps[-1].argv[-4:] == (
        "--claude-skills-dir", "/c", "--codex-skills-dir", "/x",
    )  # fmt: skip


def test_the_script_reports_a_ready_kit_and_a_broken_folder(tmp_path: Path) -> None:
    script = ADDIN_SOURCE / "camkit_host" / "bootstrap.py"
    folder = _folder(tmp_path)
    root = tmp_path / "root"
    root.mkdir()
    installed = _installed("0.2.0", tmp_path / "elsewhere", True)
    (root / "installed.json").write_text(json.dumps(installed))

    def run(*argv: str) -> subprocess.CompletedProcess[str]:
        cmd = [sys.executable, "-I", str(script), *argv, "--root", str(root)]
        return subprocess.run(cmd, capture_output=True, text=True, check=False)

    if sys.platform == "darwin" and os.uname().machine == "arm64":
        ready = run("--folder", str(folder), "--mode", "plugin")
        assert (ready.returncode, ready.stdout) == (0, "")
        assert ready.stderr == "Toolpath CAM Kit 0.2.0 is set up.\n"
        newer = _installed("0.10.0", tmp_path / "elsewhere", True)
        (root / "installed.json").write_text(json.dumps(newer))
        kept = run("--folder", str(folder), "--mode", "addin")
        assert kept.returncode == 0 and "nothing was changed." in kept.stderr
    (folder / "kit" / "bundle.json").write_text("{")
    broken = run("--folder", str(folder), "--mode", "addin")
    assert broken.returncode == 1 and "can't be used" in broken.stderr
    assert run("--folder", str(folder)).returncode == 2  # --mode is required


@pytest.mark.skipif(sys.platform == "win32", reason="the fake uv is a shell script")
def test_the_script_runs_the_plugin_setup_and_says_each_step(
    mods: tuple[ModuleType, ModuleType],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, shell = mods
    folder = _folder(tmp_path)
    root = tmp_path / "root"
    python = root / "releases" / "0.2.0" / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\necho "fake python $* in $CAMKIT_HOME"\n')
    python.chmod(0o755)
    monkeypatch.delenv("CAMKIT_HOME", raising=False)
    monkeypatch.setattr(shell.platform_module, "machine", lambda: "arm64")
    monkeypatch.setattr(shell.sys, "platform", "darwin")
    argv = ["--folder", str(folder), "--mode", "plugin", "--root", str(root)]
    # --root alone moves the kit root: setup needs the target folders.
    assert shell.main(argv, fetch=Net()) == 1
    assert "not the default one" in capsys.readouterr().err
    (tmp_path / "codex").mkdir()
    (tmp_path / "addins").mkdir()
    argv += ["--codex-skills-dir", str(tmp_path / "codex")]
    argv += ["--addins-dir", str(tmp_path / "addins")]
    assert shell.main(argv, fetch=Net()) == 0
    said = capsys.readouterr().err.splitlines()
    assert said[0] == "Toolpath CAM Kit 0.2.0 is not set up yet."
    assert said[1:] == [
        "Downloading uv",
        "Copying the kit files",
        "Installing Python",
        "Installing packages",
        "Checking the kit",
        "Installing the kit",
        "Finishing setup",
        "Toolpath CAM Kit 0.2.0 is set up.",
    ]
    log = (root / "runtime" / "bootstrap.log").read_text()
    assert f"--addin-source {folder} --no-claude-skills" in log
    assert f"--addins-dir {tmp_path / 'addins'} in {root}\n" in log

    (root / "uv" / "0.13.1" / "uv.sha256").unlink()  # else uv is not fetched again
    assert shell.main(argv, fetch=Net(ARCHIVE + b"x")) == 1
    failed = capsys.readouterr().err.splitlines()
    assert "not the pinned" in failed[-2]
    assert failed[-1] == f"The details are in {root / 'runtime' / 'bootstrap.log'}."


# -- uv once, one setup lock, the prompt's folders ---------------------------------


def test_uv_is_fetched_again_only_without_a_matching_sidecar(
    mods: tuple[ModuleType, ModuleType], tmp_path: Path
) -> None:
    _, shell = mods
    download = _plan(shell, tmp_path).download
    uv = tmp_path / "root" / "uv" / "0.13.1" / "uv"
    sidecar = uv.with_name("uv.sha256")
    assert shell._install_uv(download, Net()) is None
    assert sidecar.read_text() == f"{_sha(ARCHIVE)}\n{_sha(FAKE_UV)}\n"
    offline = Net(error=OSError("offline"))
    assert shell._install_uv(download, offline) is None and offline.urls == []
    # A changed binary is fetched again, and replaced.
    uv.write_bytes(FAKE_UV + b"# changed\n")
    net = Net()
    assert shell._install_uv(download, net) is None and net.urls == [download.url]
    assert uv.read_bytes() == FAKE_UV
    # A sidecar from another archive: fetch and verify.
    sidecar.write_text("0" * 64 + f"\n{_sha(FAKE_UV)}\n")
    failed = shell._install_uv(download, offline)
    assert failed.code == "download_failed" and offline.urls == [download.url]
    sidecar.unlink()
    assert shell._install_uv(download, Net(ARCHIVE + b"x")).code == "digest_mismatch"


def test_one_setup_at_a_time(
    mods: tuple[ModuleType, ModuleType], tmp_path: Path
) -> None:
    _, shell = mods
    plan = _plan(shell, tmp_path)
    lock = tmp_path / "root" / "setup.lock"
    lock.mkdir(parents=True)
    (lock / "pid").write_text(f"{os.getpid()}\n")  # alive: a setup is running
    net = Net(error=OSError("offline"))
    busy = shell.run(plan, lambda _s: None, fetch=net)
    assert (busy.code, busy.message) == ("setup_running", shell.SETUP_RUNNING)
    assert net.urls == [] and lock.is_dir()

    # Held by the caller (bin/camkit): not taken, not released; its pid is
    # now this process's, which does the work.
    (lock / "pid").write_text("1\n")
    held = shell.run(plan, lambda _s: None, fetch=net, lock_held=True)
    assert held.code == "download_failed" and lock.is_dir()
    assert (lock / "pid").read_text() == f"{os.getpid()}\n"
    shutil.rmtree(lock)
    gone = shell.run(plan, lambda _s: None, fetch=net, lock_held=True)
    assert gone.code == "setup_running" and net.urls == [plan.download.url]

    # A stale lock (its process has exited) is taken, and released at the end.
    lock.mkdir()
    exited = subprocess.Popen([sys.executable, "-c", ""])
    exited.wait()
    (lock / "pid").write_text(f"{exited.pid}\n")
    assert shell.run(plan, lambda _s: None, fetch=net).code == "download_failed"
    assert not lock.exists()


@pytest.mark.parametrize("windows", [False, True])
def test_skill_folders_resolve_as_the_installer_resolves_them(
    mods: tuple[ModuleType, ModuleType], monkeypatch: pytest.MonkeyPatch, windows: bool
) -> None:
    from camkit.errors import InvalidInput
    from camkit.install import layout

    core, _ = mods
    flavour = PureWindowsPath if windows else PurePosixPath
    monkeypatch.setattr(layout, "Path", flavour)
    home = flavour(r"C:\Users\me" if windows else "/Users/me")
    absolute = r"D:\cfg" if windows else "/cfg"
    for environ in ({}, {"CLAUDE_CONFIG_DIR": absolute}):
        for client in ("claude", "codex"):
            want, _origin = layout.skill_base(client, home, environ)  # type: ignore[arg-type]
            assert core.skill_base(client, home, environ) == want
    relative = {"CLAUDE_CONFIG_DIR": "cfg"}
    with pytest.raises(InvalidInput) as e:
        layout.skill_base("claude", home, relative)  # type: ignore[arg-type]
    with pytest.raises(ValueError) as v:
        core.skill_base("claude", home, relative)
    assert str(v.value) == e.value.message


def test_prepare_names_the_skill_folders_setup_writes(
    mods: tuple[ModuleType, ModuleType], tmp_path: Path
) -> None:
    _, shell = mods
    folder, home = _folder(tmp_path), tmp_path / "home"
    root = home / "Library" / "Application Support" / "Toolpath" / "CAMKit"

    prepare = functools.partial(shell.prepare, folder, root, home=home, **MAC)

    p = prepare(environ={})
    assert p.claude_skills == home / ".claude" / "skills"
    assert p.codex_skills == home / ".agents" / "skills"
    assert p.plan.python == root / "releases" / "0.2.0" / "venv" / "bin" / "python"
    p = prepare(environ={"CLAUDE_CONFIG_DIR": str(tmp_path / "cfg")})
    assert p.claude_skills == tmp_path / "cfg" / "skills"
    assert prepare(environ={"CLAUDE_CONFIG_DIR": "cfg"}).code == "invalid_skills_dir"
    assert prepare(environ={}, mode="plugin").claude_skills is None
    dirs = shell.core.SkillDirs(tmp_path / "c", tmp_path / "x")
    p = prepare(environ={}, skill_dirs=dirs)
    assert (p.claude_skills, p.codex_skills) == (tmp_path / "c", tmp_path / "x")
    # Handed to the plugin: the add-in's setup writes no Claude Code skills.
    installed = _installed("0.1.0", folder, True) | {"claude_skills_from_plugin": True}
    root.mkdir(parents=True)
    (root / "installed.json").write_text(json.dumps(installed))
    p = prepare(environ={})
    assert p.state.name == "upgrade" and p.claude_skills is None
