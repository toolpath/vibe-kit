"""The CAM export as typed, frozen records (tp-rs ``cam_export``, format 2).

The export is experimental and has no public specification; the API says its
format "may change in any release".
These records mirror ``job.json`` field by field. Lengths are mm, angles
degrees, feeds mm/min. Points are part coordinates. Curves, levels and heights
are in their setup's tool frame (the WCS): a height is z along its z axis.

Ported from toolpath/f360-experiments (``tp_import/plan.py``), typed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from camkit.geometry import Frame, Vec3
from camkit.ids import FeatureTag, ToolKey

FORMAT_VERSION = 2
"""The only ``manifest.json`` ``format_version`` this reader takes."""

type Vertex = tuple[float, float, float]
"""``(x, y, bulge)`` in the setup's tool frame: the bulge, ``tan(sweep / 4)``, of
the line or arc leaving the vertex, counterclockwise seen from the spindle
where positive; 0 for a line."""


@dataclass(frozen=True, slots=True)
class Curve:
    """A planar curve at height ``z`` in its setup's tool frame."""

    vertexes: tuple[Vertex, ...]
    is_closed: bool
    z: float


# ------------------------------------------------------------------ tools

type ToolKind = Literal[
    "BallEndmill",
    "ChamferEndmill",
    "Countersink",
    "CornerRoundingMill",
    "ThreadMill",
    "DrillBit",
    "DovetailCutter",
    "FlatEndmill",
    "FaceEndmill",
    "RadiusEndmill",
    "FormingTap",
    "CuttingTap",
    "KeyseatCutter",
]
TOOL_KINDS: tuple[ToolKind, ...] = (
    "BallEndmill",
    "ChamferEndmill",
    "Countersink",
    "CornerRoundingMill",
    "ThreadMill",
    "DrillBit",
    "DovetailCutter",
    "FlatEndmill",
    "FaceEndmill",
    "RadiusEndmill",
    "FormingTap",
    "CuttingTap",
    "KeyseatCutter",
)
type Handedness = Literal["Right", "Left"]


@dataclass(frozen=True, slots=True)
class ToolSegment:
    """One cone of a shaft or holder, bottom up."""

    thickness: float
    bottom_diameter: float
    top_diameter: float


@dataclass(frozen=True, slots=True)
class ToolThread:
    """The thread a tap or thread mill cuts."""

    pitch: float
    profile_deg: float
    taper_deg: float
    handedness: Handedness | None


@dataclass(frozen=True, slots=True)
class ThreadTip:
    kind: Literal["Point", "Flat", "Round"]
    width: float | None
    radius: float | None


@dataclass(frozen=True, slots=True)
class ToolGeometry:
    """tp-rs's neutral tool geometry, as a CAM tool dialog takes it."""

    diameter: float
    bottom_diameter: float
    flute_length: float
    length_below_holder: float
    flutes: int
    shaft: tuple[ToolSegment, ...]
    holder: tuple[ToolSegment, ...]
    corner_radius: float | None
    full_cone_deg: float | None
    taper_deg: float | None
    rounding_radius: float | None
    number_of_teeth: int | None
    thread_tip: ThreadTip | None
    thread: ToolThread | None


@dataclass(frozen=True, slots=True)
class MillingTool:
    """A rotating tool. ``key`` equals the plan's tool key (``plan.tools``),
    which says which library entry it came from."""

    key: ToolKey
    name: str
    kind: ToolKind
    geometry: ToolGeometry


@dataclass(frozen=True, slots=True)
class TurningTool:
    """A lathe insert in its holder. Read by name only: turning is not ported."""

    key: ToolKey
    name: str


type ExportTool = MillingTool | TurningTool


# ------------------------------------------------------------- job tables


@dataclass(frozen=True, slots=True)
class ExportFeature:
    tag: FeatureTag
    type: str
    """PascalCase feature type, e.g. ``Pocket`` (open vocabulary)."""
    direction: Vec3


@dataclass(frozen=True, slots=True)
class MillingSetup:
    index: int
    direction: Vec3
    wcs: Frame


@dataclass(frozen=True, slots=True)
class LatheSetup:
    """A turning setup (op1/op2). Not ported beyond its identity."""

    index: int
    op: int
    chuck: str


type ExportSetup = MillingSetup | LatheSetup


@dataclass(frozen=True, slots=True)
class StockBox:
    frame: Frame
    lower: Vec3
    upper: Vec3


@dataclass(frozen=True, slots=True)
class InitialStock:
    """``bounds`` are part coordinates; ``box`` is the block in its own frame."""

    bounds_min: Vec3
    bounds_max: Vec3
    box: StockBox | None


@dataclass(frozen=True, slots=True)
class Milling:
    rapid_feed_rate: float
    fixture_clearance_axial: float
    fixture_clearance_radial: float
    is_calculated: bool
    """False where tp-rs only planned the milling: nothing was simulated, no
    action has a toolpath, and heights may read high."""


