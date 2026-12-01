"""The workspace ``kit_python`` ledger: schema 7, ``job.fusion_python``,
``job.python_ledger()`` and indeterminate calls in ``job.verify()``."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from ws_fakes import FakeEngine, FakeFusion, engine_factory, running

from camkit import Workspace
from camkit.engine import engine as engine_module
from camkit.fusion.pyexec import PythonCall
from camkit.workspace import DOCUMENT_ENV
from camkit.workspace import state as state_module
from camkit.workspace.state import WorkspaceState, schema_version


def ok(payload: object) -> dict[str, object]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload)}],
        "isError": False,
    }


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "kit"
    monkeypatch.setenv("CAMKIT_HOME", str(root))
    monkeypatch.delenv(DOCUMENT_ENV, raising=False)
    monkeypatch.delenv("TOOLPATH_API_KEY", raising=False)
    monkeypatch.setattr(engine_module, "_keyring_get", lambda: None)
    return root


@pytest.fixture
def fusion(home: Path) -> Iterator[FakeFusion]:
    fake = FakeFusion()
    with running(home, fake):
        yield fake


def test_schema_7_adds_the_ledger_in_one_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as m:
        m.setattr(state_module, "MIGRATIONS", state_module.MIGRATIONS[:6])
        old = WorkspaceState.open(tmp_path)
        assert old.version() == 6
        old.put_map("mesh", "k", {"a": 1}, {"b": 2})
    new = WorkspaceState.open(tmp_path)
    assert new.version() == schema_version() == 7
    assert new.get_map("mesh", "k") == {"b": 2}
    with closing(sqlite3.connect(new.path)) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
    assert "python_calls" in tables
    call = PythonCall("result = 1", "a" * 64, "read", {"n": 1}, None, "inst", 30.0)
    row = new.add_python_call(call, document_name="Plate")
    [listed] = new.python_calls()
    assert (listed.call_id, listed.state, listed.args) == (row, "sent", {"n": 1})


def test_a_sent_row_without_a_reply_lists_as_indeterminate(tmp_path: Path) -> None:
    state = WorkspaceState.open(tmp_path)
    call = PythonCall("x = 1", "b" * 64, "write", {}, "i/session:1", "i", 5.0)
    state.add_python_call(call)
    [row] = state.python_calls()
    assert row.status() == "sent"
    assert row.status(now=row.sent_at + 5.0 + state_module.PYTHON_LOST_AFTER_S + 1) == (
        "indeterminate"
    )


def test_fusion_python_records_every_call_and_verify_reports_lost_ones(
    fusion: FakeFusion,
) -> None:
    receipt = {"mode": "read", "before": {}, "after": {}, "diff": {"changed": False}}
    fusion.host.tools["kit_python"] = lambda a: ok(
        {"stdout": "", "stderr": "", "receipt": receipt, "duration_ms": 3, "result": 1}
    )
    for name in ("kit_find_owned", "kit_operation_list"):
        fusion.host.tools.setdefault(
            name,
            lambda a: ok(
                {
                    "group": "toolpath.camkit",
                    "owned": [],
                    "nodes": [],
                    "total": 0,
                    "offset": 0,
                    "next_offset": None,
                    "session_handle": fusion.document.session
                    if fusion.document
                    else None,
                }
            ),
        )
    with Workspace.active(engine_factory=engine_factory(FakeEngine())) as job:
        out = job.fusion_python("result = 1")
        assert out.ok and out.result == 1
        sent = fusion.host.calls[-1][1]
        assert sent["expect_document"] == fusion.document.session  # type: ignore[union-attr]
        lost = PythonCall("x", "c" * 64, "write", {}, str(job.document), "i", 1.0)
        row = job.state.add_python_call(lost)
        job.state.finish_python_call(row, outcome="indeterminate")
        ledger = job.python_ledger()
        assert [c.status() for c in ledger] == ["indeterminate", "done"]
        assert (
            "kit_python call" in ledger.summary()
            and "indeterminate" in ledger.summary()
        )
        notes = job.verify().notes
    assert any(f"#{row}" in n and "indeterminate" in n for n in notes)
