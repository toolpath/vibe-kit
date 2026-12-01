"""Translate a CAM export's turning into Fusion's: a turning setup per lathe
setup and, per turning action, the turning operations Fusion builds it with.
Pure: no Fusion here.

UNWIRED AND UNTESTED. Nothing in the kit imports this module: the reader
decodes lathe setups and turning actions by identity only (the records below
are what a reader will fill), preview reports turning as
``unsupported_strategy``, and no lathe plan has been applied live. Only the
unit tests of this port exercise it. Kept to be wired in a later change.

The export states turning in its frame's ``(z, r)``: z along the axis from the
frame's location, r out from it. A lathe setup's WCS stands on that location,
its Z along the axis away from the chuck (+z for op1, which holds the -z end,
-z for op2) and its X along the frame's radial, so a z is WCS Z as itself in
op1 and negated in op2.

Ported from vibe-kit (``tp_import/turning.py``), typed.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from camkit._json import JSONValue
from camkit.geometry import Frame, Vec3

from .operations import (
    OperationSpec,
    ParamValue,
    PointSelection,
    SheetSelection,
    Unmapped,
    _Op,
    choice,
    from_wcs,
    lettered,
    mm,
    rpm,
)

GENERAL, BORING, GROOVING, THREADING = (
    "turning general",
    "turning boring",
    "turning grooving",
    "turning threading",
)
"""Fusion's turning tool types: what the insert is and how its holder carries it."""

DEFAULT_OVERALL_LENGTH_MM = 125.0
DEFAULT_HEAD_LENGTH_MM = 32.0
DEFAULT_INSERT_SIZE_MM = 10.0
DEFAULT_INSERT_THICKNESS_MM = 4.0
"""Holder and insert dimensions the export leaves unstated, as Fusion's metric
samples state them."""

COMPENSATION: Mapping[str, str] = {"TipTangent": "tip tangent", "Tip": "tip"}

DRILL_CLEARANCE_MM = 10.0
DRILL_RETRACT_MM = 5.0
DRILL_FEED_MM = 2.0
"""Where a drill on the lathe clears, retracts to and starts feeding, over the
hole's mouth."""

PART_OFF_OVERTRAVEL_MM = 0.5
"""How far past the axis (or the hole it opens onto) tp-rs's part-off runs the
blade's corner."""
GROOVE_STEPOVER_MM = 1.0
"""ModuleWorks' groove stepover, which it evens across the groove."""
THREAD_INFEED_DEG = 30.0
"""The flank ModuleWorks' threading infeeds along, from the radial."""

type Chuck = Literal["MinusZ", "PlusZ"]
type ZR = tuple[float, float]
"""A point of the turning frame: ``(z, r)``."""


# ------------------------------------------------------------------ records


@dataclass(frozen=True, slots=True)
class TurningFrame:
    location: Vec3
    direction: Vec3
    radial: Vec3


@dataclass(frozen=True, slots=True)
class Grip:
    z_min: float
    z_max: float
    diameter: float


@dataclass(frozen=True, slots=True)
class LatheHold:
    """A lathe setup: which end the chuck holds and where it grips."""

    op: int
    chuck: Chuck
    grip: Grip


@dataclass(frozen=True, slots=True)
class TurnedFeature:
    type: str
    """``OdProfile``, ``IdProfile``, ``Face``, ``OdGroove``, ``FaceGroove``,
    ``OdThread``, ``AxialHole``..."""
    curves: tuple[tuple[ZR, ...], ...]
    approach: Chuck = "MinusZ"
    z: float = 0.0
    pitch: float | None = None
    depth: float | None = None
    handedness: Literal["Right", "Left"] | None = None
    axial_stock_to_leave: float = 0.0
    radial_stock_to_leave: float = 0.0


@dataclass(frozen=True, slots=True)
class Cutting:
    constant_surface_speed: bool
    surface_speed_m_per_min: float | None = None
    spindle_rpm: float | None = None
    feed_per_rev: float | None = None
    depth_of_cut: float | None = None


