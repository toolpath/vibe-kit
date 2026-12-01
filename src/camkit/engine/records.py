"""Immutable Engine results: reports, datasheets, plans and comparisons.

Records hold plain values only (no SDK objects, URLs or raw payloads). Lengths
are mm, areas mm², angles degrees, speeds rpm and feeds mm/min. Every
collection supports ``len()``, iteration, lookup by its stable id and a bounded
``summary(limit=10)``.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable, Iterator
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Literal, Protocol

from camkit.errors import EngineError, InvalidInput
from camkit.geometry import Frame, Vec3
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

NO_CUT_PROOF = (
    "This comparison cannot prove that any surface was cut: issue aggregates "
    "carry no region ids, and an assigned action or a feature's membership does "
    "not establish a finished surface."
)


def fmt_vec(v: Vec3) -> str:
    """Short text for a vector, e.g. ``(0, 0, 1)``."""
    return "(" + ", ".join(f"{c:.4g}" for c in v) + ")"


class Described(Protocol):
    def line(self) -> str: ...


class Records[K: Hashable, T: Described]:
    """An immutable, ordered collection with lookup by a stable id."""

    __slots__ = ("_index", "_items", "_label")

    def __init__(
        self, items: Iterable[T], *, key: Callable[[T], K], label: str
    ) -> None:
        self._items: tuple[T, ...] = tuple(items)
        index: dict[K, T] = {}
        for item in self._items:
            k = key(item)
            if k in index:
                raise ValueError(f"duplicate {label} id {k!r}")
            index[k] = item
        self._index = index
        self._label = label

    def __len__(self) -> int:
        return len(self._items)

    def __bool__(self) -> bool:
        return bool(self._items)

    def __iter__(self) -> Iterator[T]:
        return iter(self._items)

    def __contains__(self, key: object) -> bool:
        return key in self._index

    def __getitem__(self, key: K) -> T:
        try:
            return self._index[key]
        except KeyError:
            raise KeyError(f"no {self._label} with id {key!r}") from None

    def get(self, key: K) -> T | None:
        """The item with ``key``, or None."""
        return self._index.get(key)

    def ids(self) -> tuple[K, ...]:
        """Stable ids in collection order."""
        return tuple(self._index)

    def at(self, position: int) -> T:
        """The item at ``position`` in collection order."""
        return self._items[position]

    def summary(self, limit: int = 10) -> str:
        """Total count and up to ``limit`` items, one line each, with ids."""
        n = len(self._items)
        head = f"{n} {self._label}{'' if n == 1 else 's'}"
        lines = [head + (":" if n else "")]
        lines += [f"  {item.line()}" for item in self._items[: max(0, limit)]]
        if n > limit:
            lines.append(f"  ... {n - limit} more (iterate or look up by id)")
        return "\n".join(lines)

    def __repr__(self) -> str:
        shown = ", ".join(str(k) for k in list(self._index)[:3])
        more = ", ..." if len(self._index) > 3 else ""
        return f"<{len(self)} {self._label}s: {shown}{more}>"


# --------------------------------------------------------------------- identity


@dataclass(frozen=True, slots=True)
class KeyIdentity:
    """Who the API key is. Validation does not prove DFM (analysis) access."""

    api_origin: str
    org_id: str
    key_id: str
    key_prefix: str | None

    @property
    def tenant(self) -> str:
        """Scope for cached Engine state: origin, organization and key id."""
        return f"{self.api_origin}|{self.org_id}|{self.key_id}"


@dataclass(frozen=True, slots=True)
class LibraryRef:
    """An uploaded Fusion tool library, identified by its content digest."""

    tool_library_id: ToolLibraryId
    digest: str
    name: str
    expires_at: str | None = None

    def __repr__(self) -> str:
        return f"LibraryRef({self.name!r} {self.tool_library_id} sha256={self.digest[:12]})"


# ----------------------------------------------------------------------- report


@dataclass(frozen=True, slots=True)
class Region:
    """A recognized B-rep region of the analyzed part.

    ``split_origin`` is equal for regions split from one B-rep face (an opaque
    label, not a face index). ``triangle_start``/``triangle_end`` are the
    half-open range of the region's triangles in the report's analysis mesh
    (``Engine.analysis_mesh``); the API names no B-rep face for a region.
    """

    idx: RegionIndex
    shape_kind: str
    area_mm2: float
    split_origin: int
    triangle_start: int = 0
    triangle_end: int = 0

    @property
    def triangle_count(self) -> int:
        return max(0, self.triangle_end - self.triangle_start)

    def line(self) -> str:
        return (
            f"region {self.idx} {self.shape_kind} {self.area_mm2:.4g} mm² "
            f"split={self.split_origin} triangles={self.triangle_count}"
        )


@dataclass(frozen=True, slots=True)
class Feature:
    """A report feature. ``feature_id`` is for datasheets; ``tag`` joins plans."""

    feature_id: FeatureId
    tag: FeatureTag
    feature_type: str
    region_idxs: tuple[RegionIndex, ...]
    machining_direction: Vec3

    def line(self) -> str:
        return (
            f"{self.feature_id} tag={self.tag} {self.feature_type} "
            f"dir={fmt_vec(self.machining_direction)} regions={len(self.region_idxs)}"
        )


class Features(Records[FeatureId, Feature]):
    """Report features, by ``FeatureId``; ``with_tag`` looks up by ``FeatureTag``."""

    __slots__ = ("_by_tag",)

    def __init__(self, items: Iterable[Feature]) -> None:
        super().__init__(items, key=lambda f: f.feature_id, label="feature")
        by_tag: dict[FeatureTag, tuple[Feature, ...]] = {}
        for f in self:
            by_tag[f.tag] = (*by_tag.get(f.tag, ()), f)
        self._by_tag = by_tag

    def __getitem__(self, key: FeatureId | FeatureTag) -> Feature:
        found = self.get(FeatureId(key))
        if found is not None:
            return found
        tagged = self._by_tag.get(FeatureTag(key), ())
        if len(tagged) == 1:
            return tagged[0]
        if tagged:
            raise KeyError(f"feature tag {key!r} names {len(tagged)} features")
        raise KeyError(f"no feature with id or tag {key!r}")

    def with_tag(self, tag: FeatureTag) -> tuple[Feature, ...]:
        """Every feature carrying ``tag`` (normally one)."""
        return self._by_tag.get(tag, ())

    def tags(self) -> tuple[FeatureTag, ...]:
        return tuple(self._by_tag)


SERVED_DIRECTION_TOL = 1e-6
"""Two served directions closer than this (chord length) are the same one."""


@dataclass(frozen=True, slots=True)
class Directions:
    """The directions of one analysis.

    ``candidates`` are the directions a plan can state, exact as served.
    ``added`` are those of them added to the part. ``can_add`` are the other
    directions the analysis found on the part; ``analyze(..., directions=[d])``
    makes one a candidate, as it does any other unit direction.
    """

    preparation_id: str | None
    candidates: tuple[Vec3, ...]
    added: tuple[Vec3, ...]
    can_add: tuple[Vec3, ...]

    def summary(self, limit: int = 10) -> str:
        lines = [f"preparationId {self.preparation_id}"]
        for name, vs in (
            ("candidate", self.candidates),
            ("added", self.added),
            ("can add", self.can_add),
        ):
            lines.append(f"{name}: {len(vs)}")
            lines += [f"  {fmt_vec(v)}" for v in vs[: max(0, limit)]]
            if len(vs) > limit:
                lines.append(f"  ... {len(vs) - limit} more")
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class Report:
    """One analysis result of one part, pinned by part, job and report ids."""

    part_id: PartId
    report_id: ReportId
    job_id: JobId
    kernel_version: str
    preparation_id: str | None
    source_digest: str
    filename: str | None
    features: Features
    regions: Records[RegionIndex, Region]
    candidate_directions: tuple[Vec3, ...]
    added_directions: tuple[Vec3, ...]
    discovered_directions: tuple[Vec3, ...]
    bounding_box_mm: tuple[Vec3, Vec3] | None
    mesh_triangle_count: int | None = None
    """Triangles in the analysis mesh the region ranges index."""

    def __repr__(self) -> str:
        return (
            f"Report(part={self.part_id} report={self.report_id} "
            f"kernel={self.kernel_version} features={len(self.features)} "
            f"regions={len(self.regions)} directions={len(self.candidate_directions)})"
        )

    def feature(self, key: FeatureId | FeatureTag) -> Feature:
        """Look up a feature by its id or (unique) tag."""
        return self.features[key]

    def directions(self) -> Directions:
        """What a plan can state, what was added, and what else can be added."""

        def known(d: Vec3) -> bool:
            return any(
                (d - c).length() < SERVED_DIRECTION_TOL
                for c in self.candidate_directions
            )

        return Directions(
            preparation_id=self.preparation_id,
            candidates=self.candidate_directions,
            added=self.added_directions,
            can_add=tuple(d for d in self.discovered_directions if not known(d)),
        )

    def direction_along(self, v: Vec3, tolerance_deg: float = 0.1) -> Vec3:
        """The exact served candidate direction within ``tolerance_deg`` of ``v``.

        Raises ``InvalidInput`` listing the candidates when none or several match.
        """
        want = v.normalized()
        hits = [
            c
            for c in self.candidate_directions
            if c.angle_deg_to(want) <= tolerance_deg
        ]
        if len(hits) == 1:
            return hits[0]
        choices = [
            {
                "direction": fmt_vec(c),
                "angle_deg": f"{c.angle_deg_to(want):.4g}",
            }
            for c in self.candidate_directions
        ]
        if not hits:
            raise InvalidInput(
                "direction_not_candidate",
                f"No candidate direction of report {self.report_id} is within "
                f"{tolerance_deg} deg of {fmt_vec(want)}. Analyze again with "
                "directions=[...] to add it.",
                choices=choices,
            )
        raise InvalidInput(
            "direction_ambiguous",
            f"{len(hits)} candidate directions are within {tolerance_deg} deg of "
            f"{fmt_vec(want)}; pass a smaller tolerance.",
            choices=choices,
        )


# -------------------------------------------------------------------- datasheets


@dataclass(frozen=True, slots=True)
class Point2:
    """A 2D point in a tool frame's (x, y) plane, mm."""

    x: float
    y: float


