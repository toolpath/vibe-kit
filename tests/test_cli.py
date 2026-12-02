"""The camkit CLI: JSON envelope, exit codes, error codes and ``run``."""

from __future__ import annotations

import errno
import io
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "workspace"))

from engine.fake import KEY_ID, ORG_ID
from ws_fakes import (
    API_KEY,
    DATA_FILE,
    SHOP_LIBRARY_URL,
    SHOP_TOML,
    FakeEngine,
    FakeFusion,
    engine_factory,
    running,
)

from camkit import Workspace, cli
from camkit.engine import Engine
from camkit.engine import engine as engine_module
from camkit.errors import FusionError
from camkit.workspace import workspace_dir


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "kit"
    monkeypatch.setenv("CAMKIT_HOME", str(root))
    monkeypatch.delenv("CAMKIT_DOCUMENT", raising=False)
    monkeypatch.delenv("TOOLPATH_API_KEY", raising=False)
    monkeypatch.setattr(engine_module, "_keyring_get", lambda: None)
    return root


@pytest.fixture
def fusion(home: Path) -> Iterator[FakeFusion]:
    fake = FakeFusion()
    with running(home, fake):
        yield fake


def _json(
    capsys: pytest.CaptureFixture[str], *argv: str
) -> tuple[int, dict[str, object]]:
    status = cli.main(list(argv))
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert len(lines) == 1, out
    body = json.loads(lines[0])
    assert isinstance(body, dict)
    return status, body


def _error(body: dict[str, object]) -> dict[str, object]:
    assert body["ok"] is False
    err = body["error"]
    assert isinstance(err, dict) and set(err) == {"code", "message", "choices"}
    return err


def _checks(data: dict[str, object]) -> dict[str, Any]:
    rows: Any = data["checks"]
    return {row["name"]: row for row in rows}


def _data(body: dict[str, object]) -> dict[str, object]:
    assert body["ok"] is True
    data = body["data"]
    assert isinstance(data, dict)
    return data


# -- context and workspace ---------------------------------------------------


def test_context_json(fusion: FakeFusion, capsys: pytest.CaptureFixture[str]) -> None:
    status, body = _json(capsys, "context", "--json")
    data = _data(body)
    assert status == 0
    assert data["instance"] == fusion.instance
    assert data["document"] == fusion.handle
    assert data["name"] == "Plate v3" and data["document_id"] == DATA_FILE
    assert data["version_id"] == "ver-3" and data["version_number"] == 3
    assert data["selection"] == {
        "count": 1,
        "occurrence_paths": ["Plate:1"],
        "truncated": False,
    }


def test_context_creates_no_workspace(
    fusion: FakeFusion, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["context"]) == 0
    assert fusion.handle in capsys.readouterr().out
    assert not (home / "workspaces").exists()