@dataclass(frozen=True, slots=True)
class ModelFiles:
    """Entry names of one model, per format written (either may be absent)."""

    step: str | None
    x_b: str | None


# ------------------------------------------------------------ action plan

type Reference = Literal[
    "PartTop", "PartBottom", "StockTop", "StockBottom", "FeatureTop", "FeatureBottom"
]
REFERENCES: tuple[Reference, ...] = (
    "PartTop",
    "PartBottom",
    "StockTop",
    "StockBottom",
    "FeatureTop",
    "FeatureBottom",
)


@dataclass(frozen=True, slots=True)
class RelativeHeight:
    """A height ``offset`` above ``reference``. A feature's reference names
    ``point``, a point of its faces at that height (part coordinates)."""

    reference: Reference
    offset: float
    point: Vec3 | None


@dataclass(frozen=True, slots=True)
class RelativeHeights:
    clearance: RelativeHeight
    top: RelativeHeight
    bottom: RelativeHeight


@dataclass(frozen=True, slots=True)
class Heights:
    """WCS z of the clearance plane and the band; ``feed_distance`` is how far
    above the material the tool slows from rapid to feed. ``bottom`` leaves no
    stock: the receiver stops the tip the axial stock above it."""

    clearance: float
    top: float
    bottom: float
    feed_distance: float
    relative: RelativeHeights | None


type LeadKind = Literal[
    "HorizontalArc", "VerticalArc", "ReverseVerticalArc", "TangentialArc"
]


@dataclass(frozen=True, slots=True)
class LeadArc:
    kind: LeadKind
    radius: float
    sweep_deg: float
    extension: float


@dataclass(frozen=True, slots=True)
class LeadRamp:
    angle_deg: float
    height: float


@dataclass(frozen=True, slots=True)
class Leads:
    lead_in: LeadArc | LeadRamp | None
    lead_out: LeadArc | None


@dataclass(frozen=True, slots=True)
class Links:
    """A gap within a level stays down up to ``stay_down_within`` mm (None:
    whatever its length); between levels it lifts where
    ``lifts_between_levels``."""

    stay_down_within: float | None
    lifts_between_levels: bool


type CollisionResponse = Literal["LeaveOut", "Lift"]


@dataclass(frozen=True, slots=True)
class Collision:
    shaft_clearance: float | None
    holder_clearance: float
    response: CollisionResponse


@dataclass(frozen=True, slots=True)
class Feeds:
    spindle_rpm: float
    cutting_feed_rate: float
    plunge_feed_rate: float
    retract_feed_rate: float | None
    """None where the tool leaves the material at rapid."""


@dataclass(frozen=True, slots=True)
class ToolpathSection:
    kind: str
    """``Cutting``, ``Approach``, ``LeadIn``, ``Connection...``, ``LeadOut``,
    ``Retract``; read an unknown kind as a link."""
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class ToolpathColumn:
    name: str
    type: Literal["f64", "u32"]
    count: int
    width: int


@dataclass(frozen=True, slots=True)
class ToolpathSidecar:
    """Where an action's calculated moves are, and how they are laid out."""

    file: str
    columns: tuple[ToolpathColumn, ...]
    sections: tuple[ToolpathSection, ...]


# --------------------------------------------------------------- tactics

type Surfaces = Literal["Features", "Blends", "WholePart"]
type CutDirection = Literal["Climb", "Both"]


@dataclass(frozen=True, slots=True)
class FaceTactic:
    outlines: tuple[Curve, ...]
    """The in-process stock's outlines at the face: the region swept."""
    layers: int
    stepover: float
    pass_angle_deg: float
    """From the tool frame's x towards its y."""
    pass_extension: float
    side_extension: float


@dataclass(frozen=True, slots=True)
class Ramp:
    angle_deg: float
    length_ratio: float
    """Helix diameter as a fraction of the tool's."""
    min_diameter_ratio: float


@dataclass(frozen=True, slots=True)
class RoughTactic:
    family: Literal["AdaptiveRough", "TraditionalRough"]
    surfaces: Surfaces
    containment: tuple[Curve, ...] | None
    stepdown: float
    stepover: float
    ramp: Ramp
    fine_step: float | None
    min_fine_step: float | None
    ignore_thinner_than: float | None
    machines_flats: bool | None
    target_stepover: float | None
    min_trochoid_radius: float | None
    conventional_feed_rate: float | None
    lead_out_radius: float | None


@dataclass(frozen=True, slots=True)
class ContourTactic:
    """Walls with the metal on their left (a pocket's clockwise, a boss's
    counterclockwise, an open run as it runs)."""

    surfaces: Surfaces
    walls: tuple[Curve, ...]
    containment: tuple[Curve, ...] | None
    stepdown: float
    feed_out_above: float | None
    axis_offset: float | None
    """How far a corner rounder's axis stands off the walls."""


@dataclass(frozen=True, slots=True)
class TraceLap:
    points: tuple[Vec3, ...]
    """The tip's own path in the setup's tool frame, stocks included."""
    is_closed: bool


