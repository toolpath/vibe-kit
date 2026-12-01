"""Pocket binding against synthetic face sets and the recorded fixture plate."""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from camkit.engine.records import (
    Contour,
    ContourArc,
    ContourCurve,
    ContourSegment,
    Datasheet,
    PocketFacts,
    Point2,
    ToolFrame,
)
from camkit.fusion.records import Edge, Face, FaceSet, Loop
from camkit.geometry import Frame, Vec3
from camkit.ids import FeatureId, FeatureTag
from camkit.workspace.bind_pockets import (
    CHORD_TOL_MM,
    POINT_TOL_MM,
    PocketBinding,
    bind_pocket,
    bind_pockets,
)

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "plate"
TOP_FACE = 0
WORLD = Frame.world()
ENGINE_FRAME = ToolFrame(Vec3(0, 0, 0), Vec3(0, 0, 1), Vec3(1, 0, 0))


# -- outlines (pocket-local 2D, counterclockwise) ---------------------------------


def seg(a: tuple[float, float], b: tuple[float, float]) -> ContourSegment:
    return ContourSegment(Point2(*a), Point2(*b))


def arc(c: tuple[float, float], r: float, start: float, sweep: float) -> ContourArc:
    return ContourArc(Point2(*c), r, start, sweep)


def rounded_rect(w: float, h: float, r: float) -> Contour:
    return (
        seg((r, 0), (w - r, 0)),
        arc((w - r, r), r, -90, 90),
        seg((w, r), (w, h - r)),
        arc((w - r, h - r), r, 0, 90),
        seg((w - r, h), (r, h)),
        arc((r, h - r), r, 90, 90),
        seg((0, h - r), (0, r)),
        arc((r, r), r, 180, 90),
    )


def stadium(length: float, r: float) -> Contour:
    return (
        seg((0, 0), (length, 0)),
        arc((length, r), r, -90, 180),
        seg((length, 2 * r), (0, 2 * r)),
        arc((0, r), r, 90, 180),
    )


def start_at(contour: Contour, k: int) -> Contour:
    return contour[k:] + contour[:k]


def reverse(contour: Contour) -> Contour:
    out: list[ContourCurve] = []
    for c in reversed(contour):
        if isinstance(c, ContourSegment):
            out.append(ContourSegment(c.end, c.start))
        else:
            out.append(
                ContourArc(
                    c.center, c.radius_mm, c.start_deg + c.sweep_deg, -c.sweep_deg
                )
            )
    return tuple(out)


def _ends(c: ContourCurve) -> tuple[Point2, Point2]:
    if isinstance(c, ContourSegment):
        return c.start, c.end
    a0, a1 = math.radians(c.start_deg), math.radians(c.start_deg + c.sweep_deg)
    return (
        Point2(
            c.center.x + c.radius_mm * math.cos(a0),
            c.center.y + c.radius_mm * math.sin(a0),
        ),
        Point2(
            c.center.x + c.radius_mm * math.cos(a1),
            c.center.y + c.radius_mm * math.sin(a1),
        ),
    )


# -- synthetic B-rep (part space, mm) ----------------------------------------------


def top_face(z: float, frame: Frame = WORLD) -> Face:
    """The stock top: a big square at the pocket mouth height."""
    corners = [(-100.0, -100.0), (100.0, -100.0), (100.0, 100.0), (-100.0, 100.0)]
    pts = [frame.to_parent_point(Vec3(u, v, z)) for u, v in corners]
    edges = tuple(
        Edge("line", pts[i], pts[(i + 1) % 4], 200.0, False, None) for i in range(4)
    )
    n = frame.z_axis
    point = frame.to_parent_point(Vec3(-90, -90, z))
    return Face(
        TOP_FACE,
        "plane",
        40000.0,
        False,
        point,
        n,
        (Loop(True, edges),),
        origin=point,
        normal=n,
    )


