"""Command-line runner for the Toolpath Engine API, standard library only (Python 3.9+).

    python3 engine/toolpath.py analyze <step-file> [--name NAME]
    python3 engine/toolpath.py directions <part> [--add X Y Z ...] [--tilt DEG]
    python3 engine/toolpath.py plan <part> [--overrides FILE.json] [--plan-only]
    python3 engine/toolpath.py toolpaths <part> [RUN]
    python3 engine/toolpath.py spec <part> [RUN] [--feature SETUP R ...] [--skip R ...] [--exclusive SETUP R ...]
                                   [--add-setup X Y Z] [--unskip R ...] [--type TYPE] [--direction X Y Z]
    python3 engine/toolpath.py mesh <part>
    python3 engine/toolpath.py library <tool-library.json>
    python3 engine/toolpath.py summary <part> [RUN]
    python3 engine/toolpath.py diff <part> RUN_A RUN_B
    python3 engine/toolpath.py regions <part> [--near-area MM2] [--kind KIND] [--region N] [--at X Y Z]

Every command takes --out DIR (default ./out). Results go to <out>/<part>/ and, per plan,
<out>/<part>/run-N/. summary, diff and regions read those files and use no network. The key and
URL come from the environment; see api.py. Each command with a part appends its timing to
<out>/<part>/timings.jsonl (journal.py).
"""

from __future__ import annotations

import argparse
import collections
import itertools
import json
import math
import os
import re
import sys
import uuid
import zipfile
from typing import Any, List, Optional

if __name__ == "__main__":
    sys.dont_write_bytecode = True  # no __pycache__ in the kit, which may be a plugin's cache
import api  # noqa: E402
import journal  # noqa: E402
import region_mesh  # noqa: E402
from api import Json  # noqa: E402

DEFAULTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "defaults.json")


def read_json(path: str) -> Any:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path: str, value: Any) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(value, f, indent=2)
        f.write("\n")


def emit(value: Any) -> None:
    print(json.dumps(value, indent=2))


# --- Run folders -------------------------------------------------------------------------------


def runs(part_dir: str) -> List[int]:
    """The run numbers under a part's folder, ascending."""
    found = (re.fullmatch(r"run-(\d+)", n) for n in os.listdir(part_dir))
    return sorted(int(m.group(1)) for m in found if m)


def run_dir(part_dir: str, run: Optional[str]) -> str:
    """The folder of `run` ("run-3" or "3"), by default the latest."""
    if run is None:
        numbers = runs(part_dir)
        if not numbers:
            raise SystemExit(f"no runs in {part_dir}")
        run = str(numbers[-1])
    path = os.path.join(part_dir, run if run.startswith("run-") else f"run-{run}")
    if not os.path.isdir(path):
        raise SystemExit(f"no run folder {path}")
    return path


# --- Pure functions over saved JSON ------------------------------------------------------------


def tag(t: str) -> str:
    """A feature tag as the API writes it: lower-case hex without leading zeros (the CAM export
    zero-pads to 16 characters)."""
    return t.lower().lstrip("0") or "0"


direction = region_mesh.direction_name

# Before a load: a setup's actions of one intent and tool past this many, or a plan's past this
# many, make a Fusion import and its generation slow (one Fusion operation per action or more).
MANY_GROUP_ACTIONS = 8
MANY_PLAN_ACTIONS = 60
# How many (intent, tool) groups `actionGroups` lists per setup.
GROUPS_PER_SETUP = 8
# How many back-to-back actions with one tool `sameToolRuns` lists, at least.
SAME_TOOL_RUN = 8
# An issue feature's cause where no tool in the crib could cut it.
TOOLS_REFUSED = "ToolsRefused"


def action_groups(actions: List[Any], directions: Json, calculated: bool) -> List[Json]:
    """Per setup, its actions grouped by (intent, tool) with their count and, where calculated,
    seconds: largest first, every group."""
    groups: dict = {}
    for s, a in actions:
        g = groups.setdefault(s, {}).setdefault((a.get("intent"), a.get("toolName")), [0, 0.0])
        g[0] += 1
        g[1] += a.get("machiningTime") or 0
    return [
        {
            "setup": s,
            "direction": direction(directions.get(s)),
            "groups": [
                {"intent": intent, "tool": tool, "actions": n, **({"seconds": round(t, 1)} if calculated else {})}
                for (intent, tool), (n, t) in sorted(by_group.items(), key=lambda kv: (-kv[1][0], -kv[1][1]))
            ],
        }
        for s, by_group in groups.items()
    ]


def same_tool_runs(actions: List[Any]) -> List[Json]:
    """Per setup, each run of at least `SAME_TOOL_RUN` consecutive actions with one tool: its setup,
    tool, length and how many actions of each intent it holds. Facts only, in plan order."""
    out = []
    for (s, tool), run in itertools.groupby(actions, key=lambda sa: (sa[0], sa[1].get("toolName"))):
        intents = [a.get("intent") for _, a in run]
        if tool and len(intents) >= SAME_TOOL_RUN:
            out.append({"setup": s, "tool": tool, "actions": len(intents), "kinds": dict(collections.Counter(intents))})
    return out