@dataclass(frozen=True, slots=True)
class ContourSegment:
    """A straight run from ``start`` to ``end`` (tool frame, mm)."""

    start: Point2
    end: Point2


@dataclass(frozen=True, slots=True)
class ContourArc:
    """An arc about ``center`` from ``start_deg``, turning ``sweep_deg``
    (positive counterclockwise) in the tool frame."""

    center: Point2
    radius_mm: float
    start_deg: float
    sweep_deg: float


type ContourCurve = ContourSegment | ContourArc
type Contour = tuple[ContourCurve, ...]


@dataclass(frozen=True, slots=True)
class ToolFrame:
    """The tool frame contours are in, given in part coordinates.

    ``axis`` is the machining direction and ``ref_direction`` its level x axis.
    """

    location: Vec3
    axis: Vec3
    ref_direction: Vec3

    def to_part_point(self, x_mm: float, y_mm: float, z_mm: float = 0.0) -> Vec3:
        """Map a tool-frame point to part coordinates."""
        y_axis = self.axis.cross(self.ref_direction)
        return (
            self.location
            + self.ref_direction.scaled(x_mm)
            + y_axis.scaled(y_mm)
            + self.axis.scaled(z_mm)
        )

    def as_frame(self) -> Frame:
        """The same frame as a validated ``camkit.geometry.Frame``."""
        return Frame(self.location, self.ref_direction, self.axis)


