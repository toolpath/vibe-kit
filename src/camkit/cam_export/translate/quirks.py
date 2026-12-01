"""Fusion CAM behaviours the translation and its host must respect.

Measured in toolpath/f360-experiments against Fusion 2706.1.17 (not re-verified
by the kit unless its live notes say so). Numbers the translators use are
constants here; rules a host handler must follow are ``Quirk`` records, listed
in ``QUIRKS`` so a host or an agent can print them.

Ported from toolpath/f360-experiments (``tp_import/operations.py``,
``tp_import/fusion.py``).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Quirk:
    name: str
    rule: str


# --------------------------------------------------------- numbers (mm etc.)

STAY_DOWN_ANYWHERE_MM = 10000.0
"""Fusion's stay-down distance for a pass that never lifts within a level:
past any part (tp-rs's ``links.stay_down_within`` absent)."""

FALLBACK_RETRACT_ABOVE_TOP_MM = 5.0
"""The retract height above the top where the export states no clearance plane."""

FALLBACK_CLEARANCE_ABOVE_RETRACT_MM = 10.0
"""Fusion's clearance "from retract height" offset in that case."""

UNDERCUT_ENTRY_CLEARANCE_MM = 1.0
"""How far an undercut's disc stands clear of the part where it plunges past a
wall's open end: Fusion plunges at a chain's start."""

ARC_AS_CHORD_MM = 0.001
"""Draw an arc within 1 µm of its chord as its chord: Fusion refuses a sketch
arc within nanometres of its chord (measured: r 0.397 mm over a 6 µm chord)."""

IGNORE_STOCK_FRACTION = 1 / 3
"""Adaptive ``ignoreStockLessThan`` is refused at half the band's height or
more; a third of the band keeps clear of that."""

SHAFT_AND_HOLDER_MODES: dict[str, str] = {
    "LeaveOut": "'trimmed'",
    "Lift": "'non trimmed'",
}
"""tp-rs's collision response as Fusion's undocumented shaft-and-holder mode
choice. Check the parameter's ``getChoices()`` first; a strategy without the
parameter keeps its own. Without a mode, adaptive and scallop ran the holder
through the part."""

CLIMBING_DIRECTION: dict[str, str] = {"scallop": "one way", "geodesic": "other way"}
"""The ``direction`` that runs every surface pass climbing as tp-rs's do:
Fusion names no climb for these, and the two strategies take opposite words."""

# ------------------------------------------------------------- host rules

GENERATION_WAIT = Quirk(
    "generation_wait",
    "Wait on GenerateToolpathFuture.isGenerationCompleted; never poll each "
    "operation's isGenerating, which slows generation about ninefold. "
    "adsk.doEvents() may raise SystemError mid-wait: catch it and keep waiting.",
)
PARAMETERS_ON_INPUT = Quirk(
    "parameters_on_input",
    "Set parameters (stage 'input' and 'optional') on the OperationInput before "
    "operations.add(); setting them on the created operation costs ~0.14 s each "
    "as Fusion re-evaluates. Set 'after_selection' ones after the selection, "
    "which resets some of them.",
)
SKETCHES_FIRST = Quirk(
    "sketches_first",
    "Draw every selection sketch in the Design workspace before any operation "
    "exists: CAM re-evaluates on each design change (measured 625 s -> 70 s "
    "beside 30 operations). Sketch entity cost grows with entities already drawn.",
)
ALL_FIVE_HEIGHTS = Quirk(
    "all_five_heights",
    "Set clearance, retract, feed, top and bottom heights explicitly: unset ones "
    "keep the user's defaults, and some strategies measure 'from top' off the "
    "stock top. Feed must stay under retract, and clearance not below retract.",
)
CHAIN_TOOL_SIDE = Quirk(
    "chain_tool_side",
    "Fusion runs the tool on the left of a chain as its curves are drawn, seen "
    "from the spindle, whatever the compensation; a reversed chain puts it on "
    "the right.",
)
SKETCH_ARCS_CCW = Quirk(
    "sketch_arcs_ccw",
    "Sketch arcs are always stored counterclockwise, and a chain selection runs "
    "the way its first curve does: set isReverted to compensate, or the tool "
    "cuts the other side of a wall.",
)
CHAIN_SHARED_POINTS = Quirk(
    "chain_shared_points",
    "Sketch lines and arcs chain only where they share sketch points: draw each "
    "piece from the previous piece's end point.",
)
STRING_ESCAPE = Quirk(
    "string_escape",
    "A string parameter's value setter wraps it in quotes without escaping: "
    "escape backslash and quote first (``text()``).",
)
SMOOTHING_LENGTH = Quirk(
    "smoothing_length",
    "smoothingFilterToleranceFactor is read-only; set "
    "legacySmoothingFilterTolerance (a length) instead.",
)
HELIX_RAMP = Quirk(
    "helix_ramp",
    "contour2d's rampType is read-only (it follows the profile), and a ramp "
    "starting above the feed height is refused: rampClearanceHeight 0.",
)
CHAMFER_CONTOUR = Quirk(
    "chamfer_contour",
    "2D chamfer comes back empty on a modelled chamfer: use contour2d with "
    "doChamfer. contour2d's default top (the stock's) can stand over the feed "
    "height and is refused, so set the top too.",
)
GEODESIC_BALL_ONLY = Quirk(
    "geodesic_ball_only", "Fusion's geodesic errors on a corner-radius tool."
)
HYBRID_DESIGN = Quirk(
    "hybrid_design",
    "A part design refuses components and STEP import: make it hybrid first.",
)
STEP_IMPORT_BLOCKS_CLD = Quirk(
    "step_import_blocks_cld",
    "After any STEP import of a sheet, Fusion's CAM (CLD) import refuses every "
    "file for the rest of the job.",
)
SUPPRESS_DISCARDS = Quirk(
    "suppress_discards", "Suppressing an operation discards its toolpath for good."
)
DELETE_SELECTED_CRASHES = Quirk(
    "delete_selected_crashes",
    "Deleting geometry a setup or operation selects can crash Fusion.",
)
SCALLOP_OVERLAP = Quirk(
    "scallop_overlap",
    "Fusion's scallop refuses a boundary overlap together with the shaft and "
    "holder check ('Boundary Overlap is not allowed to use with shaft/holder', "
    "on every scallop pass of a ten-part fleet): boundaryOverlap 0.",
)
LEAD_COLLISION = Quirk(
    "lead_collision",
    "A 2D contour can come back empty with 'A contour was not machined because "
    "the given lead parameters would cause a collision': Fusion's default "
    "leads do not fit. Short leads clear it, but put the tool almost on the "
    "contour, so they are written only on a contour that comes back so "
    "(``workspace.fixes``), never on an undercut, whose run-on takes the disc "
    "clear.",
)
STOCK_VIA_OCCURRENCE = Quirk(
    "stock_via_occurrence",
    "Select solid stock via its occurrence: a selected body drops out of the "
    "selection after leaving and re-entering Manufacture in a parametric design.",
)

QUIRKS: tuple[Quirk, ...] = (
    GENERATION_WAIT,
    PARAMETERS_ON_INPUT,
    SKETCHES_FIRST,
    ALL_FIVE_HEIGHTS,
    CHAIN_TOOL_SIDE,
    SKETCH_ARCS_CCW,
    CHAIN_SHARED_POINTS,
    STRING_ESCAPE,
    SMOOTHING_LENGTH,
    HELIX_RAMP,
    CHAMFER_CONTOUR,
    GEODESIC_BALL_ONLY,
    HYBRID_DESIGN,
    STEP_IMPORT_BLOCKS_CLD,
    SUPPRESS_DISCARDS,
    DELETE_SELECTED_CRASHES,
    SCALLOP_OVERLAP,
    LEAD_COLLISION,
    STOCK_VIA_OCCURRENCE,
)
