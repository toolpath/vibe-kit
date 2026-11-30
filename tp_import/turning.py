"""Translate a tp-rs CAM export's lathe setups and turning actions into Fusion's: a turning tool
per insert in its holder, a turning setup per op, and per action the turning operations Fusion
builds it with. None of it needs Fusion.

The export states turning in its frame's `(z, r)`: z along the axis from the frame's location,
r out from it. A lathe setup's WCS stands on that location, its Z along the axis away from the
chuck — +z for op1, which holds the −z end, and −z for op2 — and its X along the frame's radial,
so a z becomes WCS Z as itself in op1 and negated in op2.
"""

import math

from .operations import FusionOp, Unmapped, choice, from_wcs, lettered, mm, rpm, tool_guid

# Fusion's turning tool types, by what the insert is and how the holder carries it.
GENERAL, BORING, GROOVING, THREADING = (
    "turning general",
    "turning boring",
    "turning grooving",
    "turning threading",
)

# Holder dimensions the export leaves unstated, as Fusion's metric samples state them.
DEFAULT_OVERALL_LENGTH_MM = 125.0
DEFAULT_HEAD_LENGTH_MM = 32.0
DEFAULT_INSERT_SIZE_MM = 10.0
DEFAULT_INSERT_THICKNESS_MM = 4.0

COMPENSATION = {"TipTangent": "tip tangent", "Tip": "tip"}

# Where a drill on the lathe clears, retracts to and starts feeding, above the hole's mouth.
DRILL_CLEARANCE_MM = 10.0
DRILL_RETRACT_MM = 5.0
DRILL_FEED_MM = 2.0

# How far past the axis, or the hole it opens onto, tp-rs's part-off runs the blade's corner.
PART_OFF_OVERTRAVEL_MM = 0.5
# ModuleWorks' groove stepover, which it evens across the groove.
GROOVE_STEPOVER_MM = 1.0
# The flank ModuleWorks' threading infeeds along, from the radial.
THREAD_INFEED_DEG = 30.0


def axis_z(setup):
    """+1 where the setup's WCS Z runs along the turning frame's z (op1, the chuck at −z), else
    −1."""
    return 1.0 if setup["chuck"] == "MinusZ" else -1.0


def wcs(turning, setup):
    """The lathe setup's WCS, in part mm: on the frame's location, Z along the axis away from
    the chuck, X along the frame's radial."""
    frame = turning["frame"]
    s = axis_z(setup)
    return {
        "origin": frame["location"],
        "z_axis": [s * c for c in frame["direction"]],
        "x_axis": frame["radial"],
    }


def place(turning, z, r=0.0):
    """The point at `(z, r)` of the turning frame, in part mm."""
    frame = turning["frame"]
    return [
        o + z * d + r * q
        for o, d, q in zip(frame["location"], frame["direction"], frame["radial"])
    ]


def stock_cylinder(job):
    """The initial stock as the cylinder round its outline in the turning frame:
    `(z_min, z_max, radius)`."""
    points = [p for loop in job["initial_stock"]["outline"] for p in loop]
    return (
        min(p[0] for p in points),
        max(p[0] for p in points),
        max(p[1] for p in points),
    )


def chuck_front(setup):
    """The z where the jaws' front face stands: the grip's end toward the part."""
    grip = setup["grip"]
    return grip["z_max"] if setup["chuck"] == "MinusZ" else grip["z_min"]


# --- tools ------------------------------------------------------------------------------


