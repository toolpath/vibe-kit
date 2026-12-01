"""Shop inputs: a strict, versioned TOML schema and priority resolution.

``shop.toml`` holds the physical and process inputs a plan needs. Parsing
collects every problem and raises one ``InvalidInput`` (code
``invalid_shop_inputs``) whose message lists each ``path: problem``.
``resolve`` merges explicit arguments, the job file and measurements taken from
a Fusion setup, and keeps the source of every effective value.

Lengths are mm. Stock axes and origin are in part space, stock bounds are in the
stock frame, and the setup frame is in Fusion world space.
"""

from __future__ import annotations

import math
import os
import tomllib
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from camkit.errors import InvalidInput
from camkit.geometry import Frame, RigidTransform, Vec3

SCHEMA_VERSION = 1
INVALID_CODE = "invalid_shop_inputs"

type Source = Literal["argument", "shop.toml", "fusion_setup"]
type Purpose = Literal["analysis", "plan", "constrained_plan", "apply"]

PURPOSES: tuple[Purpose, ...] = ("analysis", "plan", "constrained_plan", "apply")

# SDK ``PresetMap`` wire names (toolpath.generated.models.preset_map).
PRESET_PURPOSES: tuple[str, ...] = (
    "face",
    "wallFinish",
    "floorFinish",
    "surface",
    "holeFinish",
    "holeRough",
    "traditionalRough",
    "adaptiveRough",
    "faceRough",
    "slot",
    "drill",
    "chamfer",
    "keyseat",
    "dovetail",
    "tap",
    "threadMill",
)
MAX_PRESET_NAMES = 8
MAX_PRESET_NAME_LENGTH = 100
MAX_MACHINE_NAME_LENGTH = 100


class Material(StrEnum):
    ALUMINUM = "Aluminum"
    LOW_CARBON_STEEL = "LowCarbonSteel"
    STAINLESS_STEEL = "StainlessSteel"


class Workholding(StrEnum):
    """Engine workholding assumptions. They say nothing about the real fixture."""

    THIN_AIR = "thinAir"
    SYNTHETIC_VISE = "syntheticVise"
    VACUUM_TABLE = "vacuumTable"


class LibraryKind(StrEnum):
    DOCUMENT = "document"
    FUSION_LIBRARY = "fusion_library"
    FILE = "file"


@dataclass(frozen=True, slots=True)
class PlacedStock:
    """Rectangular stock. ``frame`` is in part space, the bounds in the frame."""

    frame: Frame
    lower_mm: Vec3
    upper_mm: Vec3


@dataclass(frozen=True, slots=True)
class LibrarySource:
    """Where the tool crib comes from. ``presets`` uses SDK wire names."""

    kind: LibraryKind
    url: str | None = None
    path: Path | None = None
    presets: Mapping[str, tuple[str, ...]] = field(
        default_factory=lambda: MappingProxyType({})
    )


@dataclass(frozen=True, slots=True)
class MachineLimits:
    name: str | None = None
    max_rpm: int | None = None
    tool_change_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class SourceScope:
    """Provenance written by capture: what the measured inputs refer to."""

    occurrence_path: str
    body_revision: str
    placement: RigidTransform


@dataclass(frozen=True, slots=True)
class ShopInputs:
    """The contents of one ``shop.toml``. Every input is optional."""

    material: Material | None = None
    workholding: Workholding | None = None
    spoilboard_height_mm: float | None = None
    stock: PlacedStock | None = None
    frame: Frame | None = None
    library: LibrarySource | None = None
    machine: MachineLimits | None = None
    source: SourceScope | None = None
    path: Path | None = None


# --------------------------------------------------------------------------
# Parsing


class _Errors:
    def __init__(self) -> None:
        self.items: list[tuple[str, str]] = []

    def add(self, path: str, problem: str) -> None:
        self.items.append((path, problem))


