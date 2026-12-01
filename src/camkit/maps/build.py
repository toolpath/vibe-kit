"""``PartMaps``: every Toolpath <-> Fusion map of one plan on one captured body.

Build with :func:`build_part_maps` (pure) or ``Workspace.maps`` (reads Fusion
and the Engine, caches in the workspace). Ask with the views:

    maps.face(10).summary()        regions, features, actions, operations
    maps.action(action_id)         features, regions, faces, tool, operations, support
    maps.region(3), maps.feature(tag), maps.operation(op_id), maps.tool(key_or_guid)

Each map is also a :class:`~camkit.maps.evidence.LinkMap` with ``forward`` and
``reverse``. Nothing raises on an unknown id or an ambiguous join.
"""

from __future__ import annotations

from collections.abc import Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Protocol

from camkit._json import JSONValue
from camkit.cam_export import CamExport
from camkit.cam_export.translate import join_plan
from camkit.engine import Feature, Plan, Report, TrimmedFeature
from camkit.engine.records import FusionToolSource
from camkit.errors import CamKitError
from camkit.fusion.records import CamTree, FaceSet, SetupRecord, ToolLibrary
from camkit.geometry import RigidTransform
from camkit.ids import ActionId, FeatureTag, NativeOperationId, RegionIndex, ToolKey

from .evidence import (
    Confidence,
    Evidence,
    Link,
    LinkMap,
    at_least,
    cap,
    worst,
)
from .records import (
    DocumentToolRef,
    FeatureFaces,
    LibraryEntryRef,
    MapKeys,
    NativeRecord,
    ToolMatch,
)
from .regions import RegionMatches
from .step_faces import SheetFaceMatch
from .support import SupportSet, support_geometry

SETUP_ANGLE_DEG = 0.1
"""A Fusion setup's WCS Z this close to a plan setup's direction matches it."""


# ---------------------------------------------------------------- views


@dataclass(frozen=True, slots=True)
class Related:
    """One object a view's subject is linked to."""

    kind: str
    id: str
    label: str
    confidence: Confidence
    why: str

    def line(self) -> str:
        label = f" {self.label}" if self.label else ""
        return f"{self.kind} {self.id}{label}: {self.confidence} ({self.why})"

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "kind": self.kind,
            "id": self.id,
            "label": self.label,
            "confidence": self.confidence,
            "why": self.why,
        }


@dataclass(frozen=True, slots=True)
class View:
    """Everything linked to one subject, both directions, best first per kind."""

    subject: str
    related: tuple[Related, ...]
    notes: tuple[str, ...] = ()

    def of_kind(self, kind: str) -> tuple[Related, ...]:
        return tuple(r for r in self.related if r.kind == kind)

    def ids(self, kind: str, floor: Confidence = "low") -> tuple[str, ...]:
        """Ids of one kind linked at ``floor`` or better."""
        return tuple(r.id for r in self.of_kind(kind) if at_least(r.confidence, floor))

    def summary(self, limit: int = 10) -> str:
        lines = [self.subject]
        kinds = list(dict.fromkeys(r.kind for r in self.related))
        for kind in kinds:
            rows = self.of_kind(kind)
            plural = kind[:-1] + "ies" if kind.endswith("y") else kind + "s"
            lines.append(f"  {plural.replace('_', ' ')} ({len(rows)}):")
            lines += [f"    {r.line()}" for r in rows[: max(0, limit)]]
            if len(rows) > limit:
                lines.append(f"    ... {len(rows) - limit} more")
        if not self.related:
            lines.append("  nothing linked")
        lines += [f"  note: {n}" for n in self.notes]
        return "\n".join(lines)

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "subject": self.subject,
            "related": [r.to_json() for r in self.related],
            "notes": list(self.notes),
        }


def _why(evidence: Sequence[Evidence]) -> str:
    return "; ".join(e.method + (f" {e.note}" if e.note else "") for e in evidence[:3])


# ----------------------------------------------------------------- maps


class _Summarized(Protocol):
    def __len__(self) -> int: ...
    def summary(self, limit: int = 10) -> str: ...


