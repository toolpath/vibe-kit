"""Shop inputs for a plan, validated locally and mapped to the SDK request.

``PlacedBox`` is the rectangular stock: ``frame`` (origin, x and z axes) is in
part space in mm, and ``lower``/``upper`` corners are measured in that frame.
It maps to SDK stock mode ``placedBox`` as ``origin -> frame.location``,
``z_axis -> axis`` and ``x_axis -> refDirection``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from camkit.errors import InvalidInput
from camkit.geometry import Frame, Vec3

from .records import LibraryRef

type Material = Literal["Aluminum", "LowCarbonSteel", "StainlessSteel"]
type Workholding = Literal["thinAir", "syntheticVise", "vacuumTable"]

MATERIALS: tuple[Material, ...] = ("Aluminum", "LowCarbonSteel", "StainlessSteel")
WORKHOLDINGS: tuple[Workholding, ...] = ("thinAir", "syntheticVise", "vacuumTable")

# SDK ``PresetMap`` purposes: python name -> wire name.
PRESET_PURPOSES: Mapping[str, str] = {
    "face": "face",
    "wall_finish": "wallFinish",
    "floor_finish": "floorFinish",
    "surface": "surface",
    "hole_finish": "holeFinish",
    "hole_rough": "holeRough",
    "traditional_rough": "traditionalRough",
    "adaptive_rough": "adaptiveRough",
    "face_rough": "faceRough",
    "slot": "slot",
    "drill": "drill",
    "chamfer": "chamfer",
    "keyseat": "keyseat",
    "dovetail": "dovetail",
    "tap": "tap",
    "thread_mill": "threadMill",
}

# Contract limits.
_MAX_STOCK_SIDES_MM = (2032.0, 1270.0, 762.0)
_MAX_SPOILBOARD_MM = 762.0
_MAX_CRIB = 16
_MAX_PRESETS_PER_PURPOSE = 8


def _vec(v: Vec3) -> dict[str, float]:
    # -0.0 -> 0.0, so equal inputs give one request body (one fingerprint).
    return {"x": v.x + 0.0, "y": v.y + 0.0, "z": v.z + 0.0}


@dataclass(frozen=True, slots=True)
class PlacedBox:
    """Rectangular stock placed in part space (mm)."""

    frame: Frame
    lower: Vec3
    upper: Vec3

    def __post_init__(self) -> None:
        for axis, lo, hi in zip("xyz", self.lower, self.upper, strict=True):
            if not lo < hi:
                raise InvalidInput(
                    "invalid_stock",
                    f"stock.lower_mm.{axis} ({lo}) must be below upper ({hi})",
                )
        sides = sorted((h - lo for lo, h in zip(self.lower, self.upper, strict=True)))
        if any(
            s > m for s, m in zip(reversed(sides), _MAX_STOCK_SIDES_MM, strict=True)
        ):
            raise InvalidInput(
                "invalid_stock", "stock sides must fit 2032 x 1270 x 762 mm"
            )

    def to_wire(self) -> dict[str, object]:
        return {
            "mode": "placedBox",
            "frame": {
                "location": _vec(self.frame.origin),
                "axis": _vec(self.frame.z_axis),
                "refDirection": _vec(self.frame.x_axis),
            },
            "lower": _vec(self.lower),
            "upper": _vec(self.upper),
        }


@dataclass(frozen=True, slots=True)
class Machine:
    """Machine limits recorded with the plan."""

    name: str | None = None
    max_rpm: int | None = None
    tool_change_seconds: float | None = None

    def __post_init__(self) -> None:
        if self.name is not None and not 1 <= len(self.name) <= 100:
            raise InvalidInput("invalid_machine", "machine.name must be 1..100 chars")
        if self.max_rpm is not None and (
            isinstance(self.max_rpm, bool) or self.max_rpm <= 0
        ):
            raise InvalidInput(
                "invalid_machine", "machine.max_rpm must be a positive integer"
            )
        t = self.tool_change_seconds
        if t is not None and not (math.isfinite(t) and t >= 0):
            raise InvalidInput(
                "invalid_machine", "machine.tool_change_seconds must be >= 0"
            )

    def to_wire(self) -> dict[str, object]:
        out: dict[str, object] = {}
        if self.name is not None:
            out["name"] = self.name
        if self.max_rpm is not None:
            out["maxRpm"] = self.max_rpm
        if self.tool_change_seconds is not None:
            out["toolChangeSeconds"] = float(self.tool_change_seconds)
        return out


@dataclass(frozen=True, slots=True)
class CribEntry:
    """A library in the crib, with an optional purpose-to-preset map.

    ``presets`` keys are SDK ``PresetMap`` purposes (``drill``, ``hole_finish``,
    ``adaptive_rough``...), each an ordered list of preset names.
    """

    library: LibraryRef
    presets: Mapping[str, Sequence[str]] | None = None

    def __post_init__(self) -> None:
        for purpose, names in (self.presets or {}).items():
            if purpose not in PRESET_PURPOSES:
                raise InvalidInput(
                    "invalid_presets",
                    f"Unknown preset purpose {purpose!r}",
                    choices=[{"purpose": p} for p in PRESET_PURPOSES],
                )
            if isinstance(names, str) or len(names) > _MAX_PRESETS_PER_PURPOSE:
                raise InvalidInput(
                    "invalid_presets",
                    f"presets.{purpose} must be a list of at most 8 names",
                )
            if any(not 1 <= len(n) <= 100 for n in names):
                raise InvalidInput(
                    "invalid_presets", f"presets.{purpose} names must be 1..100 chars"
                )

    def to_wire(self) -> dict[str, object]:
        out: dict[str, object] = {
            "kind": "fusion",
            "toolLibraryId": str(self.library.tool_library_id),
        }
        if self.presets is not None:
            out["presets"] = {
                PRESET_PURPOSES[k]: list(v) for k, v in sorted(self.presets.items())
            }
        return out


@dataclass(frozen=True, slots=True)
class PlanInputs:
    """Material, placed stock, workholding, crib and machine for a plan.

    The kit always sends ``fallbackTools=false``: only crib tools are planned.
    """

    material: Material
    stock: PlacedBox
    workholding: Workholding
    crib: Sequence[CribEntry | LibraryRef]
    machine: Machine = field(default_factory=Machine)
    spoilboard_height_mm: float | None = None

    def __post_init__(self) -> None:
        if self.material not in MATERIALS:
            raise InvalidInput(
                "invalid_material",
                f"Unknown material {self.material!r}",
                choices=[{"material": m} for m in MATERIALS],
            )
        if self.workholding not in WORKHOLDINGS:
            raise InvalidInput(
                "invalid_workholding",
                f"Unknown workholding {self.workholding!r}",
                choices=[{"workholding": w} for w in WORKHOLDINGS],
            )
        h = self.spoilboard_height_mm
        if h is not None:
            if self.workholding != "vacuumTable":
                raise InvalidInput(
                    "spoilboard_without_vacuum_table",
                    "spoilboard_height_mm is only for workholding='vacuumTable'",
                )
            if not (math.isfinite(h) and 0 <= h <= _MAX_SPOILBOARD_MM):
                raise InvalidInput(
                    "invalid_spoilboard", "spoilboard_height_mm must be 0..762"
                )
        if not 1 <= len(self.crib) <= _MAX_CRIB:
            raise InvalidInput("invalid_crib", "crib needs 1..16 tool libraries")

    def crib_entries(self) -> tuple[CribEntry, ...]:
        return tuple(c if isinstance(c, CribEntry) else CribEntry(c) for c in self.crib)

    def to_wire(self) -> dict[str, object]:
        """The ``PartJobRequest`` body without ``planSpec``."""
        out: dict[str, object] = {
            "material": self.material,
            "stock": self.stock.to_wire(),
            "workholding": self.workholding,
            "toolCrib": [c.to_wire() for c in self.crib_entries()],
            "fallbackTools": False,
        }
        machine = self.machine.to_wire()
        if machine:
            out["machine"] = machine
        if self.spoilboard_height_mm is not None:
            out["spoilboardHeight"] = float(self.spoilboard_height_mm)
        return out