def flags(groups: List[Json], action_count: int, issues: List[Json]) -> List[str]:
    """What to look at before loading a plan into Fusion, as sentences: groups and plans with many
    actions, and features no tool in the library could cut. Facts only: never an instruction to plan again."""
    slow = "loading makes at least one Fusion operation per action, so the import and generation will be slow."
    out = [
        f"Setup {s['setup'] + 1} ({s['direction']}) has {g['actions']} {g['intent']} actions with tool {g['tool']}: {slow}"
        for s in groups
        for g in s["groups"]
        if g["actions"] > MANY_GROUP_ACTIONS
    ]
    if action_count > MANY_PLAN_ACTIONS:
        out.append(f"The plan has {action_count} actions: {slow}")
    refused = [f for i in issues for f in i["features"] if f["cause"] == TOOLS_REFUSED]
    if refused:
        said = sorted({r for f in refused for r in f["rejections"]})
        names = sorted({f"{f['type'] or f['featureTag']} {f['direction']}" for f in refused})
        out.append(
            f"No tool in the library can cut {len(refused)} feature(s): {', '.join(names)} "
            f"({TOOLS_REFUSED}{': ' + ', '.join(said) if said else ''}). A plan-only run with fallbackTools: true "
            "would name the tools the Engine needs; offer it to the person."
        )
    return out


def setup_facts(setup: Json, planned: Json, calculated: bool) -> Json:
    """One setup in numbers: `setup` as machining-time.json (or, untimed, plan.json) gives it and
    `planned`, the plan's own setup, for what only the plan states: the setup's workholding and,
    on each action, the direction its tool machines from. A setup whose tool leaves its own
    direction lists its `tilts`, each direction in the order the setup first uses it with its
    actions and seconds, and its `reorientations`, the times one action's direction differs from
    the one before, empty actions (which cut nothing) passed over."""
    actions = setup.get("actions") or []
    own = direction(planned.get("direction"))
    axes = {a.get("idx"): a.get("direction") for a in planned.get("actions") or []}
    named = [direction(a.get("direction") or axes.get(a.get("idx"))) or own for a in actions]
    tilts: dict = {}
    for d, a in zip(named, actions):
        t = tilts.setdefault(d, [0, 0.0])
        t[0] += 1
        t[1] += a.get("machiningTime") or 0
    cutting = [d for d, a in zip(named, actions) if not a.get("empty")]
    seconds = lambda t: {"seconds": round(t, 1)} if calculated else {}  # noqa: E731
    return {
        "index": setup["idx"],
        "direction": own,
        **({"statedSetup": planned["statedSetup"]} if planned.get("statedSetup") is not None else {}),
        "actions": len(actions),
        **seconds(sum(a.get("machiningTime") or 0 for a in actions)),
        **{k: planned[k] for k in ("workholding", "viseGrip") if planned.get(k) is not None},
        **({"pinchPoints": planned["pinchPoints"]} if planned.get("pinchPoints") else {}),
        **({
            "tilts": [{"direction": d, "actions": n, **seconds(t)} for d, (n, t) in tilts.items()],
            "reorientations": sum(1 for a, b in zip(cutting, cutting[1:]) if a != b),
        } if set(tilts) - {own} else {}),
    }


