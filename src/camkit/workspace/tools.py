"""Bind a plan tool to a native tool in the live Fusion document library.

The chain is: plan tool source (library id, entry, optional GUID) -> the entry
of the CAPTURED library snapshot the plan's crib was uploaded from (same
digest) -> the native tool in the live document library.

Identity compares a documented, stable field set (:data:`IDENTITY_FIELDS`):
GUID, type, description, unit, cutting geometry, vendor and product id, holder
identity, tool number and preset names. It ignores the fields Fusion rewrites
by itself (:data:`FUSION_NORMALIZED_FIELDS`). Without a GUID the snapshot entry
must be unique under that identity, and so must its live match.

Outcomes: a :class:`ToolBinding`, or a :class:`ToolProblem` with code
``missing_tool`` (synthesized fallback, no live match, unknown preset),
``tool_changed`` (the live tool or the Engine assembly differs from the
snapshot) or ``library_changed`` (the plan's library snapshot is not this
workspace's; refresh the upload and plan again, which is metered).
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

from camkit._json import JSONValue, fingerprint, sha256_hex, to_json_value
from camkit.engine import FusionToolSource, PlanTool
from camkit.errors import InvalidInput
from camkit.fusion.records import ToolLibrary
from camkit.ids import ToolKey, ToolLibraryId

IDENTITY_FIELDS: tuple[str, ...] = (
    "guid",
    "type",
    "description",
    "unit",
    "vendor",
    "product-id",
    "geometry.DC",
    "geometry.NOF",
    "geometry.LCF",
    "geometry.OAL",
    "geometry.SFDM",
    "geometry.shoulder-length",
    "geometry.LB",
    "geometry.RE",
    "geometry.SIG",
    "geometry.tip-diameter",
    "holder.guid",
    "holder.description",
    "holder.gaugeLength",
    "holder.product-id",
    "post-process.number",
)
"""Fields that identify a tool assembly. Preset names are compared too."""

FUSION_NORMALIZED_FIELDS: frozenset[str] = frozenset(
    {"geometry.tip-diameter", "GRADE", "start-values.presets[].f_n"}
)
"""Fields Fusion rewrites without an edit, ignored by identity.

Live finding 2 (live-slice-notes, Fusion 2706.1.17): ``createFromJson`` sets a
flat end mill's ``geometry/tip-diameter`` to DC in memory, but it reads 0 after
save and reopen, which changes the library digest with no edit. Milestone 3
(same build): the document entry's ``GRADE`` reads "Mill Generic" for
"generic" and preset ``f_n`` is recomputed from plunge feed and rpm. ``GRADE``
and ``f_n`` are not in :data:`IDENTITY_FIELDS`; they are listed so the drift
record is in one place. The identity anchor is the uploaded document capture,
never a shop file."""

NUMBER_TOLERANCE = 1e-6
"""Numeric identity tolerance (mm for lengths)."""
DIAMETER_TOLERANCE_MM = 1e-3
"""Engine assembly diameter versus the library entry's DC."""

ENGINE_KIND_TO_FUSION_TYPE: Mapping[str, str] = MappingProxyType(
    {"DrillBit": "drill", "SpotDrill": "spot drill", "FlatEndmill": "flat end mill"}
)
"""Engine tool kind -> Fusion library ``type``, for the kinds the pilot
strategies use (as in ``examples/fixture/shop-library.json``)."""

type ToolProblemCode = Literal["missing_tool", "tool_changed", "library_changed"]

REFRESH_LIBRARY = (
    "job.plan(report, shop=shop, crib=job.fusion.document_tools(), ...)  "
    "# re-reads and uploads the library, then plans again (metered)"
)


def _entries(data: bytes) -> tuple[Mapping[str, JSONValue], ...]:
    try:
        parsed = to_json_value(json.loads(data))
    except (ValueError, UnicodeDecodeError) as e:
        raise InvalidInput("invalid_library", "The tool library is not JSON") from e
    rows = parsed.get("data") if isinstance(parsed, dict) else None
    if not isinstance(rows, list):
        raise InvalidInput("invalid_library", "The tool library has no data array")
    return tuple(MappingProxyType(r) if isinstance(r, dict) else {} for r in rows)


