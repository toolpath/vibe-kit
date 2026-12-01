"""``Fusion.python`` against a fake add-in: results, preflight, refusals,
ledger rows and what a lost call is classified as (a host that dies
mid-request, one that stops answering, one whose calls keep timing out)."""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from defs_fakes import write_defs
from fusion_fakes import FakeHost, error, ok

from camkit.errors import FusionError, InvalidInput
from camkit.fusion import Fusion, pyexec
from camkit.fusion.apidefs import ENV_DEFS
from camkit.workspace.state import WorkspaceState

RECEIPT = {
    "mode": "write",
    "before": {"document": {"is_modified": False}},
    "after": {"document": {"is_modified": True}},
    "diff": {"changed": True, "modified": {"before": False, "after": True}},
}


@dataclass
class Rig:
    host: FakeHost
    runtime: Path
    home: Path

    def connect(self) -> Fusion:
        return Fusion.connect(runtime_dir=self.runtime).__enter__()


def _dead_pid() -> int:
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


@pytest.fixture
def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Rig]:
    home = tmp_path / "kit"
    monkeypatch.setenv("CAMKIT_HOME", str(home))
    monkeypatch.setenv(ENV_DEFS, str(write_defs(tmp_path)))
    host = FakeHost()
    runtime = home / "runtime" / "instances"
    with host:
        host.publish(runtime, pid=os.getpid())
        yield Rig(host, runtime, home)


def _payload(result: object = None, **extra: object) -> dict[str, object]:
    return {
        "stdout": "hi\n",
        "stderr": "",
        "output_dropped_bytes": 0,
        "receipt": RECEIPT,
        "duration_ms": 12.5,
        "result": result,
        **extra,
    }


def test_a_result_comes_back_typed(rig: Rig) -> None:
    rig.host.tools["kit_python"] = lambda a: ok(_payload({"n": a["args"]}))
    with Fusion.connect(runtime_dir=rig.runtime) as fusion:
        out = fusion.python(
            "result = args",
            mode="write",
            args={"x": 1},
            document=f"{fusion.instance_id}/session:1",
        )
    assert out.ok and out.result == {"n": {"x": 1}} and out.stdout == "hi\n"
    assert out.receipt is not None and out.receipt.changed
    assert "modified" in out.receipt.summary() and out.duration_ms == 12.5
    assert [w.id for w in out.warnings] == ["unrecorded_write"]
    name, sent = rig.host.calls[-1]
    assert name == "kit_python" and sent["expect_document"] == "session:1"
    assert sent["mode"] == "write" and sent["timeout_s"] == 30.0


def test_an_error_in_the_code_is_a_result_with_its_line(rig: Rig) -> None:
    body = {
        "error": "ZeroDivisionError: division by zero",
        "code": "python_error",
        "python_error": {
            "type": "ZeroDivisionError",
            "message": "division by zero",
            "frames": [{"line": 3, "function": "<module>"}],
            "traceback": "Traceback (your code):\n  line 3",
        },
        **_payload(),
    }
    rig.host.tools["kit_python"] = lambda a: error("ZeroDivisionError", body)
    with Fusion.connect(runtime_dir=rig.runtime) as fusion:
        out = fusion.python("x = 1\ny = 2\nz = 1 / 0\n")
    assert not out.ok and out.error is not None
    assert (out.error.code, out.error.type, out.error.line) == (
        "python_error",
        "ZeroDivisionError",
        3,
    )
    assert out.receipt is not None
    with pytest.raises(FusionError) as e:
        out.raise_for_error()
    assert e.value.code == "python_error"


def test_preflight_blocks_before_anything_is_sent_unless_overridden(rig: Rig) -> None:
    rig.host.tools["kit_python"] = lambda a: ok(_payload())
    code = "lib = adsk.cam.CAMManager.get().libraryManager.toolLibrarys"
    with Fusion.connect(runtime_dir=rig.runtime) as fusion:
        with pytest.raises(InvalidInput) as e:
            fusion.python(code)
        assert (
            e.value.code == "preflight_blocked" and "toolLibraries" in e.value.message
        )
        assert rig.host.calls == []
        warned = fusion.python(code, preflight="warn")
        assert [w.id for w in warned.warnings] == ["unknown_api_member"]
        assert warned.warnings[0].severity == "warn"
        assert fusion.python("x = (", preflight="off").ok
    assert len(rig.host.calls) == 2


