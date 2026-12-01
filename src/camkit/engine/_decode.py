"""SDK model -> kit record conversion. SDK DTOs never leave this module.

The SDK silently falls back to a raw ``dict`` when a nullable union member
fails strict decoding, so every such field is read through ``object`` and an
``isinstance`` check. Anything unreadable becomes missing data or an error,
never a guess.
"""

from __future__ import annotations

from collections.abc import Iterable

from toolpath.generated.models import (
    ContourArc as SdkArc,
)
from toolpath.generated.models import (
    ContourSegment as SdkSegment,
)
from toolpath.generated.models import (
    FeatureDatasheet,
    InsertTool,
    PartFeatureEntry,
    PartFeatureEntryToolFrameType0,
    PartResponse,
    PlanResponse,
    PlanResponseToolsType0,
    PlanSpec,
    PlanTool,
    PlanToolSourceFusion,
    ReportUnitsAngle,
    ReportUnitsLength,
    Tool,
    ToolpathsResponse,
)
from toolpath.generated.models import (
    HoleFacts as SdkHoleFacts,
)
from toolpath.generated.models import (
    PocketFacts as SdkPocketFacts,
)
from toolpath.generated.models import (
    TrimmedFeature as SdkTrimmed,
)
from toolpath.generated.models import (
    Vec3 as SdkVec3,
)
from toolpath.generated.types import Unset

from camkit.geometry import Vec3
from camkit.ids import (
    ActionId,
    FeatureId,
    FeatureTag,
    JobId,
    PartId,
    PlanId,
    RegionIndex,
    ReportId,
    ToolKey,
    ToolLibraryId,
)

from . import records as r


def vec(v: SdkVec3) -> Vec3:
    return Vec3(float(v.x), float(v.y), float(v.z))


def _opt_float(v: object) -> float | None:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None


def _opt_int(v: object) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _opt_str(v: object) -> str | None:
    return v if isinstance(v, str) else None


def report(p: PartResponse, *, source_digest: str) -> r.Report:
    if p.units.length is not ReportUnitsLength.MM or p.units.angle is not (
        ReportUnitsAngle.DEG
    ):
        raise ValueError("report units are not mm/deg")
    features = r.Features(
        r.Feature(
            feature_id=FeatureId(str(f.feature_id)),
            tag=FeatureTag(f.feature_tag),
            feature_type=f.feature_type,
            region_idxs=tuple(RegionIndex(i) for i in f.region_idxs),
            machining_direction=vec(f.machining_direction),
        )
        for f in p.features
    )
    regions = r.Records(
        (
            r.Region(
                idx=RegionIndex(g.idx),
                shape_kind=g.shape_kind,
                area_mm2=float(g.area),
                split_origin=g.split_origin,
                triangle_start=g.triangle_start,
                triangle_end=g.triangle_end,
            )
            for g in p.regions
        ),
        key=lambda g: g.idx,
        label="region",
    )
    bbox_raw: object = p.bounding_box
    bbox = None
    if bbox_raw is not None and not isinstance(bbox_raw, dict):
        lower = getattr(bbox_raw, "lower", None)
        upper = getattr(bbox_raw, "upper", None)
        if isinstance(lower, SdkVec3) and isinstance(upper, SdkVec3):
            bbox = (vec(lower), vec(upper))
    prep: object = p.preparation_id
    return r.Report(
        part_id=PartId(str(p.part_id)),
        report_id=ReportId(str(p.report_id)),
        job_id=JobId(str(p.job_id)),
        kernel_version=p.kernel_version,
        preparation_id=prep if isinstance(prep, str) else None,
        source_digest=source_digest,
        filename=_opt_str(p.filename),
        features=features,
        regions=regions,
        candidate_directions=tuple(vec(d) for d in p.candidate_directions),
        added_directions=tuple(vec(d) for d in (p.added_directions or [])),
        discovered_directions=tuple(vec(d) for d in (p.discovered_directions or [])),
        bounding_box_mm=bbox,
        mesh_triangle_count=_opt_int(p.mesh_triangle_count),
    )


