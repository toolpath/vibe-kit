"""The surface check on a box with known answers. The first group is ported
from toolpath/vibe-kit (``tests/test_verify_surface_check.py``); the rest
pins each weakness fixed in the port (move kinds, per-surface allowance,
rapids, holder, small regions, the tip measure's allowance)."""

from __future__ import annotations

import math

import numpy as np
import pytest

from camkit.cam_export.records import StockBox
from camkit.geometry import Frame, Vec3
from camkit.verify.check import CheckParameters, allowance, densify, sweep
from camkit.verify.motion import FEED, LEAD, PLUNGE, RAPID, OperationMotion
from camkit.verify.tool_shape import tool_shape

from . import box
from .box import (
    ROUGH_STOCK,
    TOP,
    facing,
    gouged,
    kinds_path,
    operation,
    run,
    unmachined,
    walls,
)

MESH, REGIONS, NAMES = box.box()


def region(normal: tuple[int, int, int]) -> int:
    return NAMES[normal]


# ------------------------------------------------------- ported (vibe-kit)


def test_a_path_that_clears_the_box_is_clean() -> None:
    r = run([operation([facing()], "face"), operation(walls(), "walls")])
    assert gouged(r) == []
    assert unmachined(r) == []
    bottom = r.region(region((0, 0, -1)))
    assert bottom is not None and bottom.bare_fraction == 1.0


def test_a_path_1mm_into_a_face_gouges_that_face_alone() -> None:
    r = run([operation([facing()], "face"), operation(walls({"+x": 2.0}), "walls")])
    assert gouged(r) == [region((1, 0, 0))]
    g = r.region(region((1, 0, 0)))
    assert g is not None
    assert g.gouge_mm == pytest.approx(1.0, abs=0.05)
    assert g.gouge_into_part_mm == pytest.approx(1.0, abs=0.05)
    assert g.gouge_operation == 1
    assert g.gouge_move == "feed"
    assert unmachined(r) == []


def test_a_path_that_skips_a_face_leaves_it_unmachined() -> None:
    r = run([operation([facing()], "face"), operation(walls(skip="-y"), "walls")])
    assert gouged(r) == []
    assert unmachined(r) == [region((0, -1, 0))]
    u = r.region(region((0, -1, 0)))
    assert u is not None and u.uncut_mm == pytest.approx(2.0)


def test_off_the_axes_reads_the_same() -> None:
    turn = box.rotation(math.pi / 4, [1, 1, 0])
    mesh, regions, names = box.box(turn)
    f = box.STOCK.frame
    stock = StockBox(
        Frame(
            Vec3(*(np.array(f.origin.as_tuple()) @ turn.T)),
            Vec3(*(np.array(f.x_axis.as_tuple()) @ turn.T)),
            Vec3(*(np.array(f.z_axis.as_tuple()) @ turn.T)),
        ),
        box.STOCK.lower,
        box.STOCK.upper,
    )
    axis = turn @ [0, 0, 1]
    motions = [
        operation([facing() @ turn.T], "face", axis),
        operation([w @ turn.T for w in walls({"+x": 2.0})], "walls", axis),
    ]
    r = run(motions, mesh=mesh, regions=regions, stock=stock)
    assert gouged(r) == [names[(1, 0, 0)]]
    g = r.region(names[(1, 0, 0)])
    assert g is not None and g.gouge_mm == pytest.approx(1.0, abs=0.05)
    assert unmachined(r) == []


def test_a_tool_without_a_profile_is_not_checked() -> None:
    tools = {**box.TOOLS, "tap": box.tool("CuttingTap", diameter=5.0, flute_length=5.0)}
    tapping = operation([np.array([[0, 0, 10.0], [0, 0, 6.0]])], "tap", tool="tap")
    r = run([tapping], tools=tools)
    assert [s.operation for s in r.skipped] == [0]
    assert "thread" in r.skipped[0].reason


def test_a_face_only_roughed_is_left_at_roughing_stock() -> None:
    rough = operation(
        [facing() + np.array([0, 0, ROUGH_STOCK])], "rough", stock=ROUGH_STOCK
    )
    r = run([rough, operation(walls(), "walls")])
    assert gouged(r) == []
    assert unmachined(r) == []
    rows = [g for g in r.regions if g.rough_area_mm2 >= 1.0]
    assert [g.region for g in rows] == [region((0, 0, 1))]
    top = rows[0]
    assert (top.rough_operation, top.rough_stock_mm) == (0, ROUGH_STOCK)
    assert top.rough_area_mm2 > 0.9 * top.area_mm2


