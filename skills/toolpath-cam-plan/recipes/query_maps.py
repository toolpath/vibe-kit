"""Ask what a face, region, feature, action, operation or tool maps to.

Run pinned to the document, inside its job workspace:

    camkit run --document HANDLE query_maps.py [--face 10] [--region 3]
        [--feature TAG] [--action ID] [--operation ID] [--tool KEY_OR_GUID]

Unmetered: reads the recorded analysis and plan, the analysis mesh, an
already calculated CAM export and the Fusion document (no writes). Every link
has a confidence (exact, high, medium, low, ambiguous, none) and why.
"""

from __future__ import annotations

import argparse
import sys

from camkit import Workspace
from camkit.errors import CamKitError


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--plan", choices=("top-only", "top-first", "free"), default="top-only"
    )
    parser.add_argument("--face", type=int, action="append", default=[])
    parser.add_argument("--region", type=int, action="append", default=[])
    parser.add_argument("--feature", action="append", default=[])
    parser.add_argument("--action", action="append", default=[])
    parser.add_argument("--operation", type=int, action="append", default=[])
    parser.add_argument("--tool", action="append", default=[])
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args(argv)
    try:
        with Workspace.active(reuse_only=True) as job:
            source = job.capture_selected_component()
            shop = job.shop_inputs(source)
            report = job.engine.analyze(source.step)
            top = report.direction_along(source.to_part_direction(shop.frame.z_axis))
            if args.plan == "free":
                plan = job.plan(report, shop=shop)
            elif args.plan == "top-only":
                plan = job.plan(report, shop=shop, only_directions=[top])
            else:
                plan = job.plan(report, shop=shop, start_directions=[top])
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
    except CamKitError as e:
        print(f"error [{e.code}]: {e.message}", file=sys.stderr)
        return e.exit_code
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
