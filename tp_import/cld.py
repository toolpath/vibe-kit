"""Write a pass's calculated toolpath as an Autodesk CLD file, which Fusion imports as a
protected operation that posts tp-rs's motion as it is.

Autodesk CLD is Fusion's undocumented text format for cutter location data
(`CAM.importManager`, "not officially supported"); what is written here is what Fusion's
own export writes. Its moves are in the setup's WCS, in mm. Fusion's import reads the motion
and ignores the feed and spindle lines, so `feed_parameters` gives what to set on the operation
after import instead.
"""

from .plan import cross, has_own_frame

# The CLD movement a fed run of each tp-rs section kind posts as.
MOVEMENTS = {
    "Approach": "PLUNGE",
    "LeadIn": "LEAD_IN",
    "Cutting": "CUTTING",
    "LeadOut": "LEAD_OUT",
    "ConnectionNotClearanceArea": "LINK_TRANSITION",
    "ConnectionClearanceArea": "LINK_TRANSITION",
    "Retract": "LINK_TRANSITION",
}
# The Fusion feed parameter each movement posts with.
FEED_PARAMETERS = {
    "PLUNGE": "tool_feedPlunge",
    "LEAD_IN": "tool_feedEntry",
    "CUTTING": "tool_feedCutting",
    "LEAD_OUT": "tool_feedExit",
    "LINK_TRANSITION": "tool_feedTransition",
}
# Tool kinds whose Fusion tool enables only the plunge feed: any other movement would post at
# a disabled parameter's zero feed, so every fed run posts as a plunge.
PLUNGE_ONLY_TOOL_KINDS = {"DrillBit"}
# Tool kinds whose motion CLD cannot carry: a tap reverses the spindle at the hole's bottom,
# in a tapping cycle a post writes, and runs back out against a stripped thread without one.
UNCARRIED_TOOL_KINDS = {"CuttingTap", "FormingTap"}
# Feeds within a movement closer than this count as one, mm/min.
FEED_TOL_MM_PER_MIN = 0.5


def refusal(p, wcs):
    """Why a pass's toolpath must not be imported as CLD into a setup in `wcs`, or `None` where it
    may. A pass in a frame of its own (`has_own_frame`, as a 3+2 setup's tilted passes are) is
    refused: Fusion's import of it was never seen to place it."""
    if p["tool_kind"] in UNCARRIED_TOOL_KINDS:
        return f"a {p['tool_kind']} needs a tapping cycle, which CLD motion cannot carry"
    if has_own_frame(p, wcs):
        return "CLD import is not available for a pass with a tool orientation"
    return None


def movement(run, tool_kind):
    if run["rapid"]:
        return "RAPID"
    return "PLUNGE" if tool_kind in PLUNGE_ONLY_TOOL_KINDS else MOVEMENTS[run["kind"]]


def feeds(p):
    """Each fed movement's feed in a pass: the fastest of its runs, since a movement posts with
    one. Returns the feeds and the movements whose runs disagreed."""
    seen = {}
    for r in p["toolpath"]:
        if not r["rapid"]:
            rates = seen.setdefault(movement(r, p["tool_kind"]), [])
            rates += [r["feed_rate"], r["slowest_feed_rate"]]
    rates = {m: max(f) for m, f in seen.items()}
    varied = sorted(m for m, f in seen.items() if max(f) - min(f) > FEED_TOL_MM_PER_MIN)
    return rates, varied


def feed_parameters(p):
    """The Fusion parameter expressions that give the imported operation the pass's spindle
    and feeds. A movement the pass lacks takes the cutting feed."""
    rates, _ = feeds(p)
    cutting = rates.get("CUTTING", p["feeds"]["cutting_feed_rate"])
    params = {
        "tool_spindleSpeed": f"{p['feeds']['spindle_rpm']} rpm",
        # The ramp turns at the cutting speed, as tp-rs's does.
        "tool_rampSpindleSpeed": f"{p['feeds']['spindle_rpm']} rpm",
    }
    for m, name in FEED_PARAMETERS.items():
        params[name] = f"{rates.get(m, cutting)} mm/min"
    return params


def to_wcs(wcs):
    """The map from part coordinates into the WCS. Plain Python: Fusion's has no numpy."""
    o, x, z = wcs["origin"], wcs["x_axis"], wcs["z_axis"]
    y = cross(z, x)

    def apply(p):
        d = [p[i] - o[i] for i in range(3)]
        return [sum(a[i] * d[i] for i in range(3)) for a in (x, y, z)]

    return apply


def write(name, p, wcs):
    """The CLD text for a pass's toolpath, as one operation named `name`.

    The tool line only describes the cutter; the importer gives the operation its mapped Fusion
    tool afterwards.
    """
    o, x, z = wcs["origin"], wcs["x_axis"], wcs["z_axis"]
    apply = to_wcs(wcs)
    lines = [
        "FILE TYPE=AutodeskCLD, VERSION=1.0",
        "OPERATION BEGIN",
        f'OPERATION NAME="{name}", TYPE="tp-rs", ID=1',
        # A quote ends the field, and inch tools are named in them: 1" becomes 1''.
        f'TOOL DESCRIPTION="{p["tool_name"].replace(chr(34), chr(39) * 2)}", TYPE="{p["tool_kind"]}", NUMBER=1',
        "COOLANT OFF",
        f"WORKPLANE X_AXIS({fmt(x)}) Z_AXIS({fmt(z)}) ORIGIN({fmt(o)})",
    ]
    for i, r in enumerate(p["toolpath"]):
        pts = [apply(q) for q in r["points"]]
        lines.append(f"MOVEMENT {movement(r, p['tool_kind'])}")
        # A run starts where the one before it ends; only the first run states where it leaves.
        for q in pts if i == 0 else pts[1:]:
            lines.append(f"LINE TO({fmt(q)})")
    lines.append("OPERATION END")
    return "\n".join(lines) + "\n"


def fmt(v):
    return ",".join(f"{c:.6f}" for c in v)
