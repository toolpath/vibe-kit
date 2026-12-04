"""Read a tp-rs CAM export (the `cam_export` artifact, format 2) into the passes the translators
take.

The export states each pass by its plan (see tp-rs `crates/machining/ACTION_PLAN.md`): its spec's
statement (intent, features, tool, stocks to leave), the heights and feeds the plan decided, and
a `tactic` that says what the pass machines in curves, levels and axes. A pass is translated
from its tactic alone: no ModuleWorks parameters, no meshes, and of a sheet's faces only the
levels of a floor pass's flats, which nothing else states. The toolpath tp-rs calculated is read
beside it for the preview, the CLD import and the comparison, never for a translation. Points are
part coordinates, mm; heights are z in the setup's WCS, each also stated from the part, the
initial stock or a feature it is measured from (`references`).

A job tp-rs only planned (`milling.is_calculated` false) translates the same way and has no toolpath
to read beside it. Nothing checked its passes: its absence of `failed` says only that they could be
planned, and its heights read high where a simulated stock would have told it otherwise.

No Fusion here: this runs anywhere, which is what `devtools/translate.py` relies on.
"""

import json
import math
import re
import struct
import zipfile

# The ramp angle a pass that states none takes: ModuleWorks' default.
DEFAULT_RAMP_DEG = 2.0
# Heights closer than this are one level, mm; also the slack a level's stepdown gets.
LEVEL_TOL_MM = 0.001
# What a job tp-rs only planned says at its head, for lack of a verdict on each pass.
NOT_CALCULATED = (
    "tp-rs planned this job's milling and calculated none of it, so no pass is checked for shaft "
    "or holder contact or for reach, and heights read high where it could not know what was cut. "
    "Generate and simulate before trusting it."
)


