"""API key storage against an in-memory keyring and a missing backend."""

from __future__ import annotations

import io

import keyring
import keyring.errors
import pytest

from camkit import auth
from camkit.engine.engine import resolve_api_key
from camkit.errors import CamKitError, InvalidInput


class MemoryKeyring:
    """Stands in for the keyring module's three functions."""

    def __init__(self) -> None:
        self.items: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.items.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.items[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if self.items.pop((service, username), None) is None:
            raise keyring.errors.PasswordDeleteError("none")


@pytest.fixture
def memory(monkeypatch: pytest.MonkeyPatch) -> MemoryKeyring:
    """Replace the keyring calls; never touch the real keychain."""
    monkeypatch.delenv("TOOLPATH_API_KEY", raising=False)
    backend = MemoryKeyring()
    for name in ("get_password", "set_password", "delete_password"):
        monkeypatch.setattr(keyring, name, getattr(backend, name))
    return backend


def test_set_get_clear_round_trip_matches_engine(memory: MemoryKeyring) -> None:
    assert auth.get_key() is None
    auth.set_key("  tp_live_abc123  ")
    assert memory.items == {("toolpath-camkit", "api-key"): "tp_live_abc123"}
    assert auth.get_key() == "tp_live_abc123"
    assert resolve_api_key() == "tp_live_abc123"
    assert auth.clear_key() is True
    assert auth.clear_key() is False
    assert auth.get_key() is None


def test_rejects_empty_and_spaced_keys(memory: MemoryKeyring) -> None:
    for bad in ("", "   ", "tp key", "tp\x00key"):
        with pytest.raises(InvalidInput):
            auth.set_key(bad)
    assert memory.items == {}


def test_missing_backend_says_use_the_environment(
    memory: MemoryKeyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_backend(*_args: str) -> None:
        raise keyring.errors.NoKeyringError("No recommended backend was available.")

    for name in ("get_password", "set_password", "delete_password"):
        monkeypatch.setattr(keyring, name, no_backend)
    for call in (auth.get_key, lambda: auth.set_key("tp_x"), auth.clear_key):
        with pytest.raises(CamKitError) as e:
            call()
        assert e.value.code == "keyring_unavailable"
        assert "TOOLPATH_API_KEY" in e.value.message


def test_prompt_stores_key_and_notes_env_override(
    memory: MemoryKeyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines: list[str] = []
    monkeypatch.setenv("TOOLPATH_API_KEY", "from-env")
    auth.prompt_and_set(prompt=lambda _p: "tp_typed", out=lines.append)
    assert memory.items[("toolpath-camkit", "api-key")] == "tp_typed"
    assert any("takes precedence" in line for line in lines)
    assert not any("tp_typed" in line for line in lines)


def test_cli_status_never_prints_the_key(
    memory: MemoryKeyring, capsys: pytest.CaptureFixture[str]
) -> None:
    auth.set_key("tp_secret")
    assert auth.main(["status"]) == 0
    out = capsys.readouterr().out
    assert "system keychain" in out and "tp_secret" not in out
    assert auth.main(["set", "tp_secret"]) == 2  # keys never come from argv


def test_set_from_stdin_reads_one_line_without_a_terminal(
    memory: MemoryKeyring,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("tp_piped\nignored\n"))
    assert auth.main(["set", "--stdin"]) == 0
    assert memory.items == {("toolpath-camkit", "api-key"): "tp_piped"}
    out, err = capsys.readouterr()
    assert "Stored" in out and "tp_piped" not in out + err


@pytest.mark.parametrize("given", ["", "\n", "   \r\n"])
def test_set_from_stdin_refuses_an_empty_line(
    memory: MemoryKeyring,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    given: str,
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(given))
    assert auth.main(["set", "--stdin"]) == 2
    assert "empty_api_key" in capsys.readouterr().err
    assert memory.items == {}


def test_set_from_stdin_never_echoes_a_refused_key(
    memory: MemoryKeyring,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("tp bad key\n"))
    assert auth.main(["set", "--stdin"]) == 2
    out, err = capsys.readouterr()
    assert "invalid_api_key" in err and "bad" not in out + err
    assert auth.main(["set", "--stdin", "tp_from_argv"]) == 2
    assert memory.items == {}
