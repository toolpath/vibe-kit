"""Decode the recorded CAM tree listing and setup read of the saved fixture plate.

Recorded live on Fusion 2706.1.17 (macOS, public channel) with
``kit_operation_list`` and ``kit_setup_read`` on the saved "CAM Kit fixture
plate" v4: setup 2, drill 3 and pocket 4, all stamped by the kit. The
upstream ``active_document`` stamp is dropped and the session handle
redacted.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from camkit.fusion import CamTree, SetupRecord
from camkit.geometry import Vec3

PLATE = Path(__file__).resolve().parent.parent / "fixtures" / "plate"
DRILL_GUID = "112b2bd8-b91c-5e06-ad8c-77af020ab65a"
SETUP = "CAM Kit setup 0 (top)"


def test_listing_has_the_owned_setup_and_operations_by_id() -> None:
    tree = CamTree.decode_pages(
        [json.loads((PLATE / "operation_list.json").read_text())]
    )
    assert [(n.kind, n.operation_id) for n in tree] == [
        ("setup", 2),
        ("operation", 3),
        ("operation", 4),
    ]
    drill, pocket = tree.operations(2)
    assert drill.path == f"{SETUP} / CAM Kit drill 4c6ac08d"
    assert (drill.setup_id, drill.setup_name) == (2, SETUP)
    assert drill.strategy == "drill" and pocket.strategy == "pocket2d"
    assert drill.tool is not None and drill.tool.guid == DRILL_GUID
    assert (drill.tool.number, pocket.tool and pocket.tool.number) == (2, 5)
    assert drill.tool.diameter_mm == pytest.approx(6.0)
    # Every node is kit-owned; none is a reconciliation candidate.
    assert all(n.marked for n in tree) and tree.unmarked() == ()
    assert tree[2].attributes["logical_id"].endswith("/setup/0")
    assert pocket.attributes["logical_id"] == "m3/plate/pocket/rough"
    for op in (drill, pocket):
        assert op.state["is_toolpath_valid"] is True and not op.is_suppressed
    assert tree[2].state == {"is_active": True, "is_suppressed": False}


def test_setup_read_has_world_wcs_stock_models_and_no_machine() -> None:
    setup = SetupRecord.decode(json.loads((PLATE / "setup_read.json").read_text()), "s")
    assert (setup.setup_id, setup.name) == (2, SETUP)
    # The shop frame: origin (0, 0, 2), +X, +Z (world mm).
    assert setup.wcs.origin.distance_to(Vec3(0, 0, 2)) < 1e-9
    assert setup.wcs_x_axis == Vec3(1, 0, 0) and setup.wcs_z_axis == Vec3(0, 0, 1)
    assert setup.stock_mode == "fixedbox"
    assert setup.stock_lower is not None and setup.stock_upper is not None
    assert setup.stock_lower.distance_to(Vec3(-25, -20, -10)) < 1e-9
    assert setup.stock_upper.distance_to(Vec3(25, 20, 2)) < 1e-9
    assert setup.stock_wcs_lower is not None and setup.stock_wcs_upper is not None
    assert setup.stock_wcs_lower.distance_to(Vec3(-25, -20, -12)) < 1e-9
    assert setup.stock_wcs_upper.distance_to(Vec3(25, 20, 0)) < 1e-9
    assert [(m.occurrence_path, m.body_name) for m in setup.models] == [("", "Body1")]
    assert setup.models[0].body_revision.startswith("d8ea030d")
    # cam_get_status reports this setup as blocked_by no_machine_selected.
    assert (setup.has_machine, setup.machine) == (False, None)
    assert setup.operation_ids == (3, 4) and setup.is_active is True
    assert setup.attributes is not None
    assert setup.attributes["workspace_id"] == "m1-live-slice"
