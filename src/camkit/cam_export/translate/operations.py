"""Translate a pass into Fusion operation specs: strategy, ordered parameter
writes, and what to select.

``translate_pass(spec, wcs)`` returns one or more ``OperationSpec``s (Fusion
splits some passes: drill holes of differing depths, floors at several levels,
an open wall's bands, a dovetail's levels) or raises ``Unmapped`` with the
reason. Pure: no Fusion here. A host draws each selection's curves or points
in a helper sketch (or imports the sheet STEP), creates the operation with the
'input' and 'optional' writes on its OperationInput, selects, then applies the
'after_selection' writes (see ``quirks``).

Ported from toolpath/f360-experiments (``tp_import/operations.py``), typed.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal

from camkit.cam_export.records import Links
from camkit.errors import CamKitError
from camkit.geometry import Frame, Vec3

from . import quirks
from .passes import (
    LEVEL_TOL_MM,
    Chain,
    HeightRef,
    HoleSpan,
    PassKind,
    PassSpec,
    wcs_z,
)

type ParamValue = bool | int | str
"""A Fusion parameter value: a bool or int set as is, or an expression."""
type Stage = Literal["input", "optional", "after_selection"]
"""When a write happens: ``input`` on the OperationInput (the strategy must
have it), ``optional`` likewise but only where the strategy has it, and
``after_selection`` once the selection is set (the selection resets some)."""


class Unmapped(CamKitError):
    """No Fusion translation for a pass; ``reason`` says why."""

    def __init__(self, reason: str) -> None:
        super().__init__("unmapped_pass", reason)
        self.reason = reason


# ---------------------------------------------------------------- the spec


@dataclass(frozen=True, slots=True)
class ParameterWrite:
    name: str
    value: ParamValue
    unit: str | None
    """``mm``, ``deg`` or ``rpm`` for a quantity expression; None otherwise."""
    stage: Stage


@dataclass(frozen=True, slots=True)
class SelectedChain:
    chain: Chain
    reversed: bool
    """Select the chain reversed, putting the tool on its right (Fusion runs
    the tool on the left of a chain as drawn)."""


@dataclass(frozen=True, slots=True)
class CurveSelection:
    """Draw ``chains`` (part coordinates) and chain-select them into ``param``."""

    param: str
    chains: tuple[SelectedChain, ...]


@dataclass(frozen=True, slots=True)
class PointSelection:
    """Draw sketch points (part coordinates) and select them into ``param``."""

    param: str
    points: tuple[Vec3, ...]


@dataclass(frozen=True, slots=True)
class SheetSelection:
    """Import the export entry ``step`` (a sheet body) and select it into
    ``param``: its face contours for a boundary, its faces for drive surfaces."""

    param: str
    step: str
    as_faces: bool


@dataclass(frozen=True, slots=True)
class CylinderSelection:
    """Select the part's own cylindrical faces found by a point on each wall,
    within ``tolerance`` (mm) of it: the one selection that touches the part."""

    param: str
    points: tuple[Vec3, ...]
    tolerance: float


type Selection = CurveSelection | PointSelection | SheetSelection | CylinderSelection


@dataclass(frozen=True, slots=True)
class OperationSpec:
    """One Fusion operation to create, in write order."""

    name: str
    strategy: str
    writes: tuple[ParameterWrite, ...]
    selection: Selection | None
    shaft_and_holder_mode: str | None
    """A choice expression for the shaft-and-holder mode, set only where the
    strategy offers it (``quirks.SHAFT_AND_HOLDER_MODES``)."""

    def _stage(self, stage: Stage) -> dict[str, ParamValue]:
        return {w.name: w.value for w in self.writes if w.stage == stage}

    @property
    def parameters(self) -> dict[str, ParamValue]:
        return self._stage("input")

    @property
    def optional(self) -> dict[str, ParamValue]:
        return self._stage("optional")

    @property
    def after_selection(self) -> dict[str, ParamValue]:
        return self._stage("after_selection")


@dataclass
class _Op:
    """A spec under construction (dicts keep their write order)."""

    name: str
    strategy: str
    parameters: dict[str, ParamValue]
    selection: Selection | None = None
    after_selection: dict[str, ParamValue] | None = None
    optional: dict[str, ParamValue] | None = None
    mode: str | None = None

    def build(self) -> OperationSpec:
        stages: tuple[tuple[Stage, dict[str, ParamValue]], ...] = (
            ("input", self.parameters),
            ("optional", self.optional or {}),
            ("after_selection", self.after_selection or {}),
        )
        writes = [
            ParameterWrite(k, v, _unit(v), stage)
            for stage, params in stages
            for k, v in params.items()
        ]
        return OperationSpec(
            self.name, self.strategy, tuple(writes), self.selection, self.mode
        )


def _unit(value: ParamValue) -> str | None:
    if isinstance(value, str):
        for unit in ("mm", "deg", "rpm"):
            if value.endswith(f" {unit}"):
                return unit
    return None


# ------------------------------------------------------------- expressions


def mm(value: float) -> str:
    return f"{value:.6f} mm"


def mm_value(expression: ParamValue) -> float:
    """The mm an ``mm`` expression holds, as it rounded them."""
    if not isinstance(expression, str) or not expression.endswith(" mm"):
        raise ValueError(f"not an mm expression: {expression!r}")
    return float(expression.removesuffix(" mm"))


def choice(value: str) -> str:
    return f"'{value}'"


def text(value: str) -> str:
    """Free text as an expression, escaped (``quirks.STRING_ESCAPE``)."""
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def rpm(value: float) -> str:
    return f"{value:.6f} rpm"


# ------------------------------------------------------ shared parameters


def fusion_smoothing(arc_fit_tolerance: float | None) -> dict[str, ParamValue]:
    """tp-rs's arc fit as Fusion's smoothing filter at that length; off where
    tp-rs leaves the points as cut (``quirks.SMOOTHING_LENGTH``)."""
    if arc_fit_tolerance is None:
        return {"smoothingFilter": False}
    return {
        "smoothingFilter": True,
        "legacySmoothingFilterTolerance": mm(arc_fit_tolerance),
    }


def fusion_links(links: Links | None) -> dict[str, ParamValue]:
    """tp-rs's links as Fusion's stay-down: within the distance stays down, no
    distance stays down whatever the length. Nothing where the export states no
    links (a rough and a hole cycle link themselves)."""
    if links is None:
        return {}
    within = links.stay_down_within
    return {
        "keepToolDown": within is None or within > 0,
        "stayDownDistance": mm(
            quirks.STAY_DOWN_ANYWHERE_MM if within is None else within
        ),
    }


def from_wcs(name: str, z: float) -> dict[str, ParamValue]:
    """Fusion's height ``name`` at WCS ``z``."""
    return {f"{name}_mode": choice("from wcs"), f"{name}_offset": mm(z)}


