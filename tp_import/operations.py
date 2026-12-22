"""Translate a pass (`plan.Plan.read_pass`) into Fusion operations: strategy, parameters,
selection.

Each translator takes the pass and its setup's WCS and returns a list of `FusionOp`s — a pass
Fusion splits (drill holes with different feed heights) becomes several — or raises `Unmapped`
with the reason it has none. Which translator is the pass's `kind`, which its tactic decides.
"""

import math
from dataclasses import dataclass, field

from .plan import LEVEL_TOL_MM, cross, wcs_z


class Unmapped(Exception):
    pass


@dataclass
class FusionOp:
    name: str
    strategy: str
    parameters: dict
    # {"param", "kind": "curves"|"points", ...}, applied after the operation exists.
    selection: dict | None = None
    # Applied after the selection, which resets some of them.
    after_selection: dict = field(default_factory=dict)
    # Set only where the strategy has them: not every strategy has every height.
    optional: dict = field(default_factory=dict)
    # The shaft and holder mode, a choice expression, set only where the strategy offers it.
    shaft_and_holder_mode: str | None = None


# How far an undercut's disc stands clear of the part where it plunges, past a wall's open end.
UNDERCUT_ENTRY_CLEARANCE_MM = 1.0
# The retract height above the top where the export states no clearance plane to retract to.
FALLBACK_RETRACT_ABOVE_TOP_MM = 5.0
# How far a pass that never lifts within a level stays down, in Fusion's terms: past any part.
STAY_DOWN_ANYWHERE_MM = 10000.0


def mm(value):
    return {"expression": f"{value:.6f} mm"}


def mm_value(length):
    """The mm a length `mm` wrote holds, as it rounded them."""
    return float(length["expression"].removesuffix(" mm"))


def choice(value):
    return {"expression": f"'{value}'"}


def text(value):
    """Free text as an expression. A string parameter's value setter wraps it in quotes without
    escaping, so a quote in the text leaves the parameter "Failed to evaluate expression"."""
    escaped = value.replace("\\", "\\\\").replace("'", "\\'")
    return {"expression": f"'{escaped}'"}


def fusion_smoothing(op):
    """tp-rs's arc fit as Fusion's smoothing: its filter on, fitting within the stated tolerance,
    a length (`legacySmoothingFilterTolerance`; Fusion's factor of the operation's tolerance is
    read-only, and applies only while that length is zero); off where tp-rs leaves the points
    as cut."""
    fit = op.get("arc_fit_tolerance")
    if fit is None:
        return {"smoothingFilter": False}
    return {"smoothingFilter": True, "legacySmoothingFilterTolerance": mm(fit)}


def fusion_links(links):
    """tp-rs's links as Fusion's stay-down settings: a gap within a level up to the distance
    stays down, and one past it lifts; no distance stays down whatever the length. Fusion has no
    setting of its own for a level change, which it crosses by the same distance. Nothing where
    the export states no links (a rough and a hole cycle, which link themselves), which leaves
    Fusion its own."""
    if links is None:
        return {}
    within = links.get("stay_down_within")
    return {
        "keepToolDown": within is None or within > 0,
        "stayDownDistance": mm(STAY_DOWN_ANYWHERE_MM if within is None else within),
    }


def from_wcs(name, z):
    """Fusion's height `name` at WCS `z`."""
    return {f"{name}_mode": choice("from wcs"), f"{name}_offset": mm(z)}


# The heights tp-rs states that each of Fusion's is reckoned from (see `heights`), whose
# references it may read from: the retract height is the clearance plane, or a hole cycle's hop
# over the top, and the feed height stands over the top, or at the retract height.
RECKONED_FROM = {
    "clearanceHeight": ("clearance",),
    "retractHeight": ("clearance", "top"),
    "feedHeight": ("top", "clearance"),
    "topHeight": ("top",),
    "bottomHeight": ("bottom",),
}
# Fusion's height mode measuring from each reference tp-rs states (`plan.references`); a
# feature's measures from a point of its faces, which the height selects.
REFERENCE_MODES = {
    "PartTop": "from surface top",
    "PartBottom": "from surface bottom",
    "StockTop": "from stock top",
    "StockBottom": "from stock bottom",
    "FeatureTop": "from point",
    "FeatureBottom": "from point",
}
# How far apart Fusion's z of a reference and tp-rs's may stand and still be one reference: past
# a facet's tolerance (0.007 mm), which a part's facets fall short of a curved face by. Fusion's
# bounds of the part stand 1.1e-6 mm off the body's extremes tp-rs states on Chronicle4.
REFERENCE_TOL_MM = 0.01
# How near a restated height has to come to its WCS z: `mm`'s rounding, and float noise.
RESTATED_TOL_MM = 1e-5


def is_usable(reference):
    """Whether Fusion has a mode for `reference`, and it states a point where that mode measures
    from one and none elsewhere."""
    if reference is None or reference["from"] not in REFERENCE_MODES:
        return False
    return (reference["point"] is not None) == (REFERENCE_MODES[reference["from"]] == "from point")


def offset_from(z, reference_z):
    """The offset that puts a height at WCS `z` from a reference at WCS `reference_z`, rounded as
    `mm` writes it, and never -0: an offset that rounds to nothing reads 0."""
    return round(z - reference_z, 6) + 0.0


def places_alike(reference, fusion_z):
    """Whether Fusion, placing `reference` at WCS `fusion_z`, places it where tp-rs measures from."""
    return abs(fusion_z - reference["z"]) <= REFERENCE_TOL_MM


def lands_at(fusion_z, z):
    """Whether a height Fusion places at WCS `fusion_z` is the one at WCS `z`."""
    return abs(fusion_z - z) <= RESTATED_TOL_MM


def restate_heights(optional, references):
    """Which heights an operation's `optional` parameters state as WCS z (`from_wcs`) are restated
    from what tp-rs measures them from (`plan.references`), so they read as a machinist sets
    them: from the model's or the stock's top or bottom, or a point of a feature. Answers each
    one's z and reference by height, which `from_reference` states and `fusion.check_heights`
    holds to where Fusion places the reference once the operation exists.

    A height reads from the nearest of the references of the heights it is reckoned from
    (`RECKONED_FROM`) that Fusion has a mode for, the first of two as near. One level with a height
    before it takes that one's, or stays WCS z with it, so the two stay level to the float: Fusion
    holds the feed height under the retract height, and offsets from two references round apart.
    """
    wcs = choice("from wcs")
    zs = {
        height: mm_value(optional[f"{height}_offset"])
        for height in RECKONED_FROM
        if optional.get(f"{height}_mode") == wcs
    }
    taken = {}
    for height, z in zs.items():
        level = next((h for h in taken if zs[h] == z), None)
        if level is not None:
            taken[height] = taken[level]
            continue
        usable = [r for r in (references.get(name) for name in RECKONED_FROM[height]) if is_usable(r)]
        taken[height] = min(usable, key=lambda r: abs(z - r["z"]), default=None)
    return {height: (zs[height], r) for height, r in taken.items() if r is not None}


