"""One run's findings, each on the side it belongs to, in `report.json` and a short table.

    python3 <kit>/verify_report.py <run_dir> [--part-json <path>] [--mesh <path>]

Reads, from the run folder: `plan.json` (the plan's own issues and unmachined features), the CAM
export (`cam-export/` or `cam-export.zip`), and, where the loader wrote them, `fusion/import.json`,
`fusion/status.json` and `fusion/post.json` with the posted files in its `out_dir`. The part's
`part.json` and `mesh.stl` default to the run's parent folder.

A finding in tp-rs's own motion or in the plan is `toolpath`; one only in Fusion's motion or in the
import and its status is `importer`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time

if __name__ == "__main__":  # run as `python3 -m verify.report`: say what is missing before importing it
    from verify import require

    require()
import trimesh  # noqa: E402

from tp_import import fixes
from tp_import import plan as tp_plan

from . import motion, surface_check

LIMITS = [
    "Holders are not checked; shanks are checked only as the export's shaft segments state them, and "
    "flat, ball, bull-nose and drill tools usually have none there, so no shank is modelled for them.",
    "Rapids are checked like any motion, so only for passing through the part (tp-rs motion only: "
    "posted G-code keeps no rapids).",
    "A face on the initial stock box is left out of unmachined; any other face no tool came near "
    "is reported, needed or not.",
    f"Unmachined is no pass within {surface_check.UNCUT_TOL_MM} mm beyond the stock it leaves there; left at "
    "roughing stock is some pass but none leaving no stock (axial stock where the face is within "
    f"{surface_check.AXIAL_WITHIN_DEG:.0f}° of the tool axis, else radial). The tolerance must stay below the least "
    "non-zero stock to leave, or material a finishing pass left at that stock reads as machined.",
    "Gouge depth is beyond the operation's least stock to leave (radial or axial) and its stated "
    "tolerance, the deeper of two measures: the part's surface inside the tool, and each fed "
    "position's tip and lowest full-radius rim (16 points) inside the part. The mesh's own facets "
    "stand for the part, so curved faces read off by their chord error; the second measure takes "
    "a point's depth from its nearest samples' tangent planes, exact on flat faces, shallow on "
    "curved ones by about l²/2ρ, and blind under a concave edge.",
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


def summary_actions(job: dict, summary: list) -> dict[tuple[str, str], list[int]]:
    """Per Fusion setup and operation name, the actions its operations come from, in the order the
    import made them, through the import's summary: one row per export setup in the export's order,
    its passes (after any heading rows) in action order, each with its operations."""
    actions_of: dict[int, list[int]] = {}
    for k, a in enumerate(job["actions"]):
        actions_of.setdefault(a["setup"], []).append(k)
    out: dict[tuple[str, str], list[int]] = {}
    for index, row in enumerate(summary):
        actions = actions_of.get(index, [])
        if not tp_plan.is_milling(job["setups"][index]) or not actions:
            continue
        # Several export setups share a Fusion setup under a hold; older summaries name only their own.
        fusion_setup = row.get("fusion_setup", row["setup"])
        for p, k in zip(row["passes"][-len(actions) :], actions):
            for op in p["operations"]:
                out.setdefault((fusion_setup, op["name"]), []).append(k)
    return out


def name_action(job: dict, post_row: dict) -> int | None:
    """The action a posted operation comes from by its setup's name and pass number, as the
    importer names them (`plan.Plan.setups`, `read_pass`), for an import without a summary."""
    setups = {}
    for index, s in enumerate(job["setups"]):
        if tp_plan.is_milling(s):
            setups[f"{len(setups) + 1} {tp_plan.direction_name(s['direction'])}"] = index
    number = re.match(r"(\d+) ", post_row["name"])
    setup = setups.get(post_row["setup"])
    actions = [k for k, a in enumerate(job["actions"]) if a["setup"] == setup]
    if number is None or setup is None or not 0 < int(number.group(1)) <= len(actions):
        return None
    return actions[int(number.group(1)) - 1]


def fusion_motions(run_dir: str, job: dict, post: dict, summary: list | None = None) -> tuple[list[motion.OperationMotion], list[dict]]:
    """The posted operations as motion, each matched to its action through the import's `summary`
    where it has one row per export setup, else by name; and those not checked, each with why."""
    by_summary = summary_actions(job, summary) if summary and len(summary) == len(job["setups"]) else None
    nc_dir = post.get("out_dir") or os.path.join(run_dir, "fusion", "nc")
    out, skipped = [], []
    for row in post.get("operations", []):
        if row.get("strategy") == "manual":
            continue
        if by_summary is None:
            k = name_action(job, row)
        else:
            # Fusion makes a name taken elsewhere in the document unique with " (2)".
            name = row["name"] if (row["setup"], row["name"]) in by_summary else re.sub(r" \(\d+\)$", "", row["name"])
            queue = by_summary.get((row["setup"], name), [])
            k = queue.pop(0) if queue else None
        reason = (
            "no matching action" if k is None
            else "post failed" if row.get("error")
            else "no posted toolpath" if not row.get("file")
            else None
        )
        if reason:
            skipped.append({"operation": f"{row['setup']} / {row['name']}", "reason": reason})
            continue
        a = job["actions"][k]
        # Posted in the export setup's WCS: an operation with a tool orientation posts in that
        # orientation's frame, whose origin and axes the import makes the export setup's WCS, so
        # this holds whether or not the Fusion setup is shared under a hold.
        m = motion.fusion_motion(
            os.path.join(nc_dir, row["file"]), job["setups"][a["setup"]]["wcs"], row["name"], a["setup"],
            a["tool"], radial_stock=a.get("radial_stock_to_leave", 0.0), axial_stock=a.get("axial_stock_to_leave", 0.0),
            tolerance=a.get("tolerance", 0.0),
        )
        m.action = k
        out.append(m)
    return out, skipped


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
        if not fixes.counted(op):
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


def no_toolpath(motions: list[motion.OperationMotion]) -> list[motion.OperationMotion]:
    """The operations with no fed move."""
    return [m for m in motions if not any((~p.rapid).any() for p in m.polylines)]


def action_regions(job: dict, part: dict, actions: list[int]) -> dict[int, list[int]]:
    """Per region, which of `actions` machine a feature on it."""
    regions_of = {f["featureTag"]: f.get("regionIdxs", []) for f in part.get("features", [])}
    out: dict[int, list[int]] = {}
    for k in actions:
        for tag in job["actions"][k].get("features", []):
            for r in regions_of.get(tag, []):
                out.setdefault(r, []).append(k)
    return out


def surface_findings(
    result: dict, side: str, plan_says: dict[int, str], regions: dict[int, dict], empty: dict[int, list[str]] | None = None
) -> list[dict]:
    """The check's findings; `empty` names, per region, the operations with no toolpath that
    machine it, for its unmachined row."""
    tol = result["parameters"]

    def row(r: dict, check: str, operation: str | None, detail: str, value: float, within: float, plan: bool = True) -> dict:
        return {
            "side": side, "check": check, "region": r["region"], "shape": regions.get(r["region"], {}).get("shapeKind"),
            "operation": operation, "detail": detail, "plan_says": plan_says.get(r["region"]) if plan else None,
            # What a second motion source's finding is held against: worse by more than `within`.
            "value": value, "within": within,
        }

    out = []
    for g in result["gouges"]:
        detail = f"{g['gouge_depth_mm']:.2f} mm over {g['gouge_area_mm2']:.1f} mm²" + (" (rapid)" if g["gouge_on_rapid"] else "")
        if g["gouge_measure"] != "surface in tool":
            detail += f" ({g['gouge_measure']})"
        out.append(row(g, "gouge", g["gouge_operation"], detail, g["gouge_depth_mm"], tol["gouge_tol_mm"]))
    for u in result["unmachined"]:
        names = (empty or {}).get(u["region"])
        detail = f"{u['uncut_mm']:.2f} mm over {u['uncut_area_mm2']:.1f} of {u['area_mm2']:.1f} mm²"
        if names:
            detail += f"; no toolpath: {', '.join(names)}"
        out.append(row(u, "unmachined", ", ".join(names) if names else None, detail, u["uncut_mm"], tol["uncut_tol_mm"]))
    for r in result["left_at_stock"]:
        detail = f"{r['rough_stock_mm']:.3f} mm stock over {r['rough_area_mm2']:.1f} of {r['area_mm2']:.1f} mm²"
        out.append(row(r, "left at rough stock", r["rough_operation"], detail, r["rough_stock_mm"], tol["uncut_tol_mm"]))
    for s in result["shank_hits"]:
        out.append(row(s, "shank contact", s["shank_operation"], f"{s['shank_depth_mm']:.2f} mm", s["shank_depth_mm"], tol["gouge_tol_mm"], plan=False))
    for n in result["not_checked"]:
        out.append({"side": side, "check": "not checked", "operation": n["operation"], "detail": n["reason"]})
    return out


def against_tp_rs(found: list[dict], tp_rs: list[dict]) -> list[dict]:
    """Fusion's findings less what tp-rs's own motion shows too, which is Toolpath's and already
    listed, unless Fusion's is worse by more than its tolerance."""
    values = {(f["check"], f.get("region")): f.get("value") for f in tp_rs}
    out = []
    for f in found:
        key = (f["check"], f.get("region"))
        if key not in values:
            out.append(f)
        elif values[key] is not None and f.get("value") is not None and f["value"] > values[key] + f["within"]:
            out.append(dict(f, check="worse in Fusion", of=f["check"], detail=f"{f['check']} {f['detail']}; tp-rs {values[key]:.3f}"))
    return out