def pocket_faces(
    outline: Contour,
    frame: Frame,
    *,
    first: int,
    floor_z: float = -4.0,
    top_z: float = 0.0,
    inside: tuple[float, float] = (8.0, 8.0),
    inner_loops: tuple[Loop, ...] = (),
    replace_edge: dict[int, str] | None = None,
) -> list[Face]:
    """Floor (index ``first``) and one wall per outline curve after it.

    Floor edges alternate between stored forward and stored reversed with
    ``opposed_to_edge``, as Fusion reports coedges.
    """
    n = len(outline)
    z_axis = frame.z_axis

    def at(p: Point2, z: float) -> Vec3:
        return frame.to_parent_point(Vec3(p.x, p.y, z))

    floor_edges: list[Edge] = []
    walls: list[Face] = []
    for i, c in enumerate(outline):
        wall = first + 1 + i
        prev_wall, next_wall = first + 1 + (i - 1) % n, first + 1 + (i + 1) % n
        a, b = _ends(c)
        opposed = i % 2 == 0
        s, e = (b, a) if opposed else (a, b)
        kind = (replace_edge or {}).get(i)
        mid_z = (floor_z + top_z) / 2
        verticals = (
            Edge(
                "line", at(a, top_z), at(a, floor_z), top_z - floor_z, False, prev_wall
            ),
            Edge(
                "line", at(b, floor_z), at(b, top_z), top_z - floor_z, False, next_wall
            ),
        )
        if isinstance(c, ContourSegment):
            length = math.dist((a.x, a.y), (b.x, b.y))
            floor_edges.append(
                Edge(
                    kind or "line",
                    at(s, floor_z),
                    at(e, floor_z),
                    length,
                    opposed,
                    wall,
                )
            )
            du, dv = (b.x - a.x) / length, (b.y - a.y) / length
            normal = frame.to_parent_direction(Vec3(-dv, du, 0))
            bottom = Edge("line", at(a, floor_z), at(b, floor_z), length, False, first)
            top = Edge("line", at(b, top_z), at(a, top_z), length, False, TOP_FACE)
            point = at(Point2((a.x + b.x) / 2, (a.y + b.y) / 2), mid_z)
            walls.append(
                Face(
                    wall,
                    "plane",
                    length * (top_z - floor_z),
                    True,
                    point,
                    normal,
                    (Loop(True, (bottom, verticals[1], top, verticals[0])),),
                    origin=point,
                    normal=-normal,
                )
            )
            continue
        r = c.radius_mm
        length = r * math.radians(abs(c.sweep_deg))
        center_floor = frame.to_parent_point(Vec3(c.center.x, c.center.y, floor_z))
        center_top = frame.to_parent_point(Vec3(c.center.x, c.center.y, top_z))
        arc_normal = -z_axis if opposed else z_axis
        theta = math.radians(c.start_deg + c.sweep_deg / 2)
        half = Point2(
            c.center.x + r * math.cos(theta), c.center.y + r * math.sin(theta)
        )
        floor_edges.append(
            Edge(
                kind or "arc",
                at(s, floor_z),
                at(e, floor_z),
                length,
                opposed,
                wall,
                center_floor,
                arc_normal,
                r,
                at(half, floor_z),
            )
        )
        sense = 1.0 if c.sweep_deg > 0 else -1.0
        normal = frame.to_parent_direction(
            Vec3(-sense * math.cos(theta), -sense * math.sin(theta), 0)
        )
        point = frame.to_parent_point(
            Vec3(
                c.center.x + r * math.cos(theta),
                c.center.y + r * math.sin(theta),
                mid_z,
            )
        )
        bottom = Edge(
            "arc",
            at(a, floor_z),
            at(b, floor_z),
            length,
            False,
            first,
            center_floor,
            z_axis,
            r,
            at(half, floor_z),
        )
        top = Edge(
            "arc",
            at(a, top_z),
            at(b, top_z),
            length,
            True,
            TOP_FACE,
            center_top,
            z_axis,
            r,
            at(half, top_z),
        )
        walls.append(
            Face(
                wall,
                "cylinder",
                length * (top_z - floor_z),
                True,
                point,
                normal,
                (Loop(True, (bottom, verticals[1], top, verticals[0])),),
                origin=center_floor,
                axis=-z_axis,
                radius_mm=r,
            )
        )
    point = frame.to_parent_point(Vec3(inside[0], inside[1], floor_z))
    floor = Face(
        first,
        "plane",
        100.0,
        False,
        point,
        z_axis,
        (Loop(True, tuple(floor_edges)), *inner_loops),
        origin=point,
        normal=z_axis,
    )
    return [floor, *walls]