def summarize(part: Json, plan: Json, machining: Optional[Json]) -> Json:
    """One run in numbers, from part.json, plan.json and machining-time.json. A run planned without
    toolpaths has no machining-time.json (`machining` None): its setups, actions, tools and issues
    are the plan's, and there are no times.

    Tool changes count each action, after the first, that uses a different tool from the one
    before it or starts a new setup. Untouched regions are the part's regions that no action's
    features cover."""
    calculated = machining is not None
    machining = machining or {"setups": plan.get("setups") or []}
    # The plan's own features too: those a plan spec stated by region, and what is left of a part
    # feature that lost regions to one.
    features = {tag(f["featureTag"]): f for f in [*(part.get("features") or []), *(plan.get("trimmedFeatures") or [])]}
    regions = {r["idx"]: r for r in part.get("regions") or []}
    planned = {s["idx"]: s for s in plan.get("setups") or []}
    directions = {i: s.get("direction") for i, s in planned.items()}
    actions = [(s["idx"], a) for s in machining.get("setups") or [] for a in s.get("actions") or []]

    unknown: set = set()
    covered: set = set()
    for _, a in actions:
        for t in a.get("featureTags") or []:
            f = features.get(tag(t))
            if f is None:
                unknown.add(tag(t))
            else:
                covered.update(f.get("regionIdxs") or [])

    changes = sum(
        1 for (sa, a), (sb, b) in zip(actions, actions[1:]) if sa != sb or a.get("toolName") != b.get("toolName")
    )
    tools: List[str] = []
    for _, a in actions:
        if a.get("toolName") and a["toolName"] not in tools:
            tools.append(a["toolName"])

    def feature(t: str) -> Json:
        f = features.get(tag(t)) or {}
        return {"featureTag": t, "type": f.get("featureType"), "direction": direction(f.get("machiningDirection"))}

    untouched = [
        {"idx": i, "shapeKind": r.get("shapeKind"), "area": round(r.get("area", 0), 1)}
        for i, r in sorted(regions.items())
        if i not in covered
    ]
    resolved = (machining.get("stock") or plan.get("stock") or {}).get("resolved") or {}
    lower, upper = resolved.get("lower"), resolved.get("upper")
    issues = [
        {
            "kind": i.get("kind"),
            "area": round(i.get("area") or 0, 1),
            "regionCount": i.get("regionCount"),
            **({"unattributedRegionCount": i["unattributedRegionCount"]} if i.get("unattributedRegionCount") else {}),
            "features": [
                dict(feature(f["featureTag"]), cause=f.get("cause"), rejections=f.get("rejections") or [],
                     **({"owed": f["owed"]} if f.get("owed") else {}))
                for f in i.get("features") or []
            ],
        }
        for i in plan.get("issues") or []
    ]
    groups = action_groups(actions, directions, calculated)
    action_count = machining.get("actionCount", len(actions))
    runs = same_tool_runs(actions)

    return {
        "toolpaths": "calculated" if calculated else "not calculated: no times yet (run `toolpaths <part>`)",
        "machiningSeconds": round(machining.get("totalMachiningTimeSeconds") or 0, 1) if calculated else None,
        "setupCount": machining.get("setupCount", len(directions)),
        "actionCount": action_count,
        "refusedCount": machining.get("refusedCount", 0),
        "setups": [setup_facts(s, planned.get(s["idx"]) or {}, calculated) for s in machining.get("setups") or []],
        "tools": tools,
        "toolChanges": changes,
        "issues": issues,
        "unmachined": [
            {
                "setup": s["idx"],
                "features": [
                    {"type": (features.get(tag(t)) or {}).get("featureType"), "regions": (features.get(tag(t)) or {}).get("regionIdxs")}
                    for t in s["unmachined"]
                ],
            }
            for s in plan.get("setups") or []
            if s.get("unmachined")
        ],
        "emptyActions": [
            {"setup": s, "idx": a.get("idx"), "intent": a.get("intent"), "tool": a.get("toolName")}
            for s, a in actions
            if a.get("empty")
        ],
        "untouchedRegions": {"regions": untouched, "totalArea": round(sum(r["area"] for r in untouched), 1)},
        "unknownFeatureTags": len(unknown),
        "stock": {a: round(upper[a] - lower[a], 3) for a in "xyz"} if lower and upper else None,
        "longestActions": [
            {"setup": s, "idx": a.get("idx"), "intent": a.get("intent"), "tool": a.get("toolName"), "seconds": round(a.get("machiningTime") or 0, 1)}
            for s, a in sorted(actions, key=lambda sa: -(sa[1].get("machiningTime") or 0))[:5]
        ] if calculated else [],
        "actionGroups": [
            dict(s, groups=s["groups"][:GROUPS_PER_SETUP], groupsNotListed=max(0, len(s["groups"]) - GROUPS_PER_SETUP))
            for s in groups
        ],
        "flags": flags(groups, action_count, issues),
        **({"sameToolRuns": runs} if runs else {}),
    }


def changed(a: Any, b: Any) -> Optional[Json]:
    return None if a == b else {"old": a, "new": b}


def diff(request_a: Json, request_b: Json, a: Json, b: Json) -> Json:
    """What changed between two runs: the request bodies' top-level keys, and their summaries."""
    tools_a, tools_b = set(a["tools"]), set(b["tools"])
    out = {
        "request": {k: changed(request_a.get(k), request_b.get(k)) for k in {**request_a, **request_b} if request_a.get(k) != request_b.get(k)},
        "machiningSeconds": changed(a["machiningSeconds"], b["machiningSeconds"]),
        "setups": changed([s["direction"] for s in a["setups"]], [s["direction"] for s in b["setups"]]),
        "actionCount": changed(a["actionCount"], b["actionCount"]),
        "tools": {"added": sorted(tools_b - tools_a), "removed": sorted(tools_a - tools_b)} if tools_a != tools_b else None,
        "toolChanges": changed(a["toolChanges"], b["toolChanges"]),
        "issues": changed(a["issues"], b["issues"]),
        "unmachined": changed(a["unmachined"], b["unmachined"]),
        "untouchedArea": changed(a["untouchedRegions"]["totalArea"], b["untouchedRegions"]["totalArea"]),
    }
    if out["machiningSeconds"] and None not in (a["machiningSeconds"], b["machiningSeconds"]):
        out["machiningSeconds"]["delta"] = round(b["machiningSeconds"] - a["machiningSeconds"], 1)
    return {k: v for k, v in out.items() if v}


