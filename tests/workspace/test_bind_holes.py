"""Hole binding against synthetic face sets and the recorded fixture plate."""

from __future__ import annotations

import json
import math
import tomllib
from pathlib import Path

import pytest

from camkit.fusion.records import Edge, Face, FaceSet, Loop
from camkit.geometry import RigidTransform, Vec3
from camkit.ids import FeatureId, FeatureTag
from camkit.workspace.bind_holes import HoleTarget, bind_hole, bind_holes

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "plate"
EXPECTED = (
    Path(__file__).resolve().parents[2] / "examples" / "fixture" / "expected.toml"
)
UP = Vec3(0, 0, 1)
TOP, BOTTOM = 0, 1
REVISION = "rev-1"

# 90 deg about world X, then moved: part +Z points along world -Y.
PLACED = RigidTransform.from_matrix4(
    (1, 0, 0, 40, 0, 0, -1, 15, 0, 1, 0, 30, 0, 0, 0, 1)
)


# -- synthetic B-rep builders (part space, mm) -----------------------------------


def circle(center: Vec3, r: float, adjacent: int) -> Edge:
    return Edge("circle", None, None, 2 * math.pi * r, False, adjacent, center, UP, r)


def arc(center: Vec3, r: float, start: Vec3, end: Vec3, adjacent: int) -> Edge:
    return Edge("arc", start, end, math.pi * r, False, adjacent, center, UP, r)


def seam(start: Vec3, end: Vec3, adjacent: int) -> Edge:
    return Edge("line", start, end, start.distance_to(end), False, adjacent)


def plane(index: int, point: Vec3, normal: Vec3, *loops: Loop) -> Face:
    return Face(
        index, "plane", 1000.0, False, point, normal, tuple(loops), point, normal
    )


def cylinder(
    index: int,
    center: tuple[float, float],
    r: float,
    z: tuple[float, float],
    loops: tuple[Loop, ...],
    *,
    concave: bool = True,
    fraction: float = 1.0,
) -> Face:
    """A cylinder about the z axis line through ``center``; ``fraction`` of the
    circumference (for split faces), its sample point on +x of the axis."""
    cx, cy = center
    point = Vec3(cx + r, cy, (z[0] + z[1]) / 2)
    normal = Vec3(-1, 0, 0) if concave else Vec3(1, 0, 0)
    area = 2 * math.pi * r * (z[1] - z[0]) * fraction
    return Face(
        index,
        "cylinder",
        area,
        True,
        point,
        normal,
        loops,
        origin=Vec3(cx, cy, 0.0),
        axis=Vec3(0, 0, -1),
        radius_mm=r,
    )


def hole_wall(
    index: int,
    center: tuple[float, float],
    r: float,
    z: tuple[float, float],
    low: int,
    high: int,
    **kw: bool,
) -> Face:
    cx, cy = center
    loops = (
        Loop(True, (circle(Vec3(cx, cy, z[0]), r, low),)),
        Loop(True, (circle(Vec3(cx, cy, z[1]), r, high),)),
    )
    return cylinder(index, center, r, z, loops, **kw)


def plate(*faces: Face, top_holes: list[Edge], bottom_holes: list[Edge]) -> FaceSet:
    """A 48 x 38 x 10 plate, top at z = 0, plus ``faces``."""
    top = plane(
        TOP,
        Vec3(0, 0, 0),
        UP,
        Loop(True, ()),
        *(Loop(False, (e,)) for e in top_holes),
    )
    bottom = plane(
        BOTTOM,
        Vec3(0, 0, -10),
        Vec3(0, 0, -1),
        Loop(True, ()),
        *(Loop(False, (e,)) for e in bottom_holes),
    )
    return FaceSet("", "Body1", REVISION, (top, bottom, *faces))


def target(
    center: tuple[float, float],
    diameter: float,
    z_min: float,
    kind: str = "through_hole",
    *,
    name: str = "f",
    threaded: bool = False,
    counterbore: bool = False,
) -> HoleTarget:
    return HoleTarget(
        feature_id=FeatureId(name),
        tag=FeatureTag(f"tag-{name}"),
        feature_type=kind,
        axis=UP,
        frame_origin=Vec3(0, 0, 0),
        mouth=Vec3(center[0], center[1], 0.0),
        diameter_mm=diameter,
        z_min_mm=z_min,
        z_max_mm=0.0,
        threaded=threaded,
        counterbore=counterbore,
    )


