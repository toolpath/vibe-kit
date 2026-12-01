"""JSON round trip of :class:`PartMaps` and :class:`RegionMatches`.

The workspace stores maps under their keys and serves them again only while
the keys are unchanged. Decoding validates every field; anything unreadable
raises ``DecodeError`` and the caller recomputes.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Mapping
from types import MappingProxyType

from camkit._json import (
    JSONValue,
    arr,
    boolean,
    integer,
    items,
    number,
    obj,
    opt,
    string,
)
from camkit._json import field as required
from camkit.geometry import Frame, Vec3
from camkit.ids import ActionId, FeatureTag, NativeOperationId, RegionIndex, ToolKey

from .build import PartMaps
from .evidence import CONFIDENCES, METHODS, Confidence, Evidence, Link, LinkMap, Method
from .records import (
    DocumentToolRef,
    LibraryEntryRef,
    MapKeys,
    SupportGeometry,
    SupportKind,
)
from .regions import FaceVote, RegionMatch, RegionMatches
from .support import SupportSet

FORMAT = 1

_CONFIDENCE: Mapping[str, Confidence] = {c: c for c in CONFIDENCES}
_METHOD: Mapping[str, Method] = {m: m for m in METHODS}
_KINDS: tuple[SupportKind, ...] = (
    "machined_faces",
    "containment",
    "walls",
    "outlines",
    "edges",
    "bounds",
    "holes",
    "stock_box",
    "wcs",
    "tool_axis",
)
_KIND: Mapping[str, SupportKind] = {k: k for k in _KINDS}


def _choice[T](table: Mapping[str, T], value: object, path: str) -> T:
    s = string(value, path)
    if s not in table:
        raise ValueError(f"{path}: unknown value {s!r}")
    return table[s]


def _vec(v: Vec3) -> list[JSONValue]:
    return [v.x, v.y, v.z]


def _vec_of(value: object, path: str) -> Vec3:
    return Vec3.of(items(value, path, number), field=path)


# ----------------------------------------------------------------- evidence


def _evidence(e: Evidence) -> JSONValue:
    return [e.method, e.confidence, e.note, {k: v for k, v in e.measures.items()}]


def _evidence_of(value: object, path: str) -> Evidence:
    row = arr(value, path)
    if len(row) != 4:
        raise ValueError(f"{path}: expected 4 values")
    measures = obj(row[3], f"{path}[3]")
    return Evidence(
        _choice(_METHOD, row[0], f"{path}[0]"),
        _choice(_CONFIDENCE, row[1], f"{path}[1]"),
        string(row[2], f"{path}[2]"),
        MappingProxyType({k: number(v, f"{path}[3].{k}") for k, v in measures.items()}),
    )


type Encode[K] = Callable[[K], JSONValue]
type Decode[K] = Callable[[object, str], K]


def _map[S: Hashable, T: Hashable](
    m: LinkMap[S, T], enc_s: Encode[S], enc_t: Encode[T]
) -> JSONValue:
    return {
        "label": m.label,
        "sources": [enc_s(s) for s in m.sources],
        "targets": [enc_t(t) for t in m.targets],
        "links": [
            [enc_s(x.source), enc_t(x.target), [_evidence(e) for e in x.evidence]]
            for x in m
        ],
    }


def _map_of[S: Hashable, T: Hashable](
    value: object, path: str, dec_s: Decode[S], dec_t: Decode[T]
) -> LinkMap[S, T]:
    d = obj(value, path)
    links: list[Link[S, T]] = []
    for i, raw in enumerate(arr(required(d, "links", path, _raw), f"{path}.links")):
        row = arr(raw, f"{path}.links[{i}]")
        if len(row) != 3:
            raise ValueError(f"{path}.links[{i}]: expected 3 values")
        links.append(
            Link(
                dec_s(row[0], f"{path}.links[{i}][0]"),
                dec_t(row[1], f"{path}.links[{i}][1]"),
                items(row[2], f"{path}.links[{i}][2]", _evidence_of),
            )
        )
    return LinkMap(
        links,
        label=required(d, "label", path, string),
        sources=items(required(d, "sources", path, _raw), f"{path}.sources", dec_s),
        targets=items(required(d, "targets", path, _raw), f"{path}.targets", dec_t),
    )


def _raw(value: object, path: str) -> object:
    return value


def _int_key(value: int) -> JSONValue:
    return value


def _str_key(value: str) -> JSONValue:
    return value


def _region(value: object, path: str) -> RegionIndex:
    return RegionIndex(integer(value, path))


def _op(value: object, path: str) -> NativeOperationId:
    return NativeOperationId(integer(value, path))


def _tag(value: object, path: str) -> FeatureTag:
    return FeatureTag(string(value, path))


def _action(value: object, path: str) -> ActionId:
    return ActionId(string(value, path))


def _tool(value: object, path: str) -> ToolKey:
    return ToolKey(string(value, path))


def _entry(e: LibraryEntryRef) -> JSONValue:
    return {"tool_library_id": e.tool_library_id, "entry": e.entry, "guid": e.guid}


def _entry_of(value: object, path: str) -> LibraryEntryRef:
    d = obj(value, path)
    return LibraryEntryRef(
        required(d, "tool_library_id", path, string),
        required(d, "entry", path, integer),
        opt(d, "guid", path, string),
    )


def _doc(t: DocumentToolRef) -> JSONValue:
    return {
        "index": t.index,
        "guid": t.guid,
        "number": t.number,
        "description": t.description,
    }


def _doc_of(value: object, path: str) -> DocumentToolRef:
    d = obj(value, path)
    return DocumentToolRef(
        required(d, "index", path, integer),
        opt(d, "guid", path, string),
        opt(d, "number", path, integer),
        opt(d, "description", path, string),
    )


# ------------------------------------------------------------------ regions


def regions_to_json(matches: RegionMatches) -> JSONValue:
    return [
        {
            "region": m.region,
            "shape_kind": m.shape_kind,
            "area_mm2": m.area_mm2,
            "split_origin": m.split_origin,
            "samples": m.samples,
            "votes": [
                [
                    v.face_index,
                    v.fraction,
                    v.samples,
                    v.max_distance_mm,
                    v.mean_distance_mm,
                ]
                for v in m.votes
            ],
            "unmatched_fraction": m.unmatched_fraction,
            "confidence": m.confidence,
            "method": m.method,
            "faces": list(m.faces),
            "notes": list(m.notes),
        }
        for m in matches
    ]


def _vote(value: object, path: str) -> FaceVote:
    row = arr(value, path)
    if len(row) != 5:
        raise ValueError(f"{path}: expected 5 values")
    return FaceVote(
        integer(row[0], path),
        number(row[1], path),
        integer(row[2], path),
        number(row[3], path),
        number(row[4], path),
    )


def regions_from_json(value: object) -> RegionMatches:
    def one(v: object, p: str) -> RegionMatch:
        d = obj(v, p)
        return RegionMatch(
            region=RegionIndex(required(d, "region", p, integer)),
            shape_kind=required(d, "shape_kind", p, string),
            area_mm2=required(d, "area_mm2", p, number),
            split_origin=required(d, "split_origin", p, integer),
            samples=required(d, "samples", p, integer),
            votes=items(required(d, "votes", p, _raw), f"{p}.votes", _vote),
            unmatched_fraction=required(d, "unmatched_fraction", p, number),
            confidence=_choice(_CONFIDENCE, d.get("confidence"), f"{p}.confidence"),
            method=_choice(_METHOD, d.get("method"), f"{p}.method"),
            faces=items(required(d, "faces", p, _raw), f"{p}.faces", integer),
            notes=items(required(d, "notes", p, _raw), f"{p}.notes", string),
        )

    return RegionMatches(items(value, "regions", one))


# ------------------------------------------------------------------ support


def _frame(f: Frame | None) -> JSONValue:
    if f is None:
        return None
    return {
        "origin": _vec(f.origin),
        "x_axis": _vec(f.x_axis),
        "z_axis": _vec(f.z_axis),
    }


def _frame_of(value: object, path: str) -> Frame:
    d = obj(value, path)
    return Frame(
        required(d, "origin", path, _vec_of),
        required(d, "x_axis", path, _vec_of),
        required(d, "z_axis", path, _vec_of),
    )


def _support(s: SupportGeometry) -> JSONValue:
    return {
        "support_id": s.support_id,
        "action_id": s.action_id,
        "kind": s.kind,
        "source": s.source,
        "points_world": [_vec(p) for p in s.points_world],
        "closed": s.closed,
        "faces": list(s.faces),
        "frame_world": _frame(s.frame_world),
        "direction_world": None
        if s.direction_world is None
        else _vec(s.direction_world),
        "evidence": _evidence(s.evidence),
    }


def _support_of(value: object, path: str) -> SupportGeometry:
    d = obj(value, path)
    return SupportGeometry(
        support_id=required(d, "support_id", path, string),
        action_id=ActionId(required(d, "action_id", path, string)),
        kind=_choice(_KIND, d.get("kind"), f"{path}.kind"),
        source=required(d, "source", path, string),
        points_world=items(
            required(d, "points_world", path, _raw), f"{path}.points_world", _vec_of
        ),
        closed=required(d, "closed", path, boolean),
        faces=items(required(d, "faces", path, _raw), f"{path}.faces", integer),
        frame_world=opt(d, "frame_world", path, _frame_of),
        direction_world=opt(d, "direction_world", path, _vec_of),
        evidence=required(d, "evidence", path, _evidence_of),
    )


# --------------------------------------------------------------- part maps


def to_json(m: PartMaps) -> JSONValue:
    return {
        "format": FORMAT,
        "keys": m.keys.to_json(),
        "regions": regions_to_json(m.regions),
        "feature_regions": _map(m.feature_regions, _str_key, _int_key),
        "feature_faces": _map(m.feature_faces, _str_key, _int_key),
        "action_features": _map(m.action_features, _str_key, _str_key),
        "action_regions": _map(m.action_regions, _str_key, _int_key),
        "action_faces": _map(m.action_faces, _str_key, _int_key),
        "action_tools": _map(m.action_tools, _str_key, _str_key),
        "action_operations": _map(m.action_operations, _str_key, _int_key),
        "setup_setups": _map(m.setup_setups, _int_key, _int_key),
        "tool_entries": _map(m.tool_entries, _str_key, _entry),
        "tool_document": _map(m.tool_document, _str_key, _doc),
        "tool_operations": _map(m.tool_operations, _str_key, _int_key),
        "support": [_support(s) for s in m.support],
        "labels": {k: v for k, v in m.labels.items()},
        "missing": list(m.missing),
        "notes": list(m.notes),
    }


def from_json(value: object) -> PartMaps:
    """Decode stored maps; raises ``DecodeError``/``ValueError`` when unreadable."""
    d = obj(value, "maps")
    if required(d, "format", "maps", integer) != FORMAT:
        raise ValueError("maps: another storage format")
    regions = regions_from_json(required(d, "regions", "maps", _raw))
    labels = obj(required(d, "labels", "maps", _raw), "maps.labels")
    return PartMaps(
        keys=MapKeys.from_json(d.get("keys")),
        regions=regions,
        region_faces=regions.links(),
        feature_regions=_map_of(
            d.get("feature_regions"), "feature_regions", _tag, _region
        ),
        feature_faces=_map_of(d.get("feature_faces"), "feature_faces", _tag, integer),
        action_features=_map_of(
            d.get("action_features"), "action_features", _action, _tag
        ),
        action_regions=_map_of(
            d.get("action_regions"), "action_regions", _action, _region
        ),
        action_faces=_map_of(d.get("action_faces"), "action_faces", _action, integer),
        action_tools=_map_of(d.get("action_tools"), "action_tools", _action, _tool),
        action_operations=_map_of(
            d.get("action_operations"), "action_operations", _action, _op
        ),
        setup_setups=_map_of(d.get("setup_setups"), "setup_setups", integer, _op),
        tool_entries=_map_of(d.get("tool_entries"), "tool_entries", _tool, _entry_of),
        tool_document=_map_of(d.get("tool_document"), "tool_document", _tool, _doc_of),
        tool_operations=_map_of(
            d.get("tool_operations"), "tool_operations", _tool, _op
        ),
        support=SupportSet(
            items(required(d, "support", "maps", _raw), "maps.support", _support_of)
        ),
        labels=MappingProxyType(
            {k: string(v, f"maps.labels.{k}") for k, v in labels.items()}
        ),
        missing=items(required(d, "missing", "maps", _raw), "maps.missing", string),
        notes=items(required(d, "notes", "maps", _raw), "maps.notes", string),
    )


__all__ = ["from_json", "regions_from_json", "regions_to_json", "to_json"]
