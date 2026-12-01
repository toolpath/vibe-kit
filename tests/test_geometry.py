import math

import pytest

from camkit.errors import InvalidInput
from camkit.geometry import Frame, RigidTransform, Vec3

# Unit axes with integer components over 3: x . z == 0, y = z x x = (1, -2, 2) / 3.
TILTED_X = Vec3(2 / 3, 2 / 3, 1 / 3)
TILTED_Z = Vec3(2 / 3, -1 / 3, -2 / 3)
TILTED = Frame(Vec3(10.0, -20.0, 30.0), TILTED_X, TILTED_Z)


def close(a: Vec3, b: Vec3, tol: float = 1e-9) -> bool:
    return a.distance_to(b) <= tol


def test_vec3_arithmetic() -> None:
    a, b = Vec3(1, 2, 3), Vec3(4, -5, 6)
    assert a + b == Vec3(5, -3, 9)
    assert a - b == Vec3(-3, 7, -3)
    assert -a == Vec3(-1, -2, -3)
    assert a.scaled(2) == Vec3(2, 4, 6)
    assert a.dot(b) == 12
    assert a.cross(b) == Vec3(27, 6, -13)
    assert tuple(a) == a.as_tuple() == (1, 2, 3)
    assert Vec3(3, 4, 0).length() == 5
    assert Vec3(1, 1, 1).distance_to(Vec3(1, 1, 4)) == 3


def test_vec3_cross_is_perpendicular_and_anticommutative() -> None:
    a, b = Vec3(1, 2, 3), Vec3(-2, 0.5, 4)
    c = a.cross(b)
    assert c.dot(a) == pytest.approx(0)
    assert c.dot(b) == pytest.approx(0)
    assert close(c, -b.cross(a))


def test_vec3_normalized() -> None:
    n = Vec3(0, 3, 4).normalized()
    assert close(n, Vec3(0, 0.6, 0.8))
    assert n.is_unit()
    assert not Vec3(0, 3, 4).is_unit()


def test_vec3_zero_vector_cannot_be_normalized() -> None:
    with pytest.raises(InvalidInput) as e:
        Vec3(0, 0, 0).normalized()
    assert e.value.code == "zero_vector"


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_vec3_rejects_nonfinite(bad: float) -> None:
    with pytest.raises(InvalidInput) as e:
        Vec3(0, bad, 0)
    assert e.value.code == "nonfinite_value"


def test_vec3_of() -> None:
    assert Vec3.of([1, 2, 3]) == Vec3(1.0, 2.0, 3.0)
    with pytest.raises(InvalidInput, match=r"origin needs 3 numbers, got 2"):
        Vec3.of([1, 2], field="origin")


def test_angle_between_basic_directions() -> None:
    x, y = Vec3(1, 0, 0), Vec3(0, 1, 0)
    assert x.angle_deg_to(y) == pytest.approx(90)
    assert x.angle_deg_to(x.scaled(7)) == 0
    assert x.angle_deg_to(-x) == pytest.approx(180)
    assert Vec3(1, 1, 0).angle_deg_to(x) == pytest.approx(45)


@pytest.mark.parametrize("radians", [1e-3, 1e-6, 1e-9, 1e-12])
def test_angle_is_precise_for_near_parallel_vectors(radians: float) -> None:
    # acos(dot) would return 0 for these: 1 - dot is below double precision.
    a = Vec3(1, 0, 0)
    b = Vec3(math.cos(radians), math.sin(radians), 0)
    assert a.angle_deg_to(b) == pytest.approx(math.degrees(radians), rel=1e-6)


def test_angle_is_precise_for_near_antiparallel_vectors() -> None:
    radians = 1e-9
    b = Vec3(-math.cos(radians), math.sin(radians), 0)
    assert Vec3(1, 0, 0).angle_deg_to(b) == pytest.approx(
        180 - math.degrees(radians), abs=1e-9
    )


def test_identity_transform() -> None:
    p = Vec3(1, 2, 3)
    t = RigidTransform.identity()
    assert t.point(p) == p
    assert t.direction(p) == p


def test_from_matrix4_scales_translation_only() -> None:
    # Fusion matrices are in cm; rotation entries are dimensionless.
    values = [
        0, -1, 0, 1.5,
        1, 0, 0, -2.0,
        0, 0, 1, 0.25,
        0, 0, 0, 1,
    ]  # fmt: skip
    t = RigidTransform.from_matrix4(values, length_scale=10.0)
    assert t.translation == Vec3(15.0, -20.0, 2.5)
    assert t.rows == (Vec3(0, -1, 0), Vec3(1, 0, 0), Vec3(0, 0, 1))
    assert close(t.point(Vec3(1, 0, 0)), Vec3(15.0, -19.0, 2.5))
    assert close(t.direction(Vec3(1, 0, 0)), Vec3(0, 1, 0))


def test_matrix4_round_trip() -> None:
    t = TILTED.to_parent()
    again = RigidTransform.from_matrix4(t.to_matrix4())
    assert t.max_difference(again) == (0.0, 0.0)