def through(index: int, center: tuple[float, float], r: float) -> Face:
    return hole_wall(index, center, r, (-10.0, 0.0), BOTTOM, TOP)


def two_hole_plate() -> FaceSet:
    a, b = (-14.0, -9.0), (-14.0, 9.0)
    return plate(
        through(2, a, 3.0),
        through(3, b, 3.0),
        top_holes=[circle(Vec3(*a, 0), 3, 2), circle(Vec3(*b, 0), 3, 3)],
        bottom_holes=[circle(Vec3(*a, -10), 3, 2), circle(Vec3(*b, -10), 3, 3)],
    )


# -- tests ------------------------------------------------------------------------


def test_two_equal_holes_bind_to_their_own_cylinders() -> None:
    faces = two_hole_plate()
    out = bind_holes(
        [
            target((-14, -9), 6, -10, name="a"),
            target((-14, 9), 6, -10, name="b"),
        ],
        faces,
        placement=RigidTransform.identity(),
    )
    assert out.all_bound
    assert out[FeatureId("a")].face_indices == (2,)
    assert out[FeatureId("b")].face_indices == (3,)
    a = out[FeatureId("a")]
    assert a.through is True
    assert a.mouth_end is not None and a.mouth_end.kind == "opening"
    assert a.far_end is not None and a.far_end.kind == "opening"
    assert a.measured_depth_mm == pytest.approx(10)
    assert a.faces[0].body_revision == REVISION


def test_rotated_placement_binds_the_same_faces_and_maps_evidence_to_world() -> None:
    faces = two_hole_plate()
    t = target((-14, 9), 6, -10)
    flat = bind_hole(t, faces, placement=RigidTransform.identity())
    placed = bind_hole(t, faces, placement=PLACED)
    assert placed.status == "bound"
    assert placed.face_indices == flat.face_indices == (3,)
    assert placed.world_mouth is not None and t.mouth is not None
    assert placed.world_mouth.distance_to(Vec3(26, 15, 39)) < 1e-9
    assert placed.world_axis is not None
    assert placed.world_axis.angle_deg_to(Vec3(0, -1, 0)) < 1e-9


def test_split_cylinder_binds_every_piece() -> None:
    c, r = (5.0, 0.0), 3.0
    east, west = Vec3(8, 0, 0), Vec3(2, 0, 0)
    east_lo, west_lo = Vec3(8, 0, -10), Vec3(2, 0, -10)
    half_a = cylinder(
        2,
        c,
        r,
        (-10, 0),
        (
            Loop(
                True,
                (
                    arc(Vec3(*c, 0), r, east, west, TOP),
                    seam(west, west_lo, 3),
                    arc(Vec3(*c, -10), r, west_lo, east_lo, BOTTOM),
                    seam(east_lo, east, 3),
                ),
            ),
        ),
        fraction=0.5,
    )
    half_b = cylinder(
        3,
        c,
        r,
        (-10, 0),
        (
            Loop(
                True,
                (
                    arc(Vec3(*c, 0), r, west, east, TOP),
                    seam(east, east_lo, 2),
                    arc(Vec3(*c, -10), r, east_lo, west_lo, BOTTOM),
                    seam(west_lo, west, 2),
                ),
            ),
        ),
        fraction=0.5,
    )
    faces = plate(half_a, half_b, top_holes=[], bottom_holes=[])
    out = bind_hole(target(c, 6, -10), faces, placement=RigidTransform.identity())
    assert out.status == "bound", out.reason
    assert out.face_indices == (2, 3)
    assert out.through is True


def test_cylinder_split_along_its_axis_binds_both_pieces() -> None:
    c, r = (5.0, 0.0), 3.0
    upper = hole_wall(2, c, r, (-4.0, 0.0), 3, TOP)
    lower = hole_wall(3, c, r, (-10.0, -4.0), BOTTOM, 2)
    faces = plate(upper, lower, top_holes=[], bottom_holes=[])
    out = bind_hole(target(c, 6, -10), faces, placement=RigidTransform.identity())
    assert out.status == "bound", out.reason
    assert out.face_indices == (2, 3)


