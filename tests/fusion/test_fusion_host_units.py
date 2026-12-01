"""Host-side units loaded from the add-in source with a mocked adsk."""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import socket
import stat
import sys
import threading
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType

import pytest
from fusion_fakes import ADDIN_SOURCE, addin_package

from camkit import paths
from camkit.fusion import _constants as client_constants

type Loader = Callable[[str], ModuleType]


@pytest.fixture
def host_module(monkeypatch: pytest.MonkeyPatch) -> Iterator[Loader]:
    with addin_package(monkeypatch, ADDIN_SOURCE) as package:

        def load(name: str) -> ModuleType:
            return importlib.import_module(f"{package}.camkit_host.{name}")

        yield load


def test_constants_agree_with_client(host_module: Loader) -> None:
    host = host_module("constants")
    for name in (
        "PROTOCOL_MAJOR",
        "PROTOCOL_MINOR",
        "MCP_PROTOCOL_VERSION",
        "MCP_PATH",
        "HELLO_PATH",
        "HOST",
        "ATTRIBUTE_GROUP",
        "DEV_MARKER",
    ):
        assert getattr(host, name) == getattr(client_constants, name), name
    import camkit

    assert camkit.__version__ == host.ADDIN_VERSION
    manifest = json.loads((ADDIN_SOURCE / "ToolpathCAMKit.manifest").read_text())
    assert manifest["version"] == camkit.__version__
    assert manifest["id"] == "5349e248-1896-5602-9d12-d0b135d87be8"


def test_runtime_dir_matches_client_paths(
    host_module: Loader, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    discovery = host_module("discovery")
    monkeypatch.delenv("CAMKIT_HOME", raising=False)
    for platform in ("darwin", "win32", "linux"):
        assert discovery.kit_root(platform) == paths.kit_root(platform)
    monkeypatch.setenv("CAMKIT_HOME", str(tmp_path))
    assert discovery.runtime_dir() == paths.runtime_dir()


@pytest.mark.parametrize("xdg", [None, "xdg-data"])
@pytest.mark.parametrize("platform", ["darwin", "win32", "linux", "freebsd14"])
def test_kit_root_has_one_answer_in_all_three_copies(
    host_module: Loader,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    platform: str,
    xdg: str | None,
) -> None:
    # The add-in runs in Fusion's Python and cannot import camkit, so the path
    # logic exists in camkit.paths, camkit_host.discovery and the entry script.
    entry_spec = importlib.util.spec_from_file_location(
        "camkit_entry_under_test", ADDIN_SOURCE / "ToolpathCAMKit.py"
    )
    assert entry_spec is not None and entry_spec.loader is not None
    entry = importlib.util.module_from_spec(entry_spec)
    entry_spec.loader.exec_module(entry)
    discovery = host_module("discovery")
    monkeypatch.delenv("CAMKIT_HOME", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    if xdg is None:
        monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    else:
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / xdg))
    expected = paths.kit_root(platform)
    assert discovery.kit_root(platform) == expected
    assert entry._log_path(platform) == expected / "runtime" / "addin.log"
    monkeypatch.setenv("CAMKIT_HOME", str(tmp_path / "home"))
    assert paths.kit_root(platform) == tmp_path / "home"
    assert discovery.kit_root(platform) == tmp_path / "home"
    assert entry._log_path(platform) == tmp_path / "home" / "runtime" / "addin.log"


@pytest.mark.skipif(os.name == "nt", reason="POSIX modes")
def test_discovery_record_is_private_and_atomic(
    host_module: Loader, tmp_path: Path
) -> None:
    discovery = host_module("discovery")
    directory = tmp_path / "runtime" / "instances"
    path = discovery.write_record(directory, "abc", {"port": 1, "token": "t"})
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    path2 = discovery.write_record(directory, "abc", {"port": 2, "token": "t"})
    assert path2 == path and json.loads(path.read_text())["port"] == 2
    assert sorted(p.name for p in directory.iterdir()) == ["abc.json"]
    discovery.remove_record(path)
    discovery.remove_record(path)
    assert not path.exists()


def test_failed_write_leaves_no_partial_record(
    host_module: Loader, tmp_path: Path
) -> None:
    discovery = host_module("discovery")
    with pytest.raises(TypeError):
        discovery.write_record(tmp_path, "abc", {"bad": object()})
    assert list(tmp_path.iterdir()) == []


def test_bearer_check(host_module: Loader) -> None:
    auth = host_module("auth")
    assert auth.bearer_ok("Bearer s3cret", "s3cret")
    assert auth.bearer_ok("bearer s3cret", "s3cret")
    for header in (None, "", "Bearer", "Bearer wrong", "Basic s3cret", "s3cret"):
        assert not auth.bearer_ok(header, "s3cret")
    assert not auth.bearer_ok("Bearer ", "")


