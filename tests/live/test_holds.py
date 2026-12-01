"""3+2 holds and continued stock in Fusion (vibe-kit's ``fusion_tests/test_holds.py``,
on the kit's add-in). A held member's operation goes into the hold's setup with
a tool orientation of its own WCS; without a hold it is a setup of its own."""

from __future__ import annotations

from dataclasses import replace

import pytest

from camkit._json import JSONValue
from camkit.cam_export.translate.operations import OperationSpec, PointSelection
from camkit.errors import FusionError

from .conftest import SIDE, SIDE_HOLE, TOP, Plate

VIEW = ("overrideToolView", "view_orientation_mode", "view_origin_mode")


def _side_drill(plate: Plate) -> OperationSpec:
    """Plate A's blind drill, moved to the side hole and its heights to the side
    frame: from 1 mm off the end face, 8 mm in."""
    blind, _ = plate.spec("7 Finish")
    heights = {
        "topHeight_offset": "0.000000 mm",
        "bottomHeight_offset": "-8.000000 mm",
        "feedHeight_offset": "1.000000 mm",
        "retractHeight_offset": "5.000000 mm",
        "clearanceHeight_offset": "10.000000 mm",
    }
    writes = tuple(
        replace(w, value=heights[w.name]) if w.name in heights else w
        for w in blind.writes
    )
    return replace(
        blind,
        name="side drill",
        writes=writes,
        selection=PointSelection("holePoints", (SIDE_HOLE,)),
    )


def _view(plate: Plate, operation_id: int) -> dict[str, JSONValue]:
    """The view parameters' values (a drill's ``overrideToolView`` is an
    expression on its drilling reference)."""
    row = plate.operation(operation_id, *VIEW)
    return {k: row.parameters[k].value for k in VIEW}


def _setup_count(plate: Plate) -> object:
    return plate.read("result = cam.setups.count")


def test_a_held_member_is_drilled_in_the_holds_setup_in_its_own_orientation(
    plate: Plate,
) -> None:
    face, face_tool = plate.spec("1 FacingRough")
    side = replace(_side_drill(plate), tool_orientation=SIDE)
    drill = plate.tool("Fixture drill 4mm")
    held = plate.prepare("Live +Z 3+2", TOP, (face, side))
    top_op = plate.execute(held.setup_id, face, face_tool)
    side_op = plate.execute(held.setup_id, side, drill)
    assert top_op.ok and side_op.ok, (top_op, side_op)
    assert top_op.operation is not None and side_op.operation is not None
    assert _setup_count(plate) == 1
    top_view = _view(plate, int(top_op.operation.operation_id))
    assert top_view["overrideToolView"] is False, top_view
    view = _view(plate, int(side_op.operation.operation_id))
    assert view == {
        "overrideToolView": True,
        "view_orientation_mode": "axesZX",
        "view_origin_mode": "point",
    }, view


def test_without_a_hold_the_side_is_a_setup_of_its_own_continuing_the_stock(
    plate: Plate,
) -> None:
    face, face_tool = plate.spec("1 FacingRough")
    top = plate.prepare("Live +Z", TOP, (face,))
    assert plate.execute(top.setup_id, face, face_tool).ok
    side = plate.prepare(
        "Live +X", SIDE, stock_mode="continue", previous_setup_id=top.setup_id
    )
    drill = plate.execute(
        side.setup_id, _side_drill(plate), plate.tool("Fixture drill 4mm")
    )
    assert drill.ok and drill.operation is not None, drill
    assert _setup_count(plate) == 2
    view = _view(plate, int(drill.operation.operation_id))
    assert view["overrideToolView"] is False, view
    expressions = plate.setup(side.setup_id).expressions
    assert expressions.get("job_stockMode") == "'previoussetup'", expressions
    assert expressions.get("job_continueMachining") in ("true", "1"), expressions
    wcs = plate.setup(side.setup_id)
    assert wcs.wcs_z_axis.x > 0.999999 and abs(wcs.wcs_origin.x - 24.0) < 1e-6


def test_a_setup_that_is_not_last_cannot_be_continued(plate: Plate) -> None:
    first = plate.prepare("Live first", TOP)
    plate.prepare(
        "Live second", TOP, stock_mode="continue", previous_setup_id=first.setup_id
    )
    with pytest.raises(FusionError) as refused:
        plate.prepare(
            "Live third", SIDE, stock_mode="continue", previous_setup_id=first.setup_id
        )
    assert refused.value.code == "previous_setup_not_last"
    assert _setup_count(plate) == 2