class Plan:
    """An opened export: its job and its entries."""

    def __init__(self, path):
        self.zip = zipfile.ZipFile(path)
        manifest = json.loads(self.zip.read("manifest.json"))
        if manifest["artifact"] != "cam_export" or manifest["format_version"] != 2:
            raise ValueError(f"not a cam_export of format 2: {manifest}")
        self.job = json.loads(self.zip.read("job.json"))

    @property
    def is_calculated(self):
        """Whether a run calculated the job's milling passes. An export from before the key was
        stated always was."""
        return self.job.get("milling", {}).get("is_calculated", True)

    def entry(self, name):
        return self.zip.read(name)

    def columns(self, sidecar):
        """A sidecar's columns by name, each a list of `width`-tuples."""
        data = self.zip.read(sidecar["file"])
        out = {}
        offset = 0
        for column in sidecar["columns"]:
            code, size = {"f64": ("d", 8), "u32": ("I", 4)}[column["type"]]
            count, width = column["count"], column["width"]
            values = struct.unpack_from(f"<{count * width}{code}", data, offset)
            out[column["name"]] = [values[i : i + width] for i in range(0, len(values), width)]
            offset += size * count * width
        return out

    def toolpath(self, toolpath):
        """The calculated motion in runs, as the preview, the CLD import and the comparison read
        it: each section split where its moves change between rapid and fed."""
        if toolpath is None:
            return []
        columns = self.columns(toolpath)
        points, feed_rates, rapid = columns["points"], columns["feed_rate"], columns["rapid"]
        runs = []
        for s in toolpath["sections"]:
            start, end = s["points"]
            # A section's first point repeats the last before it: no move arrives at it. A run
            # starts at the point its first move leaves.
            first = start
            for i in range(start + 1, end):
                if i + 1 < end and rapid[i + 1][0] == rapid[i][0]:
                    continue
                moves = range(first + 1, i + 1)
                runs.append(
                    {
                        "kind": s["kind"],
                        "rapid": bool(rapid[i][0]),
                        "feed_rate": max(feed_rates[m][0] for m in moves),
                        "slowest_feed_rate": min(feed_rates[m][0] for m in moves),
                        "points": [list(q) for q in points[first : i + 1]],
                    }
                )
                first = i
        return runs

    def initial_stock_bounds(self):
        bounds = self.job["initial_stock"]["bounds"]
        return bounds["min"], bounds["max"]

    def setups(self):
        """Every milling setup, its passes read, numbered within it. A lathe setup, which a
        turned part's export holds before its milling ones, is left out with its actions: the
        translators build milling operations alone."""
        return self.grouped(
            is_milling,
            lambda setup, number: {
                "name": f"{number} {direction_name(setup['direction'])}",
                "direction": setup["direction"],
                "wcs": setup["wcs"],
            },
            "passes",
            self.read_pass,
        )

    def lathe_setups(self):
        """Every lathe setup, a turned part's, which its export holds before its milling ones:
        the setup as the export states it, named for its op, with its actions in the order they
        run, each named within it."""
        return self.grouped(
            lambda setup: not is_milling(setup),
            lambda setup, number: dict(setup, name=f"Op{setup['op']} lathe"),
            "actions",
            lambda action, number: dict(action, name=f"{number} {action['operation']}"),
        )

    def grouped(self, keeps, setup_of, key, action_of):
        """The setups `keeps` keeps, each `setup_of(setup, number)` among them, with its actions
        under `key`, each `action_of(action, number)` within it, in the order they run."""
        out = {}
        for index, setup in enumerate(self.job["setups"]):
            if keeps(setup):
                out[index] = dict(setup_of(setup, len(out) + 1), **{key: []})
        for action in self.job["actions"]:
            setup = out.get(action["setup"])
            if setup is not None:
                setup[key].append(action_of(action, len(setup[key]) + 1))
        return list(out.values())

    def read_pass(self, pass_, number):
        tool = self.job["tools"][pass_["tool"]]
        p = {
            "name": f"{number} {pass_['intent']}",
            "intent": pass_["intent"],
            "tool": pass_["tool"],
            "tool_name": tool["name"],
            "tool_kind": tool["kind"],
            "tool_diameter": tool["geometry"]["diameter"],
            "tool_taper_deg": tool["geometry"].get("taper_deg"),
            "axial_stock_to_leave": pass_["axial_stock_to_leave"],
            "radial_stock_to_leave": pass_["radial_stock_to_leave"],
            # The kinds of feature it machines, each once: `Face`, `Pocket`, ...
            "feature_types": sorted({self.job["features"][key]["type"] for key in pass_["features"]}),
            "kind": None,
        }
        if "failed" in pass_:
            p["failed"] = pass_["failed"]
            # How far it got, where it was planned: read as any pass, to rebuild it anyway.
            if "tactic" not in pass_:
                # In a job nothing calculated, that is all a failure can be.
                if not self.is_calculated:
                    p["is_refused_plan"] = True
                return p
            p["is_planned"] = True
        heights = pass_["heights"]
        # The model's bottom and the top; the tip stops the axial stock to leave above the
        # bottom where there is a floor there. A tactic's geometry is the part's, never offset
        # by the stocks: the translators leave them.
        p["floor_stock"] = floor_stock(pass_)
        p["tip_stop"] = tip_stop(pass_)
        p["z_range"] = [heights["bottom"], heights["top"]]
        p["band"] = (heights["top"], p["tip_stop"])
        p["clearance"] = heights["clearance"]
        # Above the material, where the tool slows from rapid to feed.
        p["feed_distance"] = heights["feed_distance"]
        p["references"] = references(heights)
        # Absent where the pass checks neither.
        p["collision"] = pass_.get("collision")
        # `Climb`, or `Both` for a zigzag; absent for a hole cycle.
        p["cut_direction"] = pass_.get("cut_direction")
        # How it crosses the gaps between its cuts; absent for a rough and a hole cycle, which
        # link themselves.
        p["links"] = pass_.get("links")
        # How far its toolpath may stray as it is fitted to arcs; absent where it is left as cut.
        p["arc_fit_tolerance"] = pass_.get("arc_fit_tolerance")
        # The faces it machines, as a sheet of their own; absent for the whole part.
        p["sheets_step"] = pass_.get("sheets", {}).get("step")
        p["tolerance"] = pass_["tolerance"]
        feeds = pass_["feeds"]
        retract = feeds["retract"]
        p["feeds"] = {
            "spindle_rpm": feeds["spindle_rpm"],
            "cutting_feed_rate": feeds["cutting_feed_rate"],
            "ramp_feed_rate": feeds["plunge_feed_rate"],
            # None where the tool leaves the material at rapid.
            "retract_feed_rate": retract["feed_rate"] if retract["kind"] == "Feed" else None,
        }
        p["ramp_deg"] = DEFAULT_RAMP_DEG
        p["toolpath"] = self.toolpath(pass_.get("toolpath"))
        tactic = pass_["tactic"]
        family = tactic["family"]
        reader = READERS.get(family)
        if reader is None:
            p["unmapped_reason"] = f"no translation of a {family} tactic"
        else:
            wcs = self.job["setups"][pass_["setup"]]["wcs"]
            reader(p, tactic, wcs)
            if p["kind"] == "floor" and p["sheets_step"]:
                p["levels"] = floor_levels(self.entry(p["sheets_step"]).decode(), wcs, *p["z_range"])
        return p


def read_face(p, tactic, wcs):
    p["stepover"] = tactic["stepover"]
    top, bottom = p["band"]
    layers = tactic["layers"]
    # Equal layers down the band.
    p["stepdown"] = (top - bottom) / layers if layers > 1 else None
    # The region swept: the in-process stock's outlines at the face.
    p["face_outlines"] = [chain(curve, wcs) for curve in tactic["outlines"]]
    # Which way the passes run, from the setup's x towards its y, and how far past the outlines
    # the tool's center runs: at each end of a pass, and at the outermost passes across.
    p["face_passes"] = {k: tactic[k] for k in ("pass_angle_deg", "pass_extension", "side_extension")}
    p["kind"] = "facing"


