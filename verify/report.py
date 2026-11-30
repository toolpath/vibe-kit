"""One run's findings, each on the side it belongs to, in `report.json` and a short table.

    python -m verify.report <run_dir> [--part-json <path>] [--mesh <path>]

Reads, from the run folder: `plan.json` (the plan's own issues and unmachined features), the CAM
export (`cam-export/` or `cam-export.zip`), and, where the loader wrote them, `fusion/import.json`,
`fusion/status.json` and `fusion/post.json` with the posted files in its `out_dir`. The part's
`part.json` and `mesh.stl` default to the run's parent folder.

A finding in tp-rs's own motion or in the plan is `toolpath`; one only in Fusion's motion or in the
import and its status is `importer`.
"""

import argparse
import json
import os
import re
import sys
import time

import trimesh

from tp_import import plan as tp_plan

from . import motion, surface_check

LIMITS = [
    "Holders are not checked; shanks are checked only as the export's shaft segments state them.",
    "Rapids are checked like any motion, so only for passing through the part (tp-rs motion only: "
    "posted G-code keeps no rapids).",
    "A face on the initial stock box is left out of unmachined; any other face no tool came near "
    "is reported, needed or not.",
    "Gouge depth is beyond the operation's least stock to leave (radial or axial) and its stated "
    "tolerance; the mesh's own facets stand for the part, so curved faces read off by their "
    "chord error.",
    "Taps and thread mills are not checked.",
]


def load(path: str) -> dict | list | None:
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def plan_regions(plan: dict | None, part: dict) -> dict[int, str]:
    """The regions the plan itself says are left: each to why."""
    regions_of = {f["featureTag"]: f.get("regionIdxs", []) for f in part.get("features", [])}
    out: dict[int, str] = {}
    for issue in (plan or {}).get("issues", []):
        for f in issue.get("features", []):
            for r in regions_of.get(f.get("featureTag"), []):
                out[r] = f"{issue['kind']} ({f.get('cause')})"
    for s in (plan or {}).get("setups", []):
        for tag in s.get("unmachined", []):
            for r in regions_of.get(tag, []):
                out.setdefault(r, f"unmachined in setup {s['idx']}")
    return out


def fusion_motions(run_dir: str, job: dict, post: dict) -> list[motion.OperationMotion]:
    """The posted operations as motion, each matched to its pass by setup name and pass number,
    as the importer names them (`plan.Plan.setups`, `read_pass`)."""
    setups = {}
    for index, s in enumerate(job["setups"]):
        if tp_plan.is_milling(s):
            setups[f"{len(setups) + 1} {tp_plan.direction_name(s['direction'])}"] = index
    nc_dir = post.get("out_dir") or os.path.join(run_dir, "fusion", "nc")
    out = []
    for row in post.get("operations", []):
        number = re.match(r"(\d+) ", row["name"])
        setup = setups.get(row["setup"])
        actions = [k for k, a in enumerate(job["actions"]) if a["setup"] == setup]
        if not row.get("file") or number is None or setup is None or int(number.group(1)) > len(actions):
            continue
        k = actions[int(number.group(1)) - 1]
        a = job["actions"][k]
        m = motion.fusion_motion(
            os.path.join(nc_dir, row["file"]), job["setups"][setup]["wcs"], row["name"], setup,
            a["tool"], radial_stock=a["radial_stock_to_leave"], axial_stock=a["axial_stock_to_leave"],
            tolerance=a.get("tolerance", 0.0),
        )
        m.action = k
        out.append(m)
    return out


def import_findings(summary: list | None, status: dict | None, post: dict | None) -> list[dict]:
    out = []
    for setup in summary or []:
        for p in setup["passes"]:
            if "failed" in p:
                out.append({"side": "toolpath", "check": "pass failed", "operation": p["name"], "detail": str(p["failed"])[:120]})
            if "unmapped" in p:
                out.append({"side": "importer", "check": "unmapped", "operation": p["name"], "detail": p["unmapped"]})
            for op in p["operations"]:
                if "was not made in Fusion" in op.get("note", ""):
                    out.append({"side": "importer", "check": "not made", "operation": op["name"], "detail": op["note"]})
    for op in (status or {}).get("operations", []):
        if op.get("strategy") == "manual":
            continue
        problems = [k for k in ("hasError", "hasWarning") if op.get(k)]
        if not op.get("isGenerating") and not (op.get("hasToolpath") and op.get("isToolpathValid")):
            problems.append("no valid toolpath")
        if problems:
            detail = "; ".join([", ".join(problems)] + [op[k] for k in ("error", "warning") if op.get(k)])
            out.append({"side": "importer", "check": "fusion status", "operation": op["name"], "detail": detail})
    for op in (post or {}).get("operations", []):
        if op.get("error"):
            out.append({"side": "importer", "check": "post failed", "operation": op["name"], "detail": op["error"]})
    return out


