#!/usr/bin/env python3
"""Compare Fusion's generated operations with the CAM export's own toolpaths.

    compare.py <export.tp.artifact>     (run with .venv/bin/python: needs numpy and scipy)

Posts every generated operation of the active Fusion document through the FANUC
post, maps the G-code back into part coordinates, and measures, per pass, how far
Fusion's fed moves stray from ours and ours from Fusion's (median and 95th
percentile, mm), beside the fed length of each. Only motion at or below the pass's
top counts, on both sides: G-code does not mark links, and above the top both feed
through air. Where Fusion splits a pass into several operations, ours is measured
against all of them together.
Assumes the export is the one materialized in Fusion's active document.
"""

import math
import os
import re
import sys
import tempfile

import numpy as np
from scipy.spatial import cKDTree

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import fusion  # noqa: E402
from tp_import import plan  # noqa: E402

# Points along a path are taken this far apart before measuring distances, mm.
SAMPLE_MM = 0.25
ARC_CHORD_MM = 0.01
# How far over a pass's top a move still counts as at it: the post rounds to three decimals.
TOP_TOL_MM = 0.01
# Drilling, spot, peck, chip-breaking, tapping and boring cycles.
CANNED_CYCLES = {73, 74, 76, 81, 82, 83, 84, 85, 86, 87, 88, 89}

POST = """
import adsk.cam, os, shutil
cam = adsk.cam.CAM.cast(app.activeDocument.products.itemByProductType("CAMProductType"))
# Querying the library caches the post where the legacy call below can read it. That call
# posts synchronously; posting an NCProgram from a job writes nothing.
lib = adsk.cam.CAMManager.get().libraryManager.postLibrary
q = lib.createQuery(adsk.cam.LibraryLocations.Fusion360LibraryLocation)
q.vendor = "Fanuc"
q.capability = adsk.cam.PostCapabilities.Milling
[p for p in q.execute() if p.description == "FANUC"]
post = os.path.join(
    os.environ["LOCALAPPDATA"], "Autodesk", "Autodesk Fusion 360", "CAM", "cache", "posts", "fanuc.cps"
)
out = os.path.join(session_root, "nc")
shutil.rmtree(out, ignore_errors=True)
os.makedirs(out)
rows = []
index = 0
for s in cam.setups:
    for op in s.operations:
        row = {"setup": s.name, "name": op.name, "strategy": op.strategy, "file": None}
        rows.append(row)
        if not op.hasToolpath:
            continue
        name = str(1000 + index)
        inp = adsk.cam.PostProcessInput.create(
            name, post, out, adsk.cam.PostOutputUnitOptions.MillimetersOutput
        )
        inp.isOpenInEditor = False
        try:
            cam.postProcess(op, inp)
            row["file"] = name + ".nc"
        except Exception as e:
            row["post_error"] = str(e)
        index += 1
result = rows
"""


# Per arc plane (G17, G18, G19): the two axes it turns in, ordered so their cross
# product is the plane's normal, and the center-offset word of each.
PLANES = {17: ((0, 1), "IJ"), 18: ((2, 0), "KI"), 19: ((1, 2), "JK")}


