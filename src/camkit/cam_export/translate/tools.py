"""Export tools as Fusion tools, and which plan tool (library entry) each is.

A tool from the shop's library should be created from that library's own JSON
entry (``plan.tools[key].source``: library id + entry index), keeping its
number: export tool keys equal the plan's tool keys. ``fusion_tool`` builds a
Fusion tool JSON (``adsk.cam.Tool.createFromJson``) from the export's neutral
geometry for a tool no library backs (a synthesized one).

Ported from toolpath/f360-experiments (``tp_import/operations.py``), typed.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from camkit._json import JSONValue
from camkit.cam_export.reader import CamExport
from camkit.cam_export.records import MillingTool, ToolKind, ToolSegment
from camkit.engine.records import FusionToolSource, Plan, PlanTool

from . import quirks
from .operations import Unmapped

FUSION_TOOL_TYPES: Mapping[ToolKind, str] = {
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
"""tp-rs tool kinds as Fusion tool types."""

THREAD_TIP_TYPES: Mapping[str, str] = {
    "Point": "point",
    "Flat": "flat",
    "Round": "round",
}


def tool_guid(key: str) -> str:
    """A stable Fusion tool GUID made of an export tool key (16 hex digits)."""
    return f"{key[:8]}-{key[8:12]}-{key[12:16]}-0000-000000000000"


def _segments(cones: tuple[ToolSegment, ...]) -> list[JSONValue]:
    return [
        {
            "height": c.thickness,
            "lower-diameter": c.bottom_diameter,
            "upper-diameter": c.top_diameter,
        }
        for c in cones
    ]


def fusion_tool(tool: MillingTool, number: int) -> dict[str, JSONValue]:
    """Fusion tool JSON for an export tool, numbered ``number``
    (``passes.tool_numbers``): head, shaft and holder in mm, carbide."""
    kind = tool.kind
    g = tool.geometry
    if kind not in FUSION_TOOL_TYPES:
        raise Unmapped(f"no Fusion tool type for a {kind}")
    corner = g.corner_radius or 0.0
    if kind == "CornerRoundingMill":
        # A radius mill's corner radius is the round it is ground to.
        corner = g.rounding_radius or 0.0
    shaft = _segments(g.shaft)
    taper = g.taper_deg
    if taper is None and kind in ("ChamferEndmill", "Countersink") and g.full_cone_deg:
        taper = g.full_cone_deg / 2
    thread = g.thread
    geometry: dict[str, JSONValue] = {
        "CSP": False,
        "HAND": True,
        "DC": g.diameter,
        "LCF": g.flute_length,
        "LB": g.length_below_holder,
        "OAL": g.length_below_holder + quirks.SHANK_IN_HOLDER_MM,
        "NOF": g.flutes,
        "RE": corner,
        "SFDM": g.shaft[-1].top_diameter if g.shaft else g.diameter,
        "TA": taper or 0,
        "TP": 0 if thread is None else thread.pitch,
        "assemblyGaugeLength": g.length_below_holder,
        "shoulder-length": g.flute_length,
        "tip-diameter": g.bottom_diameter,
        "tip-length": 0,
    }
    if kind == "DrillBit" and g.full_cone_deg is not None:
        geometry["SIG"] = g.full_cone_deg
    tool_type = FUSION_TOOL_TYPES[kind]
    left = thread is not None and thread.handedness == "Left"
    if kind in ("CuttingTap", "FormingTap") and left:
        # A left-hand tap cuts with the spindle turning counterclockwise.
        tool_type = "tap left hand"
        geometry["HAND"] = False
    if kind == "ThreadMill":
        if g.number_of_teeth is not None:
            geometry["NT"] = g.number_of_teeth
        if thread is not None:
            geometry["thread-profile-angle"] = thread.profile_deg
        tip = g.thread_tip
        if tip is not None:
            geometry["thread-tip-type"] = THREAD_TIP_TYPES[tip.kind]
            if tip.kind == "Flat" and tip.width is not None:
                geometry["thread-tip-width"] = tip.width
            elif tip.kind == "Round" and tip.radius is not None:
                geometry["thread-tip-radius"] = tip.radius
    out: dict[str, JSONValue] = {
        "type": tool_type,
        "unit": "millimeters",
        "description": tool.name,
        "guid": tool_guid(tool.key),
        "BMC": "carbide",
        "geometry": geometry,
        "post-process": {"number": number},
    }
    if shaft:
        out["shaft"] = {"type": "shaft", "segments": shaft}
    if g.holder:
        out["holder"] = {
            "type": "holder",
            "unit": "millimeters",
            "gaugeLength": 0,
            "segments": _segments(g.holder),
        }
    return out


@dataclass(frozen=True, slots=True)
class ToolOrigin:
    """An export tool joined to the plan's tool of the same key."""

    tool: MillingTool
    plan_tool: PlanTool | None
    """None where the plan has no such key (it should; report it)."""

    @property
    def library_source(self) -> FusionToolSource | None:
        """The library entry the tool came from; None for a synthesized tool."""
        if self.plan_tool is None or not isinstance(
            self.plan_tool.source, FusionToolSource
        ):
            return None
        return self.plan_tool.source


def tool_origins(export: CamExport, plan: Plan) -> dict[str, ToolOrigin]:
    """Each milling tool of the export with its plan tool, by key."""
    return {
        key: ToolOrigin(tool, plan.tools.get(key))
        for key, tool in export.tools.items()
        if isinstance(tool, MillingTool)
    }