RECKONED_FROM: Mapping[str, tuple[str, ...]] = {
    "clearanceHeight": ("clearance",),
    "retractHeight": ("clearance", "top"),
    "feedHeight": ("top", "clearance"),
    "topHeight": ("top",),
    "bottomHeight": ("bottom",),
}
"""The tp-rs heights each Fusion height is reckoned from (see ``heights``)."""

REFERENCE_MODES: Mapping[str, str] = {
    "PartTop": "from surface top",
    "PartBottom": "from surface bottom",
    "StockTop": "from stock top",
    "StockBottom": "from stock bottom",
    "FeatureTop": "from point",
    "FeatureBottom": "from point",
}
"""Fusion's height mode for each tp-rs reference; a feature's measures from a
point of its faces, which the height selects."""


def is_usable(reference: HeightRef | None) -> bool:
    """Fusion has a mode for it, and it names a point exactly where that mode
    measures from one."""
    if reference is None or reference.reference not in REFERENCE_MODES:
        return False
    return (reference.point is not None) == (
        REFERENCE_MODES[reference.reference] == "from point"
    )


def offset_from(z: float, reference_z: float) -> float:
    """The offset putting a height at ``z`` from a reference at ``reference_z``,
    rounded as ``mm`` writes it, never -0."""
    return round(z - reference_z, 6) + 0.0


def places_alike(reference: HeightRef, fusion_z: float) -> bool:
    """Whether Fusion, placing ``reference`` at WCS ``fusion_z``, places it
    where tp-rs measures from."""
    return abs(fusion_z - reference.z) <= quirks.REFERENCE_TOL_MM


def lands_at(fusion_z: float, z: float) -> bool:
    """Whether a height Fusion places at ``fusion_z`` is the one at ``z``."""
    return abs(fusion_z - z) <= quirks.RESTATED_TOL_MM


def restate_heights(
    optional: Mapping[str, ParamValue], references: Mapping[str, HeightRef]
) -> dict[str, tuple[float, HeightRef]]:
    """Which WCS heights in ``optional`` read better from a tp-rs reference:
    each height's z and the nearest usable reference of the heights it is
    reckoned from (the first of two as near). A height level with one before
    it takes that one's reference, or stays WCS z with it: Fusion holds feed
    under retract, and offsets from two references round apart.

    A host restates them with ``from_reference`` and keeps each only if Fusion
    then places it within ``quirks.RESTATED_TOL_MM`` (``lands_at``)."""
    wcs = choice("from wcs")
    zs = {
        height: mm_value(optional[f"{height}_offset"])
        for height in RECKONED_FROM
        if optional.get(f"{height}_mode") == wcs
    }
    taken: dict[str, HeightRef | None] = {}
    for height, z in zs.items():
        level = next((h for h in taken if zs[h] == z), None)
        if level is not None:
            taken[height] = taken[level]
            continue
        usable = [
            r
            for r in (references.get(name) for name in RECKONED_FROM[height])
            if r is not None and is_usable(r)
        ]
        taken[height] = min(usable, key=lambda r: abs(z - r.z), default=None)
    return {h: (zs[h], r) for h, r in taken.items() if r is not None}