def plan_findings(plan_says: dict[int, str], result: dict | None) -> list[dict]:
    """The regions the plan says are left that the tp-rs check measured machined, and those it
    could not measure, by the plan's reason."""
    if not isinstance(result, dict):
        return []
    measured = {r["region"]: r for r in result["regions"]}
    groups: dict[tuple[str, str], list[int]] = {}
    for region, why in sorted(plan_says.items()):
        r = measured.get(region)
        if r is None:
            groups.setdefault(("not checked: no samples", why), []).append(region)
        elif r["uncut_fraction"] == 0 and r["rough_fraction"] == 0:
            groups.setdefault(("machined after all", why), []).append(region)
    return [
        {"side": "toolpath", "check": "plan says unmachined", "regions": rs, "operation": None,
         "detail": f"{what}: regions {', '.join(map(str, rs))}", "plan_says": why}
        for (what, why), rs in groups.items()
    ]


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
    job = export.job
    fusion_dir = os.path.join(run_dir, "fusion")
    imported, status, post = (load(os.path.join(fusion_dir, f"{n}.json")) for n in ("import", "status", "post"))
    summary = (imported or {}).get("summary")

    regions = {r["idx"]: r for r in part.get("regions", [])}
    plan_says = plan_regions(plan, part)
    out: dict = {"run": os.path.abspath(run_dir), "limits": LIMITS, "checks": {}}
    findings = import_findings(summary, status, post)
    tp_rs = motion.tp_rs_motion(export)
    empty = no_toolpath(tp_rs)
    for m in empty:
        findings.append({"side": "toolpath", "check": "no toolpath", "operation": m.name, "detail": "the action has no fed move"})
    names = {m.action: m.name for m in empty}
    empty_names = {r: [names[k] for k in ks] for r, ks in action_regions(job, part, list(names)).items()}
    if mesh_path is None:
        out["checks"]["surface"] = "not checked: no mesh (engine `mesh <part>`)"
    else:
        mesh = trimesh.load(mesh_path, force="mesh", process=False)
        if part.get("meshTriangleCount") not in (None, len(mesh.faces)):
            sys.exit(f"{mesh_path} has {len(mesh.faces)} triangles, part.json {part['meshTriangleCount']}: not its analysis mesh")
        surface = surface_check.sample_surface(mesh, part.get("regions"))
        box = job["initial_stock"].get("box")
        sources = [("tp-rs", "toolpath", tp_rs, [])]
        if post:
            sources.append(("fusion", "importer", *fusion_motions(run_dir, job, post, summary)))
        tp_rs_found: list[dict] = []
        for name, side, motions, skipped in sources:
            started = time.time()
            result = surface_check.check(surface, motions, job["tools"], stock_box=box)
            result["seconds"] = round(time.time() - started, 1)
            result["operations"] = len(motions)
            out["checks"][name] = result
            found = surface_findings(result, side, plan_says, regions, empty_names)
            if name == "tp-rs":
                tp_rs_found = found
            else:
                found = against_tp_rs(found, tp_rs_found)
                for s in skipped:
                    if s["reason"] == "no matching action":
                        found.append({"side": side, "check": "not checked", "operation": s["operation"], "detail": "no matching action"})
                if skipped:
                    # Coverage needs every operation's motion.
                    found = [f for f in found if f.get("of", f["check"]) not in ("unmachined", "left at rough stock")]
                    found.append({
                        "side": side, "check": "coverage not judged", "operation": None,
                        "detail": "; ".join(f"{s['operation']}: {s['reason']}" for s in skipped),
                    })
                result["skipped"] = skipped
            findings += found
    findings += plan_findings(plan_says, out["checks"].get("tp-rs"))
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
                f"{r['seconds']} s; {len(r['gouges'])} gouged, {len(r['unmachined'])} unmachined "
                f"(+{r['small_unmachined']} under {r['parameters']['min_area_mm2']} mm²), "
                f"{len(r['left_at_stock'])} left at roughing stock (+{r['small_left_at_stock']}), "
                f"{len(r['unsampled'])} regions not checked (no samples)"
            )
    lines.append(f"  {'side':9} {'check':20} {'region':>6} {'shape':9} {'operation':24} {'detail':34} plan says")
    for f in out["findings"]:
        region = "" if f.get("region") is None else str(f["region"])
        detail = f["detail"] if f.get("regions") or f["check"] == "coverage not judged" else f["detail"][:34]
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
