"""Reading tool motion: a tiny export's toolpath columns with move kinds, and
posted G-code into part coordinates. Ported from toolpath/vibe-kit
(``tests/test_verify_motion.py``); move kinds are new."""

from __future__ import annotations

import math

import numpy as np
from cam_export.export_fakes import build, drill_pass, job

from camkit.geometry import Frame, Vec3
from camkit.verify import gcode
from camkit.verify.motion import FEED, LEAD, PLUNGE, RAPID, export_motions


def _columns(n: int) -> list[dict[str, object]]:
    return [
        {"name": "points", "type": "f64", "width": 3, "count": n},
        {"name": "feed_rate", "type": "f64", "width": 1, "count": n},
        {"name": "rapid", "type": "u32", "width": 1, "count": n},
    ]


def test_toolpath_columns_with_sections_and_kinds() -> None:
    s = math.sqrt(0.5)
    points = [[0, 0, 10], [0, 0, 1], [0, 0, 0], [5, 0, 0], [5, 0, 10]]
    rapid = [0, 1, 0, 0, 1]
    data = (
        np.asarray(points, "<f8").tobytes()
        + np.asarray([0, 500, 400, 800, 0], "<f8").tobytes()
        + np.asarray(rapid, "<u4").tobytes()
    )
    action = drill_pass({"kind": "Drill"})
    action["radial_stock_to_leave"], action["axial_stock_to_leave"] = 0.2, 0.1
    action["toolpath"] = {
        "file": "toolpaths/0.bin",
        "columns": _columns(len(points)),
        "sections": [
            {"kind": "Approach", "points": [0, 3]},
            {"kind": "Cutting", "points": [2, 4]},
            {"kind": "Retract", "points": [3, 5]},
        ],
    }
    empty = drill_pass({"kind": "Drill"})
    j = job([action, empty])
    wcs = {"origin": [0, 0, 0], "x_axis": [s, s, 0], "z_axis": [-s, s, 0]}
    j["setups"] = [{"process": "Milling", "direction": [-s, s, 0], "wcs": wcs}]
    export = build(j, {"toolpaths/0.bin": data})
    ops = export_motions(export)
    assert [op.name for op in ops] == ["0 Rough", "1 Rough"]
    op = ops[0]
    assert (op.action, op.setup, op.tool) == (0, 0, "t")
    assert (op.radial_stock, op.axial_stock, op.tolerance) == (0.2, 0.1, 0.01)
    np.testing.assert_allclose(op.paths[0].axis, [-s, s, 0])
    np.testing.assert_array_equal(op.paths[0].points, points[0:3])
    np.testing.assert_array_equal(op.paths[1].points, points[2:4])
    # The move into a point is rapid where its flag is; a fed move outside a
    # cutting section is a lead.
    assert op.paths[0].kinds.tolist() == [RAPID, LEAD]
    assert op.paths[1].kinds.tolist() == [FEED]
    assert op.paths[2].kinds.tolist() == [RAPID]
    assert op.has_cutting
    assert ops[1].paths == () and not ops[1].has_cutting
    assert "no toolpath" in ops[1].notes[0]


def test_a_cutting_move_down_the_axis_is_a_plunge() -> None:
    points = [[0, 0, 5], [0, 0, -3], [0, 0, 5]]
    data = (
        np.asarray(points, "<f8").tobytes()
        + np.zeros(3, "<f8").tobytes()
        + np.asarray([0, 0, 1], "<u4").tobytes()
    )
    action = drill_pass({"kind": "Drill"})
    action["toolpath"] = {
        "file": "toolpaths/0.bin",
        "columns": _columns(3),
        "sections": [{"kind": "Cutting", "points": [0, 3]}],
    }
    op = export_motions(build(job([action]), {"toolpaths/0.bin": data}))[0]
    assert op.paths[0].kinds.tolist() == [PLUNGE, RAPID]
    assert op.counts() == {"rapid": 1, "feed": 0, "plunge": 1, "lead": 0}


def test_posted_moves_land_in_part_coordinates() -> None:
    # A setup machining from +X: the WCS's y is z cross x = +Z of the part.
    wcs = Frame(Vec3(1.0, 2.0, 3.0), Vec3(0.0, 1.0, 0.0), Vec3(1.0, 0.0, 0.0))
    program = gcode.parse("G90\nG0 X0 Y0 Z10\nG1 Z5 F100\nG1 X1\nG0 Z10\n")
    op = gcode.posted_motion(
        program, wcs, name="1 Rough", action=2, setup=0, tool="t",
        axial_stock=0.0, radial_stock=0.1, tolerance=0.01,
    )  # fmt: skip
    assert (op.action, op.tool, op.radial_stock) == (2, "t", 0.1)
    np.testing.assert_allclose(op.paths[0].axis, [1, 0, 0])
    assert len(op.paths) == 1
    np.testing.assert_allclose(
        op.paths[0].points, [[11, 2, 3], [6, 2, 3], [6, 3, 3], [11, 3, 3]]
    )
    assert op.paths[0].kinds.tolist() == [PLUNGE, FEED, RAPID]
    assert op.unread == ()