@dataclass(frozen=True, slots=True)
class PartMaps:
    """The forward and reverse maps of one plan on one captured body.

    ``keys`` records what they were computed from; :meth:`stale` compares them
    with the current keys. ``missing`` says which inputs were absent and what
    that costs. Faces are indices of the captured body's ``FaceSet`` at
    ``keys.body_revision``; operations and setups are Fusion native ids.
    """

    keys: MapKeys
    regions: RegionMatches
    region_faces: LinkMap[RegionIndex, int]
    feature_regions: LinkMap[FeatureTag, RegionIndex]
    feature_faces: LinkMap[FeatureTag, int]
    action_features: LinkMap[ActionId, FeatureTag]
    action_regions: LinkMap[ActionId, RegionIndex]
    action_faces: LinkMap[ActionId, int]
    action_tools: LinkMap[ActionId, ToolKey]
    action_operations: LinkMap[ActionId, NativeOperationId]
    setup_setups: LinkMap[int, NativeOperationId]
    tool_entries: LinkMap[ToolKey, LibraryEntryRef]
    tool_document: LinkMap[ToolKey, DocumentToolRef]
    tool_operations: LinkMap[ToolKey, NativeOperationId]
    support: SupportSet
    labels: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    missing: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    def __repr__(self) -> str:
        return (
            f"PartMaps(plan={self.keys.plan_id} revision={self.keys.body_revision} "
            f"regions={len(self.regions)} links={self.link_count()})"
        )

    def link_count(self) -> int:
        return sum(len(m) for m in self._maps())

    def _maps(self) -> tuple[_Summarized, ...]:
        return (
            self.region_faces,
            self.feature_regions,
            self.feature_faces,
            self.action_features,
            self.action_regions,
            self.action_faces,
            self.action_tools,
            self.action_operations,
            self.setup_setups,
            self.tool_entries,
            self.tool_document,
            self.tool_operations,
        )

    # ----------------------------------------------------------- staleness

    def stale(self, current: MapKeys) -> tuple[str, ...]:
        """Keys that changed since these maps were computed (empty: fresh)."""
        return self.keys.differences(current)

    def require_fresh(self, current: MapKeys) -> PartMaps:
        """``self``, or ``CamKitError("stale_map")`` naming the changed keys."""
        changed = self.stale(current)
        if changed:
            raise CamKitError(
                "stale_map",
                "These maps were computed from other inputs ("
                + ", ".join(changed)
                + "); build them again with job.maps(...).",
                details={"changed": ", ".join(changed)},
            )
        return self

    # --------------------------------------------------------------- views

    def _label(self, kind: str, ident: object) -> str:
        return self.labels.get(f"{kind}:{ident}", "")

    def _rel(
        self, kind: str, ident: object, confidence: Confidence, why: str
    ) -> Related:
        return Related(kind, str(ident), self._label(kind, ident), confidence, why)

    def region(self, idx: int) -> View:
        r = RegionIndex(idx)
        match = self.regions.get(r)
        rel = [
            self._rel("face", x.target, x.confidence, _why(x.evidence))
            for x in self.region_faces.forward(r)
        ]
        rel += [
            self._rel("feature", x.source, x.confidence, _why(x.evidence))
            for x in self.feature_regions.reverse(r)
        ]
        rel += [
            self._rel("action", x.source, x.confidence, _why(x.evidence))
            for x in self.action_regions.reverse(r)
        ]
        subject = f"region {idx}" + (
            f" ({match.line()})" if match is not None else " (unknown)"
        )
        return View(subject, tuple(rel), match.notes if match is not None else ())

    def face(self, index: int) -> View:
        rel = [
            self._rel("region", x.source, x.confidence, _why(x.evidence))
            for x in self.region_faces.reverse(index)
        ]
        rel += [
            self._rel("feature", x.source, x.confidence, _why(x.evidence))
            for x in self.feature_faces.reverse(index)
        ]
        actions = self.action_faces.reverse(index)
        rel += [
            self._rel("action", x.source, x.confidence, _why(x.evidence))
            for x in actions
        ]
        ops: dict[NativeOperationId, tuple[Confidence, str]] = {}
        for a in actions:
            for o in self.action_operations.forward(a.source):
                c = worst((a.confidence, o.confidence))
                if o.target not in ops or at_least(c, ops[o.target][0]):
                    ops[o.target] = (c, f"via action {a.source}")
        rel += [self._rel("operation", k, c, w) for k, (c, w) in ops.items()]
        rel += [
            self._rel("support", s.support_id, s.evidence.confidence, s.source)
            for s in self.support
            if index in s.faces
        ]
        return View(f"face {index}" + _suffix(self._label("face", index)), tuple(rel))

    def feature(self, tag: str) -> View:
        t = FeatureTag(tag)
        rel = [
            self._rel("region", x.target, x.confidence, _why(x.evidence))
            for x in self.feature_regions.forward(t)
        ]
        rel += [
            self._rel("face", x.target, x.confidence, _why(x.evidence))
            for x in self.feature_faces.forward(t)
        ]
        rel += [
            self._rel("action", x.source, x.confidence, _why(x.evidence))
            for x in self.action_features.reverse(t)
        ]
        return View(f"feature {tag}" + _suffix(self._label("feature", tag)), tuple(rel))

    def action(self, action_id: str) -> View:
        a = ActionId(action_id)
        rel = [
            self._rel("feature", x.target, x.confidence, _why(x.evidence))
            for x in self.action_features.forward(a)
        ]
        rel += [
            self._rel("region", x.target, x.confidence, _why(x.evidence))
            for x in self.action_regions.forward(a)
        ]
        rel += [
            self._rel("face", x.target, x.confidence, _why(x.evidence))
            for x in self.action_faces.forward(a)
        ]
        rel += [
            self._rel("tool", x.target, x.confidence, _why(x.evidence))
            for x in self.action_tools.forward(a)
        ]
        rel += [
            self._rel("operation", x.target, x.confidence, _why(x.evidence))
            for x in self.action_operations.forward(a)
        ]
        rel += [
            self._rel("support", s.support_id, s.evidence.confidence, s.source)
            for s in self.support.of(a)
        ]
        return View(
            f"action {action_id}" + _suffix(self._label("action", action_id)),
            tuple(rel),
        )

    def operation(self, operation_id: int) -> View:
        o = NativeOperationId(operation_id)
        rel = [
            self._rel("action", x.source, x.confidence, _why(x.evidence))
            for x in self.action_operations.reverse(o)
        ]
        rel += [
            self._rel("setup", x.source, x.confidence, _why(x.evidence))
            for x in self.setup_setups.reverse(o)
        ]
        rel += [
            self._rel("tool", x.source, x.confidence, _why(x.evidence))
            for x in self.tool_operations.reverse(o)
        ]
        faces: dict[int, tuple[Confidence, str]] = {}
        for a in self.action_operations.reverse(o):
            for f in self.action_faces.forward(a.source):
                c = worst((a.confidence, f.confidence))
                if f.target not in faces or at_least(c, faces[f.target][0]):
                    faces[f.target] = (c, f"via action {a.source}")
        rel += [self._rel("face", k, c, w) for k, (c, w) in sorted(faces.items())]
        return View(
            f"operation {operation_id}"
            + _suffix(self._label("operation", operation_id)),
            tuple(rel),
        )

    def setup(self, idx: int) -> View:
        rel = [
            self._rel("fusion_setup", x.target, x.confidence, _why(x.evidence))
            for x in self.setup_setups.forward(idx)
        ]
        return View(f"setup {idx}" + _suffix(self._label("setup", idx)), tuple(rel))

    def tool(self, key_or_guid: str) -> View:
        """A plan tool key, or a Fusion tool GUID (reverse: its plan keys)."""
        keys = (
            [ToolKey(key_or_guid)]
            if self.tool_entries.forward(ToolKey(key_or_guid))
            or self.action_tools.reverse(ToolKey(key_or_guid))
            else []
        )
        rel: list[Related] = []
        if not keys:
            for ref in self.tool_document.targets:
                if ref.guid == key_or_guid:
                    for x in self.tool_document.reverse(ref):
                        keys.append(x.source)
                        rel.append(
                            self._rel("tool", x.source, x.confidence, _why(x.evidence))
                        )
        for k in keys:
            rel += [
                self._rel("library_entry", x.target, x.confidence, _why(x.evidence))
                for x in self.tool_entries.forward(k)
            ]
            rel += [
                self._rel("document_tool", x.target, x.confidence, _why(x.evidence))
                for x in self.tool_document.forward(k)
            ]
            rel += [
                self._rel("operation", x.target, x.confidence, _why(x.evidence))
                for x in self.tool_operations.forward(k)
            ]
            rel += [
                self._rel("action", x.source, x.confidence, _why(x.evidence))
                for x in self.action_tools.reverse(k)
            ]
        return View(f"tool {key_or_guid}", tuple(rel))

    # ------------------------------------------------------------- summary

    def summary(self, limit: int = 10) -> str:
        counts: dict[Confidence, int] = {}
        for r in self.regions:
            counts[r.confidence] = counts.get(r.confidence, 0) + 1
        regions = ", ".join(f"{n} {c}" for c, n in counts.items()) or "none"
        lines = [
            f"maps of plan {self.keys.plan_id} on body revision "
            f"{self.keys.body_revision}: {len(self.regions)} regions ({regions})",
        ]
        for m in self._maps():
            lines.append("  " + m.summary(0).splitlines()[0])
        lines.append(f"  support geometry: {len(self.support)} items")
        lines += [f"  missing: {m}" for m in self.missing]
        lines += [f"  note: {n}" for n in self.notes[: max(0, limit)]]
        return "\n".join(lines)