def test_the_same_face_then_finished_is_clean() -> None:
    rough = operation(
        [facing() + np.array([0, 0, ROUGH_STOCK])], "rough", stock=ROUGH_STOCK
    )
    r = run([rough, operation([facing()], "finish"), operation(walls(), "walls")])
    assert gouged(r) == [] and unmachined(r) == []
    assert all(g.rough_area_mm2 == 0 for g in r.regions)


def test_an_uncut_region_under_the_least_area_is_counted_not_listed() -> None:
    r = run(
        [operation([facing()], "face"), operation(walls(skip="-y"), "walls")],
        min_area_mm2=1000.0,
    )
    assert unmachined(r) == []
    u = r.region(region((0, -1, 0)))
    assert u is not None and u.uncut_area_mm2 > 0.9 * u.area_mm2


def test_a_drill_tip_past_a_floor_gouges_it() -> None:
    # Plunged 0.15 past the top and retracted on a rapid: the bottom is fed.
    plunge = np.array([[0, 0, TOP + 5], [0, 0, TOP - 0.15], [0, 0, TOP + 5]])
    drill = OperationMotion(
        "drill", "toolpath", 0, 0, "drill", 0.0, 0.0, 0.0,
        (kinds_path(plunge, [PLUNGE, RAPID]),),
    )  # fmt: skip
    r = run([drill])
    assert gouged(r) == [region((0, 0, 1))]
    g = r.region(region((0, 0, 1)))
    assert g is not None
    assert g.gouge_mm == pytest.approx(0.15, abs=0.005)
    assert g.gouge_measure == "tool point in part"


def test_a_tilted_flat_end_mill_rim_into_a_face_gouges_it() -> None:
    # Tilted 30 degrees about x: the rim's lowest point is 3 sin 30 = 1.5 below the tip.
    axis = (0.0, -0.5, math.sqrt(3) / 2)
    path = np.array([[-8, 0, TOP + 1.5 - 0.1], [8, 0, TOP + 1.5 - 0.1]])
    r = run([operation([path], "tilted", axis)])
    assert gouged(r) == [region((0, 0, 1))]
    g = r.region(region((0, 0, 1)))
    assert g is not None
    assert g.gouge_mm == pytest.approx(0.1, abs=0.005)
    assert g.gouge_measure == "tool point in part"


def test_densify_gives_a_shared_point_to_the_move_closer_to_cutting() -> None:
    points = np.array([[0, 0, 10], [0, 0, 0], [0, 0, 10], [5, 0, 10]], dtype=float)
    pos, kind = densify(kinds_path(points, [FEED, RAPID, RAPID]), 10.0, 10.0)
    np.testing.assert_array_equal(pos, points)
    assert kind.tolist() == [FEED, FEED, RAPID, RAPID]
    _, kind = densify(kinds_path(points, [RAPID, LEAD, FEED]), 10.0, 10.0)
    assert kind.tolist() == [RAPID, LEAD, FEED, FEED]


def _distances(kind: str, points: list[list[float]], **geometry: float) -> list[float]:
    args = {"diameter": 10.0, "flute_length": 20.0, **geometry}
    tool = box.tool(kind, **args)  # type: ignore[arg-type]
    m = OperationMotion(
        "op", "toolpath", 0, 0, "t", 0.0, 0.0, 0.0,
        (kinds_path(np.zeros((2, 3)), [FEED]),),
    )  # fmt: skip
    s = box.surface()
    s = type(s)(
        np.array(points, float), np.zeros((len(points), 3)), np.zeros(len(points), np.int64),
        np.zeros(len(points), np.int64), np.ones(len(points)), s.triangles,
        s.triangle_normals, s.spacing,
    )  # fmt: skip
    d = sweep(s, m, tool_shape(tool), CheckParameters())["cutting"][FEED]
    return [float(x) for x in d]


def test_sweep_ball() -> None:
    d = _distances("BallEndmill", [[0, 0, -1], [0, 6, 5], [0, 0, 3], [4, 0, 2]])
    np.testing.assert_allclose(d, [1, 1, -3, 0], atol=1e-9)


def test_sweep_bull_nose() -> None:
    d = _distances(
        "RadiusEndmill", [[0, 0, -0.5], [5, 0, 0], [0, 6, 10], [3, 0, -1]],
        corner_radius=2.0,
    )  # fmt: skip
    np.testing.assert_allclose(d, [0.5, np.sqrt(8) - 2, 1, 1], atol=1e-9)


def test_sweep_keyseat() -> None:
    d = _distances(
        "KeyseatCutter", [[6, 0, 1], [0, 2, 3], [5, 0, 0], [0, 0, -0.25]],
        flute_length=2.0, corner_radius=0.5,
    )  # fmt: skip
    np.testing.assert_allclose(d, [1, 1, np.sqrt(0.5) - 0.5, 0.25], atol=1e-9)