def read_clear(p, tactic, wcs):
    p["stepover"] = tactic["stepover"]
    p["stepdown"] = tactic["stepdown"]
    ramp = tactic["ramp"]
    # Fractions of the tool's diameter. ModuleWorks enforces the minimum only where it is no
    # wider than the ramp; Fusion always enforces one, so it never gets one wider.
    d = p["tool_diameter"]
    p["ramp_deg"] = ramp["angle_deg"]
    p["ramp_diameters"] = (
        ramp["length_ratio"] * d,
        min(ramp["min_diameter_ratio"], ramp["length_ratio"]) * d,
    )
    # An adaptive's: the engagement it aims at, under the stepover, which is its most, and how
    # tightly it turns. Where it cuts conventional it feeds at a rate of its own, which Fusion,
    # cutting one way and reckoning its own feed there, has no field for.
    p["target_stepover"] = tactic.get("target_stepover")
    p["min_trochoid_radius"] = tactic.get("min_trochoid_radius")
    # The finer step it cuts each slope at again between its levels, the stock it leaves for
    # the finish rather than cut, and whether it cuts each flat at its own height.
    p["fine_step"] = tactic.get("fine_step")
    p["min_fine_step"] = tactic.get("min_fine_step")
    p["ignore_thinner_than"] = tactic.get("ignore_thinner_than")
    p["machines_flats"] = tactic.get("machines_flats")
    # A traditional rough's arcs leading its offsets out of their cuts.
    c = tactic.get("containment")
    p["containment"] = None if c is None else {"chains": [chain(curve, wcs) for curve in c["curves"]]}
    p["kind"] = "adaptive" if tactic["family"] == "AdaptiveRough" else "pocket_clearing"


def read_contour(p, tactic, wcs):
    """A wall, as the wall translator takes it: chains with the metal on their left, which it
    runs with the tool on their right. tp-rs winds its walls that way: a loop round metal
    counterclockwise, a pocket's clockwise, an open run as it runs."""
    p["levels"] = stepped_levels(*p["band"], tactic["stepdown"])
    p["drive_chains"] = [chain(curve, wcs) for curve in tactic["walls"]]
    # How far over a level it feeds back out where that is not its feed distance.
    p["feed_out_above"] = tactic.get("feed_out_above")
    # How far a corner rounder's axis stands off the walls; absent for a tool run its radius
    # off them.
    p["axis_offset"] = tactic.get("axis_offset")
    # A corner round's walls are its outer fillets' lower edges, which the form tool's tip runs
    # along with its flat bottom on the face below.
    p["kind"] = "corner_round" if p["tool_kind"] == "CornerRoundingMill" else "wall"


def read_bore(p, tactic, wcs):
    """Hole walls as the helix and hole wall translators take them: each hole's own circle, the
    tool on its left, inside, leaving the radial stock on it."""
    p["drive_chains"] = [oriented(chain(curve, wcs), True, wcs) for curve in tactic["walls"]]
    if tactic["is_helical"]:
        # tp-rs states the helix by its pitch; Fusion ramps by an angle, which the pitch makes
        # on the tightest tool-center circle: a tool's radius and the radial stock inside the
        # hole's wall.
        radii = [chain_radius(c) for c in p["drive_chains"]]
        if None in radii:
            p["unmapped_reason"] = "a helical bore whose wall is not a circle"
            return
        radius = min(radii)
        center = radius - p["tool_diameter"] / 2 - p["radial_stock_to_leave"]
        p["helix_pitch"] = tactic["stepdown"]
        # One level, the bottom: the helix ramps the whole band in one go.
        p["levels"] = [p["tip_stop"]]
        p["ramp_deg"] = math.degrees(math.atan2(tactic["stepdown"], 2 * math.pi * center))
        p["kind"] = "helix"
    else:
        p["levels"] = stepped_levels(*p["band"], tactic["stepdown"])
        p["kind"] = "hole_wall"


def read_slot(p, tactic, wcs):
    """A slot as the slot translator takes it: each slot's outline, whose center line the
    receiving system finds itself, and the levels down the band."""
    p["slot_outlines"] = [chain(curve, wcs) for curve in tactic["outlines"]]
    p["levels"] = stepped_levels(*p["band"], tactic["stepdown"])
    p["kind"] = "slot"


def read_chamfer(p, tactic, wcs):
    p["drive_chains"] = [chain(curve, wcs) for curve in tactic["edges"]]
    # How far below the edge the tip rides: the chamfer's width is the tool's to make.
    p["chamfer_axial_shift"] = tactic["axial_shift"]
    p["kind"] = "chamfer"


def read_drill_cycle(p, tactic, wcs):
    """A drill cycle's holes as the drill translator takes them: one line per hole from where it
    starts feeding to where the tip stops, how far above each start the tool travels between
    holes, and where it pecks, how deep each peck goes and how far above the bottom it left it
    re-enters at rapid."""
    p["hole_lines"] = hole_lines(p, tactic, wcs)
    p["hop"] = tactic["hop"]
    cycle = tactic["cycle"]
    peck = cycle.get("peck")
    p["peck_depth"] = peck["depth"] if peck else None
    # How the cycle leaves each hole: a spot and a drill at rapid, a countersink fed back out
    # of its seat, a tap reversed out at its pitch.
    p["cycle"] = cycle["kind"]
    p["kind"] = "tap" if cycle["kind"] == "Tap" else "drill"


def read_thread_mill(p, tactic, wcs):
    """A milled thread as the thread translator takes it: the hole lines and the hop, as a drill
    cycle's, and the thread the tool orbits to — the diameter it is cut from, how deep, at what
    pitch and hand, on which side, in how many radial cuts before the finishing one."""
    p["hole_lines"] = hole_lines(p, tactic, wcs)
    p["hop"] = tactic["hop"]
    p["thread"] = {
        k: tactic[k] for k in ("diameter", "height", "pitch", "handedness", "side", "radial_cuts")
    }
    p["kind"] = "thread_mill"