def parse_gcode(text):
    """Feed moves as polylines of WCS points; arcs linearized in their plane."""
    runs = []
    run = []
    pos = [0.0, 0.0, 0.0]
    modal = 0
    plane = 17
    cycle_r = cycle_z = 0.0
    for raw in text.splitlines():
        line = re.sub(r"\(.*?\)", "", raw).upper()
        words = {}
        gs = []
        for letter, number in re.findall(r"([A-Z])\s*(-?\d*\.?\d+)", line):
            if letter == "G":
                g = int(float(number))
                gs.append(g)
                if g in (0, 1, 2, 3):
                    modal = g
                elif g in PLANES:
                    plane = g
            else:
                words[letter] = float(number)
        cycle = next((g for g in gs if g in CANNED_CYCLES), None)
        if cycle is not None:
            modal = cycle
        elif 80 in gs:
            modal = 0
        # A tilted work plane's G68.2 states its origin, not a move; what follows G53.1 is in that plane.
        if not any(k in words for k in "XYZ") or 28 in gs or 53 in gs or 68 in gs:
            continue
        if modal in CANNED_CYCLES:
            # A cycle feeds from its R plane down to Z at each XY it is given.
            if "R" in words:
                cycle_r = words["R"]
            if "Z" in words:
                cycle_z = words["Z"]
            x, y = words.get("X", pos[0]), words.get("Y", pos[1])
            if len(run) > 1:
                runs.append(run)
            runs.append([[x, y, cycle_r], [x, y, cycle_z]])
            run = []
            pos = [x, y, cycle_r]
            continue
        target = [words.get("X", pos[0]), words.get("Y", pos[1]), words.get("Z", pos[2])]
        if modal == 0:
            if len(run) > 1:
                runs.append(run)
            run = []
        else:
            if not run:
                run = [pos[:]]
            if modal == 1:
                run.append(target)
            else:
                run.extend(arc(pos, target, words, plane, ccw=modal == 3))
        pos = target
    if len(run) > 1:
        runs.append(run)
    return runs


def arc(start, end, words, plane, ccw):
    """Points along an arc after `start`, through `end`; the axis off the plane moves linearly."""
    (a, b), offsets = PLANES[plane]
    w = 3 - a - b
    ca, cb = start[a] + words.get(offsets[0], 0.0), start[b] + words.get(offsets[1], 0.0)
    a0 = math.atan2(start[b] - cb, start[a] - ca)
    a1 = math.atan2(end[b] - cb, end[a] - ca)
    r = math.hypot(start[a] - ca, start[b] - cb)
    sweep = a1 - a0
    if ccw and sweep <= 1e-12:
        sweep += 2 * math.pi
    if not ccw and sweep >= -1e-12:
        sweep -= 2 * math.pi
    step = 2 * math.acos(max(-1.0, 1 - ARC_CHORD_MM / r)) if r > ARC_CHORD_MM else abs(sweep)
    n = max(2, math.ceil(abs(sweep) / max(step, 1e-6)))
    points = []
    for i in range(1, n + 1):
        t = i / n
        angle = a0 + sweep * t
        p = [0.0, 0.0, 0.0]
        p[a] = ca + r * math.cos(angle)
        p[b] = cb + r * math.sin(angle)
        p[w] = start[w] + (end[w] - start[w]) * t
        points.append(p)
    return points


def to_pcs(runs, wcs):
    o = np.array(wcs["origin"])
    x = np.array(wcs["x_axis"])
    z = np.array(wcs["z_axis"])
    m = np.stack([x, np.cross(z, x), z])
    return [np.asarray(r) @ m + o for r in runs]


def at_or_below(runs, wcs, top):
    """The stretches of `runs`, in part coordinates, at or below WCS height `top`, a move that
    crosses it cut where it does."""
    o = np.array(wcs["origin"])
    z = np.array(wcs["z_axis"])
    top += TOP_TOL_MM
    stretches = []
    for run in runs:
        r = np.asarray(run, dtype=float).reshape(-1, 3)
        over = (r - o) @ z - top
        stretch = []
        for a, b, over_a, over_b in zip(r[:-1], r[1:], over[:-1], over[1:]):
            if over_a > 0 and over_b > 0:
                continue
            crossing = a if over_a == over_b else a + (b - a) * over_a / (over_a - over_b)
            if not stretch:
                stretch = [a if over_a <= 0 else crossing]
            stretch.append(b if over_b <= 0 else crossing)
            if over_b > 0:
                stretches.append(stretch)
                stretch = []
        if stretch:
            stretches.append(stretch)
    return stretches