def _join(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


def _table(
    value: object, path: str, allowed: Collection[str], errs: _Errors
) -> dict[str, object] | None:
    if not isinstance(value, dict):
        errs.add(path or "$", "expected a table")
        return None
    out: dict[str, object] = {}
    for k, v in value.items():
        key = str(k)
        if key not in allowed:
            errs.add(_join(path, key), "unknown key")
        else:
            out[key] = v
    return out


def _number(value: object, path: str, errs: _Errors) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        errs.add(path, "expected a number")
        return None
    try:
        f = float(value)
    except OverflowError:
        errs.add(path, "number is too large")
        return None
    if not math.isfinite(f):
        errs.add(path, "must be a finite number")
        return None
    return f


def _integer(value: object, path: str, errs: _Errors) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        errs.add(path, "expected an integer")
        return None
    return value


def _string(
    value: object,
    path: str,
    errs: _Errors,
    *,
    max_length: int | None = None,
    allow_empty: bool = False,
) -> str | None:
    if not isinstance(value, str):
        errs.add(path, "expected a string")
        return None
    if not value and not allow_empty:
        errs.add(path, "must not be empty")
        return None
    if max_length is not None and len(value) > max_length:
        errs.add(path, f"must be at most {max_length} characters (got {len(value)})")
        return None
    return value


def _choice[E: StrEnum](
    value: object, path: str, errs: _Errors, enum: type[E]
) -> E | None:
    options = [m.value for m in enum]
    if not isinstance(value, str) or value not in options:
        errs.add(path, f"must be one of {', '.join(options)}")
        return None
    return enum(value)


def _vec3(value: object, path: str, errs: _Errors) -> Vec3 | None:
    if not isinstance(value, list):
        errs.add(path, "expected an array of 3 numbers")
        return None
    if len(value) != 3:
        errs.add(path, f"expected 3 numbers, got {len(value)}")
        return None
    parts = [_number(v, f"{path}[{i}]", errs) for i, v in enumerate(value)]
    if parts[0] is None or parts[1] is None or parts[2] is None:
        return None
    return Vec3(parts[0], parts[1], parts[2])


def _required(
    table: Mapping[str, object], key: str, path: str, errs: _Errors
) -> object | None:
    """The value for ``key``, or None (TOML has no null) after recording it."""
    if key not in table:
        errs.add(_join(path, key), "required")
        return None
    return table[key]


def _parse_frame(table: Mapping[str, object], path: str, errs: _Errors) -> Frame | None:
    origin_raw = _required(table, "origin_mm", path, errs)
    x_raw = _required(table, "x_axis", path, errs)
    z_raw = _required(table, "z_axis", path, errs)
    origin = (
        None if origin_raw is None else _vec3(origin_raw, f"{path}.origin_mm", errs)
    )
    x = None if x_raw is None else _vec3(x_raw, f"{path}.x_axis", errs)
    z = None if z_raw is None else _vec3(z_raw, f"{path}.z_axis", errs)
    if origin is None or x is None or z is None:
        return None
    try:
        return Frame(origin, x, z)
    except InvalidInput as e:
        if not x.is_unit():
            where = f"{path}.x_axis"
        elif not z.is_unit():
            where = f"{path}.z_axis"
        else:
            where = path
        errs.add(where, e.message)
        return None


_FRAME_KEYS = ("origin_mm", "x_axis", "z_axis")


def _parse_stock(value: object, errs: _Errors) -> PlacedStock | None:
    t = _table(value, "stock", (*_FRAME_KEYS, "lower_mm", "upper_mm"), errs)
    if t is None:
        return None
    frame = _parse_frame(t, "stock", errs)
    lo_raw = _required(t, "lower_mm", "stock", errs)
    up_raw = _required(t, "upper_mm", "stock", errs)
    lower = None if lo_raw is None else _vec3(lo_raw, "stock.lower_mm", errs)
    upper = None if up_raw is None else _vec3(up_raw, "stock.upper_mm", errs)
    if lower is None or upper is None:
        return None
    ok = frame is not None
    for i, (lo, up) in enumerate(zip(lower, upper, strict=True)):
        if up <= lo:
            kind = "reversed" if up < lo else "zero-thickness"
            errs.add(
                f"stock.upper_mm[{i}]",
                f"{kind} bounds: must be greater than lower_mm[{i}] ({lo:g})",
            )
            ok = False
    return PlacedStock(frame, lower, upper) if ok and frame is not None else None


def _parse_presets(
    value: object, errs: _Errors
) -> Mapping[str, tuple[str, ...]] | None:
    path = "library.presets"
    t = _table(value, path, PRESET_PURPOSES, errs)
    if t is None:
        return None
    out: dict[str, tuple[str, ...]] = {}
    ok = True
    for purpose in PRESET_PURPOSES:
        if purpose not in t:
            continue
        p = f"{path}.{purpose}"
        names = t[purpose]
        if not isinstance(names, list):
            errs.add(p, "expected an array of preset names")
            ok = False
            continue
        if not 1 <= len(names) <= MAX_PRESET_NAMES:
            errs.add(p, f"must list 1 to {MAX_PRESET_NAMES} names (got {len(names)})")
            ok = False
            continue
        parsed = [
            _string(n, f"{p}[{i}]", errs, max_length=MAX_PRESET_NAME_LENGTH)
            for i, n in enumerate(names)
        ]
        good = [n for n in parsed if n is not None]
        if len(good) != len(parsed):
            ok = False
            continue
        out[purpose] = tuple(good)
    return MappingProxyType(out) if ok else None


def _parse_library(
    value: object, base: Path | None, errs: _Errors
) -> LibrarySource | None:
    t = _table(value, "library", ("source", "url", "path", "presets"), errs)
    if t is None:
        return None
    raw_kind = _required(t, "source", "library", errs)
    kind = (
        None
        if raw_kind is None
        else _choice(raw_kind, "library.source", errs, LibraryKind)
    )
    url = path = None
    ok = kind is not None
    if kind is not None:
        for key, needed in (
            ("url", LibraryKind.FUSION_LIBRARY),
            ("path", LibraryKind.FILE),
        ):
            if key in t and kind is not needed:
                errs.add(f"library.{key}", f'not allowed with source = "{kind.value}"')
                ok = False
            elif key not in t and kind is needed:
                errs.add(f"library.{key}", f'required with source = "{kind.value}"')
                ok = False
        if "url" in t and kind is LibraryKind.FUSION_LIBRARY:
            url = _string(t["url"], "library.url", errs)
            ok = ok and url is not None
        if "path" in t and kind is LibraryKind.FILE:
            text = _string(t["path"], "library.path", errs)
            ok = ok and text is not None
            if text is not None:
                p = Path(text)
                if base is not None and not p.is_absolute():
                    p = Path(os.path.normpath(base / p))
                path = p
    presets: Mapping[str, tuple[str, ...]] | None = MappingProxyType({})
    if "presets" in t:
        presets = _parse_presets(t["presets"], errs)
        ok = ok and presets is not None
    if not ok or kind is None or presets is None:
        return None
    return LibrarySource(kind, url, path, presets)


def _parse_machine(value: object, errs: _Errors) -> MachineLimits | None:
    t = _table(value, "machine", ("name", "max_rpm", "tool_change_seconds"), errs)
    if t is None:
        return None
    before = len(errs.items)
    name = rpm = change = None
    if "name" in t:
        name = _string(
            t["name"], "machine.name", errs, max_length=MAX_MACHINE_NAME_LENGTH
        )
    if "max_rpm" in t:
        rpm = _integer(t["max_rpm"], "machine.max_rpm", errs)
        if rpm is not None and rpm <= 0:
            errs.add("machine.max_rpm", "must be positive")
    if "tool_change_seconds" in t:
        change = _number(t["tool_change_seconds"], "machine.tool_change_seconds", errs)
        if change is not None and change < 0:
            errs.add("machine.tool_change_seconds", "must not be negative")
    return None if len(errs.items) > before else MachineLimits(name, rpm, change)


def _parse_source(value: object, errs: _Errors) -> SourceScope | None:
    t = _table(value, "source", ("occurrence_path", "body_revision", "placement"), errs)
    if t is None:
        return None
    occ_raw = _required(t, "occurrence_path", "source", errs)
    rev_raw = _required(t, "body_revision", "source", errs)
    plc_raw = _required(t, "placement", "source", errs)
    occ = (  # "" is the root body
        None
        if occ_raw is None
        else _string(occ_raw, "source.occurrence_path", errs, allow_empty=True)
    )
    rev = None if rev_raw is None else _string(rev_raw, "source.body_revision", errs)
    placement = None
    if plc_raw is not None:
        if not isinstance(plc_raw, list) or len(plc_raw) != 16:
            errs.add("source.placement", "expected 16 numbers (row-major 4x4, mm)")
        else:
            nums = [
                _number(v, f"source.placement[{i}]", errs)
                for i, v in enumerate(plc_raw)
            ]
            good = [n for n in nums if n is not None]
            if len(good) == 16:
                try:
                    placement = RigidTransform.from_matrix4(good)
                except InvalidInput as e:
                    errs.add("source.placement", e.message)
    if occ is None or rev is None or placement is None:
        return None
    return SourceScope(occ, rev, placement)


_TOP_KEYS = (
    "schema_version",
    "material",
    "workholding",
    "spoilboard_height_mm",
    "stock",
    "frame",
    "library",
    "machine",
    "source",
)


def _fail(errs: _Errors, origin: Path | None) -> InvalidInput:
    where = f" in {origin}" if origin is not None else ""
    n = len(errs.items)
    lines = "\n".join(f"  {p}: {m}" for p, m in errs.items)
    return InvalidInput(
        INVALID_CODE,
        f"Invalid shop inputs{where} ({n} error{'s' if n != 1 else ''}):\n{lines}",
        details={"errors": n},
    )


def loads(text: str, *, path: Path | None = None) -> ShopInputs:
    """Parse and validate TOML text. ``path`` is the shop file, if there is one.

    A relative ``library.path`` resolves against the shop file's directory.
    """
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        errs = _Errors()
        errs.add("$", f"invalid TOML ({e})")
        raise _fail(errs, path) from e
    errs = _Errors()
    base = path.absolute().parent if path is not None else None
    # The version decides what the rest of the file means, so check it first.
    version = raw.get("schema_version")
    if "schema_version" not in raw:
        errs.add("schema_version", f"required (must be {SCHEMA_VERSION})")
        raise _fail(errs, path)
    if (
        not isinstance(version, int)
        or isinstance(version, bool)
        or version != SCHEMA_VERSION
    ):
        errs.add("schema_version", f"unsupported, must be {SCHEMA_VERSION}")
        raise _fail(errs, path)
    top = _table(raw, "", _TOP_KEYS, errs)
    assert top is not None  # tomllib always returns a table

    material = workholding = spoilboard = None
    if "material" in top:
        material = _choice(top["material"], "material", errs, Material)
    if "workholding" in top:
        workholding = _choice(top["workholding"], "workholding", errs, Workholding)
    if "spoilboard_height_mm" in top:
        spoilboard = _number(top["spoilboard_height_mm"], "spoilboard_height_mm", errs)
        if spoilboard is not None and spoilboard < 0:
            errs.add("spoilboard_height_mm", "must not be negative")
        if "workholding" in top and workholding is not Workholding.VACUUM_TABLE:
            errs.add(
                "spoilboard_height_mm", "allowed only with workholding = vacuumTable"
            )
        elif "workholding" not in top:
            errs.add("spoilboard_height_mm", "requires workholding = vacuumTable")

    stock = _parse_stock(top["stock"], errs) if "stock" in top else None
    frame = None
    if "frame" in top:
        ft = _table(top["frame"], "frame", _FRAME_KEYS, errs)
        frame = None if ft is None else _parse_frame(ft, "frame", errs)
    library = _parse_library(top["library"], base, errs) if "library" in top else None
    machine = _parse_machine(top["machine"], errs) if "machine" in top else None
    source = _parse_source(top["source"], errs) if "source" in top else None

    if errs.items:
        raise _fail(errs, path)
    return ShopInputs(
        material=material,
        workholding=workholding,
        spoilboard_height_mm=spoilboard,
        stock=stock,
        frame=frame,
        library=library,
        machine=machine,
        source=source,
        path=path,
    )


def load(path: Path) -> ShopInputs:
    """Read and validate a shop file. Nothing is loaded implicitly."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise InvalidInput(
            "shop_inputs_unreadable", f"Cannot read shop inputs {path}: {e}"
        ) from e
    return loads(text, path=path)


# --------------------------------------------------------------------------
# Writing


def _quote(s: str) -> str:
    out = ['"']
    for ch in s:
        o = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch in _ESCAPES:
            out.append(_ESCAPES[ch])
        elif o < 0x20 or o == 0x7F:
            out.append(f"\\u{o:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


_ESCAPES = {"\b": "\\b", "\t": "\\t", "\n": "\\n", "\f": "\\f", "\r": "\\r"}


def _num(f: float) -> str:
    if f.is_integer() and abs(f) < 1e15:
        return str(int(f))
    return repr(f)


def _vec(v: Vec3) -> str:
    return "[" + ", ".join(_num(c) for c in v) + "]"


def _frame_lines(f: Frame) -> list[str]:
    return [
        f"origin_mm = {_vec(f.origin)}",
        f"x_axis = {_vec(f.x_axis)}",
        f"z_axis = {_vec(f.z_axis)}",
    ]


def dumps(shop: ShopInputs) -> str:
    """TOML text that ``loads`` reads back to an equal ``ShopInputs``.

    A library file path inside the shop file's directory is written relative to it.
    """
    lines = [f"schema_version = {SCHEMA_VERSION}"]
    if shop.material is not None:
        lines.append(f"material = {_quote(shop.material.value)}")
    if shop.workholding is not None:
        lines.append(f"workholding = {_quote(shop.workholding.value)}")
    if shop.spoilboard_height_mm is not None:
        lines.append(f"spoilboard_height_mm = {_num(shop.spoilboard_height_mm)}")
    if shop.stock is not None:
        s = shop.stock
        lines += ["", "[stock]", *_frame_lines(s.frame)]
        lines += [f"lower_mm = {_vec(s.lower_mm)}", f"upper_mm = {_vec(s.upper_mm)}"]
    if shop.frame is not None:
        lines += ["", "[frame]", *_frame_lines(shop.frame)]
    if shop.library is not None:
        lib = shop.library
        lines += ["", "[library]", f"source = {_quote(lib.kind.value)}"]
        if lib.url is not None:
            lines.append(f"url = {_quote(lib.url)}")
        if lib.path is not None:
            lines.append(f"path = {_quote(_relative(lib.path, shop.path).as_posix())}")
        if lib.presets:
            lines += ["", "[library.presets]"]
            for purpose in PRESET_PURPOSES:
                if purpose in lib.presets:
                    names = ", ".join(_quote(n) for n in lib.presets[purpose])
                    lines.append(f"{purpose} = [{names}]")
    if shop.machine is not None:
        m = shop.machine
        lines += ["", "[machine]"]
        if m.name is not None:
            lines.append(f"name = {_quote(m.name)}")
        if m.max_rpm is not None:
            lines.append(f"max_rpm = {m.max_rpm}")
        if m.tool_change_seconds is not None:
            lines.append(f"tool_change_seconds = {_num(m.tool_change_seconds)}")
    if shop.source is not None:
        src = shop.source
        matrix = ", ".join(_num(v) for v in src.placement.to_matrix4())
        lines += ["", "[source]", f"occurrence_path = {_quote(src.occurrence_path)}"]
        lines += [
            f"body_revision = {_quote(src.body_revision)}",
            f"placement = [{matrix}]",
        ]
    return "\n".join(lines) + "\n"


def _relative(path: Path, shop_path: Path | None) -> Path:
    if shop_path is None or not path.is_absolute():
        return path
    try:
        return path.relative_to(shop_path.absolute().parent)
    except ValueError:
        return path


def save(shop: ShopInputs, path: Path) -> None:
    """Write ``shop`` to ``path`` (the caller chose to create or replace it)."""
    path.write_text(dumps(shop), encoding="utf-8")


# --------------------------------------------------------------------------
# Resolution


@dataclass(frozen=True, slots=True)
class ShopOverrides:
    """Inputs from one origin that is not the job file (an argument or a setup)."""

    material: Material | None = None
    workholding: Workholding | None = None
    spoilboard_height_mm: float | None = None
    stock: PlacedStock | None = None
    frame: Frame | None = None
    library: LibrarySource | None = None
    machine: MachineLimits | None = None


@dataclass(frozen=True, slots=True)
class Sourced[T]:
    """An effective value and where it came from."""

    value: T
    source: Source


@dataclass(frozen=True, slots=True)
class EffectiveShop:
    material: Sourced[Material] | None = None
    workholding: Sourced[Workholding] | None = None
    spoilboard_height_mm: Sourced[float] | None = None
    stock: Sourced[PlacedStock] | None = None
    frame: Sourced[Frame] | None = None
    library: Sourced[LibrarySource] | None = None
    machine: Sourced[MachineLimits] | None = None

    def sources(self) -> dict[str, Source]:
        """Source of every effective input, keyed by input name."""
        singles: dict[str, Sourced[object] | None] = {
            "material": self.material,
            "workholding": self.workholding,
            "spoilboard_height_mm": self.spoilboard_height_mm,
            "stock": self.stock,
            "frame": self.frame,
            "library": self.library,
            "machine": self.machine,
        }
        return {k: v.source for k, v in singles.items() if v is not None}

    def missing_for(self, purpose: Purpose) -> tuple[str, ...]:
        """Inputs ``purpose`` needs that are not set, in a stable order. Apply
        needs what planning needs: the WCS and every process value come from
        the plan's CAM export (``frame`` only replaces its WCS origin)."""
        if purpose not in PURPOSES:
            raise InvalidInput(
                "unknown_purpose",
                f"Unknown purpose {purpose!r}; use one of {', '.join(PURPOSES)}",
            )
        missing: list[str] = []
        if purpose == "analysis":
            return ()
        for name in ("material", "stock", "workholding", "library"):
            if getattr(self, name) is None:
                missing.append(name)
        if purpose == "constrained_plan" and self.frame is None:
            missing.append("frame.z_axis")
        return tuple(missing)


def _first[T](*candidates: tuple[T | None, Source]) -> Sourced[T] | None:
    for value, source in candidates:
        if value is not None:
            return Sourced(value, source)
    return None


def resolve(
    explicit: ShopOverrides | None = None,
    job: ShopInputs | None = None,
    measured: ShopOverrides | None = None,
) -> EffectiveShop:
    """Merge inputs: explicit argument, then ``shop.toml``, then Fusion setup.

    Each input is taken whole from the highest-priority origin that has it, so a
    stock block is never mixed from two origins. A spoilboard height from a lower origin is dropped when the winning
    workholding is not a vacuum table; an explicit one then is an error.
    """
    e = explicit or ShopOverrides()
    m = measured or ShopOverrides()
    j = job or ShopInputs()

    workholding = _first(
        (e.workholding, "argument"),
        (j.workholding, "shop.toml"),
        (m.workholding, "fusion_setup"),
    )
    spoilboard = _first(
        (e.spoilboard_height_mm, "argument"),
        (j.spoilboard_height_mm, "shop.toml"),
        (m.spoilboard_height_mm, "fusion_setup"),
    )
    if spoilboard is not None and (
        workholding is None or workholding.value is not Workholding.VACUUM_TABLE
    ):
        if spoilboard.source == "argument":
            raise InvalidInput(
                INVALID_CODE,
                "Invalid shop inputs (1 error):\n"
                "  spoilboard_height_mm: allowed only with workholding = vacuumTable",
            )
        spoilboard = None

    return EffectiveShop(
        material=_first(
            (e.material, "argument"),
            (j.material, "shop.toml"),
            (m.material, "fusion_setup"),
        ),
        workholding=workholding,
        spoilboard_height_mm=spoilboard,
        stock=_first(
            (e.stock, "argument"), (j.stock, "shop.toml"), (m.stock, "fusion_setup")
        ),
        frame=_first(
            (e.frame, "argument"), (j.frame, "shop.toml"), (m.frame, "fusion_setup")
        ),
        library=_first(
            (e.library, "argument"),
            (j.library, "shop.toml"),
            (m.library, "fusion_setup"),
        ),
        machine=_first(
            (e.machine, "argument"),
            (j.machine, "shop.toml"),
            (m.machine, "fusion_setup"),
        ),
    )


__all__ = [
    "INVALID_CODE",
    "PRESET_PURPOSES",
    "PURPOSES",
    "SCHEMA_VERSION",
    "EffectiveShop",
    "LibraryKind",
    "LibrarySource",
    "MachineLimits",
    "Material",
    "PlacedStock",
    "Purpose",
    "ShopInputs",
    "ShopOverrides",
    "Source",
    "SourceScope",
    "Sourced",
    "Workholding",
    "dumps",
    "load",
    "loads",
    "resolve",
    "save",
]