@dataclass(frozen=True, slots=True)
class HoleFacts:
    """Hole facts. ``top_center`` (mouth at ``z_max``) is in PART coordinates."""

    diameter_mm: float
    full_cone_deg: float
    is_counterbore: bool
    hole_process: str
    max_drill_diameter_mm: float
    max_endmill_diameter_mm: float
    min_drill_diameter_mm: float | None
    fillet_radius_mm: float
    fillet_height_mm: float
    top_center: Vec3 | None
    threaded: bool
    thread_pitch_mm: float | None


@dataclass(frozen=True, slots=True)
class PocketFacts:
    """Pocket facts."""

    fillet_radius_mm: float
    fillet_height_mm: float


@dataclass(frozen=True, slots=True)
class OtherFacts:
    """Facts of a kind this kit does not model; only the kind is kept."""

    kind: str


@dataclass(frozen=True, slots=True)
class Datasheet:
    """A feature's datasheet. Heights are in the feature's tool frame (mm)."""

    feature_id: FeatureId
    tag: FeatureTag
    feature_type: str
    z_min_mm: float
    z_max_mm: float
    extended_z_min_mm: float
    extended_z_max_mm: float
    has_floor: bool
    has_wall: bool
    projected_floor_area_mm2: float
    projected_wall_area_mm2: float
    axial_stock_to_leave_mm: float
    radial_stock_to_leave_mm: float
    facts: HoleFacts | PocketFacts | OtherFacts
    contours: tuple[Contour, ...] | None = None
    wall_contours: tuple[Contour, ...] | None = None
    tool_frame: ToolFrame | None = None

    @property
    def depth_mm(self) -> float:
        """``z_max - z_min`` along the tool axis."""
        return self.z_max_mm - self.z_min_mm

    def line(self) -> str:
        kind = type(self.facts).__name__.removesuffix("Facts")
        extra = (
            f" d={self.facts.diameter_mm:.4g}"
            if isinstance(self.facts, HoleFacts)
            else ""
        )
        return (
            f"{self.feature_id} {self.feature_type} {kind}{extra} "
            f"depth={self.depth_mm:.4g}"
        )


@dataclass(frozen=True, slots=True)
class MissingDatasheet:
    """A requested feature without usable data.

    ``reason`` is ``not_found`` (listed in ``notFound``), ``absent`` (null or
    not returned) or ``undecodable`` (this SDK could not read it).
    """

    feature_id: FeatureId
    reason: Literal["not_found", "absent", "undecodable"]

    def line(self) -> str:
        return f"{self.feature_id} missing ({self.reason})"


class Datasheets(Records[FeatureId, Datasheet]):
    """Datasheets by feature id, plus the requested ids that have none."""

    __slots__ = ("missing", "report_id")

    def __init__(
        self,
        items: Iterable[Datasheet],
        *,
        missing: Iterable[MissingDatasheet],
        report_id: ReportId,
    ) -> None:
        super().__init__(items, key=lambda d: d.feature_id, label="datasheet")
        self.missing: Records[FeatureId, MissingDatasheet] = Records(
            missing, key=lambda m: m.feature_id, label="missing datasheet"
        )
        self.report_id = report_id

    def require(self, feature_id: FeatureId) -> Datasheet:
        """The datasheet, or ``EngineError("missing_datasheet")``."""
        found = self.get(feature_id)
        if found is not None:
            return found
        m = self.missing.get(feature_id)
        reason = m.reason if m is not None else "not requested"
        raise EngineError(
            "missing_datasheet", f"No datasheet for feature {feature_id}: {reason}"
        )

    def summary(self, limit: int = 10) -> str:
        text = super().summary(limit)
        if self.missing:
            text += "\n" + self.missing.summary(limit)
        return text