def from_reference(height, z, reference):
    """Fusion's height `height` at WCS `z` from `reference`, at the offset from tp-rs's z of it.
    Nothing for a feature's point, which is selected once the operation exists, and its height
    restated then."""
    if reference["point"] is not None:
        return {}
    return {
        f"{height}_mode": choice(REFERENCE_MODES[reference["from"]]),
        f"{height}_offset": mm(offset_from(z, reference["z"])),
    }


def rpm(value):
    return {"expression": f"{value:.6f} rpm"}


def tool_guid(tool_id):
    """A stable Fusion tool GUID made of an export's tool id."""
    return f"{tool_id[:8]}-{tool_id[8:12]}-{tool_id[12:16]}-0000-000000000000"


def heights(bottom, top, op, hop=None, feed_out=None):
    """Every height stated, as the export states them: top, bottom and the clearance plane as WCS
    z, feed as tp-rs's feed distance above the material, here above the top. The retract height
    is the clearance plane: Fusion links between cuts at the retract height, and a link from one
    feature to another crosses whatever stands between them, which a height reckoned from the
    pass's own top runs through. tp-rs states no retract plane of its own yet. Feed is held under
    the retract height, which Fusion requires.

    A pass that retracts at feed feeds the whole way from the retract height, and one that feeds
    back out to `feed_out` feeds from there where it stands higher. A hole cycle, `top` its
    lines' start, feeds from there and travels between holes `hop` above it, at its retract
    height (the cycle's clearance plane when posted).

    Fusion keeps the user's defaults for any height left unset, so all five are set, here as WCS
    z; `restate_heights` says which to restate from what tp-rs measures them from.
    """
    clearance = op["clearance"]
    if clearance is not None and clearance > top:
        retract = clearance
        clearance_params = {
            **from_wcs("clearanceHeight", clearance),
        }
    else:
        retract = top + FALLBACK_RETRACT_ABOVE_TOP_MM
        clearance_params = {
            "clearanceHeight_mode": choice("from retract height"),
            "clearanceHeight_offset": mm(10),
        }
    if hop is not None:
        retract = min(top + hop, retract)
        feed = top
    elif op["feeds"]["retract_feed_rate"] is not None:
        feed = retract
    else:
        feed = top + op["feed_distance"]
        if feed_out is not None:
            feed = max(feed, feed_out)
        feed = min(feed, retract)
    return {
        **clearance_params,
        # As WCS z, not "from top": some strategies measure that from Fusion's own top (the
        # stock's), which can stand above the top stated here and lift them over the clearance.
        **from_wcs("retractHeight", retract),
        **from_wcs("feedHeight", feed),
        **from_wcs("topHeight", top),
        **from_wcs("bottomHeight", bottom),
    }


def stock_to_leave(op):
    return {
        "useStockToLeave": True,
        "stockToLeave": mm(op["radial_stock_to_leave"]),
        "verticalStockToLeave": mm(op["axial_stock_to_leave"]),
    }


def boundary(op):
    """The pass's containment as a machining boundary: the region the tool stays inside, any
    offset already in its curves, Fusion's 'inside'."""
    c = op["containment"]
    if c is None:
        return {}, None
    params = {"boundaryMode": choice("selection"), "boundaryContainment": choice("inside")}
    return params, boundary_curves(c["chains"])


def boundary_curves(chains):
    """A machining boundary selected as `chains`."""
    return {"param": "machiningBoundarySel", "kind": "curves", "chains": chains}


def boundary_sheet(step):
    """A machining boundary selected as the faces of the sheet at `step`."""
    return {"param": "machiningBoundarySel", "kind": "sheet", "step": step}


def facing(op, wcs):
    bottom, top = op["tip_stop"], op["z_range"][1]
    params = {"stepover": mm(op["stepover"]), "verticalStockToLeave": mm(0)}
    if op["stepdown"] and top - bottom > op["stepdown"]:
        # tp-rs's equal layers: even stepdowns of at most one layer, a hair over it so the
        # rounded expression never asks for a sliver more.
        params["doMultipleDepths"] = True
        params["useEvenStepdowns"] = True
        params["maximumStepdown"] = mm(op["stepdown"] + LEVEL_TOL_MM)
    passes = op["face_passes"]
    # Fusion's pass angle, its passExtension and stockOffset measure as tp-rs's do: from the
    # setup's x, and the tool's center past the contour.
    params["passAngle"] = {"expression": f"{passes['pass_angle_deg']} deg"}
    # Fusion fits its passes across the contour by its own rule, so a face narrower than
    # tp-rs's spacing can come out a pass short or long (measured on the bike clamp).
    params["passExtension"] = mm(passes["pass_extension"])
    params["stockOffset"] = mm(passes["side_extension"])
    selection = None
    if op.get("face_outlines"):
        # The region tp-rs sweeps, the in-process stock's outlines at the face, as Fusion's
        # stock contours, which it faces in place of its setup's stock box.
        params["useStockContours"] = True
        selection = {"param": "stockContours", "kind": "curves", "chains": op["face_outlines"]}
    optional = heights(bottom, top, op)
    return [FusionOp(op["name"], "face", params, selection, optional=optional)]


