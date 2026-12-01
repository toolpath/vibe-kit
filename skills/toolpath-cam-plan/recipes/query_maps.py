"""Ask what a face, region, feature, action, operation or tool maps to, or
which regions lie at a point.

Run pinned to the document, inside its job workspace:

    camkit run --document HANDLE query_maps.py [--face 10] [--region 3]
        [--feature TAG] [--action ID] [--operation ID] [--tool KEY_OR_GUID]
        [--at X Y Z]

``--at`` takes a point in Fusion world coordinates, in mm, and lists the five
regions nearest it by their exact surface distance (the centroid distance
beside it), each with its faces and features. Prefer ``--face`` when the face
index is known. --plan takes a plan id (or top-only, top-first, free); without
it the part's one recorded plan is used. Unmetered: reads the recorded
analysis and plan, the analysis mesh, an already calculated CAM export and the
Fusion document (no writes). Every link has a confidence (exact, high, medium,
low, ambiguous, none) and why.
"""

from __future__ import annotations

import argparse
import sys

from camkit import Workspace
from camkit.errors import CamKitError
from camkit.geometry import Vec3
from camkit.maps import nearest_regions


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--plan",
        metavar="PLAN",
        help="plan id (or top-only, top-first, free); default: the one recorded",
    )
    parser.add_argument("--face", type=int, action="append", default=[])
    parser.add_argument("--region", type=int, action="append", default=[])
    parser.add_argument("--feature", action="append", default=[])
    parser.add_argument("--action", action="append", default=[])
    parser.add_argument("--operation", type=int, action="append", default=[])
    parser.add_argument("--tool", action="append", default=[])
    parser.add_argument(
        "--at",
        type=float,
        nargs=3,
        action="append",
        default=[],
        metavar=("X", "Y", "Z"),
        help="a point in Fusion world mm",
    )
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args(argv)
    try:
        with Workspace.active(reuse_only=True) as job:
            source = job.capture_selected_component()
            shop = job.shop_inputs(source)
            report = job.engine.analyze(source.step)
            plan = job.select_plan(report, args.plan, source=source, shop=shop)
            maps = job.maps(report, plan, source=source)
            print(maps.summary(args.limit))
            views = [
                *(maps.face(i) for i in args.face),
                *(maps.region(i) for i in args.region),
                *(maps.feature(t) for t in args.feature),
                *(maps.action(a) for a in args.action),
                *(maps.operation(o) for o in args.operation),
                *(maps.tool(t) for t in args.tool),
            ]
            for view in views:
                print("\n" + view.summary(args.limit))
            if args.at:
                mesh = job.engine.analysis_mesh(report, cache_dir=job.artifacts.root)
            for x, y, z in args.at:
                part = source.to_part_point(Vec3(x, y, z))
                print(
                    f"\nregions nearest ({x:g}, {y:g}, {z:g}) world mm "
                    f"= ({part.x:.3f}, {part.y:.3f}, {part.z:.3f}) part mm:"
                )
                for hit in nearest_regions(mesh, report.regions, part):
                    print(f"  {hit.line()}")
                    print(f"    {hit.geometry.line()}")
                    text = maps.region(int(hit.region)).summary(args.limit)
                    print("    " + text.replace("\n", "\n    "))
    except CamKitError as e:
        print(f"error [{e.code}]: {e.message}", file=sys.stderr)
        for choice in e.choices:
            print("  - " + ", ".join(f"{k}={v}" for k, v in choice.items()))
        return e.exit_code
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