def face_set(*groups: Sequence[Face], top: Face | None = None) -> FaceSet:
    faces = [top if top is not None else top_face(0.0)]
    for g in groups:
        faces += g
    return FaceSet("", "Body1", "rev-1", tuple(faces))


def engine_contour(outline: Contour, part: Frame, tool: ToolFrame) -> Contour:
    """The pocket-local outline re-expressed in the Engine tool frame (same axis)."""
    tf = tool.as_frame()

    def local(p: Point2) -> Point2:
        q = tf.to_local_point(part.to_parent_point(Vec3(p.x, p.y, 0)))
        return Point2(q.x, q.y)

    out: list[ContourCurve] = []
    for c in outline:
        if isinstance(c, ContourSegment):
            out.append(ContourSegment(local(c.start), local(c.end)))
            continue
        center = local(c.center)
        start = local(_ends(c)[0])
        start_deg = math.degrees(math.atan2(start.y - center.y, start.x - center.x))
        out.append(ContourArc(center, c.radius_mm, start_deg, c.sweep_deg))
    return tuple(out)


def sheet(
    contours: tuple[Contour, ...] | None,
    *,
    z_min: float = -4.0,
    z_max: float = 0.0,
    frame: ToolFrame | None = ENGINE_FRAME,
    feature_type: str = "pocket",
    wall_contours: tuple[Contour, ...] | None = None,
) -> Datasheet:
    return Datasheet(
        feature_id=FeatureId("pocket-1"),
        tag=FeatureTag("a1"),
        feature_type=feature_type,
        z_min_mm=z_min,
        z_max_mm=z_max,
        extended_z_min_mm=z_min,
        extended_z_max_mm=z_max,
        has_floor=True,
        has_wall=True,
        projected_floor_area_mm2=0.0,
        projected_wall_area_mm2=0.0,
        axial_stock_to_leave_mm=0.0,
        radial_stock_to_leave_mm=0.0,
        facts=PocketFacts(0.0, 0.0),
        contours=contours,
        wall_contours=wall_contours,
        tool_frame=frame,
    )


RECT = rounded_rect(30, 20, 4)


def at_origin(offset: tuple[float, float] = (0.0, 0.0)) -> Frame:
    return Frame(Vec3(offset[0], offset[1], 0), Vec3(1, 0, 0), Vec3(0, 0, 1))


def assert_bound(out: PocketBinding, floor: int, walls: Sequence[int]) -> None:
    assert (out.status, out.reason) == ("bound", "bound"), out.detail
    assert out.floor is not None and out.floor.face_index == floor
    assert [w.face_index for w in out.walls] == list(walls)


# -- binding ------------------------------------------------------------------------


def test_rounded_rect_binds_from_any_start_and_direction() -> None:
    faces = face_set(pocket_faces(RECT, at_origin(), first=1))
    for contour in (RECT, start_at(RECT, 3), reverse(start_at(RECT, 5))):
        out = bind_pocket(sheet((contour,)), faces)
        assert_bound(out, 1, range(2, 10))
        assert out.evidence is not None and out.evidence.contour_method == "analytic"
        assert out.max_contour_deviation_mm is not None
        assert out.max_contour_deviation_mm < 1e-9
        assert out.depth_deviation_mm == pytest.approx(0.0, abs=1e-9)
        assert out.normal_angle_deg == pytest.approx(0.0, abs=1e-9)
        assert out.floor is not None and out.floor.body_revision == "rev-1"