def surface_findings(result: dict, side: str, plan_says: dict[int, str], regions: dict[int, dict]) -> list[dict]:
    out = []
    for g in result["gouges"]:
        out.append({
            "side": side, "check": "gouge", "region": g["region"], "shape": regions.get(g["region"], {}).get("shapeKind"),
            "operation": g["gouge_operation"],
            "detail": f"{g['gouge_depth_mm']:.2f} mm over {g['gouge_area_mm2']:.1f} mm²" + (" (rapid)" if g["gouge_on_rapid"] else ""),
            "plan_says": plan_says.get(g["region"]),
        })
    for u in result["unmachined"]:
        out.append({
            "side": side, "check": "unmachined", "region": u["region"], "shape": regions.get(u["region"], {}).get("shapeKind"),
            "operation": None,
            "detail": f"{u['uncut_mm']:.2f} mm over {u['uncut_area_mm2']:.1f} of {u['area_mm2']:.1f} mm²",
            "plan_says": plan_says.get(u["region"]),
        })
    for s in result["shank_hits"]:
        out.append({
            "side": side, "check": "shank contact", "region": s["region"], "shape": regions.get(s["region"], {}).get("shapeKind"),
            "operation": s["shank_operation"], "detail": f"{s['shank_depth_mm']:.2f} mm", "plan_says": None,
        })
    for n in result["not_checked"]:
        out.append({"side": side, "check": "not checked", "operation": n["operation"], "detail": n["reason"]})
    return out


def report(run_dir: str, part_json: str | None = None, mesh_path: str | None = None) -> dict:
    parent = os.path.dirname(os.path.abspath(run_dir))
    part = load(part_json or os.path.join(parent, "part.json")) or {}
    if mesh_path is None:
        mesh_path = next(
            (p for p in (os.path.join(parent, f"mesh.{x}") for x in ("stl", "glb")) if os.path.exists(p)), None
        )
    plan = load(os.path.join(run_dir, "plan.json"))
    export_path = os.path.join(run_dir, "cam-export")
    export = motion.Export(export_path if os.path.isdir(export_path) else export_path + ".zip")
    fusion_dir = os.path.join(run_dir, "fusion")
    imported, status, post = (load(os.path.join(fusion_dir, f"{n}.json")) for n in ("import", "status", "post"))

    regions = {r["idx"]: r for r in part.get("regions", [])}
    plan_says = plan_regions(plan, part)
    out: dict = {"run": os.path.abspath(run_dir), "limits": LIMITS, "checks": {}}
    findings = import_findings((imported or {}).get("summary"), status, post)
    if mesh_path is None:
        out["checks"]["surface"] = "not checked: no mesh (engine `mesh <part>`)"
    else:
        mesh = trimesh.load(mesh_path, force="mesh", process=False)
        if part.get("meshTriangleCount") not in (None, len(mesh.faces)):
            sys.exit(f"{mesh_path} has {len(mesh.faces)} triangles, part.json {part['meshTriangleCount']}: not its analysis mesh")
        surface = surface_check.sample_surface(mesh, part.get("regions"))
        box = export.job["initial_stock"].get("box")
        sources = [("tp-rs", "toolpath", motion.tp_rs_motion(export))]
        if post:
            sources.append(("fusion", "importer", fusion_motions(run_dir, export.job, post)))
        tp_rs_hits: set[tuple[str, int]] = set()
        for name, side, motions in sources:
            started = time.time()
            result = surface_check.check(surface, motions, export.job["tools"], stock_box=box)
            result["seconds"] = round(time.time() - started, 1)
            result["operations"] = len(motions)
            out["checks"][name] = result
            found = surface_findings(result, side, plan_says, regions)
            if name == "tp-rs":
                tp_rs_hits = {(f["check"], f.get("region")) for f in found}
            else:
                # What tp-rs's own motion shows too is Toolpath's, already listed.
                found = [f for f in found if (f["check"], f.get("region")) not in tp_rs_hits]
            findings += found
    seen = {f.get("region") for f in findings if f["side"] == "toolpath"}
    unseen: dict[str, list[int]] = {}
    for region, why in sorted(plan_says.items()):
        if region not in seen:
            unseen.setdefault(why, []).append(region)
    for why, rs in unseen.items():
        findings.append({"side": "toolpath", "check": "plan says unmachined", "regions": rs, "operation": None,
                         "detail": f"machined after all: regions {', '.join(map(str, rs))}", "plan_says": why})
    out["findings"] = findings
    with open(os.path.join(run_dir, "report.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1)
    return out


def table(out: dict) -> str:
    lines = [out["run"]]
    for name, r in out["checks"].items():
        if isinstance(r, str):
            lines.append(f"  {name}: {r}")
        else:
            lines.append(
                f"  {name}: {r['operations']} operations, {len(r['regions'])} regions, "
                f"{r['seconds']} s; {len(r['gouges'])} gouged, {len(r['unmachined'])} unmachined"
            )
    lines.append(f"  {'side':9} {'check':20} {'region':>6} {'shape':9} {'operation':24} {'detail':34} plan says")
    for f in out["findings"]:
        region = "" if f.get("region") is None else str(f["region"])
        detail = f["detail"] if f.get("regions") else f["detail"][:34]
        lines.append(
            f"  {f['side']:9} {f['check']:20} {region:>6} {f.get('shape') or '':9} "
            f"{(f.get('operation') or '')[:24]:24} {detail:34} {f.get('plan_says') or ''}"
        )
    if not out["findings"]:
        lines.append("  (nothing found)")
    lines += ["  limits:"] + [f"    - {x}" for x in out["limits"]]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("run_dir")
    parser.add_argument("--part-json")
    parser.add_argument("--mesh")
    args = parser.parse_args()
    print(table(report(args.run_dir, args.part_json, args.mesh)))


if __name__ == "__main__":
    main()