def from_reference(
    height: str, z: float, reference: HeightRef
) -> dict[str, ParamValue]:
    """Fusion's ``height`` at WCS ``z`` from ``reference``. Nothing for a
    feature's point, which is selected on the created operation instead."""
    if reference.point is not None:
        return {}
    return {
        f"{height}_mode": choice(REFERENCE_MODES[reference.reference]),
        f"{height}_offset": mm(offset_from(z, reference.z)),
    }


def heights(
    bottom: float,
    top: float,
    p: PassSpec,
    hop: float | None = None,
    feed_out: float | None = None,
) -> dict[str, ParamValue]:
    """All five heights as WCS z (``quirks.ALL_FIVE_HEIGHTS``).

    Retract is the clearance plane: a link between features crosses whatever
    stands between them, which a retract reckoned from the pass's own top would
    run through. Feed is the feed distance over the top (or ``feed_out`` where
    higher), held under retract. A pass retracting at feed feeds from retract.
    A hole cycle (``hop``) feeds from its lines' start and travels ``hop`` over it.
    """
    clearance = p.clearance
    params: dict[str, ParamValue]
    if clearance is not None and clearance > top:
        retract = clearance
        params = from_wcs("clearanceHeight", clearance)
    else:
        retract = top + quirks.FALLBACK_RETRACT_ABOVE_TOP_MM
        params = {
            "clearanceHeight_mode": choice("from retract height"),
            "clearanceHeight_offset": mm(quirks.FALLBACK_CLEARANCE_ABOVE_RETRACT_MM),
        }
    if hop is not None:
        retract = min(top + hop, retract)
        feed = top
    elif p.feeds.retract_feed_rate is not None:
        feed = retract
    else:
        feed = top + p.feed_distance
        if feed_out is not None:
            feed = max(feed, feed_out)
        feed = min(feed, retract)
    return {
        **params,
        # WCS z, not "from top": some strategies measure that from the stock's top.
        **from_wcs("retractHeight", retract),
        **from_wcs("feedHeight", feed),
        **from_wcs("topHeight", top),
        **from_wcs("bottomHeight", bottom),
    }


def stock_to_leave(p: PassSpec) -> dict[str, ParamValue]:
    return {
        "useStockToLeave": True,
        "stockToLeave": mm(p.radial_stock_to_leave),
        "verticalStockToLeave": mm(p.axial_stock_to_leave),
    }


def _boundary_curves(chains: Sequence[Chain]) -> CurveSelection:
    return CurveSelection(
        "machiningBoundarySel", tuple(SelectedChain(c, False) for c in chains)
    )


def _boundary_sheet(step: str) -> SheetSelection:
    return SheetSelection("machiningBoundarySel", step, as_faces=False)


def _boundary(p: PassSpec) -> tuple[dict[str, ParamValue], CurveSelection | None]:
    """The containment as a machining boundary the tool stays inside."""
    if p.containment is None:
        return {}, None
    params: dict[str, ParamValue] = {
        "boundaryMode": choice("selection"),
        "boundaryContainment": choice("inside"),
    }
    return params, _boundary_curves(p.containment)


def stepdowns(top: float, levels: Sequence[float]) -> dict[str, ParamValue]:
    """Fusion's multiple depths reproducing ``levels`` below ``top``: even
    stepdowns to the last level but one, then one finishing stepdown where the
    last gap is smaller. Not Fusion's uneven stepdowns, which even out the last
    two where the remainder is small (measured on 2D contours)."""
    if len(levels) < 2:
        return {}
    gaps = [a - b for a, b in zip([top, *levels], levels, strict=False)]
    params: dict[str, ParamValue] = {"doMultipleDepths": True, "useEvenStepdowns": True}
    rough = max(gaps[:-1])
    if LEVEL_TOL_MM < gaps[-1] < rough - LEVEL_TOL_MM:
        params["numberOfFinishingStepdowns"] = 1
        params["finishingStepdown"] = mm(gaps[-1])
    else:
        rough = max(gaps)
    params["maximumStepdown"] = mm(rough + LEVEL_TOL_MM)
    return params


def fusion_chains(
    chains: Sequence[Chain], tool_side: Literal["left", "right"]
) -> tuple[SelectedChain, ...]:
    """Chains with the tool on ``tool_side`` of each as tp-rs runs them
    (``quirks.CHAIN_TOOL_SIDE``)."""
    return tuple(SelectedChain(c, tool_side == "right") for c in chains)


# --------------------------------------------------------------- families


def facing(p: PassSpec, wcs: Frame) -> list[_Op]:
    bottom, top = p.tip_stop, p.z_range[1]
    assert p.stepover is not None and p.face_passes is not None
    params: dict[str, ParamValue] = {
        "stepover": mm(p.stepover),
        "verticalStockToLeave": mm(0),
    }
    if p.stepdown and top - bottom > p.stepdown:
        # tp-rs's equal layers, a hair over so the rounding never adds one.
        params["doMultipleDepths"] = True
        params["useEvenStepdowns"] = True
        params["maximumStepdown"] = mm(p.stepdown + LEVEL_TOL_MM)
    passes = p.face_passes
    params["passAngle"] = f"{passes.pass_angle_deg} deg"
    # Fusion fits its passes across by its own rule: a narrow face can come out
    # a pass short or long.
    params["passExtension"] = mm(passes.pass_extension)
    params["stockOffset"] = mm(passes.side_extension)
    selection = None
    if p.face_outlines:
        # The in-process stock's outlines, faced in place of the setup's stock box.
        params["useStockContours"] = True
        selection = CurveSelection(
            "stockContours", tuple(SelectedChain(c, False) for c in p.face_outlines)
        )
    return [_Op(p.name, "face", params, selection, optional=heights(bottom, top, p))]


