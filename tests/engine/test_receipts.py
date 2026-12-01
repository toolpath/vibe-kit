"""Receipt stores: unique claims, compare-and-set updates, restarts."""

from __future__ import annotations

import multiprocessing
import os
import sys
import types
import uuid
from collections.abc import Callable
from pathlib import Path
from threading import Barrier

import pytest

from camkit.engine import MemoryReceiptStore, ReceiptStore, SqliteReceiptStore
from camkit.engine import engine as engine_module
from camkit.engine.receipts import ReceiptConflict


@pytest.fixture(params=["memory", "sqlite"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> ReceiptStore:
    if request.param == "memory":
        return MemoryReceiptStore()
    return SqliteReceiptStore(tmp_path / "s.sqlite3")


def test_claim_is_unique_and_attaches(store: ReceiptStore) -> None:
    a, created_a = store.claim(
        "fp", tenant="t", operation="plan", request="{}", owner="o1"
    )
    b, created_b = store.claim(
        "fp", tenant="t", operation="plan", request="{}", owner="o2"
    )
    assert created_a and not created_b
    assert b.idempotency_key == a.idempotency_key and b.owner == "o1"
    assert a.state == "pending"


def test_update_is_compare_and_set(store: ReceiptStore) -> None:
    r, _ = store.claim("fp", tenant="t", operation="plan", request="{}", owner="o")
    q = store.update("fp", attempt=r.attempt, state="queued", job_id="j1")
    assert (q.state, q.job_id) == ("queued", "j1")
    restarted = store.restart("fp", attempt=q.attempt, owner="o2")
    assert restarted.attempt == 2 and restarted.job_id is None
    assert restarted.idempotency_key != r.idempotency_key
    with pytest.raises(ReceiptConflict):
        store.update("fp", attempt=1, state="failed")
    with pytest.raises(ReceiptConflict):
        store.restart("fp", attempt=1, owner="o3")


def test_sqlite_survives_reopen(tmp_path: Path) -> None:
    path = tmp_path / "s.sqlite3"
    r, _ = SqliteReceiptStore(path).claim(
        "fp", tenant="t", operation="analyze", request='{"a":1}', owner="o"
    )
    again = SqliteReceiptStore(path).get("fp")
    assert again == r


def test_keys_are_bare_uuids(store: ReceiptStore) -> None:
    """The Engine reuses a UUID key as the job id and honors its replay even
    out of quota; any other key gets 402 on replay and the kit would pay again."""
    r, _ = store.claim("fp", tenant="t", operation="plan", request="{}", owner="o")
    again = store.restart("fp", attempt=r.attempt, owner="o")
    for key in (r.idempotency_key, again.idempotency_key):
        assert str(uuid.UUID(key)) == key


def _race(path: str, barrier: Barrier, n: int) -> tuple[str, bool, bool]:
    """One process: claim together, then all try to restart attempt 1."""
    store = SqliteReceiptStore(path, busy_timeout_s=30.0)
    barrier.wait()
    rec, created = store.claim(
        "fp", tenant="t", operation="analyze", request="{}", owner=f"p{n}"
    )
    barrier.wait()
    try:
        store.restart("fp", attempt=1, owner=f"p{n}")
        won = True
    except ReceiptConflict:
        won = False
    return rec.idempotency_key, created, won


def test_sqlite_claims_are_unique_across_processes(tmp_path: Path) -> None:
    path = str(tmp_path / "s.sqlite3")
    SqliteReceiptStore(path)  # schema first
    n = 8
    ctx = multiprocessing.get_context("spawn")
    with ctx.Manager() as manager, ctx.Pool(n) as pool:
        barrier = manager.Barrier(n, timeout=60)
        out = pool.starmap(_race, [(path, barrier, i) for i in range(n)])
    keys = {key for key, _, _ in out}
    assert len(keys) == 1, "every process attached to the one claimed key"
    assert sum(created for _, created, _ in out) == 1
    assert sum(won for _, _, won in out) == 1
    final = SqliteReceiptStore(path).get("fp")
    assert final is not None and final.attempt == 2


class _FakeWinApi:
    """Stands in for ``ctypes`` + kernel32 (not a real Windows run)."""

    def __init__(self, handle: int, last_error: int, exit_code: int) -> None:
        self.handle, self.last_error, self.exit_code = handle, last_error, exit_code
        self.closed: list[int] = []
        self.opened: list[tuple[int, bool, int]] = []

    def module(self) -> tuple[types.ModuleType, types.ModuleType]:
        api = self

        class DWORD:
            def __init__(self, value: int = 0) -> None:
                self.value = value

        class Function:
            def __init__(self, call: Callable[..., int]) -> None:
                self.call = call
                self.argtypes: object = None
                self.restype: object = None

            def __call__(self, *args: object) -> int:
                return self.call(*args)

        def open_process(access: int, inherit: bool, pid: int) -> int:
            api.opened.append((access, inherit, pid))
            return api.handle

        def exit_code(handle: int, out: DWORD) -> int:
            out.value = api.exit_code
            return 1

        def close(handle: int) -> int:
            api.closed.append(handle)
            return 1

        kernel32 = types.SimpleNamespace(
            OpenProcess=Function(open_process),
            GetExitCodeProcess=Function(exit_code),
            CloseHandle=Function(close),
        )
        wintypes = types.ModuleType("ctypes.wintypes")
        wintypes.DWORD = DWORD  # type: ignore[attr-defined]
        wintypes.BOOL = wintypes.HANDLE = int  # type: ignore[attr-defined]
        ctypes = types.ModuleType("ctypes")
        ctypes.WinDLL = lambda name, use_last_error=False: kernel32  # type: ignore[attr-defined]
        ctypes.get_last_error = lambda: api.last_error  # type: ignore[attr-defined]
        ctypes.byref = lambda value: value  # type: ignore[attr-defined]
        ctypes.POINTER = lambda kind: kind  # type: ignore[attr-defined]
        ctypes.wintypes = wintypes  # type: ignore[attr-defined]
        return ctypes, wintypes


@pytest.mark.parametrize(
    ("handle", "last_error", "exit_code", "alive"),
    [
        (7, 0, 259, True),  # STILL_ACTIVE
        (7, 0, 0, False),  # exited, handle still held somewhere
        (0, 87, 0, False),  # no such process (ERROR_INVALID_PARAMETER)
        (0, 5, 0, True),  # another user's process (ERROR_ACCESS_DENIED)
    ],
)
def test_owner_liveness_on_windows_never_signals_the_process(
    monkeypatch: pytest.MonkeyPatch,
    handle: int,
    last_error: int,
    exit_code: int,
    alive: bool,
) -> None:
    # os.kill(pid, 0) on Windows calls TerminateProcess on the receipt's owner.
    def kill(pid: int, sig: int) -> None:
        raise AssertionError("os.kill must not be used on Windows")

    api = _FakeWinApi(handle, last_error, exit_code)
    ctypes, wintypes = api.module()
    monkeypatch.setattr(os, "kill", kill)
    monkeypatch.setitem(sys.modules, "ctypes", ctypes)
    monkeypatch.setitem(sys.modules, "ctypes.wintypes", wintypes)
    monkeypatch.setattr(sys, "platform", "win32")
    result = engine_module._pid_alive(4242)
    monkeypatch.undo()
    assert result is alive
    assert api.opened == [(0x1000, False, 4242)]
    assert api.closed == ([7] if handle else [])


def test_owner_liveness_on_posix_asks_with_signal_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "kill", lambda p, s: sent.append((p, s)))
    assert engine_module._pid_alive(4242)
    assert sent == [(4242, 0)]
