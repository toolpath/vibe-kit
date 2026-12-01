"""Read a tp-rs CAM export zip into typed records, once, at the boundary.

Strict about what it reads: a missing field, a wrong type or an unknown
enumerated value raises ``DecodeError`` naming its path (``job.actions[3].
heights.top``). Tolerant of what it does not read: fields it does not know are
ignored, and a tactic family it does not know is kept as ``UnknownTactic``.
tp-rs leaves out every field that states nothing, so absent and null both read
as None.

Ported from toolpath/f360-experiments (``tp_import/plan.py``), typed.
"""

from __future__ import annotations

import io
import math
import struct
import zipfile
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from camkit._json import (
    DecodeError,
    arr,
    boolean,
    field,
    integer,
    items,
    loads,
    number,
    obj,
    opt,
    string,
)
from camkit.errors import CamKitError
from camkit.geometry import Frame, Vec3
from camkit.ids import FeatureTag, ToolKey

from .records import (
    FORMAT_VERSION,
    REFERENCES,
    TOOL_KINDS,
    ActionPlan,
    AnnularFloor,
    BoreTactic,
    ChamferTactic,
    Collision,
    ContourTactic,
    Curve,
    DrillCycleTactic,
    ExportAction,
    ExportFeature,
    ExportSetup,
    ExportTool,
    FaceTactic,
    Feeds,
    FloorTactic,
    Heights,
    HoleLine,
    InitialStock,
    LatheSetup,
    LeadArc,
    LeadKind,
    LeadRamp,
    Leads,
    Links,
    Milling,
    MillingAction,
    MillingSetup,
    MillingTool,
    ModelFiles,
    Peck,
    Ramp,
    RelativeHeight,
    RelativeHeights,
    RoughTactic,
    SlotTactic,
    SpiralCone,
    StockBox,
    SurfaceFinishTactic,
    Surfaces,
    Tactic,
    ThreadMillTactic,
    ThreadTip,
    ToolGeometry,
    ToolpathColumn,
    ToolpathSection,
    ToolpathSidecar,
    ToolSegment,
    ToolThread,
    TraceLap,
    TraceTactic,
    TurningAction,
    TurningTool,
    UndercutTactic,
    UnknownTactic,
    Vertex,
)

type Json = Mapping[str, object]

MAX_ENTRY_BYTES = 256 * 1024 * 1024
"""Refuse a zip entry that would inflate past this (a zip bomb guard)."""
MAX_TOTAL_BYTES = 512 * 1024 * 1024
"""Refuse a zip whose entries together would inflate past this (many entries
each under ``MAX_ENTRY_BYTES``). Plate A's export inflates to about 200 KB."""


class CamExportError(CamKitError):
    """The bytes are not a readable CAM export (not a zip, wrong artifact or
    format version, a missing entry)."""


# ---------------------------------------------------------------- the export


@dataclass(frozen=True, slots=True)
class Toolpath:
    """An action's calculated moves, one row per point: the point (part
    coordinates), and the feed and rapid flag of the move arriving at it
    (meaningless at a section's first point)."""

    points: tuple[Vec3, ...]
    feed_rates: tuple[float, ...]
    rapid: tuple[bool, ...]
    sections: tuple[ToolpathSection, ...]


