"""The G-code reader: arcs, modes, units, cycles, tool changes, the tilted work
plane, and constructs it refuses to guess."""

from __future__ import annotations

import math

import numpy as np
import pytest

from camkit.geometry import Frame
from camkit.verify import gcode
from camkit.verify.motion import FEED, PLUNGE, RAPID


def points(program: gcode.Program) -> list[list[float]]:
    return [
        [round(float(v), 6) for v in p] for path in program.paths for p in path.points
    ]


def test_linear_moves_rapids_and_units() -> None:
    p = gcode.parse("%\nO1001\nG90 G21\nG0 X0 Y0 Z5\nG1 Z0 F100\nG1 X10\nG0 Z5\n%\n")
    assert points(p) == [[0, 0, 5], [0, 0, 0], [10, 0, 0], [10, 0, 5]]
    # The program keeps G0/G1; plunges are told apart in part coordinates.
    assert p.paths[0].kinds.tolist() == [FEED, FEED, RAPID]
    op = gcode.posted_motion(
        p, Frame.world(), name="op", action=0, setup=0, tool="t",
        axial_stock=0, radial_stock=0, tolerance=0,
    )  # fmt: skip
    assert op.paths[0].kinds.tolist() == [PLUNGE, FEED, RAPID]
    assert p.readable


def test_inch_and_incremental() -> None:
    p = gcode.parse("G20 G90\nG0 X0 Y0 Z1\nG91 G1 X1 F10\nG1 Y-1\n")
    assert points(p) == [[0, 0, 25.4], [25.4, 0, 25.4], [25.4, -25.4, 25.4]]
    assert "inch" in p.notes[0]


@pytest.mark.parametrize(
    ("line", "ccw"), [("G3 X0 Y10 I-10 J0", True), ("G2 X0 Y-10 I-10 J0", False)]
)
def test_quarter_arcs_by_centre(line: str, ccw: bool) -> None:
    p = gcode.parse(f"G90 G17\nG0 X10 Y0 Z0\n{line}\n")
    pts = np.array(points(p))
    r = np.hypot(pts[:, 0], pts[:, 1])
    np.testing.assert_allclose(r, 10.0, atol=1e-6)
    assert pts[-1].tolist() == ([0, 10, 0] if ccw else [0, -10, 0])
    # Chords within the arc tolerance of the arc.
    mid = (pts[1:] + pts[:-1]) / 2
    assert (10 - np.hypot(mid[:, 0], mid[:, 1])).max() <= gcode.ARC_CHORD_MM + 1e-9
    y = pts[1:-1, 1]
    assert (y > 0).all() if ccw else (y < 0).all()


def test_r_arcs_short_and_long_way() -> None:
    short = np.array(points(gcode.parse("G90\nG0 X10 Y0 Z0\nG3 X0 Y10 R10\n")))
    long = np.array(points(gcode.parse("G90\nG0 X10 Y0 Z0\nG3 X0 Y10 R-10\n")))
    np.testing.assert_allclose(np.hypot(short[:, 0], short[:, 1]), 10, atol=1e-6)
    # The long way round has its centre at (10, 10).
    np.testing.assert_allclose(
        np.hypot(long[:, 0] - 10, long[:, 1] - 10), 10, atol=1e-6
    )
    assert len(long) > 2 * len(short)


def test_helix_in_g18() -> None:
    p = gcode.parse("G90 G18\nG0 X10 Y0 Z0\nG3 X10 Y5 Z0 I-5 K0\n")
    pts = np.array(points(p))
    # A full circle in XZ about (5, 0) while Y climbs.
    np.testing.assert_allclose(np.hypot(pts[:, 0] - 5, pts[:, 2]), 5, atol=1e-6)
    assert pts[-1].tolist() == [10, 5, 0]


def test_a_full_circle_by_centre_alone() -> None:
    p = gcode.parse("G90 G17\nG0 X10 Y0\nG1 Z-1 F100\nG3 I-10 J0\nG0 Z5\n")
    pts = np.array(points(p))
    arc = pts[(pts[:, 2] == -1)][1:]  # after the plunge's end
    assert len(arc) > 4
    np.testing.assert_allclose(np.hypot(arc[:, 0], arc[:, 1]), 10.0, atol=1e-6)
    assert np.abs(arc - [-10, 0, -1]).sum(axis=1).min() < 0.5
    assert arc[-1].tolist() == [10, 0, -1]
    assert pts[-1].tolist() == [10, 0, 5]