def test_refusals_raise_and_a_write_needs_a_document(rig: Rig) -> None:
    stale = {"error": "moved", "blocked_by": ["active_document_changed"]}
    rig.host.tools["kit_python"] = lambda a: error("moved", stale)
    with Fusion.connect(runtime_dir=rig.runtime) as fusion:
        with pytest.raises(InvalidInput) as e:
            fusion.python("x = 1", mode="write")
        assert e.value.code == "document_required"
        with pytest.raises(FusionError) as f:
            fusion.python("x = 1", document=f"{fusion.instance_id}/session:9")
        assert f.value.code == "stale_document"
        with pytest.raises(InvalidInput):
            fusion.python("x = 1", timeout_s=301)


def _ledger(tmp_path: Path) -> tuple[WorkspaceState, pyexec.PythonLedger]:
    state = WorkspaceState.open(tmp_path / "ws")
    return state, state.python_ledger(document_name="Plate", data_file_id="urn:x")


def test_a_host_that_dies_mid_call_is_a_crash_and_the_row_stays_indeterminate(
    rig: Rig, tmp_path: Path
) -> None:
    # The process is gone by the time the client looks (a SIGKILL or a crash).
    rig.host.publish(rig.runtime, pid=_dead_pid())

    def die(arguments: dict[str, object]) -> dict[str, object]:
        raise ConnectionAbortedError("Fusion went away mid-call")

    rig.host.tools["kit_python"] = die
    state, ledger = _ledger(tmp_path)
    with (
        Fusion.connect(runtime_dir=rig.runtime) as fusion,
        pytest.raises(FusionError) as e,
    ):
        fusion.python(
            "cam.setups.item(0).name = 'x'",
            mode="write",
            document=f"{fusion.instance_id}/session:1",
            ledger=ledger,
        )
    assert e.value.code == "fusion_crashed"
    assert "camkit fusion start" in e.value.message
    assert e.value.details["sha256"] == pyexec.digest("cam.setups.item(0).name = 'x'")
    [row] = state.python_calls()
    assert row.state == "indeterminate" and row.error_code == "fusion_crashed"
    assert (
        row.code == "cam.setups.item(0).name = 'x'"
        and row.document == f"{rig.host.instance}/session:1"
    )


def test_timeouts_while_the_addin_answers_become_blocked(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pyexec, "REPLY_GRACE_S", 0.0)

    def slow(arguments: dict[str, object]) -> dict[str, object]:
        time.sleep(0.6)
        return ok(_payload())

    rig.host.tools["kit_python"] = slow
    with Fusion.connect(runtime_dir=rig.runtime) as fusion:
        with pytest.raises(FusionError) as first:
            fusion.python("x = 1", timeout_s=0.2)
        with pytest.raises(FusionError) as second:
            fusion.python("x = 1", timeout_s=0.2)
        rig.host.tools["kit_python"] = lambda a: ok(_payload())
        time.sleep(1.0)
        assert fusion.python("x = 1").ok
        assert not pyexec._timeouts_file(str(fusion.instance_id)).exists()
    assert first.value.code == "python_reply_lost"
    assert second.value.code == "fusion_blocked" and "dialog" in second.value.message


def test_an_instance_that_stops_answering_is_unresponsive(rig: Rig) -> None:
    with Fusion.connect(runtime_dir=rig.runtime) as fusion:
        rig.host.server.shutdown()
        rig.host.server.server_close()
        call = pyexec.PythonCall(
            "x", "d" * 64, "read", {}, None, str(fusion.instance_id), 1.0
        )
        lost = FusionError("fusion_unavailable", "gone")
        out = pyexec.classify_loss(fusion, call, lost, window_s=0.0)
    assert out.code == "fusion_unresponsive"


def test_ledger_rows_record_outcomes(rig: Rig, tmp_path: Path) -> None:
    rig.host.tools["kit_python"] = lambda a: ok(_payload(7))
    state, ledger = _ledger(tmp_path)
    with Fusion.connect(runtime_dir=rig.runtime) as fusion:
        fusion.python("result = 7", ledger=ledger)
        with pytest.raises(InvalidInput):
            fusion.python("ui.terminateActiveCommand()", ledger=ledger)
    blocked, done = state.python_calls()
    assert (done.state, done.outcome, done.changed) == ("done", "ok", True)
    assert done.duration_ms == 12.5 and done.data_file_id == "urn:x"
    assert (blocked.outcome, blocked.error_code) == (
        "preflight_blocked",
        "preflight_blocked",
    )
    assert rig.host.calls and len(rig.host.calls) == 1
