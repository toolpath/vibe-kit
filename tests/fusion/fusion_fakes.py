"""Test doubles for the Fusion add-in: a real loopback host and a mocked ``adsk``."""

from __future__ import annotations

import importlib
import json
import os
import sys
import threading
import types
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Protocol, cast
from unittest.mock import MagicMock, Mock

import pytest

PROJECT = Path(__file__).resolve().parents[2]
ADDIN_SOURCE = PROJECT / "fusion-addin" / "ToolpathCAMKit"

type ToolFn = Callable[[dict[str, object]], dict[str, object]]


def ok(payload: object) -> dict[str, object]:
    return {
        "content": [{"type": "text", "text": json.dumps(payload)}],
        "isError": False,
    }


def error(text: str, payload: object = None) -> dict[str, object]:
    body = text if payload is None else json.dumps(payload)
    return {
        "content": [{"type": "text", "text": body}],
        "isError": True,
        "message": text,
    }


class FakeHost:
    """A loopback server speaking the add-in's auth, hello and JSON-RPC envelope."""

    def __init__(self, *, major: int = 1, instance: str | None = None) -> None:
        self.instance = instance or str(uuid.uuid4())
        self.token = "test-token-" + uuid.uuid4().hex
        self.major = major
        self.tools: dict[str, ToolFn] = {}
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.raw_reply: dict[str, object] | None = None
        self.dev = False
        self.api_defs: str | None = None
        self.requests = 0
        self.addin_path: str | None = None
        host = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def _send(
                self, status: int, body: object, headers: dict[str, str] | None = None
            ) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _authorized(self) -> bool:
                host.requests += 1
                if self.headers.get("Authorization") == f"Bearer {host.token}":
                    return True
                self._send(401, {"error": "unauthorized"})
                return False

            def do_GET(self) -> None:
                if not self._authorized():
                    return
                if self.path == "/camkit/hello":
                    self._send(200, host.hello())
                elif self.path == "/redirect":
                    self._send(302, {}, {"Location": "http://example.invalid/"})
                else:
                    self._send(404, {})

            def do_POST(self) -> None:
                if not self._authorized():
                    return
                length = int(self.headers.get("Content-Length", "0"))
                request = json.loads(self.rfile.read(length))
                rid = request.get("id")
                method = request.get("method")
                if method == "initialize":
                    result: dict[str, object] = {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "fake"},
                    }
                    self._send(
                        200,
                        {"jsonrpc": "2.0", "id": rid, "result": result},
                        {"Mcp-Session-Id": "s1"},
                    )
                    return
                params = request.get("params") or {}
                name = str(params.get("name"))
                arguments: dict[str, object] = dict(params.get("arguments") or {})
                host.calls.append((name, arguments))
                if host.raw_reply is not None:
                    self._send(200, {"jsonrpc": "2.0", "id": rid, **host.raw_reply})
                elif name not in host.tools:
                    err = {"code": -32602, "message": f"Tool not found: {name}"}
                    self._send(200, {"jsonrpc": "2.0", "id": rid, "error": err})
                else:
                    reply = host.tools[name](arguments)
                    self._send(200, {"jsonrpc": "2.0", "id": rid, "result": reply})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def hello(self) -> dict[str, object]:
        return {
            "protocol": {"major": self.major, "minor": 0},
            "addin_version": "0.1.0",
            "fusion_build": "test",
            "python": "3.14.7",
            "instance_uuid": self.instance,
            "capabilities": sorted(self.tools),
            "dev": self.dev,
            "api_defs": self.api_defs,
            "addin_path": self.addin_path,
        }

    def record(self) -> dict[str, object]:
        return {
            "instance_uuid": self.instance,
            "pid": os.getpid(),
            "port": self.port,
            "token": self.token,
            "protocol": {"major": self.major, "minor": 0},
            "addin_version": "0.1.0",
            "fusion_build": "test",
            "started_at": "2026-11-27T00:00:00+00:00",
        }

    def publish(self, directory: Path, **overrides: object) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{self.instance}.json"
        path.write_text(json.dumps({**self.record(), **overrides}))
        return path

    def __enter__(self) -> FakeHost:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        # shutdown() waits forever for a serve_forever that never started.
        if self._thread.is_alive():
            self.server.shutdown()
            self._thread.join(10.0)
        self.server.server_close()


def closed_port() -> int:
    server = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = int(server.server_address[1])
    server.server_close()
    return port


# -- host-side loading with a mocked adsk ----------------------------------------


class _Notifiable(Protocol):
    def notify(self, args: object) -> None: ...


class _Event:
    eventId = ""

    def __init__(self, event_id: str) -> None:
        self.eventId = event_id
        self.handlers: list[_Notifiable] = []

    def add(self, handler: _Notifiable) -> bool:
        self.handlers.append(handler)
        return True

    def remove(self, handler: _Notifiable) -> bool:
        self.handlers.remove(handler)
        return True


def mock_adsk() -> tuple[types.ModuleType, Mock]:
    """Mock ``adsk`` modules. Custom events fire synchronously on the caller.

    ``MagicMock`` namespaces let upstream modules combine enum members at import.
    """
    core, fusion, cam = MagicMock(), MagicMock(), MagicMock()
    core.CustomEventHandler = type(
        "CustomEventHandler", (), {"__init__": lambda self: None}
    )
    app = Mock()
    app.version = "2706.1.17-test"
    app.activeDocument = None
    events: dict[str, _Event] = {}

    def register(event_id: str) -> _Event:
        events[event_id] = _Event(event_id)
        return events[event_id]

    def fire(event_id: str, info: str = "") -> bool:
        for handler in list(events[event_id].handlers):
            handler.notify(types.SimpleNamespace(additionalInfo=info))
        return True

    app.registerCustomEvent.side_effect = register
    app.unregisterCustomEvent.side_effect = lambda event_id: (
        events.pop(event_id, None) is not None
    )
    app.fireCustomEvent.side_effect = fire
    core.Application.get.return_value = app
    adsk = types.ModuleType("adsk")
    for leaf, namespace in (
        ("core", core),
        ("fusion", fusion),
        ("cam", cam),
        ("drawing", MagicMock()),
    ):
        setattr(adsk, leaf, namespace)
    return adsk, app


@contextmanager
def addin_package(
    monkeypatch: pytest.MonkeyPatch, folder: Path, name: str | None = None
) -> Iterator[str]:
    """Make ``folder`` importable as a package (as Fusion does), with mocked adsk.

    Yields the package name; every module loaded under it is removed afterwards.
    """
    package = name or f"camkit_addin_{uuid.uuid4().hex[:8]}"
    adsk, _ = mock_adsk()
    for key in ("adsk", "adsk.core", "adsk.fusion", "adsk.cam", "adsk.drawing"):
        leaf = key.partition(".")[2]
        monkeypatch.setitem(sys.modules, key, getattr(adsk, leaf) if leaf else adsk)
    root = types.ModuleType(package)
    root.__path__ = [str(folder)]
    monkeypatch.setitem(sys.modules, package, root)
    importlib.invalidate_caches()
    try:
        yield package
    finally:
        for key in [
            k for k in sys.modules if k == package or k.startswith(package + ".")
        ]:
            del sys.modules[key]


def application() -> Mock:
    app = cast(MagicMock, sys.modules["adsk.core"]).Application.get()
    assert isinstance(app, Mock)
    return app