def regions(
    part: Json,
    kind: Optional[str] = None,
    near_area: Optional[float] = None,
    region: Optional[int] = None,
    where: Optional[dict] = None,
    at: Optional[List[float]] = None,
) -> List[Json]:
    """With `region`, every feature on that region; else the regions of `kind`, by closeness to
    `near_area` (top 10) when it is given. `where` (`region_mesh.geometries`) adds each region's
    centroid, normal and box, and with it `at`, a face's centroid, lists the 5 regions whose
    centroids lie nearest."""
    if region is not None:
        return [
            {k: f.get(k) for k in ("featureTag", "featureType", "machiningDirection", "regionIdxs")}
            for f in part.get("features") or []
            if region in (f.get("regionIdxs") or [])
        ]
    found = [
        {"idx": r["idx"], "shapeKind": r.get("shapeKind"), "area": round(r.get("area", 0), 3)}
        for r in part.get("regions") or []
        if kind is None or (r.get("shapeKind") or "").lower() == kind.lower()
    ]
    if where is not None:
        found = [{**r, **where.get(r["idx"], {})} for r in found]
    if near_area is not None:
        found = sorted(found, key=lambda r: abs(r["area"] - near_area))[:10]
    if at is not None:
        placed = [dict(r, distance=round(math.dist(at, r["centroid"]), 3)) for r in found if r.get("centroid")]
        found = sorted(placed, key=lambda r: r["distance"])[:5]
    return found


def region_geometries(part_dir: str, part: Json) -> Optional[dict]:
    """Where each region lies, from the part's saved mesh.stl; None before `mesh` has saved one."""
    path = os.path.join(part_dir, "mesh.stl")
    return region_mesh.geometries(part, region_mesh.read_stl(path)) if os.path.exists(path) else None


def load_summary(part_dir: str, run: str) -> Json:
    path = run_dir(part_dir, run)
    if not os.path.exists(os.path.join(path, "plan.json")):
        raise SystemExit(f"{path} has no plan.json (did the job fail?)")
    times = os.path.join(path, "machining-time.json")
    return summarize(
        read_json(os.path.join(part_dir, "part.json")),
        read_json(os.path.join(path, "plan.json")),
        read_json(times) if os.path.exists(times) else None,
    )


# --- Restating a plan --------------------------------------------------------------------------

# What a request states about the plan itself: a plan spec replaces the other two, which the API
# refuses beside it.
PLAN_STATEMENTS = ("planSpec", "setupPlan", "doneRegions")


def spec_outline(spec: Json) -> Json:
    """A plan's spec in a few lines: its setups, numbered from 1 as a person counts them, each
    with its direction and features (and the direction a feature is machined from where it is
    stated), and the regions it skips."""
    return {
        "preparationId": spec.get("preparationId"),
        "skippedRegions": spec.get("skippedRegions") or [],
        "setups": [
            {"setup": i + 1, "direction": direction(s.get("direction")), "exclusiveRegions": s.get("exclusiveRegions") or [],
             "features": [f"{f.get('featureType') or 'custom'} {regions_text(f['regions'])}"
                          + (f" from {direction(f['direction'])}" if f.get("direction") else "")
                          for f in s.get("features") or []]}
            for i, s in enumerate(spec.get("setups") or [])
        ],
    }