@dataclass(frozen=True, slots=True)
class TurningAction:
    name: str
    operation: str
    """``Face``, ``OdRough``, ``IdRough``, ``OdFinish``, ``IdFinish``,
    ``Groove``, ``Thread``, ``PartOff``, ``Drill``."""
    turned_features: tuple[str, ...]
    tool: str
    cutting: Cutting
    is_supported: bool = False
    rough_axial_stock_to_leave: float = 0.0
    rough_radial_stock_to_leave: float = 0.0
    tolerance: float | None = None
    drill_tips: Mapping[str, float] = field(default_factory=dict)
    parting_station: float | None = None
    thread_spindle_rpm: Mapping[str, float] = field(default_factory=dict)
    sheet_step: str | None = None
    failed: bool = False


@dataclass(frozen=True, slots=True)
class Insert:
    kind: Literal["General", "Grooving", "Threading"]
    shape: str = ""
    clearance_deg: float = 0.0
    corner_radius: float = 0.0
    thickness: float = DEFAULT_INSERT_THICKNESS_MM
    inscribed_circle: float = DEFAULT_INSERT_SIZE_MM
    width: float = 0.0
    profile_deg: float = 60.0
    pitch_min: float = 0.0
    pitch_max: float = 0.0
    tip_radius: float = 0.0
    is_internal: bool = False


@dataclass(frozen=True, slots=True)
class Holder:
    hand: Literal["Right", "Left", "Neutral"]
    shank: Literal["Round", "Square"]
    height: float
    width: float
    style: str | None = None
    functional_width: float | None = None
    overall_length: float = DEFAULT_OVERALL_LENGTH_MM


@dataclass(frozen=True, slots=True)
class LatheTool:
    """An insert in its holder, mounted at an angle."""

    name: str
    insert: Insert
    holder: Holder | None = None
    angle_deg: float = 0.0
    compensation: str = "TipTangent"
    product_id: str = ""
    vendor: str = ""


@dataclass(frozen=True, slots=True)
class LatheDrill:
    diameter: float


@dataclass(frozen=True, slots=True)
class TurningJob:
    frame: TurningFrame
    max_spindle_rpm: float
    features: Mapping[str, TurnedFeature]
    tools: Mapping[str, LatheTool | LatheDrill]
    stock_outline: tuple[tuple[ZR, ...], ...] = ()


# ------------------------------------------------------------------ setups


def axis_z(setup: LatheHold) -> float:
    """+1 where the setup's WCS Z runs along the frame's z (op1, the chuck at
    -z), else -1."""
    return 1.0 if setup.chuck == "MinusZ" else -1.0


def wcs(job: TurningJob, setup: LatheHold) -> Frame:
    """The lathe setup's WCS in part mm: on the frame's location, Z along the
    axis away from the chuck, X along the frame's radial."""
    f = job.frame
    return Frame(f.location, f.radial, f.direction.scaled(axis_z(setup)))


def place(job: TurningJob, z: float, r: float = 0.0) -> Vec3:
    """The point at ``(z, r)`` of the turning frame, in part mm."""
    f = job.frame
    return f.location + f.direction.scaled(z) + f.radial.scaled(r)


def stock_cylinder(job: TurningJob) -> tuple[float, float, float]:
    """The initial stock as the cylinder round its outline: ``(z_min, z_max,
    radius)``."""
    points = [p for loop in job.stock_outline for p in loop]
    return (
        min(p[0] for p in points),
        max(p[0] for p in points),
        max(p[1] for p in points),
    )


def chuck_front(setup: LatheHold) -> float:
    """The z where the jaws' front face stands: the grip's end toward the part."""
    return setup.grip.z_max if setup.chuck == "MinusZ" else setup.grip.z_min


# ------------------------------------------------------------------ tools