def _contours(raw: object) -> tuple[r.Contour, ...] | None:
    if not isinstance(raw, list):
        return None
    loops: list[r.Contour] = []
    for loop in raw:
        if not isinstance(loop, list):
            return None
        curves: list[r.ContourCurve] = []
        for c in loop:
            if isinstance(c, SdkSegment):
                curves.append(
                    r.ContourSegment(
                        r.Point2(float(c.start.x), float(c.start.y)),
                        r.Point2(float(c.end.x), float(c.end.y)),
                    )
                )
            elif isinstance(c, SdkArc):
                curves.append(
                    r.ContourArc(
                        r.Point2(float(c.center.x), float(c.center.y)),
                        float(c.radius),
                        float(c.start_deg),
                        float(c.sweep_deg),
                    )
                )
            else:
                return None
        loops.append(tuple(curves))
    return tuple(loops)


def _facts(ds: FeatureDatasheet) -> r.HoleFacts | r.PocketFacts | r.OtherFacts:
    f: object = ds.facts
    if isinstance(f, SdkHoleFacts):
        top: object = f.top_center
        threading: object = f.threading
        pitch = None
        spec = getattr(threading, "spec", None)
        if spec is not None:
            pitch = _opt_float(getattr(spec, "thread_pitch", None))
        return r.HoleFacts(
            diameter_mm=float(f.diameter),
            full_cone_deg=float(f.full_cone_deg),
            is_counterbore=bool(f.is_counterbore),
            hole_process=str(f.hole_process.value),
            max_drill_diameter_mm=float(f.max_drill_diameter),
            max_endmill_diameter_mm=float(f.max_endmill_diameter),
            min_drill_diameter_mm=_opt_float(f.min_drill_diameter),
            fillet_radius_mm=float(f.fillet_radius),
            fillet_height_mm=float(f.fillet_height),
            top_center=vec(top) if isinstance(top, SdkVec3) else None,
            threaded=not isinstance(threading, Unset) and threading is not None,
            thread_pitch_mm=pitch,
        )
    if isinstance(f, SdkPocketFacts):
        return r.PocketFacts(
            fillet_radius_mm=float(f.fillet_radius),
            fillet_height_mm=float(f.fillet_height),
        )
    kind = getattr(f, "kind", None)
    return r.OtherFacts(kind=str(kind) if kind is not None else "unknown")


def datasheet(e: PartFeatureEntry) -> r.Datasheet | None:
    """None when the datasheet is null or this SDK could not decode it."""
    ds: object = e.datasheet
    if not isinstance(ds, FeatureDatasheet):
        return None
    frame_raw: object = e.tool_frame
    frame = None
    if isinstance(frame_raw, PartFeatureEntryToolFrameType0):
        frame = r.ToolFrame(
            location=vec(frame_raw.location),
            axis=vec(frame_raw.axis),
            ref_direction=vec(frame_raw.ref_direction),
        )
    return r.Datasheet(
        feature_id=FeatureId(str(e.feature_id)),
        tag=FeatureTag(e.feature_tag),
        feature_type=e.feature_type,
        z_min_mm=float(ds.z_min),
        z_max_mm=float(ds.z_max),
        extended_z_min_mm=float(ds.extended_z_min),
        extended_z_max_mm=float(ds.extended_z_max),
        has_floor=bool(ds.has_floor),
        has_wall=bool(ds.has_wall),
        projected_floor_area_mm2=float(ds.projected_floor_area),
        projected_wall_area_mm2=float(ds.projected_wall_area),
        axial_stock_to_leave_mm=float(ds.axial_stock_to_leave),
        radial_stock_to_leave_mm=float(ds.radial_stock_to_leave),
        facts=_facts(ds),
        contours=_contours(e.contours),
        wall_contours=_contours(e.wall_contours),
        tool_frame=frame,
    )


