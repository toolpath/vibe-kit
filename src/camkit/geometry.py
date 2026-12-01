"""Small value types for vectors, frames and rigid transforms.

Lengths are millimetres unless a name says otherwise. Directions are unit vectors.
Points and directions transform differently, so every type exposes separate
``point`` and ``direction`` operations.
"""

from __future__ import annotations

import math
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from camkit.errors import InvalidInput

# Orthonormality tolerance for frames and rotations built from measured input.
AXIS_TOLERANCE = 1e-6


@dataclass(frozen=True, slots=True)
class Vec3:
    """A 3D vector or point. Lengths are in mm."""

    x: float
    y: float
    z: float

    def __post_init__(self) -> None:
        if not all(math.isfinite(c) for c in (self.x, self.y, self.z)):
            raise InvalidInput(
                "nonfinite_value", f"Vector has a nonfinite value: {self}"
            )

    @classmethod
    def of(cls, values: Sequence[float], *, field: str = "vector") -> Vec3:
        """Build from a three-number sequence, naming ``field`` in errors."""
        if len(values) != 3:
            raise InvalidInput(
                "invalid_vector", f"{field} needs 3 numbers, got {len(values)}"
            )
        return cls(float(values[0]), float(values[1]), float(values[2]))

    def __iter__(self) -> Iterator[float]:
        yield self.x
        yield self.y
        yield self.z

    def as_tuple(self) -> tuple[float, float, float]:
        return (self.x, self.y, self.z)

    def __add__(self, other: Vec3) -> Vec3:
        return Vec3(self.x + other.x, self.y + other.y, self.z + other.z)

    def __sub__(self, other: Vec3) -> Vec3:
        return Vec3(self.x - other.x, self.y - other.y, self.z - other.z)

    def __neg__(self) -> Vec3:
        return Vec3(-self.x, -self.y, -self.z)

    def scaled(self, factor: float) -> Vec3:
        return Vec3(self.x * factor, self.y * factor, self.z * factor)

    def dot(self, other: Vec3) -> float:
        return self.x * other.x + self.y * other.y + self.z * other.z

    def cross(self, other: Vec3) -> Vec3:
        return Vec3(
            self.y * other.z - self.z * other.y,
            self.z * other.x - self.x * other.z,
            self.x * other.y - self.y * other.x,
        )

    def length(self) -> float:
        return math.sqrt(self.dot(self))

    def distance_to(self, other: Vec3) -> float:
        return (self - other).length()

    def normalized(self) -> Vec3:
        n = self.length()
        if n < 1e-12:
            raise InvalidInput("zero_vector", "Cannot normalize a zero-length vector")
        return self.scaled(1.0 / n)

    def angle_deg_to(self, other: Vec3) -> float:
        """Angle between two directions in degrees (inputs need not be unit)."""
        a, b = self.normalized(), other.normalized()
        # atan2 of |a x b| and a.b stays accurate for nearly parallel vectors.
        return math.degrees(math.atan2(a.cross(b).length(), a.dot(b)))

    def is_unit(self, tolerance: float = AXIS_TOLERANCE) -> bool:
        return abs(self.length() - 1.0) <= tolerance


