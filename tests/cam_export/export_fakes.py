"""Build synthetic CAM export zips from job dicts, as tp-rs writes them.

The f360-experiments fixtures these tests are ported from predate fields tp-rs
now always writes (a tactic's ``surfaces``, an undercut's ``flats``, a thread
mill's ``finish_allowance``...); ``complete`` fills them so the strict reader
takes the fixtures as tp-rs would write them today.
"""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Mapping
from dataclasses import replace

from camkit.cam_export import CamExport, read
from camkit.cam_export.translate.passes import Pass, PassSpec, read_setups
from camkit.geometry import Frame

type Job = dict[str, object]

WCS_JSON: dict[str, list[float]] = {
    "origin": [0.0, 0.0, 0.0],
    "x_axis": [1.0, 0.0, 0.0],
    "z_axis": [0.0, 0.0, 1.0],
}
WCS = Frame.world()
SQUARE_CCW: dict[str, object] = {
    "vertexes": [[0, 0, 0], [10, 0, 0], [10, 10, 0], [0, 10, 0]],
    "is_closed": True,
    "z": 0.0,
}
RAMP = {"angle_deg": 2.0, "length_ratio": 0.95, "min_diameter_ratio": 0.1}
FACE_PASSES = {"pass_angle_deg": 0.0, "pass_extension": 6.0, "side_extension": 0.0}


def tool_json(kind: str = "DrillBit", diameter: float = 4.0, **geometry: object) -> Job:
    g: dict[str, object] = {
        "diameter": diameter,
        "bottom_diameter": diameter,
        "flute_length": 12.0,
        "length_below_holder": 30.0,
        "flutes": 2,
        "shaft": [],
        "holder": [],
    }
    g.update(geometry)
    return {"name": f"a {kind}", "kind": kind, "geometry": g}


_FILLS: Mapping[str, Mapping[str, object]] = {
    "Contour": {"surfaces": "Features"},
    "AdaptiveRough": {"surfaces": "Features"},
    "TraditionalRough": {"surfaces": "Features"},
    "Floor": {"surfaces": "Features"},
    "SurfaceFinish": {"surfaces": "Features"},
    "Undercut": {"surfaces": "Features", "flats": "None"},
    "ThreadMill": {"finish_allowance": 0.0, "lead_extension": 0.0},
}


def complete(tactic: Mapping[str, object]) -> Job:
    """``tactic`` with the fields tp-rs always writes that the fixture lacks,
    and its nulls left out as tp-rs leaves them."""
    family = str(tactic["family"])
    out: Job = {**_FILLS.get(family, {}), **tactic}
    return {k: v for k, v in out.items() if v is not None}


def drill_pass(
    cycle: Mapping[str, object],
    tactic_extra: Mapping[str, object] | None = None,
    setup: int = 0,
) -> Job:
    tactic: Job = {
        "family": "DrillCycle",
        "cycle": dict(cycle),
        "holes": [{"start": [1, 2, 10], "bottom": [1, 2, -3]}],
        "hop": 4.5,
    }
    tactic.update(tactic_extra or {})
    return {
        "setup": setup,
        "intent": "Rough",
        "features": ["f"],
        "tool": "t",
        "axial_stock_to_leave": 0.0,
        "is_through": False,
        "radial_stock_to_leave": 0.0,
        "heights": {
            "clearance": 20.0,
            "top": 10.0,
            "bottom": -3.0,
            "feed_distance": 0.5,
        },
        "leads": {},
        "tolerance": 0.01,
        "feeds": {
            "spindle_rpm": 3000.0,
            "cutting_feed_rate": 250.0,
            "plunge_feed_rate": 250.0,
            "retract": {"kind": "Rapid"},
        },
        "tactic": tactic,
    }


def milling_pass(
    tactic: Mapping[str, object],
    intent: str = "FinishWall",
    band: tuple[float, float] = (10.0, 0.0),
    sheets: str | None = None,
) -> Job:
    p = drill_pass({"kind": "Drill"})
    p["intent"] = intent
    p["tactic"] = complete(tactic)
    p["heights"] = {
        "clearance": 20.0,
        "top": band[0],
        "bottom": band[1],
        "feed_distance": 0.5,
    }
    if sheets is not None:
        p["sheets"] = {"step": sheets}
    return p


def job(
    passes: list[Job],
    setups: int = 1,
    feature_type: str = "Pocket",
    tool: Job | None = None,
) -> Job:
    return {
        "format": 2,
        "units": {"length": "mm", "angle": "deg"},
        "part": {"step": "part.step"},
        "initial_stock": {"bounds": {"min": [0, 0, 0], "max": [10, 10, 10]}},
        "tools": {"t": tool or tool_json()},
        "features": {"f": {"type": feature_type, "direction": [0, 0, 1]}},
        "setups": [
            {"process": "Milling", "direction": [0, 0, 1], "wcs": dict(WCS_JSON)}
            for _ in range(setups)
        ],
        "actions": passes,
    }


def build(j: Job, entries: Mapping[str, str | bytes] | None = None) -> CamExport:
    """The export a zip of ``j`` and ``entries`` reads as. Every entry ``j``
    names that ``entries`` lacks is written empty."""
    files: dict[str, bytes] = {"part.step": b""}
    actions = j.get("actions")
    for a in actions if isinstance(actions, list) else []:
        sheets = a.get("sheets") if isinstance(a, dict) else None
        if isinstance(sheets, dict) and isinstance(sheets.get("step"), str):
            files[sheets["step"]] = b""
    for name, data in (entries or {}).items():
        files[name] = data.encode() if isinstance(data, str) else data
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "manifest.json",
            json.dumps(
                {"artifact": "cam_export", "format_version": 2, "producer": "t"}
            ),
        )
        z.writestr("job.json", json.dumps(j))
        for name, data in files.items():
            z.writestr(name, data)
    return read(buf.getvalue())


def passes_of(
    passes: list[Job],
    setups: int = 1,
    sheets: Mapping[str, str] | None = None,
    feature_type: str = "Pocket",
    tool: Job | None = None,
) -> list[list[Pass]]:
    export = build(job(passes, setups, feature_type, tool), sheets)
    return [list(s.passes) for s in read_setups(export)]


def spec_of(p: Pass) -> PassSpec:
    assert p.spec is not None
    return p.spec


def read_one(
    tactic: Mapping[str, object],
    intent: str = "FinishWall",
    band: tuple[float, float] = (10.0, 0.0),
    leads: Mapping[str, object] | None = None,
    sheets: str | None = None,
    sheet_text: str | None = None,
    feature_type: str = "Pocket",
    tool: Job | None = None,
) -> PassSpec:
    """The pass read from ``tactic`` over a feature of ``feature_type``; with
    ``sheet_text``, its sheet holds that STEP text."""
    if sheet_text is not None:
        sheets = sheets or "surfaces/1.step"
    pass_ = milling_pass(tactic, intent, band, sheets)
    if leads is not None:
        pass_["leads"] = dict(leads)
    entries = {sheets: sheet_text or ""} if sheets is not None else None
    [[p]] = passes_of([pass_], sheets=entries, feature_type=feature_type, tool=tool)
    return spec_of(p)


def with_tool_kind(spec: PassSpec, kind: str) -> PassSpec:
    from camkit.cam_export.records import TOOL_KINDS

    [k] = [t for t in TOOL_KINDS if t == kind]
    return replace(spec, tool_kind=k)
