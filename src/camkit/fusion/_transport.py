"""Private loopback transport to one kit add-in instance.

JSON-RPC over HTTP (MCP ``2025-03-26`` ``initialize`` and ``tools/call``) with the
session bearer token. Environment proxies and redirects are disabled and every
request has an explicit timeout. Results use the upstream envelope:
``content[0].text`` holds JSON, and ``isError`` and JSON-RPC errors are checked
even on HTTP 200.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping

import httpx

from camkit import __version__
from camkit._json import JSONValue, arr, boolean, field, loads, obj, opt, string
from camkit.errors import CamKitError, FusionError, InvalidInput

from ._constants import HELLO_PATH, HOST, MCP_PATH, MCP_PROTOCOL_VERSION

log = logging.getLogger("camkit.fusion")

SESSION_HEADER = "Mcp-Session-Id"
CONNECT_TIMEOUT_S = 2.0
READ_TIMEOUT_S = 90.0
"""Longer than the host's 30 s main-thread budget, so its own timeout reports first."""

_STALE = frozenset({"active_document_changed", "unknown_document_handle"})
_SCALARS = (str, int, float, bool)


def _details(
    payload: Mapping[str, object],
) -> dict[str, str | int | float | bool | None]:
    out: dict[str, str | int | float | bool | None] = {}
    for key, value in payload.items():
        if value is None or isinstance(value, _SCALARS):
            out[key] = value
    return out


_STILL_RUNNING = "could NOT be cancelled"
"""Upstream's main-thread timeout once the handler started: it may still commit."""
_NOT_STARTED = ("cancelled before it started", "dropped before it started")
"""Upstream's main-thread timeout or drop before the handler ran: nothing changed."""


def refusal_error(text: str, payload: object) -> CamKitError:
    """Map a host ``isError`` result to a typed error."""
    if not isinstance(payload, dict):
        if text.startswith("No active design"):
            return FusionError("no_active_design", text)
        if _STILL_RUNNING in text:
            return FusionError("host_timeout", text)
        if any(marker in text for marker in _NOT_STARTED):
            return FusionError("host_busy", text)
        return FusionError("host_error", text)
    body = obj(payload, "result")
    message = body.get("error") or body.get("note") or text
    message = message if isinstance(message, str) else text
    blocked = body.get("blocked_by")
    if isinstance(blocked, list) and _STALE.intersection(
        b for b in blocked if isinstance(b, str)
    ):
        return FusionError("stale_document", message, details=_details(body))
    code = body.get("code")
    if code == "invalid_input":
        return InvalidInput("invalid_input", message, details=_details(body))
    error = FusionError(
        code if isinstance(code, str) and code else "host_error",
        message,
        details=_details(body),
    )
    error.payload = body
    return error


def decode_result(response: object) -> JSONValue:
    """Decode one JSON-RPC response into the tool's JSON payload."""
    body = obj(response, "response")
    if "error" in body and body["error"] is not None:
        err = obj(body["error"], "response.error")
        message = opt(err, "message", "response.error", string) or "JSON-RPC error"
        code = err.get("code")
        kind = "host_incompatible" if code in (-32601, -32602) else "host_error"
        raise FusionError(
            kind, message, details={"rpc_code": code if isinstance(code, int) else None}
        )
    result = obj(field(body, "result", "response", lambda v, p: v), "response.result")
    is_error = field(result, "isError", "response.result", boolean)
    content = arr(
        field(result, "content", "response.result", lambda v, p: v), "content"
    )
    if not content:
        raise FusionError("host_error", "The host returned an empty result")
    first = obj(content[0], "content[0]")
    text = field(first, "text", "content[0]", string)
    try:
        payload: JSONValue = loads(text, "content[0].text")
    except CamKitError:
        if is_error:
            raise refusal_error(text, None) from None
        raise
    if is_error:
        raise refusal_error(text, payload)
    return payload


class HostTransport:
    """One authenticated HTTP client for one add-in instance."""

    def __init__(
        self,
        port: int,
        token: str,
        *,
        connect_timeout_s: float = CONNECT_TIMEOUT_S,
        read_timeout_s: float = READ_TIMEOUT_S,
    ) -> None:
        self._client = httpx.Client(
            base_url=f"http://{HOST}:{port}",
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(read_timeout_s, connect=connect_timeout_s),
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        self._next_id = 0
        self._session: str | None = None

    def __repr__(self) -> str:
        return f"HostTransport({self._client.base_url})"

    def close(self) -> None:
        self._client.close()

    def _send(
        self,
        method: str,
        path: str,
        body: object = None,
        timeout_s: float | None = None,
    ) -> httpx.Response:
        headers = {SESSION_HEADER: self._session} if self._session else {}
        timeout = (
            httpx.USE_CLIENT_DEFAULT
            if timeout_s is None
            else httpx.Timeout(timeout_s, connect=CONNECT_TIMEOUT_S)
        )
        try:
            response = self._client.request(
                method, path, json=body, headers=headers, timeout=timeout
            )
        except httpx.TimeoutException as e:
            raise FusionError(
                "host_timeout", f"Fusion did not answer {path} in time"
            ) from e
        except httpx.TransportError as e:
            raise FusionError(
                "fusion_unavailable", "The Fusion add-in is not reachable"
            ) from e
        if response.status_code == 401:
            raise FusionError(
                "host_unauthorized", "The add-in refused the session token"
            )
        if response.status_code != 200:
            raise FusionError(
                "host_error",
                f"The add-in answered HTTP {response.status_code} on {path}",
            )
        return response

    def hello(self, timeout_s: float | None = None) -> Mapping[str, object]:
        response = self._send("GET", HELLO_PATH, timeout_s=timeout_s)
        return obj(loads(response.content, "hello"), "hello")

    def _rpc(
        self, method: str, params: Mapping[str, object], timeout_s: float | None = None
    ) -> httpx.Response:
        self._next_id += 1
        body = {
            "jsonrpc": "2.0",
            "id": self._next_id,
            "method": method,
            "params": dict(params),
        }
        return self._send("POST", MCP_PATH, body, timeout_s)

    def initialize(self) -> None:
        response = self._rpc(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "toolpath-camkit", "version": __version__},
            },
        )
        body = obj(loads(response.content, "initialize"), "initialize")
        result = obj(
            field(body, "result", "initialize", lambda v, p: v), "initialize.result"
        )
        version = field(result, "protocolVersion", "initialize.result", string)
        if version != MCP_PROTOCOL_VERSION:
            raise FusionError(
                "host_incompatible",
                f"The add-in speaks MCP {version}, not {MCP_PROTOCOL_VERSION}",
            )
        self._session = response.headers.get(SESSION_HEADER)

    def call(
        self,
        tool: str,
        arguments: Mapping[str, JSONValue],
        *,
        timeout_s: float | None = None,
    ) -> JSONValue:
        """Call ``tool`` and return its decoded JSON payload."""
        started = time.monotonic()
        response = self._rpc(
            "tools/call", {"name": tool, "arguments": dict(arguments)}, timeout_s
        )
        try:
            return decode_result(loads(response.content, "response"))
        finally:
            log.debug(
                "fusion call",
                extra={
                    "operation": tool,
                    "duration_s": round(time.monotonic() - started, 3),
                },
            )
