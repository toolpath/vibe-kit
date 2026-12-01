"""Fixtures for Engine tests: a fake Engine, a source file and an opener."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Protocol

import pytest
from toolpath import WaitForJobReconnect

from camkit.engine import Engine, ReceiptStore
from camkit.engine import engine as engine_module

from .fake import API_KEY, FakeEngine


class Opener(Protocol):
    def __call__(self, store: ReceiptStore | None = None) -> Engine: ...


FAST_RECONNECT = WaitForJobReconnect(
    delays=(0.0,), give_up_after=0.0, quiet_after=5.0, look_on_loss=True
)


@pytest.fixture(autouse=True)
def _no_keyring(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never touch the real OS keyring or a real key from the environment."""
    monkeypatch.delenv("TOOLPATH_API_KEY", raising=False)
    monkeypatch.setattr(engine_module, "_keyring_get", lambda: None)


@pytest.fixture
def fake() -> FakeEngine:
    return FakeEngine()


@pytest.fixture
def source(tmp_path: Path) -> Path:
    p = tmp_path / "plate.step"
    p.write_bytes(b"ISO-10303-21;\n/* synthetic plate */\nEND-ISO-10303-21;\n")
    return p


@pytest.fixture
def open_engine(fake: FakeEngine) -> Iterator[Opener]:
    opened: list[Engine] = []

    def make(store: ReceiptStore | None = None) -> Engine:
        e = Engine.open(
            api_key=API_KEY,
            base_url="https://api.example.test",
            store=store,
            timeout_s=5.0,
            _transport=fake.transport,
            _reconnect=FAST_RECONNECT,
        )
        opened.append(e)
        return e

    yield make
    for e in opened:
        e.close()
