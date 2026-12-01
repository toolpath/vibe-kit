"""The explicit tool list: the upstream tools the kit needs plus the kit_* handlers.

No package sweep. Each upstream module registers itself through its own
``register_tool()``; kit handlers are wrapped with upstream ``Item.create_tool_item``
so writes get the ``expect_document`` guard and reads the document stamp.
"""

from __future__ import annotations

from pathlib import Path

from . import (
    kit_apply,
    kit_cam,
    kit_document,
    kit_exec,
    kit_list,
    kit_post,
    kit_probe,
    kit_python,
    upstream,
)
from .constants import DEV_MARKER
from .results import ToolResult, refuse
from .upstream import Handler, RegisteredItem

# Release: the upstream tools the kit and its agents use. No upstream tool that
# writes or reads arbitrary files (design_export, doc_insert_import are not
# packaged). kit_python can, as the user, so the session bearer token is the
# boundary.
UPSTREAM_TOOLS = (
    "doc_get",
    "doc_save",
    "view_switch_workspace",
    "sys_get_selection",
    "cam_get",
    "cam_edit_tools",
    "cam_create_setup",
    "cam_edit_setup",
    "cam_activate_setup",
    "cam_create_operation",
    "cam_select_geometry",
    "cam_edit_operation",
    "cam_generate",
    "cam_get_status",
    "cam_inspect_toolpaths",
)

# Development builds only (the .camkit-dev marker): the modelling and document
# tools examples/fixture/create_plate.py uses. Their modules are not in release
# builds.
DEV_UPSTREAM_TOOLS = (
    "doc_new",
    "doc_save_as",
    "sketch_create",
    "sketch_add_geometry",
    "model_extrude",
    "model_create_component",
    "assembly_move",
)

_STRING: dict[str, object] = {"type": "string"}
_INTEGER: dict[str, object] = {"type": "integer"}
_BOOLEAN: dict[str, object] = {"type": "boolean"}
_VEC3: dict[str, object] = {
    "type": "array",
    "items": {"type": "number"},
    "minItems": 3,
    "maxItems": 3,
}


def _strings(**extra: object) -> dict[str, object]:
    return {"type": "array", "items": {"type": "string", **extra}}


# name, write status, handler, main-thread timeout enforced, properties, required, description
KIT_TOOLS: tuple[
    tuple[str, str, Handler, bool, dict[str, dict[str, object]], tuple[str, ...], str], ...
] = (
    (
        "kit_context", "read", kit_document.kit_context, True,
        {"max_targets": _INTEGER}, (),
        "Active document identity, selection and eligible capture targets (mm).",
    ),
    (
        "kit_capture", "write", kit_document.kit_capture, False,
        {"target": _STRING, "file_path": _STRING, "require_saved": _BOOLEAN},
        ("file_path",),
        "Export one target component's STEP in its own coordinates; checks revision and placement.",
    ),
    (
        "kit_faces", "read", kit_document.kit_faces, True,
        {"target": _STRING, "revision": _STRING, "offset": _INTEGER, "limit": _INTEGER},
        ("revision",),
        "Faces, loops and edges of the target body in component space (mm), paged.",
    ),
    (
        "kit_probe", "read", kit_probe.kit_probe, True,
        {"target": _STRING, "revision": _STRING, "points": {"type": "array", "items": _VEC3, "maxItems": kit_probe.MAX_POINTS}, "reach_mm": {"type": "number"}},
        ("revision", "points"),
        "Nearest face (and runner-up) of the target body to each point, component space mm.",
    ),
    (
        "kit_tool_library", "read", kit_cam.kit_tool_library, True,
        {"source": {"type": "string", "enum": ["document", "url"]}, "url": _STRING}, (),
        "A tool library's Fusion JSON: the document library or a library URL.",
    ),
    (
        "kit_tool_libraries", "read", kit_cam.kit_tool_libraries, True,
        {"locations": _strings(enum=list(kit_cam.LOCATIONS)), "max_results": _INTEGER}, (),
        "Tool library URLs by location, bounded.",
    ),
    (
        "kit_operation_read", "read", kit_cam.kit_operation_read, True,
        {
            "operation_ids": {"type": "array", "items": _INTEGER},
            "parameter_names": _strings(),
            "all_parameters": _BOOLEAN,
        },
        ("operation_ids",),
        "Read back operations by operationId: tool, preset, parameters (or all), faces, state.",
    ),
    (
        "kit_find_owned", "read", kit_cam.kit_find_owned, True, {}, (),
        "Setups and operations carrying toolpath.camkit attributes.",
    ),
    (
        "kit_operation_list", "read", kit_list.kit_operation_list, True,
        {"offset": _INTEGER, "limit": _INTEGER}, (),
        "Every setup and operation with native ids, paths, strategy, tool, state "
        "and toolpath.camkit attributes, in tree order; at most 200 per page.",
    ),
    (
        "kit_setup_read", "read", kit_list.kit_setup_read, True,
        {"setup_id": _INTEGER, "name": _STRING}, (),
        "One setup by id or name: WCS (world mm), stock mode and box, models, "
        "machine presence and operation ids.",
    ),
    (
        "kit_mark_owned", "write", kit_cam.kit_mark_owned, True,
        {
            "operation_id": _INTEGER,
            "kind": {"type": "string", "enum": ["setup", "operation"]},
            "workspace_id": _STRING,
            "logical_id": _STRING,
            "mutation_id": _STRING,
        },
        ("operation_id", "workspace_id", "logical_id", "mutation_id"),
        "Stamp workspace ownership attributes on a setup or operation, with read-back.",
    ),
    (
        "kit_tool_library_import", "write", kit_apply.kit_tool_library_import, True,
        {"library_json": _STRING}, ("library_json",),
        "Add a Fusion tool-library JSON's tools to the document library (idempotent by guid).",
    ),
    (
        "kit_setup_create", "write", kit_apply.kit_setup_create, True,
        {
            "name": _STRING, "target": _STRING, "revision": _STRING,
            "origin_mm": _VEC3, "x_axis": _VEC3, "z_axis": _VEC3,
            "stock_lower_mm": _VEC3, "stock_upper_mm": _VEC3,
            "stock_wcs_lower_mm": _VEC3, "stock_wcs_upper_mm": _VEC3,
        },
        ("name", "revision", "origin_mm", "x_axis", "z_axis"),
        "Create a milling setup with an explicit right-handed WCS (world mm) and fixed box "
        "stock (world or WCS box), verified by read-back.",
    ),
)  # fmt: skip