def clearing(strategy: Literal["adaptive", "pocket_clearing"]) -> _Translator:
    def translate(p: PassSpec, wcs: Frame) -> list[_Op]:
        # The tip stop, where ModuleWorks' last level stands: Fusion keeps the
        # stock off the model, so a level at the floor would cut nothing.
        bottom, top = p.tip_stop, p.z_range[1]
        assert p.stepover is not None
        params = stock_to_leave(p)
        if strategy == "adaptive":
            target = p.target_stepover
            params["optimalLoad"] = mm(p.stepover if target is None else target)
            if target is not None and p.stepover > target:
                params["loadDeviation"] = mm(p.stepover - target)
            params["retractionPolicy"] = choice("full")
            # tp-rs's adaptive feeds straight out of its cuts.
            params["leadRadius"] = mm(0)
            params["verticalLeadRadius"] = mm(0)
            if p.min_trochoid_radius is not None:
                params["minimumCuttingRadius"] = mm(p.min_trochoid_radius)
        else:
            params["maximumStepover"] = mm(p.stepover)
            # Offsets into round pockets too, every offset cut, corners rounded
            # by a quarter stepover, as tp-rs's offsets.
            params["spiralCircularPockets"] = False
            params["restMaterialShadow"] = False
            params["smoothingDeviation"] = mm(0.25 * p.stepover)
        params["rampClearanceHeight"] = mm(p.feed_distance)
        if p.ramp_diameters is not None:
            # Fusion's default minimum is half the tool, which leaves pockets
            # ModuleWorks enters uncut.
            helix, minimum = p.ramp_diameters
            params["helicalRampDiameter"] = mm(helix)
            params["minimumRampDiameter"] = mm(minimum)
        optional = heights(bottom, top, p)
        if p.stepdown:
            # A limit, not tp-rs's levels: Fusion's adaptive evens its levels out.
            params["maximumStepdown"] = mm(p.stepdown)
        if p.fine_step is not None:
            optional["fineStepdown"] = mm(p.fine_step)
        elif p.stepdown:
            # No finer step than the levels (Fusion's default adds some on slopes).
            optional["fineStepdown"] = mm(p.stepdown)
        if p.min_fine_step is not None:
            optional["minimumStepdown"] = mm(p.min_fine_step)
        if p.machines_flats is not None:
            optional["flatAreaMachining"] = p.machines_flats
        thin = p.ignore_thinner_than
        if thin is not None and top > bottom:
            optional["ignoreStockLessThan"] = mm(
                min(thin, (top - bottom) * quirks.IGNORE_STOCK_FRACTION)
            )
        bparams, selection = _boundary(p)
        if selection is not None and p.radial_stock_to_leave:
            # tp-rs bounds a rough by its features' own outlines: offset inward.
            bparams["boundaryOffset"] = mm(-p.radial_stock_to_leave)
        return [_Op(p.name, strategy, params, selection, bparams, optional)]

    return translate


def contour_params(stock: float) -> dict[str, ParamValue]:
    """A 2D contour compensated left of its chains, leaving ``stock`` radially
    (negative for a corner round) and none axially, no finishing stepover."""
    return {
        "compensation": choice("left"),
        "numberOfFinishingStepovers": 0,
        "useStockToLeave": stock != 0,
        "stockToLeave": mm(stock),
        "verticalStockToLeave": mm(0),
    }


def contour(
    p: PassSpec,
    chains: Sequence[Chain],
    tool_side: Literal["left", "right"],
    stock: float,
) -> list[_Op]:
    """A 2D contour along ``chains`` at the pass's levels."""
    bottom, top = p.tip_stop, p.z_range[1]
    params = contour_params(stock)
    levels = p.levels or ()
    params.update(stepdowns(top, levels))
    # Fusion feeds in and out through its feed height: where tp-rs feeds back
    # out over its first level, the higher.
    feed_out = None
    if p.feed_out_above is not None and levels:
        feed_out = levels[0] + p.feed_out_above
    selection = CurveSelection("contours", fusion_chains(chains, tool_side))
    optional = heights(bottom, top, p, feed_out=feed_out)
    return [_Op(p.name, "contour2d", params, selection, optional=optional)]


def wall(p: PassSpec, wcs: Frame) -> list[_Op]:
    """Walls finished along their runs with the metal on their left; an open
    wall's runs at several heights one contour per band."""
    if not p.drive_chains:
        raise Unmapped("a wall without runs to follow")
    ops: list[_Op] = []
    for band, chains in wall_bands(p, wcs):
        ops += contour(band, chains, "right", p.radial_stock_to_leave)
    return ops