@dataclass(frozen=True, slots=True)
class CamExport:
    """An opened CAM export: the decoded ``job.json`` and every entry's bytes.

    ``format_version`` and ``producer`` (the kernel version that wrote it)
    come from ``manifest.json``.
    """

    format_version: int
    producer: str | None
    length_unit: str
    angle_unit: str
    part: ModelFiles
    initial_stock: InitialStock
    milling: Milling | None
    tools: Mapping[ToolKey, ExportTool]
    features: Mapping[FeatureTag, ExportFeature]
    setups: tuple[ExportSetup, ...]
    actions: tuple[ExportAction, ...]
    entries: Mapping[str, bytes]

    def __repr__(self) -> str:
        return (
            f"CamExport(format={self.format_version} producer={self.producer} "
            f"setups={len(self.setups)} actions={len(self.actions)} "
            f"tools={len(self.tools)})"
        )

    @property
    def is_calculated(self) -> bool:
        """Whether a run calculated the milling (an export before the key was
        stated always was)."""
        return self.milling is None or self.milling.is_calculated

    def entry(self, name: str) -> bytes:
        try:
            return self.entries[name]
        except KeyError:
            raise CamExportError(
                "cam_export_entry_missing", f"The export has no entry {name!r}"
            ) from None

    def milling_setups(self) -> tuple[MillingSetup, ...]:
        return tuple(s for s in self.setups if isinstance(s, MillingSetup))

    def milling_actions(self) -> tuple[MillingAction, ...]:
        return tuple(a for a in self.actions if isinstance(a, MillingAction))

    def setup_of(self, action: MillingAction) -> MillingSetup:
        setup = self.setups[action.setup]
        if not isinstance(setup, MillingSetup):
            raise CamExportError(
                "cam_export_inconsistent",
                f"Milling action {action.index} names lathe setup {action.setup}",
            )
        return setup

    def tool_of(self, action: MillingAction) -> MillingTool:
        tool = self.tools[action.tool]
        if not isinstance(tool, MillingTool):
            raise CamExportError(
                "cam_export_inconsistent",
                f"Milling action {action.index} names turning tool {action.tool}",
            )
        return tool

    def sheet_step(self, action: MillingAction) -> bytes | None:
        """The STEP (AP214, mm) of the faces ``action`` machines, as a sheet
        body (an open shell). None for an action over the whole part."""
        sheets = None if action.plan is None else action.plan.sheets
        if sheets is None or sheets.step is None:
            return None
        return self.entry(sheets.step)

    def toolpath(self, action: MillingAction) -> Toolpath | None:
        """The action's calculated moves, decoded from its sidecar."""
        sidecar = None if action.plan is None else action.plan.toolpath
        if sidecar is None:
            return None
        columns = decode_columns(self.entry(sidecar.file), sidecar)
        widths = {c.name: c.width for c in sidecar.columns}
        counts = {len(columns[n]) for n in ("points", "feed_rate", "rapid")}
        if (widths["points"], widths["feed_rate"], widths["rapid"]) != (3, 1, 1) or (
            len(counts) != 1
        ):
            raise CamExportError(
                "cam_export_inconsistent",
                f"{sidecar.file}: expected points (x3), feed_rate and rapid (x1) "
                f"of one count, got widths {widths} and counts {sorted(counts)}",
            )
        [count] = counts
        for s in sidecar.sections:
            if s.end > count:
                raise CamExportError(
                    "cam_export_inconsistent",
                    f"{sidecar.file}: section [{s.start}, {s.end}) past its "
                    f"{count} points",
                )
        points = tuple(Vec3(*p) for p in columns["points"])
        return Toolpath(
            points=points,
            feed_rates=tuple(float(f[0]) for f in columns["feed_rate"]),
            rapid=tuple(bool(r[0]) for r in columns["rapid"]),
            sections=sidecar.sections,
        )


def _tag(text: str) -> FeatureTag:
    """A feature tag as the API serves it. The export writes 16 hex digits
    (``0044f9…``), the API drops the leading zeros (``44f9…``): plans, reports
    and the export join on this one form."""
    return FeatureTag(text.lower().lstrip("0") or "0")


def decode_columns(
    data: bytes, sidecar: ToolpathSidecar
) -> dict[str, list[tuple[float, ...]]]:
    """A sidecar's columns by name, each a list of ``width``-tuples."""
    out: dict[str, list[tuple[float, ...]]] = {}
    offset = 0
    for column in sidecar.columns:
        if column.width < 1 or column.name in out:
            raise CamExportError(
                "cam_export_inconsistent",
                f"{sidecar.file}: column {column.name} is repeated or has width "
                f"{column.width}",
            )
        code, size = ("d", 8) if column.type == "f64" else ("I", 4)
        n = column.count * column.width
        try:
            values = struct.unpack_from(f"<{n}{code}", data, offset)
        except struct.error as e:
            raise CamExportError(
                "cam_export_inconsistent",
                f"{sidecar.file}: column {column.name} overruns the file ({e})",
            ) from None
        if code == "d" and not all(math.isfinite(v) for v in values):
            raise CamExportError(
                "cam_export_inconsistent",
                f"{sidecar.file}: column {column.name} holds a value that is not "
                "finite",
            )
        out[column.name] = [
            tuple(float(v) for v in values[i : i + column.width])
            for i in range(0, n, column.width)
        ]
        offset += size * n
    if offset != len(data):
        raise CamExportError(
            "cam_export_inconsistent",
            f"{sidecar.file}: its columns take {offset} bytes of {len(data)}",
        )
    for name in ("points", "feed_rate", "rapid"):
        if name not in out:
            raise CamExportError(
                "cam_export_inconsistent", f"{sidecar.file}: no {name} column"
            )
    return out