def _suffix(label: str) -> str:
    return f" ({label})" if label else ""


# --------------------------------------------------------------- building


def _compose[A: Hashable, B: Hashable, C: Hashable](
    first: LinkMap[A, B],
    second: LinkMap[B, C],
    *,
    label: str,
    sources: Iterable[A] = (),
    ceiling: Confidence = "exact",
) -> LinkMap[A, C]:
    """``first`` then ``second``; a path is as sure as its weaker link."""
    out: list[Link[A, C]] = []
    for x in first:
        for y in second.forward(x.target):
            c = cap(worst((x.confidence, y.confidence)), ceiling)
            out.append(
                Link(
                    x.source,
                    y.target,
                    (
                        Evidence.of(
                            "composed", c, f"via {x.target} ({_why(y.evidence)})"
                        ),
                    ),
                )
            )
    return LinkMap(_best_path(out), label=label, sources=sources)


def _best_path[A: Hashable, C: Hashable](links: list[Link[A, C]]) -> list[Link[A, C]]:
    """One evidence item per (source, target): the best path's."""
    chosen: dict[tuple[A, C], Link[A, C]] = {}
    for x in links:
        key = (x.source, x.target)
        if key not in chosen or (
            at_least(x.confidence, chosen[key].confidence)
            and (x.confidence != chosen[key].confidence)
        ):
            chosen[key] = x
    return list(chosen.values())