def clearing(strategy):
    def translate(op, wcs):
        # The tip stop, where ModuleWorks' last level stands: Fusion cuts its last level at the
        # bottom height and keeps the stock to leave off the model, so over a floor at the bottom
        # that level would cut nothing.
        bottom, top = op["tip_stop"], op["z_range"][1]
        params = stock_to_leave(op)
        if strategy == "adaptive":
            # The engagement tp-rs aims at, or its stepover where it states none, and as much
            # more as its stepover allows: Fusion's default deviation caps it a tenth over.
            target = op.get("target_stepover")
            params["optimalLoad"] = mm(op["stepover"] if target is None else target)
            if target is not None and op["stepover"] > target:
                params["loadDeviation"] = mm(op["stepover"] - target)
            params["retractionPolicy"] = choice("full")
            # tp-rs's adaptive feeds straight out of its cuts.
            params["leadRadius"] = mm(0)
            params["verticalLeadRadius"] = mm(0)
            # The tightest turn tp-rs's adaptive makes, where Fusion's own is wider.
            if op.get("min_trochoid_radius") is not None:
                params["minimumCuttingRadius"] = mm(op["min_trochoid_radius"])
        else:
            params["maximumStepover"] = mm(op["stepover"])
            # Offsets all the way into a round pocket, as tp-rs's, rather than Fusion's spiral;
            # every offset cut, where Fusion's default skips what it reckons air; and corners
            # rounded off by a quarter stepover, as tp-rs's offsets smooth theirs.
            params["spiralCircularPockets"] = False
            params["restMaterialShadow"] = False
            params["smoothingDeviation"] = mm(0.25 * op["stepover"])
        # Each ramp starts tp-rs's feed distance above the level it ramps from (Fusion's
        # adaptive above each level, its pocket clearing above its first only).
        params["rampClearanceHeight"] = mm(op["feed_distance"])
        # The helix tp-rs ramps in on, and the smallest it allows: Fusion's helix ramp falls back
        # to profile and zigzag ramps as ModuleWorks' automatic one does. Fusion's default
        # minimum is half the tool, which leaves a pocket MW enters uncut.
        if op.get("ramp_diameters"):
            helix, minimum = op["ramp_diameters"]
            params["helicalRampDiameter"] = mm(helix)
            params["minimumRampDiameter"] = mm(minimum)
        optional = heights(bottom, top, op)
        if op["stepdown"]:
            # A limit rather than tp-rs's levels: neither strategy can state those. Fusion's
            # adaptive evens out its levels, with no setting against it, and pocket clearing
            # has none of the settings `stepdowns` uses.
            params["maximumStepdown"] = mm(op["stepdown"])
        if op.get("fine_step") is not None:
            optional["fineStepdown"] = mm(op["fine_step"])
        elif op["stepdown"]:
            # No finer step than the levels, where Fusion's default adds one every
            # min(D/2, stepdown/10) on a slope.
            optional["fineStepdown"] = mm(op["stepdown"])
        if op.get("min_fine_step") is not None:
            # No fine slice nearer a level than this; Fusion's default keeps nearly every one,
            # as tp-rs does where it states none.
            optional["minimumStepdown"] = mm(op["min_fine_step"])
        if op.get("machines_flats") is not None:
            optional["flatAreaMachining"] = op["machines_flats"]
        thin = op.get("ignore_thinner_than")
        if thin is not None and top > bottom:
            # Fusion refuses a threshold of half the feature's height or more; a third of the
            # band keeps clear of that, as FusionTP's did.
            optional["ignoreStockLessThan"] = mm(min(thin, (top - bottom) / 3))
        bparams, selection = boundary(op)
        if selection is not None and op["radial_stock_to_leave"]:
            # tp-rs bounds a rough by its features' own outlines, which the tool's edge keeps the
            # radial stock off as it does a wall: Fusion's additional offset, negative inward.
            bparams["boundaryOffset"] = mm(-op["radial_stock_to_leave"])
        return [FusionOp(op["name"], strategy, params, selection, bparams, optional=optional)]

    return translate


def stepdowns(top, levels):
    """Fusion's multiple depths reproducing `levels` below `top`: even roughing stepdowns down
    to the last level but one, then one finishing stepdown where the last gap is smaller than
    the rest. Levels of any other shape it only approximates, which `stepped_levels` never makes.

    Not Fusion's uneven stepdowns, though tp-rs's levels read as one, a stepdown apart from the
    top with the remainder last: they even out the last two where the remainder is small
    (measured on 2D contours: a last gap of 0.15 of the stepdown moved, and one of 0.37 held).
    """
    if len(levels) < 2:
        return {}
    gaps = [a - b for a, b in zip([top] + levels, levels)]
    params = {"doMultipleDepths": True, "useEvenStepdowns": True}
    rough = max(gaps[:-1])
    if LEVEL_TOL_MM < gaps[-1] < rough - LEVEL_TOL_MM:
        params["numberOfFinishingStepdowns"] = 1
        params["finishingStepdown"] = mm(gaps[-1])
    else:
        rough = max(gaps)
    params["maximumStepdown"] = mm(rough + LEVEL_TOL_MM)
    return params


def fusion_chains(chains, tool_side):
    """Chains with the tool on `tool_side` of each as tp-rs runs them, as Fusion selects them.

    Fusion runs the tool on the left of a chain as its curves are drawn, seen from
    the spindle, whatever the compensation; a reversed chain puts it on the right.
    """
    return [dict(c, reversed=tool_side == "right") for c in chains]


def contour_params(stock):
    """A 2D contour's own: the tool compensated on the left of its chains, as `fusion_chains`
    winds them, leaving `stock` radially and none axially, with no extra finishing pass.
    `stock` is negative for a corner round, whose form tool stands closer than its radius."""
    return {
        "compensation": choice("left"),
        "numberOfFinishingStepovers": 0,
        "useStockToLeave": stock != 0,
        "stockToLeave": mm(stock),
        "verticalStockToLeave": mm(0),
    }


def different_heights(chains, wcs):
    zs = [wcs_z(wcs, first_point(c)) for c in chains]
    return max(zs) - min(zs) > LEVEL_TOL_MM


def contour(op, wcs, chains, tool_side, stock, *, per_contour=False):
    """A 2D contour along chains, the tool on `tool_side` of each as tp-rs runs them.

    `stock` is the radial allowance still to leave: zero where tp-rs placed the
    chains at the cut already.
    """
    bottom, top = op["tip_stop"], op["z_range"][1]
    params = contour_params(stock)
    levels = op["levels"]
    if per_contour:
        # A finishing stepdown would force the same last gap on every wall.
        # Let Fusion divide each chain's depth independently. Rings take one lap.
        step = op.get("stepdown") if op.get("step_each_wall") or op.get("kind") == "hole_wall" else None
        params["doMultipleDepths"] = step is not None and 0 < step < top - bottom - LEVEL_TOL_MM
        if params["doMultipleDepths"]:
            params.update(maximumStepdown=mm(step), useEvenStepdowns=True, numberOfFinishingStepdowns=0)
    else:
        params.update(stepdowns(top, levels))
    # Fusion feeds in and out through one plane, its feed height: where tp-rs feeds back out a
    # distance over its first level rather than its feed distance over the top, the higher.
    feed_out = None
    if op.get("feed_out_above") is not None and levels:
        highest = levels[0]
        if per_contour:
            highest = max(highest, max(wcs_z(wcs, first_point(c)) for c in chains) + op["floor_stock"])
        feed_out = highest + op["feed_out_above"]
    selection = {"param": "contours", "kind": "curves", "chains": fusion_chains(chains, tool_side)}
    optional = heights(bottom, top, op, feed_out=feed_out)
    if per_contour:
        # Each selected chain stands at its own floor. A single FeatureBottom point
        # would take every chain to the lowest floor. Apply after selecting the chains.
        del optional["bottomHeight_mode"], optional["bottomHeight_offset"]
        after = {"bottomHeight_mode": choice("from contour"), "bottomHeight_offset": mm(op["floor_stock"])}
        return [FusionOp(op["name"], "contour2d", params, selection, after_selection=after, optional=optional)]
    return [FusionOp(op["name"], "contour2d", params, selection, optional=optional)]


