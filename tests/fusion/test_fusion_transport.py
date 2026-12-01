"""Transport envelope decoding, auth and error mapping against a loopback fake host."""

from __future__ import annotations

import pytest
from fusion_fakes import FakeHost, error, ok

from camkit.errors import FusionError, InvalidInput
from camkit.fusion._transport import HostTransport, decode_result


def _call(host: FakeHost, tool: str = "t", token: str | None = None) -> object:
    transport = HostTransport(host.port, token or host.token, read_timeout_s=5)
    try:
        transport.initialize()
        return transport.call(tool, {"a": 1})
    finally:
        transport.close()


def test_call_returns_decoded_payload_and_sends_arguments() -> None:
    with FakeHost() as host:
        host.tools["t"] = lambda args: ok({"echo": args, "x": 1.25})
        assert _call(host) == {"echo": {"a": 1}, "x": 1.25}
        assert host.calls == [("t", {"a": 1})]


def test_wrong_token_is_refused() -> None:
    with FakeHost() as host:
        host.tools["t"] = lambda args: ok({})
        with pytest.raises(FusionError) as e:
            _call(host, token="wrong")
        assert e.value.code == "host_unauthorized"


@pytest.mark.parametrize(
    ("result", "code"),
    [
        (
            error("No active design. Create or open a document first."),
            "no_active_design",
        ),
        (
            error("x", {"code": "no_active_design", "error": "No active design."}),
            "no_active_design",
        ),
        (error("x", {"code": "save_required", "error": "Save it."}), "save_required"),
        (
            error("x", {"blocked_by": ["active_document_changed"], "note": "moved"}),
            "stale_document",
        ),
        (
            error("x", {"blocked_by": ["unknown_document_handle"], "note": "gone"}),
            "stale_document",
        ),
        (error("Tool 'x' failed: boom"), "host_error"),
        (
            error(
                "Tool 'x' failed: Handler is still running after 30s and could NOT "
                "be cancelled (an in-flight main-thread operation cannot be "
                "interrupted). It may still COMMIT its result."
            ),
            "host_timeout",
        ),
        (
            error(
                "Tool 'x' failed: Handler execution timed out (30s); the operation "
                "was cancelled before it started running. No change was made - "
                "safe to retry."
            ),
            "host_busy",
        ),
        (
            error(
                "Tool 'x' failed: Handler execution was dropped before it started "
                "(shutdown). No change was made - safe to retry."
            ),
            "host_busy",
        ),
        (
            error("x", {"code": "revision_changed", "observed": "r2"}),
            "revision_changed",
        ),
    ],
)
def test_is_error_results_map_to_codes(result: dict[str, object], code: str) -> None:
    with FakeHost() as host:
        host.tools["t"] = lambda args: result
        with pytest.raises(FusionError) as e:
            _call(host)
        assert e.value.code == code


def test_invalid_input_refusal_is_invalid_input() -> None:
    with FakeHost() as host:
        host.tools["t"] = lambda args: error(
            "x", {"code": "invalid_input", "error": "bad"}
        )
        with pytest.raises(InvalidInput):
            _call(host)


def test_jsonrpc_error_on_http_200_is_raised() -> None:
    with FakeHost() as host:
        with pytest.raises(FusionError) as e:
            _call(host, tool="missing")
        assert e.value.code == "host_incompatible"
        host.raw_reply = {"error": {"code": -32603, "message": "internal"}}
        with pytest.raises(FusionError) as e:
            _call(host)
        assert e.value.code == "host_error"


def test_result_without_is_error_is_a_decode_failure() -> None:
    with pytest.raises(Exception) as e:
        decode_result({"jsonrpc": "2.0", "id": 1, "result": {"content": []}})
    assert "isError" in str(e.value)


def test_environment_proxy_is_ignored_and_redirects_not_followed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    with FakeHost() as host:
        host.tools["t"] = lambda args: ok({"ok": True})
        assert _call(host) == {"ok": True}
        transport = HostTransport(host.port, host.token, read_timeout_s=5)
        try:
            with pytest.raises(FusionError) as e:
                transport._send("GET", "/redirect")
            assert e.value.code == "host_error"
        finally:
            transport.close()
