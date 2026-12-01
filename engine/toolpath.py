"""Command-line runner for the Toolpath Engine API, standard library only (Python 3.9+).

    python3 engine/toolpath.py analyze <step-file> [--name NAME]
    python3 engine/toolpath.py directions <part> [--add X Y Z ...]
    python3 engine/toolpath.py plan <part> [--overrides FILE.json] [--plan-only]
    python3 engine/toolpath.py toolpaths <part> [RUN]
    python3 engine/toolpath.py mesh <part>
    python3 engine/toolpath.py library <tool-library.json>
    python3 engine/toolpath.py summary <part> [RUN]
    python3 engine/toolpath.py diff <part> RUN_A RUN_B
    python3 engine/toolpath.py regions <part> [--near-area MM2] [--kind KIND] [--region N] [--at X Y Z]

Every command takes --out DIR (default ./out). Results go to <out>/<part>/ and, per plan,
<out>/<part>/run-N/. summary, diff and regions read those files and use no network. The key and
URL come from the environment; see api.py.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import uuid
import zipfile
from typing import Any, List, Optional

import api
import region_mesh
from api import Json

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


def summarize(part: Json, plan: Json, machining: Optional[Json]) -> Json:
    """One run in numbers, from part.json, plan.json and machining-time.json. A run planned without
    toolpaths has no machining-time.json (`machining` None): its setups, actions, tools and issues
    are the plan's, and there are no times.

    Tool changes count each action, after the first, that uses a different tool from the one
    before it or starts a new setup. Untouched regions are the part's regions that no action's
    features cover."""
    calculated = machining is not None
    machining = machining or {"setups": plan.get("setups") or []}
    features = {tag(f["featureTag"]): f for f in part.get("features") or []}
    regions = {r["idx"]: r for r in part.get("regions") or []}
    directions = {s["idx"]: s.get("direction") for s in plan.get("setups") or []}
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

    return {
        "toolpaths": "calculated" if calculated else "not calculated: no times yet (run `toolpaths <part>`)",
        "machiningSeconds": round(machining.get("totalMachiningTimeSeconds") or 0, 1) if calculated else None,
        "setupCount": machining.get("setupCount", len(directions)),
        "actionCount": machining.get("actionCount", len(actions)),
        "refusedCount": machining.get("refusedCount", 0),
        "setups": [
            {
                "index": s["idx"],
                "direction": direction(directions.get(s["idx"])),
                "actions": len(s.get("actions") or []),
                **({"seconds": round(sum(a.get("machiningTime") or 0 for a in s.get("actions") or []), 1)}
                   if calculated else {}),
            }
            for s in machining.get("setups") or []
        ],
        "tools": tools,
        "toolChanges": changes,
        "issues": [
            {
                "kind": i.get("kind"),
                "area": round(i.get("area") or 0, 1),
                "regionCount": i.get("regionCount"),
                "features": [
                    dict(feature(f["featureTag"]), cause=f.get("cause"), rejections=f.get("rejections") or [])
                    for f in i.get("features") or []
                ],
            }
            for i in plan.get("issues") or []
        ],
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


def read_analysis(client: api.Client, part_dir: str, pid: str, directions: Optional[List[Json]] = None) -> Json:
    """Analyze part `pid`, from `directions` too where given, and save what the analysis made:
    part.json, features.json, the thumbnail and the mesh."""
    queued = client.analyze(pid, feature_details=True, idempotency_key=str(uuid.uuid4()), directions=directions)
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
    # The mesh the regions index: what places a region, colours the part and builds the overlay.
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
    Any other direction can be added too."""
    candidates = part.get("candidateDirections") or []

    def known(d: Json) -> bool:
        return any(math.dist(list(d.values()), list(c.values())) < 1e-6 for c in candidates)

    return {
        "preparationId": part.get("preparationId"),
        "candidates": candidates,
        "added": part.get("addedDirections") or [],
        "canAdd": [d for d in part.get("discoveredDirections") or [] if not known(d)],
    }


def add_directions(client: api.Client, out: str, name: str, vectors: List[List[float]]) -> None:
    """Add directions to the part and analyze it again. The part keeps them for good; its
    `preparationId` may change, so a plan spec is written from the part.json this leaves."""
    part_dir = os.path.join(out, name)
    emit(directions(read_analysis(client, part_dir, part_id(part_dir), [unit(v) for v in vectors])))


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


def save_toolpaths(client: api.Client, path: str, plan_id: str) -> None:
    """What a toolpath calculation adds to a run: its times, its CAM export and its stock."""
    write_json(os.path.join(path, "machining-time.json"), client.machining_time(plan_id))
    toolpaths = client.toolpaths(plan_id)
    write_json(os.path.join(path, "toolpaths.json"), toolpaths)
    if toolpaths.get("camExportUrl"):
        zip_path = os.path.join(path, "cam-export.zip")
        api.download(toolpaths["camExportUrl"], zip_path)
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(os.path.join(path, "cam-export"))
    else:
        print("no camExportUrl on this plan", file=sys.stderr)
    if toolpaths.get("initialStockUrl"):
        ext = os.path.splitext(toolpaths["initialStockUrl"].split("?", 1)[0])[1]
        api.download(toolpaths["initialStockUrl"], os.path.join(path, f"initial-stock{ext}"))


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
    c = sub.add_parser("regions", parents=[common], help="list regions, or the features on one")
    c.add_argument("part")
    c.add_argument("--kind")
    c.add_argument("--near-area", type=float)
    c.add_argument("--region", type=int)
    c.add_argument("--at", type=float, nargs=3, metavar=("X", "Y", "Z"), help="a face's centroid, mm")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = parser().parse_args(argv)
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
    elif args.command == "directions" and not args.add:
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
                add_directions(client, out, args.part, args.add)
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