def _plan_tool(key: str, t: PlanTool) -> r.PlanTool:
    src: object = t.source
    source: r.FusionToolSource | r.SynthesizedToolSource
    if isinstance(src, PlanToolSourceFusion):
        source = r.FusionToolSource(
            tool_library_id=ToolLibraryId(str(src.tool_library_id)),
            entry=src.entry,
            guid=_opt_str(src.guid),
        )
    else:
        source = r.SynthesizedToolSource()
    a = t.assembly
    tool: object = a.tool
    holder: object = a.holder
    holder_name = _opt_str(getattr(holder, "name", None))
    if isinstance(tool, Tool):
        assembly = r.ToolAssembly(
            tool_name=tool.name,
            tool_kind=tool.kind,
            tool_type=str(tool.type_.value),
            diameter_mm=float(tool.diameter),
            flute_length_mm=float(tool.flute_length),
            flute_count=_opt_int(tool.flute_count),
            corner_radius_mm=_opt_float(tool.corner_radius),
            stickout_mm=float(a.stickout),
            holder_name=holder_name,
            number=_opt_int(a.number),
        )
    elif isinstance(tool, InsertTool):
        assembly = r.ToolAssembly(
            tool_name=tool.name,
            tool_kind=tool.kind,
            tool_type=str(tool.type_.value),
            diameter_mm=float(tool.body.diameter),
            flute_length_mm=float(tool.body.flute_length),
            flute_count=_opt_int(tool.body.pockets),
            corner_radius_mm=_opt_float(tool.insert.corner_radius),
            stickout_mm=float(a.stickout),
            holder_name=holder_name,
            number=_opt_int(a.number),
        )
    else:
        raise ValueError(f"tool {key}: unknown assembly tool")
    return r.PlanTool(key=ToolKey(key), source=source, assembly=assembly)


def _tools(raw: object) -> tuple[list[r.PlanTool], list[str]]:
    """Decoded tools and the keys this SDK could not read."""
    entries: dict[str, object]
    if isinstance(raw, PlanResponseToolsType0):
        entries = dict(raw.additional_properties)
    elif isinstance(raw, dict):
        entries = {str(k): v for k, v in raw.items()}
    else:
        return [], []
    good: list[r.PlanTool] = []
    bad: list[str] = []
    for key, value in entries.items():
        try:
            t = value if isinstance(value, PlanTool) else None
            if t is None and isinstance(value, dict):
                t = PlanTool.from_dict(value)
            if t is None:
                raise TypeError(key)
            good.append(_plan_tool(key, t))
        except (KeyError, ValueError, TypeError, AttributeError):
            bad.append(key)
    return good, sorted(bad)


def _trimmed(raw: object) -> tuple[list[r.TrimmedFeature], bool]:
    if not isinstance(raw, list):
        return [], False
    out = []
    for t in raw:
        if not isinstance(t, SdkTrimmed):
            raise ValueError("trimmedFeatures item did not decode")
        parent: object = t.from_feature_tag
        out.append(
            r.TrimmedFeature(
                tag=FeatureTag(t.feature_tag),
                feature_type=t.feature_type,
                machining_direction=vec(t.machining_direction),
                region_idxs=tuple(RegionIndex(i) for i in t.region_idxs),
                from_tag=FeatureTag(parent) if isinstance(parent, str) else None,
            )
        )
    return out, True


def _ints(values: Iterable[int]) -> tuple[RegionIndex, ...]:
    return tuple(RegionIndex(i) for i in values)