# ------------------------------------------------------------------- reading


def read(source: bytes | Path) -> CamExport:
    """Open a CAM export zip (its bytes or its path) and decode ``job.json``."""
    data = source.read_bytes() if isinstance(source, Path) else bytes(source)
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise CamExportError("cam_export_unreadable", f"Not a zip: {e}") from None
    entries: dict[str, bytes] = {}
    with archive:
        infos = [i for i in archive.infolist() if not i.is_dir()]
        total = 0
        for info in infos:
            # The stated size bounds what zipfile inflates (it stops there and
            # fails the CRC), so checking it before reading is enough.
            total += info.file_size
            if info.file_size > MAX_ENTRY_BYTES or total > MAX_TOTAL_BYTES:
                raise CamExportError(
                    "cam_export_unreadable", f"Entry {info.filename} is too large"
                )
            if info.filename in entries:
                raise CamExportError(
                    "cam_export_unreadable",
                    f"The zip names {info.filename!r} twice",
                )
            entries[info.filename] = b""
        for info in infos:
            try:
                entries[info.filename] = archive.read(info)
            except (
                zipfile.BadZipFile,  # a bad CRC or header
                zlib.error,
                EOFError,
                OSError,
                NotImplementedError,  # a compression method zipfile lacks
                RuntimeError,  # an encrypted entry
            ) as e:
                raise CamExportError(
                    "cam_export_unreadable", f"Entry {info.filename}: {e}"
                ) from None
    texts: dict[str, str] = {}
    for name in ("manifest.json", "job.json"):
        if name not in entries:
            raise CamExportError("cam_export_unreadable", f"The zip has no {name}")
        try:
            texts[name] = entries[name].decode("utf-8")
        except UnicodeDecodeError:
            raise CamExportError(
                "cam_export_unreadable", f"{name} is not UTF-8"
            ) from None
    manifest = obj(loads(texts["manifest.json"], "manifest"), "manifest")
    artifact = field(manifest, "artifact", "manifest", string)
    version = field(manifest, "format_version", "manifest", integer)
    if artifact != "cam_export" or version != FORMAT_VERSION:
        raise CamExportError(
            "cam_export_unsupported",
            f"Not a cam_export of format {FORMAT_VERSION}: artifact={artifact!r} "
            f"format_version={version}",
        )
    producer = opt(manifest, "producer", "manifest", string)
    return _job(loads(texts["job.json"], "job"), version, producer, entries)


def _job(
    value: object, version: int, producer: str | None, entries: Mapping[str, bytes]
) -> CamExport:
    p = "job"
    job = obj(value, p)
    stated = field(job, "format", p, integer)
    if stated != version:
        raise DecodeError(f"{p}.format", f"{version} as the manifest states")
    units = field(job, "units", p, obj)
    tools = {
        ToolKey(k): _tool(ToolKey(k), v, f"{p}.tools.{k}")
        for k, v in field(job, "tools", p, obj).items()
    }
    features = {
        _tag(k): ExportFeature(
            tag=_tag(k),
            type=field(
                obj(v, f"{p}.features.{k}"), "type", f"{p}.features.{k}", string
            ),
            direction=field(
                obj(v, f"{p}.features.{k}"), "direction", f"{p}.features.{k}", _vec
            ),
        )
        for k, v in field(job, "features", p, obj).items()
    }
    setups = tuple(
        _setup(i, v, f"{p}.setups[{i}]")
        for i, v in enumerate(field(job, "setups", p, arr))
    )
    actions = tuple(
        _action(i, v, f"{p}.actions[{i}]")
        for i, v in enumerate(field(job, "actions", p, arr))
    )
    export = CamExport(
        format_version=version,
        producer=producer,
        length_unit=field(units, "length", f"{p}.units", string),
        angle_unit=field(units, "angle", f"{p}.units", string),
        part=_files(job.get("part"), f"{p}.part"),
        initial_stock=field(job, "initial_stock", p, _stock),
        milling=opt(job, "milling", p, _milling),
        tools=tools,
        features=features,
        setups=setups,
        actions=actions,
        entries=dict(entries),
    )
    if (export.length_unit, export.angle_unit) != ("mm", "deg"):
        raise DecodeError(f"{p}.units", "mm and deg")
    _check_references(export)
    return export