def hole_lines(p, tactic, wcs):
    """A hole cycle's lines from where each starts feeding to where its tip stops: tp-rs states
    each bottom where the tip would stop leaving no stock, so it stops the floor stock short of
    it along the setup's direction."""
    up = wcs["z_axis"]
    return [
        {"top": h["start"], "bottom": [b + p["floor_stock"] * u for b, u in zip(h["bottom"], up)]}
        for h in tactic["holes"]
    ]


def floor_stock(pass_):
    """The axial stock a pass leaves on its floors: the spec's, or none where the features run
    through and there is no floor for it to stand on."""
    return 0.0 if pass_["is_through"] else pass_["axial_stock_to_leave"]


def references(heights):
    """What tp-rs measures a pass's clearance plane, top and bottom from, by height: `{from, z,
    point}`, the part's, the initial stock's or the pass's features' top or bottom (`PartTop`,
    `StockBottom`, `FeatureTop`, ...) at WCS `z`, and for a feature's a point of its faces at that
    z, `None` for the others. Empty for an export from before tp-rs stated them."""
    return {
        name: {"from": r["from"], "z": heights[name] - r["offset"], "point": r.get("point")}
        for name, r in heights.get("relative", {}).items()
        if r is not None
    }


def tip_stop(pass_):
    """Where a pass's tip stops: the plan's bottom, which leaves no stock, raised by the floor
    stock. Fusion's 2D strategies take their bottom height as the tip's stop and leave no stock
    of their own there, and its clearing cuts its last level there; its other 3D ones take the
    bottom as a limit and offset the model by the stock to leave instead, so they are given the
    bottom as it is."""
    return pass_["heights"]["bottom"] + floor_stock(pass_)


def read_floor(p, tactic, wcs):
    """A floor as the floor translator takes it: its outline as the boundary, and heights from
    the floor up to the top of the window a level surface counts as floor in — the window,
    not a face selection, picks the level (as Fusion's flat is meant to be bounded)."""
    pattern = tactic["pattern"]
    if pattern["kind"] == "Annular":
        # Rings lapped once round, the tool inside each ring's outer edge as inside a hole's
        # wall, which it leaves the radial stock on.
        p["drive_chains"] = [
            oriented(chain(ring_curve(floor), wcs), True, wcs) for floor in pattern["floors"]
        ]
        p["levels"] = [p["tip_stop"]]
        p["stepover"] = tactic["stepover"]
        p["kind"] = "annular_floor"
        return
    c = pattern.get("containment")
    if c is not None:
        p["containment"] = {"chains": [chain(curve, wcs) for curve in c["curves"]]}
    else:
        # A sweep with no outline tp-rs could read: the floors' faces, the action's sheet, bound
        # Fusion's flat instead.
        step = p["sheets_step"]
        if not step:
            p["unmapped_reason"] = "a floor with neither an outline nor faces"
            return
        p["surfaces_step"] = step
    p["stepover"] = tactic["stepover"]
    p["kind"] = "floor"


def floor_levels(step, wcs, bottom, top):
    """The WCS heights of the flats facing up along the tool axis in a sheet's STEP text, within
    the window `bottom` to `top`, highest first: the floors a pass cuts, which its window alone
    does not tell from another feature's flats between them."""
    entities = {k: v.strip() for k, v in re.findall(r"#(\d+)\s*=\s*([^;]*);", step)}
    mm_per_unit = 1.0 if re.search(r"SI_UNIT\(\s*\.MILLI\.\s*,\s*\.METRE\.\s*\)", step) else 1000.0

    def numbers(entity):
        return [float(x) for x in re.search(r"\(([^()]*)\)\s*\)$", entities[entity]).group(1).split(",")]

    heights = []
    for entity in entities.values():
        face = re.fullmatch(r"ADVANCED_FACE\(.*,\s*#(\d+)\s*,\s*\.([TF])\.\s*\)", entity, re.S)
        plane = face and re.fullmatch(r"PLANE\(.*,\s*#(\d+)\s*\)", entities[face.group(1)], re.S)
        if not plane:
            continue
        location, axis = re.findall(r"#(\d+)", entities[plane.group(1)])[:2]
        facing = dot(numbers(axis), wcs["z_axis"]) * (1 if face.group(2) == "T" else -1)
        height = wcs_z(wcs, [x * mm_per_unit for x in numbers(location)])
        if facing > 1 - 1e-6 and bottom - LEVEL_TOL_MM <= height <= top + LEVEL_TOL_MM:
            heights.append(height)
    levels = []
    for height in sorted(heights, reverse=True):
        if not levels or levels[-1] - height > LEVEL_TOL_MM:
            levels.append(height)
    return levels


def ring_curve(floor):
    """An annular floor's outer edge as an export curve: a circle of two half arcs at its z."""
    (x, y), r = floor["center"], floor["outer_radius"]
    return {"vertexes": [[x + r, y, 1.0], [x - r, y, 1.0]], "is_closed": True, "z": floor["z"]}