@dataclass(frozen=True, slots=True)
class LibrarySnapshot:
    """The exact library bytes a plan's crib was uploaded from."""

    tool_library_id: ToolLibraryId | None
    digest: str
    entries: tuple[Mapping[str, JSONValue], ...] = field(repr=False)

    @classmethod
    def of(
        cls, data: bytes, tool_library_id: ToolLibraryId | None = None
    ) -> LibrarySnapshot:
        return cls(tool_library_id, sha256_hex(data), _entries(data))


def _path(entry: Mapping[str, JSONValue], dotted: str) -> JSONValue:
    node: JSONValue = dict(entry)
    for part in dotted.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def preset_names(entry: Mapping[str, JSONValue]) -> tuple[str, ...]:
    presets = _path(entry, "start-values.presets")
    if not isinstance(presets, list):
        return ()
    return tuple(
        name
        for p in presets
        if isinstance(p, dict) and isinstance(name := p.get("name"), str)
    )


def identity(entry: Mapping[str, JSONValue]) -> dict[str, JSONValue]:
    """The stable identity of a library entry (see the module docstring)."""
    out: dict[str, JSONValue] = {
        k: _path(entry, k) for k in IDENTITY_FIELDS if k not in FUSION_NORMALIZED_FIELDS
    }
    out["presets"] = list(preset_names(entry))
    return out


def _same(a: JSONValue, b: JSONValue) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, int | float) and isinstance(b, int | float):
        return abs(float(a) - float(b)) <= NUMBER_TOLERANCE
    return a == b


def identity_delta(
    a: Mapping[str, JSONValue], b: Mapping[str, JSONValue]
) -> dict[str, JSONValue]:
    """Identity fields that differ, as ``{field: [a, b]}``."""
    ia, ib = identity(a), identity(b)
    return {k: [ia[k], ib[k]] for k in ia if not _same(ia[k], ib[k])}


def identity_sha256(entry: Mapping[str, JSONValue]) -> str:
    """Digest of the identity with numbers rounded to the identity tolerance."""

    def rounded(v: JSONValue) -> JSONValue:
        if isinstance(v, float):
            return round(v, 6) + 0.0
        if isinstance(v, list):
            return [rounded(x) for x in v]
        return v

    return fingerprint({k: rounded(v) for k, v in identity(entry).items()})


def _dc_mm(entry: Mapping[str, JSONValue]) -> float | None:
    dc = _path(entry, "geometry.DC")
    if isinstance(dc, bool) or not isinstance(dc, int | float):
        return None
    unit = entry.get("unit")
    inches = isinstance(unit, str) and unit.lower().startswith("inch")
    return float(dc) * (25.4 if inches else 1.0)


def _text(entry: Mapping[str, JSONValue], key: str) -> str | None:
    v = entry.get(key)
    return v if isinstance(v, str) else None


@dataclass(frozen=True, slots=True)
class ToolBinding:
    """A plan tool bound to a native document tool.

    ``document_entry_sha256`` is the canonical JSON digest of the live entry
    (the host refuses ``create_operation`` unless it still matches).
    """

    tool_key: ToolKey
    snapshot_entry: int
    guid: str | None
    description: str | None
    fusion_type: str | None
    diameter_mm: float | None
    document_index: int
    document_entry_sha256: str
    identity_sha256: str
    preset: str | None
    pending: bool = False
    """The tool is in the plan's library but not yet in the document: apply
    adds it first (``to_add``) and binds it again."""
    entry: Mapping[str, JSONValue] | None = field(
        default=None, repr=False, compare=False
    )
    """The plan library's entry, kept for a ``pending`` tool."""

    def line(self) -> str:
        preset = f" preset={self.preset!r}" if self.preset else ""
        where = (
            "added to the document by apply"
            if self.pending
            else f"document tool [{self.document_index}]"
        )
        return (
            f"{self.tool_key} -> {where} "
            f"{self.description!r} ({self.fusion_type}){preset}"
        )

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "tool_key": self.tool_key,
            "snapshot_entry": self.snapshot_entry,
            "guid": self.guid,
            "description": self.description,
            "document_index": self.document_index,
            "document_entry_sha256": self.document_entry_sha256,
            "identity_sha256": self.identity_sha256,
            "preset": self.preset,
        }