def fusion_tool(tool_id, entry, number):
    """The Fusion turning tool JSON (`adsk.cam.Tool.createFromJson`) for an export's insert in
    its holder, in mm."""
    insert, holder, mounting = entry["insert"], entry["holder"], entry["mounting"]
    shank = holder["shank"]
    round_shank = shank["kind"] == "Round"
    height = shank["diameter"] if round_shank else shank["height"]
    width = shank["diameter"] if round_shank else shank["width"]
    along_axis = round_shank or abs(mounting["angle_deg"] % 180 - 90) < 45
    style = holder.get("style")
    geometry = {
        "EPSR": 0,
        "LH": 0,
        "OAL": DEFAULT_INSERT_SIZE_MM,
        "RA": 0,
        "RE": insert.get("corner_radius", 0.0),
        "S": insert.get("thickness", DEFAULT_INSERT_THICKNESS_MM),
        "SCTY": "T",
        "TC": "M",
        "INSD": insert.get("inscribed_circle", DEFAULT_INSERT_SIZE_MM),
        "tool_grooveWidth": 0,
        "tool_insertWidth": 0,
        "tool_internalThread": False,
    }
    kind = insert["kind"]
    if kind == "General":
        tool_type = BORING if along_axis else GENERAL
        geometry.update(
            {
                "SC": insert["shape"],
                "SIZE_SPECIFICATION_MODE": "IC",
                "RA": insert["clearance_deg"],
            }
        )
        if along_axis:
            holder_style = f"boring bar {(style or 'l').lower()}"
        else:
            holder_style = style or "L"
    elif kind == "Grooving":
        tool_type = GROOVING
        full_radius = 2 * insert["corner_radius"] >= insert["width"] - 1e-9
        geometry.update(
            {
                "SC": "groove round" if full_radius else "groove square",
                "tool_grooveWidth": insert["width"],
                "tool_insertWidth": insert["width"],
            }
        )
        holder_style = "groove internal" if along_axis else "groove external"
    elif kind == "Threading":
        tool_type = THREADING
        geometry.update(
            {
                "SC": "thread iso triple",
                "RE": 0,
                "TP": insert["pitch_max"],
                "TPN": insert["pitch_min"],
                "TPX": insert["pitch_max"],
                "thread-profile-angle": insert["profile_deg"],
                "thread-tip-radius": insert["tip_radius"],
                "thread-tip-type": "round",
                "tool_internalThread": insert["is_internal"],
            }
        )
        holder_style = "thread straight"
    else:
        raise Unmapped(f"no Fusion turning tool for a {kind} insert")
    return {
        "type": tool_type,
        "unit": "millimeters",
        "description": entry["name"],
        "guid": tool_guid(tool_id),
        "product-id": entry.get("product_id", ""),
        "vendor": entry.get("vendor", ""),
        "BMC": "carbide",
        "geometry": geometry,
        "holder": {
            "CW": holder.get("functional_width", width),
            "H": height,
            "W": width,
            "HAND": {"Right": "R", "Left": "L", "Neutral": "N"}[holder["hand"]],
            "LH": DEFAULT_HEAD_LENGTH_MM,
            "MTP": "D",
            "OAL": holder.get("overall_length", DEFAULT_OVERALL_LENGTH_MM),
            "THSC": holder_style,
            "tool_endCutting": True,
            "tool_leadingAngle": 0,
            "tool_roundShank": round_shank,
            "tool_sideCutting": True,
            "tool_trailingAngle": 0,
        },
        "setup": {
            "HAND": True,
            "angle": mounting["angle_deg"],
            # A grooving tool refers to its insert's center in Fusion where tp-rs names its tip.
            "compensation": "insert center"
            if tool_type == GROOVING
            else COMPENSATION.get(mounting["compensation"], "tip tangent"),
            "tool_grooveCompOppositeEdge": False,
            "tool_shaftAxisAngle": 0,
        },
        # The number this import gives the tool: the export states none.
        "post-process": {"number": number},
    }


# --- operations ---------------------------------------------------------------------------


def translate(action, job, setup):
    """The Fusion operations for one turning action of `setup`, a lathe setup."""
    operation = action["operation"]
    t = TRANSLATORS.get(operation)
    if t is None:
        raise Unmapped(f"no Fusion translation for a {operation}")
    features = [job["turned_features"][tag] for tag in action["turned_features"]]
    if not features:
        raise Unmapped(f"a {operation} of no feature")
    ops = t(action, features, job, setup)
    for op in ops:
        # What the action runs at, under what the operation sets of its own: a thread's speed.
        op.parameters = {**feeds(action, job, op.strategy), **op.parameters}
        # Every piece of the stock it takes, one after the other, as tp-rs cuts them.
        op.optional["machineMultipleRegions"] = True
        # Where the strategy has a tailstock to use: whether it supports the part here.
        op.optional["useTailstock"] = action["is_supported"]
        # Not every strategy holds the spindle's ceiling: a drill does not.
        op.optional["tool_maximumSpindleSpeed"] = rpm(job["turning"]["max_spindle_rpm"])
        if "tolerance" in action:
            op.parameters["tolerance"] = mm(action["tolerance"])
    return ops