def read_surface_finish(p, tactic, wcs):
    """A surface followed at a constant cusp, as the surface translator takes it: the export's
    entry holding the faces it machines as a sheet of their own (tp-rs ACTION_PLAN.md, B-rep or
    mesh), and the stepover."""
    if tactic["pattern"]["kind"] == "Spiral":
        read_spiral(p, tactic["pattern"]["cones"], wcs, tactic["stepover"])
        return
    step = p["sheets_step"]
    if not step:
        p["unmapped_reason"] = "a surface finish naming no faces"
        return
    p["surfaces_step"] = step
    p["stepover"] = tactic["stepover"]
    pattern = tactic["pattern"]
    # A scallop is held in by where the tool may stand while it touches the faces, the tool
    # inside (tp-rs#1663), or by the faces' silhouette at the tool's contact grown `margin` past
    # their edge.
    bound = pattern.get("bound") or {}
    p["containment"] = None
    if bound.get("kind") == "Containment":
        p["containment"] = {"chains": [chain(curve, wcs) for curve in bound["curves"]]}
    elif bound.get("kind") == "Silhouette":
        p["silhouette_margin"] = bound["margin"]
    # Passes laid on the faces from their own edges, morphing between a band's two where `morph`.
    p["geodesic"] = {"morphs": pattern["morphs"]} if pattern["kind"] == "Geodesic" else None
    p["kind"] = "surface"


def read_spiral(p, cones, wcs, stepover):
    """A spiral down each of the cones the tactic states, centered on its cone's axis at the
    cone's top, out to the cone's rim. The cones of one pass are one shape, so one rim radius
    serves them all."""
    if not cones:
        p["unmapped_reason"] = "a spiral naming no cones"
        return
    c = cones[0]
    run, rise = c["top_radius"] - c["bottom_radius"], c["top"] - c["bottom"]
    slant = math.hypot(run, rise)
    p["spiral"] = {
        "centers": [to_part(wcs, [*cone["center"], cone["top"]]) for cone in cones],
        "rim_radius": c["top_radius"],
        # Where the ball's center stands as it touches the cone at the pilot circle, the
        # spiral's inner end, which ModuleWorks closes its last lap at.
        "inner_radius": max(0.0, c["bottom_radius"] - p["tool_diameter"] / 2 * rise / slant),
    }
    # tp-rs steps down the slant; a planar spiral steps across, the slant's run of it.
    p["stepover"] = stepover * run / slant
    p["kind"] = "spiral"


def read_undercut(p, tactic, wcs):
    """A groove cut sideways under its overhang, as the undercut translator takes it: its back
    walls, with the metal on their left, which the cutter runs with its disc on their right,
    and the levels its tip stands at, from the floor up."""
    if not tactic.get("walls"):
        p["unmapped_reason"] = "an undercut naming no walls"
        return
    p["drive_chains"] = [chain(curve, wcs) for curve in tactic["walls"]]
    p["levels"] = sorted(tactic["levels"], reverse=True)
    p["kind"] = "undercut"


READERS = {
    "Floor": read_floor,
    "Face": read_face,
    "AdaptiveRough": read_clear,
    "TraditionalRough": read_clear,
    "Contour": read_contour,
    "Bore": read_bore,
    "Slot": read_slot,
    "Chamfer": read_chamfer,
    "DrillCycle": read_drill_cycle,
    "ThreadMill": read_thread_mill,
    "SurfaceFinish": read_surface_finish,
    "Undercut": read_undercut,
}

def segments(curve):
    """A curve's lines and arcs in order, in its setup's frame: `(start, end, None)`
    for a line, `(start, end, mid)` for an arc, `mid` its point halfway round. A curve is
    vertexes `[x, y, bulge]` at height `z`, the bulge `tan(sweep / 4)` of what leaves each,
    counterclockwise seen from the spindle where positive (tp-rs `tactic::Curve`)."""
    z = curve["z"]
    vs = curve["vertexes"]
    count = len(vs) if curve["is_closed"] else len(vs) - 1
    for i in range(max(count, 0)):
        (ax, ay, bulge), (bx, by, _) = vs[i], vs[(i + 1) % len(vs)]
        a, b = (ax, ay, z), (bx, by, z)
        if bulge == 0:
            yield a, b, None
            continue
        # Off the chord's midpoint by the sagitta, to the right of the chord where the arc
        # runs counterclockwise.
        dx, dy = bx - ax, by - ay
        sagitta = bulge / 2
        yield a, b, ((ax + bx) / 2 + sagitta * dy, (ay + by) / 2 - sagitta * dx, z)


# How far apart two WCS may turn their z and still be one tool axis, rad: float noise, far below
# anything a setup states.
SAME_AXIS_RAD = 1e-6


def same_axis(a, b):
    """Whether the unit directions `a` and `b` are one tool axis."""
    return dot(a, b) > 0 and math.hypot(*cross(a, b)) <= SAME_AXIS_RAD


def reframe(setup, wcs):
    """A milling setup (`Plan.setups`) as it reads in another WCS along the same tool axis, such
    as the user's own setup's: its passes' heights measured from the other origin, and a face's
    passes turned to the other x. Everything else a pass holds is in part coordinates already.
    A WCS along another axis is refused."""
    old = setup["wcs"]
    if not same_axis(old["z_axis"], wcs["z_axis"]):
        raise ValueError(f"the WCS z {wcs['z_axis']} is not the setup's tool axis {old['z_axis']}")
    rise = wcs_z(wcs, old["origin"])
    old_y = cross(old["z_axis"], old["x_axis"])
    turn_deg = math.degrees(math.atan2(dot(wcs["x_axis"], old_y), dot(wcs["x_axis"], old["x_axis"])))
    return dict(setup, wcs=wcs, passes=[reframe_pass(p, rise, turn_deg) for p in setup["passes"]])