@dataclass(frozen=True, slots=True)
class ToolProblem:
    """Why a plan tool cannot be bound, with evidence and the next query."""

    code: ToolProblemCode
    message: str
    evidence: Mapping[str, JSONValue]
    next_query: str


def _problem(
    code: ToolProblemCode,
    message: str,
    next_query: str,
    **evidence: JSONValue,
) -> ToolProblem:
    return ToolProblem(code, message, MappingProxyType(evidence), next_query)


def bind_tool(
    tool: PlanTool,
    snapshot: LibrarySnapshot | None,
    document: ToolLibrary,
    *,
    fusion_types: frozenset[str] = frozenset(),
    presets: Sequence[str] = (),
) -> ToolBinding | ToolProblem:
    """Bind ``tool`` through ``snapshot`` to a tool of the live ``document``.

    ``fusion_types`` restricts the native tool type the strategy accepts.
    ``presets`` are the shop's preset names for the strategy's purpose, in
    order; the first one present on the tool is selected, and none present is
    an unknown preset. With no presets configured none is applied.
    """
    src = tool.source
    if not isinstance(src, FusionToolSource):
        return _problem(
            "missing_tool",
            f"Tool {tool.key} was synthesized by the Engine; no shop tool backs it.",
            "Add a matching tool to the library, refresh the upload and plan again.",
            tool_key=tool.key,
            tool_name=tool.assembly.tool_name,
        )
    if snapshot is None or snapshot.tool_library_id != src.tool_library_id:
        return _problem(
            "library_changed",
            f"The plan's tool library {src.tool_library_id} is not a library "
            "snapshot recorded in this workspace.",
            REFRESH_LIBRARY,
            tool_library_id=src.tool_library_id,
            snapshot_library_id=None if snapshot is None else snapshot.tool_library_id,
        )
    if not 0 <= src.entry < len(snapshot.entries):
        return _problem(
            "tool_changed",
            f"Entry {src.entry} is outside the library snapshot "
            f"({len(snapshot.entries)} tools).",
            REFRESH_LIBRARY,
            entry=src.entry,
        )
    entry = snapshot.entries[src.entry]
    mine = identity_sha256(entry)
    if src.guid is not None:
        if entry.get("guid") != src.guid:
            return _problem(
                "tool_changed",
                f"Snapshot entry {src.entry} has GUID {entry.get('guid')!r}, not the "
                f"plan's {src.guid}.",
                REFRESH_LIBRARY,
                entry=src.entry,
            )
        if sum(1 for e in snapshot.entries if e.get("guid") == src.guid) != 1:
            return _problem(
                "tool_changed",
                f"GUID {src.guid} is not unique in the library snapshot.",
                REFRESH_LIBRARY,
                guid=src.guid,
            )
    elif sum(1 for e in snapshot.entries if identity_sha256(e) == mine) != 1:
        return _problem(
            "tool_changed",
            f"Entry {src.entry} has no GUID and is not unique in the snapshot.",
            REFRESH_LIBRARY,
            entry=src.entry,
        )
    kind = tool.assembly.tool_kind
    ftype = _text(entry, "type")
    expected_type = ENGINE_KIND_TO_FUSION_TYPE.get(kind)
    dc = _dc_mm(entry)
    assembly_problems: dict[str, JSONValue] = {}
    if expected_type is not None and ftype != expected_type:
        assembly_problems["type"] = [kind, ftype]
    if fusion_types and ftype not in fusion_types:
        allowed: list[JSONValue] = [t for t in sorted(fusion_types)]
        assembly_problems["strategy_tool_type"] = [allowed, ftype]
    if dc is None or not math.isclose(
        dc, tool.assembly.diameter_mm, abs_tol=DIAMETER_TOLERANCE_MM
    ):
        assembly_problems["diameter_mm"] = [tool.assembly.diameter_mm, dc]
    number = _path(entry, "post-process.number")
    if (
        tool.assembly.number is not None
        and isinstance(number, int | float)
        and not isinstance(number, bool)
        and int(number) != tool.assembly.number
    ):
        assembly_problems["number"] = [tool.assembly.number, int(number)]
    if assembly_problems:
        return _problem(
            "tool_changed",
            f"Plan tool {tool.key} ({tool.assembly.tool_name}) does not match its "
            "library entry.",
            REFRESH_LIBRARY,
            delta=assembly_problems,
        )
    live = _entries(document.json_bytes)
    if src.guid is not None:
        matches = [i for i, e in enumerate(live) if e.get("guid") == src.guid]
    else:
        matches = [i for i, e in enumerate(live) if identity_sha256(e) == mine]
    if not matches:
        return _problem(
            "missing_tool",
            f"No tool in the document library matches {entry.get('description')!r}"
            f" ({src.guid or 'no GUID'}).",
            "recover_changed_library.py  # the plan's library lacks this tool: "
            "plan again with a library that holds it",
            guid=src.guid,
            description=entry.get("description"),
        )
    if len(matches) > 1:
        return _problem(
            "tool_changed",
            f"{len(matches)} document tools match {entry.get('description')!r}.",
            "Remove the duplicate tools from the document library, then preview again.",
            document_indices=list(matches),
        )
    index = matches[0]
    delta = identity_delta(entry, live[index])
    if delta:
        return _problem(
            "tool_changed",
            f"Document tool [{index}] differs from the planned library entry "
            f"{src.entry}: {', '.join(sorted(delta))}.",
            REFRESH_LIBRARY,
            delta=delta,
            document_index=index,
        )
    preset: str | None = None
    if presets:
        names = preset_names(live[index])
        preset = next((p for p in presets if p in names), None)
        if preset is None:
            return _problem(
                "missing_tool",
                f"None of the presets {list(presets)} exists on "
                f"{entry.get('description')!r} (it has {list(names)}).",
                "Fix [library.presets] in shop.toml or add the preset to the tool.",
                presets=list(presets),
                tool_presets=list(names),
            )
    return ToolBinding(
        tool_key=tool.key,
        snapshot_entry=src.entry,
        guid=src.guid,
        description=_text(entry, "description"),
        fusion_type=ftype,
        diameter_mm=dc,
        document_index=index,
        document_entry_sha256=document.entry_sha256(index),
        identity_sha256=mine,
        preset=preset,
    )