def _features(report: Report, plan: Plan) -> dict[FeatureTag, Feature | TrimmedFeature]:
    out: dict[FeatureTag, Feature | TrimmedFeature] = {}
    for f in report.features:
        out.setdefault(f.tag, f)
    for t in plan.trimmed_features:
        out.setdefault(t.tag, t)
    return out


def build_part_maps(
    *,
    keys: MapKeys,
    report: Report,
    plan: Plan,
    faces: FaceSet | None = None,
    regions: RegionMatches | None = None,
    placement: RigidTransform | None = None,
    export: CamExport | None = None,
    bindings: Sequence[FeatureFaces] = (),
    tool_matches: Sequence[ToolMatch] = (),
    document_tools: ToolLibrary | None = None,
    cam_tree: CamTree | None = None,
    fusion_setups: Sequence[SetupRecord] = (),
    natives: Sequence[NativeRecord] = (),
    workspace_id: str | None = None,
    missing: Sequence[str] = (),
) -> PartMaps:
    """Build every map from what is at hand; absent inputs leave maps empty
    and are named in ``missing``. Never raises for ambiguity."""
    notes: list[str] = []
    gaps = list(missing)
    labels: dict[str, str] = {}
    regions = regions if regions is not None else RegionMatches(())
    if not regions:
        gaps.append(
            "region -> face: no region matches (needs the analysis mesh and the "
            "Fusion faces), so faces join nothing"
        )
    region_faces = regions.links()
    if faces is not None:
        for face in faces:
            labels[f"face:{face.index}"] = (
                f"{face.surface_type} {face.area_mm2:.4g} mm²"
            )
    for r in report.regions:
        labels[f"region:{r.idx}"] = f"{r.shape_kind} {r.area_mm2:.4g} mm²"

    # ---- features <-> regions (exact: the Engine's regionIdxs)
    features = _features(report, plan)
    verified = plan.region_space_verified
    if not verified:
        notes.append(
            "the plan's region space is not verified against the report "
            "(preparation id or kernel differ): plan-side region links are low"
        )
    fr: list[Link[FeatureTag, RegionIndex]] = []
    for tag, f in features.items():
        trimmed = isinstance(f, TrimmedFeature)
        labels[f"feature:{tag}"] = f"{f.feature_type}" + (
            " (trimmed)" if trimmed else ""
        )
        conf: Confidence = "exact" if verified or not trimmed else "low"
        why = "plan trimmedFeatures regionIdxs" if trimmed else "report regionIdxs"
        fr += [
            Link(tag, r, (Evidence.of("engine_ids", conf, why),)) for r in f.region_idxs
        ]
    feature_regions = LinkMap(fr, label="feature -> region", sources=features)

    # ---- features <-> faces: composed, plus the binders' own evidence
    area = {r.idx: r.area_mm2 for r in report.regions}
    composed = _compose(feature_regions, region_faces, label="feature -> face")
    ff: list[Link[FeatureTag, int]] = []
    for x in composed:
        regs = features[x.source].region_idxs
        total = sum(area.get(r, 0.0) for r in regs)
        on = sum(
            area.get(r, 0.0)
            for r in regs
            if x.target in region_faces.targets_of(r, "ambiguous")
        )
        e = x.evidence[0]
        ff.append(
            Link(
                x.source,
                x.target,
                (
                    Evidence.of(
                        e.method,
                        e.confidence,
                        e.note,
                        area_fraction=on / total if total else 0.0,
                    ),
                ),
            )
        )
    for b in bindings:
        if b.status != "bound":
            notes.append(f"{b.binder} binder: feature {b.tag} {b.status} ({b.note})")
            continue
        mapped = set(composed.targets_of(b.tag, "ambiguous"))
        bound = set(b.faces)
        if not mapped or mapped == bound:
            agree = "agrees with the region map"
        elif bound < mapped:
            agree = (
                f"a subset of the region map's {sorted(mapped)} (the binder "
                "selects only what the strategy cuts)"
            )
        else:
            agree = f"disagrees with the region map's {sorted(mapped)}"
            notes.append(
                f"feature {b.tag}: {b.binder} binder faces {sorted(bound)} {agree}"
            )
        ff += [
            Link(
                b.tag,
                f,
                (
                    Evidence.of(
                        "datasheet_binding", "high", f"{b.binder} binder; {agree}"
                    ),
                ),
            )
            for f in b.faces
        ]
    feature_faces = LinkMap(ff, label="feature -> face", sources=features)

    # ---- actions <-> features, regions, tools
    af: list[Link[ActionId, FeatureTag]] = []
    ar: list[Link[ActionId, RegionIndex]] = []
    at: list[Link[ActionId, ToolKey]] = []
    actions = list(plan.actions)
    for a in actions:
        labels[f"action:{a.action_id}"] = f"{a.intent} setup {a.setup_idx} #{a.idx}"
        if a.tool_key is not None:
            at.append(
                Link(
                    a.action_id,
                    a.tool_key,
                    (Evidence.of("engine_ids", "exact", "action toolKey"),),
                )
            )
        if not a.feature_tags:
            notes.append(
                f"action {a.action_id} ({a.intent}) names no features (whole-part): "
                "no region or face links without the Engine's action regions"
            )
        for tag in a.feature_tags:
            held = features.get(tag)
            if held is None:
                notes.append(
                    f"action {a.action_id}: feature tag {tag} is in neither the report nor trimmed features"
                )
                continue
            af.append(
                Link(
                    a.action_id,
                    tag,
                    (Evidence.of("engine_ids", "exact", "action featureTags"),),
                )
            )
            conf = "medium" if verified else "low"
            ar += [
                Link(
                    a.action_id,
                    r,
                    (
                        Evidence.of(
                            "union_of_features",
                            conf,
                            f"region of feature {tag}; the Engine states no action regions",
                        ),
                    ),
                )
                for r in held.region_idxs
            ]
    action_ids = [a.action_id for a in actions]
    action_features = LinkMap(af, label="action -> feature", sources=action_ids)
    action_regions = LinkMap(ar, label="action -> region", sources=action_ids)
    action_tools = LinkMap(at, label="action -> tool", sources=action_ids)

    # ---- support geometry and sheets (CAM export)
    joins: dict[int, ActionId] = {}
    problems: dict[int, str] = {}
    if export is not None:
        for j in join_plan(export, plan):
            if j.action_id is not None:
                joins[j.export_index] = j.action_id
                if j.problem:
                    problems[j.export_index] = j.problem
    else:
        gaps.append(
            "cam_export: none cached for this plan, so no machined-face sheets, "
            "curves, WCS or stock box (Engine.toolpaths(plan) is metered; call it "
            "explicitly, then build the maps again)"
        )
    support, sheets = support_geometry(
        plan,
        placement if placement is not None else RigidTransform.identity(),
        export=export,
        joins=joins,
        join_problems=problems,
        faces=faces,
    )
    if placement is None:
        notes.append("no capture placement: support geometry is in part space")

    # ---- actions <-> faces: composed regions, plus sheets
    afc = _compose(
        action_regions, region_faces, label="action -> face", ceiling="medium"
    )
    acts: list[Link[ActionId, int]] = list(afc)
    for action_id, matches in sheets.items():
        acts += _sheet_links(
            action_id, matches, problems_for=action_id in {joins[i] for i in problems}
        )
    action_faces = LinkMap(acts, label="action -> face", sources=action_ids)

    # ---- tools
    tool_entries, tool_document, tool_operations = _tool_maps(
        plan, tool_matches, document_tools, cam_tree, labels
    )

    # ---- operations and setups
    action_operations, setup_setups = _native_maps(
        plan,
        cam_tree,
        natives,
        fusion_setups,
        placement,
        tool_document,
        setup_of={a.action_id: a.setup_idx for a in actions},
        tool_of={a.action_id: a.tool_key for a in actions},
        intent_of={a.action_id: a.intent for a in actions},
        workspace_id=workspace_id,
        labels=labels,
        notes=notes,
    )
    if cam_tree is None:
        gaps.append("operations: no CAM tree read, so no action <-> operation links")
    if document_tools is None:
        gaps.append(
            "tools: no document library read, so no plan tool <-> Fusion tool links"
        )

    return PartMaps(
        keys=keys,
        regions=regions,
        region_faces=region_faces,
        feature_regions=feature_regions,
        feature_faces=feature_faces,
        action_features=action_features,
        action_regions=action_regions,
        action_faces=action_faces,
        action_tools=action_tools,
        action_operations=action_operations,
        setup_setups=setup_setups,
        tool_entries=tool_entries,
        tool_document=tool_document,
        tool_operations=tool_operations,
        support=support,
        labels=MappingProxyType(labels),
        missing=tuple(gaps),
        notes=tuple(dict.fromkeys(notes)),
    )