def test_stadium_binds_and_semicircles_resolve_from_their_mid_points() -> None:
    outline = stadium(20, 5)
    faces = face_set(pocket_faces(outline, at_origin(), first=1, inside=(10, 5)))
    out = bind_pocket(sheet((reverse(start_at(outline, 1)),)), faces)
    assert_bound(out, 1, range(2, 6))
    assert out.max_contour_deviation_mm is not None
    assert out.max_contour_deviation_mm < 1e-9


def test_semicircle_bulging_the_other_way_does_not_bind() -> None:
    outline = stadium(20, 5)
    dented = (*outline[:1], arc((20, 5), 5, -90, -180), *outline[2:])
    faces = face_set(pocket_faces(dented, at_origin(), first=1, inside=(10, 5)))
    out = bind_pocket(sheet((outline,)), faces)
    assert (out.status, out.reason) == ("missing", "no_match")
    assert out.evidence is not None and out.evidence.problems == ("contour",)
    assert out.max_contour_deviation_mm is not None
    assert out.max_contour_deviation_mm > 5


def test_side_pocket_under_a_rotated_tool_frame() -> None:
    axis = Vec3(1, 1, 0).normalized()
    part = Frame(Vec3(10, -20, 5), Vec3(0, 0, 1), axis)
    tool = ToolFrame(Vec3(2, 3, -1), axis, Vec3(-1, 1, 0).normalized())
    top = top_face(0.0, part)
    faces = face_set(pocket_faces(RECT, part, first=1), top=top)
    tf = tool.as_frame()
    z_min = tf.to_local_point(part.to_parent_point(Vec3(0, 0, -4))).z
    z_max = tf.to_local_point(part.to_parent_point(Vec3(0, 0, 0))).z
    contour = start_at(engine_contour(RECT, part, tool), 2)
    out = bind_pocket(
        sheet((contour,), z_min=z_min, z_max=z_max, frame=tool),
        faces,
        machining_direction=axis,
    )
    assert_bound(out, 1, range(2, 10))
    assert out.max_contour_deviation_mm is not None
    assert out.max_contour_deviation_mm < 1e-9


def test_only_the_pocket_at_the_outline_binds() -> None:
    here = pocket_faces(RECT, at_origin(), first=1)
    there = pocket_faces(RECT, at_origin((50, 0)), first=10)
    faces = face_set(there, here)
    out = bind_pocket(sheet((RECT,)), faces)
    assert_bound(out, 1, range(2, 10))
    other = next(c for c in out.candidates if c.face_index == 10)
    assert other.contour_deviation_mm is not None
    assert other.contour_deviation_mm == pytest.approx(50.0, abs=1e-6)
    assert "contour" in other.problems


def test_two_candidates_within_tolerance_are_ambiguous() -> None:
    a = pocket_faces(RECT, at_origin(), first=1)
    b = pocket_faces(RECT, at_origin(), first=10, floor_z=-4.004)
    out = bind_pocket(sheet((RECT,)), face_set(a, b))
    assert (out.status, out.reason) == ("ambiguous", "several_candidates")
    assert out.floor is None and out.walls == ()
    assert sorted(c.face_index for c in out.matches) == [1, 10]
    deeper = next(c for c in out.matches if c.face_index == 10)
    assert deeper.depth_deviation_mm == pytest.approx(-0.004, abs=1e-9)


def test_depth_beyond_tolerance_is_missing_with_evidence() -> None:
    faces = face_set(pocket_faces(RECT, at_origin(), first=1, floor_z=-4.05))
    out = bind_pocket(sheet((RECT,)), faces)
    assert (out.status, out.reason) == ("missing", "no_match")
    assert out.evidence is not None and out.evidence.face_index == 1
    assert out.evidence.problems == ("depth",)
    assert out.depth_deviation_mm == pytest.approx(-0.05, abs=1e-9)
    assert out.max_contour_deviation_mm == pytest.approx(0.0, abs=1e-9)