def test_blind_hole_with_a_planar_floor() -> None:
    c, r = (2.0, -9.0), 2.5
    wall = hole_wall(2, c, r, (-6.0, 0.0), 3, TOP)
    floor = plane(3, Vec3(*c, -6), UP, Loop(True, (circle(Vec3(*c, -6), r, 2),)))
    faces = plate(wall, floor, top_holes=[circle(Vec3(*c, 0), r, 2)], bottom_holes=[])
    out = bind_hole(
        target(c, 5, -6, "blind_hole"), faces, placement=RigidTransform.identity()
    )
    assert out.status == "bound", out.reason
    assert out.through is False
    assert out.far_end is not None and out.far_end.kind == "planar_floor"
    assert out.face_indices == (2,)


def test_blind_hole_with_a_drill_point_measured_to_its_tip() -> None:
    c, r, half = (0.0, 0.0), 2.5, 59.0
    rise = r / math.tan(math.radians(half))
    wall = hole_wall(2, c, r, (-6.0, 0.0), 3, TOP)
    cone = Face(
        3,
        "cone",
        30.0,
        False,
        Vec3(1, 0, -6.5),
        Vec3(-0.5, 0, 0.8),
        (Loop(True, (circle(Vec3(*c, -6), r, 2),)),),
        origin=Vec3(*c, -6),
        axis=Vec3(0, 0, -1),
        radius_mm=r,
        half_angle_deg=half,
    )
    faces = plate(wall, cone, top_holes=[], bottom_holes=[])
    out = bind_hole(
        target(c, 5, -6 - rise, "blind_hole"),
        faces,
        placement=RigidTransform.identity(),
    )
    assert out.status == "bound", out.reason
    assert out.far_end is not None and out.far_end.kind == "conical_floor"


def test_counterbore_geometry_is_unsupported_even_if_engine_says_plain() -> None:
    c = (0.0, 0.0)
    small = hole_wall(2, c, 3.0, (-10.0, -4.0), BOTTOM, 4)
    big = hole_wall(3, c, 5.0, (-4.0, 0.0), 4, TOP)
    shoulder = plane(
        4,
        Vec3(4, 0, -4),
        UP,
        Loop(True, (circle(Vec3(*c, -4), 5.0, 3),)),
        Loop(False, (circle(Vec3(*c, -4), 3.0, 2),)),
    )
    faces = plate(small, big, shoulder, top_holes=[], bottom_holes=[])
    plain = HoleTarget(
        feature_id=FeatureId("cb"),
        tag=FeatureTag("tag-cb"),
        feature_type="through_hole",
        axis=UP,
        frame_origin=Vec3(0, 0, 0),
        mouth=Vec3(0, 0, -4),
        diameter_mm=6,
        z_min_mm=-10,
        z_max_mm=-4,
    )
    out = bind_hole(plain, faces, placement=RigidTransform.identity())
    assert out.status == "unsupported"
    assert out.reason == "stepped"
    assert out.faces == ()


def test_engine_counterbore_and_thread_flags_are_unsupported() -> None:
    faces = two_hole_plate()
    cases = (
        (target((-14, -9), 6, -10, counterbore=True), "stepped"),
        (target((-14, -9), 6, -10, threaded=True), "threaded"),
    )
    for flagged, reason in cases:
        out = bind_hole(flagged, faces, placement=RigidTransform.identity())
        assert (out.status, out.reason) == ("unsupported", reason)


def test_near_duplicate_cylinder_is_ambiguous_even_if_one_is_closer() -> None:
    c = (-14.0, -9.0)
    exact = through(2, c, 3.0)
    near = hole_wall(3, (-14.004, -9.0), 3.003, (-10.0, 0.0), BOTTOM, TOP)
    faces = plate(exact, near, top_holes=[], bottom_holes=[])
    out = bind_hole(target(c, 6, -10), faces, placement=RigidTransform.identity())
    assert out.status == "ambiguous"
    assert out.reason == "duplicate_candidates"
    assert out.faces == ()
    assert sorted(m.face_index for m in out.candidates) == [2, 3]


def test_candidate_just_outside_tolerance_is_not_a_candidate() -> None:
    c = (-14.0, -9.0)
    off = hole_wall(2, (-14.02, -9.0), 3.0, (-10.0, 0.0), BOTTOM, TOP)
    faces = plate(off, top_holes=[], bottom_holes=[])
    out = bind_hole(target(c, 6, -10), faces, placement=RigidTransform.identity())
    assert (out.status, out.reason) == ("missing", "no_candidates")