def restate(
    spec: Json,
    features: Optional[List[tuple]] = None,
    skip: Optional[List[int]] = None,
    unskip: Optional[List[int]] = None,
    exclusive: Optional[List[tuple]] = None,
    add_setups: Optional[List[Json]] = None,
    tool_direction: Optional[Json] = None,
) -> tuple:
    """A plan's completed spec edited, as the quoting planner edits one, and what changed in words.

    `add_setups` appends setups in those directions. `features` are `(setup, regions, type)`: one
    feature of exactly those regions that the setup must machine, the setup numbered from 1, or
    "auto" for the setup that already machines most of them; `type` None reads the regions as the
    narrowest type they make; `tool_direction`, where given, is the direction each of them is
    machined from, which the setup's machine must tilt to. `skip` regions no setup machines;
    `unskip` takes regions back off that list. `exclusive` are `(setup, regions)` no other setup
    may machine. All else in the spec, a feature's direction and a setup's own settings among it,
    is kept as it is.

    A region is stated once, so a stated feature that holds a region a new feature or `skip`
    takes is no longer stated. Its other regions are not restated either: what is left of a
    feature is the planner's to read (it plans the part's own feature "as what is left of it",
    and the plan lists it under `trimmedFeatures`), and stated here as bare regions the remainder
    is refused where it "reads as no feature"."""
    spec = json.loads(json.dumps(spec))
    setups = spec.setdefault("setups", [])
    notes: List[str] = []

    def take(regions: List[int], keep: Optional[Json] = None) -> None:
        gone = set(regions)
        for i, setup in enumerate(setups):
            kept = []
            for f in setup.get("features") or []:
                if f is keep or not gone & set(f["regions"]):
                    kept.append(f)
                    continue
                left = [r for r in f["regions"] if r not in gone]
                was = f"{f.get('featureType') or 'custom'} {regions_text(f['regions'])} in setup {i + 1}"
                notes.append(f"{was} is no longer stated" + (
                    f": the planner reads what is left of it ({len(left)} regions)" if left else ""))
            setup["features"] = kept

    def setup_at(ref: Any, regions: List[int]) -> int:
        if ref == "auto":
            held = [len(set(regions) & {r for f in s.get("features") or [] for r in f["regions"]}) for s in setups]
            if not setups or max(held) == 0:
                raise SystemExit("no setup machines any of those regions: name the setup")
            return held.index(max(held))
        index = int(ref) - 1
        if not 0 <= index < len(setups):
            raise SystemExit(f"there is no setup {ref}: the plan has {len(setups)}")
        return index

    for d in add_setups or []:
        setups.append({"direction": d, "exclusiveRegions": [], "features": []})
        notes.append(f"setup {len(setups)} added from {direction(d)}")
    for regions in [unskip] if unskip else []:
        spec["skippedRegions"] = [r for r in spec.get("skippedRegions") or [] if r not in set(regions)]
        notes.append(f"regions {sorted(regions)} no longer skipped")
    for ref, regions, kind in features or []:
        index = setup_at(ref, regions)
        feature = {"regions": sorted(set(regions)), **({"featureType": kind} if kind else {}),
                   **({"direction": tool_direction} if tool_direction else {})}
        take(regions)
        setups[index].setdefault("features", []).append(feature)
        spec["skippedRegions"] = [r for r in spec.get("skippedRegions") or [] if r not in set(regions)]
        notes.append(f"setup {index + 1} ({direction(setups[index].get('direction'))}) must machine "
                     f"{kind or 'one feature'} of regions {feature['regions']}"
                     + (f" from {direction(tool_direction)}" if tool_direction else ""))
    if skip:
        take(skip)
        spec["skippedRegions"] = sorted(set(spec.get("skippedRegions") or []) | set(skip))
        notes.append(f"regions {sorted(skip)} skipped: no setup machines them")
    for ref, regions in exclusive or []:
        index = setup_at(ref, regions)
        setups[index]["exclusiveRegions"] = sorted(set(setups[index].get("exclusiveRegions") or []) | set(regions))
        notes.append(f"only setup {index + 1} may machine regions {sorted(regions)}")
    return spec, notes


def regions_text(regions: List[int]) -> str:
    return region_mesh.regions_words(sorted(regions), limit=8)


def restated_request(request: Json, spec: Json) -> Json:
    """A run's request stating `spec` in place of what it stated about the plan, all else kept:
    the overrides that plan the same part the same way, restated."""
    return {**{k: v for k, v in request.items() if k not in PLAN_STATEMENTS}, "planSpec": spec}


def spec_command(part_dir: str, run: Optional[str], args: argparse.Namespace) -> Json:
    """`spec`: a run's plan as it can be restated; with edits, the overrides file that restates it."""
    path = run_dir(part_dir, run)
    spec = read_json(os.path.join(path, "plan.json")).get("planSpec")
    if not spec:
        raise SystemExit(f"{path}: this plan serves no plan spec to restate")
    numbers = lambda values: [int(v) for v in values]  # noqa: E731
    features = [(f[0], numbers(f[1:]), args.type) for f in args.feature or []]
    exclusive = [(e[0], numbers(e[1:])) for e in args.exclusive or []]
    if args.direction and not features:
        raise SystemExit("--direction is the direction of the features --feature states: state one")
    edits = features or args.skip or args.unskip or exclusive or args.add_setup
    if not edits:
        return spec_outline(spec)
    edited, notes = restate(spec, features, args.skip, args.unskip, exclusive, [unit(v) for v in args.add_setup or []],
                            unit(args.direction) if args.direction else None)
    target = os.path.join(part_dir, f"restate-{os.path.basename(path)}.json")
    write_json(target, restated_request(read_json(os.path.join(path, "request.json")), edited))
    return {"overrides": target, "changes": notes, "next": f"plan <part> --plan-only --overrides {target}"}


# --- Commands that call the API ----------------------------------------------------------------


def wait(client: api.Client, job_id: str, error_path: str) -> Json:
    """Wait for a job; a failed one is saved to `error_path`, printed, and ends the program (1)."""
    try:
        return client.wait_for_job(job_id, api.progress)
    except api.JobFailed as e:
        write_json(error_path, e.job)
        emit(e.job)
        print(f"job {job_id} failed; saved {error_path}", file=sys.stderr)
        raise SystemExit(1) from None


def part_id(part_dir: str) -> str:
    path = os.path.join(part_dir, "part.json")
    if not os.path.exists(path):
        raise SystemExit(f"no {path}: analyze the part first")
    return read_json(path)["partId"]


def analyze(client: api.Client, out: str, step_file: str, name: Optional[str]) -> None:
    name = name or os.path.splitext(os.path.basename(step_file))[0]
    part_dir = os.path.join(out, name)
    os.makedirs(part_dir, exist_ok=True)
    read_analysis(client, part_dir, client.upload_part(step_file))
    print(f"{name}: analyzed", file=sys.stderr)
    print(part_dir)