def feeds(action, job, strategy):
    """What the action runs at, as the operation's own tool parameters."""
    cutting = action["cutting"]
    params = {}
    if strategy == "drill":
        # A drill turns at its own spindle speed and feeds per minute.
        diameter = job["tools"][action["tool"]]["geometry"]["diameter"]
        speed = cutting.get("spindle_rpm")
        if speed is None:
            speed = cutting["surface_speed_m_per_min"] * 1000 / (math.pi * diameter)
        speed = min(speed, job["turning"]["max_spindle_rpm"])
        params["tool_spindleSpeed"] = rpm(speed)
        if "feed_per_rev" in cutting:
            params["tool_feedPlunge"] = {"expression": f"{cutting['feed_per_rev'] * speed:.6f} mmpm"}
        return params
    params["tool_useConstantSurfaceSpeed"] = cutting["constant_surface_speed"]
    if "surface_speed_m_per_min" in cutting:
        params["tool_surfaceSpeed"] = {
            "expression": f"{cutting['surface_speed_m_per_min']:.6f} m/min"
        }
    if "spindle_rpm" in cutting:
        params["tool_spindleSpeed"] = rpm(cutting["spindle_rpm"])
    if "feed_per_rev" in cutting:
        params["tool_useFeedPerRevolution"] = True
        for name in ("tool_feedCuttingRel", "tool_feedEntryRel", "tool_feedExitRel"):
            params[name] = mm(cutting["feed_per_rev"])
    return params


def z_range(features, setup):
    """The features' curves' extent along the setup's WCS Z: `(back, front)`."""
    s = axis_z(setup)
    zs = [s * p[0] for f in features for curve in f["curves"] for p in curve]
    return min(zs), max(zs)


def confine(features, setup):
    """Front and back heights holding an operation to its features' stretch of the axis."""
    back, front = z_range(features, setup)
    return {
        **from_wcs("frontHeight", front),
        **from_wcs("backHeight", back),
    }


def bore_limit(action, features, job, setup):
    """Inside, the bar turns no nearer the axis than the hole a drill of the setup opened for it
    before it — one that ran, over the same features — or else than the bore's narrowest, and
    clears halfway in from it. Fusion's defaults are the stock's inner
    diameter, and that less 10 mm, which on solid stock put both on the axis, and the bar
    crosses it retracting there. Its radius modes do not keep a value through generation, so
    both stand out from the stock's inner diameter instead. A clearance nearer the radius than
    the bar's retract trims its retracts."""
    narrowest = min(p[1] for f in features for curve in f["curves"] for p in curve)
    actions = setup.get("actions", [])
    before = actions[: actions.index(action)] if action in actions else []
    tags = set(action["turned_features"])
    drilled = [
        job["tools"][a["tool"]]["geometry"]["diameter"] / 2
        for a in before
        if a["operation"] == "Drill"
        and "failed" not in a
        and tags & set(a["turned_features"])
        and "geometry" in job["tools"][a["tool"]]
    ]
    r = min(drilled + [narrowest])
    return {
        "innerRadius_mode": choice("from stock id"),
        "innerRadius_offset": mm(r),
        "innerClearance_mode": choice("from stock id"),
        "innerClearance_offset": mm(r / 2),
    }


def is_inside(features):
    return all(f["type"].startswith("Id") or f["type"] == "AxialHole" for f in features)


def stock_to_leave(features, action, rough):
    """X (radial) and Z (axial) stock to leave: the features', the most any of them leaves, and
    a rough's allowance for its finish on top."""
    radial = max(f["radial_stock_to_leave"] for f in features)
    axial = max(f["axial_stock_to_leave"] for f in features)
    if rough:
        radial += action["rough_radial_stock_to_leave"]
        axial += action["rough_axial_stock_to_leave"]
    if radial == 0 and axial == 0:
        return {"useStockToLeave": False}
    return {
        "useStockToLeave": True,
        "xStockToLeave": mm(radial),
        "zStockToLeave": mm(axial),
    }


def each(action, features):
    """One operation's name per feature, lettered where there are several."""
    return lettered(action["name"], features)


def face(action, features, job, setup):
    """Each face faced to its z, leaving its axial stock to leave."""
    ops = []
    for name, feature in each(action, features):
        axial = feature["axial_stock_to_leave"]
        params = {
            **from_wcs("frontHeight", axis_z(setup) * feature["z"]),
            "useStockToLeave": bool(axial),
        }
        optional = {"verticalStockToLeave": mm(axial)} if axial else {}
        depth = action["cutting"].get("depth_of_cut")
        if depth:
            # tp-rs faces in layers its depth of cut deep, evened over the stock it faces, where
            # Fusion's face takes the stock in one pass.
            params["doMultiplePasses"] = True
            params["stepover"] = mm(depth)
        ops.append(FusionOp(name, "turning_face", params, optional=optional))
    return ops


def profile(strategy, rough):
    def translate(action, features, job, setup):
        inside = is_inside(features)
        params = {
            "turningMode": choice("inner" if inside else "outer"),
            **confine(features, setup),
            **stock_to_leave(features, action, rough),
        }
        after = bore_limit(action, features, job, setup) if inside else {}
        optional = {}
        depth = action["cutting"].get("depth_of_cut")
        if rough and depth:
            optional["depthOfCut"] = mm(depth)
        return [FusionOp(action["name"], strategy, params, optional=optional, after_selection=after)]

    return translate