def _sheet_links(
    action_id: ActionId, matches: Sequence[SheetFaceMatch], *, problems_for: bool
) -> list[Link[ActionId, int]]:
    out: list[Link[ActionId, int]] = []
    for m in matches:
        if not m.faces:
            continue
        c: Confidence = "high" if len(m.faces) == 1 else "ambiguous"
        if problems_for:
            c = cap(c, "medium")
        out += [
            Link(
                action_id,
                f,
                (
                    Evidence.of(
                        "sheet_geometry",
                        c,
                        f"machined-face sheet face {m.sheet_face} ({m.surface_type})",
                        max_offset_mm=m.max_offset_mm or 0.0,
                    ),
                ),
            )
            for f in m.faces
        ]
    return out


def _tool_maps(
    plan: Plan,
    matches: Sequence[ToolMatch],
    document: ToolLibrary | None,
    tree: CamTree | None,
    labels: dict[str, str],
) -> tuple[
    LinkMap[ToolKey, LibraryEntryRef],
    LinkMap[ToolKey, DocumentToolRef],
    LinkMap[ToolKey, NativeOperationId],
]:
    entries: list[Link[ToolKey, LibraryEntryRef]] = []
    docs: list[Link[ToolKey, DocumentToolRef]] = []
    ops: list[Link[ToolKey, NativeOperationId]] = []
    by_key = {m.tool_key: m for m in matches}
    keys = [t.key for t in plan.tools]

    def doc_ref(index: int) -> DocumentToolRef | None:
        if document is None or not 0 <= index < len(document.tools):
            return None
        t = document.tools[index]
        return DocumentToolRef(index, t.guid, t.number, t.description)

    for t in plan.tools:
        labels[f"tool:{t.key}"] = (
            f"{t.assembly.tool_kind} d={t.assembly.diameter_mm:.4g}"
        )
        src = t.source
        if not isinstance(src, FusionToolSource):
            continue
        entries.append(
            Link(
                t.key,
                LibraryEntryRef(str(src.tool_library_id), src.entry, src.guid),
                (Evidence.of("tool_source", "exact", "plan tools[key].source"),),
            )
        )
        if document is None:
            continue
        m = by_key.get(t.key)
        ref = (
            doc_ref(m.document_index)
            if m is not None and m.document_index is not None
            else None
        )
        if m is not None and m.code is None and ref is not None:
            c: Confidence = "exact" if src.guid is not None else "high"
            why = (
                "GUID and identity fields match the uploaded snapshot (fields Fusion "
                "rewrites ignored)"
                if src.guid is not None
                else "identity fields match (no GUID)"
            )
            docs.append(Link(t.key, ref, (Evidence.of("tool_identity", c, why),)))
            continue
        same_guid = [
            i for i, lt in enumerate(document.tools) if src.guid and lt.guid == src.guid
        ]
        reason = m.note if m is not None else "not bound"
        for i in same_guid:
            r = doc_ref(i)
            if r is not None:
                docs.append(
                    Link(
                        t.key,
                        r,
                        (
                            Evidence.of(
                                "tool_identity",
                                "low" if len(same_guid) == 1 else "ambiguous",
                                f"same GUID, but {m.code if m else 'unbound'}: {reason}",
                            ),
                        ),
                    )
                )
    tool_document = LinkMap(docs, label="plan tool -> document tool", sources=keys)
    if tree is not None and document is not None:
        for x in tool_document:
            ref = x.target
            sha = document.entry_sha256(ref.index)
            for node in tree.operations():
                tool = node.tool
                if tool is None or ref.guid is None or tool.guid != ref.guid:
                    continue
                c = worst(
                    (x.confidence, "exact" if tool.json_sha256 == sha else "high")
                )
                why = (
                    "operation tool GUID and JSON match the document tool"
                    if tool.json_sha256 == sha
                    else "operation tool GUID matches (its JSON differs from the library entry)"
                )
                ops.append(
                    Link(
                        x.source,
                        node.operation_id,
                        (Evidence.of("operation_tool", c, why),),
                    )
                )
    return (
        LinkMap(entries, label="plan tool -> library entry", sources=keys),
        tool_document,
        LinkMap(ops, label="plan tool -> operation", sources=keys),
    )