def wall(op, wcs):
    """A wall, finished along its runs with the metal on their left: a pocket's outline
    clockwise seen from the spindle and its islands counterclockwise, a boss's outline
    counterclockwise. tp-rs's plan states each open run as far as its cut reaches: on a radius
    past a free end, cut back short of the part where it stands across an end. A containment
    tp-rs states beside them is the walls' own curves, so it bounds nothing more.
    """
    if not op["drive_chains"]:
        raise Unmapped("a wall without runs to follow")
    if op.get("is_per_wall_level"):
        [fop] = contour(op, wcs, op["drive_chains"], "right", op["radial_stock_to_leave"], per_contour=True)
        if not op.get("step_each_wall"):
            # Successive laps can have different reachable runs. Keep their cutting order.
            fop.parameters["preserveOrder"] = True
        return [fop]
    fops = []
    for band, chains in wall_bands(op, wcs):
        fops += contour(band, wcs, chains, "right", op["radial_stock_to_leave"])
    return fops


def wall_bands(op, wcs):
    """Run the highest band first so lower bands enter from cleared material.

    Except at the plan bottom, each band's curves lie at its lowest cutting
    level. Curves at the plan bottom leave floor stock below the tool tip.
    """
    groups = {}
    for c in op["drive_chains"]:
        z = round(wcs_z(wcs, first_point(c)) / LEVEL_TOL_MM) * LEVEL_TOL_MM
        groups.setdefault(z, []).append(c)
    if len(groups) < 2:
        return [(op, op["drive_chains"])]
    zs = sorted(groups, reverse=True)
    bands = []
    top = op["z_range"][1]
    for k, z in enumerate(zs):
        stop = op["tip_stop"] if abs(z - op["z_range"][0]) <= LEVEL_TOL_MM else z
        inside = [lv for lv in op["levels"] if stop - LEVEL_TOL_MM <= lv < top - LEVEL_TOL_MM]
        band = dict(
            op,
            name=f"{op['name']} ({k + 1}/{len(zs)})",
            levels=inside,
            tip_stop=stop,
            z_range=[z, top],
        )
        bands.append((band, groups[z]))
        top = stop
    return bands


def first_point(chain):
    q = chain["pieces"][0]
    return (q.get("polyline") or q["arc"])[0]


def corner_round(op, wcs):
    """An outer fillet rounded by the mill whose form it is, along its lower edge with the metal
    on the left: the form wraps the edge, so the tool's axis stands off it by the `axis_offset`
    tp-rs states, not by its full radius, which Fusion compensates by."""
    if not op["drive_chains"]:
        raise Unmapped("no lower edge to run along")
    radius = op["tool_diameter"] / 2
    standoff = op["axis_offset"]
    return contour(
        op, wcs, op["drive_chains"], "right", op["radial_stock_to_leave"] + standoff - radius,
        per_contour=different_heights(op["drive_chains"], wcs),
    )


def hole_wall(op, wcs):
    """Hole walls finished level by level, as tp-rs cuts them: a 2D contour round each hole's
    wall circle at each of its levels, the tool inside."""
    if not op["drive_chains"]:
        raise Unmapped("no drive curves")
    return contour(op, wcs, op["drive_chains"], "left", op["radial_stock_to_leave"],
                   per_contour=different_heights(op["drive_chains"], wcs))


def annular_floor(op, wcs):
    """Annular floors lapped once round each, as tp-rs laps them: a 2D contour along each ring's
    outer edge at its floor, the tool inside, leaving the radial stock on the edge."""
    if not op["drive_chains"]:
        raise Unmapped("no rings")
    chains = op["drive_chains"]
    return contour(op, wcs, chains, "left", op["radial_stock_to_leave"],
                   per_contour=different_heights(chains, wcs))


def floor(op, wcs):
    """The floors the pass cuts, bounded by their outlines (grown through an open side; from
    tp-rs#2660, less every other floor in the pass's window), or by their own face contours, the
    sheet's, where it states no outline (an annulus lapped on circles, or an outline tp-rs could
    not read).

    One flat for the pass, over its whole cut window, as the pass is one action in the plan.
    Unbounded, Fusion's flat would cut every flat area in that window, and within an outline
    spanning several floors' heights it cuts every flat area inside the outline between them: a
    flat per level kept to the pass's own levels, at a level's worth of operations each (71 for
    12 floor passes on one part). On trial as one operation. Over
    faces, the outline alone keeps the tool off another floor level with theirs, so the tool
    stays inside it, as tp-rs's own pass does: 'outside' swept a post 2 mm from the one the pass
    was over. tp-rs never puts a face in one floor pass with a pocket. Over pockets the tool
    ranges past the outline by its radius, and the model keeps it off the walls: taken 'inside'
    or by the tool's center, the outline finds nothing to machine where the tool only just fits
    (a slot as wide as the tool). At an open pocket's open side that lets the tool a radius
    past an outline already grown through it. A face's own contours stay 'outside' too, since
    they are not grown: 'inside' would leave a rim a radius wide along its open edges.
    """
    bparams = {
        "boundaryMode": choice("selection"),
        "boundaryContainment": choice("outside"),
        "boundaryOffset": mm(0),
    }
    if op.get("containment") is not None:
        selection = boundary_curves(op["containment"]["chains"])
        if op["feature_types"] == ["Face"]:
            bparams["boundaryContainment"] = choice("inside")
    elif op.get("surfaces_step"):
        selection = boundary_sheet(op["surfaces_step"])
    else:
        raise Unmapped("no floor faces or outline")
    params = stock_to_leave(op)
    params["stepover"] = mm(op["stepover"])
    # Every flat, however small, as tp-rs sweeps it.
    params["minimumSilhouetteArea"] = {"expression": "0"}
    params["removeSmallSegments"] = False
    bottom, top = op["z_range"]
    return [FusionOp(op["name"], "flat", params, selection, bparams, optional=heights(bottom, top, op))]