def wall_bands(p: PassSpec, wcs: Frame) -> list[tuple[PassSpec, tuple[Chain, ...]]]:
    """An open wall's runs band by band, bottom first, each band the levels from
    its runs' height up to the next band's. One band is the whole pass."""
    groups: dict[float, list[Chain]] = {}
    for c in p.drive_chains:
        z = round(wcs_z(wcs, c.first_point()) / LEVEL_TOL_MM) * LEVEL_TOL_MM
        groups.setdefault(z, []).append(c)
    if len(groups) < 2:
        return [(p, p.drive_chains)]
    zs = sorted(groups)
    bands = []
    for k, z in enumerate(zs):
        top = zs[k + 1] if k + 1 < len(zs) else p.z_range[1]
        inside = tuple(
            lv for lv in (p.levels or ()) if z - LEVEL_TOL_MM <= lv < top - LEVEL_TOL_MM
        )
        band = replace(
            p,
            name=f"{p.name} ({k + 1}/{len(zs)})",
            levels=inside,
            tip_stop=z,
            z_range=(z, top),
        )
        bands.append((band, tuple(groups[z])))
    return bands


def corner_round(p: PassSpec, wcs: Frame) -> list[_Op]:
    """An outer fillet by its form mill along its lower edge: the axis stands
    ``axis_offset`` off it, not the tool's radius Fusion compensates by."""
    if not p.drive_chains or p.axis_offset is None:
        raise Unmapped("no lower edge to run along")
    radius = p.tool_diameter / 2
    return contour(
        p, p.drive_chains, "right", p.radial_stock_to_leave + p.axis_offset - radius
    )


def hole_wall(p: PassSpec, wcs: Frame) -> list[_Op]:
    """Hole walls level by level, the tool inside each wall circle."""
    if not p.drive_chains:
        raise Unmapped("no drive curves")
    return contour(p, p.drive_chains, "left", p.radial_stock_to_leave)


def annular_floor(p: PassSpec, wcs: Frame) -> list[_Op]:
    """Each ring lapped once along its outer edge at its floor, tool inside."""
    if not p.drive_chains:
        raise Unmapped("no rings")
    return contour(p, p.drive_chains, "left", p.radial_stock_to_leave)


def floor(p: PassSpec, wcs: Frame) -> list[_Op]:
    """Floors by Fusion's flat, bounded by their outline ('outside': a pocket's
    walls keep the tool off; 'inside' for a Face feature, where nothing else
    keeps it off another floor level with it) or by the sheet's face contours.
    One operation per floor level window, so no other flat falls in one."""
    bparams: dict[str, ParamValue] = {
        "boundaryMode": choice("selection"),
        "boundaryContainment": choice("outside"),
        "boundaryOffset": mm(0),
    }
    selection: Selection
    if p.containment is not None:
        selection = _boundary_curves(p.containment)
        if p.feature_types == ("Face",):
            bparams["boundaryContainment"] = choice("inside")
    elif p.surfaces_step is not None:
        selection = _boundary_sheet(p.surfaces_step)
    else:
        raise Unmapped("no floor faces or outline")
    assert p.stepover is not None
    params = stock_to_leave(p)
    params["stepover"] = mm(p.stepover)
    # Every flat, however small, as tp-rs sweeps it.
    params["minimumSilhouetteArea"] = "0"
    params["removeSmallSegments"] = False
    return [
        _Op(
            name,
            "flat",
            dict(params),
            selection,
            dict(bparams),
            heights(bottom, top, p),
        )
        for name, bottom, top in floor_windows(p)
    ]


def floor_windows(p: PassSpec) -> list[tuple[str, float, float]]:
    """``(name, bottom, top)`` per level where the sheet states several, highest
    first, each standing over its level as the pass's top over its highest."""
    bottom, top = p.z_range
    levels = p.levels or ()
    if len(levels) < 2 or top <= levels[0]:
        return [(p.name, bottom, top)]
    margin = top - levels[0]
    return [
        (f"{p.name} ({k + 1}/{len(levels)})", z, z + margin)
        for k, z in enumerate(levels)
    ]


def climbing(
    p: PassSpec, strategy: Literal["scallop", "geodesic"]
) -> dict[str, ParamValue]:
    """Every pass climbing where tp-rs's does: Fusion zigzags by default."""
    if p.cut_direction != "Climb":
        return {}
    return {"direction": choice(quirks.CLIMBING_DIRECTION[strategy])}


def surface(p: PassSpec, wcs: Frame) -> list[_Op]:
    """Surfaces by a scallop, bounded where the tool touches them (the contact
    held to the faces' silhouette), or a geodesic driven by the sheet's faces."""
    if p.surfaces_step is None:
        raise Unmapped("no faces to follow")
    bottom, top = p.z_range
    travel = heights(bottom, top, p)
    if p.geodesic_morphs is not None:
        return [
            geodesic(p, {**travel, **geodesic_heights(p), **climbing(p, "geodesic")})
        ]
    params = stock_to_leave(p)
    if p.stepover:
        params["stepover"] = mm(p.stepover)
    optional = {**travel, **climbing(p, "scallop")}
    selection: Selection
    if p.containment is not None:
        # Where the tool may stand, its offsets in the curves: no further offset.
        bparams, curves = _boundary(p)
        assert curves is not None
        selection = curves
        bparams["boundaryConfineTool"] = False
        bparams["boundaryOffset"] = mm(0)
    else:
        selection = _boundary_sheet(p.surfaces_step)
        bparams = {
            "boundaryMode": choice("selection"),
            "boundaryConfineTool": True,
            "boundaryContainment": choice("center"),
            # The silhouette grown by tp-rs's margin; where it states none, a
            # tolerance inside keeps a scallop off that edge.
            "boundaryOffset": mm(p.silhouette_margin)
            if p.silhouette_margin is not None
            else "-tolerance",
        }
    return [_Op(p.name, "scallop", params, selection, bparams, optional)]