@dataclass(frozen=True, slots=True)
class RigidTransform:
    """A proper rotation followed by a translation (mm): ``p' = R p + t``.

    ``rows`` holds the 3x3 rotation row by row.
    """

    rows: tuple[Vec3, Vec3, Vec3]
    translation: Vec3

    def __post_init__(self) -> None:
        r0, r1, r2 = self.rows
        for a, b in ((r0, r1), (r0, r2), (r1, r2)):
            if abs(a.dot(b)) > AXIS_TOLERANCE:
                raise InvalidInput(
                    "non_rigid_transform", "Rotation rows are not orthogonal"
                )
        for r in self.rows:
            if not r.is_unit():
                raise InvalidInput(
                    "non_rigid_transform", "Rotation rows are not unit length"
                )
        if r0.cross(r1).dot(r2) < 0:
            raise InvalidInput("non_rigid_transform", "Transform is a reflection")

    @classmethod
    def identity(cls) -> RigidTransform:
        return cls(
            (Vec3(1, 0, 0), Vec3(0, 1, 0), Vec3(0, 0, 1)),
            Vec3(0, 0, 0),
        )

    @classmethod
    def from_matrix4(
        cls, values: Sequence[float], *, length_scale: float = 1.0
    ) -> RigidTransform:
        """Build from a row-major 4x4 matrix (16 numbers).

        ``length_scale`` converts the translation to mm (10.0 for Fusion's cm).
        """
        if len(values) != 16:
            raise InvalidInput(
                "invalid_matrix", f"Matrix needs 16 numbers, got {len(values)}"
            )
        v = [float(x) for x in values]
        if any(
            abs(a - b) > AXIS_TOLERANCE
            for a, b in zip(v[12:16], (0.0, 0.0, 0.0, 1.0), strict=True)
        ):
            raise InvalidInput("non_rigid_transform", "Matrix has a projective row")
        rows = (Vec3(v[0], v[1], v[2]), Vec3(v[4], v[5], v[6]), Vec3(v[8], v[9], v[10]))
        t = Vec3(v[3], v[7], v[11]).scaled(length_scale)
        return cls(rows, t)

    def to_matrix4(self) -> tuple[float, ...]:
        r0, r1, r2 = self.rows
        t = self.translation
        return (
            r0.x, r0.y, r0.z, t.x,
            r1.x, r1.y, r1.z, t.y,
            r2.x, r2.y, r2.z, t.z,
            0.0, 0.0, 0.0, 1.0,
        )  # fmt: skip

    def direction(self, d: Vec3) -> Vec3:
        """Rotate a direction (no translation)."""
        r0, r1, r2 = self.rows
        return Vec3(r0.dot(d), r1.dot(d), r2.dot(d))

    def point(self, p: Vec3) -> Vec3:
        """Rotate and translate a point."""
        return self.direction(p) + self.translation

    def inverse(self) -> RigidTransform:
        r0, r1, r2 = self.rows
        cols = (Vec3(r0.x, r1.x, r2.x), Vec3(r0.y, r1.y, r2.y), Vec3(r0.z, r1.z, r2.z))
        inv = RigidTransform(cols, Vec3(0, 0, 0))
        return RigidTransform(cols, -inv.direction(self.translation))

    def then(self, other: RigidTransform) -> RigidTransform:
        """The transform that applies ``self`` first, then ``other``."""
        cols = (
            other.direction(self.direction(Vec3(1, 0, 0))),
            other.direction(self.direction(Vec3(0, 1, 0))),
            other.direction(self.direction(Vec3(0, 0, 1))),
        )
        rows = (
            Vec3(cols[0].x, cols[1].x, cols[2].x),
            Vec3(cols[0].y, cols[1].y, cols[2].y),
            Vec3(cols[0].z, cols[1].z, cols[2].z),
        )
        return RigidTransform(rows, other.point(self.translation))

    def max_difference(self, other: RigidTransform) -> tuple[float, float]:
        """Largest rotation-entry and translation (mm) differences."""
        rot = max(
            abs(a - b)
            for ra, rb in zip(self.rows, other.rows, strict=True)
            for a, b in zip(ra, rb, strict=True)
        )
        return rot, self.translation.distance_to(other.translation)


@dataclass(frozen=True, slots=True)
class Frame:
    """A right-handed frame: origin (mm), positive X and positive Z axes.

    Y is derived as ``Z x X``. Local coordinates map to the parent space with
    ``to_parent_point``.
    """

    origin: Vec3
    x_axis: Vec3
    z_axis: Vec3

    def __post_init__(self) -> None:
        if not self.x_axis.is_unit():
            raise InvalidInput("non_unit_axis", "Frame x_axis is not a unit vector")
        if not self.z_axis.is_unit():
            raise InvalidInput("non_unit_axis", "Frame z_axis is not a unit vector")
        if abs(self.x_axis.dot(self.z_axis)) > AXIS_TOLERANCE:
            raise InvalidInput(
                "nonorthogonal_axes", "Frame x_axis and z_axis are not orthogonal"
            )

    @property
    def y_axis(self) -> Vec3:
        return self.z_axis.cross(self.x_axis)

    @classmethod
    def world(cls) -> Frame:
        return cls(Vec3(0, 0, 0), Vec3(1, 0, 0), Vec3(0, 0, 1))

    def to_parent(self) -> RigidTransform:
        """Transform from frame-local coordinates to the parent space."""
        x, y, z = self.x_axis, self.y_axis, self.z_axis
        rows = (Vec3(x.x, y.x, z.x), Vec3(x.y, y.y, z.y), Vec3(x.z, y.z, z.z))
        return RigidTransform(rows, self.origin)

    def to_parent_point(self, p: Vec3) -> Vec3:
        return self.to_parent().point(p)

    def to_local_point(self, p: Vec3) -> Vec3:
        d = p - self.origin
        return Vec3(d.dot(self.x_axis), d.dot(self.y_axis), d.dot(self.z_axis))

    def to_parent_direction(self, d: Vec3) -> Vec3:
        return self.to_parent().direction(d)

    def to_local_direction(self, d: Vec3) -> Vec3:
        return Vec3(d.dot(self.x_axis), d.dot(self.y_axis), d.dot(self.z_axis))

    def transformed(self, t: RigidTransform) -> Frame:
        """This frame expressed in the space ``t`` maps into."""
        return Frame(
            t.point(self.origin), t.direction(self.x_axis), t.direction(self.z_axis)
        )