def test_drilling_cycles_return_by_g98_and_g99() -> None:
    text = (
        "G90\nG0 X0 Y0 Z20\nG98 G81 X1 Y1 Z-5 R2 F100\nX2 Y2\nG80\n"
        "G99 G83 X3 Y3 Z-8 R2 Q1\nG80\n"
    )
    p = gcode.parse(text)
    pts = points(p)
    assert pts[:5] == [[0, 0, 20], [1, 1, 20], [1, 1, 2], [1, 1, -5], [1, 1, 20]]
    assert [3, 3, -8] in pts
    assert pts[-1] == [3, 3, 2]  # G99: back to the R plane
    kinds = p.paths[0].kinds.tolist()
    assert kinds.count(PLUNGE) == 3


def test_tool_changes_split_runs_and_unknown_positions_wait() -> None:
    text = (
        "T1 M6\nG90 G0 X0 Y0\nG43 Z10 H1\nG1 Z0 F50\nG91 G28 Z0\nG90\n"
        "T2 M6\nG0 X5 Y5\nG43 Z10 H2\nG1 Z-1\n"
    )
    p = gcode.parse(text)
    assert p.tools == (1, 2)
    assert [path.tool for path in p.paths] == [1, 2]
    assert points(p) == [[0, 0, 10], [0, 0, 0], [5, 5, 10], [5, 5, -1]]
    assert p.readable


def test_tilted_work_plane_g68_2() -> None:
    # A plane turned 90 degrees about X (Euler ZXZ 0, 90, 0): its z is -Y... of
    # the WCS: R = Rx(90) maps local z to (0, -1, 0).
    text = "G90\nG68.2 X1 Y2 Z3 I0 J90 K0\nG53.1\nG0 X0 Y0 Z5\nG1 Z0 F100\nG69\n"
    p = gcode.parse(text)
    assert p.readable
    path = p.paths[0]
    assert path.plane_rotation is not None and path.plane_origin is not None
    np.testing.assert_allclose(path.plane_rotation[:, 2], [0, -1, 0], atol=1e-12)
    op = gcode.posted_motion(
        p, Frame.world(), name="tilted", action=0, setup=0, tool="t",
        axial_stock=0, radial_stock=0, tolerance=0,
    )  # fmt: skip
    np.testing.assert_allclose(op.paths[0].axis, [0, -1, 0], atol=1e-12)
    np.testing.assert_allclose(op.paths[0].points, [[1, -3, 3], [1, 2, 3]], atol=1e-9)
    assert op.paths[0].kinds.tolist() == [PLUNGE]


def test_euler_zxz() -> None:
    r = gcode.euler_zxz(90, 0, 0)
    np.testing.assert_allclose(r @ [1, 0, 0], [0, 1, 0], atol=1e-12)
    r = gcode.euler_zxz(30, 45, -30)
    np.testing.assert_allclose(r @ r.T, np.eye(3), atol=1e-12)
    assert math.isclose(float(np.linalg.det(r)), 1.0)


@pytest.mark.parametrize(
    ("text", "what"),
    [
        ("G90\nG0 X0 Y0 Z5\nG0 A30 B10\nG1 X1 F10\n", "rotary axis"),
        ("G90\nG0 X0 Y0 Z5\nG41 D1 G1 X1 F10\n", "cutter radius compensation"),
        ("G90\nG43.4 H1\nG0 X0 Y0 Z5\n", "tool centre point"),
        ("G90\nG68 X0 Y0 R30\n", "G68 coordinate rotation"),
        ("M98 P1000\n", "subprogram"),
        ("G91\nG81 X1 Y1 Z-1 R1\n", "incremental"),
    ],
)
def test_unsupported_constructs_are_named(text: str, what: str) -> None:
    p = gcode.parse(text)
    assert not p.readable
    assert any(what in u for u in p.unsupported), p.unsupported


def test_rotary_words_drop_the_known_position() -> None:
    p = gcode.parse("G90\nG0 X0 Y0 Z5\nG1 Z0 F10\nG0 A30\nG1 X1\nG1 Y1 Z0\n")
    # After A30 the position is unknown until every axis is given again.
    assert points(p) == [[0, 0, 5], [0, 0, 0]]