def fusion_tool(tool_guid: str, tool: LatheTool, number: int) -> dict[str, JSONValue]:
    """Fusion turning tool JSON (``adsk.cam.Tool.createFromJson``) for an
    insert in its holder, mm. Only for a crib that cannot carry the insert."""
    insert, holder = tool.insert, tool.holder
    if holder is None:
        raise Unmapped(f"{tool.name} states no holder")
    round_shank = holder.shank == "Round"
    along_axis = round_shank or abs(tool.angle_deg % 180 - 90) < 45
    geometry: dict[str, JSONValue] = {
        "EPSR": 0,
        "LH": 0,
        "OAL": DEFAULT_INSERT_SIZE_MM,
        "RA": 0,
        "RE": insert.corner_radius,
        "S": insert.thickness,
        "SCTY": "T",
        "TC": "M",
        "INSD": insert.inscribed_circle,
        "tool_grooveWidth": 0,
        "tool_insertWidth": 0,
        "tool_internalThread": False,
    }
    style = holder.style
    if insert.kind == "General":
        tool_type = BORING if along_axis else GENERAL
        geometry.update(
            {
                "SC": insert.shape,
                "SIZE_SPECIFICATION_MODE": "IC",
                "RA": insert.clearance_deg,
            }
        )
        holder_style = (
            f"boring bar {(style or 'l').lower()}" if along_axis else style or "L"
        )
    elif insert.kind == "Grooving":
        tool_type = GROOVING
        full_radius = 2 * insert.corner_radius >= insert.width - 1e-9
        geometry.update(
            {
                "SC": "groove round" if full_radius else "groove square",
                "tool_grooveWidth": insert.width,
                "tool_insertWidth": insert.width,
            }
        )
        holder_style = "groove internal" if along_axis else "groove external"
    else:
        tool_type = THREADING
        geometry.update(
            {
                "SC": "thread iso triple",
                "RE": 0,
                "TP": insert.pitch_max,
                "TPN": insert.pitch_min,
                "TPX": insert.pitch_max,
                "thread-profile-angle": insert.profile_deg,
                "thread-tip-radius": insert.tip_radius,
                "thread-tip-type": "round",
                "tool_internalThread": insert.is_internal,
            }
        )
        holder_style = "thread straight"
    return {
        "type": tool_type,
        "unit": "millimeters",
        "description": tool.name,
        "guid": tool_guid,
        "product-id": tool.product_id,
        "vendor": tool.vendor,
        "BMC": "carbide",
        "geometry": geometry,
        "holder": {
            "CW": holder.functional_width or holder.width,
            "H": holder.height,
            "W": holder.width,
            "HAND": {"Right": "R", "Left": "L", "Neutral": "N"}[holder.hand],
            "LH": DEFAULT_HEAD_LENGTH_MM,
            "MTP": "D",
            "OAL": holder.overall_length,
            "THSC": holder_style,
            "tool_endCutting": True,
            "tool_leadingAngle": 0,
            "tool_roundShank": round_shank,
            "tool_sideCutting": True,
            "tool_trailingAngle": 0,
        },
        "setup": {
            "HAND": True,
            "angle": tool.angle_deg,
            # Fusion refers a grooving tool to its insert's center, tp-rs to its tip.
            "compensation": "insert center"
            if tool_type == GROOVING
            else COMPENSATION.get(tool.compensation, "tip tangent"),
            "tool_grooveCompOppositeEdge": False,
            "tool_shaftAxisAngle": 0,
        },
        "post-process": {"number": number},
    }


# ------------------------------------------------------------- operations

type _Turner = Callable[
    [
        TurningAction,
        list[TurnedFeature],
        TurningJob,
        LatheHold,
        Sequence[TurningAction],
    ],
    list[_Op],
]


def translate(
    action: TurningAction,
    job: TurningJob,
    setup: LatheHold,
    before: Sequence[TurningAction] = (),
) -> tuple[OperationSpec, ...]:
    """The Fusion operations for one turning action of ``setup``; ``before``
    are the setup's actions ahead of it (a bore's drills). Raises ``Unmapped``
    where there is none."""
    t = TRANSLATORS.get(action.operation)
    if t is None:
        raise Unmapped(f"no Fusion translation for a {action.operation}")
    features = [job.features[tag] for tag in action.turned_features]
    if not features:
        raise Unmapped(f"a {action.operation} of no feature")
    out: list[OperationSpec] = []
    for op in t(action, features, job, setup, before):
        # What the action runs at, under what the operation sets of its own.
        op.parameters = {**feeds(action, job, op.strategy), **op.parameters}
        op.optional = {
            **(op.optional or {}),
            # Every piece of the stock it takes, one after another, as tp-rs.
            "machineMultipleRegions": True,
            # Where the strategy has a tailstock: whether it supports the part.
            "useTailstock": action.is_supported,
            # Not every strategy holds the spindle's ceiling: a drill does not.
            "tool_maximumSpindleSpeed": rpm(job.max_spindle_rpm),
        }
        if action.tolerance is not None:
            op.parameters["tolerance"] = mm(action.tolerance)
        out.append(op.build())
    return tuple(out)


