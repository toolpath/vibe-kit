"""Start and stop the kit host: main-thread dispatcher, authenticated server,
discovery record. Called from ``ToolpathCAMKit.run``/``stop`` on the main thread.
"""

from __future__ import annotations

import datetime
import json
import os
import platform
import secrets
import uuid
from dataclasses import dataclass
from pathlib import Path

import adsk.core

from . import auth, constants, discovery, registration, upstream


class NullJobStore:
    """Stands in for upstream's drawing-job store so nothing is written under ~.

    The kit registers no deferred (drawing) tools, so it is never used.
    """

    def accept(
        self, request_key: str, tool_name: str, arguments: object
    ) -> tuple[None, bool, str]:
        return (
            None,
            False,
            "Deferred jobs are not available in the Toolpath CAM Kit host.",
        )

    def get(self, request_key: str) -> None:
        return None


@dataclass(slots=True)
class _Running:
    http_server: object
    thread: object
    record: Path


_running: _Running | None = None


def api_defs_dir() -> str | None:
    """Fusion's API definition files for this build (``camkit api``, preflight)."""
    try:
        here = Path(adsk.core.__file__).resolve().parent / "defs" / "adsk"
    except (AttributeError, TypeError, OSError):
        return None
    return str(here) if (here / "core.py").is_file() else None


def hello_payload(
    instance_uuid: str,
    fusion_build: str,
    tools: list[str],
    dev: bool,
    api_defs: str | None = None,
) -> bytes:
    return json.dumps(
        {
            "protocol": {
                "major": constants.PROTOCOL_MAJOR,
                "minor": constants.PROTOCOL_MINOR,
            },
            "addin_version": constants.ADDIN_VERSION,
            "fusion_build": fusion_build,
            "python": platform.python_version(),
            "instance_uuid": instance_uuid,
            "capabilities": sorted(tools),
            "dev": dev,
            "api_defs": api_defs,
            # Which add-in answered: doctor confirms an install only from the
            # folder setup installed it to.
            "addin_path": str(Path(__file__).resolve().parents[1]),
        }
    ).encode("utf-8")


def start() -> bool:
    """Start the host once. Returns whether it is running."""
    global _running
    if _running is not None:
        return True
    log = upstream.futil()
    tm = upstream.task_manager()
    tm.CUSTOM_EVENT_ID = constants.CUSTOM_EVENT_ID
    if not tm.TaskManager.start():
        log.log("Toolpath CAM Kit: the main-thread dispatcher did not start")
        return False
    record: Path | None = None
    serving: tuple[object, object] | None = None
    try:
        server = upstream.server()
        server.INSTRUCTIONS = constants.INSTRUCTIONS
        dev = registration.dev_enabled()
        items = registration.build_items(dev=dev)
        instance = str(uuid.uuid4())
        token = secrets.token_urlsafe(32)
        build = adsk.core.Application.get().version
        hello = hello_payload(
            instance, build, [i.name for i in items], dev, api_defs_dir()
        )
        upstream_handler = server.MCPHandler
        server.MCPHandler = auth.authenticated_handler(
            upstream_handler, token, lambda: hello
        )
        try:
            result = server.start_server(
                constants.HOST, 0, items=items, resources=None, job_store=NullJobStore()
            )
        finally:
            server.MCPHandler = upstream_handler
        if result.get("status") != server.START_OK:
            tm.TaskManager.stop()
            raise RuntimeError(f"Toolpath CAM Kit: server did not start: {result}")
        serving = (result["http_server"], result["thread"])
        mcp = result["mcp"]
        name = constants.SERVER_NAME
        setattr(mcp, "name", name)  # noqa: B010 - upstream object, untyped
        info = getattr(mcp, "server_info", None)
        if isinstance(info, dict):
            info.update(name=name, version=constants.ADDIN_VERSION)
        http_server = result["http_server"]
        port = int(getattr(http_server, "server_address")[1])  # noqa: B009
        record = discovery.write_record(
            discovery.runtime_dir(),
            instance,
            {
                "instance_uuid": instance,
                "pid": os.getpid(),
                "port": port,
                "token": token,
                "protocol": {
                    "major": constants.PROTOCOL_MAJOR,
                    "minor": constants.PROTOCOL_MINOR,
                },
                "addin_version": constants.ADDIN_VERSION,
                "fusion_build": build,
                "started_at": datetime.datetime.now(datetime.UTC).isoformat(),
            },
        )
        _running = _Running(http_server, result["thread"], record)
        log.log(
            f"Toolpath CAM Kit: serving {len(items)} tools on {constants.HOST}:{port}"
        )
        return True
    except Exception:
        # Clean up, then let the entry point record the traceback.
        log.handle_error("Toolpath CAM Kit start")
        discovery.remove_record(record)
        if serving is not None:
            # Nothing would stop a listener left here: stop() sees no _running.
            upstream.server().stop_server(*serving)
        tm.TaskManager.stop()
        raise


def stop() -> None:
    """Remove the discovery record, stop the server and the dispatcher."""
    global _running
    running, _running = _running, None
    if running is None:
        return
    try:
        discovery.remove_record(running.record)
    finally:
        upstream.server().stop_server(running.http_server, running.thread)
        upstream.task_manager().TaskManager.stop()