def test_wall_not_reaching_z_max_is_missing() -> None:
    faces = face_set(pocket_faces(RECT, at_origin(), first=1, top_z=-0.5))
    out = bind_pocket(sheet((RECT,)), faces)
    assert (out.status, out.reason) == ("missing", "no_match")
    assert out.evidence is not None and out.evidence.problems == ("wall_height",)
    tops = [w.top_deviation_mm for w in out.evidence.walls]
    assert tops == [pytest.approx(-0.5)] * len(RECT)


def test_engine_island_is_unsupported() -> None:
    island = rounded_rect(4, 4, 1)
    faces = face_set(pocket_faces(RECT, at_origin(), first=1))
    out = bind_pocket(sheet((RECT, island)), faces)
    assert (out.status, out.reason) == ("unsupported", "islands_unsupported")


def test_floor_with_an_inner_loop_is_unsupported() -> None:
    hole = Loop(
        False,
        (
            Edge(
                "circle",
                None,
                None,
                2 * math.pi,
                False,
                30,
                Vec3(15, 10, -4),
                Vec3(0, 0, 1),
                1.0,
            ),
        ),
    )
    faces = face_set(pocket_faces(RECT, at_origin(), first=1, inner_loops=(hole,)))
    out = bind_pocket(sheet((RECT,)), faces)
    assert (out.status, out.reason) == ("unsupported", "islands_unsupported")
    assert out.evidence is not None and out.evidence.inner_loops == 1


def test_arc_without_a_mid_point_is_unresolved() -> None:
    faces = pocket_faces(RECT, at_origin(), first=1)
    floor = faces[0]
    outer = floor.loops[0]
    edges = tuple(
        replace(e, mid=None) if e.curve_type == "arc" else e for e in outer.edges
    )
    floor = replace(floor, loops=(Loop(True, edges),))
    out = bind_pocket(sheet((RECT,)), face_set([floor, *faces[1:]]))
    assert (out.status, out.reason) == ("missing", "no_match")
    measured = {c.face_index: c for c in out.candidates}
    assert measured[1].problems == ("contour_unresolved",)
    assert measured[1].contour_deviation_mm is None


def test_unsupported_floor_curve_blocks() -> None:
    faces = face_set(
        pocket_faces(RECT, at_origin(), first=1, replace_edge={1: "nurbs"})
    )
    out = bind_pocket(sheet((RECT,)), faces)
    assert (out.status, out.reason) == ("unsupported", "unsupported_curve")


def test_missing_contours_and_open_pockets() -> None:
    faces = face_set(pocket_faces(RECT, at_origin(), first=1))
    out = bind_pocket(sheet(None), faces)
    assert (out.status, out.reason) == ("missing_input", "missing_contours")
    out = bind_pocket(sheet((RECT,), frame=None), faces)
    assert (out.status, out.reason) == ("missing_input", "missing_contours")
    out = bind_pocket(sheet((RECT,), feature_type="OpenPocket"), faces)
    assert (out.status, out.reason) == ("unsupported", "open_pocket")
    out = bind_pocket(sheet((RECT,), wall_contours=((seg((0, 0), (1, 0)),),)), faces)
    assert (out.status, out.reason) == ("unsupported", "open_pocket")
    out = bind_pocket(sheet((RECT,), feature_type="filleted_pocket"), faces)
    assert (out.status, out.reason) == ("unsupported", "floor_fillet_unsupported")
    out = bind_pocket(sheet((RECT,), feature_type="through_hole"), faces)
    assert (out.status, out.reason) == ("unsupported", "unsupported_feature_type")


def test_sampled_and_analytic_comparisons_agree() -> None:
    faces = face_set(pocket_faces(RECT, at_origin(), first=1))
    analytic = bind_pocket(sheet((RECT,)), faces)
    sampled = bind_pocket(sheet((RECT,)), faces, force_sampling=True)
    assert sampled.evidence is not None and sampled.evidence.contour_method == "sampled"
    assert_bound(sampled, 1, range(2, 10))
    a, s = analytic.max_contour_deviation_mm, sampled.max_contour_deviation_mm
    assert a is not None and s is not None
    assert s <= 2 * CHORD_TOL_MM

    shifted = face_set(pocket_faces(RECT, at_origin((0.02, 0)), first=1))
    analytic = bind_pocket(sheet((RECT,)), shifted)
    sampled = bind_pocket(sheet((RECT,)), shifted, force_sampling=True)
    a, s = analytic.max_contour_deviation_mm, sampled.max_contour_deviation_mm
    assert a is not None and s is not None
    assert a > POINT_TOL_MM and s > POINT_TOL_MM
    assert a == pytest.approx(0.02, abs=1e-9)
    assert s == pytest.approx(a, abs=2 * CHORD_TOL_MM)
    assert analytic.status == sampled.status == "missing"


