"""The Engine base URL: argument, then TOOLPATH_API_URL, then production."""

from __future__ import annotations

import pytest

from camkit.engine import Engine, resolve_base_url
from camkit.errors import InvalidInput


def test_default_is_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TOOLPATH_API_URL", raising=False)
    assert Engine.open().api_origin == "https://api.toolpath.com"


def test_environment_sets_the_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TOOLPATH_API_URL", " http://localhost:8080/ ")
    assert Engine.open().api_origin == "http://localhost:8080"


def test_explicit_argument_wins_over_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TOOLPATH_API_URL", "http://localhost:8080")
    engine = Engine.open(base_url="https://api.example.test")
    assert engine.api_origin == "https://api.example.test"
    assert resolve_base_url("https://x.test") == "https://x.test"


def test_blank_environment_falls_back_and_a_bad_one_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TOOLPATH_API_URL", "   ")
    assert Engine.open().api_origin == "https://api.toolpath.com"
    monkeypatch.setenv("TOOLPATH_API_URL", "ftp://nope")
    with pytest.raises(InvalidInput) as e:
        Engine.open()
    assert e.value.code == "invalid_base_url"


def test_default_port_is_the_same_origin() -> None:
    """The origin scopes receipts: ``:443`` must not start a second tenant."""
    assert Engine.open(base_url="https://API.toolpath.com:443/").api_origin == (
        "https://api.toolpath.com"
    )
    assert Engine.open(base_url="http://localhost:80").api_origin == (
        "http://localhost"
    )
    assert Engine.open(base_url="http://localhost:4000").api_origin == (
        "http://localhost:4000"
    )
    with pytest.raises(InvalidInput):
        Engine.open(base_url="http://localhost:99999")


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:3000", "http://[::1]:3000/", "http://LOCALHOST"]
)
def test_plain_http_is_allowed_on_loopback(url: str) -> None:
    assert Engine.open(base_url=url).api_origin.startswith("http://")


@pytest.mark.parametrize(
    "url", ["http://api.toolpath.com", "http://10.0.0.5:3000", "http://localhost.evil"]
)
def test_plain_http_elsewhere_is_refused(url: str) -> None:
    """The API key would cross the network in clear."""
    with pytest.raises(InvalidInput) as e:
        Engine.open(base_url=url)
    assert e.value.code == "invalid_base_url"
