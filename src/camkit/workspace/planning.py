"""Map resolved shop inputs and a crib library to the Engine's ``PlanInputs``."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from camkit.engine import CribEntry, LibraryRef, Machine, PlacedBox, PlanInputs
from camkit.engine import inputs as engine_inputs
from camkit.errors import InvalidInput
from camkit.fusion import Fusion, ToolLibrary

from . import shop as shop_module
from .shop import LibraryKind, LibrarySource

MAX_LIBRARY_NAME = 100

# Shop files use SDK wire names for preset purposes; the Engine adapter takes
# Python names. Both tables come from the same SDK ``PresetMap``.
_PURPOSE_BY_WIRE: Mapping[str, str] = {
    wire: name for name, wire in engine_inputs.PRESET_PURPOSES.items()
}


def material(value: shop_module.Material) -> engine_inputs.Material:
    for m in engine_inputs.MATERIALS:
        if m == value.value:
            return m
    raise InvalidInput("invalid_material", f"Unknown material {value.value!r}")


def workholding(value: shop_module.Workholding) -> engine_inputs.Workholding:
    for w in engine_inputs.WORKHOLDINGS:
        if w == value.value:
            return w
    raise InvalidInput("invalid_workholding", f"Unknown workholding {value.value!r}")


def placed_box(stock: shop_module.PlacedStock) -> PlacedBox:
    """``origin_mm -> frame.location``, ``z_axis -> axis``, ``x_axis -> refDirection``."""
    return PlacedBox(frame=stock.frame, lower=stock.lower_mm, upper=stock.upper_mm)


def machine(limits: shop_module.MachineLimits | None) -> Machine:
    if limits is None:
        return Machine()
    return Machine(
        name=limits.name,
        max_rpm=limits.max_rpm,
        tool_change_seconds=limits.tool_change_seconds,
    )


def presets(
    library: LibrarySource | None,
) -> Mapping[str, Sequence[str]] | None:
    if library is None or not library.presets:
        return None
    out: dict[str, Sequence[str]] = {}
    for wire, names in library.presets.items():
        name = _PURPOSE_BY_WIRE.get(wire)
        if name is None:
            raise InvalidInput(
                "invalid_presets", f"library.presets.{wire} is not an SDK purpose"
            )
        out[name] = tuple(names)
    return out


def library_name(library: ToolLibrary) -> str:
    if library.source == "document":
        return "fusion-document-library.json"
    return "fusion-library.json"


def library_bytes(source: LibrarySource, fusion: Fusion | None) -> tuple[bytes, str]:
    """The crib library's exact JSON bytes and an upload name for ``source``."""
    if source.kind is LibraryKind.FILE:
        path = source.path
        if path is None:  # pragma: no cover - the shop parser requires it
            raise InvalidInput("missing_shop_inputs", "library.path is not set")
        try:
            data = Path(path).read_bytes()
        except OSError as e:
            raise InvalidInput(
                "library_unreadable", f"Cannot read tool library {path}: {e.strerror}"
            ) from e
        return data, (Path(path).name or "library.json")[:MAX_LIBRARY_NAME]
    if fusion is None:
        raise InvalidInput(
            "fusion_required", f"library.source = {source.kind.value!r} needs Fusion"
        )
    if source.kind is LibraryKind.FUSION_LIBRARY:
        if source.url is None:  # pragma: no cover - the shop parser requires it
            raise InvalidInput("missing_shop_inputs", "library.url is not set")
        lib = fusion.library_tools(source.url)
    else:
        lib = fusion.document_tools()
    if not lib.tools:
        raise InvalidInput(
            "empty_tool_library",
            f"The {lib.source} tool library has no tools. Add tools in Fusion or "
            "select a shop library in shop.toml ([library] source/url/path).",
        )
    return lib.json_bytes, library_name(lib)


def plan_inputs(
    effective: shop_module.EffectiveShop, library: LibraryRef
) -> PlanInputs:
    """Build ``PlanInputs`` from resolved shop inputs (each must be present)."""
    if (
        effective.material is None
        or effective.stock is None
        or effective.workholding is None
    ):
        raise InvalidInput(
            "missing_shop_inputs", "material, stock and workholding are required"
        )
    spoilboard = effective.spoilboard_height_mm
    return PlanInputs(
        material=material(effective.material.value),
        stock=placed_box(effective.stock.value),
        workholding=workholding(effective.workholding.value),
        crib=[
            CribEntry(
                library,
                presets=presets(
                    None if effective.library is None else effective.library.value
                ),
            )
        ],
        machine=machine(None if effective.machine is None else effective.machine.value),
        spoilboard_height_mm=None if spoilboard is None else spoilboard.value,
    )


__all__ = [
    "library_bytes",
    "library_name",
    "machine",
    "material",
    "placed_box",
    "plan_inputs",
    "presets",
    "workholding",
]
