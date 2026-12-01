"""Decode the recorded read-back of the fixture plate's native drill operation.

Recorded live on Fusion 2706.1.17 (macOS, public channel) with
``kit_operation_read`` right after the kit created the setup and the drill
operation, before generation. Units, as Fusion stores them: lengths cm
(``value_mm`` is converted by the host), feeds mm/min, spindle rpm, and the
setup WCS matrix in world mm.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from camkit.fusion import OperationList
from camkit.geometry import Vec3

FIXTURE = (
    Path(__file__).resolve().parent.parent
    / "fixtures"
    / "plate"
    / "drill_operation_readback.json"
)
DRILL_GUID = "112b2bd8-b91c-5e06-ad8c-77af020ab65a"


def test_drill_readback_decodes_tool_faces_parameters_and_setup() -> None:
    ops = OperationList.decode(json.loads(FIXTURE.read_text()))
    assert len(ops) == 1 and not ops.missing
    op = next(iter(ops))
    assert op.strategy == "drill"
    assert op.tool is not None and op.tool.guid == DRILL_GUID
    assert op.tool.diameter_mm == pytest.approx(6.0)
    assert op.preset_name == "Aluminum"
    # Faces come back on the design path ("" = root body), not CAM's wrapper path.
    assert {f.occurrence_path for f in op.selected_faces} == {""}
    assert sorted(f.face_index or -1 for f in op.selected_faces) == [13, 14]
    assert op.selected_other_count == 0

    p = op.parameters
    assert p["cycleType"].value == "drilling"
    assert p["topHeight_mode"].value == "from hole top"
    assert p["bottomHeight_mode"].value == "from hole bottom"
    assert p["drillTipThroughBottom"].value is True
    assert p["breakThroughDepth"].value_mm == pytest.approx(1.0)  # stored 0.1 cm
    assert p["tool_spindleSpeed"].value == pytest.approx(4042.54)  # rpm
    assert p["tool_feedPlunge"].value == pytest.approx(335.757)  # mm/min, not cm
    assert p["holeMode"].value == "selection-faces"

    setup = op.setup
    assert setup is not None
    assert setup.wcs.origin.distance_to(Vec3(0, 0, 2)) < 1e-6
    assert setup.wcs.z_axis == Vec3(0, 0, 1) and setup.wcs.x_axis == Vec3(1, 0, 0)
    assert setup.stock_lower is not None and setup.stock_upper is not None
    assert setup.stock_lower.distance_to(Vec3(-25, -20, -10)) < 1e-6
    assert setup.stock_upper.distance_to(Vec3(25, 20, 2)) < 1e-6
    assert setup.expressions["job_stockMode"] == "'fixedbox'"
    assert setup.expressions["wcs_origin_boxPoint"] == "'top center'"
    assert op.attributes["workspace_id"] == "m1-live-slice"


POCKET_FIXTURE = FIXTURE.with_name("pocket_operation_readback.json")
POCKET_ALL_FIXTURE = FIXTURE.with_name("pocket_operation_all_parameters.json")
END_MILL_GUID = "9a6853dc-022b-59c7-a831-9606b303068e"


def test_pocket_readback_decodes_floor_tool_parameters_and_generated_state() -> None:
    """The live rough offset pocket (``pocket2d``) on the plate's pocket floor.

    Recorded on Fusion 2706.1.17 after ``kit_operation_create`` (end mill entry
    4, identity verified), ``kit_select_faces(parameter="pockets")`` on floor
    face 10, preset "Aluminum", explicit parameters through
    ``cam_edit_operation``, ``kit_mark_owned`` and ``cam_generate``. Lengths
    are stored in cm (``value_mm`` converted by the host); ``value_type`` 3 is
    a linear velocity in mm/min and 4 a rotational velocity in rpm.
    """
    ops = OperationList.decode(json.loads(POCKET_FIXTURE.read_text()))
    op = next(iter(ops))
    assert op.strategy == "pocket2d"
    assert op.tool is not None and op.tool.guid == END_MILL_GUID
    assert op.tool.type == "flat end mill"
    assert op.tool.diameter_mm == pytest.approx(6.0)
    assert op.preset_name == "Aluminum"
    # The pocket selection reads back its input floor face on the design path.
    assert [(f.occurrence_path, f.face_index) for f in op.selected_faces] == [("", 10)]
    assert op.selected_other_count == 0

    p = op.parameters
    # Engine action fields.
    assert p["tool_spindleSpeed"].value == pytest.approx(7500.0)  # rpm
    assert p["tool_feedCutting"].value == pytest.approx(675.0)  # mm/min
    assert p["maximumStepdown"].value_mm == pytest.approx(1.5)  # stored 0.15 cm
    assert p["maximumStepover"].value_mm == pytest.approx(2.4)
    assert p["doMultipleDepths"].value is True
    # Shop depth policy: from the stock top down to the selected floor.
    assert p["topHeight_mode"].value == "from stock top"
    assert p["bottomHeight_mode"].value == "from contour"
    assert p["bottomHeight_offset"].value_mm == pytest.approx(0.0)
    # Rough-pass allowances (wall, floor) and exemplar process settings.
    assert p["useStockToLeave"].value is True
    assert p["stockToLeave"].value_mm == pytest.approx(0.3)
    assert p["verticalStockToLeave"].value_mm == pytest.approx(0.1)
    assert p["doFinishingPasses"].value is False
    assert p["compensation"].value == "left"
    assert p["rampType"].value == "helix"
    # Preset-derived feeds stay expressions of the cutting feed.
    assert p["tool_feedPlunge"].value == pytest.approx(675.0 / 3)
    assert p["pockets"].value is None and p["pockets"].expression == "true"

    # Generated: a current, valid, nonempty path.
    assert op.state["operation_state"] == 0
    assert op.state["has_toolpath"] is True and op.state["is_toolpath_valid"] is True
    time_s = op.state["machining_time"]
    assert isinstance(time_s, float) and time_s > 0
    assert op.attributes["logical_id"] == "m3/plate/pocket/rough"
    assert op.setup is not None and op.setup.setup_id == op.setup_id


def test_all_parameters_readback_covers_every_native_parameter() -> None:
    """``kit_operation_read(all_parameters=True)`` of the same operation: the
    full parameter set an exemplar profile captures (443 on 2706.1.17)."""
    op = next(iter(OperationList.decode(json.loads(POCKET_ALL_FIXTURE.read_text()))))
    assert len(op.parameters) == 443
    assert not any(r.missing for r in op.parameters.values())
    # Selections decode with no plain value; scalars keep expression and value.
    for name in ("pockets", "stockContours", "topHeight_ref", "view_orientation_axisZ"):
        assert op.parameters[name].value is None, name
    assert op.parameters["tolerance"].value_mm == pytest.approx(0.1)
    assert op.parameters["rampType"].expression == "'helix'"


ADAPTIVE_FIXTURE = FIXTURE.with_name("adaptive_operation_readback.json")


def test_adaptive_readback_carries_the_plan_action_on_the_pocket_floor() -> None:
    """The real plan's pocket roughing as native adaptive clearing.

    Recorded live on Fusion 2706.1.17 (2026-11-30) after the kit applied plan
    71dc3d2f action 0da4ed2a (``AdaptiveRough``, end mill entry 4) on
    "CAM Kit acceptance plate A" through preview, apply and
    ``generate_and_verify``: the ``adaptive2d`` profile. Engine stepover is the
    optimal load and its stepdown the maximum stepdown; allowances are shop
    policy. Lengths are stored in cm (``value_mm`` from the host).
    """
    op = next(iter(OperationList.decode(json.loads(ADAPTIVE_FIXTURE.read_text()))))
    assert op.strategy == "adaptive2d"
    assert op.tool is not None and op.tool.guid == END_MILL_GUID
    assert op.tool.type == "flat end mill"
    assert [(f.occurrence_path, f.face_index) for f in op.selected_faces] == [("", 10)]
    assert op.selected_other_count == 0

    p = op.parameters
    assert p["tool_spindleSpeed"].value == pytest.approx(15000.0)  # rpm
    assert p["tool_feedCutting"].value == pytest.approx(3630.0436710117124)
    assert p["optimalLoad"].value_mm == pytest.approx(1.6227287765499898)
    assert p["doMultipleDepths"].value is True
    assert p["maximumStepdown"].value_mm == pytest.approx(4.0)
    assert p["topHeight_mode"].value == "from stock top"
    assert p["bottomHeight_mode"].value == "from contour"
    assert p["useStockToLeave"].value is True
    assert p["stockToLeave"].value_mm == pytest.approx(0.17)
    assert p["verticalStockToLeave"].value_mm == pytest.approx(0.1)
    assert p["tool_feedPlunge"].value == pytest.approx(3630.0436710117124 / 3)
    assert p["pockets"].value is None and p["pockets"].expression == "true"

    assert op.state["operation_state"] == 0
    assert op.state["has_toolpath"] is True and op.state["is_toolpath_valid"] is True
    time_s = op.state["machining_time"]
    assert isinstance(time_s, float) and time_s > 0
    assert op.attributes["logical_id"].endswith(
        "/setup/0/0da4ed2a-1a52-4fd7-ac76-959deeb4d4be"
    )


PLACED_FIXTURE = FIXTURE.with_name("placed_drill_readback.json")


def test_placed_drill_readback_has_the_rotated_wcs_model_and_stock() -> None:
    """The drill on the placed plate (rotated 90 deg about X, moved (40,15,30)).

    ``kit_setup_create`` set the WCS from the part's top frame mapped through
    the placement: Z along world -Y (part +Z), X along world +X, origin at the
    stock top centre. Fusion's ``axesZX`` orientation took both axes from faces
    of the target body; the read-back also names the setup's model body.
    """
    op = next(iter(OperationList.decode(json.loads(PLACED_FIXTURE.read_text()))))
    setup = op.setup
    assert setup is not None
    assert setup.wcs.origin.distance_to(Vec3(40, 13, 30)) < 1e-6
    assert setup.wcs_z_axis.angle_deg_to(Vec3(0, -1, 0)) < 1e-6
    assert setup.wcs_x_axis.angle_deg_to(Vec3(1, 0, 0)) < 1e-6
    assert setup.stock_lower is not None and setup.stock_upper is not None
    assert setup.stock_lower.distance_to(Vec3(15, 13, 10)) < 1e-6
    assert setup.stock_upper.distance_to(Vec3(65, 25, 50)) < 1e-6
    assert setup.stock_wcs_lower == Vec3(-25, -20, -12.000000000000002)
    assert setup.expressions["wcs_orientation_mode"] == "'axesZX'"
    assert [(m.occurrence_path, m.body_name) for m in setup.models] == [
        ("Fixture plate:1", "Body1")
    ]
    assert {(f.occurrence_path, f.face_index) for f in op.selected_faces} == {
        ("Fixture plate:1", 13),
        ("Fixture plate:1", 14),
    }
    assert op.state["has_toolpath"] is True and op.state["is_toolpath_valid"] is True
    time_s = op.state["machining_time"]
    assert isinstance(time_s, float) and time_s > 0