def groove(action, features, job, setup):
    if any(f["type"] == "FaceGroove" for f in features):
        raise Unmapped("a face groove: Fusion's grooving turns along the axis")
    params = {
        "turningMode": choice("inner" if is_inside(features) else "outer"),
        **confine(features, setup),
        **stock_to_leave(features, action, rough=False),
        # tp-rs's plunges, evened a millimeter or less apart across the groove, and no cleanup
        # pass over the cusps between them.
        "useEvenDepthOfCut": True,
        "maximumGrooveStepover": mm(GROOVE_STEPOVER_MM),
        "cuspCleanupMethod": choice("noCleanup"),
    }
    return [FusionOp(action["name"], "turning_groove_roughing", params)]


def thread(action, features, job, setup):
    """Each thread cut along its stretch at its pitch, depth and hand."""
    ops = []
    for (name, feature), tag in zip(each(action, features), action["turned_features"]):
        hand = feature.get("thread", {}).get("handedness")
        params = {
            "turningMode": choice("inner" if is_inside([feature]) else "outer"),
            "threadDefinition": choice("manual"),
            "threadPitch": mm(feature["pitch"]),
            "threadDepth": mm(feature["depth"]),
            "threadingHand": choice("left" if hand == "Left" else "right"),
            **confine([feature], setup),
        }
        # One spindle speed over the whole thread, tp-rs's.
        speed = action.get("thread_spindle_rpm", {}).get(tag)
        if speed is not None:
            params["tool_useConstantSurfaceSpeed"] = False
            params["tool_spindleSpeed"] = rpm(speed)
        first = action["cutting"].get("depth_of_cut")
        if first:
            # tp-rs's infeed: equal-area passes, the first its depth of cut deep and the k-th
            # first·√k down, along the flank. Fusion's reduced infeed is that rule, set by how
            # many passes reach the depth.
            params["infeedMode"] = choice("reduced")
            params["numberOfStepdowns"] = max(1, round((feature["depth"] / first) ** 2))
            params["infeedAngle"] = {"expression": f"{THREAD_INFEED_DEG} deg"}
        ops.append(FusionOp(name, "turning_thread", params, thread_faces(action)))
    return ops


def thread_faces(action):
    """The thread's faces, from the action's sheet: an action of several threads holds them all
    in one sheet, which no one thread's operation can take."""
    step = action.get("sheets", {}).get("step")
    if step is None:
        return None
    if len(action["turned_features"]) > 1:
        raise Unmapped("several threads in one action: its sheet holds all their faces")
    return {"param": "threadFaces", "kind": "sheet_faces", "step": step}


def part_off(action, features, job, setup):
    """A stub of initial stock parted off beyond the face it leaves, at tp-rs's parting station:
    the blade's side toward the part there, which puts its center, Fusion's reference for a
    grooving tool, half its width further out."""
    [feature] = features
    width = job["tools"][action["tool"]]["insert"]["width"]
    # Beyond the face, away from the part: toward −z for a face cut from −z.
    away = -1.0 if feature["approach"] == "MinusZ" else 1.0
    center = action["parting_station"] + away * width / 2
    params = {
        **from_wcs("backHeight", axis_z(setup) * center),
        # Past the axis by tp-rs's overtravel, measured at the blade's corner, so no pip stays.
        "belowInnerRadiusDistance": mm(
            PART_OFF_OVERTRAVEL_MM + job["tools"][action["tool"]]["insert"].get("corner_radius", 0.0)
        ),
    }
    return [FusionOp(action["name"], "turning_part", params)]


def drill(action, features, job, setup):
    """A hole drilled on the axis from its mouth, along the setup's Z toward the chuck, its tip
    to tp-rs's deepest station for it."""
    _, front = z_range(features, setup)
    tips = action["drill_tips"].values()
    if not tips:
        raise Unmapped("a drill with no hole to drill")
    back = min(axis_z(setup) * tip for tip in tips)
    top = place(job["turning"], axis_z(setup) * front)
    params = {
        "holeMode": choice("selection-points"),
        "cycleType": choice("drilling"),
        # Above the mouth, each over the one below it, as Fusion requires.
        **from_wcs("clearanceHeight", front + DRILL_CLEARANCE_MM),
        **from_wcs("retractHeight", front + DRILL_RETRACT_MM),
        **from_wcs("feedHeight", front + DRILL_FEED_MM),
        **from_wcs("topHeight", front),
        **from_wcs("bottomHeight", back),
    }
    selection = {"param": "holePoints", "kind": "points", "points": [top]}
    return [FusionOp(action["name"], "drill", params, selection)]


TRANSLATORS = {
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