def _check_references(export: CamExport) -> None:
    """Every table reference resolves and every named entry exists."""
    for a in export.actions:
        p = f"job.actions[{a.index}]"
        if not 0 <= a.setup < len(export.setups):
            raise DecodeError(f"{p}.setup", f"a setup index (< {len(export.setups)})")
        if a.tool not in export.tools:
            raise DecodeError(f"{p}.tool", "a key of job.tools")
        if isinstance(a, MillingAction):
            for i, tag in enumerate(a.features):
                if tag not in export.features:
                    raise DecodeError(f"{p}.features[{i}]", "a key of job.features")
            named: list[str | None] = []
            if a.plan is not None:
                if a.plan.sheets is not None:
                    named += [a.plan.sheets.step, a.plan.sheets.x_b]
                if a.plan.toolpath is not None:
                    named.append(a.plan.toolpath.file)
            for name in named:
                if name is not None and name not in export.entries:
                    raise CamExportError(
                        "cam_export_entry_missing", f"{p} names absent entry {name!r}"
                    )


# -------------------------------------------------------------- primitives


def _vec(value: object, path: str) -> Vec3:
    xs = items(value, path, number)
    if len(xs) != 3:
        raise DecodeError(path, "3 numbers")
    return Vec3(*xs)


def _pair(value: object, path: str) -> tuple[float, float]:
    xs = items(value, path, number)
    if len(xs) != 2:
        raise DecodeError(path, "2 numbers")
    return (xs[0], xs[1])


def _frame(value: object, path: str) -> Frame:
    d = obj(value, path)
    try:
        return Frame(
            field(d, "origin", path, _vec),
            field(d, "x_axis", path, _vec),
            field(d, "z_axis", path, _vec),
        )
    except CamKitError as e:
        if isinstance(e, DecodeError):
            raise
        raise DecodeError(path, f"an orthonormal frame ({e.code})") from None


def _enum[T: str](choices: Sequence[T]) -> Callable[[object, str], T]:
    def conv(value: object, path: str) -> T:
        s = string(value, path)
        for c in choices:
            if s == c:
                return c
        raise DecodeError(path, "one of " + ", ".join(choices) + f" (got {s!r})")

    return conv


def _count(value: object, path: str) -> int:
    n = integer(value, path)
    if n < 0:
        raise DecodeError(path, "a count >= 0")
    return n


def _vertex(value: object, path: str) -> Vertex:
    xs = items(value, path, number)
    if len(xs) != 3:
        raise DecodeError(path, "[x, y, bulge]")
    return (xs[0], xs[1], xs[2])


def _curve(value: object, path: str) -> Curve:
    d = obj(value, path)
    return Curve(
        vertexes=field(d, "vertexes", path, lambda v, q: items(v, q, _vertex)),
        is_closed=field(d, "is_closed", path, boolean),
        z=field(d, "z", path, number),
    )


def _curves(value: object, path: str) -> tuple[Curve, ...]:
    return items(value, path, _curve)


def _containment(value: object, path: str) -> tuple[Curve, ...]:
    return field(obj(value, path), "curves", path, _curves)


def _files(value: object, path: str) -> ModelFiles:
    d = {} if value is None else obj(value, path)
    return ModelFiles(
        step=opt(d, "step", path, string), x_b=opt(d, "x_b", path, string)
    )


def _floats(value: object, path: str) -> tuple[float, ...]:
    return items(value, path, number)


# ----------------------------------------------------------------- tables


def _segment(value: object, path: str) -> ToolSegment:
    d = obj(value, path)
    return ToolSegment(
        thickness=field(d, "thickness", path, number),
        bottom_diameter=field(d, "bottom_diameter", path, number),
        top_diameter=field(d, "top_diameter", path, number),
    )