def test_fusion_unavailable(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    status, body = _json(capsys, "context", "--json")
    assert status == 1 and _error(body)["code"] == "fusion_unavailable"


def test_choose_instance(home: Path, capsys: pytest.CaptureFixture[str]) -> None:
    a, b = FakeFusion(), FakeFusion()
    with running(home, a, b):
        status, body = _json(capsys, "context", "--json")
        err = _error(body)
        assert status == 1 and err["code"] == "choose_instance"
        choices = err["choices"]
        assert isinstance(choices, list)
        assert {c["instance"] for c in choices} == {a.instance, b.instance}
        status, body = _json(capsys, "context", "--instance", b.instance, "--json")
        assert status == 0 and _data(body)["instance"] == b.instance


def test_no_active_design(
    fusion: FakeFusion, capsys: pytest.CaptureFixture[str]
) -> None:
    fusion.document = None
    status, body = _json(capsys, "context", "--json")
    assert status == 1 and _error(body)["code"] == "no_active_design"


def test_workspace_created_then_resumed(
    fusion: FakeFusion, home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status, body = _json(capsys, "workspace", "--document", fusion.handle, "--json")
    data = _data(body)
    assert status == 0 and data["created"] is True
    assert data["document_id"] == DATA_FILE
    assert data["path"] == str(workspace_dir(DATA_FILE, home / "workspaces" / "fusion"))
    _, again = _json(capsys, "workspace", "--document", fusion.handle, "--json")
    assert _data(again)["created"] is False
    assert _data(again)["workspace_id"] == data["workspace_id"]


def test_save_required(fusion: FakeFusion, capsys: pytest.CaptureFixture[str]) -> None:
    assert fusion.document is not None
    fusion.document.data_file_id = None
    status, body = _json(capsys, "workspace", "--document", fusion.handle, "--json")
    assert status == 1 and _error(body)["code"] == "save_required"


def test_stale_document(fusion: FakeFusion, capsys: pytest.CaptureFixture[str]) -> None:
    old = f"{fusion.instance}/session:{'cd' * 16}"
    status, body = _json(capsys, "workspace", "--document", old, "--json")
    err = _error(body)
    assert status == 1 and err["code"] == "stale_document"
    assert err["choices"] == [{"document": fusion.handle, "name": "Plate v3"}]


def test_invalid_arguments_exit_2_with_envelope(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status, body = _json(capsys, "workspace", "--json")
    assert status == 2 and _error(body)["code"] == "invalid_arguments"
    assert cli.main(["nonsense"]) == 2
    assert "invalid_arguments" in capsys.readouterr().err


def test_plain_errors_go_to_stderr(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["context"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "error [fusion_unavailable]" in captured.err


# -- permission denials ------------------------------------------------------


def test_loopback_denial_names_host_and_port() -> None:
    request = httpx.Request("POST", "http://127.0.0.1:50123/mcp")
    try:
        try:
            try:
                raise PermissionError(errno.EPERM, "Operation not permitted")
            except PermissionError as e:
                raise httpx.ConnectError("denied", request=request) from e
        except httpx.ConnectError as e:
            raise FusionError("fusion_unavailable", "unreachable") from e
    except FusionError as e:
        mapped = cli.denied(e)
    assert mapped is not None and mapped.code == "loopback_denied"
    assert "127.0.0.1:50123" in mapped.message


def test_filesystem_denial_names_path() -> None:
    mapped = cli.denied(PermissionError(errno.EACCES, "Permission denied", "/kit/ws"))
    assert mapped is not None and mapped.code == "filesystem_denied"
    assert "/kit/ws" in mapped.message


def test_unreadable_runtime_dir_is_filesystem_denied(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = home / "runtime" / "instances"
    runtime.mkdir(parents=True)
    runtime.chmod(0)
    try:
        status, body = _json(capsys, "context", "--json")
    finally:
        runtime.chmod(0o700)
    err = _error(body)
    assert status == 1 and err["code"] == "filesystem_denied"
    assert str(runtime) in str(err["message"])


# -- doctor and version ------------------------------------------------------


def test_doctor_without_fusion_or_key(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = home / "runtime" / "addin.log"
    log.parent.mkdir(parents=True)
    log.write_text("2026-11-27 start failed\nTraceback: boom\n")
    status, body = _json(capsys, "doctor", "--json")
    data = _data(body)
    assert status == 0 and data["healthy"] is False
    checks = _checks(data)
    assert checks["runtime"]["status"] == "ok"
    assert checks["fusion"]["status"] == "fail"
    assert checks["fusion"]["addin_log_tail"][-1] == "Traceback: boom"
    assert checks["engine"]["status"] == "warn" and checks["engine"]["key"] == "missing"


def test_doctor_checks_host_and_key_without_printing_it(
    fusion: FakeFusion,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = FakeEngine()
    monkeypatch.setenv("TOOLPATH_API_KEY", API_KEY)
    monkeypatch.setattr(
        cli,
        "engine_opener",
        lambda: Engine.open(
            base_url="https://api.example.test", _transport=fake.transport
        ),
    )
    status = cli.main(["doctor", "--json"])
    out = capsys.readouterr().out
    assert status == 0 and API_KEY not in out
    for private in (ORG_ID, KEY_ID, "tp_test"):  # never ids or key prefixes
        assert private not in out
    data = _data(json.loads(out))
    checks = _checks(data)
    assert data["healthy"] is True
    assert checks["fusion"]["instances"][0]["instance"] == fusion.instance
    engine = checks["engine"]
    assert engine["status"] == "ok" and engine["key"] == "valid"
    assert engine["key_source"] == "environment"
    assert engine["api_origin"] == "https://api.example.test"
    assert set(engine) == {
        "name", "status", "detail", "key", "key_source", "api_origin",
    }  # fmt: skip
    assert fake.count("validate") == 1 and len(fake.seen) == 1


def test_doctor_reports_a_refused_key_as_a_failed_check(
    fusion: FakeFusion,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Live 2026-11-30: an expired key made the engine check read "status": 401.
    fake = FakeEngine()
    expired = httpx.Response(401, json={"valid": False, "status": "expired"})
    fake.on("validate", expired)
    monkeypatch.setenv("TOOLPATH_API_KEY", API_KEY)
    monkeypatch.setattr(
        cli,
        "engine_opener",
        lambda: Engine.open(
            base_url="https://api.example.test", _transport=fake.transport
        ),
    )
    status = cli.main(["doctor", "--json"])
    out = capsys.readouterr().out
    assert status == 0 and API_KEY not in out
    data = _data(json.loads(out))
    engine = _checks(data)["engine"]
    assert data["healthy"] is False
    assert engine["status"] == "fail" and engine["http_status"] == 401
    assert engine["code"] == "expired_api_key" and engine["key"] == "expired"
    assert engine["key_source"] == "environment"
    assert engine["api_origin"] == "https://api.example.test"


def test_doctor_reports_any_other_refusal_as_refused(
    fusion: FakeFusion,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = FakeEngine()
    fake.on("validate", httpx.Response(401, json={"valid": False, "status": "revoked"}))
    monkeypatch.setenv("TOOLPATH_API_KEY", API_KEY)
    monkeypatch.setattr(
        cli,
        "engine_opener",
        lambda: Engine.open(
            base_url="https://api.example.test", _transport=fake.transport
        ),
    )
    cli.main(["doctor", "--json"])
    out = capsys.readouterr().out
    assert API_KEY not in out and ORG_ID not in out and KEY_ID not in out
    assert _checks(_data(json.loads(out)))["engine"]["key"] == "refused"


def test_doctor_shows_the_api_origin_from_the_environment(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("TOOLPATH_API_URL", "https://Staging.example.test:8443/v1/x?q=1")
    _, body = _json(capsys, "doctor", "--json")
    engine = _checks(_data(body))["engine"]
    assert engine["key"] == "missing"
    assert engine["api_origin"] == "https://staging.example.test:8443"
    monkeypatch.setenv("TOOLPATH_API_URL", "not a url")
    _, body = _json(capsys, "doctor", "--json")
    assert _checks(_data(body))["engine"]["code"] == "invalid_base_url"


def _pending_install(
    home: Path, version: str, previous: str, *, in_place: bool = False
) -> Path:
    """An upgraded install waiting for its Fusion handshake."""
    from camkit.install.state import Installed, OwnedTree, write_installed

    for release in (version, previous):
        (home / "releases" / release / "venv").mkdir(parents=True)
    addin = home / ("Downloads" if in_place else "AddIns") / "ToolpathCAMKit"
    write_installed(
        home / "installed.json",
        Installed(
            version=version,
            previous_version=previous,
            pending_confirmation=True,
            installed_at="2026-11-30T00:00:00+00:00",
            launcher=OwnedTree(home / "bin", {}),
            addin=OwnedTree(addin, {}),
            addin_discovered=True,
            addin_in_place=in_place,
        ),
    )
    (home / "active.json").write_text(f'{{"version": "{version}"}}\n')
    return addin


def test_doctor_confirms_the_install_when_its_addin_answers(
    home: Path, fusion: FakeFusion, capsys: pytest.CaptureFixture[str]
) -> None:
    # Live 2026-11-30: doctor's handshake left the install pending forever.
    fusion.host.addin_path = str(_pending_install(home, "0.1.0", "0.0.9"))
    (home / "runtime" / "addin.log").write_text("2026-11-30 start ok\n")
    status, body = _json(capsys, "doctor", "--json")
    checks = _checks(_data(body))
    assert status == 0 and checks["install"]["status"] == "ok"
    assert checks["install"]["confirmed"] is True
    assert checks["install"]["state"]["pending_confirmation"] is False
    assert sorted(p.name for p in (home / "releases").iterdir()) == ["0.1.0"]
    assert checks["fusion"]["status"] == "ok"
    assert checks["fusion"]["addin_log_tail"] == ["2026-11-30 start ok"]


def test_doctor_confirms_an_install_whose_addin_is_used_in_place(
    home: Path, fusion: FakeFusion, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = _pending_install(home, "0.1.0", "0.0.9", in_place=True)
    fusion.host.addin_path = str(folder)
    status, body = _json(capsys, "doctor", "--json")
    install = _checks(_data(body))["install"]
    assert status == 0 and install["confirmed"] is True
    assert install["state"]["addin"]["in_place"] is True
    assert sorted(p.name for p in (home / "releases").iterdir()) == ["0.1.0"]


def test_doctor_keeps_the_previous_release_while_fusion_runs_it(
    home: Path, fusion: FakeFusion, capsys: pytest.CaptureFixture[str]
) -> None:
    _pending_install(home, "0.2.0", "0.1.0")  # the fake add-in reports 0.1.0
    status, body = _json(capsys, "doctor", "--json")
    checks = _checks(_data(body))
    assert status == 0 and checks["fusion"]["status"] == "warn"
    assert "runs add-in 0.1.0, but 0.2.0 is installed" in checks["fusion"]["detail"]
    assert "confirmed" not in checks["install"]
    assert checks["install"]["state"]["pending_confirmation"] is True
    assert sorted(p.name for p in (home / "releases").iterdir()) == ["0.1.0", "0.2.0"]


def test_doctor_warns_when_a_release_install_answers_with_a_dev_addin(
    home: Path, fusion: FakeFusion, capsys: pytest.CaptureFixture[str]
) -> None:
    # Live 2026-11-30: repair left a developer's dev add-in in place over the
    # release install, and doctor reported it healthy.
    fusion.host.addin_path = str(_pending_install(home, "0.1.0", "0.0.9"))
    fusion.host.dev = True
    status, body = _json(capsys, "doctor", "--json")
    checks = _checks(_data(body))
    assert status == 0 and checks["addin"]["status"] == "warn"
    assert checks["addin"]["detail"].startswith("development add-in loaded")
    assert checks["fusion"]["instances"][0]["dev"] is True
    # Review r1: a dev add-in of the same version confirmed the pending release
    # and pruned the rollback release, though the release add-in never answered.
    assert (
        checks["install"]["status"] == "warn" and "confirmed" not in checks["install"]
    )
    assert checks["install"]["state"]["pending_confirmation"] is True
    assert sorted(p.name for p in (home / "releases").iterdir()) == ["0.0.9", "0.1.0"]
    fusion.host.dev = False
    status, body = _json(capsys, "doctor", "--json")
    assert "addin" not in _checks(_data(body))
    assert _checks(_data(body))["install"]["confirmed"] is True


@pytest.mark.parametrize("reported", [None, "elsewhere"])
def test_doctor_confirms_nothing_from_an_addin_it_cannot_match(
    home: Path,
    fusion: FakeFusion,
    capsys: pytest.CaptureFixture[str],
    reported: str | None,
) -> None:
    _pending_install(home, "0.1.0", "0.0.9")
    fusion.host.addin_path = None if reported is None else str(home / reported)
    status, body = _json(capsys, "doctor", "--json")
    install = _checks(_data(body))["install"]
    assert status == 0 and install["status"] == "warn" and "confirmed" not in install
    assert "not confirmed" in install["detail"]
    assert sorted(p.name for p in (home / "releases").iterdir()) == ["0.0.9", "0.1.0"]


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    status, body = _json(capsys, "version", "--json")
    assert status == 0 and _data(body)["version"] == "0.1.0"


# -- run ---------------------------------------------------------------------


def _camkit(
    *args: str, cwd: Path, stdin: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-I", "-m", "camkit", *args],  # as the launcher runs it
        cwd=cwd,
        input=stdin,
        capture_output=True,
        env=dict(os.environ),
        timeout=60,
        check=False,
    )


SCRIPT = b"""\
import os, sys
print("out", sys.argv[1:], os.getcwd(), os.environ.get("CAMKIT_DOCUMENT"))
print("err", file=sys.stderr)
sys.exit(int(sys.argv[1]) if len(sys.argv) > 1 else 0)
"""


def test_run_forwards_args_stdio_and_status(home: Path, tmp_path: Path) -> None:
    caller = tmp_path / "caller"
    caller.mkdir()
    script = caller / "job.py"
    script.write_bytes(SCRIPT)
    done = _camkit("run", "job.py", "3", "--json", cwd=caller)
    assert done.returncode == 3
    out = done.stdout.decode()
    assert out.startswith("out ['3', '--json']") and str(caller.resolve()) in out
    assert done.stderr.decode() == "err\n"
    missing = _camkit("run", str(caller / "nope.py"), cwd=caller)
    assert missing.returncode == 2 and b"script_not_found" in missing.stderr


def test_run_stdin_without_document_uses_callers_directory(
    home: Path, tmp_path: Path
) -> None:
    done = _camkit("run", "-", "0", cwd=tmp_path, stdin=SCRIPT)
    assert done.returncode == 0
    assert str(tmp_path.resolve()) in done.stdout.decode()
    assert not (home / "workspaces").exists()


def test_run_isolates_scripts_from_the_callers_folder_and_python_variables(
    home: Path, tmp_path: Path
) -> None:
    # Review 2026-11-30: `run -` put the caller's folder first on sys.path and
    # honored PYTHONPATH, so a project's json.py replaced the standard module.
    caller = tmp_path / "some project"
    caller.mkdir()
    (caller / "json.py").write_text("raise SystemExit('shadowed json')\n")
    script = b"import json\nprint(json.dumps({'ok': 1}))\n"
    env_before = os.environ.get("PYTHONPATH")
    os.environ["PYTHONPATH"] = str(caller)
    try:
        piped = _camkit("run", "-", cwd=caller, stdin=script)
        saved = tmp_path / "scripts" / "job.py"
        saved.parent.mkdir()
        saved.write_bytes(script)
        by_path = _camkit("run", str(saved), cwd=caller)
    finally:
        if env_before is None:
            del os.environ["PYTHONPATH"]
        else:
            os.environ["PYTHONPATH"] = env_before
    for done in (piped, by_path):
        assert done.returncode == 0, done.stderr
        assert done.stdout == b'{"ok": 1}\n'


def test_run_save_as_stores_recipe_and_runs_in_workspace(
    fusion: FakeFusion, home: Path, tmp_path: Path
) -> None:
    done = _camkit(
        "run",
        "--document",
        fusion.handle,
        "--save-as",
        "plan_top.py",
        "-",
        "4",
        cwd=tmp_path,
        stdin=SCRIPT,
    )
    assert done.returncode == 4, done.stderr
    ws = workspace_dir(DATA_FILE, home / "workspaces" / "fusion")
    saved = list((ws / "recipes").glob("*/plan_top.py"))
    assert len(saved) == 1 and saved[0].read_bytes() == SCRIPT
    err = done.stderr.decode().splitlines()
    assert err == [f"saved recipe: {saved[0]}", "err"]
    out = done.stdout.decode()
    assert "saved recipe" not in out
    assert str(ws) in out and fusion.handle in out
    again = _camkit(
        "run", "--document", fusion.handle, "--save-as", "plan_top.py", "-", "0",
        cwd=tmp_path, stdin=SCRIPT,
    )  # fmt: skip
    assert again.returncode == 0
    assert list((ws / "recipes").glob("*/plan_top.py")) == saved
    assert list(tmp_path.iterdir()) == [tmp_path / "kit"]


def test_run_save_as_needs_document_and_stdin(home: Path, tmp_path: Path) -> None:
    done = _camkit("run", "--save-as", "x.py", "-", cwd=tmp_path, stdin=b"")
    assert done.returncode == 2 and b"--document" in done.stderr
    bad = _camkit(
        "run", "--document", "i/session:x", "--save-as", "../x.py", "-",
        cwd=tmp_path, stdin=b"",
    )  # fmt: skip
    assert bad.returncode == 2 and b"invalid_recipe_name" in bad.stderr


def test_auth_clear_delegates_to_key_storage(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from camkit import auth

    monkeypatch.setattr(auth, "clear_key", lambda: True)
    assert cli.main(["auth", "clear"]) == 0
    assert "Removed" in capsys.readouterr().out
    assert cli.main(["auth", "show"]) == 2


def test_auth_set_refuses_without_a_terminal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # An agent's shell has no terminal: never read a key from its stdin.
    from camkit import auth

    asked: list[bool] = []
    monkeypatch.setattr(auth, "prompt_and_set", lambda: asked.append(True))
    monkeypatch.setattr("sys.stdin", (tmp_path / "in").open("w+"))
    assert cli.main(["auth", "set"]) == 2
    err = capsys.readouterr().err
    assert "terminal_required" in err and "TOOLPATH_API_KEY" in err
    assert asked == []


def test_auth_set_takes_no_key_from_a_pipe(monkeypatch: pytest.MonkeyPatch) -> None:
    # Only the add-in's dialog pipes a key, to ``python -m camkit.auth``.
    from camkit import auth

    stored: list[str] = []
    monkeypatch.setattr(auth, "set_key", stored.append)
    monkeypatch.setattr("sys.stdin", io.StringIO("tp_from_a_pipe\n"))
    assert cli.main(["auth", "set", "--stdin"]) == 2
    assert stored == []


def test_auth_status_names_the_key_source_and_never_the_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from camkit import auth

    monkeypatch.delenv("TOOLPATH_API_KEY", raising=False)
    monkeypatch.setattr(auth, "get_key", lambda: "tp_secret_from_keychain")
    assert cli.main(["auth", "status"]) == 0
    out = capsys.readouterr().out
    assert "system keychain" in out and "tp_secret" not in out
    monkeypatch.setenv("TOOLPATH_API_KEY", "tp_secret_from_env")
    assert cli.main(["auth", "status"]) == 0
    out = capsys.readouterr().out
    assert "environment" in out and "tp_secret" not in out


# -- repair and uninstall ------------------------------------------------------
# Their behaviour against a fake install is in tests/install/test_cli_commands.py.


def test_repair_json_error_without_an_install(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status, body = _json(capsys, "repair", "--json")
    assert status == 1 and _error(body)["code"] == "not_installed"


def test_uninstall_refuses_without_yes_when_not_interactive(
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("sys.stdin", (tmp_path / "in").open("w+"))  # not a tty
    (home / "bin").mkdir(parents=True)
    launcher = home / "bin" / "camkit"
    launcher.write_text("#!/bin/sh\n")
    assert cli.main(["uninstall"]) == 2
    captured = capsys.readouterr()
    assert "confirmation_required" in captured.err and "--yes" in captured.err
    status, body = _json(capsys, "uninstall", "--json")
    assert status == 2 and _error(body)["code"] == "confirmation_required"
    assert launcher.exists()


def test_every_cli_and_install_error_code_is_in_the_catalog() -> None:
    # Review 2026-11-30: half the codes these commands raise were missing from
    # the catalog the skills send agents to.
    import re

    root = Path(__file__).resolve().parents[1]
    sources = [root / "src" / "camkit" / "cli.py"]
    sources += sorted((root / "src" / "camkit" / "install").glob("*.py"))
    raised = {
        code
        for path in sources
        for code in re.findall(
            r'(?:Error|InvalidInput)\(\s*"([a-z][a-z0-9_]+)"', path.read_text()
        )
    }
    catalog = (root / "docs" / "architecture.md").read_text()
    assert raised and not {c for c in raised if f"`{c}`" not in catalog}


# -- skill recipes -------------------------------------------------------------


def _plan_recipe(name: str) -> Any:
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "skills" / "toolpath-cam-plan"
    spec = importlib.util.spec_from_file_location(name, path / "recipes" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_plan_recipe_spends_nothing_without_go(
    fusion: FakeFusion,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Review 2026-11-30: plan_top_first.py queued an analysis and two plans on
    # its first run, so the agent had to remember to check the cost first.
    engine = FakeEngine()
    real = Workspace.active
    with real(engine_factory=engine_factory(engine)) as job:
        job.info.shop_file.write_text(SHOP_TOML)

    def active(*args: Any, **kwargs: Any) -> Workspace:
        return real(*args, engine_factory=engine_factory(engine), **kwargs)

    monkeypatch.setattr(Workspace, "active", staticmethod(active))
    recipe = _plan_recipe("plan_top_first")
    spent = ("create_part", "create_plan", "create_library")

    assert recipe.main([]) == 0
    out = capsys.readouterr().out
    assert "METERED next: 1 analysis" in out and "Nothing was spent" in out
    assert [engine.count(r) for r in spent] == [0, 0, 0]

    assert recipe.main(["--go"]) == 0
    out = capsys.readouterr().out
    assert "METERED next" not in out
    assert "untouched region" in out and "tool changes: " in out
    paid = [engine.count(r) for r in spent]
    assert paid[0] == 1 and paid[1] >= 1

    assert recipe.main([]) == 0  # everything recorded: reused, nothing to ask
    out = capsys.readouterr().out
    assert "METERED next" not in out and "== top only" in out
    assert [engine.count(r) for r in spent] == paid


def test_directions_recipe_lists_adds_and_spends_only_with_go(
    fusion: FakeFusion,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    engine = FakeEngine()
    real = Workspace.active

    def active(*args: Any, **kwargs: Any) -> Workspace:
        return real(*args, engine_factory=engine_factory(engine), **kwargs)

    monkeypatch.setattr(Workspace, "active", staticmethod(active))
    recipe = _plan_recipe("directions")

    assert recipe.main([]) == 0
    assert "METERED next: 1 analysis" in capsys.readouterr().out
    assert engine.count("update_part") == 0
    assert recipe.main(["--go"]) == 0
    out = capsys.readouterr().out
    assert "candidates (a plan can state these): 3" in out
    assert "can add (found on the part): 1\n  part (0, -1, 0)" in out

    # Near a candidate: refused before anything is spent.
    assert recipe.main(["--add", "0", "0", "5", "--go"]) == 2
    assert "within 0.1 deg of candidate (0, 0, 1)" in capsys.readouterr().err
    assert recipe.main(["--add", "0", "0", "0", "--go"]) == 2
    assert "zero_vector" in capsys.readouterr().err
    # Two adds the Engine would merge into one: refused before anything is spent.
    assert recipe.main(["--add", "0", "-1", "0", "--add", "0.0005", "-1", "0"]) == 2
    assert "in the same request: give one of them" in capsys.readouterr().err
    assert engine.count("update_part") == 1

    assert recipe.main(["--add", "0", "-3", "0"]) == 0
    out = capsys.readouterr().out
    assert "METERED next: 1 analysis from 1 added direction(s)" in out
    assert engine.count("update_part") == 1
    assert recipe.main(["--add", "0", "-3", "0", "--go"]) == 0
    out = capsys.readouterr().out
    assert engine.of("update_part")[1].json() == {
        "directions": [{"x": 0.0, "y": -1.0, "z": 0.0}]
    }
    assert "added to the part: 1" in out and "(0, -1, 0): candidate (0, -1, 0)" in out
    assert "job.engine.analyze(source.step)" in out

    # The listing is now the part's current analysis, unpaid.
    assert recipe.main([]) == 0
    out = capsys.readouterr().out
    assert "METERED next" not in out and "added to the part: 1" in out
    # Adding it again, alone or in a longer list, is refused before spending.
    assert recipe.main(["--add", "0", "-1", "0", "--add", "-1", "0", "0"]) == 2
    assert "already added to the part" in capsys.readouterr().err
    assert engine.count("update_part") == 2


def test_plan_recipe_stops_before_any_spend_without_a_tool_library(
    fusion: FakeFusion,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Review r2 (docs 1): a part opened from STEP has no Manufacture data, so
    # the document library failed only after the analysis was paid for.
    engine = FakeEngine()
    fusion.cam_product = False
    real = Workspace.active
    with real(engine_factory=engine_factory(engine)) as job:
        job.info.shop_file.write_text(SHOP_TOML.replace('source = "document"', ""))
        job.info.shop_file.write_text(
            job.info.shop_file.read_text().replace("[library]\n", "")
        )

    def active(*args: Any, **kwargs: Any) -> Workspace:
        return real(*args, engine_factory=engine_factory(engine), **kwargs)

    monkeypatch.setattr(Workspace, "active", staticmethod(active))
    recipe = _plan_recipe("plan_top_first")
    assert recipe.main(["--go"]) == 2
    err = capsys.readouterr().err
    assert "choose_library" in err and SHOP_LIBRARY_URL in err
    assert engine.seen == []  # not even the key check: nothing was sent

    with real(engine_factory=engine_factory(engine)) as job:
        job.info.shop_file.write_text(
            job.info.shop_file.read_text()
            + f'\n[library]\nsource = "fusion_library"\nurl = "{SHOP_LIBRARY_URL}"\n'
        )
    assert recipe.main([]) == 0
    out = capsys.readouterr().out
    assert "tool library: fusion-library.json, 1 tool(s)" in out
    assert "METERED next: 1 analysis" in out

    libraries = _plan_recipe("tool_libraries")
    assert libraries.main(["--find", "milling"]) == 0
    assert SHOP_LIBRARY_URL in capsys.readouterr().out
    assert libraries.main(["--url", SHOP_LIBRARY_URL]) == 0
    assert "1 tool(s)" in capsys.readouterr().out


def test_toolpath_recipe_takes_the_approved_plan_and_never_guesses(
    fusion: FakeFusion,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Review r2 (docs 4, 5): the recipes rebuilt a top-only plan by default,
    # whatever plan the user had approved.
    engine = FakeEngine()
    real = Workspace.active
    with real(engine_factory=engine_factory(engine)) as job:
        job.info.shop_file.write_text(SHOP_TOML)

    def active(*args: Any, **kwargs: Any) -> Workspace:
        return real(*args, engine_factory=engine_factory(engine), **kwargs)

    monkeypatch.setattr(Workspace, "active", staticmethod(active))
    calculate = _plan_recipe("calculate_toolpaths")
    assert calculate.main([]) != 0
    assert "would_spend" in capsys.readouterr().err  # nothing analyzed yet

    with real(engine_factory=engine_factory(engine)) as job:
        source = job.capture_selected_component()
        report = job.engine.analyze(source.step)
        top = report.direction_along(
            source.to_part_direction(job.shop_inputs().frame.z_axis)
        )
        only = job.plan(report, only_directions=[top])
    assert calculate.main([]) == 0  # the one recorded plan
    out = capsys.readouterr().out
    assert str(only.plan_id) in out and "METERED next: 1 toolpath" in out

    with real(engine_factory=engine_factory(engine)) as job:
        first = job.plan(report, start_directions=[top])
    assert calculate.main([]) == 2
    err = capsys.readouterr().err
    assert "choose_plan" in err
    assert str(only.plan_id) in err and str(first.plan_id) in err
    assert calculate.main(["--plan", str(first.plan_id)[:8]]) == 0
    assert str(first.plan_id) in capsys.readouterr().out
    plans = engine.count("create_plan")
    assert calculate.main(["--plan", "top-only"]) == 0
    assert str(only.plan_id) in capsys.readouterr().out
    assert engine.count("create_plan") == plans