# ------------------------------------------------------------------------- plan


@dataclass(frozen=True, slots=True)
class Action:
    """One plan action (pass). Ids and tool keys are scoped to their plan."""

    action_id: ActionId
    idx: int
    setup_idx: int
    intent: str
    tool_name: str
    feature_tags: tuple[FeatureTag, ...]
    tool_key: ToolKey | None
    spindle_speed_rpm: float | None
    cutting_feed_rate_mm_per_min: float | None
    stepdown_mm: float | None
    stepover_mm: float | None

    def line(self) -> str:
        speeds = (
            f" {self.spindle_speed_rpm:.0f} rpm"
            f" {self.cutting_feed_rate_mm_per_min:.0f} mm/min"
            if self.spindle_speed_rpm is not None
            and self.cutting_feed_rate_mm_per_min is not None
            else ""
        )
        return (
            f"{self.action_id} setup {self.setup_idx} #{self.idx} {self.intent} "
            f"tool={self.tool_key} features={len(self.feature_tags)}{speeds}"
        )


@dataclass(frozen=True, slots=True)
class Setup:
    """A setup in planner order, its actions and the tags it leaves short."""

    idx: int
    direction: Vec3 | None
    actions: Records[ActionId, Action]
    unmachined: tuple[FeatureTag, ...]

    def line(self) -> str:
        d = "none" if self.direction is None else fmt_vec(self.direction)
        return (
            f"setup {self.idx} dir={d} actions={len(self.actions)} "
            f"unmachined={len(self.unmachined)}"
        )

    def __repr__(self) -> str:
        return f"Setup({self.line()})"


@dataclass(frozen=True, slots=True)
class FusionToolSource:
    """The plan tool came from this entry of an uploaded Fusion library."""

    tool_library_id: ToolLibraryId
    entry: int
    guid: str | None


@dataclass(frozen=True, slots=True)
class SynthesizedToolSource:
    """The Engine synthesized the tool; no shop tool backs it."""


@dataclass(frozen=True, slots=True)
class ToolAssembly:
    """A short summary of the rotating tool assembly."""

    tool_name: str
    tool_kind: str
    tool_type: str
    diameter_mm: float
    flute_length_mm: float
    flute_count: int | None
    corner_radius_mm: float | None
    stickout_mm: float
    holder_name: str | None
    number: int | None


@dataclass(frozen=True, slots=True)
class PlanTool:
    """A tool of a plan, by its plan-scoped key."""

    key: ToolKey
    source: FusionToolSource | SynthesizedToolSource
    assembly: ToolAssembly

    def line(self) -> str:
        src = (
            f"library {self.source.tool_library_id} entry {self.source.entry}"
            if isinstance(self.source, FusionToolSource)
            else "synthesized"
        )
        a = self.assembly
        return f"{self.key} {a.tool_kind} d={a.diameter_mm:.4g} {src}"


@dataclass(frozen=True, slots=True)
class IssueFeature:
    """A feature holding regions of an issue, and why no setup machines it."""

    tag: FeatureTag
    cause: str
    owed: tuple[str, ...]
    rejections: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Issue:
    """A plan coverage shortfall. Aggregates only: no region ids."""

    index: int
    kind: str
    area_mm2: float
    region_count: int
    features: tuple[IssueFeature, ...]
    unattributed_region_count: int | None

    @property
    def issue_id(self) -> str:
        return f"issue-{self.index}"

    def line(self) -> str:
        un = (
            ""
            if self.unattributed_region_count is None
            else f" unattributed={self.unattributed_region_count}"
        )
        return (
            f"{self.issue_id} {self.kind} regions={self.region_count} "
            f"area={self.area_mm2:.4g} mm² features={len(self.features)}{un}"
        )


@dataclass(frozen=True, slots=True)
class TrimmedFeature:
    """A feature as the plan reads it that the report does not list."""

    tag: FeatureTag
    feature_type: str
    machining_direction: Vec3
    region_idxs: tuple[RegionIndex, ...]
    from_tag: FeatureTag | None

    def line(self) -> str:
        parent = "" if self.from_tag is None else f" from={self.from_tag}"
        return (
            f"{self.tag} {self.feature_type} dir={fmt_vec(self.machining_direction)} "
            f"regions={len(self.region_idxs)}{parent}"
        )


@dataclass(frozen=True, slots=True)
class Shortfall:
    """A setup ``unmachined`` entry or a plan issue."""

    shortfall_id: str
    source: Literal["unmachined", "issue"]
    setup_idx: int | None = None
    feature_tag: FeatureTag | None = None
    issue: Issue | None = None

    def line(self) -> str:
        if self.issue is not None:
            return self.issue.line()
        return (
            f"{self.shortfall_id} setup {self.setup_idx} left {self.feature_tag} short"
        )