def read_analysis(
    client: api.Client, part_dir: str, pid: str, directions: Optional[List[Json]] = None, tilt: Optional[float] = None,
) -> Json:
    """Analyze part `pid`, from `directions` too and for a machine tilting `tilt` degrees where
    given, and save what the analysis made: part.json, features.json, the thumbnail and the mesh."""
    queued = client.analyze(pid, feature_details=True, idempotency_key=str(uuid.uuid4()), directions=directions,
                            max_tilt_deg=tilt)
    job = wait(client, queued["jobId"], os.path.join(part_dir, "error.json"))
    write_json(os.path.join(part_dir, "analysis-job.json"), job)

    part = client.part(pid, queued["jobId"])
    write_json(os.path.join(part_dir, "part.json"), part)
    # The features route takes at most 50 ids a request, so the whole part is read in batches.
    ids = list(dict.fromkeys(f["featureId"] for f in part.get("features") or []))
    sheets: Json = {"datasheets": [], "notFound": []}
    for i in range(0, len(ids), 50):
        batch = client.features(pid, ids[i : i + 50])
        sheets["datasheets"] += batch.get("datasheets") or []
        sheets["notFound"] += batch.get("notFound") or []
    write_json(os.path.join(part_dir, "features.json"), sheets)
    with open(os.path.join(part_dir, "thumbnail.png"), "wb") as f:
        f.write(client.thumbnail(pid, queued["jobId"]))
    # The mesh the regions index: what places a region.
    if part.get("meshStlUrl"):
        api.download(part["meshStlUrl"], os.path.join(part_dir, "mesh.stl"))
    return part


def unit(v: List[float]) -> Json:
    length = math.sqrt(sum(c * c for c in v))
    if length < 1e-9:
        raise SystemExit("a direction cannot be zero")
    return dict(zip("xyz", (c / length for c in v)))


def directions(part: Json) -> Json:
    """The directions a plan can state (`candidates`, to copy exactly), those of them that were
    added, and the others found on the part (`canAdd`), which `directions --add` makes candidates.
    Any other direction can be added too. `maxTiltDeg` is the tilt the part was last analyzed for
    (`directions --tilt`), and `tiltDirections` those such a machine tilts to, whose features a
    setup's feature may be stated from."""
    candidates = part.get("candidateDirections") or []

    def known(d: Json) -> bool:
        return any(math.dist(list(d.values()), list(c.values())) < 1e-6 for c in candidates)

    return {
        "preparationId": part.get("preparationId"),
        "candidates": candidates,
        "added": part.get("addedDirections") or [],
        "canAdd": [d for d in part.get("discoveredDirections") or [] if not known(d)],
        "maxTiltDeg": part.get("maxTiltDeg"),
        "tiltDirections": part.get("tiltDirections") or [],
    }


def add_directions(
    client: api.Client, out: str, name: str, vectors: Optional[List[List[float]]], tilt: Optional[float] = None,
) -> None:
    """Add directions to the part, or set the tilt it is analyzed for (0 clears it), and analyze
    it again. The part keeps both; its `preparationId` may change, so a plan spec is written from
    the part.json this leaves."""
    if tilt is not None and not 0 <= tilt <= 180:
        raise SystemExit("--tilt is degrees from 0 to 180")
    part_dir = os.path.join(out, name)
    emit(directions(read_analysis(client, part_dir, part_id(part_dir), [unit(v) for v in vectors or []], tilt)))


def plan(client: api.Client, out: str, name: str, overrides_file: Optional[str], plan_only: bool = False) -> None:
    """Plan the part into the next run-N: with its toolpaths, or with `plan_only` the plan alone
    (setups, features, tools and issues, in seconds), whose toolpaths `toolpaths` calculates later."""
    part_dir = os.path.join(out, name)
    pid = part_id(part_dir)
    body = {**read_json(DEFAULTS), **(read_json(overrides_file) if overrides_file else {})}
    path = os.path.join(part_dir, f"run-{max(runs(part_dir), default=0) + 1}")
    os.makedirs(path)
    key = str(uuid.uuid4())
    write_json(os.path.join(path, "request.json"), body)
    queued = (client.create_plan if plan_only else client.calculate_toolpaths)(pid, body, idempotency_key=key)
    write_json(os.path.join(path, "queued.json"), {**queued, "idempotencyKey": key})
    job = wait(client, queued["jobId"], os.path.join(path, "error.json"))
    write_json(os.path.join(path, "job-status.json"), job)

    plan_id = queued["planId"]
    write_json(os.path.join(path, "plan.json"), client.plan(plan_id))
    if not plan_only:
        save_toolpaths(client, path, plan_id)
    print(f"{name}: plan {plan_id} (job {queued['jobId']}) done" + (", toolpaths not calculated" if plan_only else ""),
          file=sys.stderr)
    print(path)