def surface(op, wcs):
    """Surfaces followed by a round tool: a scallop finish over the faces of the pass's
    features, bounded where the tool touches them, as ModuleWorks' tool-contact silhouette
    bounds tp-rs's: the contact point held to the faces' outline, so the tool rolls over an
    edge the part drops away from. A boundary on the tool itself either cuts the edge short
    (inside) or carries the tool a radius past every edge (outside). The export hands the faces
    over as a sheet of their own.
    """
    if not op.get("surfaces_step"):
        raise Unmapped("no faces to follow")
    bottom, top = op["z_range"]
    travel = heights(bottom, top, op)
    if op.get("geodesic"):
        optional = {**travel, **geodesic_heights(op), **climbing(op, "geodesic")}
        return [geodesic(op, optional)]
    params = stock_to_leave(op)
    if op["stepover"]:
        params["stepover"] = mm(op["stepover"])
    # Fusion will not combine a boundary overlap with the shaft and holder check, and warns on
    # every scallop that has both; the check is tp-rs's, the overlap only Fusion's default.
    optional = {**travel, **climbing(op, "scallop"), "boundaryOverlap": mm(0)}
    if op.get("containment"):
        # tp-rs states where the tool may stand, its edge offsets in the curves: Fusion's
        # 'inside', bounding the tool rather than its contact point.
        bparams, selection = boundary(op)
        bparams["boundaryConfineTool"] = False
        # The curves already hold the tool where tp-rs lets it stand: no further offset, where
        # Fusion's default is the stock to leave.
        bparams["boundaryOffset"] = mm(0)
    else:
        selection = boundary_sheet(op["surfaces_step"])
        bparams = {
            "boundaryMode": choice("selection"),
            "boundaryConfineTool": True,
            "boundaryContainment": choice("center"),
            # The faces' silhouette at the tool's contact grown by tp-rs's margin past their edge,
            # which reaches the edge without the boundary becoming one more edge to trace. Where
            # the export states none, a tolerance inside the outline keeps a scallop off that
            # edge instead, as Julia's FusionTP set on every scallop.
            "boundaryOffset": (
                mm(op["silhouette_margin"]) if op.get("silhouette_margin") is not None else {"expression": "-tolerance"}
            ),
        }
    return [FusionOp(op["name"], "scallop", params, selection, bparams, optional=optional)]


# The `direction` of each surface strategy that runs every pass the way tp-rs's climbing pass
# does: Fusion names no climb for them, only one way and the other, and the two strategies take
# opposite ones. Measured on the Finish3d and Finish3dGeodesic plan cases (tp-rs 9692ef802),
# Fusion's cut moves against tp-rs's nearest: 'one way' runs with them on the scallop (1343 to
# 332) and 'other way' on the geodesic (220 to 34), each the reverse of the other choice.
CLIMBING_DIRECTION = {"scallop": "one way", "geodesic": "other way"}


def climbing(op, strategy):
    """Every pass climbing, as tp-rs's does: Fusion's surface passes zigzag by default."""
    if op.get("cut_direction") != "Climb":
        return {}
    return {"direction": choice(CLIMBING_DIRECTION[strategy])}


def geodesic_heights(op):
    """The geodesic's own heights, which it names apart from the other strategies': its
    clearance as the clearance plane, and its rapid and feed distances as tp-rs's feed
    distance above the surfaces."""
    params = {}
    if op.get("clearance") is not None:
        params.update(from_wcs("clearanceAreaHeight", op["clearance"]))
    fd = mm(op["feed_distance"])
    params.update({"rapidDistance": fd, "entryFeedDistance": fd, "exitFeedDistance": fd})
    return params


def geodesic(op, optional):
    """Fusion's geodesic, which is ModuleWorks' own: passes laid on the sheet's faces as their
    drive surfaces, offset in from the faces' boundary ('scallop') or blended from one of a
    band's two edges to the other ('blend'), as tp-rs's TMB_GEODESIC_OFFSET and _MORPH."""
    if op["tool_kind"] != "BallEndmill":
        # ModuleWorks' own takes a corner radius; Fusion's errors on it.
        raise Unmapped(f"Fusion's geodesic takes a ball end mill, not a {op['tool_kind']}")
    if op["radial_stock_to_leave"] != op["axial_stock_to_leave"]:
        raise Unmapped("Fusion's geodesic leaves one stock, not a radial and an axial one")
    params = {
        "useStockToLeave": True,
        "stockToLeave": mm(op["radial_stock_to_leave"]),
        "stepover": mm(op["stepover"]),
        "geodesicMode": choice("blend" if op["geodesic"]["morphs"] else "scallop"),
        "geodesicDriveMode": choice("auto_surf_boundary"),
    }
    selection = {"param": "driveSurfaces", "kind": "sheet_faces", "step": op["surfaces_step"]}
    return FusionOp(op["name"], "geodesic", params, selection, optional=optional)


def spiral(op, wcs):
    """A spiral down each countersink's cone: Fusion's planar spiral around each cone's axis,
    projected onto the model, from the axis out to the cone's rim, as Julia's FusionTP sets it.
    Held to the radii the ball's center runs at, the spiral stops at the outer radius wherever
    it reaches it, leaving up to a stepover of the rim uncut, so the outer radius is the rim's
    and the ball rolls out over it. No boundary is selected; the radius and the heights bound
    the pass, and without the heights the spiral would follow the model down the pilot hole.
    """
    s = op["spiral"]
    bottom, top = op["z_range"]
    params = {
        "outerRadius": mm(s["rim_radius"]),
        # Down to where the ball touches the cone at the pilot circle, as tp-rs's spiral ends.
        "innerRadius": mm(s["inner_radius"]),
        "stepover": mm(op["stepover"]),
        **stock_to_leave(op),
        "linkInsideOutside": choice("outside-in"),
        "boundaryMode": choice("silhouette"),
        "boundaryContainment": choice("outside"),
    }
    selection = {"param": "centerPositions", "kind": "points", "points": s["centers"]}
    optional = heights(bottom, top, op)
    return [FusionOp(op["name"], "spiral", params, selection, optional=optional)]