class Shortfalls(Records[str, Shortfall]):
    """Setup ``unmachined`` entries plus plan issues; truthy if either has one."""

    def __init__(self, items: Iterable[Shortfall]) -> None:
        super().__init__(items, key=lambda s: s.shortfall_id, label="shortfall")

    @property
    def unmachined(self) -> tuple[Shortfall, ...]:
        return tuple(s for s in self if s.source == "unmachined")

    @property
    def issues(self) -> tuple[Issue, ...]:
        return tuple(s.issue for s in self if s.issue is not None)


@dataclass(frozen=True, slots=True)
class UntouchedRegions:
    """Report regions that no action of a plan names through its features.

    A region is touched when an action lists a feature that holds it, which
    does not prove it is cut (see ``NO_CUT_PROOF``). A plan can report no
    issue and still leave regions untouched, so read this beside the
    shortfalls. Regions that an unresolved action tag holds cannot be known
    and may show here as untouched.
    """

    regions: Records[RegionIndex, Region]
    unresolved_tags: tuple[FeatureTag, ...]

    def __bool__(self) -> bool:
        return bool(self.regions)

    def __len__(self) -> int:
        return len(self.regions)

    @property
    def area_mm2(self) -> float:
        return sum(r.area_mm2 for r in self.regions)

    def summary(self, limit: int = 10) -> str:
        """Count, total area, up to ``limit`` regions and unresolved tags."""
        lines = self.regions.summary(limit).splitlines()
        lines[0] += f" ({self.area_mm2:.4g} mm² no action names)"
        if self.unresolved_tags:
            lines.append(
                f"  {len(self.unresolved_tags)} action tag(s) unresolved; the "
                "regions they hold may be listed: "
                + ", ".join(self.unresolved_tags[:limit])
            )
        return "\n".join(lines)


type DirKey = tuple[float, float, float]


@dataclass(frozen=True, slots=True)
class DirectionDelta:
    """Region membership of features in one direction, base vs other plan."""

    direction: Vec3
    base_regions: int
    other_regions: int
    gained: tuple[RegionIndex, ...]
    lost: tuple[RegionIndex, ...]

    def line(self) -> str:
        return (
            f"dir={fmt_vec(self.direction)} regions {self.base_regions} -> "
            f"{self.other_regions} (+{len(self.gained)} -{len(self.lost)})"
        )


@dataclass(frozen=True, slots=True)
class IssueKindDelta:
    """Issue aggregates of one kind in each plan, and their deltas."""

    kind: str
    base_region_count: int
    other_region_count: int
    base_area_mm2: float
    other_area_mm2: float
    base_unattributed: int | None
    other_unattributed: int | None

    @property
    def delta_region_count(self) -> int:
        return self.other_region_count - self.base_region_count

    @property
    def delta_area_mm2(self) -> float:
        return self.other_area_mm2 - self.base_area_mm2

    def line(self) -> str:
        un = f" unattributed {self.base_unattributed} -> {self.other_unattributed}"
        return (
            f"{self.kind}: regions {self.base_region_count} -> "
            f"{self.other_region_count} ({self.delta_region_count:+d}), area "
            f"{self.base_area_mm2:.4g} -> {self.other_area_mm2:.4g} mm² "
            f"({self.delta_area_mm2:+.4g}){un}"
        )