def toolpaths(client: api.Client, out: str, name: str, run: Optional[str]) -> None:
    """Calculate the toolpaths of a run that was planned alone, into the same run folder."""
    path = run_dir(os.path.join(out, name), run)
    plan_id = read_json(os.path.join(path, "plan.json"))["planId"]
    key = str(uuid.uuid4())
    queued = client.calculate_plan_toolpaths(plan_id, idempotency_key=key)
    write_json(os.path.join(path, "toolpaths-queued.json"), {**queued, "idempotencyKey": key})
    job = wait(client, queued["jobId"], os.path.join(path, "error.json"))
    write_json(os.path.join(path, "job-status.json"), job)
    # The plan is rewritten under the toolpath job: its issues can change with what was cut.
    write_json(os.path.join(path, "plan.json"), client.plan(plan_id))
    save_toolpaths(client, path, plan_id)
    print(f"{name}: toolpaths of plan {plan_id} (job {queued['jobId']}) done", file=sys.stderr)
    print(path)


def download_zip(url: str, base: str) -> None:
    """A zip saved as `base`.zip and extracted into `base`/."""
    api.download(url, base + ".zip")
    with zipfile.ZipFile(base + ".zip") as z:
        z.extractall(base)


def save_toolpaths(client: api.Client, path: str, plan_id: str) -> None:
    """What a toolpath calculation adds to a run: its times, its CAM exports, its stock and, last,
    each vise setup's fixture (fixture-setup-<idx>.glb). One planning job gives cam-export.zip;
    several give cam-export-1.zip, cam-export-2.zip, ... Nothing reads a fixture, so one that does
    not download is a warning, not a failed run."""
    machining = client.machining_time(plan_id)
    write_json(os.path.join(path, "machining-time.json"), machining)
    toolpaths = client.toolpaths(plan_id)
    write_json(os.path.join(path, "toolpaths.json"), toolpaths)
    exports = toolpaths.get("camExports") or []
    if not exports:
        print("no camExports on this plan", file=sys.stderr)
    elif len(exports) == 1:
        download_zip(exports[0]["url"], os.path.join(path, "cam-export"))
    else:
        for n, export in enumerate(exports, 1):
            download_zip(export["url"], os.path.join(path, f"cam-export-{n}"))
            print(f"cam-export-{n}.zip: setups {', '.join(map(str, export['setups']))}", file=sys.stderr)
    if exports:
        # An unavailable export has no entry: a plain cam-export.zip can then hold only part of the plan.
        missing = {s["idx"] for s in machining.get("setups", [])} - {i for e in exports for i in e["setups"]}
        if missing:
            print(f"no CAM export for setups {', '.join(map(str, sorted(missing)))}", file=sys.stderr)
    if toolpaths.get("initialStockUrl"):
        ext = os.path.splitext(toolpaths["initialStockUrl"].split("?", 1)[0])[1]
        api.download(toolpaths["initialStockUrl"], os.path.join(path, f"initial-stock{ext}"))
    for s in toolpaths.get("setups") or []:
        if s.get("fixtureUrl"):
            name = f"fixture-setup-{s['idx']}.glb"
            try:
                api.download(s["fixtureUrl"], os.path.join(path, name))
            except (api.ApiError, OSError) as e:
                print(f"warning: {name} not saved: {e}", file=sys.stderr)


def mesh(client: api.Client, out: str, name: str) -> None:
    """Save the analysis mesh, whose triangles the part's `regions[].triangleStart/End` index, as
    mesh.stl (mesh.glb where the part has no STL). POST /v1/parts/{id}/mesh is no substitute: its
    display mesh is faceted apart from the analysis and region ranges do not apply to it."""
    part_dir = os.path.join(out, name)
    pid = part_id(part_dir)
    part = client.part(pid)
    url = part.get("meshStlUrl") or part.get("meshGlbUrl")
    if not url:
        raise SystemExit(f"{name}: part {pid} has no analysis mesh; analyze it again")
    path = os.path.join(part_dir, "mesh.stl" if part.get("meshStlUrl") else "mesh.glb")
    api.download(url, path)
    print(path)


def library(client: api.Client, file: str) -> None:
    emit({"toolLibraryId": client.upload_tool_library(file)})