def reframe_pass(p, rise, turn_deg):
    """A read pass with its WCS heights `rise` higher and its face passes `turn_deg` back: as it
    reads in a WCS whose origin stands `rise` lower and whose x is turned `turn_deg` on."""
    p = dict(p)
    for key in ("tip_stop", "clearance"):
        if p.get(key) is not None:
            p[key] += rise
    for key in ("z_range", "levels"):
        if key in p:
            p[key] = [z + rise for z in p[key]]
    if "band" in p:
        p["band"] = tuple(z + rise for z in p["band"])
    if "references" in p:
        p["references"] = {name: dict(r, z=r["z"] + rise) for name, r in p["references"].items()}
    if "face_passes" in p:
        angle = round(p["face_passes"]["pass_angle_deg"] - turn_deg, 9) % 360
        p["face_passes"] = dict(p["face_passes"], pass_angle_deg=angle)
    return p


def to_part(wcs, p):
    """A point in the setup's frame, in part coordinates."""
    x, z = wcs["x_axis"], wcs["z_axis"]
    y = cross(z, x)
    return [wcs["origin"][k] + p[0] * x[k] + p[1] * y[k] + p[2] * z[k] for k in range(3)]


def chain(curve, wcs):
    """An export curve as the translators' chain, in part coordinates: runs of lines as
    polylines, arcs by three points."""
    pieces = []
    for a, b, mid in segments(curve):
        a, b = to_part(wcs, a), to_part(wcs, b)
        if mid is not None:
            pieces.append({"arc": [a, to_part(wcs, mid), b]})
        elif pieces and "polyline" in pieces[-1]:
            pieces[-1]["polyline"].append(b)
        else:
            pieces.append({"polyline": [a, b]})
    return {"pieces": pieces, "closed": curve["is_closed"]}