@dataclass(frozen=True, slots=True)
class PlanComparison:
    """What ``other`` plans differently from ``base`` on the same region space.

    It cannot prove that a surface was cut (see ``caveat``).
    """

    base_plan_id: PlanId
    other_plan_id: PlanId
    base_setup_directions: tuple[Vec3 | None, ...]
    other_setup_directions: tuple[Vec3 | None, ...]
    setups_prefix_match: bool
    appended_directions: tuple[Vec3 | None, ...]
    attributed_setup: Vec3 | None
    directions: Records[DirKey, DirectionDelta]
    regions_gained: tuple[RegionIndex, ...]
    regions_lost: tuple[RegionIndex, ...]
    issues: Records[str, IssueKindDelta]
    base_skipped_regions: tuple[RegionIndex, ...]
    other_skipped_regions: tuple[RegionIndex, ...]
    unresolved_tags: tuple[FeatureTag, ...]
    base_untouched: tuple[RegionIndex, ...]
    other_untouched: tuple[RegionIndex, ...]
    base_untouched_area_mm2: float
    other_untouched_area_mm2: float
    base_tool_changes: int
    other_tool_changes: int
    tools_added: tuple[str, ...]
    """Tool names ``other``'s actions use and ``base``'s do not."""
    tools_removed: tuple[str, ...]
    caveat: str = NO_CUT_PROOF

    @property
    def setups_added(self) -> int:
        """Setups ``other`` appended after the same leading setups (0 if the
        leading setups differ)."""
        return len(self.appended_directions)

    def __repr__(self) -> str:
        return (
            f"PlanComparison({self.base_plan_id} -> {self.other_plan_id}: "
            f"setups {len(self.base_setup_directions)} -> "
            f"{len(self.other_setup_directions)}, regions +{len(self.regions_gained)}"
            f" -{len(self.regions_lost)})"
        )

    def summary(self, limit: int = 10) -> str:
        """Setups added, region deltas by direction, issue deltas, caveat."""
        lines = [
            f"Plan {self.base_plan_id} -> {self.other_plan_id}: setups "
            f"{len(self.base_setup_directions)} -> {len(self.other_setup_directions)}"
        ]
        if not self.setups_prefix_match:
            lines.append("  leading setups differ; differences are not attributed")
        elif self.appended_directions:
            dirs = ", ".join(
                "none" if d is None else fmt_vec(d) for d in self.appended_directions
            )
            lines.append(f"  appended {self.setups_added} setup(s): {dirs}")
            if self.attributed_setup is None:
                lines.append("  more than one setup appended: not attributed to one")
        lines.append(
            f"  regions planned: +{len(self.regions_gained)} -{len(self.regions_lost)}"
        )
        lines += ["  " + t for t in self.directions.summary(limit).splitlines()]
        lines += ["  " + t for t in self.issues.summary(limit).splitlines()]
        lines.append(
            f"  skipped regions: {len(self.base_skipped_regions)} -> "
            f"{len(self.other_skipped_regions)}"
        )
        lines.append(
            f"  untouched regions: {len(self.base_untouched)} "
            f"({self.base_untouched_area_mm2:.4g} mm²) -> "
            f"{len(self.other_untouched)} ({self.other_untouched_area_mm2:.4g} mm²)"
        )
        lines.append(
            f"  tool changes: {self.base_tool_changes} -> {self.other_tool_changes}"
        )
        if self.tools_added or self.tools_removed:
            lines.append(
                f"  tools added: {', '.join(self.tools_added) or 'none'}; "
                f"removed: {', '.join(self.tools_removed) or 'none'}"
            )
        if self.unresolved_tags:
            lines.append(
                f"  {len(self.unresolved_tags)} action tag(s) unresolved: "
                + ", ".join(self.unresolved_tags[:limit])
            )
        lines.append("  " + self.caveat)
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class Plan:
    """A plan read back and checked against the report it was requested for."""

    plan_id: PlanId
    part_id: PartId
    job_id: JobId
    report: Report
    kernel_version: str
    preparation_id: str | None
    level: str
    material: str
    workholding: str
    setups: Records[int, Setup]
    tools: Records[ToolKey, PlanTool]
    unreadable_tool_keys: tuple[str, ...]
    trimmed_features: Records[FeatureTag, TrimmedFeature]
    trimmed_features_known: bool
    issues: Records[str, Issue]
    skipped_regions: tuple[RegionIndex, ...]
    tool_library_ids: tuple[ToolLibraryId, ...]
    _shortfalls: Shortfalls = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        items = [
            Shortfall(
                shortfall_id=f"unmachined-{s.idx}-{tag}",
                source="unmachined",
                setup_idx=s.idx,
                feature_tag=tag,
            )
            for s in self.setups
            for tag in s.unmachined
        ]
        items += [
            Shortfall(shortfall_id=i.issue_id, source="issue", issue=i)
            for i in self.issues
        ]
        object.__setattr__(self, "_shortfalls", Shortfalls(items))

    def __repr__(self) -> str:
        return (
            f"Plan({self.plan_id} part={self.part_id} kernel={self.kernel_version} "
            f"setups={len(self.setups)} issues={len(self.issues)} "
            f"shortfalls={len(self._shortfalls)})"
        )

    @property
    def shortfalls(self) -> Shortfalls:
        """Setup ``unmachined`` entries plus plan issues, materialized."""
        return self._shortfalls

    @property
    def region_space_verified(self) -> bool:
        """True when region indices join the report: same kernel and the same
        known preparation id."""
        return (
            self.kernel_version == self.report.kernel_version
            and self.preparation_id is not None
            and self.preparation_id == self.report.preparation_id
        )

    @property
    def actions(self) -> Records[ActionId, Action]:
        """All actions in setup order, then action order."""
        return Records(
            (a for s in self.setups for a in s.actions),
            key=lambda a: a.action_id,
            label="action",
        )

    def tool(self, action: Action) -> PlanTool:
        """Resolve ``action.tool_key`` through ``tools``."""
        if action.tool_key is None:
            raise EngineError(
                "missing_tool", f"Action {action.action_id} names no tool key"
            )
        found = self.tools.get(action.tool_key)
        if found is None:
            why = (
                "unreadable by this SDK"
                if action.tool_key in self.unreadable_tool_keys
                else "absent from plan.tools"
            )
            raise EngineError(
                "missing_tool", f"Tool {action.tool_key} of {action.action_id} is {why}"
            )
        return found

    def _require_same_kernel(self) -> None:
        if self.kernel_version != self.report.kernel_version:
            raise EngineError(
                "kernel_mismatch",
                f"Plan kernel {self.kernel_version} differs from report kernel "
                f"{self.report.kernel_version}; feature tags do not join.",
            )

    def feature(self, tag: FeatureTag) -> Feature | TrimmedFeature:
        """Join a plan feature tag to the report, else to trimmed features."""
        self._require_same_kernel()
        found = self.report.features.with_tag(tag)
        if len(found) == 1:
            return found[0]
        trimmed = self.trimmed_features.get(tag)
        if trimmed is not None:
            return trimmed
        raise KeyError(f"feature tag {tag!r} is not in the report or trimmed features")

    @property
    def untouched_regions(self) -> UntouchedRegions:
        """Report regions that no action names through its features.

        Raises ``EngineError("kernel_mismatch")`` when the plan's feature tags
        do not join the report.
        """
        self._require_same_kernel()
        by_dir, unresolved = self._membership()
        touched: set[RegionIndex] = set().union(*by_dir.values())
        return UntouchedRegions(
            regions=Records(
                (r for r in self.report.regions if r.idx not in touched),
                key=lambda r: r.idx,
                label="untouched region",
            ),
            unresolved_tags=tuple(sorted(unresolved)),
        )

    @property
    def tool_changes(self) -> int:
        """Tool changes in action order.

        Each action after the first counts when it starts another setup or
        uses another tool than the action before it. A tool is its plan key
        (its name where the action has no key), so tools that differ only in
        stickout count as different tools. The Engine's machining time does
        not include tool changes.
        """
        tools = [(a.setup_idx, a.tool_key or a.tool_name) for a in self.actions]
        return sum(1 for a, b in pairwise(tools) if a != b)

    def _tool_names(self) -> set[str]:
        return {a.tool_name for a in self.actions}

    def _membership(self) -> tuple[dict[DirKey, set[RegionIndex]], set[FeatureTag]]:
        by_dir: dict[DirKey, set[RegionIndex]] = {}
        unresolved: set[FeatureTag] = set()
        for setup in self.setups:
            for action in setup.actions:
                for tag in action.feature_tags:
                    hits: list[Feature | TrimmedFeature] = list(
                        self.report.features.with_tag(tag)
                    )
                    trimmed = self.trimmed_features.get(tag)
                    if not hits and trimmed is not None:
                        hits = [trimmed]
                    if not hits:
                        unresolved.add(tag)
                    for f in hits:
                        key = f.machining_direction.as_tuple()
                        by_dir.setdefault(key, set()).update(f.region_idxs)
        return by_dir, unresolved

    def _issue_totals(self) -> dict[str, tuple[int, float, int | None]]:
        out: dict[str, tuple[int, float, int | None]] = {}
        for i in self.issues:
            n, a, u = out.get(i.kind, (0, 0.0, 0))
            un = (
                None
                if u is None or i.unattributed_region_count is None
                else u + i.unattributed_region_count
            )
            out[i.kind] = (n + i.region_count, a + i.area_mm2, un)
        return out

    def compare(self, other: Plan) -> PlanComparison:
        """Compare with a plan of the same part, report, preparation and kernel."""
        problems = []
        if self.part_id != other.part_id:
            problems.append("different parts")
        if self.report.report_id != other.report.report_id:
            problems.append("different reports")
        if self.kernel_version != other.kernel_version:
            problems.append("different kernel versions")
        if not (self.region_space_verified and other.region_space_verified):
            problems.append("region space not verified against the report")
        elif self.preparation_id != other.preparation_id:
            problems.append("different preparation ids")
        if problems:
            raise InvalidInput(
                "incomparable_plans",
                f"Cannot compare {self.plan_id} with {other.plan_id}: "
                + "; ".join(problems),
            )
        base_dirs = tuple(s.direction for s in self.setups)
        other_dirs = tuple(s.direction for s in other.setups)
        prefix = other_dirs[: len(base_dirs)] == base_dirs
        appended = other_dirs[len(base_dirs) :] if prefix else ()
        attributed = appended[0] if len(appended) == 1 else None

        base_m, base_unres = self._membership()
        other_m, other_unres = other._membership()
        deltas = []
        for key in sorted(set(base_m) | set(other_m)):
            b, o = base_m.get(key, set()), other_m.get(key, set())
            deltas.append(
                DirectionDelta(
                    direction=Vec3(*key),
                    base_regions=len(b),
                    other_regions=len(o),
                    gained=tuple(sorted(o - b)),
                    lost=tuple(sorted(b - o)),
                )
            )
        base_all = set().union(*base_m.values()) if base_m else set()
        other_all = set().union(*other_m.values()) if other_m else set()

        bt, ot = self._issue_totals(), other._issue_totals()
        kinds = []
        for kind in sorted(set(bt) | set(ot)):
            bn, ba, bu = bt.get(kind, (0, 0.0, 0))
            on, oa, ou = ot.get(kind, (0, 0.0, 0))
            kinds.append(IssueKindDelta(kind, bn, on, ba, oa, bu, ou))

        base_untouched, other_untouched = (
            self.untouched_regions,
            other.untouched_regions,
        )
        base_tools, other_tools = self._tool_names(), other._tool_names()
        return PlanComparison(
            base_plan_id=self.plan_id,
            other_plan_id=other.plan_id,
            base_setup_directions=base_dirs,
            other_setup_directions=other_dirs,
            setups_prefix_match=prefix,
            appended_directions=appended,
            attributed_setup=attributed,
            directions=Records(
                deltas, key=lambda d: d.direction.as_tuple(), label="direction"
            ),
            regions_gained=tuple(sorted(other_all - base_all)),
            regions_lost=tuple(sorted(base_all - other_all)),
            issues=Records(kinds, key=lambda k: k.kind, label="issue kind"),
            base_skipped_regions=self.skipped_regions,
            other_skipped_regions=other.skipped_regions,
            unresolved_tags=tuple(sorted(base_unres | other_unres)),
            base_untouched=base_untouched.regions.ids(),
            other_untouched=other_untouched.regions.ids(),
            base_untouched_area_mm2=base_untouched.area_mm2,
            other_untouched_area_mm2=other_untouched.area_mm2,
            base_tool_changes=self.tool_changes,
            other_tool_changes=other.tool_changes,
            tools_added=tuple(sorted(other_tools - base_tools)),
            tools_removed=tuple(sorted(base_tools - other_tools)),
        )