def geodesic_heights(p: PassSpec) -> dict[str, ParamValue]:
    """The geodesic's own height names: its clearance, and its rapid and feed
    distances as tp-rs's feed distance."""
    params: dict[str, ParamValue] = {}
    if p.clearance is not None:
        params.update(from_wcs("clearanceAreaHeight", p.clearance))
    fd = mm(p.feed_distance)
    params.update(
        {"rapidDistance": fd, "entryFeedDistance": fd, "exitFeedDistance": fd}
    )
    return params


def geodesic(p: PassSpec, optional: dict[str, ParamValue]) -> _Op:
    """Fusion's geodesic on the sheet's faces as drive surfaces, offset in from
    their boundary ('scallop') or blended between a band's edges ('blend')."""
    if p.tool_kind != "BallEndmill":
        raise Unmapped(f"Fusion's geodesic takes a ball end mill, not a {p.tool_kind}")
    if p.radial_stock_to_leave != p.axial_stock_to_leave:
        raise Unmapped(
            "Fusion's geodesic leaves one stock, not a radial and an axial one"
        )
    assert p.stepover is not None and p.surfaces_step is not None
    params: dict[str, ParamValue] = {
        "useStockToLeave": True,
        "stockToLeave": mm(p.radial_stock_to_leave),
        "stepover": mm(p.stepover),
        "geodesicMode": choice("blend" if p.geodesic_morphs else "scallop"),
        "geodesicDriveMode": choice("auto_surf_boundary"),
    }
    selection = SheetSelection("driveSurfaces", p.surfaces_step, as_faces=True)
    return _Op(p.name, "geodesic", params, selection, optional=optional)


def spiral(p: PassSpec, wcs: Frame) -> list[_Op]:
    """A planar spiral round each cone's axis, out to the rim; no boundary, the
    radii and heights bound it (without the heights it follows the pilot hole)."""
    s = p.spiral
    assert s is not None and p.stepover is not None
    bottom, top = p.z_range
    params: dict[str, ParamValue] = {
        "outerRadius": mm(s.rim_radius),
        "innerRadius": mm(s.inner_radius),
        "stepover": mm(p.stepover),
        **stock_to_leave(p),
        "linkInsideOutside": choice("outside-in"),
        "boundaryMode": choice("silhouette"),
        "boundaryContainment": choice("outside"),
    }
    selection = PointSelection("centerPositions", s.centers)
    return [_Op(p.name, "spiral", params, selection, optional=heights(bottom, top, p))]


def helix(p: PassSpec, wcs: Frame) -> list[_Op]:
    """A hole roughed by one helix: a 2D contour ramping the whole depth."""
    if not p.drive_chains:
        raise Unmapped("no drive curves")
    bottom, top = p.tip_stop, p.z_range[1]
    [op] = contour(p, p.drive_chains, "left", p.radial_stock_to_leave)
    op.parameters.update(
        {
            "doRamp": True,
            "rampClearanceHeight": mm(0),  # quirks.HELIX_RAMP
            "maximumRampZStepdown": mm(top - bottom),
        }
    )
    return [op]


def slot(p: PassSpec, wcs: Frame) -> list[_Op]:
    """Fusion's slot from the outline (it finds the center line itself)."""
    if not p.slot_outlines:
        raise Unmapped("slot without outlines")
    bottom, top = p.tip_stop, p.z_range[1]
    levels = p.levels or ()
    params: dict[str, ParamValue] = {}
    if len(levels) > 1:
        # A limit: Fusion's levels go up from the bottom, remainder first.
        params = {
            "doMultipleDepths": True,
            "maximumStepdown": mm(top - levels[0] + LEVEL_TOL_MM),
        }
    selection = CurveSelection(
        "pockets", tuple(SelectedChain(c, False) for c in p.slot_outlines)
    )
    return [_Op(p.name, "slot", params, selection, optional=heights(bottom, top, p))]


def undercut(p: PassSpec, wcs: Frame) -> list[_Op]:
    """A groove cut sideways: a 2D contour along its back walls at each level
    the tip stands at, its top one level spacing over the highest. A dovetail's
    leaning walls take one contour per level, each further off the walls."""
    levels = p.levels or ()
    taper = p.tool_taper_deg or 0.0
    if taper == 0.0 or len(levels) < 2:
        return [_undercut_contour(p, p.name, levels, p.radial_stock_to_leave)]
    bottom = levels[-1]
    lean = math.tan(math.radians(taper))
    ops = []
    for k, level in enumerate(reversed(levels)):
        stock = p.radial_stock_to_leave + (level - bottom) * lean
        name = f"{p.name} ({k + 1}/{len(levels)})"
        above = (
            levels[len(levels) - 2 - k]
            if k + 1 < len(levels)
            else 2 * level - levels[1]
        )
        ops.append(_undercut_contour(p, name, (above, level), stock, cut=(level,)))
    return ops