def test_a_floor_where_engine_says_through_is_a_topology_mismatch() -> None:
    c, r = (2.0, -9.0), 2.5
    wall = hole_wall(2, c, r, (-6.0, 0.0), 3, TOP)
    floor = plane(3, Vec3(*c, -6), UP, Loop(True, (circle(Vec3(*c, -6), r, 2),)))
    faces = plate(wall, floor, top_holes=[], bottom_holes=[])
    out = bind_hole(target(c, 5, -6), faces, placement=RigidTransform.identity())
    assert (out.status, out.reason) == ("missing", "topology_mismatch")
    assert out.through is False


def test_wrong_depth_and_bosses_do_not_bind() -> None:
    c = (-14.0, -9.0)
    faces = plate(through(2, c, 3.0), top_holes=[], bottom_holes=[])
    shallow = bind_hole(target(c, 6, -8), faces, placement=RigidTransform.identity())
    assert (shallow.status, shallow.reason) == ("missing", "extent_mismatch")
    boss = plate(
        hole_wall(2, c, 3.0, (-10, 0), BOTTOM, TOP, concave=False),
        top_holes=[],
        bottom_holes=[],
    )
    out = bind_hole(target(c, 6, -10), boss, placement=RigidTransform.identity())
    assert (out.status, out.reason) == ("missing", "no_candidates")


# -- recorded fixture plate (live kit_faces + Engine datasheets) ----------------


def _recorded() -> tuple[FaceSet, list[HoleTarget], dict[str, object]]:
    page = json.loads((FIXTURES / "kit_faces.json").read_text())
    faces = FaceSet(
        page["occurrence_path"],
        page["body_name"],
        page["body_revision"],
        tuple(Face.decode(r, f"faces[{i}]") for i, r in enumerate(page["faces"])),
    )
    sheets = json.loads((FIXTURES / "hole_datasheets.json").read_text())
    targets = [
        HoleTarget(
            feature_id=FeatureId(h["feature_id"]),
            tag=FeatureTag(h["tag"]),
            feature_type=h["feature_type"],
            axis=Vec3.of(h["tool_frame"]["axis"]),
            frame_origin=Vec3.of(h["tool_frame"]["location"]),
            mouth=Vec3.of(h["top_center"]),
            diameter_mm=h["diameter_mm"],
            z_min_mm=h["z_min_mm"],
            z_max_mm=h["z_max_mm"],
            threaded=h["threaded"],
            counterbore=h["is_counterbore"],
        )
        for h in sheets["holes"]
    ]
    return faces, targets, sheets


def test_recorded_plate_binds_every_hole_where_the_recipe_put_it() -> None:
    faces, targets, _ = _recorded()
    out = bind_holes(targets, faces, placement=PLACED)
    assert out.all_bound, out.summary()
    expected = tomllib.loads(EXPECTED.read_text())
    for binding in out:
        (index,) = binding.face_indices
        wall = faces[index]
        origin, axis, radius = wall.origin, wall.axis, wall.radius_mm
        assert origin is not None and axis is not None and radius is not None

        def on_axis(point: Vec3, o: Vec3 = origin, u: Vec3 = axis) -> float:
            rel = point - o
            return (rel - u.scaled(rel.dot(u))).length()

        matches = [
            h
            for h in expected["holes"]
            if abs(radius - h["diameter_mm"] / 2) <= 0.01
            and on_axis(Vec3.of(h["mouth_center_mm"])) <= 0.01
        ]
        assert len(matches) == 1, binding.line()
        assert binding.through is matches[0]["through"]


def test_recorded_drill_action_resolves_to_the_two_through_holes() -> None:
    faces, targets, sheets = _recorded()
    by_tag = {t.tag: t for t in targets}
    actions = sheets["drill_actions"]
    assert isinstance(actions, list)
    drill = next(a for a in actions if len(a["feature_tags"]) == 2)
    out = bind_holes(
        [by_tag[FeatureTag(t)] for t in drill["feature_tags"]],
        faces,
        placement=RigidTransform.identity(),
    )
    assert out.all_bound
    assert sorted(i for b in out for i in b.face_indices) == [13, 14]