def _tool(key: ToolKey, value: object, path: str) -> ExportTool:
    d = obj(value, path)
    name = field(d, "name", path, string)
    if field(d, "kind", path, string) == "TurningTool":
        return TurningTool(key=key, name=name)
    g = field(d, "geometry", path, obj)
    q = f"{path}.geometry"
    thread = opt(g, "thread", q, obj)
    tip = opt(g, "thread_tip", q, obj)
    return MillingTool(
        key=key,
        name=name,
        kind=field(d, "kind", path, _enum(TOOL_KINDS)),
        geometry=ToolGeometry(
            diameter=field(g, "diameter", q, number),
            bottom_diameter=field(g, "bottom_diameter", q, number),
            flute_length=field(g, "flute_length", q, number),
            length_below_holder=field(g, "length_below_holder", q, number),
            flutes=field(g, "flutes", q, _count),
            shaft=field(g, "shaft", q, lambda v, s: items(v, s, _segment)),
            holder=field(g, "holder", q, lambda v, s: items(v, s, _segment)),
            corner_radius=opt(g, "corner_radius", q, number),
            full_cone_deg=opt(g, "full_cone_deg", q, number),
            taper_deg=opt(g, "taper_deg", q, number),
            rounding_radius=opt(g, "rounding_radius", q, number),
            number_of_teeth=opt(g, "number_of_teeth", q, _count),
            thread_tip=None
            if tip is None
            else ThreadTip(
                kind=field(
                    tip, "kind", f"{q}.thread_tip", _enum(("Point", "Flat", "Round"))
                ),
                width=opt(tip, "width", f"{q}.thread_tip", number),
                radius=opt(tip, "radius", f"{q}.thread_tip", number),
            ),
            thread=None
            if thread is None
            else ToolThread(
                pitch=field(thread, "pitch", f"{q}.thread", number),
                profile_deg=field(thread, "profile_deg", f"{q}.thread", number),
                taper_deg=field(thread, "taper_deg", f"{q}.thread", number),
                handedness=opt(
                    thread, "handedness", f"{q}.thread", _enum(("Right", "Left"))
                ),
            ),
        ),
    )


def _setup(index: int, value: object, path: str) -> ExportSetup:
    d = obj(value, path)
    process = field(d, "process", path, _enum(("Milling", "Turning")))
    if process == "Turning":
        return LatheSetup(
            index=index,
            op=field(d, "op", path, integer),
            chuck=field(d, "chuck", path, string),
        )
    return MillingSetup(
        index=index,
        direction=field(d, "direction", path, _vec),
        wcs=field(d, "wcs", path, _frame),
    )


def _stock(value: object, path: str) -> InitialStock:
    d = obj(value, path)
    bounds = field(d, "bounds", path, obj)
    box = opt(d, "box", path, obj)
    return InitialStock(
        bounds_min=field(bounds, "min", f"{path}.bounds", _vec),
        bounds_max=field(bounds, "max", f"{path}.bounds", _vec),
        box=None
        if box is None
        else StockBox(
            frame=field(box, "frame", f"{path}.box", _frame),
            lower=field(box, "lower", f"{path}.box", _vec),
            upper=field(box, "upper", f"{path}.box", _vec),
        ),
    )


def _milling(value: object, path: str) -> Milling:
    d = obj(value, path)
    clearance = field(d, "fixture_clearance", path, obj)
    stated = opt(d, "is_calculated", path, boolean)
    return Milling(
        rapid_feed_rate=field(d, "rapid_feed_rate", path, number),
        fixture_clearance_axial=field(
            clearance, "axial", f"{path}.fixture_clearance", number
        ),
        fixture_clearance_radial=field(
            clearance, "radial", f"{path}.fixture_clearance", number
        ),
        is_calculated=True if stated is None else stated,
    )


# ---------------------------------------------------------------- actions


def _action(index: int, value: object, path: str) -> ExportAction:
    d = obj(value, path)
    setup = field(d, "setup", path, _count)
    tool = ToolKey(field(d, "tool", path, string))
    if "operation" in d:
        return TurningAction(
            index=index,
            setup=setup,
            operation=field(d, "operation", path, string),
            tool=tool,
        )
    failed = opt(d, "failed", path, string)
    planned = "tactic" in d or failed is None
    return MillingAction(
        index=index,
        setup=setup,
        intent=field(d, "intent", path, string),
        features=field(
            d,
            "features",
            path,
            lambda v, q: items(v, q, lambda t, r: _tag(string(t, r))),
        ),
        tool=tool,
        axial_stock_to_leave=field(d, "axial_stock_to_leave", path, number),
        radial_stock_to_leave=field(d, "radial_stock_to_leave", path, number),
        failed=failed,
        plan=_plan(d, path) if planned else None,
    )


def _relative(value: object, path: str) -> RelativeHeight:
    d = obj(value, path)
    return RelativeHeight(
        reference=field(d, "from", path, _enum(REFERENCES)),
        offset=field(d, "offset", path, number),
        point=opt(d, "point", path, _vec),
    )


def _heights(value: object, path: str) -> Heights:
    d = obj(value, path)
    rel = opt(d, "relative", path, obj)
    q = f"{path}.relative"
    return Heights(
        clearance=field(d, "clearance", path, number),
        top=field(d, "top", path, number),
        bottom=field(d, "bottom", path, number),
        feed_distance=field(d, "feed_distance", path, number),
        relative=None
        if rel is None
        else RelativeHeights(
            clearance=field(rel, "clearance", q, _relative),
            top=field(rel, "top", q, _relative),
            bottom=field(rel, "bottom", q, _relative),
        ),
    )


