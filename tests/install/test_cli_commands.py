"""``camkit repair`` and ``camkit uninstall`` over a fake install in ``tmp_path``.

They run the same functions as ``python -m camkit.install``; these tests check
the CLI contract around them: the JSON envelope, exit codes, confirmation, and
what stays.
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from camkit import auth, cli
from camkit import install as install_module
from camkit.install import ADDIN_NAME

from .conftest import Kit

SECRET = "tp_test_secret_key_123456"


@pytest.fixture
def installed(kit: Kit, monkeypatch: pytest.MonkeyPatch) -> Kit:
    """A fake 0.1.0 install, with the CLI pointed at it and its self-check faked."""
    kit.setup("0.1.0")
    monkeypatch.setenv("CAMKIT_HOME", str(kit.layout.root))
    monkeypatch.setenv("HOME", str(kit.home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(kit.tmp / "claude config"))
    monkeypatch.setattr(install_module, "run_self_check", lambda *_args: None)
    return kit


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    status = cli.main(list(argv))
    captured = capsys.readouterr()
    return status, captured.out, captured.err


def _json_run(
    capsys: pytest.CaptureFixture[str], *argv: str
) -> tuple[int, dict[str, object]]:
    status, out, _err = _run(capsys, *argv, "--json")
    lines = out.splitlines()
    assert len(lines) == 1, out
    body = json.loads(lines[0])
    assert isinstance(body, dict)
    return status, body


def _data(body: dict[str, object]) -> dict[str, object]:
    assert body["ok"] is True
    data = body["data"]
    assert isinstance(data, dict)
    return data


def _skill(kit: Kit, name: str = "toolpath-cam-plan") -> Path:
    return kit.claude_skills / name / "SKILL.md"


def test_repair_json_reports_nothing_to_restore_on_a_healthy_install(
    installed: Kit, capsys: pytest.CaptureFixture[str]
) -> None:
    status, body = _json_run(capsys, "repair")
    data = _data(body)
    assert status == 0 and data["restored"] == []
    assert data["messages"] == ["The installed kit files are intact."]


def test_repair_json_lists_what_it_restored_and_keeps_user_files(
    installed: Kit, capsys: pytest.CaptureFixture[str]
) -> None:
    layout = installed.layout
    layout.launcher.unlink()
    addin_file = installed.addins / ADDIN_NAME / f"{ADDIN_NAME}.py"
    addin_file.write_text("broken")
    edited = _skill(installed)
    edited.write_text("mine\n")
    note = installed.addins / ADDIN_NAME / "notes.txt"
    note.write_text("not the kit's\n")

    status, body = _json_run(capsys, "repair")
    assert status == 0
    assert _data(body)["restored"] == [str(layout.launcher), str(addin_file)]
    assert layout.launcher.is_file() and addin_file.read_text() == "VERSION = '0.1.0'\n"
    assert edited.read_text() == "mine\n" and note.exists()


def test_repair_prints_what_it_restored(
    installed: Kit, capsys: pytest.CaptureFixture[str]
) -> None:
    installed.layout.launcher.unlink()
    status, out, _err = _run(capsys, "repair")
    assert status == 0 and f"Repaired {installed.layout.launcher}" in out


def test_repair_reports_a_damaged_runtime_as_an_error(
    installed: Kit,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from camkit.install import InstallError

    def broken(*_args: object) -> None:
        raise InstallError("self_check_failed", "boom")

    monkeypatch.setattr(install_module, "run_self_check", broken)
    status, body = _json_run(capsys, "repair")
    error = body["error"]
    assert status == 1 and isinstance(error, dict)
    assert error["code"] == "repair_incomplete"
    assert "Set up Toolpath CAM Kit" in str(error["message"])


def test_uninstall_without_yes_changes_nothing_when_not_interactive(
    installed: Kit, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(""))  # not a tty
    status, _out, err = _run(capsys, "uninstall")
    assert status == 2 and "--yes" in err
    assert installed.layout.launcher.is_file()
    assert (installed.addins / ADDIN_NAME).is_dir()


def test_uninstall_asks_and_a_no_removes_nothing(
    installed: Kit, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda _prompt: "n")
    status, out, _err = _run(capsys, "uninstall")
    assert status == 0 and "Nothing was removed" in out
    assert installed.layout.launcher.is_file()


def test_uninstall_yes_keeps_workspaces_documents_and_edited_skills(
    installed: Kit, capsys: pytest.CaptureFixture[str]
) -> None:
    layout = installed.layout
    job = layout.workspaces / "fusion" / "abc" / "recipes" / "job.py"
    job.parent.mkdir(parents=True)
    job.write_text("print('job')\n")
    edited = _skill(installed)
    edited.write_text("my own instructions\n")

    status, body = _json_run(capsys, "uninstall", "--yes")
    data = _data(body)
    assert status == 0 and data["uninstalled"] is True
    assert job.read_text() == "print('job')\n"
    assert edited.read_text() == "my own instructions\n"
    assert not (installed.addins / ADDIN_NAME).exists()
    assert not layout.launcher.exists() and not layout.releases.exists()
    assert not _skill(installed, "toolpath-cam-apply").exists()
    assert sorted(p.name for p in layout.root.iterdir()) == ["workspaces"]
    messages = data["messages"]
    assert isinstance(messages, list)
    assert any("quit it" in str(m) for m in messages)  # Fusion keeps the add-in loaded


def test_uninstall_leaves_the_key_unless_asked(
    installed: Kit, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stored = {"key": SECRET}

    def clear_key() -> bool:
        return stored.pop("key", None) is not None

    monkeypatch.setattr(auth, "clear_key", clear_key)
    status, out, _err = _run(capsys, "uninstall", "--yes")
    assert status == 0 and stored == {"key": SECRET}
    assert "--remove-credentials" in out and SECRET not in out
    installed.setup("0.1.0")  # reinstall
    status, out, _err = _run(capsys, "uninstall", "--yes", "--remove-credentials")
    assert status == 0 and stored == {}
    assert "Removed the stored API key." in out and SECRET not in out


def test_uninstall_reports_folders_it_could_not_remove(
    installed: Kit, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from camkit.install._files import remove as real

    def locked(path: Path) -> None:
        if path == installed.layout.releases:
            raise PermissionError("in use")  # a running python.exe on Windows
        real(path)

    monkeypatch.setattr("camkit.install.installer.remove", locked)
    status, body = _json_run(capsys, "uninstall", "--yes")
    error = body["error"]
    assert status == 1 and isinstance(error, dict)
    assert error["code"] == "uninstall_incomplete"
    assert "delete it by hand" in str(error["message"])