def helix(op, wcs):
    """A hole roughed by one helix down its drive circles, the tool inside them.

    A 2D contour ramping along its profile the whole depth in one go is that helix. The
    circles are the hole's own wall, which it leaves the radial stock on.
    """
    if not op["drive_chains"]:
        raise Unmapped("no drive curves")
    bottom, top = op["tip_stop"], op["z_range"][1]
    [fop] = hole_wall(op, wcs)
    fop.parameters.update(
        {
            # The ramp follows the profile by default; Fusion keeps rampType read-only.
            "doRamp": True,
            # Fusion refuses a ramp starting higher than the feed height.
            "rampClearanceHeight": mm(0),
            "maximumRampZStepdown": mm(top - bottom),
        }
    )
    return [fop]


def slot(op, wcs):
    """A slot roughed down its center line by Fusion's slot strategy, which takes the slot's
    outline and finds the center line itself, a level at a time."""
    if not op.get("slot_outlines"):
        raise Unmapped("slot without outlines")
    bottom, top = op["tip_stop"], op["z_range"][1]
    levels = op["levels"]
    params = {}
    if len(levels) > 1:
        # A limit rather than tp-rs's levels, which it has no setting to state: Fusion's are a
        # stepdown apart up from the bottom, the remainder first (measured).
        params = {
            "doMultipleDepths": True,
            "maximumStepdown": mm(top - levels[0] + LEVEL_TOL_MM),
        }
    selection = {"param": "pockets", "kind": "curves", "chains": op["slot_outlines"]}
    return [FusionOp(op["name"], "slot", params, selection, optional=heights(bottom, top, op))]


def undercut(op, wcs):
    """A groove cut sideways under its overhang: a 2D contour along its back walls, the disc on
    the groove's side, at each level the tip stands at. Fusion never cuts at its top height, so
    that stands one level spacing over the highest level, which is then cut too.

    The disc fits the groove only from its open ends, where the walls end on the part's faces.
    Fusion plunges at a chain's start, there with half the disc inside the part, so each wall
    runs on tangentially past its ends until the disc clears them.

    A dovetail's walls lean over the groove, `(level − floor)·tan(taper)` nearer it at each
    level above the floor, and Fusion's contour holds one radial position at every level, so a
    dovetail is one contour per level, each standing that much further off the walls.
    """
    levels = op["levels"]
    taper = op.get("tool_taper_deg") or 0.0
    if taper == 0.0 or len(levels) < 2:
        return [undercut_contour(op, op["name"], levels, op["radial_stock_to_leave"])]
    floor = levels[-1]
    lean = math.tan(math.radians(taper))
    fops = []
    for k, level in enumerate(reversed(levels)):
        stock = op["radial_stock_to_leave"] + (level - floor) * lean
        name = f"{op['name']} ({k + 1}/{len(levels)})"
        # The level spacing above it, or below it for the top level, over it as the top height.
        above = levels[len(levels) - 2 - k] if k + 1 < len(levels) else 2 * level - levels[1]
        fops.append(undercut_contour(op, name, [above, level], stock, cut=[level]))
    return fops


def undercut_contour(op, name, levels, stock, cut=None):
    """One 2D contour of an undercut at `levels`, from the top down, whose highest Fusion takes
    as its top height; at `cut` alone where given, else at the rest."""
    bottom = levels[-1]
    top = levels[0] + (levels[0] - levels[1] if len(levels) > 1 else 0.0)
    if cut is not None:
        top = levels[0]
    params = contour_params(stock)
    # Fusion's default leads' run-on is part of what takes the disc clear of the groove before it
    # plunges, and short ones plunge it into the part.
    params["tangentialFragmentExtensionDistance"] = mm(op["tool_diameter"] / 2 + UNDERCUT_ENTRY_CLEARANCE_MM)
    params.update(stepdowns(top, levels if cut is None else cut))
    selection = {"param": "contours", "kind": "curves", "chains": fusion_chains(op["drive_chains"], "right")}
    return FusionOp(name, "contour2d", params, selection, optional=heights(bottom, top, op))


def chamfer(op, wcs):
    """A chamfer along the bevel's upper edge, by a 2D contour that chamfers.

    Fusion's 2D chamfer comes back empty on a modeled chamfer; a 2D contour with
    `doChamfer` cuts it. Fusion places the cone so it cuts `chamferWidth` from the
    selected edge and sinks the tip `chamferTipOffset` further; with no width, the
    flank runs through the edge itself, so the tip offset is how far below the edge
    the tip rides. tp-rs runs the edge with the metal on the left. The cut's own depth is
    Fusion's, placed from the edge; the heights it travels and feeds at are tp-rs's.
    """
    if not op["drive_chains"]:
        raise Unmapped("no drive curves")
    params = {
        "compensation": choice("left"),
        "doChamfer": True,
        "chamferWidth": mm(0),
        "chamferTipOffset": mm(op["chamfer_axial_shift"]),
        "numberOfFinishingStepovers": 0,
    }
    selection = {"param": "contours", "kind": "curves", "chains": fusion_chains(op["drive_chains"], "right")}
    # Clearance, retract, feed and top as tp-rs's; the bottom stays Fusion's, the edge the tip
    # offset is measured from. Fusion's own top is the stock's, which stands over the feed
    # height wherever the stock stands higher than the chamfer, and refuses the operation.
    travel = {
        k: v
        for k, v in heights(*op["z_range"], op).items()
        if k.startswith(("clearanceHeight", "retractHeight", "feedHeight", "topHeight"))
    }
    return [FusionOp(op["name"], "contour2d", params, selection,
                     after_selection={"bottomHeight_mode": choice("from contour"), "bottomHeight_offset": mm(0)},
                     optional=travel)]