def fitted(points, tolerance):
    """A polyline's points as fewer chain pieces within `tolerance` (mm) of it: from each point
    on, the longer of the runs one line or one arc takes, the arc by three of its points, and
    the line where they tie. An arc keeps within `tolerance` of the segments between its points
    as well as of the points, so a polygon's corners never pass for a circle's samples. Each
    piece starts and ends on a point of the polyline."""
    pieces = []
    i, last = 0, len(points) - 1
    while i < last:
        line = farthest(points, i, 1, lambda run: on_line(run, tolerance))
        arc = farthest(points, i, 2, lambda run: on_arc(run, tolerance))
        if arc is not None and arc > line:
            run = points[i : arc + 1]
            pieces.append({"arc": [run[0], run[len(run) // 2], run[-1]]})
            i = arc
        else:
            pieces.append({"polyline": [points[i], points[line]]})
            i = line
    return pieces


def farthest(points, i, least, fits):
    """The farthest index past `i`, at least `least` past it, whose run from `i` `fits`, or None
    where not even that one does: the run doubles while it fits, then the gap to the first run
    that did not is halved."""
    last = len(points) - 1
    good, step = None, least
    while i + step <= last and fits(points[i : i + step + 1]):
        good, step = i + step, 2 * step
    if good is None:
        return None
    bad = min(i + step, last + 1)
    while bad - good > 1:
        mid = (good + bad) // 2
        if fits(points[i : mid + 1]):
            good = mid
        else:
            bad = mid
    return good


def on_line(run, tolerance):
    """Whether `run` goes along the line from its first point to its last, each point within
    `tolerance` of it. Two points always do."""
    if len(run) == 2:
        return True
    a, b = run[0], run[-1]
    length = math.dist(a, b)
    if length <= tolerance:
        return False
    u = [(b[k] - a[k]) / length for k in range(3)]
    along = 0.0
    for p in run[1:-1]:
        v = [p[k] - a[k] for k in range(3)]
        t = dot(v, u)
        if t < along or t > length or math.dist(v, [t * c for c in u]) > tolerance:
            return False
        along = t
    return True


def on_arc(run, tolerance):
    """Whether `run` goes round the circle through its first, middle and last points, one way
    and less than a full turn, each point and the middle of each segment within `tolerance` of
    it."""
    circle = circumcircle(run[0], run[len(run) // 2], run[-1])
    if circle is None:
        return False
    center, r, normal = circle
    u = [(run[0][k] - center[k]) / r for k in range(3)]
    turned = 0.0
    for p, q in zip(run, run[1:]):
        v = [q[k] - center[k] for k in range(3)]
        if abs(dot(v, normal)) > tolerance or abs(math.dist(q, center) - r) > tolerance:
            return False
        half = math.dist(p, q) / 2
        if r - math.sqrt(max(r * r - half * half, 0.0)) > tolerance:
            return False
        angle = math.atan2(dot(cross(u, v), normal), dot(u, v)) % (2 * math.pi)
        if angle <= turned:
            return False
        turned = angle
    return True


def circumcircle(a, b, c):
    """The circle through three points: `(center, radius, normal)`, the normal turning `a` to
    `b` to `c` counterclockwise; None where they lie in a line."""
    ab = [b[k] - a[k] for k in range(3)]
    ac = [c[k] - a[k] for k in range(3)]
    n = cross(ab, ac)
    nn = dot(n, n)
    if nn <= 1e-24 * dot(ab, ab) * dot(ac, ac):
        return None
    u, w = cross(n, ab), cross(ac, n)
    center = [a[k] + (dot(ac, ac) * u[k] + dot(ab, ab) * w[k]) / (2 * nn) for k in range(3)]
    return center, math.dist(a, center), [x / math.sqrt(nn) for x in n]


def off_chord(arc):
    """How far an arc's middle point lies from its chord, the segment between its ends (mm)."""
    a, m, b = arc
    ab = [b[k] - a[k] for k in range(3)]
    am = [m[k] - a[k] for k in range(3)]
    length2 = dot(ab, ab)
    t = min(max(dot(am, ab) / length2, 0.0), 1.0) if length2 > 0 else 0.0
    return math.dist(m, [a[k] + t * ab[k] for k in range(3)])


def chain_radius(chain):
    """The radius of the circle a chain of arcs runs round: its first arc's circumradius.
    `None` for a chain with no arc, or whose arc's points lie in a line."""
    arc = next((q["arc"] for q in chain["pieces"] if "arc" in q), None)
    circle = circumcircle(*arc) if arc is not None else None
    return circle[1] if circle is not None else None


def stepped_levels(top, bottom, stepdown):
    """The levels a pass cuts at from `top` down to `bottom`: a stepdown apart from the top,
    the short remainder the last step, `top` itself never — tp-rs's rule, and ModuleWorks'
    (tp-rs `ACTION_PLAN.md`, Levels)."""
    if stepdown <= 0 or top <= bottom:
        return [bottom]
    levels = []
    z = top - stepdown
    while z > bottom + 1e-6:
        levels.append(z)
        z -= stepdown
    return levels + [bottom]


def oriented(chain, ccw, wcs):
    """`chain` turned counterclockwise seen from the spindle where `ccw`, clockwise where not;
    as it is where `ccw` is `None` or the chain is open."""
    if ccw is None or not chain["closed"] or (signed_area(chain, wcs) > 0) == ccw:
        return chain
    pieces = [
        {"polyline": q["polyline"][::-1]} if "polyline" in q else {"arc": q["arc"][::-1]}
        for q in reversed(chain["pieces"])
    ]
    return dict(chain, pieces=pieces)


def signed_area(chain, wcs):
    """Twice the area a closed chain encloses seen from the spindle, positive counterclockwise.
    An arc counts by its three points, which keeps the sign of any loop."""
    x = wcs["x_axis"]
    y = cross(wcs["z_axis"], x)
    points = [pt for q in chain["pieces"] for pt in q.get("polyline") or q["arc"]]
    plan = [(dot(pt, x), dot(pt, y)) for pt in points]
    return sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(plan, plan[1:] + plan[:1]))


def tool_numbers(job, fixed=None):
    """Each tool's number: the one `fixed` states for it, by tool id, as a shop's tool library
    numbers its tools, or else the next past the highest of those, from 1 where it states none,
    in the order the job first uses it, its actions in the order they run; a tool no action uses
    after them. tp-rs leaves numbering to the receiver."""
    numbers = dict(fixed or {})
    after = max(numbers.values(), default=0)
    for tool_id in tool_order(job):
        if tool_id not in numbers:
            after += 1
            numbers[tool_id] = after
    return numbers


def tool_order(job):
    """The job's tool ids in the order it first uses them, its actions in the order they run; a
    tool no action uses after them. Repeats are left in."""
    return [action["tool"] for action in job["actions"]] + list(job["tools"])


def library_numbers(job, library_tools):
    """Each tool's number (`tool_numbers`) where `library_tools`, by tool id, are a shop's tool
    library's Fusion JSON, and the library tools renumbered, `[{tool, was, now}]`. A library tool's
    `post-process.number` is its number when it is an int above 0 that no library tool before it,
    in `tool_order`, has; otherwise (0, missing, not an int, or taken) it is numbered as a tool
    the library does not number."""
    fixed, taken = {}, []
    for tool_id in dict.fromkeys(t for t in tool_order(job) if t in library_tools):
        number = (library_tools[tool_id].get("post-process") or {}).get("number")
        if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
            continue
        if number in fixed.values():
            taken.append((tool_id, number))
        else:
            fixed[tool_id] = number
    numbers = tool_numbers(job, fixed)
    return numbers, [{"tool": (job["tools"].get(t) or {}).get("name") or t, "was": was, "now": numbers[t]}
                     for t, was in taken]


def with_number(tool, number):
    """A copy of a library tool's Fusion JSON numbered `number`; `tool` is left as it is."""
    return {**tool, "post-process": {**(tool.get("post-process") or {}), "number": number}}


def is_milling(setup):
    """Whether an export's setup is a milling one, not a turning one."""
    return setup["process"] == "Milling"


# How far a hold's direction may stray from unit length, and two origins from one point, mm.
UNIT_TOL = 1e-6
ORIGIN_TOL_MM = 1e-6
# What marks a Fusion setup holding several tool orientations, after its direction.
HOLD_MARK = "3+2"


def check_holds(holds, setups, stated=False, cld=False):
    """Refuse `holds` that name what is not there, a setup twice, or a turning setup, or that come
    with the user's `stated` setups or with `cld` imports. A hold is `{setups, direction}`: the
    export setups (indices into the job's `setups`) one Fusion setup holds, and its Z, or None."""
    if not holds:
        return
    if stated:
        raise ValueError("holds cannot go into the setups you stated: import with one or the other")
    if cld:
        raise ValueError("holds take no imported toolpaths: import them with cld='off'")
    held = {}
    for k, hold in enumerate(holds):
        members = hold.get("setups") or []
        if not members:
            raise ValueError(f"hold {k} names no setups")
        for i in members:
            if isinstance(i, bool) or not isinstance(i, int) or not 0 <= i < len(setups):
                raise ValueError(f"hold {k} names setup {i!r}, and the export has setups 0 to {len(setups) - 1}")
            if i in held:
                raise ValueError(f"setup {i} is in hold {held[i]} and in hold {k}")
            if not is_milling(setups[i]):
                raise ValueError(f"hold {k} names setup {i}, a turning setup: a hold takes milling setups alone")
            held[i] = k
        d = hold.get("direction")
        if d is not None and (len(d) != 3 or abs(math.hypot(*d) - 1) > UNIT_TOL):
            raise ValueError(f"hold {k}'s direction {d} is not of unit length")


def hold_frame(hold, setups):
    """The WCS of a hold's Fusion setup: its Z the hold's direction, or its first setup's; its X
    that of a setup along that Z, or else the world axis least along it, made square to it; its
    origin its first setup's."""
    wcss = [setups[i]["wcs"] for i in hold["setups"]]
    z = hold.get("direction") or wcss[0]["z_axis"]
    along = next((w for w in wcss if same_axis(w["z_axis"], z)), None)
    if along is not None:
        return {"origin": wcss[0]["origin"], "x_axis": along["x_axis"], "z_axis": along["z_axis"]}
    k = min(range(3), key=lambda i: abs(z[i]))
    x = [(1.0 if i == k else 0.0) - z[k] * z[i] for i in range(3)]
    length = math.hypot(*x)
    return {"origin": wcss[0]["origin"], "x_axis": [c / length for c in x], "z_axis": list(z)}


def same_frame(a, b):
    """Whether the WCS `a` and `b` are one: one origin, Z and X."""
    return (
        same_axis(a["z_axis"], b["z_axis"])
        and same_axis(a["x_axis"], b["x_axis"])
        and math.dist(a["origin"], b["origin"]) <= ORIGIN_TOL_MM
    )


def fusion_setups(setups, holds):
    """The Fusion milling setups the job's `setups` go into with `holds` (`check_holds`), in the
    order of their first members: each `{members, hold, name, wcs, oriented}`, the export setups
    it holds in order, the index of their hold or None, and the members whose operations need a
    tool orientation of their own WCS. A setup no hold names, or a hold of one whose frame is its
    WCS, is a setup of its own as without holds: `name` and `wcs` None, its own."""
    first = {hold["setups"][0]: k for k, hold in enumerate(holds or [])}
    held = {i for hold in holds or [] for i in hold["setups"]}
    out = []
    for i, setup in enumerate(setups):
        if not is_milling(setup) or (i in held and i not in first):
            continue
        k = first.get(i)
        if k is None:
            out.append({"members": [i], "hold": None, "name": None, "wcs": None, "oriented": []})
            continue
        members = holds[k]["setups"]
        frame = hold_frame(holds[k], setups)
        oriented = [j for j in members if not same_frame(setups[j]["wcs"], frame)]
        if len(members) == 1 and not oriented:
            out.append({"members": members, "hold": k, "name": None, "wcs": None, "oriented": []})
            continue
        name = f"{len(out) + 1} {direction_name(frame['z_axis'])} {HOLD_MARK}"
        out.append({"members": members, "hold": k, "name": name, "wcs": frame, "oriented": oriented})
    return out


def direction_name(direction):
    # A true minus: this names setups shown in Fusion; the engine's CLI JSON uses ASCII (`engine/region_mesh.direction_name`).
    axes = "XYZ"
    for i, c in enumerate(direction):
        if abs(abs(c) - 1.0) < 1e-9:
            return ("+" if c > 0 else "−") + axes[i]
    return "[" + ", ".join(f"{c:.3f}" for c in direction) + "]"


def dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def cross(a, b):
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def wcs_z(wcs, p):
    """The WCS height of part point `p`."""
    o, z = wcs["origin"], wcs["z_axis"]
    return sum((pi - oi) * zi for pi, oi, zi in zip(p, o, z))


def failure_note(spec):
    """What a pass that failed in tp-rs says of itself, before its operations where it was planned
    far enough to make them, or in their place."""
    if spec.get("is_refused_plan"):
        return f"tp-rs could not plan {spec['name']}: {spec['failed']}"
    after = ", and the operations after this note are unchecked" if spec.get("is_planned") else ""
    return f"tp-rs did not calculate {spec['name']}{after}: {spec['failed']}"
