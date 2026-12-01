"""Kit CAM reads by native id: the whole CAM tree in pages, and one setup.

``kit_operation_list`` lists every setup and operation with its native
``operationId``, so an unmarked operation (a crash between creation and the
ownership stamp) is found by id, never only by a name two setups may share.
``kit_setup_read`` reads one setup by id or name without going through one of
its operations.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, cast

import adsk.cam

from . import kit_cam, upstream
from .results import Refused, ToolResult, ok, refuse

MAX_PAGE = 200
_KINDS = ("setup", "operation")
_STATE_KEYS = (
    "operation_state",
    "is_suppressed",
    "is_generating",
    "has_toolpath",
    "is_toolpath_valid",
    "has_error",
    "has_warning",
)
_UNREAD = "(name unread)"
_MAX_CHOICES = 50


class _CamNode(Protocol):
    """Upstream ``_cam_common.CamNode`` (a namedtuple)."""

    @property
    def obj(self) -> adsk.cam.OperationBase: ...
    @property
    def kind(self) -> str: ...
    @property
    def name(self) -> str | None: ...
    @property
    def path(self) -> str: ...


class _TreeApi(Protocol):
    def walk_cam_tree(self, cam: adsk.cam.CAM) -> list[_CamNode]: ...


def _tree() -> _TreeApi:
    return cast(_TreeApi, upstream.module("commands.mcpServer.tools._cam_common"))


def _session_handle() -> str | None:
    return upstream.write_guard().document_handle()


def _tool(op: adsk.cam.Operation) -> tuple[dict[str, object] | None, bool]:
    """The operation's tool row, and whether reading it failed."""
    try:
        tool = op.tool
        return (kit_cam.tool_row(tool) if tool is not None else None), False
    except Exception:
        return None, True


def _row(node: _CamNode, order: int, cam: adsk.cam.CAM) -> dict[str, object]:
    obj = node.obj
    row: dict[str, object] = {
        "kind": node.kind,
        "order": order,
        "operation_id": obj.operationId,
        "name": node.name if node.name is not None else _UNREAD,
        "path": node.path,
        "attributes": kit_cam.camkit_attributes(obj.attributes),
    }
    op = adsk.cam.Operation.cast(obj) if node.kind == "operation" else None
    if op is None:
        setup = adsk.cam.Setup.cast(obj)
        return {
            **row,
            "setup_id": None,
            "setup_name": None,
            "strategy": None,
            "tool": None,
            "state": {
                "is_suppressed": bool(obj.isSuppressed),
                "is_active": bool(setup.isActive) if setup is not None else None,
            },
        }
    parent = op.parentSetup
    facts = upstream.cam_common().op_state_facts(op)
    tool, unreadable = _tool(op)
    out = {
        **row,
        "setup_id": parent.operationId if parent is not None else None,
        "setup_name": parent.name if parent is not None else None,
        "strategy": op.strategy,
        "tool": tool,
        "state": {k: facts.get(k) for k in _STATE_KEYS},
    }
    if unreadable:
        out["tool_unreadable"] = True
    return out


def kit_operation_list(offset: int = 0, limit: int = MAX_PAGE) -> ToolResult:
    """Every setup and operation of the active document's CAM tree, in tree
    order, with native ids, ``Setup / ... / operation`` paths, strategy, tool,
    state flags and ``toolpath.camkit`` attributes; at most 200 per page.

    ``order`` is the node's index in the whole listing. Each page carries the
    active document's session handle and the total, so a client can tell a
    document switch or an edit between pages.
    """
    start, size = int(offset), int(limit)
    if start < 0 or not 1 <= size <= MAX_PAGE:
        return refuse(
            "invalid_input", f"Pass offset >= 0 and limit 1..{MAX_PAGE} (one page)."
        )
    cam = kit_cam.cam_or_refusal()
    if isinstance(cam, Refused):
        return cam.result
    nodes = [n for n in _tree().walk_cam_tree(cam) if n.kind in _KINDS]
    page = nodes[start : start + size]
    end = start + len(page)
    return ok(
        {
            "session_handle": _session_handle(),
            "total": len(nodes),
            "offset": start,
            "next_offset": end if end < len(nodes) else None,
            "nodes": [_row(n, start + i, cam) for i, n in enumerate(page)],
        }
    )


def _text(read: Callable[[], object]) -> str | None:
    try:
        value = read()
    except Exception:
        return None
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _machine(setup: adsk.cam.Setup) -> tuple[bool | None, dict[str, object] | None]:
    """Whether a machine is assigned (None when unreadable), and its labels."""
    try:
        machine = setup.machine
    except Exception:
        return None, None
    if not machine:
        return False, None
    return True, {
        "description": _text(lambda: machine.description),
        "vendor": _text(lambda: machine.vendor),
        "model": _text(lambda: machine.model),
    }


def _stock_mode(setup: adsk.cam.Setup) -> str | None:
    p = setup.parameters.itemByName("job_stockMode")
    choice = adsk.cam.ChoiceParameterValue.cast(p.value) if p is not None else None
    return choice.value if choice is not None else None


def kit_setup_read(setup_id: int = -1, name: str = "") -> ToolResult:
    """One setup by native ``operationId`` or exact name: WCS origin and axes
    (world mm), stock mode and box (WCS and world mm), model bodies, machine
    presence, the ids of the operations under it and its kit attributes.

    A name two setups share is refused as ``ambiguous_name`` with their ids.
    """
    by_id = int(setup_id) >= 0
    if by_id == bool(name):
        return refuse("invalid_input", "Pass exactly one of setup_id or name.")
    cam = kit_cam.cam_or_refusal()
    if isinstance(cam, Refused):
        return cam.result
    setups = upstream.cam_common().setups(cam)
    hits = [
        s
        for s in setups
        if (s.operationId == int(setup_id) if by_id else s.name == name)
    ]
    if not hits:
        asked = f"operationId {setup_id}" if by_id else f"name {name!r}"
        shown = ", ".join(f"{s.operationId} {s.name!r}" for s in setups[:_MAX_CHOICES])
        extra = len(setups) - _MAX_CHOICES
        more = f" and {extra} more" if extra > 0 else ""
        return refuse(
            "not_found",
            f"No setup has {asked}. Setups: {shown or '(none)'}{more}.",
            {"setup_count": len(setups)},
        )
    if len(hits) > 1:
        ids = ", ".join(str(s.operationId) for s in hits)
        return refuse(
            "ambiguous_name",
            f"{len(hits)} setups are named {name!r} (ids {ids}); read one by setup_id.",
            {"setup_ids": ids},
        )
    setup = hits[0]
    has_machine, machine = _machine(setup)
    sid = setup.operationId
    operation_ids = [
        op.operationId
        for op in upstream.cam_common().walk_operations(cam)
        if (parent := op.parentSetup) is not None and parent.operationId == sid
    ]
    return ok(
        {
            **kit_cam.setup_readback(setup),
            "session_handle": _session_handle(),
            "stock_mode": _stock_mode(setup),
            "has_machine": has_machine,
            "machine": machine,
            "is_active": bool(setup.isActive),
            "is_suppressed": bool(setup.isSuppressed),
            "operation_ids": operation_ids,
            "attributes": kit_cam.camkit_attributes(setup.attributes),
        }
    )
