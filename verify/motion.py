"""Tool motion in part coordinates, from tp-rs's own toolpaths or from Fusion's posted G-code.

A motion is, per operation, polylines of programmed points (the tool's tip, see `tool_shape`) in
part coordinates, mm, with a rapid flag per segment, plus the tool axis: the z of its action's
frame (`plan.action_frame`: its tool frame, or its setup's WCS), the side the spindle is on.
"""

from __future__ import annotations

import json
import os
import sys
import zipfile
from dataclasses import dataclass, field

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "devtools"))
import compare  # noqa: E402  devtools/compare.py: G-code parsing and WCS mapping
from tp_import.plan import action_frame  # noqa: E402


@dataclass
class Polyline:
    points: np.ndarray  # (n, 3)
    rapid: np.ndarray  # (n - 1,) bool, per segment
    kind: str = "Fed"  # the tp-rs section kind, or "Fed" for posted motion


@dataclass
class OperationMotion:
    name: str
    setup: int
    tool: str  # key into job.json `tools`
    axis: np.ndarray  # (3,) unit, tip to spindle
    action: int | None = None
    radial_stock: float = 0.0
    axial_stock: float = 0.0
    # How far the operation may stray from its stocks to leave, as its action states.
    tolerance: float = 0.0
    polylines: list[Polyline] = field(default_factory=list)


class Export:
    """A CAM export, zipped or unzipped: its job and its files."""

    def __init__(self, path: str):
        self.path = path
        self.zip = None if os.path.isdir(path) else zipfile.ZipFile(path)
        self.job = json.loads(self.read("job.json"))

    def read(self, name: str) -> bytes:
        if self.zip is not None:
            return self.zip.read(name)
        with open(os.path.join(self.path, name), "rb") as f:
            return f.read()


def read_columns(data: bytes, columns: list[dict]) -> dict[str, np.ndarray]:
    """A toolpath sidecar's columns by name: little-endian, one column after another."""
    out = {}
    offset = 0
    for c in columns:
        dtype = {"f64": "<f8", "u32": "<u4"}[c["type"]]
        n = c["count"] * c["width"]
        values = np.frombuffer(data, dtype=dtype, count=n, offset=offset)
        out[c["name"]] = values.reshape(c["count"], c["width"]) if c["width"] > 1 else values
        offset += values.itemsize * n
    return out


def tp_rs_motion(export: str | Export) -> list[OperationMotion]:
    """Every milling action's calculated toolpath, as tp-rs states it; an action without one has
    no polylines."""
    e = export if isinstance(export, Export) else Export(export)
    job = e.job
    out = []
    for index, a in enumerate(job["actions"]):
        setup = job["setups"][a["setup"]]
        if setup.get("process", "Milling") != "Milling":
            continue
        m = OperationMotion(
            name=f"{index} {a['intent']}",
            setup=a["setup"],
            tool=a["tool"],
            axis=unit(action_frame(job, a)["z_axis"]),
            action=index,
            radial_stock=a.get("radial_stock_to_leave", 0.0),
            axial_stock=a.get("axial_stock_to_leave", 0.0),
            tolerance=a.get("tolerance", 0.0),
        )
        tp = a.get("toolpath")
        if tp is not None and tp["columns"][0]["count"] > 0:
            cols = read_columns(e.read(tp["file"]), tp["columns"])
            points, rapid = cols["points"], cols["rapid"].astype(bool)
            for s in tp["sections"]:
                start, end = s["points"]
                # A section's first point repeats the last before it; the move into point i is
                # rapid where rapid[i] is (as `plan.Plan.toolpath` reads it).
                if end - start >= 2:
                    m.polylines.append(Polyline(points[start:end], rapid[start + 1 : end], s["kind"]))
        out.append(m)
    return out


def fusion_motion(nc_file: str, wcs: dict, name: str, setup: int, tool: str, **allowances: float) -> OperationMotion:
    """An operation's posted G-code (in `wcs`, the frame of its tool orientation) as motion in part
    coordinates: its fed moves, as `compare.parse_gcode` reads them (rapids are not kept), mapped by
    `compare.to_pcs`."""
    with open(nc_file, encoding="utf-8", errors="replace") as f:
        runs = compare.parse_gcode(f.read())
    m = OperationMotion(name=name, setup=setup, tool=tool, axis=unit(wcs["z_axis"]), **allowances)
    for run in compare.to_pcs(runs, wcs):
        m.polylines.append(Polyline(run, np.zeros(len(run) - 1, dtype=bool)))
    return m


def unit(v: list[float]) -> np.ndarray:
    v = np.asarray(v, dtype=float)
    return v / np.linalg.norm(v)