_BOUNDS: tuple[Literal["Containment", "Silhouette"], ...] = (
    "Containment",
    "Silhouette",
)
_ARC_KINDS: tuple[LeadKind, ...] = (
    "HorizontalArc",
    "VerticalArc",
    "ReverseVerticalArc",
    "TangentialArc",
)


def _lead_arc(value: object, path: str) -> LeadArc:
    d = obj(value, path)
    return LeadArc(
        kind=field(d, "kind", path, _enum(_ARC_KINDS)),
        radius=field(d, "radius", path, number),
        sweep_deg=field(d, "sweep_deg", path, number),
        extension=field(d, "extension", path, number),
    )


def _lead_in(value: object, path: str) -> LeadArc | LeadRamp:
    d = obj(value, path)
    if field(d, "kind", path, string) == "Ramp":
        return LeadRamp(
            angle_deg=field(d, "angle_deg", path, number),
            height=field(d, "height", path, number),
        )
    return _lead_arc(value, path)


def _feeds(value: object, path: str) -> Feeds:
    d = obj(value, path)
    retract = field(d, "retract", path, obj)
    kind = field(retract, "kind", f"{path}.retract", _enum(("Rapid", "Feed")))
    return Feeds(
        spindle_rpm=field(d, "spindle_rpm", path, number),
        cutting_feed_rate=field(d, "cutting_feed_rate", path, number),
        plunge_feed_rate=field(d, "plunge_feed_rate", path, number),
        retract_feed_rate=None
        if kind == "Rapid"
        else field(retract, "feed_rate", f"{path}.retract", number),
    )


def _sidecar(value: object, path: str) -> ToolpathSidecar:
    d = obj(value, path)

    def column(v: object, q: str) -> ToolpathColumn:
        c = obj(v, q)
        return ToolpathColumn(
            name=field(c, "name", q, string),
            type=field(c, "type", q, _enum(("f64", "u32"))),
            count=field(c, "count", q, _count),
            width=field(c, "width", q, _count),
        )

    def section(v: object, q: str) -> ToolpathSection:
        s = obj(v, q)
        ends = field(s, "points", q, lambda x, r: items(x, r, _count))
        if len(ends) != 2 or ends[0] > ends[1]:
            raise DecodeError(f"{q}.points", "[start, end] with start <= end")
        start, end = ends
        return ToolpathSection(kind=field(s, "kind", q, string), start=start, end=end)

    return ToolpathSidecar(
        file=field(d, "file", path, string),
        columns=field(d, "columns", path, lambda v, q: items(v, q, column)),
        sections=field(d, "sections", path, lambda v, q: items(v, q, section)),
    )


def _plan(d: Json, path: str) -> ActionPlan:
    leads = opt(d, "leads", path, obj) or {}
    links = opt(d, "links", path, obj)
    collision = opt(d, "collision", path, obj)
    q = f"{path}.leads"
    return ActionPlan(
        heights=field(d, "heights", path, _heights),
        is_through=field(d, "is_through", path, boolean),
        cut_direction=opt(d, "cut_direction", path, _enum(("Climb", "Both"))),
        leads=Leads(
            lead_in=opt(leads, "in", q, _lead_in),
            lead_out=opt(leads, "out", q, _lead_arc),
        ),
        links=None
        if links is None
        else Links(
            stay_down_within=opt(links, "stay_down_within", f"{path}.links", number),
            lifts_between_levels=field(
                links, "lifts_between_levels", f"{path}.links", boolean
            ),
        ),
        collision=None
        if collision is None
        else Collision(
            shaft_clearance=opt(
                collision, "shaft_clearance", f"{path}.collision", number
            ),
            holder_clearance=field(
                collision, "holder_clearance", f"{path}.collision", number
            ),
            response=field(
                collision, "response", f"{path}.collision", _enum(("LeaveOut", "Lift"))
            ),
        ),
        feeds=field(d, "feeds", path, _feeds),
        tolerance=field(d, "tolerance", path, number),
        arc_fit_tolerance=opt(d, "arc_fit_tolerance", path, number),
        tactic=field(d, "tactic", path, _tactic),
        sheets=None
        if d.get("sheets") is None
        else _files(d["sheets"], f"{path}.sheets"),
        toolpath=opt(d, "toolpath", path, _sidecar),
    )