def feeds(
    action: TurningAction, job: TurningJob, strategy: str
) -> dict[str, ParamValue]:
    """What the action runs at, as the operation's own tool parameters."""
    cutting = action.cutting
    params: dict[str, ParamValue] = {}
    if strategy == "drill":
        # A drill turns at its own spindle speed and feeds per minute.
        drill = job.tools[action.tool]
        if not isinstance(drill, LatheDrill):
            raise Unmapped(f"tool {action.tool} of a drill is no drill")
        speed = cutting.spindle_rpm
        if speed is None:
            if cutting.surface_speed_m_per_min is None:
                raise Unmapped("a drill with neither a spindle nor a surface speed")
            speed = cutting.surface_speed_m_per_min * 1000 / (math.pi * drill.diameter)
        speed = min(speed, job.max_spindle_rpm)
        params["tool_spindleSpeed"] = rpm(speed)
        if cutting.feed_per_rev is not None:
            params["tool_feedPlunge"] = f"{cutting.feed_per_rev * speed:.6f} mmpm"
        return params
    params["tool_useConstantSurfaceSpeed"] = cutting.constant_surface_speed
    if cutting.surface_speed_m_per_min is not None:
        params["tool_surfaceSpeed"] = f"{cutting.surface_speed_m_per_min:.6f} m/min"
    if cutting.spindle_rpm is not None:
        params["tool_spindleSpeed"] = rpm(cutting.spindle_rpm)
    if cutting.feed_per_rev is not None:
        params["tool_useFeedPerRevolution"] = True
        for name in ("tool_feedCuttingRel", "tool_feedEntryRel", "tool_feedExitRel"):
            params[name] = mm(cutting.feed_per_rev)
    return params


def z_range(features: Sequence[TurnedFeature], setup: LatheHold) -> tuple[float, float]:
    """The features' curves' extent along the setup's WCS Z: ``(back, front)``."""
    s = axis_z(setup)
    zs = [s * p[0] for f in features for curve in f.curves for p in curve]
    return min(zs), max(zs)


def confine(
    features: Sequence[TurnedFeature], setup: LatheHold
) -> dict[str, ParamValue]:
    """Front and back heights holding an operation to its features' stretch."""
    back, front = z_range(features, setup)
    return {**from_wcs("frontHeight", front), **from_wcs("backHeight", back)}


def bore_limit(
    action: TurningAction,
    features: Sequence[TurnedFeature],
    job: TurningJob,
    before: Sequence[TurningAction],
) -> dict[str, ParamValue]:
    """Inside, the bar turns no nearer the axis than the hole a drill before
    it opened (one that ran, over the same features), or else the bore's
    narrowest, and clears halfway in from it. Fusion's defaults put both on
    the axis on solid stock, and the bar crosses it retracting there. Its
    radius modes keep no value through generation, so both stand out from the
    stock's inner diameter."""
    narrowest = min(p[1] for f in features for curve in f.curves for p in curve)
    tags = set(action.turned_features)
    drilled = [
        tool.diameter / 2
        for a in before
        if a.operation == "Drill"
        and not a.failed
        and tags & set(a.turned_features)
        and isinstance(tool := job.tools.get(a.tool), LatheDrill)
    ]
    r = min([*drilled, narrowest])
    return {
        "innerRadius_mode": choice("from stock id"),
        "innerRadius_offset": mm(r),
        "innerClearance_mode": choice("from stock id"),
        "innerClearance_offset": mm(r / 2),
    }


def is_inside(features: Sequence[TurnedFeature]) -> bool:
    return all(f.type.startswith("Id") or f.type == "AxialHole" for f in features)


