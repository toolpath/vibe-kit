"""The kit_list host handlers (CAM tree listing, setup read) against the mocked
``adsk`` and fake upstream modules of ``test_kit_apply_host``."""

from __future__ import annotations

import importlib
from collections.abc import Callable
from types import ModuleType, SimpleNamespace
from typing import cast

from test_kit_apply_host import (
    FTool,
    Host,
    _payload,
    _refusal,
    _setup_args,
    _with_setup,
    add_operation,
    host,
)

__all__ = ["host"]  # the fixture, re-used

GROUP = "toolpath.camkit"


def _kit_list(h: Host) -> ModuleType:
    package = h.apply.__name__.rpartition(".")[0]
    return importlib.import_module(f"{package}.kit_list")


def _document(h: Host) -> tuple[int, int, int]:
    """A setup with a drill and a pocket; the drill carries kit attributes."""
    setup_id = _with_setup(h)
    add_operation(h, setup_id, "drill", "D")
    add_operation(h, setup_id, "pocket2d", "P")
    drill, pocket = h.world.cam.operations
    drill.attributes.add(GROUP, "workspace_id", "ws-1")
    drill.attributes.add(GROUP, "mutation_id", "m-1")
    drill.attributes.add("other.group", "x", "y")
    pocket.isSuppressed = True
    return setup_id, drill.operationId, pocket.operationId


def test_listing_has_every_setup_and_operation_with_ids(
    host: Callable[..., Host],
) -> None:
    h = host()
    setup_id, drill, pocket = _document(h)
    out = _kit_list(h).kit_operation_list()
    assert out["isError"] is False, out
    page = _payload(out)
    assert (page["total"], page["offset"], page["next_offset"]) == (3, 0, None)
    assert page["session_handle"] == "session:test"
    rows = cast(list[dict[str, object]], page["nodes"])
    assert [(r["kind"], r["operation_id"], r["order"]) for r in rows] == [
        ("setup", setup_id, 0),
        ("operation", drill, 1),
        ("operation", pocket, 2),
    ]
    setup_row, drill_row, pocket_row = rows
    assert setup_row["setup_id"] is None and setup_row["tool"] is None
    assert drill_row["path"] == "S / D" and drill_row["setup_id"] == setup_id
    assert drill_row["setup_name"] == "S" and drill_row["strategy"] == "drill"
    assert drill_row["attributes"] == {"workspace_id": "ws-1", "mutation_id": "m-1"}
    assert pocket_row["attributes"] == {}
    tool = cast(dict[str, object], drill_row["tool"])
    assert tool["guid"] == "g1" and tool["description"] == "tool"
    assert set(cast(dict[str, object], pocket_row["state"])) >= {
        "operation_state",
        "is_suppressed",
        "has_toolpath",
    }


def test_listing_pages_and_bounds(host: Callable[..., Host]) -> None:
    h = host()
    _document(h)
    kit_list = _kit_list(h)
    first = _payload(kit_list.kit_operation_list(0, 2))
    second = _payload(kit_list.kit_operation_list(2, 2))
    assert first["next_offset"] == 2 and second["next_offset"] is None
    rows = cast(list[dict[str, object]], second["nodes"])
    assert [r["order"] for r in rows] == [2]
    past = _payload(kit_list.kit_operation_list(9, 2))
    assert past["nodes"] == [] and past["next_offset"] is None
    for offset, limit in ((-1, 10), (0, 0), (0, 201)):
        assert _refusal(kit_list.kit_operation_list(offset, limit)) == "invalid_input"


def test_an_operation_whose_tool_cannot_be_read_is_still_listed(
    host: Callable[..., Host],
) -> None:
    h = host()
    _document(h)

    def boom() -> str:
        raise RuntimeError("tool read failed")

    h.world.cam.operations[0].tool = None
    h.world.cam.operations[1].tool = cast(FTool, SimpleNamespace(toJson=boom))
    rows = cast(
        list[dict[str, object]],
        _payload(_kit_list(h).kit_operation_list())["nodes"],
    )
    assert rows[1]["tool"] is None and "tool_unreadable" not in rows[1]
    assert rows[2]["tool"] is None and rows[2]["tool_unreadable"] is True


def test_setup_read_by_id_and_name(host: Callable[..., Host]) -> None:
    h = host()
    setup_id, drill, pocket = _document(h)
    setup = h.world.cam.setups_list[0]
    setup.attributes.add(GROUP, "workspace_id", "ws-1")
    kit_list = _kit_list(h)
    for out in (kit_list.kit_setup_read(setup_id), kit_list.kit_setup_read(name="S")):
        assert out["isError"] is False, out
        back = _payload(out)
        assert back["setup_id"] == setup_id and back["name"] == "S"
        assert back["operation_ids"] == [drill, pocket]
        assert back["stock_mode"] == "fixedbox"
        assert (back["has_machine"], back["machine"]) == (False, None)
        assert back["attributes"] == {"workspace_id": "ws-1"}
        wcs = cast(dict[str, list[float]], back["wcs"])
        assert wcs["origin_mm"] == [0.0, 0.0, 2.0]
        stock = cast(dict[str, list[float]], back["stock"])
        assert stock["world_upper_mm"] == [25.0, 20.0, 2.0]
        assert stock["wcs_lower_mm"] == [-25.0, -20.0, -12.0]
        assert cast(list[dict[str, str]], back["models"])[0]["body_name"] == "Body1"


def test_setup_read_reports_the_machine(host: Callable[..., Host]) -> None:
    h = host()
    setup_id, _, _ = _document(h)
    h.world.cam.setups_list[0].machine = SimpleNamespace(
        description="  ", vendor="Haas", model="VF-2"
    )
    back = _payload(_kit_list(h).kit_setup_read(setup_id))
    assert back["has_machine"] is True
    assert back["machine"] == {"description": None, "vendor": "Haas", "model": "VF-2"}


def test_setup_read_refusals(host: Callable[..., Host]) -> None:
    h = host()
    setup_id, _, _ = _document(h)
    kit_list = _kit_list(h)
    assert _refusal(kit_list.kit_setup_read()) == "invalid_input"
    assert _refusal(kit_list.kit_setup_read(setup_id, "S")) == "invalid_input"
    assert _refusal(kit_list.kit_setup_read(999)) == "not_found"
    assert _refusal(kit_list.kit_setup_read(name="Nope")) == "not_found"
    # A second setup with the same name: the name no longer identifies one.
    h.world.cam.setups_list[0].name = "T"
    h.apply.kit_setup_create(**_setup_args(name="T2"))
    h.world.cam.setups_list[1].name = "T"
    out = kit_list.kit_setup_read(name="T")
    assert _refusal(out) == "ambiguous_name"
    ids = [str(s.operationId) for s in h.world.cam.setups_list]
    assert _payload(out)["setup_ids"] == ", ".join(ids)