def drill(cycle):
    def translate(op, wcs):
        lines = op["hole_lines"]
        if not lines:
            raise Unmapped("no hole lines")
        ops = []
        # One feed plane per operation. When stops differ, the selected points
        # are the tip stops, which already include floor stock (plan.hole_lines).
        groups = {}
        for line in lines:
            top = round(wcs_z(wcs, line["top"]), 4)
            groups.setdefault(top, []).append(line)
        for name, (top, holes) in lettered(op["name"], sorted(groups.items())):
            stops = {round(wcs_z(wcs, line["bottom"]), 4) for line in holes}
            per_hole = len(stops) > 1
            points = [line["bottom" if per_hole else "top"] for line in holes]
            params = {"holeMode": choice("selection-points")}
            optional = heights(min(stops), top, op, op.get("hop"))
            after = {}
            if per_hole:
                del optional["bottomHeight_mode"], optional["bottomHeight_offset"]
                after = {"bottomHeight_mode": choice("from hole bottom"), "bottomHeight_offset": mm(0)}
            c = cycle
            if c == "drilling" and op.get("cycle") == "Countersink":
                # Down the cone at feed and fed back out of its seat: a reaming cycle.
                c = "reaming"
            elif c == "drilling" and op.get("peck_depth"):
                # A full retract to the line's start each peck, as tp-rs's does. Deep drilling
                # (G83) reads its pecks off `peckingDepth`; how far above the bottom it left it
                # re-enters at rapid is the control's own setting, which no parameter states.
                c = "deep-drilling"
                params["peckingDepth"] = mm(op["peck_depth"])
                params["minimumPeckingDepth"] = mm(op["peck_depth"])
            params["cycleType"] = choice(c)
            selection = {"param": "holePoints", "kind": "points", "points": points}
            ops.append(FusionOp(name, "drill", params, selection, after_selection=after, optional=optional))
        return ops

    return translate


def thread_mill(op, wcs, cylinder_bottom=None):
    """A milled thread: Fusion's thread on each hole's cylinder, found by a point on its wall —
    the minor diameter for a hole's thread, which tp-rs cuts outward from, the major for a
    stud's — within the thread's height of it: the part models the cylinder at a diameter of its
    own, a stud at its nominal 6 mm where an M6's major is 5.974 at most.
    """
    lines = op["hole_lines"]
    if not lines:
        raise Unmapped("no hole lines")
    t = op["thread"]
    internal = t["side"] == "Internal"
    modeled = t["diameter"] - 2 * t["height"] if internal else t["diameter"]
    params = {
        "threadDefinition": choice("manual"),
        "threadingHand": choice("right" if t["handedness"] == "Right" else "left"),
        "threadPitch": mm(t["pitch"]),
        # Helical leads extend the thread pitch below the programmed bottom.
        "useHelicalLeads": False,
        # How far past the modeled diameter the cut goes, which is how Fusion reads the offset:
        # the thread's depth on the diameter, into a hole's wall or into a stud.
        "pitchDiameterOffset": mm(2 * t["height"]),
        "direction": choice("climb"),
    }
    # tp-rs's radial cuts take the thread to its height less the finish allowance, and its
    # finishing cut to the height. Fusion's thread steps over in equal steps to the height, with
    # no finishing stepover of its own, and repeats the last as its spring pass: the equal
    # stepovers split the whole height, so each cut goes at most the finish allowance deeper
    # than tp-rs's (the k-th by k/cuts of it), and both end on a cut at the full height. With no
    # allowance the two are the same.
    cuts = t["radial_cuts"]
    if cuts > 1:
        params["doMultiplePasses"] = True
        params["numberOfStepovers"] = cuts
        params["stepover"] = mm(t["height"] / cuts)
    params["nullPass"] = cuts > 0
    ops = []
    groups = hole_groups(lines, wcs, lambda line: wall_point(line, modeled / 2))
    # Hole bottom references the selected cylinder, which may extend below
    # the thread. Share one offset only when every cylinder agrees.
    offset = None
    if internal and cylinder_bottom and len(groups) > 1 and len({key[0] for key, _ in groups}) == 1:
        points = []
        offsets = []
        for (_, stop), probes in groups:
            for probe in probes:
                z = cylinder_bottom(probe, t["height"])
                if z is not None:
                    offsets.append(stop - z)
                    points.append(probe)
        if len(points) == len(lines) and max(offsets) - min(offsets) <= LEVEL_TOL_MM:
            offset = max(offsets)
            groups = [(groups[0][0], points)]
    for name, ((top, bottom), points) in lettered(op["name"], groups):
        selection = {"param": "circularFaces", "kind": "cylinders", "points": points, "tolerance": t["height"]}
        optional = heights(bottom, top, op, op.get("hop"))
        after = {}
        if offset is not None:
            del optional["bottomHeight_mode"], optional["bottomHeight_offset"]
            after = {"bottomHeight_mode": choice("from hole bottom"), "bottomHeight_offset": mm(offset)}
        ops.append(FusionOp(name, "thread", dict(params), selection, after_selection=after, optional=optional))
    return ops


def hole_groups(lines, wcs, point):
    """Hole lines grouped by their top and bottom in WCS z, lowest first.
    Each group is `((top, bottom), points)` with `point` of each line."""
    groups = {}
    for line in lines:
        key = (round(wcs_z(wcs, line["top"]), 4), round(wcs_z(wcs, line["bottom"]), 4))
        groups.setdefault(key, []).append(point(line))
    return sorted(groups.items())


def lettered(name, items):
    """`items` each with an operation's name: `name`, lettered where there are several."""
    if len(items) == 1:
        return [(name, items[0])]
    return [(f"{name} {chr(ord('a') + i)}", item) for i, item in enumerate(items)]


def wall_point(line, radius):
    """A point on the wall `radius` off a hole line's axis, halfway down it."""
    top, bottom = line["top"], line["bottom"]
    axis = [b - a for a, b in zip(top, bottom)]
    length = math.sqrt(sum(c * c for c in axis)) or 1.0
    axis = [c / length for c in axis]
    # Any direction square to the axis.
    other = [1.0, 0.0, 0.0] if abs(axis[0]) < 0.9 else [0.0, 1.0, 0.0]
    side = cross(axis, other)
    norm = math.sqrt(sum(c * c for c in side))
    return [(a + b) / 2 + radius * s / norm for a, b, s in zip(top, bottom, side)]