def addin_folder() -> Path:
    return Path(__file__).resolve().parent.parent


def dev_enabled() -> bool:
    """A development build: the marker is present and so are the dev tools."""
    root = addin_folder()
    dev_tool = root / "commands" / "mcpServer" / "tools" / f"{DEV_UPSTREAM_TOOLS[0]}.py"
    return (root / DEV_MARKER).is_file() and dev_tool.is_file()


PYTHON_PROPERTIES: dict[str, dict[str, object]] = {
    "code": {"type": "string"},
    "mode": {"type": "string", "enum": ["read", "write"]},
    "timeout_s": {"type": "number"},
    "args": {"type": "object"},
}
PYTHON_DESCRIPTION = (
    "Run Python on Fusion's main thread with the full adsk API in a fresh "
    "namespace (adsk, app, ui, doc, design, cam, args, kit). Leave the answer in "
    "`result`. mode 'write' needs expect_document; 'read' reports any change as "
    "read_mode_violation. Returns result, stdout/stderr (64 KB each), a receipt "
    "(before/after snapshot and diff) and duration. timeout_s default 30, max "
    "300: the call blocks Fusion's UI while it runs."
)


def _python_item() -> RegisteredItem:
    """``kit_python`` behind the write guard, with ``expect_document`` required
    for ``mode='write'`` (checked before the guard consumes it)."""
    spec = (
        "kit_python",
        "write",
        kit_python.kit_python,
        False,  # the handler enforces timeout_s itself (up to 300 s)
        PYTHON_PROPERTIES,
        ("code",),
        PYTHON_DESCRIPTION,
    )
    item = _kit_item(spec)
    guarded = item.handler

    def checked(**kwargs: object) -> ToolResult:
        expect = kwargs.get("expect_document")
        if kwargs.get("mode") == "write" and not (
            isinstance(expect, str) and expect.strip()
        ):
            return refuse(
                "invalid_input",
                "mode='write' needs expect_document (the document handle the code "
                "writes to). Nothing ran.",
            )
        return guarded(**kwargs)

    item.handler = checked
    return item


def _kit_item(
    spec: tuple[
        str, str, Handler, bool, dict[str, dict[str, object]], tuple[str, ...], str
    ],
) -> RegisteredItem:
    name, write, handler, timed, props, required, description = spec
    prims = upstream.primitives()
    tool = prims.Tool.create_simple(name=name, description=description)
    for prop, schema in props.items():
        tool = tool.add_input_property(prop, dict(schema))
    for prop in required:
        tool = tool.add_required_input(prop)
    tool = tool.strict_schema()
    return prims.Item.create_tool_item(
        tool=tool,
        handler=handler,
        run_on_main_thread=True,
        enforce_timeout=timed,
        write=write,
    )


def build_items(*, dev: bool) -> list[RegisteredItem]:
    """Register the explicit tool list and return the items for the server."""
    prims = upstream.primitives()
    prims.reset_registry()
    for name in (*UPSTREAM_TOOLS, *(DEV_UPSTREAM_TOOLS if dev else ())):
        upstream.tool_module(name).register_tool()
    for spec in (*KIT_TOOLS, *kit_exec.TOOLS, *kit_post.TOOLS):
        prims.register(_kit_item(spec))
    prims.register(_python_item())
    return prims.get_tools()
