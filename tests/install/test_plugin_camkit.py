"""The plugin's ``bin/camkit`` in a scratch HOME and kit root, with fake
``curl``, ``uname``, uv and Python. The real ``tar`` and ``shasum`` (or
``sha256sum``) unpack and check the fake uv archive. No network."""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tarfile
from dataclasses import dataclass, replace
from pathlib import Path

import build_dist as bd
import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="bin/camkit is a POSIX shell script"
)

SCRIPT = bd.PLUGIN / "bin" / "camkit"
VERSION = "0.2.0"
MEMBER = "uv-aarch64-apple-darwin/uv"
URL = "https://example.invalid/uv/0.13.1/uv-aarch64-apple-darwin.tar.gz"
FAKE_UV = """#!/bin/sh
echo "uv $* [$UV_PYTHON_INSTALL_DIR] [${UV_INDEX_URL:-}]" >> "$FAKE_LOG"
if [ "$1 $2" = "python find" ]; then echo "$FAKE_PYTHON"; fi
"""
# Stands in for the kit's Python running bootstrap.py: writes the launcher.
FAKE_PYTHON = """#!/bin/sh
printf '%s\\n' "python $*" >> "$FAKE_LOG"
[ -z "$FAKE_BOOTSTRAP_FAILS" ] || { echo "Installing packages failed." >&2; exit 1; }
mkdir -p "$CAMKIT_HOME/bin"
printf '{"version": "%s"}\\n' "$FAKE_VERSION" > "$CAMKIT_HOME/active.json"
cp "$FAKE_LAUNCHER" "$CAMKIT_HOME/bin/camkit"
"""
LAUNCHER = """#!/bin/sh
echo "launcher $*" >> "${FAKE_LAUNCHES:-/dev/null}"
for a in "$@"; do printf '[%s]\\n' "$a"; done
"""
FAKE_CURL = """#!/bin/sh
echo "curl $*" >> "$FAKE_LOG"
while [ $# -gt 0 ]; do
  case $1 in --output) out=$2; shift ;; esac
  shift
done
cp "$FAKE_ARCHIVE" "$out"
"""
FAKE_UNAME = """#!/bin/sh
case $1 in -s) echo "${FAKE_OS:-Darwin}" ;; -m) echo arm64 ;; esac
"""


def _archive() -> bytes:
    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as t,
    ):
        info = tarfile.TarInfo(MEMBER)
        info.size = len(FAKE_UV)
        t.addfile(info, io.BytesIO(FAKE_UV.encode()))
    return buf.getvalue()