# ---------------------------------------------------------------- tactics

_SURFACES: tuple[Surfaces, ...] = ("Features", "Blends", "WholePart")


def _hole(value: object, path: str) -> HoleLine:
    d = obj(value, path)
    return HoleLine(
        start=field(d, "start", path, _vec), bottom=field(d, "bottom", path, _vec)
    )


def _holes(value: object, path: str) -> tuple[HoleLine, ...]:
    return items(value, path, _hole)


def _tactic(value: object, path: str) -> Tactic:
    d = obj(value, path)
    family = field(d, "family", path, string)
    reader = _TACTICS.get(family)
    return UnknownTactic(family) if reader is None else reader(d, path)


def _face(d: Json, p: str) -> Tactic:
    return FaceTactic(
        outlines=field(d, "outlines", p, _curves),
        layers=field(d, "layers", p, _count),
        stepover=field(d, "stepover", p, number),
        pass_angle_deg=field(d, "pass_angle_deg", p, number),
        pass_extension=field(d, "pass_extension", p, number),
        side_extension=field(d, "side_extension", p, number),
    )


def _rough(d: Json, p: str) -> Tactic:
    ramp = field(d, "ramp", p, obj)
    return RoughTactic(
        family=field(d, "family", p, _enum(("AdaptiveRough", "TraditionalRough"))),
        surfaces=field(d, "surfaces", p, _enum(_SURFACES)),
        containment=opt(d, "containment", p, _containment),
        stepdown=field(d, "stepdown", p, number),
        stepover=field(d, "stepover", p, number),
        ramp=Ramp(
            angle_deg=field(ramp, "angle_deg", f"{p}.ramp", number),
            length_ratio=field(ramp, "length_ratio", f"{p}.ramp", number),
            min_diameter_ratio=field(ramp, "min_diameter_ratio", f"{p}.ramp", number),
        ),
        fine_step=opt(d, "fine_step", p, number),
        min_fine_step=opt(d, "min_fine_step", p, number),
        ignore_thinner_than=opt(d, "ignore_thinner_than", p, number),
        machines_flats=opt(d, "machines_flats", p, boolean),
        target_stepover=opt(d, "target_stepover", p, number),
        min_trochoid_radius=opt(d, "min_trochoid_radius", p, number),
        conventional_feed_rate=opt(d, "conventional_feed_rate", p, number),
        lead_out_radius=opt(d, "lead_out_radius", p, number),
    )


def _contour(d: Json, p: str) -> Tactic:
    return ContourTactic(
        surfaces=field(d, "surfaces", p, _enum(_SURFACES)),
        walls=field(d, "walls", p, _curves),
        containment=opt(d, "containment", p, _containment),
        stepdown=field(d, "stepdown", p, number),
        feed_out_above=opt(d, "feed_out_above", p, number),
        axis_offset=opt(d, "axis_offset", p, number),
    )


def _trace(d: Json, p: str) -> Tactic:
    def lap(v: object, q: str) -> TraceLap:
        x = obj(v, q)
        return TraceLap(
            points=field(x, "points", q, lambda w, r: items(w, r, _vec)),
            is_closed=field(x, "is_closed", q, boolean),
        )

    return TraceTactic(laps=field(d, "laps", p, lambda v, q: items(v, q, lap)))


def _slot(d: Json, p: str) -> Tactic:
    return SlotTactic(
        outlines=field(d, "outlines", p, _curves),
        stepdown=field(d, "stepdown", p, number),
    )


def _floor(d: Json, p: str) -> Tactic:
    pattern = field(d, "pattern", p, obj)
    q = f"{p}.pattern"
    kind: Literal["Sweep", "Annular"] = field(
        pattern, "kind", q, _enum(("Sweep", "Annular"))
    )

    def ring(v: object, r: str) -> AnnularFloor:
        x = obj(v, r)
        return AnnularFloor(
            center=field(x, "center", r, _pair),
            inner_radius=field(x, "inner_radius", r, number),
            outer_radius=field(x, "outer_radius", r, number),
            z=field(x, "z", r, number),
        )

    return FloorTactic(
        surfaces=field(d, "surfaces", p, _enum(_SURFACES)),
        stepover=field(d, "stepover", p, number),
        pattern=kind,
        containment=opt(pattern, "containment", q, _containment)
        if kind == "Sweep"
        else None,
        floors=field(pattern, "floors", q, lambda v, r: items(v, r, ring))
        if kind == "Annular"
        else (),
    )