class _Upstream(BaseHTTPRequestHandler):
    """Stands in for upstream's MCPHandler: answers every route with 200."""

    def log_message(self, *args: object) -> None:
        pass

    def _origin_ok(self) -> bool:
        return self.headers.get("Origin") in (None, "http://localhost")

    def _reply(self) -> None:
        body = json.dumps({"route": self.path, "method": self.command}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self._reply()

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self._reply()


def _request(
    port: int, method: str, path: str, headers: dict[str, str]
) -> tuple[int, bytes]:
    data = b"{}" if method == "POST" else None
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, method=method, headers=headers
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def test_every_route_requires_the_token(host_module: Loader) -> None:
    auth = host_module("auth")
    handler = auth.authenticated_handler(_Upstream, "tok", lambda: b'{"hello": true}')
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = int(server.server_address[1])
    good = {"Authorization": "Bearer tok"}
    try:
        for method, path in (
            ("GET", "/camkit/hello"),
            ("GET", "/health"),
            ("POST", "/mcp"),
            ("DELETE", "/mcp"),
        ):
            assert _request(port, method, path, {})[0] == 401, (method, path)
            assert (
                _request(port, method, path, {"Authorization": "Bearer nope"})[0] == 401
            )
        assert _request(port, "GET", "/camkit/hello", good) == (200, b'{"hello": true}')
        assert _request(port, "POST", "/mcp", good)[0] == 200
        assert _request(port, "GET", "/health", good)[0] == 200
        assert _request(port, "DELETE", "/mcp", good)[0] == 405
        bad_origin = {**good, "Origin": "http://evil.example"}
        assert _request(port, "GET", "/camkit/hello", bad_origin)[0] == 403
    finally:
        server.shutdown()
        server.server_close()


def test_an_unfinished_request_is_dropped(
    host_module: Loader, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Before any token is checked: a local client that never ends its headers
    # must not hold a server thread forever.
    auth = host_module("auth")
    monkeypatch.setattr(auth, "SOCKET_TIMEOUT_S", 0.2)
    handler = auth.authenticated_handler(_Upstream, "tok", lambda: b"{}")
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        address = ("127.0.0.1", int(server.server_address[1]))
        with socket.create_connection(address, timeout=5) as conn:
            conn.sendall(b"GET /camkit/hello HTTP/1.0\r\n")
            assert conn.recv(1024) == b""  # closed by the server, not timed out here
    finally:
        server.shutdown()
        server.server_close()


def test_empty_token_is_rejected(host_module: Loader) -> None:
    auth = host_module("auth")
    with pytest.raises(ValueError):
        auth.authenticated_handler(_Upstream, "", lambda: b"")


def test_kit_capture_writes_only_new_files_inside_the_kit_workspaces(
    host_module: Loader, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Review 2026-11-30 (R1): Fusion is unsandboxed, so kit_capture created a
    # STEP at any absolute path an agent named.
    root = tmp_path / "kit"
    monkeypatch.setenv("CAMKIT_HOME", str(root))
    capture_path = host_module("kit_document").capture_path
    artifacts = root / "workspaces" / "fusion" / "ab12" / "artifacts"
    artifacts.mkdir(parents=True)
    good = artifacts / ".incoming-1.step"
    assert capture_path(str(good)) == good
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (artifacts / "link").symlink_to(outside, target_is_directory=True)
    (artifacts / "old.step").write_text("x")
    (artifacts / "dangling.step").symlink_to(outside / "missing.step")
    refused = {
        "relative": "x.step",
        "outside": str(outside / "x.step"),
        "kit root": str(root / "x.step"),
        "dot-dot": str(artifacts / ".." / ".." / ".." / ".." / "x.step"),
        "through a link": str(artifacts / "link" / "x.step"),
        "existing": str(artifacts / "old.step"),
        "dangling link": str(artifacts / "dangling.step"),
        "not step": str(artifacts / "x.txt"),
        "missing folder": str(artifacts / "nope" / "x.step"),
    }
    for why, raw in refused.items():
        assert isinstance(capture_path(raw), str), why
    assert not (outside / "missing.step").exists()


_FAKE_LIFECYCLE = """\
VERSION = {version!r}
started = []
_running = None


def start():
    global _running
    started.append(VERSION)
    _running = VERSION
    return True


def stop():
    global _running
    started.clear()
    _running = None
"""


def _load_entry(folder: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The entry file as Fusion 2706 on macOS loads it: top level, no package."""
    spec = importlib.util.spec_from_file_location(
        "ToolpathCAMKit", folder / "ToolpathCAMKit.py"
    )
    assert spec is not None and spec.loader is not None
    entry = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "ToolpathCAMKit", entry)
    spec.loader.exec_module(entry)
    assert not entry.__package__
    return entry


def test_stop_and_run_after_an_upgrade_loads_the_new_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Review r1: the private package stayed in sys.modules, so "stop and run
    # ToolpathCAMKit" after an upgrade kept serving the old host code.
    monkeypatch.setenv("CAMKIT_HOME", str(tmp_path / "kit"))
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    folder = tmp_path / "ToolpathCAMKit"
    host = folder / "camkit_host"
    host.mkdir(parents=True)
    (folder / "ToolpathCAMKit.py").write_bytes(
        (ADDIN_SOURCE / "ToolpathCAMKit.py").read_bytes()
    )
    (host / "__init__.py").write_text("")
    (host / "lifecycle.py").write_text(_FAKE_LIFECYCLE.format(version="old"))
    private = "toolpath_camkit_addin"
    try:
        entry = _load_entry(folder, monkeypatch)
        entry.run({})
        old = sys.modules[f"{private}.camkit_host.lifecycle"]
        assert old.started == ["old"]
        entry.stop({})
        assert old.started == []
        assert not [k for k in sys.modules if k.split(".")[0] == private]

        (host / "lifecycle.py").write_text(_FAKE_LIFECYCLE.format(version="new"))
        entry = _load_entry(folder, monkeypatch)
        entry.run({})
        assert sys.modules[f"{private}.camkit_host.lifecycle"].started == ["new"]

        # A run without a stop in between (stop failed) stops the running host
        # first, so no second one starts beside it, then loads fresh code.
        running = sys.modules[f"{private}.camkit_host.lifecycle"]
        (host / "lifecycle.py").write_text(_FAKE_LIFECYCLE.format(version="newer"))
        entry.run({})
        assert running.started == [] and running._running is None
        assert sys.modules[f"{private}.camkit_host.lifecycle"].started == ["newer"]
    finally:
        for key in [k for k in sys.modules if k.split(".")[0] == private]:
            del sys.modules[key]
