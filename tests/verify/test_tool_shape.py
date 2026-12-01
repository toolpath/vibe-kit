"""Tool profiles of revolution and their signed distances, at points checkable
by hand. Ported from toolpath/vibe-kit (``tests/test_verify_tool_shape.py``);
the holder and the assumed shank are new."""

from __future__ import annotations

import math

import numpy as np
import pytest

from camkit.cam_export.records import ToolKind
from camkit.verify.tool_shape import NotChecked, Part, ToolShape, tool_shape

from .box import segments, tool


def shape(kind: ToolKind, **geometry: object) -> ToolShape:
    args: dict[str, object] = {"diameter": 10.0, "flute_length": 20.0, **geometry}
    return tool_shape(tool(kind, **args))  # type: ignore[arg-type]


def distance(s: ToolShape, r: float, h: float, part: Part = "cutting") -> float:
    return float(s.distance(np.array([r], float), np.array([h], float), part)[0])


def check(
    s: ToolShape, r: float, h: float, want: float, part: Part = "cutting"
) -> None:
    assert distance(s, r, h, part) == pytest.approx(want, abs=1e-6), (r, h)


def test_flat() -> None:
    flat = shape("FlatEndmill")
    check(flat, 0, -1, 1)
    check(flat, 6, 5, 1)
    check(flat, 4, 5, -1)
    check(flat, 0, 5, -5)
    # The axis is no surface: a point beside it is as deep as its nearest flank.
    check(flat, 0.1, 10, -4.9)
    check(flat, 5, 0, 0)


def test_face_mill_is_flat() -> None:
    check(shape("FaceEndmill", diameter=50.0, flute_length=12.7), 26, 1, 1)


def test_bull_nose() -> None:
    bull = shape("RadiusEndmill", corner_radius=2.0)
    check(bull, 5, 0, math.sqrt(8) - 2)
    check(bull, 3, -1, 1)
    check(bull, 6, 5, 1)
    check(bull, 3, 1, -1)


def test_ball() -> None:
    ball = shape("BallEndmill", corner_radius=5.0)
    check(ball, 0, -1, 1)
    check(ball, 5, 0, math.sqrt(50) - 5)
    check(ball, 0, 5, -5)
    check(ball, 6, 10, 1)


def test_chamfer() -> None:
    chamfer = shape(
        "ChamferEndmill", full_cone_deg=90.0, bottom_diameter=0.0, flute_length=5.0
    )
    check(chamfer, 5, 0, 5 / math.sqrt(2))
    check(chamfer, 1, 3, -math.sqrt(2))
    check(chamfer, 0, -1, 1)
    # A tip flat 2 wide.
    tipped = shape(
        "ChamferEndmill", full_cone_deg=90.0, bottom_diameter=2.0, flute_length=4.0
    )
    check(tipped, 0.5, -1, 1)


def test_drill() -> None:
    drill = shape(
        "DrillBit", diameter=4.0, full_cone_deg=140.0, flute_length=30.0,
        bottom_diameter=0.0,
    )  # fmt: skip
    check(drill, 0, -1, 1)
    rise = 2 / math.tan(math.radians(70))
    check(drill, 3, 10, 1)
    check(drill, 2, rise, 0)


def test_keyseat_and_its_shank() -> None:
    keyseat = shape(
        "KeyseatCutter", diameter=20.0, flute_length=3.0,
        shaft=segments((10.0, 8.0, 8.0)),
    )  # fmt: skip
    check(keyseat, 5, 5, 2)
    check(keyseat, 11, 1.5, 1)
    check(keyseat, 5, 5, 1, "shank")
    check(keyseat, 3, 5, -1, "shank")
    assert keyseat.radius == pytest.approx(10.0)
    assert keyseat.shank_top == pytest.approx(13.0)
    assert not keyseat.shank_assumed


def test_keyseat_rounded_both_edges() -> None:
    keyseat = shape("KeyseatCutter", diameter=20.0, flute_length=3.0, corner_radius=0.5)
    corner = math.sqrt(0.5) - 0.5
    check(keyseat, 10, 0, corner)
    check(keyseat, 10, 3, corner)


def test_dovetail() -> None:
    dovetail = shape("DovetailCutter", diameter=20.0, flute_length=5.0, taper_deg=45.0)
    check(dovetail, 12, 0, 2)
    # Its flank is the line r + h = 10.
    check(dovetail, 6, 5, 1 / math.sqrt(2))


def test_corner_rounding() -> None:
    rounding = shape(
        "CornerRoundingMill", diameter=10.0, bottom_diameter=4.0, rounding_radius=3.0
    )
    check(rounding, 1, 1, -1)
    assert distance(rounding, 4.5, 0.2) > 0


def test_threads_and_unknown_kinds_are_not_checked() -> None:
    for kind in ("CuttingTap", "ThreadMill", "Saw"):
        with pytest.raises(NotChecked):
            shape(kind)  # type: ignore[arg-type]


def test_holder_sits_above_the_length_below_holder() -> None:
    # Flutes 13, a 7 mm shaft to 20 below the holder, then a 20 -> 32 cone.
    s = tool_shape(
        tool(
            flute_length=13.0,
            length_below_holder=20.0,
            shaft=segments((7.0, 6.0, 6.0)),
            holder=segments((20.0, 20.0, 32.0), (25.0, 32.0, 32.0)),
        )
    )
    assert (s.shank_top, s.holder_top) == (20.0, 65.0)
    assert s.extent("holder") == (16.0, 20.0, 65.0)
    # Off the cone's flank (10 at h 20 to 16 at h 40): (2, 1) from its foot.
    check(s, 12, 21, 34 / math.sqrt(436), "holder")
    check(s, 5, 15, 5, "holder")  # under its bottom face
    check(s, 0, 30, -10, "holder")
    check(s, 4, 15, 1, "shank")


def test_missing_shaft_is_assumed_at_the_cutter_diameter() -> None:
    s = tool_shape(tool(flute_length=10.0, length_below_holder=25.0))
    assert s.shank_assumed
    assert s.extent("shank") == (3.0, 10.0, 25.0)
    check(s, 4, 15, 1, "shank")