# ------------------------------------------------------ fixed weaknesses


def test_a_rapid_grazing_a_face_does_not_machine_it() -> None:
    """(a) vibe-kit took min(fed, rapid) for coverage, so a rapid along a face
    machined it. Only feed and plunge moves count now."""
    graze = np.array([[-13, -13, box.TIP], [13, -13, box.TIP]])
    for kind in (RAPID, LEAD):
        r = run(
            [
                operation([facing()], "face"),
                operation(walls(skip="-y"), "walls"),
                operation([graze], "graze", kind=kind),
            ]
        )
        assert unmachined(r) == [region((0, -1, 0))], kind
        assert gouged(r) == []
        assert all(g.rapid_operation is None for g in r.regions)


def test_a_rapid_through_the_part_is_a_rapid_collision() -> None:
    """(a/b) a rapid that enters the part is its own finding, on whichever
    side's motion has it."""
    through = np.array([[-15, 0, 0.0], [15, 0, 0.0]])
    r = run([operation([through], "rapid", kind=RAPID)])
    hits = {g.region for g in r.regions if g.rapid_operation is not None}
    assert {region((-1, 0, 0)), region((1, 0, 0))} <= hits
    g = r.region(region((1, 0, 0)))
    assert g is not None and g.rapid_mm >= 2.0
    assert gouged(r) == []  # not a fed gouge


def test_allowance_is_per_surface() -> None:
    axis = np.array([0.0, 0.0, 1.0])
    normals = np.array([[0, 0, 1.0], [1, 0, 0], [math.sqrt(0.5), 0, math.sqrt(0.5)]])
    got = allowance(normals, axis, 0.2, 0.5)
    np.testing.assert_allclose(got, [0.2, 0.5, math.sqrt(0.02 + 0.125)])


def test_a_wall_cut_past_its_radial_stock_is_a_gouge_into_the_stock() -> None:
    """(d) vibe-kit measured against min(radial, axial): a pass leaving 0.5 on
    walls and 0 on floors that ran along the wall read clean."""
    finish_floor = operation(walls(), "floor", axial=0.0, radial=0.5)
    r = run([finish_floor])
    g = r.region(region((1, 0, 0)))
    assert g is not None
    assert g.gouge_mm == pytest.approx(0.5, abs=0.02)
    assert g.gouge_into_part_mm == pytest.approx(0.0, abs=0.02)
    assert region((1, 0, 0)) in gouged(r)


def test_the_same_pass_leaving_its_stock_is_clean() -> None:
    o = 13.5
    loop = np.array([[-o, -o], [o, -o], [o, o], [-o, o], [-o, -o]], dtype=float)
    path = np.column_stack([loop, np.full(len(loop), box.TIP)])
    r = run([operation([path], "floor", axial=0.0, radial=0.5)])
    assert gouged(r) == []


def test_the_tip_measure_respects_the_allowance() -> None:
    """vibe-kit's tip/rim measure subtracted the stock where it should add it:
    a rough tip on the face it should leave 0.3 on read clean."""
    rough = operation([facing()], "rough", stock=0.3)
    r = run([rough])
    g = r.region(region((0, 0, 1)))
    assert g is not None
    assert g.gouge_mm == pytest.approx(0.3, abs=0.01)
    assert g.gouge_into_part_mm == pytest.approx(0.0, abs=0.01)


def test_a_holder_down_a_wall_is_holder_contact() -> None:
    short = box.tool(
        flute_length=2.0,
        length_below_holder=2.0,
        holder=box.segments((20.0, 10.0, 10.0)),
    )
    r = run([operation(walls(), "walls", tool="short")], tools={"short": short})
    g = r.region(region((1, 0, 0)))
    assert g is not None
    assert g.holder_operation == 0 and g.holder_mm == pytest.approx(2.0, abs=0.05)
    assert g.shank_operation is None


def test_a_shank_down_a_wall_is_shank_contact() -> None:
    stub = box.tool(
        flute_length=2.0,
        length_below_holder=30.0,
        shaft=box.segments((28.0, 8.0, 8.0)),
    )
    r = run([operation(walls(), "walls", tool="stub")], tools={"stub": stub})
    g = r.region(region((1, 0, 0)))
    assert g is not None
    assert g.shank_operation == 0 and g.shank_mm == pytest.approx(1.0, abs=0.05)


def test_every_region_gets_samples() -> None:
    s = box.surface()
    counts = np.bincount(s.region)
    assert counts.min() >= 8
    assert s.area == pytest.approx(sum(r.area_mm2 for r in REGIONS))