def _undercut_contour(
    p: PassSpec,
    name: str,
    levels: Sequence[float],
    stock: float,
    cut: Sequence[float] | None = None,
) -> _Op:
    bottom = levels[-1]
    top = levels[0] + (levels[0] - levels[1] if len(levels) > 1 else 0.0)
    if cut is not None:
        top = levels[0]
    params = contour_params(stock)
    # Fusion's run-on takes the disc clear of the groove before it plunges.
    params["tangentialFragmentExtensionDistance"] = mm(
        p.tool_diameter / 2 + quirks.UNDERCUT_ENTRY_CLEARANCE_MM
    )
    params.update(stepdowns(top, levels if cut is None else cut))
    selection = CurveSelection("contours", fusion_chains(p.drive_chains, "right"))
    return _Op(name, "contour2d", params, selection, optional=heights(bottom, top, p))


def chamfer(p: PassSpec, wcs: Frame) -> list[_Op]:
    """A 2D contour with doChamfer along the upper edge (``quirks.CHAMFER_CONTOUR``):
    no width, so the flank runs through the edge and the tip rides the axial
    shift below it. Fusion's bottom stays (the edge the offset is measured from)."""
    if not p.drive_chains or p.chamfer_axial_shift is None:
        raise Unmapped("no drive curves")
    params: dict[str, ParamValue] = {
        "compensation": choice("left"),
        "doChamfer": True,
        "chamferWidth": mm(0),
        "chamferTipOffset": mm(p.chamfer_axial_shift),
        "numberOfFinishingStepovers": 0,
    }
    selection = CurveSelection("contours", fusion_chains(p.drive_chains, "right"))
    travel = {
        k: v
        for k, v in heights(*p.z_range, p).items()
        if k.startswith(("clearanceHeight", "retractHeight", "feedHeight", "topHeight"))
    }
    return [_Op(p.name, "contour2d", params, selection, optional=travel)]


def drill(cycle: Literal["drilling", "tapping"]) -> _Translator:
    def translate(p: PassSpec, wcs: Frame) -> list[_Op]:
        if not p.hole_lines:
            raise Unmapped("no hole lines")
        ops = []
        groups = hole_groups(p.hole_lines, wcs, lambda line: line.top)
        for name, ((top, bottom), points) in lettered(p.name, groups):
            params: dict[str, ParamValue] = {"holeMode": choice("selection-points")}
            c: str = cycle
            if c == "drilling" and p.cycle == "Countersink":
                # Down the cone at feed and fed back out: a reaming cycle.
                c = "reaming"
            elif c == "drilling" and p.peck_depth:
                # A full retract to the start each peck, as tp-rs's (G83).
                c = "deep-drilling"
                params["peckingDepth"] = mm(p.peck_depth)
                params["minimumPeckingDepth"] = mm(p.peck_depth)
            params["cycleType"] = choice(c)
            selection = PointSelection("holePoints", tuple(points))
            optional = heights(bottom, top, p, p.hop)
            ops.append(_Op(name, "drill", params, selection, optional=optional))
        return ops

    return translate


def thread_mill(p: PassSpec, wcs: Frame) -> list[_Op]:
    """Fusion's thread on each hole's own cylinder, found by a point on its wall
    (the minor diameter for a hole, the major for a stud) within the thread's
    height of it, since the model's diameter is its own."""
    if not p.hole_lines or p.thread is None:
        raise Unmapped("no hole lines")
    t = p.thread
    internal = t.side == "Internal"
    modeled = t.diameter - 2 * t.height if internal else t.diameter
    params: dict[str, ParamValue] = {
        "threadDefinition": choice("manual"),
        "threadingHand": choice("right" if t.handedness == "Right" else "left"),
        "threadPitch": mm(t.pitch),
        "pitchDiameterOffset": mm(2 * t.height),
        "direction": choice("climb"),
    }
    # Fusion's equal stepovers split the whole height; each cut goes at most the
    # finish allowance deeper than tp-rs's, and both end at the full height.
    cuts = t.radial_cuts
    if cuts > 1:
        params["doMultiplePasses"] = True
        params["numberOfStepovers"] = cuts
        params["stepover"] = mm(t.height / cuts)
    params["nullPass"] = cuts > 0
    ops = []
    groups = hole_groups(p.hole_lines, wcs, lambda line: wall_point(line, modeled / 2))
    for name, ((top, bottom), points) in lettered(p.name, groups):
        selection = CylinderSelection("circularFaces", tuple(points), t.height)
        optional = heights(bottom, top, p, p.hop)
        ops.append(_Op(name, "thread", dict(params), selection, optional=optional))
    return ops