def test_split_fusion_edges_still_compare_analytically() -> None:
    # Fusion splits the first line and the first corner arc in two.
    split: Contour = (
        seg((4, 0), (15, 0)),
        seg((15, 0), (26, 0)),
        arc((26, 4), 4, -90, 45),
        arc((26, 4), 4, -45, 45),
        *RECT[2:],
    )
    faces = face_set(pocket_faces(split, at_origin(), first=1))
    out = bind_pocket(sheet((RECT,)), faces)
    assert_bound(out, 1, range(2, 12))
    assert out.evidence is not None and out.evidence.contour_method == "analytic"


def test_circular_pocket_against_two_engine_arcs() -> None:
    center = Vec3(5, 5, -4)
    circle = Edge(
        "circle", None, None, 2 * math.pi * 3, False, 2, center, Vec3(0, 0, -1), 3.0
    )
    floor = Face(
        1,
        "plane",
        28.3,
        False,
        center,
        Vec3(0, 0, 1),
        (Loop(True, (circle,)),),
        origin=center,
        normal=Vec3(0, 0, 1),
    )
    wall_point = Vec3(8, 5, -2)
    wall = Face(
        2,
        "cylinder",
        75.4,
        True,
        wall_point,
        Vec3(-1, 0, 0),
        (
            Loop(
                True,
                (
                    replace(circle, adjacent_face_index=1),
                    replace(circle, center=Vec3(5, 5, 0), adjacent_face_index=0),
                ),
            ),
        ),
        origin=center,
        axis=Vec3(0, 0, -1),
        radius_mm=3.0,
    )
    contour = (arc((5, 5), 3, 10, 180), arc((5, 5), 3, 190, 180))
    out = bind_pocket(sheet((contour,)), face_set([floor, wall]))
    assert_bound(out, 1, [2])


def test_bind_pockets_collects_outcomes() -> None:
    faces = face_set(pocket_faces(RECT, at_origin(), first=1))
    other = replace(sheet(None), feature_id=FeatureId("pocket-2"))
    out = bind_pockets([sheet((RECT,)), other], faces)
    assert not out.all_bound
    assert [b.feature_id for b in out.with_status("bound")] == ["pocket-1"]
    assert "pocket-2" in out.summary()


# -- recorded fixture plate (live kit_faces) ------------------------------------------


def test_recorded_fixture_pocket_binds() -> None:
    path = FIXTURES / "kit_faces.json"
    if not path.exists():
        pytest.skip("recorded fixture plate not present")
    page = json.loads(path.read_text())
    faces = FaceSet(
        page["occurrence_path"],
        page["body_name"],
        page["body_revision"],
        tuple(Face.decode(r, f"faces[{i}]") for i, r in enumerate(page["faces"])),
    )
    # examples/fixture/expected.toml: x 4..20, y 1..13, corner radius 4, floor -4.
    outline = tuple(
        replace(
            c,
            start=Point2(c.start.x + 4, c.start.y + 1),
            end=Point2(c.end.x + 4, c.end.y + 1),
        )
        if isinstance(c, ContourSegment)
        else replace(c, center=Point2(c.center.x + 4, c.center.y + 1))
        for c in rounded_rect(16, 12, 4)
    )
    out = bind_pocket(sheet((start_at(outline, 5),)), faces)
    assert_bound(out, 10, range(2, 10))
    assert out.max_contour_deviation_mm is not None
    assert out.max_contour_deviation_mm < 1e-6