def stock_to_leave(
    features: Sequence[TurnedFeature], action: TurningAction, rough: bool
) -> dict[str, ParamValue]:
    """Radial (X) and axial (Z) stock to leave: the most any feature leaves,
    and a rough's allowance for its finish on top."""
    radial = max(f.radial_stock_to_leave for f in features)
    axial = max(f.axial_stock_to_leave for f in features)
    if rough:
        radial += action.rough_radial_stock_to_leave
        axial += action.rough_axial_stock_to_leave
    if radial == 0 and axial == 0:
        return {"useStockToLeave": False}
    return {
        "useStockToLeave": True,
        "xStockToLeave": mm(radial),
        "zStockToLeave": mm(axial),
    }


def face(
    action: TurningAction,
    features: list[TurnedFeature],
    job: TurningJob,
    setup: LatheHold,
    before: Sequence[TurningAction],
) -> list[_Op]:
    """Each face faced to its z, leaving its axial stock."""
    ops = []
    for name, feature in lettered(action.name, features):
        axial = feature.axial_stock_to_leave
        params: dict[str, ParamValue] = {
            **from_wcs("frontHeight", axis_z(setup) * feature.z),
            "useStockToLeave": bool(axial),
        }
        optional: dict[str, ParamValue] = (
            {"verticalStockToLeave": mm(axial)} if axial else {}
        )
        depth = action.cutting.depth_of_cut
        if depth:
            # tp-rs faces in layers its depth of cut deep; Fusion's face takes
            # the stock in one pass unless told.
            params["doMultiplePasses"] = True
            params["stepover"] = mm(depth)
        ops.append(_Op(name, "turning_face", params, optional=optional))
    return ops


def profile(strategy: str, rough: bool) -> _Turner:
    def translate_one(
        action: TurningAction,
        features: list[TurnedFeature],
        job: TurningJob,
        setup: LatheHold,
        before: Sequence[TurningAction],
    ) -> list[_Op]:
        inside = is_inside(features)
        params: dict[str, ParamValue] = {
            "turningMode": choice("inner" if inside else "outer"),
            **confine(features, setup),
            **stock_to_leave(features, action, rough),
        }
        after = bore_limit(action, features, job, before) if inside else {}
        optional: dict[str, ParamValue] = {}
        depth = action.cutting.depth_of_cut
        if rough and depth:
            optional["depthOfCut"] = mm(depth)
        return [
            _Op(action.name, strategy, params, None, after or None, optional or None)
        ]

    return translate_one


def groove(
    action: TurningAction,
    features: list[TurnedFeature],
    job: TurningJob,
    setup: LatheHold,
    before: Sequence[TurningAction],
) -> list[_Op]:
    if any(f.type == "FaceGroove" for f in features):
        raise Unmapped("a face groove: Fusion's grooving turns along the axis")
    params: dict[str, ParamValue] = {
        "turningMode": choice("inner" if is_inside(features) else "outer"),
        **confine(features, setup),
        **stock_to_leave(features, action, rough=False),
        # tp-rs's plunges, evened a millimetre or less apart across the
        # groove, with no cleanup pass over the cusps between them.
        "useEvenDepthOfCut": True,
        "maximumGrooveStepover": mm(GROOVE_STEPOVER_MM),
        "cuspCleanupMethod": choice("noCleanup"),
    }
    return [_Op(action.name, "turning_groove_roughing", params)]


def thread(
    action: TurningAction,
    features: list[TurnedFeature],
    job: TurningJob,
    setup: LatheHold,
    before: Sequence[TurningAction],
) -> list[_Op]:
    """Each thread cut along its stretch at its pitch, depth and hand."""
    selection = thread_faces(action)
    ops = []
    pairs = zip(lettered(action.name, features), action.turned_features, strict=True)
    for (name, feature), tag in pairs:
        if feature.pitch is None or feature.depth is None:
            raise Unmapped(f"thread {tag} states no pitch or depth")
        params: dict[str, ParamValue] = {
            "turningMode": choice("inner" if is_inside([feature]) else "outer"),
            "threadDefinition": choice("manual"),
            "threadPitch": mm(feature.pitch),
            "threadDepth": mm(feature.depth),
            "threadingHand": choice(
                "left" if feature.handedness == "Left" else "right"
            ),
            **confine([feature], setup),
        }
        # One spindle speed over the whole thread: tp-rs's.
        speed = action.thread_spindle_rpm.get(tag)
        if speed is not None:
            params["tool_useConstantSurfaceSpeed"] = False
            params["tool_spindleSpeed"] = rpm(speed)
        first = action.cutting.depth_of_cut
        if first:
            # tp-rs's infeed: equal-area passes, the first its depth of cut and
            # the k-th first * sqrt(k) down, along the flank. Fusion's reduced
            # infeed is that rule, set by how many passes reach the depth.
            params["infeedMode"] = choice("reduced")
            params["numberOfStepdowns"] = max(1, round((feature.depth / first) ** 2))
            params["infeedAngle"] = f"{THREAD_INFEED_DEG} deg"
        ops.append(_Op(name, "turning_thread", params, selection))
    return ops