def hole_groups(
    lines: Sequence[HoleSpan], wcs: Frame, point: Callable[[HoleSpan], Vec3]
) -> list[tuple[tuple[float, float], list[Vec3]]]:
    """Hole lines grouped by their top's and bottom's WCS z, since Fusion takes
    every selected point to one depth; lowest first."""
    groups: dict[tuple[float, float], list[Vec3]] = {}
    for line in lines:
        key = (round(wcs_z(wcs, line.top), 4), round(wcs_z(wcs, line.bottom), 4))
        groups.setdefault(key, []).append(point(line))
    return sorted(groups.items(), key=lambda kv: kv[0])


def lettered[T](name: str, things: Sequence[T]) -> list[tuple[str, T]]:
    """``name`` for one thing, ``name a``, ``name b``... for several."""
    if len(things) == 1:
        return [(name, things[0])]
    return [(f"{name} {chr(ord('a') + i)}", t) for i, t in enumerate(things)]


def wall_point(line: HoleSpan, radius: float) -> Vec3:
    """A point on the wall ``radius`` off a hole line's axis, halfway down it."""
    axis = line.bottom - line.top
    length = axis.length() or 1.0
    axis = axis.scaled(1 / length)
    other = Vec3(1.0, 0.0, 0.0) if abs(axis.x) < 0.9 else Vec3(0.0, 1.0, 0.0)
    side = axis.cross(other)
    mid = (line.top + line.bottom).scaled(0.5)
    return mid + side.scaled(radius / side.length())


type _Translator = Callable[[PassSpec, Frame], list[_Op]]

TRANSLATORS: Mapping[PassKind, _Translator] = {
    "facing": facing,
    "adaptive": clearing("adaptive"),
    "pocket_clearing": clearing("pocket_clearing"),
    "helix": helix,
    "wall": wall,
    "corner_round": corner_round,
    "hole_wall": hole_wall,
    "floor": floor,
    "annular_floor": annular_floor,
    "surface": surface,
    "spiral": spiral,
    "chamfer": chamfer,
    "slot": slot,
    "undercut": undercut,
    "drill": drill("drilling"),
    "tap": drill("tapping"),
    "thread_mill": thread_mill,
}

STRATEGIES: Mapping[PassKind, str] = {
    "facing": "face",
    "adaptive": "adaptive",
    "pocket_clearing": "pocket_clearing",
    "helix": "contour2d",
    "wall": "contour2d",
    "corner_round": "contour2d",
    "hole_wall": "contour2d",
    "floor": "flat",
    "annular_floor": "contour2d",
    "surface": "scallop",
    "spiral": "spiral",
    "chamfer": "contour2d",
    "slot": "slot",
    "undercut": "contour2d",
    "drill": "drill",
    "tap": "drill",
    "thread_mill": "thread",
}
"""The Fusion strategy id each pass kind becomes (a geodesic ``surface`` becomes
``geodesic``). f360 used the 3D ``adaptive`` and ``pocket_clearing``."""


def translate_pass(p: PassSpec, wcs: Frame) -> tuple[OperationSpec, ...]:
    """The Fusion operations for a planned pass in its setup's ``wcs``.

    Raises ``Unmapped`` where there is none."""
    t = TRANSLATORS.get(p.kind) if p.kind is not None else None
    if t is None:
        if p.unmapped_reason:
            raise Unmapped(p.unmapped_reason)
        raise Unmapped(f"no Fusion translation for {p.intent} with a {p.tool_kind}")
    ops = t(p, wcs)
    shared, mode = shaft_and_holder(p)
    if p.kind in ("adaptive", "pocket_clearing") and p.collision is not None:
        # A rough keeps its shaft and holder off the in-process stock as well.
        shared["holderCollisionProtectionAgainstStock"] = True
    shared["tolerance"] = mm(p.tolerance)
    if p.kind in ("drill", "tap"):
        # A cycle's own way out: a spot and a drill at rapid, others fed.
        shared["allowRapidRetract"] = p.cycle in ("Spot", "Drill")
    else:
        shared["allowRapidRetract"] = p.feeds.retract_feed_rate is None
    shared.update(fusion_links(p.links))
    shared.update(fusion_smoothing(p.arc_fit_tolerance))
    out = []
    for op in ops:
        op.optional = {**(op.optional or {}), **shared}
        op.mode = mode
        out.append(op.build())
    return tuple(out)


def shaft_and_holder(p: PassSpec) -> tuple[dict[str, ParamValue], str | None]:
    """The shaft and holder check tp-rs keeps, and its mode: off where tp-rs
    checks neither; the holder alone where it states no shaft clearance."""
    collision = p.collision
    if collision is None:
        return {"useShaftAndHolder": False}, None
    shaft = collision.shaft_clearance
    params: dict[str, ParamValue] = {
        "useShaftAndHolder": True,
        "useShaft": shaft is not None,
    }
    if shaft is not None:
        params["shaftClearance"] = mm(shaft)
    params["useHolder"] = True
    params["holderClearance"] = mm(collision.holder_clearance)
    return params, quirks.SHAFT_AND_HOLDER_MODES[collision.response]