def _exe(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


@dataclass
class Plugin:
    tmp: Path
    plugin: Path
    root: Path
    env: dict[str, str]

    @property
    def log(self) -> list[str]:
        path = Path(self.env["FAKE_LOG"])
        return path.read_text().splitlines() if path.exists() else []

    def run(
        self, *args: str, via: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        cmd = [str(via or self.plugin / "bin" / "camkit"), *args]
        return subprocess.run(
            cmd, env=self.env, capture_output=True, text=True, timeout=60, check=False
        )

    def install(self, version: str) -> None:
        """A kit already set up at ``version``."""
        _exe(self.root / "bin" / "camkit", LAUNCHER)
        (self.root / "active.json").write_text(f'{{"version": "{version}"}}\n')


@pytest.fixture
def plugin(tmp_path: Path) -> Plugin:
    archive = _archive()
    plugin = tmp_path / "plugin cache" / "vibe-kit"
    script = SCRIPT.read_bytes().replace(bd.VERSION_MARK, VERSION.encode())
    (plugin / "bin").mkdir(parents=True)
    (plugin / "bin" / "camkit").write_bytes(script)
    (plugin / "bin" / "camkit").chmod(0o755)
    kit = plugin / "ToolpathCAMKit" / "kit"
    (kit / "project").mkdir(parents=True)
    (kit / "project" / ".python-version").write_text("3.13.16\n")
    sha = hashlib.sha256(archive).hexdigest()
    (kit / "uv-pin.macos-arm64").write_text(f"{URL}\n{sha}\n{MEMBER}\n")
    fakes = tmp_path / "fake bin"
    _exe(fakes / "curl", FAKE_CURL)
    _exe(fakes / "uname", FAKE_UNAME)
    (tmp_path / "archive.tar.gz").write_bytes(archive)
    root = tmp_path / "Kit Root's Home"
    env = {
        "PATH": f"{fakes}:/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "CAMKIT_HOME": str(root),
        "UV_INDEX_URL": "https://elsewhere.invalid",
        "FAKE_LOG": str(tmp_path / "calls.log"),
        "FAKE_ARCHIVE": str(tmp_path / "archive.tar.gz"),
        "FAKE_PYTHON": str(_exe(tmp_path / "py thon" / "python", FAKE_PYTHON)),
        "FAKE_LAUNCHER": str(_exe(tmp_path / "launcher", LAUNCHER)),
        "FAKE_VERSION": VERSION,
    }
    return Plugin(tmp_path, plugin, root, env)


def test_the_script_parses() -> None:
    subprocess.run(["sh", "-n", str(SCRIPT)], check=True)


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="no shellcheck")
def test_shellcheck_finds_nothing() -> None:
    subprocess.run(["shellcheck", "-s", "sh", str(SCRIPT)], check=True)


def test_a_set_up_kit_gets_every_argument_intact(plugin: Plugin) -> None:
    plugin.install(VERSION)
    args = ("run", "a b", 'c"d', "$HOME", "")
    done = plugin.run(*args)
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout == "".join(f"[{a}]\n" for a in args)
    assert plugin.log == []  # nothing downloaded, nothing set up

    # Through a symlink, and with a newer kit already installed.
    link = plugin.tmp / "links" / "camkit"
    link.parent.mkdir()
    link.symlink_to(plugin.plugin / "bin" / "camkit")
    plugin.install("0.10.0")
    assert plugin.run("doctor", via=link).stdout == "[doctor]\n"
    assert plugin.log == []


def test_first_use_downloads_uv_sets_up_and_runs_the_command(plugin: Plugin) -> None:
    plugin.install("0.1.9")  # older than the plugin: set up again
    done = plugin.run("context", "--json")
    assert done.returncode == 0, done.stderr
    assert done.stdout == "[context]\n[--json]\n"
    assert done.stderr.splitlines() == [
        f"camkit: setting up Toolpath CAM Kit {VERSION} (first use, about a minute; "
        "if this command is cut off, run it again and it continues).",
        "camkit: Downloading uv",
        "camkit: Installing Python 3.13.16",
    ]
    uv = plugin.root / "uv" / "0.13.1" / "uv"
    assert uv.read_text() == FAKE_UV and os.access(uv, os.X_OK)
    # The sidecar bootstrap.py reads to skip downloading uv again.
    sha = hashlib.sha256(_archive()).hexdigest()
    binary = hashlib.sha256(FAKE_UV.encode()).hexdigest()
    sidecar = plugin.root / "uv" / "0.13.1" / "uv.sha256"
    assert sidecar.read_text() == f"{sha}\n{binary}\n"
    folder = plugin.plugin / "ToolpathCAMKit"
    calls = plugin.log
    assert calls[0].startswith("curl ") and "--proto =https" in calls[0]
    # The kit's own uv settings; the caller's UV_INDEX_URL is dropped.
    assert calls[1:3] == [
        f"uv python install 3.13.16 [{plugin.root}/python] []",
        f"uv python find 3.13.16 [{plugin.root}/python] []",
    ]
    assert calls[3] == (
        f"python -I {folder}/camkit_host/bootstrap.py --folder {folder} "
        f"--mode plugin --root {plugin.root} --lock-held"
    )
    assert not (plugin.root / "setup.lock").exists()
    assert not list((plugin.root / "uv" / "0.13.1").glob(".download*"))

    # Set up now: the next call goes straight through.
    again = plugin.run("doctor")
    assert again.stdout == "[doctor]\n" and len(plugin.log) == len(calls)


def test_uv_is_reused_only_while_its_sidecar_proves_it(plugin: Plugin) -> None:
    def setup_again() -> list[str]:
        (plugin.root / "active.json").unlink()
        Path(plugin.env["FAKE_LOG"]).unlink()
        done = plugin.run("doctor")
        assert done.returncode == 0, done.stderr
        return [line.split()[0] for line in plugin.log]

    assert plugin.run("doctor").returncode == 0
    assert setup_again() == ["uv", "uv", "python"]  # no curl: uv reused
    uv = plugin.root / "uv" / "0.13.1" / "uv"
    uv.write_text(FAKE_UV + "# changed\n")
    assert setup_again() == ["curl", "uv", "uv", "python"]
    assert uv.read_text() == FAKE_UV


def test_a_digest_mismatch_installs_nothing(plugin: Plugin) -> None:
    Path(plugin.env["FAKE_ARCHIVE"]).write_bytes(_archive() + b"x")
    done = plugin.run("doctor")
    assert done.returncode == 1 and done.stdout == ""
    assert "not the pinned" in done.stderr.splitlines()[-1]
    assert not (plugin.root / "uv" / "0.13.1" / "uv").exists()
    assert not any(line.startswith("python") for line in plugin.log)
    assert not (plugin.root / "setup.lock").exists()


def test_a_failed_setup_stops_before_the_command(plugin: Plugin) -> None:
    plugin.env["FAKE_BOOTSTRAP_FAILS"] = "1"
    done = plugin.run("doctor")
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr.splitlines()[-1] == "Installing packages failed."
    assert not (plugin.root / "setup.lock").exists()


def test_a_second_call_during_setup_refuses_and_a_stale_lock_is_taken(
    plugin: Plugin,
) -> None:
    lock = plugin.root / "setup.lock"
    lock.mkdir(parents=True)
    (lock / "pid").write_text(f"{os.getpid()}\n")  # alive: setup is running
    done = plugin.run("doctor")
    assert done.returncode == 1 and done.stdout == ""
    assert done.stderr == (
        "camkit: Another camkit call is setting up Toolpath CAM Kit; "
        "try again in a minute.\n"
    )
    assert plugin.log == [] and lock.is_dir()

    gone = subprocess.Popen(["true"])
    gone.wait()
    (lock / "pid").write_text(f"{gone.pid}\n")  # that process has exited
    assert plugin.run("doctor").stdout == "[doctor]\n"
    assert not lock.exists()


def test_an_unsupported_system_is_refused(plugin: Plugin) -> None:
    plugin.env["FAKE_OS"] = "Linux"
    done = plugin.run("doctor")
    assert done.returncode == 1 and done.stdout == ""
    assert done.stderr == (
        "camkit: Toolpath CAM Kit runs on macOS (Apple silicon) and Windows (x64) "
        "only.\n"
    )


def test_claude_skills_are_handed_to_the_plugin_once(plugin: Plugin) -> None:
    launches = plugin.tmp / "launches.log"
    plugin.env["FAKE_LAUNCHES"] = str(launches)
    plugin.install(VERSION)
    done = plugin.run("doctor")
    assert (done.returncode, done.stdout) == (0, "[doctor]\n")
    assert launches.read_text().splitlines() == [
        "launcher install-skills --from-plugin --yes",
        "launcher doctor",
    ]
    launches.unlink()
    installed = '{\n  "schema": 1,\n  "claude_skills_from_plugin": true\n}\n'
    (plugin.root / "installed.json").write_text(installed)
    assert plugin.run("doctor").stdout == "[doctor]\n"
    assert launches.read_text().splitlines() == ["launcher doctor"]


def test_a_pending_addin_is_installed_once_fusion_has_its_folder(
    plugin: Plugin,
) -> None:
    launches = plugin.tmp / "launches.log"
    plugin.env["FAKE_LAUNCHES"] = str(launches)
    plugin.install(VERSION)
    installed = (
        '{\n  "addin": {\n    "pending": true\n  },\n'
        '  "claude_skills_from_plugin": true\n}\n'
    )
    (plugin.root / "installed.json").write_text(installed)
    assert plugin.run("doctor").stdout == "[doctor]\n"
    assert launches.read_text().splitlines() == ["launcher doctor"]  # no Fusion yet
    launches.unlink()
    autodesk = Path(plugin.env["HOME"], "Library", "Application Support", "Autodesk")
    (autodesk / "Autodesk Fusion 360" / "API" / "AddIns").mkdir(parents=True)
    done = plugin.run("doctor")
    assert (done.returncode, done.stdout, done.stderr) == (0, "[doctor]\n", "")
    assert launches.read_text().splitlines() == [
        "launcher repair --json",
        "launcher doctor",
    ]


def test_the_scripts_patterns_match_what_the_kit_writes() -> None:
    from camkit.install.state import Installed, OwnedTree, dump

    pattern = re.search(r"^from_plugin='(.*)'$", SCRIPT.read_text(), re.M)
    assert pattern is not None
    tree = OwnedTree(Path("x"), {})
    record = Installed("0.1.0", None, False, "t", tree, tree, False)
    assert pattern[1].encode() not in dump(record.encode())
    flagged = replace(record, claude_skills_from_plugin=True)
    assert pattern[1].encode() in dump(flagged.encode())
    pending = re.search(r"^pending_addin='(.*)'$", SCRIPT.read_text(), re.M)
    assert pending is not None
    confirming = replace(record, pending_confirmation=True)
    assert pending[1].encode() not in dump(confirming.encode())
    assert pending[1].encode() in dump(replace(record, addin_pending=True).encode())
    # camkit.cmd's findstr regex: "." stands for the quote.
    cmd = (SCRIPT.parent / "camkit.cmd").read_text()
    found = re.search(r'findstr /r /c:"([^"]*)"', cmd)
    assert found is not None
    regex = found[1].replace(".", '"', 1)
    assert regex.encode() in dump(flagged.encode())