# --- Command line ------------------------------------------------------------------------------


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="toolpath.py", description="Run the Toolpath Engine API.")
    p.add_argument("--out", default="out", help="output folder (default ./out)")
    # --out is accepted after the command too; SUPPRESS keeps the top-level value when absent.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--out", default=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="command", required=True)
    c = sub.add_parser("analyze", parents=[common], help="create, upload and analyze a part")
    c.add_argument("step_file")
    c.add_argument("--name")
    c = sub.add_parser("plan", parents=[common], help="plan, and calculate toolpaths, into the next run-N")
    c.add_argument("part")
    c.add_argument("--overrides", help="JSON merged over engine/defaults.json (top-level keys)")
    c.add_argument("--plan-only", action="store_true", help="plan without calculating toolpaths")
    c = sub.add_parser("toolpaths", parents=[common], help="calculate the toolpaths of a run planned alone")
    c.add_argument("part")
    c.add_argument("run", nargs="?")
    c = sub.add_parser("directions", parents=[common], help="list the part's directions, or add some")
    c.add_argument("part")
    c.add_argument("--add", type=float, nargs=3, action="append", metavar=("X", "Y", "Z"),
                   help="a direction to add (any length); repeat for more")
    c.add_argument("--tilt", type=float, metavar="DEG",
                   help="analyze for a machine that tilts its tool this far, 0 to 180 (0 clears); kept on the part")
    c = sub.add_parser("mesh", parents=[common], help="save the analysis mesh")
    c.add_argument("part")
    c = sub.add_parser("library", parents=[common], help="upload a Fusion tool library")
    c.add_argument("file")
    c = sub.add_parser("summary", parents=[common], help="summarize a run (default: latest)")
    c.add_argument("part")
    c.add_argument("run", nargs="?")
    c = sub.add_parser("diff", parents=[common], help="compare two runs")
    c.add_argument("part")
    c.add_argument("run_a")
    c.add_argument("run_b")
    c = sub.add_parser("spec", parents=[common], help="a run's plan as it can be restated, or restate it")
    c.add_argument("part")
    c.add_argument("run", nargs="?")
    c.add_argument("--feature", nargs="+", action="append", metavar="SETUP_OR_REGION",
                   help="SETUP R [R ...]: one feature of these regions for that setup (a number, or auto)")
    c.add_argument("--type", help="the feature type --feature states; leave out for regions of your own")
    c.add_argument("--direction", type=float, nargs=3, metavar=("X", "Y", "Z"),
                   help="the tool direction --feature's features are machined from, within the setup's tilt")
    c.add_argument("--skip", nargs="+", type=int, metavar="R", help="regions no setup machines")
    c.add_argument("--unskip", nargs="+", type=int, metavar="R")
    c.add_argument("--exclusive", nargs="+", action="append", metavar="SETUP_OR_REGION",
                   help="SETUP R [R ...]: regions no other setup may machine")
    c.add_argument("--add-setup", type=float, nargs=3, action="append", metavar=("X", "Y", "Z"),
                   help="append a setup from this direction (one of the part's directions)")
    c = sub.add_parser("regions", parents=[common], help="list regions, or the features on one")
    c.add_argument("part")
    c.add_argument("--kind")
    c.add_argument("--near-area", type=float)
    c.add_argument("--region", type=int)
    c.add_argument("--at", type=float, nargs=3, metavar=("X", "Y", "Z"), help="a face's centroid, mm")
    return p


def timings_path(args: argparse.Namespace) -> Optional[str]:
    """Where a command notes its timing (`journal.timed`): `timings.jsonl` in the part's folder,
    None for a command that has no part."""
    name = getattr(args, "part", None)
    if args.command == "analyze":
        name = args.name or os.path.splitext(os.path.basename(args.step_file))[0]
    return os.path.join(os.path.abspath(args.out), name, journal.TIMINGS) if name else None


def main(argv: Optional[List[str]] = None) -> int:
    args = parser().parse_args(argv)
    return journal.timed(timings_path(args), args.command, lambda: command(args))


def command(args: argparse.Namespace) -> int:
    out = os.path.abspath(args.out)
    part_dir = os.path.join(out, getattr(args, "part", "") or "")

    if args.command == "summary":
        emit(load_summary(part_dir, args.run))
    elif args.command == "diff":
        a, b = run_dir(part_dir, args.run_a), run_dir(part_dir, args.run_b)
        emit(
            diff(
                read_json(os.path.join(a, "request.json")),
                read_json(os.path.join(b, "request.json")),
                load_summary(part_dir, args.run_a),
                load_summary(part_dir, args.run_b),
            )
        )
    elif args.command == "spec":
        emit(spec_command(part_dir, args.run, args))
    elif args.command == "directions" and not args.add and args.tilt is None:
        emit(directions(read_json(os.path.join(part_dir, "part.json"))))
    elif args.command == "regions":
        part = read_json(os.path.join(part_dir, "part.json"))
        where = region_geometries(part_dir, part)
        if args.at is not None and where is None:
            print(f"error: no mesh.stl for this part; run `mesh {args.part}` first", file=sys.stderr)
            return 2
        emit(regions(part, args.kind, args.near_area, args.region, where, args.at))
    else:
        try:
            client = api.Client(api.api_key())
        except api.MissingKey as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        try:
            if args.command == "analyze":
                analyze(client, out, args.step_file, args.name)
            elif args.command == "plan":
                plan(client, out, args.part, args.overrides, args.plan_only)
            elif args.command == "toolpaths":
                toolpaths(client, out, args.part, args.run)
            elif args.command == "directions":
                add_directions(client, out, args.part, args.add, args.tilt)
            elif args.command == "mesh":
                mesh(client, out, args.part)
            elif args.command == "library":
                library(client, args.file)
        except api.ApiError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