@dataclass(frozen=True, slots=True)
class CalculatedAction:
    """One action of a plan's calculated toolpaths (``GET .../toolpaths``).

    Joins the plan's ``Action`` by ``action_id``. Times are seconds, lengths
    mm; both are None for a refused action. URLs are not kept: they expire.
    """

    action_id: ActionId
    setup_idx: int
    idx: int
    intent: str
    tool_name: str
    feature_tags: tuple[FeatureTag, ...]
    machining_time_s: float | None
    cutting_length_mm: float | None
    path_length_mm: float | None
    empty: bool
    refused_reason: str | None

    def line(self) -> str:
        state = (
            f"refused ({self.refused_reason})"
            if self.refused_reason is not None
            else "empty"
            if self.empty
            else f"{self.machining_time_s or 0.0:.0f} s"
        )
        return (
            f"{self.action_id} setup {self.setup_idx} #{self.idx} {self.intent} {state}"
        )


@dataclass(frozen=True, slots=True)
class ToolpathResult:
    """A plan's calculated toolpaths, read back after ``Engine.toolpaths``.

    ``cam_export_available`` says whether the Engine served a CAM export
    (``Engine.cam_export``); it is unavailable for plans calculated before
    API 1.37 and where a toolpath tilts the tool.
    """

    plan_id: PlanId
    part_id: PartId
    job_id: JobId
    kernel_version: str
    actions: Records[ActionId, CalculatedAction]
    cam_export_available: bool

    def __repr__(self) -> str:
        return (
            f"ToolpathResult({self.plan_id} job={self.job_id} "
            f"actions={len(self.actions)} refused={len(self.refused)} "
            f"cam_export={self.cam_export_available})"
        )

    @property
    def machining_time_s(self) -> float:
        """The actions' machining time, seconds. Tool changes, setups and
        refused actions are not in it."""
        return sum(a.machining_time_s or 0.0 for a in self.actions)

    @property
    def refused(self) -> tuple[CalculatedAction, ...]:
        """Actions the Engine refused to calculate: they cut nothing, and the
        plan's issues do not list them."""
        return tuple(a for a in self.actions if a.refused_reason is not None)

    @property
    def empty(self) -> tuple[CalculatedAction, ...]:
        """Calculated actions without a cutting move."""
        return tuple(a for a in self.actions if a.empty and a.refused_reason is None)

    def longest(self, n: int = 5) -> tuple[CalculatedAction, ...]:
        """Up to ``n`` timed actions, longest first (ties in plan order)."""
        timed = [a for a in self.actions if a.machining_time_s is not None]
        return tuple(sorted(timed, key=lambda a: -(a.machining_time_s or 0.0))[:n])

    def setup_times_s(self) -> dict[int, float]:
        """Machining time per setup index, seconds, in setup order."""
        out: dict[int, float] = {}
        for a in self.actions:
            out[a.setup_idx] = out.get(a.setup_idx, 0.0) + (a.machining_time_s or 0.0)
        return out

    def summary(self, limit: int = 10) -> str:
        """Time per setup, then refused, empty and the longest actions."""
        lines = [
            f"{len(self.actions)} actions, {self.machining_time_s:.0f} s machining "
            "(tool changes and setups not included)"
        ]
        lines += [f"  setup {i}: {t:.0f} s" for i, t in self.setup_times_s().items()]
        n = max(0, limit)
        for title, items in (
            ("refused", self.refused),
            ("empty (no cutting move)", self.empty),
            ("longest", self.longest(min(5, n))),
        ):
            lines.append(f"{title}: {len(items)}")
            lines += [f"  {a.line()}" for a in items[:n]]
            if len(items) > n:
                lines.append(f"  ... {len(items) - n} more")
        return "\n".join(lines)