STRATEGY_INTENTS: Mapping[str, frozenset[str]] = {
    "drill": frozenset({"Spot", "Rough", "Finish"}),
    "adaptive": frozenset({"AdaptiveRough"}),
    "adaptive2d": frozenset({"AdaptiveRough"}),
    "pocket_clearing": frozenset({"Rough", "TraditionalRough"}),
    "pocket2d": frozenset({"Rough", "TraditionalRough"}),
    "face": frozenset({"Rough", "Finish"}),
    "contour2d": frozenset({"Finish", "FinishWall"}),
    "flat": frozenset({"Finish", "FinishFloor"}),
}
"""Fusion strategy -> Engine intents it can realize; used only to narrow
candidates for an operation that names no current action."""


def _native_maps(
    plan: Plan,
    tree: CamTree | None,
    natives: Sequence[NativeRecord],
    fusion_setups: Sequence[SetupRecord],
    placement: RigidTransform | None,
    tool_document: LinkMap[ToolKey, DocumentToolRef],
    *,
    setup_of: Mapping[ActionId, int],
    tool_of: Mapping[ActionId, ToolKey | None],
    intent_of: Mapping[ActionId, str],
    workspace_id: str | None,
    labels: dict[str, str],
    notes: list[str],
) -> tuple[LinkMap[ActionId, NativeOperationId], LinkMap[int, NativeOperationId]]:
    ops: list[Link[ActionId, NativeOperationId]] = []
    sets: list[Link[int, NativeOperationId]] = []
    plan_id = str(plan.plan_id)
    present = {n.operation_id for n in tree} if tree is not None else set()
    stale: dict[NativeOperationId, int] = {}
    """Operations owned by this plan through an action id it no longer lists,
    with the setup their marker names."""

    def forgotten(op: NativeOperationId, action: str, setup_idx: int, via: str) -> None:
        stale[op] = setup_idx
        notes.append(
            f"operation {op} is {via} {action} of this plan, an action the plan no "
            "longer lists (the Engine re-minted its action ids, observed after a "
            "toolpath calculation; apply again to update the record); matched "
            "again by setup, tool and strategy"
        )

    for s in plan.setups:
        labels[f"setup:{s.idx}"] = "direction " + (
            "none"
            if s.direction is None
            else ", ".join(f"{c:.4g}" for c in s.direction)
        )
    by_key = {
        (rec.setup_idx, rec.pass_key): rec.action_id
        for rec in natives
        if rec.plan_id == plan_id and rec.pass_key
    }
    if tree is not None:
        for node in tree:
            labels[f"operation:{node.operation_id}"] = f"{node.kind} {node.path!r}"
            logical = node.attributes.get("logical_id", "")
            parts = logical.split("/")
            if len(parts) < 3 or parts[0] != plan_id or parts[1] != "setup":
                continue
            theirs = node.attributes.get("workspace_id")
            c: Confidence = (
                "exact" if workspace_id is None or theirs == workspace_id else "high"
            )
            why = "toolpath.camkit logical_id" + (
                "" if c == "exact" else f" (stamped by workspace {theirs})"
            )
            try:
                setup_idx = int(parts[2])
            except ValueError:
                continue
            if len(parts) == 3 and node.kind == "setup":
                sets.append(
                    Link(
                        setup_idx,
                        node.operation_id,
                        (Evidence.of("ownership", c, why),),
                    )
                )
            elif len(parts) == 4 and node.kind == "operation":
                # A pass key marker names its action through the record (the
                # action id is re-minted by the Engine); an older marker names
                # the action id itself.
                action = by_key.get((setup_idx, parts[3]))
                if action is not None:
                    why += f" {parts[3]} (record's action id)"
                else:
                    action = parts[3]
                if action and ActionId(action) in setup_of:
                    ev = (Evidence.of("ownership", c, why),)
                    ops.append(Link(ActionId(action), node.operation_id, ev))
                else:
                    forgotten(node.operation_id, parts[3], setup_idx, "owned by")
    for rec in natives:
        if rec.plan_id != plan_id or rec.state not in ("applied", "indeterminate"):
            continue
        for nid in rec.native_ids:
            op = NativeOperationId(nid)
            here = tree is None or op in present
            c = ("exact" if rec.state == "applied" else "medium") if here else "low"
            why = f"workspace mutation record ({rec.state})" + (
                "" if here else "; not in the current CAM tree"
            )
            ev = (Evidence.of("mutation_record", c, why),)
            if not rec.pass_key and not rec.action_id:
                sets.append(Link(rec.setup_idx, op, ev))
            elif rec.action_id and ActionId(rec.action_id) in setup_of:
                ops.append(Link(ActionId(rec.action_id), op, ev))
            elif here and op not in stale:
                forgotten(
                    op, rec.action_id or rec.pass_key, rec.setup_idx, "recorded for"
                )
    # Unmarked native setups: by WCS Z against the plan setup's direction.
    owned_setups = {x.target for x in sets}
    if placement is not None:
        for rec_s in fusion_setups:
            if rec_s.setup_id in owned_setups:
                continue
            hits = [
                s.idx
                for s in plan.setups
                if s.direction is not None
                and placement.direction(s.direction).angle_deg_to(rec_s.wcs_z_axis)
                <= SETUP_ANGLE_DEG
            ]
            for idx in hits:
                c = "medium" if len(hits) == 1 else "ambiguous"
                sets.append(
                    Link(
                        idx,
                        rec_s.setup_id,
                        (
                            Evidence.of(
                                "direction",
                                c,
                                "WCS Z is the setup direction (no ownership marker)",
                            ),
                        ),
                    )
                )
    setup_setups = LinkMap(
        sets, label="setup -> Fusion setup", sources=(s.idx for s in plan.setups)
    )
    # Operations naming no current action: the same tool in the same setup,
    # narrowed by strategy. Owned by this plan: medium; unmarked: low.
    if tree is not None:
        linked = {x.target for x in ops}
        realized = {
            x.source for x in ops if x.evidence and x.evidence[0].confidence == "exact"
        }
        for node in tree.operations():
            owned = node.operation_id in stale
            if node.operation_id in linked or node.tool is None:
                continue
            if node.marked and not owned:
                continue
            guid = node.tool.guid
            if owned:
                setup_hint = {stale[node.operation_id]}
            elif node.setup_id is not None:
                setup_hint = {x.source for x in setup_setups.reverse(node.setup_id)}
            else:
                setup_hint = set()
            candidates = [
                a
                for a, key in tool_of.items()
                if key is not None
                and a not in realized
                and any(
                    r.guid == guid for r in tool_document.targets_of(key, "ambiguous")
                )
                and (not setup_hint or setup_of[a] in setup_hint)
            ]
            narrowed = ""
            misfit = False
            intents = STRATEGY_INTENTS.get(node.strategy or "")
            if candidates and intents is not None:
                fit = [a for a in candidates if intent_of.get(a) in intents]
                if fit:
                    candidates, narrowed = fit, f", strategy {node.strategy}"
                else:
                    # The same tool, but a strategy none of them is realized by.
                    misfit = True
                    narrowed = f", but strategy {node.strategy} fits no intent"
            for a in candidates:
                c = (
                    "ambiguous"
                    if len(candidates) > 1
                    else "medium"
                    if owned and not misfit
                    else "low"
                )
                what = "operation owned by this plan" if owned else "unmarked operation"
                ops.append(
                    Link(
                        a,
                        node.operation_id,
                        (
                            Evidence.of(
                                "operation_tool",
                                c,
                                f"{what} with the action's tool"
                                + (" in its setup" if setup_hint else "")
                                + narrowed,
                            ),
                        ),
                    )
                )
    action_operations = LinkMap(ops, label="action -> operation", sources=setup_of)
    return action_operations, setup_setups


__all__ = ["PartMaps", "Related", "View", "build_part_maps"]