def test_from_matrix4_rejects_wrong_length_and_projective_row() -> None:
    with pytest.raises(InvalidInput) as e:
        RigidTransform.from_matrix4([1.0] * 12)
    assert e.value.code == "invalid_matrix"
    bad = list(RigidTransform.identity().to_matrix4())
    bad[15] = 2.0
    with pytest.raises(InvalidInput) as e:
        RigidTransform.from_matrix4(bad)
    assert e.value.code == "non_rigid_transform"


def test_rejects_reflection() -> None:
    with pytest.raises(InvalidInput, match="reflection"):
        RigidTransform((Vec3(-1, 0, 0), Vec3(0, 1, 0), Vec3(0, 0, 1)), Vec3(0, 0, 0))


def test_rejects_nonorthogonal_rows() -> None:
    s = math.sqrt(0.5)
    with pytest.raises(InvalidInput, match="not orthogonal"):
        RigidTransform((Vec3(1, 0, 0), Vec3(s, s, 0), Vec3(0, 0, 1)), Vec3(0, 0, 0))


def test_rejects_non_unit_rows() -> None:
    with pytest.raises(InvalidInput, match="not unit length"):
        RigidTransform((Vec3(2, 0, 0), Vec3(0, 1, 0), Vec3(0, 0, 1)), Vec3(0, 0, 0))


def test_inverse_round_trip() -> None:
    t = TILTED.to_parent()
    p = Vec3(3.0, -4.0, 5.5)
    assert close(t.inverse().point(t.point(p)), p)
    assert close(t.point(t.inverse().point(p)), p)
    assert close(t.inverse().direction(t.direction(p)), p)
    rot, trans = t.then(t.inverse()).max_difference(RigidTransform.identity())
    assert rot < 1e-12
    assert trans < 1e-9


def test_then_applies_self_first() -> None:
    a = TILTED.to_parent()
    b = Frame(Vec3(-5, 7, 1), Vec3(0, 1, 0), Vec3(1, 0, 0)).to_parent()
    p = Vec3(1.0, 2.0, 3.0)
    assert close(a.then(b).point(p), b.point(a.point(p)))
    assert close(a.then(b).direction(p), b.direction(a.direction(p)))
    # Order matters.
    assert not close(a.then(b).point(p), b.then(a).point(p))


def test_frame_y_axis_is_z_cross_x() -> None:
    assert close(TILTED.y_axis, TILTED_Z.cross(TILTED_X))
    assert close(TILTED.y_axis, Vec3(1 / 3, -2 / 3, 2 / 3))
    assert close(Frame.world().y_axis, Vec3(0, 1, 0))
    # Right-handed: x x y == z.
    assert close(TILTED_X.cross(TILTED.y_axis), TILTED_Z)


def test_frame_local_parent_round_trip() -> None:
    p = Vec3(7.0, -3.0, 12.5)
    assert close(TILTED.to_local_point(TILTED.to_parent_point(p)), p)
    assert close(TILTED.to_parent_point(TILTED.to_local_point(p)), p)
    d = Vec3(1.0, 2.0, 3.0)
    assert close(TILTED.to_local_direction(TILTED.to_parent_direction(d)), d)
    assert close(TILTED.to_parent_direction(TILTED.to_local_direction(d)), d)


def test_frame_maps_its_own_axes() -> None:
    assert close(TILTED.to_parent_point(Vec3(0, 0, 0)), TILTED.origin)
    assert close(TILTED.to_parent_direction(Vec3(1, 0, 0)), TILTED_X)
    assert close(TILTED.to_parent_direction(Vec3(0, 1, 0)), TILTED.y_axis)
    assert close(TILTED.to_parent_direction(Vec3(0, 0, 1)), TILTED_Z)
    assert close(
        TILTED.to_parent_point(Vec3(0, 0, 2)), TILTED.origin + TILTED_Z.scaled(2)
    )


def test_frame_directions_ignore_origin_but_points_do_not() -> None:
    assert close(TILTED.to_local_point(TILTED.origin), Vec3(0, 0, 0))
    assert close(TILTED.to_local_direction(TILTED_X), Vec3(1, 0, 0))


def test_frame_transformed_matches_pointwise_mapping() -> None:
    t = Frame(Vec3(1, 2, 3), Vec3(0, 1, 0), Vec3(1, 0, 0)).to_parent()
    moved = TILTED.transformed(t)
    p = Vec3(2.0, 3.0, 4.0)
    assert close(moved.to_parent_point(p), t.point(TILTED.to_parent_point(p)))
    assert close(moved.y_axis, t.direction(TILTED.y_axis))


@pytest.mark.parametrize(
    ("x", "z", "code"),
    [
        (Vec3(2, 0, 0), Vec3(0, 0, 1), "non_unit_axis"),
        (Vec3(1, 0, 0), Vec3(0, 0, 0.5), "non_unit_axis"),
        (Vec3(1, 0, 0), Vec3(1, 0, 0), "nonorthogonal_axes"),
    ],
)
def test_frame_rejects_bad_axes(x: Vec3, z: Vec3, code: str) -> None:
    with pytest.raises(InvalidInput) as e:
        Frame(Vec3(0, 0, 0), x, z)
    assert e.value.code == code