@dataclass(frozen=True, slots=True)
class TraceTactic:
    laps: tuple[TraceLap, ...]


@dataclass(frozen=True, slots=True)
class SlotTactic:
    outlines: tuple[Curve, ...]
    stepdown: float


@dataclass(frozen=True, slots=True)
class AnnularFloor:
    center: tuple[float, float]
    inner_radius: float
    outer_radius: float
    z: float


@dataclass(frozen=True, slots=True)
class FloorTactic:
    surfaces: Surfaces
    stepover: float
    pattern: Literal["Sweep", "Annular"]
    containment: tuple[Curve, ...] | None
    """A sweep's outline; None where tp-rs could read none."""
    floors: tuple[AnnularFloor, ...]
    """An annular pattern's rings; empty for a sweep."""


@dataclass(frozen=True, slots=True)
class BoreTactic:
    walls: tuple[Curve, ...]
    stepdown: float
    """A helix's pitch where ``is_helical``."""
    is_helical: bool


@dataclass(frozen=True, slots=True)
class HoleLine:
    """From where the tool starts feeding to where the tip stops (no stock)."""

    start: Vec3
    bottom: Vec3


@dataclass(frozen=True, slots=True)
class ThreadMillTactic:
    holes: tuple[HoleLine, ...]
    hop: float
    side: Literal["Internal", "External"]
    handedness: Handedness
    pitch: float
    diameter: float
    height: float
    radial_cuts: int
    finish_allowance: float
    lead_extension: float


@dataclass(frozen=True, slots=True)
class ChamferTactic:
    edges: tuple[Curve, ...]
    width: float
    axial_shift: float
    """How far below the edge the tip rides."""


@dataclass(frozen=True, slots=True)
class UndercutTactic:
    surfaces: Surfaces
    walls: tuple[Curve, ...]
    tip_top: float
    levels: tuple[float, ...]
    flute_length: float | None
    flats: Literal["None", "Floor", "FloorAndCeiling"]


@dataclass(frozen=True, slots=True)
class SpiralCone:
    """In the setup's tool frame, its axis along z through ``center``."""

    center: tuple[float, float]
    top_radius: float
    top: float
    bottom_radius: float
    bottom: float


@dataclass(frozen=True, slots=True)
class SurfaceFinishTactic:
    surfaces: Surfaces
    stepover: float
    pattern: Literal["Scallop", "Geodesic", "Spiral"]
    bound: Literal["Containment", "Silhouette"] | None
    """A scallop's bound: where the tool may stand, or the faces' silhouette."""
    bound_curves: tuple[Curve, ...]
    silhouette_margin: float | None
    morphs: bool | None
    """A geodesic's: blend between a band's two edges."""
    cones: tuple[SpiralCone, ...]


type DrillCycleKind = Literal["Spot", "Drill", "Countersink", "Tap"]


@dataclass(frozen=True, slots=True)
class Peck:
    depth: float
    retract: float


@dataclass(frozen=True, slots=True)
class DrillCycleTactic:
    cycle: DrillCycleKind
    peck: Peck | None
    holes: tuple[HoleLine, ...]
    hop: float


@dataclass(frozen=True, slots=True)
class UnknownTactic:
    """A family this reader does not know: kept by name, never translated."""

    family: str


type Tactic = (
    FaceTactic
    | RoughTactic
    | ContourTactic
    | TraceTactic
    | SlotTactic
    | FloorTactic
    | BoreTactic
    | ThreadMillTactic
    | ChamferTactic
    | UndercutTactic
    | SurfaceFinishTactic
    | DrillCycleTactic
    | UnknownTactic
)


@dataclass(frozen=True, slots=True)
class ActionPlan:
    """What the plan decided for a milling action."""

    heights: Heights
    is_through: bool
    cut_direction: CutDirection | None
    leads: Leads
    links: Links | None
    collision: Collision | None
    feeds: Feeds
    tolerance: float
    arc_fit_tolerance: float | None
    tactic: Tactic
    sheets: ModelFiles | None
    """The faces the action machines, as sheet bodies; None for the whole part."""
    toolpath: ToolpathSidecar | None


@dataclass(frozen=True, slots=True)
class MillingAction:
    """A milling action in machining order. ``index`` is its place in the
    job's ``actions``. There is no action id: join a plan's actions by setup and
    order (``camkit.cam_export.translate.join_plan``)."""

    index: int
    setup: int
    intent: str
    features: tuple[FeatureTag, ...]
    tool: ToolKey
    axial_stock_to_leave: float
    radial_stock_to_leave: float
    failed: str | None
    plan: ActionPlan | None
    """None for an action refused before it was planned."""


@dataclass(frozen=True, slots=True)
class TurningAction:
    """A turning action. Not ported beyond its identity."""

    index: int
    setup: int
    operation: str
    tool: ToolKey


type ExportAction = MillingAction | TurningAction