def plan(p: PlanResponse, *, report: r.Report) -> r.Plan:
    setups = []
    for s in p.setups:
        direction: object = s.direction
        actions = []
        for a in s.actions:
            fs: object = a.feed_speed
            spindle = feed = stepdown = stepover = None
            if fs is not None and not isinstance(fs, dict):
                spindle = _opt_float(getattr(fs, "spindle_speed", None))
                feed = _opt_float(getattr(fs, "cutting_feed_rate", None))
                stepdown = _opt_float(getattr(fs, "stepdown", None))
                stepover = _opt_float(getattr(fs, "stepover", None))
            tool_key: object = a.tool_key
            actions.append(
                r.Action(
                    action_id=ActionId(str(a.action_id)),
                    idx=a.idx,
                    setup_idx=s.idx,
                    intent=str(a.intent.value),
                    tool_name=a.tool_name,
                    feature_tags=tuple(FeatureTag(t) for t in a.feature_tags),
                    tool_key=ToolKey(tool_key) if isinstance(tool_key, str) else None,
                    spindle_speed_rpm=spindle,
                    cutting_feed_rate_mm_per_min=feed,
                    stepdown_mm=stepdown,
                    stepover_mm=stepover,
                )
            )
        setups.append(
            r.Setup(
                idx=s.idx,
                direction=vec(direction) if isinstance(direction, SdkVec3) else None,
                actions=r.Records(actions, key=lambda x: x.action_id, label="action"),
                unmachined=tuple(FeatureTag(t) for t in s.unmachined),
            )
        )
    issues = []
    for n, i in enumerate(p.issues):
        feats: object = i.features
        un: object = i.unattributed_region_count
        issues.append(
            r.Issue(
                index=n,
                kind=str(i.kind.value),
                area_mm2=float(i.area),
                region_count=i.region_count,
                features=tuple(
                    r.IssueFeature(
                        tag=FeatureTag(f.feature_tag),
                        cause=f.cause,
                        owed=tuple(f.owed),
                        rejections=tuple(f.rejections),
                    )
                    for f in (feats if isinstance(feats, list) else [])
                ),
                unattributed_region_count=_opt_int(un),
            )
        )
    tools, bad_tools = _tools(p.tools)
    trimmed, trimmed_known = _trimmed(p.trimmed_features)
    spec: object = p.plan_spec
    prep = spec.preparation_id if isinstance(spec, PlanSpec) else None
    skipped: tuple[RegionIndex, ...] = ()
    if isinstance(spec, PlanSpec) and isinstance(spec.skipped_regions, list):
        skipped = _ints(spec.skipped_regions)
    return r.Plan(
        plan_id=PlanId(str(p.plan_id)),
        part_id=PartId(str(p.part_id)),
        job_id=JobId(str(p.job_id)),
        report=report,
        kernel_version=p.kernel_version,
        preparation_id=prep,
        level=str(p.level.value),
        material=str(p.material.value),
        workholding=str(p.workholding.value),
        setups=r.Records(setups, key=lambda s: s.idx, label="setup"),
        tools=r.Records(tools, key=lambda t: t.key, label="tool"),
        unreadable_tool_keys=tuple(bad_tools),
        trimmed_features=r.Records(
            trimmed, key=lambda t: t.tag, label="trimmed feature"
        ),
        trimmed_features_known=trimmed_known,
        issues=r.Records(issues, key=lambda i: i.issue_id, label="issue"),
        skipped_regions=skipped,
        tool_library_ids=tuple(
            ToolLibraryId(str(t.tool_library_id)) for t in p.tool_libraries
        ),
    )


def toolpaths(p: ToolpathsResponse) -> r.ToolpathResult:
    actions = [
        r.CalculatedAction(
            action_id=ActionId(str(a.action_id)),
            setup_idx=s.idx,
            idx=a.idx,
            intent=str(a.intent.value),
            tool_name=a.tool_name,
            feature_tags=tuple(FeatureTag(t) for t in a.feature_tags),
            machining_time_s=_opt_float(a.machining_time),
            cutting_length_mm=_opt_float(a.cutting_length),
            path_length_mm=_opt_float(a.path_length),
            empty=bool(a.empty),
            refused_reason=_opt_str(a.refused_reason),
        )
        for s in p.setups
        for a in s.actions
    ]
    url: object = p.cam_export_url
    return r.ToolpathResult(
        plan_id=PlanId(str(p.plan_id)),
        part_id=PartId(str(p.part_id)),
        job_id=JobId(str(p.job_id)),
        kernel_version=p.kernel_version,
        actions=r.Records(actions, key=lambda a: a.action_id, label="action"),
        cam_export_available=isinstance(url, str) and bool(url),
    )