def _bore(d: Json, p: str) -> Tactic:
    return BoreTactic(
        walls=field(d, "walls", p, _curves),
        stepdown=field(d, "stepdown", p, number),
        is_helical=field(d, "is_helical", p, boolean),
    )


def _thread_mill(d: Json, p: str) -> Tactic:
    return ThreadMillTactic(
        holes=field(d, "holes", p, _holes),
        hop=field(d, "hop", p, number),
        side=field(d, "side", p, _enum(("Internal", "External"))),
        handedness=field(d, "handedness", p, _enum(("Right", "Left"))),
        pitch=field(d, "pitch", p, number),
        diameter=field(d, "diameter", p, number),
        height=field(d, "height", p, number),
        radial_cuts=field(d, "radial_cuts", p, _count),
        finish_allowance=field(d, "finish_allowance", p, number),
        lead_extension=field(d, "lead_extension", p, number),
    )


def _chamfer(d: Json, p: str) -> Tactic:
    return ChamferTactic(
        edges=field(d, "edges", p, _curves),
        width=field(d, "width", p, number),
        axial_shift=field(d, "axial_shift", p, number),
    )


def _undercut(d: Json, p: str) -> Tactic:
    return UndercutTactic(
        surfaces=field(d, "surfaces", p, _enum(_SURFACES)),
        walls=field(d, "walls", p, _curves),
        tip_top=field(d, "tip_top", p, number),
        levels=field(d, "levels", p, _floats),
        flute_length=opt(d, "flute_length", p, number),
        flats=field(d, "flats", p, _enum(("None", "Floor", "FloorAndCeiling"))),
    )


def _surface_finish(d: Json, p: str) -> Tactic:
    pattern = field(d, "pattern", p, obj)
    q = f"{p}.pattern"
    kind: Literal["Scallop", "Geodesic", "Spiral"] = field(
        pattern, "kind", q, _enum(("Scallop", "Geodesic", "Spiral"))
    )
    bound = opt(pattern, "bound", q, obj) if kind == "Scallop" else None
    b = f"{q}.bound"
    bound_kind: Literal["Containment", "Silhouette"] | None = None
    if bound is not None:
        bound_kind = field(bound, "kind", b, _enum(_BOUNDS))

    def cone(v: object, r: str) -> SpiralCone:
        x = obj(v, r)
        return SpiralCone(
            center=field(x, "center", r, _pair),
            top_radius=field(x, "top_radius", r, number),
            top=field(x, "top", r, number),
            bottom_radius=field(x, "bottom_radius", r, number),
            bottom=field(x, "bottom", r, number),
        )

    return SurfaceFinishTactic(
        surfaces=field(d, "surfaces", p, _enum(_SURFACES)),
        stepover=field(d, "stepover", p, number),
        pattern=kind,
        bound=bound_kind,
        bound_curves=field(bound, "curves", b, _curves)
        if bound is not None and bound_kind == "Containment"
        else (),
        silhouette_margin=field(bound, "margin", b, number)
        if bound is not None and bound_kind == "Silhouette"
        else None,
        morphs=field(pattern, "morphs", q, boolean) if kind == "Geodesic" else None,
        cones=field(pattern, "cones", q, lambda v, r: items(v, r, cone))
        if kind == "Spiral"
        else (),
    )


def _drill_cycle(d: Json, p: str) -> Tactic:
    cycle = field(d, "cycle", p, obj)
    q = f"{p}.cycle"
    peck = opt(cycle, "peck", q, obj)
    return DrillCycleTactic(
        cycle=field(cycle, "kind", q, _enum(("Spot", "Drill", "Countersink", "Tap"))),
        peck=None
        if peck is None
        else Peck(
            depth=field(peck, "depth", f"{q}.peck", number),
            retract=field(peck, "retract", f"{q}.peck", number),
        ),
        holes=field(d, "holes", p, _holes),
        hop=field(d, "hop", p, number),
    )


_TACTICS: Mapping[str, Callable[[Json, str], Tactic]] = {
    "Face": _face,
    "AdaptiveRough": _rough,
    "TraditionalRough": _rough,
    "Contour": _contour,
    "Trace": _trace,
    "Slot": _slot,
    "Floor": _floor,
    "Bore": _bore,
    "ThreadMill": _thread_mill,
    "Chamfer": _chamfer,
    "Undercut": _undercut,
    "SurfaceFinish": _surface_finish,
    "DrillCycle": _drill_cycle,
}