def ours_fed(op):
    """A pass's own fed motion, links included: Fusion's come through the post as fed moves like
    any other."""
    return [r["points"] for r in op["toolpath"] if not r["rapid"]]


def sample(runs):
    pts = []
    length = 0.0
    for r in runs:
        r = np.asarray(r, dtype=float)
        if len(r) == 0:
            continue
        for a, b in zip(r[:-1], r[1:]):
            d = np.linalg.norm(b - a)
            length += d
            n = max(1, math.ceil(d / SAMPLE_MM))
            pts.append(a + (b - a) * (np.arange(n)[:, None] / n))
        pts.append(r[-1:])
    return (np.concatenate(pts) if pts else np.zeros((0, 3))), length


def stray(a, b):
    """Median and 95th percentile of the distance from each point of a to b."""
    if len(a) == 0 or len(b) == 0:
        return None
    d, _ = cKDTree(b).query(a)
    return float(np.median(d)), float(np.percentile(d, 95))


def ours_column(row, length):
    """Our length for a row of a pass: on its first alone, since a pass Fusion splits among
    several operations is one length, not one for each of them."""
    return f"{length:.0f}" if row == 0 else ""


def fmt(s):
    return "-" if s is None else f"{s[0]:6.2f} {s[1]:6.2f}"


def main():
    fusion.require_settings()
    job = plan.Plan(sys.argv[1])
    if not job.is_calculated:
        sys.exit("this job was only planned: it holds no toolpaths to compare with")
    setups = job.setups()
    reply = fusion.run(POST, timeout_s=3600)
    if not reply["ok"]:
        sys.exit(reply["error"])
    rows = reply["result"]
    local = tempfile.mkdtemp(prefix="tp-compare-")
    print(
        f"{'pass':30} {'strategy':16} {'fed mm ours':>11} {'fusion':>8}   "
        f"{'fusion→ours p50 p95':>20}   {'ours→fusion p50 p95':>20}"
    )
    for setup in setups:
        print(setup["name"])
        for op in setup["passes"]:
            if "failed" in op:
                continue
            top = op["z_range"][1]
            ours_pts, ours_len = sample(at_or_below(ours_fed(op), op["frame"], top))
            matched = [
                r
                for r in rows
                if r["setup"] == setup["name"]
                and re.sub(r" \(\d+\)$", "", r["name"]).startswith(op["name"])
            ]
            if not matched:
                print(f"  {op['name']:28} {'-':16} {ours_len:11.0f}")
                continue
            # A pass Fusion splits (drill depths) is held against all of its operations at once.
            posted = []
            printed = 0
            for r in matched:
                if r.get("file") is None:
                    why = r.get("post_error", "no toolpath")[:40]
                    print(f"  {r['name']:28} {r['strategy']:16} {ours_column(printed, ours_len):>11} {why}")
                    printed += 1
                    continue
                path = os.path.join(local, r["file"])
                fusion.pull(f"nc/{r['file']}", path)
                runs = to_pcs(parse_gcode(open(path).read()), plan.posted_frame(op["frame"], setup["wcs"]))
                posted.append((r, *sample(at_or_below(runs, op["frame"], top))))
            if not posted:
                continue
            # A pass's imported tp-rs toolpath is held apart from the operations Fusion made.
            unions = {}
            for r, pts, _ in posted:
                unions.setdefault(r["strategy"] == "cldToolpath", []).append(pts)
            for r, fusion_pts, fusion_len in posted:
                union = np.concatenate(unions[r["strategy"] == "cldToolpath"])
                print(
                    f"  {r['name']:28} {r['strategy']:16} {ours_column(printed, ours_len):>11} {fusion_len:8.0f}   "
                    f"{fmt(stray(fusion_pts, ours_pts)):>20}   {fmt(stray(ours_pts, union)):>20}"
                )
                printed += 1


if __name__ == "__main__":
    try:
        main()
    except fusion.SessionError as e:
        sys.exit(str(e))
