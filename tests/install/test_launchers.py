"""The installed launcher and the setup launchers, including paths with spaces."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from camkit.install import Layout
from camkit.install import __main__ as cli
from camkit.install import installer as inst
from camkit.install.launchers import (
    active_json,
    bash_invocation,
    client_invocation,
    invocation,
    render,
)

from .conftest import Kit

PACKAGING = Path(__file__).resolve().parents[2] / "packaging"
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="runs /bin/sh")


@posix_only
def test_posix_launcher_runs_active_release_with_spaces_and_quotes(
    tmp_path: Path,
) -> None:
    root = tmp_path / "Application Support" / "it's $HOME `x` café 日本"
    layout = Layout(root, "darwin")
    python = layout.venv_python("0.1.0")
    python.parent.mkdir(parents=True)
    python.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$0" "$CAMKIT_HOME" "$@"\n', encoding="utf-8"
    )
    python.chmod(0o755)
    layout.active_file.write_bytes(active_json("0.1.0"))
    layout.launcher.parent.mkdir(parents=True)
    layout.launcher.write_bytes(render(layout))
    layout.launcher.chmod(0o755)

    args = ["context", "--json", "a b", "$x", "it's"]
    proc = subprocess.run(
        [str(layout.launcher), *args],
        capture_output=True,
        text=True,
        check=True,
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin"},
    )
    lines = proc.stdout.splitlines()
    assert lines == [str(python), str(root), "-I", "-m", "camkit", *args]


@posix_only
def test_posix_launcher_reports_missing_active_version(tmp_path: Path) -> None:
    layout = Layout(tmp_path / "kit root", "darwin")
    layout.launcher.parent.mkdir(parents=True)
    layout.launcher.write_bytes(render(layout))
    layout.launcher.chmod(0o755)
    proc = subprocess.run([str(layout.launcher)], capture_output=True, text=True)
    assert proc.returncode == 1
    assert "no active version" in proc.stderr
    layout.active_file.write_text('{"version": "0.9.0"}\n')
    proc = subprocess.run([str(layout.launcher)], capture_output=True, text=True)
    assert proc.returncode == 1 and "missing runtime" in proc.stderr
    layout.active_file.write_text("{}")
    proc = subprocess.run([str(layout.launcher)], capture_output=True, text=True)
    assert proc.returncode == 1 and "unreadable" in proc.stderr


def test_windows_launcher_resolves_root_from_its_own_folder() -> None:
    text = render(Layout(Path("C:/Users/A B/AppData/Local/Toolpath/CAMKit"), "win32"))
    assert b"\r\n" in text and b"\n" not in text.replace(b"\r\n", b"")
    body = text.decode()
    assert "A B" not in body  # nothing embedded: no escaping needed
    assert 'for %%I in ("%~dp0..") do set "CAMKIT_ROOT=%%~fI"' in body
    assert 'tokens=2 delims={}: " %%V in ("%CAMKIT_ROOT%\\active.json")' in body
    assert '"%CAMKIT_PY%" -I -m camkit %*' in body
    assert "\\venv\\Scripts\\python.exe" in body
    assert "(" not in body.split("for %%I", 1)[0]


def test_invocations_quote_for_the_agent_shell() -> None:
    win = Path("C:\\Users\\A $B\\camkit.cmd")
    assert invocation(win, "win32") == '& "C:\\Users\\A `$B\\camkit.cmd"'
    mac = Path("/Users/a/Library/Application Support/Toolpath/CAMKit/bin/camkit")
    assert invocation(mac, "darwin") == f"'{mac}'"


def test_client_invocations_on_windows_and_macos() -> None:
    win = Path("C:\\Users\\A B\\AppData\\Local\\Toolpath\\CAMKit\\bin\\camkit.cmd")
    bash = "'C:/Users/A B/AppData/Local/Toolpath/CAMKit/bin/camkit.cmd'"
    assert bash_invocation(win) == bash
    assert client_invocation(win, "win32", "claude") == bash
    assert client_invocation(win, "win32", "codex") == invocation(win, "win32")
    assert invocation(win, "win32").startswith('& "C:\\Users')
    mac = Path("/Users/a/Library/Application Support/Toolpath/CAMKit/bin/camkit")
    for client in ("claude", "codex"):
        assert client_invocation(mac, "darwin", client) == bash_invocation(mac)
        assert bash_invocation(mac) == invocation(mac, "darwin")


def _verifier(name: str) -> str:
    text = (PACKAGING / "launchers" / name).read_text()
    match = re.search(r'-I -c "([^"]+)"', text)
    assert match is not None
    return match.group(1)


def test_setup_launchers_verify_the_wheel_against_bundle_json(tmp_path: Path) -> None:
    code = _verifier("Set up Toolpath CAM Kit.command")
    assert code == _verifier("Set up Toolpath CAM Kit.cmd")
    assert not set('"%&|<>^') & set(code)  # safe inside a cmd.exe argument
    wheel = tmp_path / "wheel" / "toolpath_cam_kit-0.1.0-py3-none-any.whl"
    wheel.parent.mkdir()
    wheel.write_bytes(b"wheel bytes")
    digest = hashlib.sha256(b"wheel bytes").hexdigest()
    manifest = {"wheel": {"file": f"wheel/{wheel.name}", "sha256": digest}}
    (tmp_path / "bundle.json").write_text(json.dumps(manifest))
    run = [sys.executable, "-I", "-c", code, str(tmp_path), str(wheel)]
    assert subprocess.run(run, capture_output=True).returncode == 0
    wheel.write_bytes(b"tampered")
    proc = subprocess.run(run, capture_output=True, text=True)
    assert proc.returncode == 1 and "does not match bundle.json" in proc.stderr


def test_active_json_is_the_shape_the_launchers_parse() -> None:
    assert json.loads(active_json("1.2.3+local")) == {"version": "1.2.3+local"}
    assert active_json("0.1.0") == b'{"version": "0.1.0"}\n'


def test_setup_launchers_set_kit_local_uv_settings() -> None:
    mac = (PACKAGING / "launchers" / "Set up Toolpath CAM Kit.command").read_text()
    win = (PACKAGING / "launchers" / "Set up Toolpath CAM Kit.cmd").read_text()
    shared = (
        "UV_PYTHON_INSTALL_DIR",
        "UV_PYTHON_BIN_DIR",
        "UV_PYTHON_INSTALL_BIN",
        "UV_CACHE_DIR",
        "UV_PROJECT_ENVIRONMENT",
        "UV_PYTHON_PREFERENCE=only-managed",
        "UV_NO_MODIFY_PATH=1",
        "UV_NO_CONFIG=1",
        # Live 2026-11-30: without --inexact, a failed rerun for the installed
        # version uninstalled the kit from the active release.
        "sync --locked --no-dev --no-install-project --inexact --project",
        "pip install --offline --no-deps --reinstall-package toolpath-cam-kit",
        "-I -m camkit.install setup",
        "-I -m camkit.auth set",
    )
    for needle in shared:
        assert needle in mac and needle in win, needle
    assert "UV_PYTHON_INSTALL_REGISTRY=0" in win
    assert '"$uv" python install "$python_version"' in mac
    assert os.access(
        PACKAGING / "launchers" / "Set up Toolpath CAM Kit.command", os.X_OK
    )
    # Bash 3.2 (macOS) rejects "$@" under set -u when there are no arguments.
    assert '${1+"$@"}' in mac


@posix_only
def test_setup_command_is_valid_bash() -> None:
    script = PACKAGING / "launchers" / "Set up Toolpath CAM Kit.command"
    subprocess.run(["bash", "-n", str(script)], check=True)


@posix_only
def test_cli_setup_and_status_json(
    kit: Kit, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bundle = kit.stage("0.1.0")
    monkeypatch.setenv("CAMKIT_HOME", str(kit.layout.root))
    monkeypatch.setenv("HOME", str(kit.home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(kit.tmp / "claude config"))
    monkeypatch.setattr(cli, "run_self_check", lambda *a: None)
    code = cli.main(
        [
            *("setup", "--bundle", str(bundle), "--version", "0.1.0", "--no-input"),
            *("--addins-dir", str(kit.addins)),
            *("--claude-skills-dir", str(kit.claude_skills)),
            *("--codex-skills-dir", str(kit.codex_skills)),
        ]
    )
    assert code == 0
    assert inst.FINISH_LINE in capsys.readouterr().out
    assert (kit.claude_skills / "toolpath-cam-plan" / "SKILL.md").is_file()

    assert cli.main(["status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["data"]["version"] == "0.1.0"

    assert cli.main(["setup", "--bundle", str(bundle), "--version", "../x"]) == 2
    assert "invalid_version" in capsys.readouterr().err


@posix_only
def test_cli_setup_reports_a_filesystem_failure_after_rolling_back(
    kit: Kit, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Live 2026-11-30: a skills folder under a regular file rolled back cleanly
    # but printed a Python traceback.
    kit.setup("0.1.0")
    bundle = kit.stage("0.1.1")
    (kit.tmp / "a file").write_text("")
    monkeypatch.setenv("CAMKIT_HOME", str(kit.layout.root))
    monkeypatch.setenv("HOME", str(kit.home))
    monkeypatch.setattr(cli, "run_self_check", lambda *a: None)
    code = cli.main(
        [
            *("setup", "--bundle", str(bundle), "--version", "0.1.1", "--no-input"),
            *("--addins-dir", str(kit.addins)),
            *("--claude-skills-dir", str(kit.tmp / "a file" / "skills")),
            *("--codex-skills-dir", str(kit.codex_skills)),
        ]
    )
    err = capsys.readouterr().err
    assert (
        code == 1 and err.startswith("error [filesystem]: ") and "Traceback" not in err
    )
    assert kit.layout.active_file.read_text() == '{"version": "0.1.0"}\n'


def _setup_bundle(tmp: Path) -> tuple[Path, Path]:
    """A bundle whose uv only records that it ran (and stops setup there)."""
    bundle = tmp / "bundle"
    (bundle / "project").mkdir(parents=True)
    (bundle / "uv").mkdir()
    (bundle / "VERSION").write_text("0.1.0\n")
    (bundle / "project" / ".python-version").write_text("3.13\n")
    ran = tmp / "uv ran"
    uv = bundle / "uv" / "uv"
    uv.write_text(f"#!/bin/sh\necho \"$@\" >> '{ran}'\nexit 1\n")
    uv.chmod(0o755)
    script = bundle / "Set up Toolpath CAM Kit.command"
    script.write_bytes((PACKAGING / "launchers" / script.name).read_bytes())
    return script, ran


@posix_only
def test_setup_command_refuses_missing_target_flags_before_downloading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Review 2026-11-30: the missing-flag refusal came only after the uv
    # download steps had run.
    script, ran = _setup_bundle(tmp_path)
    root = tmp_path / "kit root"
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "CAMKIT_HOME": str(root)}
    proc = subprocess.run(
        ["bash", str(script), "--claude-skills-dir", str(tmp_path / "c")],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2
    assert not ran.exists() and not root.exists()
    [line] = [x for x in proc.stderr.splitlines() if "targets_required" in x]

    # The same words the installer prints for the same flags.
    monkeypatch.setenv("CAMKIT_HOME", str(root))
    monkeypatch.setenv("HOME", str(tmp_path))
    code = cli.main(
        [
            *("setup", "--bundle", str(tmp_path / "bundle"), "--version", "0.1.0"),
            *("--no-input", "--claude-skills-dir", str(tmp_path / "c")),
        ]
    )
    assert code == 2
    assert line == capsys.readouterr().err.strip()
    assert "Pass --addins-dir, --codex-skills-dir." in line

    # All three flags (also as --flag=value) go on to the download steps.
    proc = subprocess.run(
        [
            "bash",
            str(script),
            f"--addins-dir={tmp_path}",
            *("--claude-skills-dir", str(tmp_path / "c")),
            *("--codex-skills-dir", str(tmp_path / "x")),
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1 and "targets_required" not in proc.stderr
    assert ran.read_text().startswith("python install 3.13")


def test_setup_cmd_checks_target_flags_before_any_download() -> None:
    # Static only: the .cmd is not run on Windows here.
    text = (PACKAGING / "launchers" / "Set up Toolpath CAM Kit.cmd").read_text()
    check = text.index("if not defined CAMKIT_HOME goto :targets_ok")
    assert check < text.index("echo Downloading") < text.index('"%UV%" python install')
    assert check < text.index('mkdir "%RELEASE%"')
    for flag in ("--addins-dir", "--claude-skills-dir", "--codex-skills-dir"):
        assert f'if "%~1"=="{flag}" set' in text
    assert (
        "error [targets_required]: The kit root %ROOT% is not the default one "
        "(CAMKIT_HOME), so setup won't write to the default Fusion add-ins or "
        "skills folders. Pass %MISSING%." in text
    )