TRANSLATORS = {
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


def translate(op, wcs, *, cylinder_bottom=None):
    t = TRANSLATORS.get(op["kind"])
    if t is None:
        if op.get("unmapped_reason"):
            raise Unmapped(op["unmapped_reason"])
        raise Unmapped(f"no Fusion translation for {op['intent']} with a {op['tool_kind']}")
    fops = t(op, wcs, cylinder_bottom) if t is thread_mill else t(op, wcs)
    params, mode = shaft_and_holder(op.get("collision"))
    if op["kind"] in ("adaptive", "pocket_clearing") and op.get("collision") is not None:
        # A rough keeps its shaft and holder off the in-process stock as well as the part.
        params["holderCollisionProtectionAgainstStock"] = True
    params["tolerance"] = mm(op["tolerance"])
    if op["kind"] in ("drill", "tap"):
        # A cycle's way out of each hole is its own, not the pass's retract: a spot and a
        # drill leave at rapid, a countersink and a tap feed out.
        params["allowRapidRetract"] = op["cycle"] in ("Spot", "Drill")
    else:
        # Out of the material at rapid, or at the retract feed the tool's preset carries.
        params["allowRapidRetract"] = op["feeds"]["retract_feed_rate"] is None
    params.update(fusion_links(op.get("links")))
    params.update(fusion_smoothing(op))
    for fop in fops:
        fop.optional.update(params)
        fop.shaft_and_holder_mode = mode
    return fops


# Fusion's shaft and holder mode for each of tp-rs's collision responses. `LeaveOut` leaves a
# move that would bring the shaft or holder closer out and links round the gap: Fusion's
# trimming, which cuts the toolpath where they would collide. `Lift` lifts the tool along its
# axis until it clears and runs on above: Fusion's 'non trimmed', which keeps the toolpath and
# pulls the tool away from the collision (this importer's reading of it, which cleared the
# holder out of v33_simplified's adaptive and scallop). Fusion documents neither choice's
# name; where a strategy offers neither, it keeps its own mode.
SHAFT_AND_HOLDER_MODES = {"LeaveOut": "'trimmed'", "Lift": "'non trimmed'"}


def shaft_and_holder(collision):
    """The shaft and holder check tp-rs's pass keeps, as Fusion's parameters, set where the
    strategy has them, and its mode: none where tp-rs checks neither (facing, a bore, a hole
    cycle, thread milling, an undercut), the holder alone where it states no shaft clearance (a
    chamfer, whose shaft rides close above the edge)."""
    if collision is None:
        return {"useShaftAndHolder": False}, None
    shaft = collision.get("shaft_clearance")
    params = {"useShaftAndHolder": True, "useShaft": shaft is not None}
    if shaft is not None:
        params["shaftClearance"] = mm(shaft)
    params["useHolder"] = True
    params["holderClearance"] = mm(collision["holder_clearance"])
    return params, SHAFT_AND_HOLDER_MODES[collision["response"]]


# --- tools ----------------------------------------------------------------------------

# Our tool kinds as Fusion's tool types.
FUSION_TOOL_TYPES = {
    "FlatEndmill": "flat end mill",
    "RadiusEndmill": "bull nose end mill",
    "BallEndmill": "ball end mill",
    "FaceEndmill": "face mill",
    "ChamferEndmill": "chamfer mill",
    "Countersink": "chamfer mill",
    "DrillBit": "drill",
    "KeyseatCutter": "slot mill",
    "DovetailCutter": "dovetail mill",
    "CuttingTap": "tap right hand",
    "FormingTap": "tap right hand",
    "ThreadMill": "thread mill",
    "CornerRoundingMill": "radius mill",
}
# How far the shank runs on into the holder, which nothing in a tool's geometry states, mm.
SHANK_IN_HOLDER_MM = 25.0
# A thread mill's tip as Fusion's tool library names it.
THREAD_TIP_TYPES = {"Point": "point", "Flat": "flat", "Round": "round"}


def fusion_tool(tool_id, entry, number):
    """The Fusion tool JSON (`adsk.cam.Tool.createFromJson`) for an export's tool entry, from
    its neutral geometry: the cutting head, the shaft and the holder, in mm, numbered `number`
    (`plan.tool_numbers`)."""
    kind = entry["kind"]
    g = entry["geometry"]
    if kind not in FUSION_TOOL_TYPES:
        raise Unmapped(f"no Fusion tool type for a {kind}")
    # Absent for a head without a corner.
    corner = g.get("corner_radius", 0.0)
    if kind == "CornerRoundingMill":
        # A radius mill's corner radius is the round it is ground to.
        corner = g["rounding_radius"]
    shaft = [
        {"height": c["thickness"], "lower-diameter": c["bottom_diameter"], "upper-diameter": c["top_diameter"]}
        for c in g["shaft"]
    ]
    taper = g.get("taper_deg")
    if taper is None and kind in ("ChamferEndmill", "Countersink"):
        taper = g["full_cone_deg"] / 2
    # The thread a tap or thread mill cuts; absent for any other tool.
    thread = g.get("thread", {})
    geometry = {
        "CSP": False,
        "HAND": True,
        "DC": g["diameter"],
        "LCF": g["flute_length"],
        "LB": g["length_below_holder"],
        "OAL": g["length_below_holder"] + SHANK_IN_HOLDER_MM,
        "NOF": g["flutes"],
        "RE": corner,
        "SFDM": shaft[-1]["upper-diameter"] if shaft else g["diameter"],
        "TA": taper or 0,
        "TP": thread.get("pitch", 0),
        "assemblyGaugeLength": g["length_below_holder"],
        "shoulder-length": g["flute_length"],
        "tip-diameter": g["bottom_diameter"],
        "tip-length": 0,
    }
    if kind == "DrillBit":
        geometry["SIG"] = g["full_cone_deg"]
    tool_type = FUSION_TOOL_TYPES[kind]
    if kind in ("CuttingTap", "FormingTap") and thread.get("handedness") == "Left":
        # A left-hand tap cuts with the spindle turning counterclockwise.
        tool_type = "tap left hand"
        geometry["HAND"] = False
    if kind == "ThreadMill":
        # Its teeth, the form they cut, and the tip they are ground to.
        geometry["NT"] = g["number_of_teeth"]
        geometry["thread-profile-angle"] = thread["profile_deg"]
        tip = g.get("thread_tip")
        if tip is not None:
            geometry["thread-tip-type"] = THREAD_TIP_TYPES[tip["kind"]]
            if tip["kind"] == "Flat":
                geometry["thread-tip-width"] = tip["width"]
            elif tip["kind"] == "Round":
                geometry["thread-tip-radius"] = tip["radius"]
    tool = {
        "type": tool_type,
        "unit": "millimeters",
        "description": entry["name"],
        "guid": tool_guid(tool_id),
        "BMC": "carbide",
        "geometry": geometry,
        "post-process": {"number": number},
    }
    if shaft:
        tool["shaft"] = {"type": "shaft", "segments": shaft}
    if g["holder"]:
        tool["holder"] = {
            "type": "holder",
            "unit": "millimeters",
            "gaugeLength": 0,
            "segments": [
                {"height": c["thickness"], "lower-diameter": c["bottom_diameter"], "upper-diameter": c["top_diameter"]}
                for c in g["holder"]
            ],
        }
    return tool
