"""Discovery: stale records, protocol majors and instance choice."""

from __future__ import annotations

import errno
import os
from pathlib import Path

import httpx
import pytest
from fusion_fakes import FakeHost, closed_port, ok

from camkit.errors import FusionError
from camkit.fusion import Fusion
from camkit.fusion._discovery import _record, choose, probe, read_records
from camkit.fusion._transport import HostTransport


def test_no_records_is_fusion_unavailable(tmp_path: Path) -> None:
    with pytest.raises(FusionError) as e:
        choose(None, tmp_path)
    assert e.value.code == "fusion_unavailable"


def test_stale_and_malformed_records_are_dropped(tmp_path: Path) -> None:
    with FakeHost() as live, FakeHost() as other, FakeHost() as refused:
        live.publish(tmp_path)
        other.publish(tmp_path, port=closed_port())  # nothing listens there
        refused.publish(tmp_path, token="not-its-token")  # a live host says 401
        (tmp_path / "junk.json").write_text("{not json")
        assert len(read_records(tmp_path)) == 3
        record, hello = choose(None, tmp_path)
        assert record.instance_id == live.instance == hello.instance_id
        assert refused.requests == 1


def test_a_record_that_cannot_be_sent_is_dropped(tmp_path: Path) -> None:
    # One corrupt record must not take down discovery of the live instance.
    with FakeHost() as live:
        live.publish(tmp_path)
        for bad in (
            {"token": "tök"},
            {"token": "tok\r\nX-Injected: 1"},
            {"port": 70000},
        ):
            unsent = FakeHost()
            unsent.publish(tmp_path, **bad)
            unsent.__exit__()
        assert len(read_records(tmp_path)) == 1
        record, _ = choose(None, tmp_path)
        assert record.instance_id == live.instance


def test_record_answered_by_another_instance_is_stale(tmp_path: Path) -> None:
    with FakeHost() as host:
        host.publish(tmp_path, instance_uuid="00000000-0000-0000-0000-000000000000")
        with pytest.raises(FusionError) as e:
            choose(None, tmp_path)
        assert e.value.code == "fusion_unavailable"


def test_several_live_instances_need_a_choice(tmp_path: Path) -> None:
    with FakeHost() as a, FakeHost() as b:
        a.publish(tmp_path)
        b.publish(tmp_path)
        with pytest.raises(FusionError) as e:
            choose(None, tmp_path)
        assert e.value.code == "choose_instance"
        assert {c["instance"] for c in e.value.choices} == {a.instance, b.instance}
        assert all("token" not in c for c in e.value.choices)
        record, _ = choose(b.instance, tmp_path)
        assert record.instance_id == b.instance


def test_incompatible_protocol_major(tmp_path: Path) -> None:
    with FakeHost(major=2) as host:
        host.publish(tmp_path, protocol={"major": 2, "minor": 0})
        with pytest.raises(FusionError) as e:
            choose(None, tmp_path)
        assert e.value.code == "host_incompatible"


def test_connect_initializes_and_reports_capabilities(tmp_path: Path) -> None:
    with FakeHost() as host:
        host.tools["kit_context"] = lambda args: ok({})
        host.publish(tmp_path)
        with Fusion.connect(runtime_dir=tmp_path) as fusion:
            assert fusion.instance_id == host.instance
            assert "kit_context" in fusion.capabilities
            assert host.token not in repr(fusion)


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="POSIX modes")
def test_unreadable_runtime_dir_is_filesystem_denied(tmp_path: Path) -> None:
    runtime = tmp_path / "instances"
    runtime.mkdir()
    runtime.chmod(0)
    try:
        with pytest.raises(FusionError) as e:
            read_records(runtime)
    finally:
        runtime.chmod(0o700)
    assert e.value.code == "filesystem_denied"
    assert str(runtime) in e.value.message
    assert e.value.details["resource"] == str(runtime)


def test_missing_runtime_dir_has_no_records(tmp_path: Path) -> None:
    assert read_records(tmp_path / "absent") == []


def test_denied_loopback_is_not_a_stale_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse_connect(self: HostTransport, timeout_s: float | None = None) -> None:
        request = httpx.Request("GET", "http://127.0.0.1:50123/camkit/hello")
        try:
            try:
                raise PermissionError(errno.EPERM, "Operation not permitted")
            except PermissionError as e:
                raise httpx.ConnectError("denied", request=request) from e
        except httpx.ConnectError as e:
            raise FusionError("fusion_unavailable", "unreachable") from e

    monkeypatch.setattr(HostTransport, "hello", refuse_connect)
    with FakeHost() as host:
        host.publish(tmp_path, port=50123)
        with pytest.raises(FusionError) as e:
            probe(read_records(tmp_path)[0])
        assert e.value.code == "loopback_denied"
        assert "127.0.0.1:50123" in e.value.message
        with pytest.raises(FusionError) as e:
            choose(None, tmp_path)
        assert e.value.code == "loopback_denied"


def _dead_pid() -> int:
    import subprocess
    import sys

    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def test_a_record_of_a_dead_process_is_removed_without_sending_its_token(
    tmp_path: Path,
) -> None:
    # Review r1: a crashed Fusion left its record, and every connect probed it,
    # sending the dead session's token to whatever owns that port now.
    with FakeHost() as host:
        path = host.publish(tmp_path, pid=_dead_pid())
        assert probe(_record(path)) is None
        with pytest.raises(FusionError) as e:
            choose(None, tmp_path)
        assert e.value.code == "fusion_unavailable"
        assert host.requests == 0
        assert not path.exists()