def to_add(
    tools: Sequence[PlanTool],
    snapshots: Mapping[ToolLibraryId, LibrarySnapshot],
    document: ToolLibrary,
) -> tuple[Mapping[str, JSONValue], ...]:
    """The library entries ``tools`` name that the document does not hold (by
    GUID), in snapshot order, once each. Entries without a GUID are never
    added (they could not be found again)."""
    have = {t.guid for t in document.tools if t.guid}
    out: dict[str, Mapping[str, JSONValue]] = {}
    for tool in tools:
        src = tool.source
        if not isinstance(src, FusionToolSource) or src.guid is None:
            continue
        snap = snapshots.get(src.tool_library_id)
        if snap is None or not 0 <= src.entry < len(snap.entries):
            continue
        entry = snap.entries[src.entry]
        if entry.get("guid") == src.guid and src.guid not in have:
            out.setdefault(src.guid, entry)
    return tuple(out.values())


def library_json(entries: Sequence[Mapping[str, JSONValue]]) -> bytes:
    """A Fusion tool-library JSON holding exactly ``entries``."""
    return json.dumps({"data": [dict(e) for e in entries]}).encode("utf-8")


def with_entries(
    document: ToolLibrary, entries: Sequence[Mapping[str, JSONValue]]
) -> ToolLibrary:
    """``document`` as it reads once ``entries`` are added after its tools."""
    if not entries:
        return document
    data = [dict(e) for e in _entries(document.json_bytes)] + [dict(e) for e in entries]
    text = json.dumps({"data": data})
    return ToolLibrary.decode(
        {
            "source": document.source,
            "url": document.url,
            "json": text,
            "sha256": sha256_hex(text.encode("utf-8")),
        }
    )


__all__ = [
    "DIAMETER_TOLERANCE_MM",
    "ENGINE_KIND_TO_FUSION_TYPE",
    "FUSION_NORMALIZED_FIELDS",
    "IDENTITY_FIELDS",
    "LibrarySnapshot",
    "ToolBinding",
    "ToolProblem",
    "ToolProblemCode",
    "bind_tool",
    "identity",
    "identity_delta",
    "identity_sha256",
    "library_json",
    "preset_names",
    "to_add",
    "with_entries",
]
