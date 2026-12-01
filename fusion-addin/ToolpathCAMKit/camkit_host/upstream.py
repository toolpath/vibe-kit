"""Typed access to the pinned upstream Fusion-Essentials modules.

The upstream files sit beside this package in the assembled add-in
(``<root>/commands/mcpServer/...``, ``<root>/lib/fusion360utils``) and are never
type-checked. They are imported relative to the add-in root package, exactly as
``from ..commands.mcpServer import ...`` would, and exposed through the narrow
protocols below. Only the members the kit uses are described.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Sequence
from http.server import BaseHTTPRequestHandler
from types import ModuleType
from typing import Protocol, cast

import adsk.cam
import adsk.core
import adsk.fusion

type ToolResult = dict[str, object]
type Handler = Callable[..., ToolResult]


class ToolSchema(Protocol):
    name: str

    def add_input_property(
        self, name: str, schema: dict[str, object]
    ) -> ToolSchema: ...
    def add_required_input(self, name: str) -> ToolSchema: ...
    def strict_schema(self) -> ToolSchema: ...


class ToolClass(Protocol):
    def create_simple(self, name: str, description: str) -> ToolSchema: ...


class RegisteredItem(Protocol):
    name: str
    handler: Handler


class ItemClass(Protocol):
    def create_tool_item(
        self,
        tool: ToolSchema,
        handler: Handler,
        run_on_main_thread: bool = ...,
        enforce_timeout: bool = ...,
        write: str | None = ...,
    ) -> RegisteredItem: ...


class PrimitivesApi(Protocol):
    Tool: ToolClass
    Item: ItemClass

    def reset_registry(self) -> None: ...
    def register(self, item: RegisteredItem) -> None: ...
    def get_tools(self) -> list[RegisteredItem]: ...


class ToolModule(Protocol):
    def register_tool(self) -> None: ...


class ServerInstance(Protocol):
    name: str
    server_info: dict[str, object]


class ServerApi(Protocol):
    MCPHandler: type[BaseHTTPRequestHandler]
    INSTRUCTIONS: str
    START_OK: str

    def start_server(
        self,
        host: str,
        port: int,
        items: Sequence[RegisteredItem] | None = ...,
        resources: object = ...,
        job_store: object = ...,
        attestation: object = ...,
    ) -> dict[str, object]: ...
    def stop_server(
        self, http_server: object, thread: object, timeout: float = ...
    ) -> bool: ...


class TaskManagerClass(Protocol):
    def start(self) -> bool: ...
    def stop(self) -> bool: ...


class TaskManagerApi(Protocol):
    CUSTOM_EVENT_ID: str
    TaskManager: TaskManagerClass


class OccurrenceWalk(Protocol):
    occurrences: list[adsk.fusion.Occurrence]
    complete: bool


class CommonApi(Protocol):
    def ok(self, payload: object = ...) -> ToolResult: ...
    def error(
        self, text: str, payload: object = ..., *, message: str | None = ...
    ) -> ToolResult: ...
    def design(self) -> adsk.fusion.Design | None: ...
    def occurrence_walk(self, d: adsk.fusion.Design) -> OccurrenceWalk: ...


class WriteGuardApi(Protocol):
    def document_handle(self, doc: adsk.core.Document | None = ...) -> str | None: ...


class CamCommonApi(Protocol):
    def get_cam(self, sync: bool = ...) -> tuple[adsk.cam.CAM | None, str | None]: ...
    def walk_operations(self, cam: adsk.cam.CAM) -> list[adsk.cam.Operation]: ...
    def setups(self, cam: adsk.cam.CAM) -> list[adsk.cam.Setup]: ...
    def op_state_facts(
        self, op: adsk.cam.Operation, cam: adsk.cam.CAM | None = ...
    ) -> dict[str, object]: ...
    def library_assets(
        self,
        lib: adsk.cam.ToolLibraries,
        root: adsk.core.URL | None,
        max_assets: int | None = ...,
    ) -> tuple[list[adsk.core.URL], bool]: ...


class ToolsApi(Protocol):
    def _read_tool_number(self, tool: adsk.cam.Tool) -> int | None: ...


class LoggingApi(Protocol):
    def log(self, message: str) -> None: ...
    def handle_error(self, name: str, show_message_box: bool = ...) -> None: ...


def addin_root_package() -> str:
    """The add-in's root package name (the parent of ``camkit_host``)."""
    root = (__package__ or "").rpartition(".")[0]
    if not root:
        raise ImportError("camkit_host must be imported as a subpackage of the add-in")
    return root


def module(relative: str) -> ModuleType:
    """Import ``<add-in root>.<relative>``."""
    return importlib.import_module(f"{addin_root_package()}.{relative}")


_MCP = "commands.mcpServer"


def primitives() -> PrimitivesApi:
    return cast(PrimitivesApi, module(f"{_MCP}.mcp_primitives"))


def tool_module(name: str) -> ToolModule:
    return cast(ToolModule, module(f"{_MCP}.tools.{name}"))


def server() -> ServerApi:
    return cast(ServerApi, module(f"{_MCP}.server.mcp_server"))


def task_manager() -> TaskManagerApi:
    return cast(TaskManagerApi, module(f"{_MCP}.server.task_manager"))


def common() -> CommonApi:
    return cast(CommonApi, module(f"{_MCP}.tools._common"))


def write_guard() -> WriteGuardApi:
    return cast(WriteGuardApi, module(f"{_MCP}.tools._write_guard"))


def cam_common() -> CamCommonApi:
    return cast(CamCommonApi, module(f"{_MCP}.tools._cam_common"))


def cam_tools() -> ToolsApi:
    return cast(ToolsApi, module(f"{_MCP}.tools.cam_edit_tools"))


def futil() -> LoggingApi:
    return cast(LoggingApi, module("lib.fusion360utils"))