def thread_faces(action: TurningAction) -> SheetSelection | None:
    """The thread's faces from the action's sheet: an action of several
    threads holds them all in one sheet, which no one thread's operation can
    take."""
    if action.sheet_step is None:
        return None
    if len(action.turned_features) > 1:
        raise Unmapped("several threads in one action: its sheet holds all their faces")
    return SheetSelection("threadFaces", action.sheet_step, as_faces=True)


def part_off(
    action: TurningAction,
    features: list[TurnedFeature],
    job: TurningJob,
    setup: LatheHold,
    before: Sequence[TurningAction],
) -> list[_Op]:
    """A stub parted off beyond the face it leaves, at tp-rs's parting
    station: the blade's side toward the part there, which puts its center,
    Fusion's reference for a grooving tool, half its width further out."""
    [feature] = features
    blade = job.tools[action.tool]
    if not isinstance(blade, LatheTool) or action.parting_station is None:
        raise Unmapped("a part-off with no blade or parting station")
    width = blade.insert.width
    away = -1.0 if feature.approach == "MinusZ" else 1.0
    center = action.parting_station + away * width / 2
    params: dict[str, ParamValue] = {
        **from_wcs("backHeight", axis_z(setup) * center),
        # Past the axis by tp-rs's overtravel at the blade's corner: no pip.
        "belowInnerRadiusDistance": mm(
            PART_OFF_OVERTRAVEL_MM + blade.insert.corner_radius
        ),
    }
    return [_Op(action.name, "turning_part", params)]


def drill(
    action: TurningAction,
    features: list[TurnedFeature],
    job: TurningJob,
    setup: LatheHold,
    before: Sequence[TurningAction],
) -> list[_Op]:
    """A hole drilled on the axis from its mouth toward the chuck, its tip to
    tp-rs's deepest station for it."""
    _, front = z_range(features, setup)
    tips = list(action.drill_tips.values())
    if not tips:
        raise Unmapped("a drill with no hole to drill")
    back = min(axis_z(setup) * tip for tip in tips)
    top = place(job, axis_z(setup) * front)
    params: dict[str, ParamValue] = {
        "holeMode": choice("selection-points"),
        "cycleType": choice("drilling"),
        # Over the mouth, each over the one below it, as Fusion requires.
        **from_wcs("clearanceHeight", front + DRILL_CLEARANCE_MM),
        **from_wcs("retractHeight", front + DRILL_RETRACT_MM),
        **from_wcs("feedHeight", front + DRILL_FEED_MM),
        **from_wcs("topHeight", front),
        **from_wcs("bottomHeight", back),
    }
    return [_Op(action.name, "drill", params, PointSelection("holePoints", (top,)))]


TRANSLATORS: Mapping[str, _Turner] = {
    "Face": face,
    "OdRough": profile("turning_profile_roughing", rough=True),
    "IdRough": profile("turning_profile_roughing", rough=True),
    "OdFinish": profile("turning_profile_finishing", rough=False),
    "IdFinish": profile("turning_profile_finishing", rough=False),
    "Groove": groove,
    "Thread": thread,
    "PartOff": part_off,
    "Drill": drill,
}


__all__ = [
    "TRANSLATORS",
    "Cutting",
    "Grip",
    "Holder",
    "Insert",
    "LatheDrill",
    "LatheHold",
    "LatheTool",
    "TurnedFeature",
    "TurningAction",
    "TurningFrame",
    "TurningJob",
    "chuck_front",
    "fusion_tool",
    "place",
    "stock_cylinder",
    "translate",
    "wcs",
]
