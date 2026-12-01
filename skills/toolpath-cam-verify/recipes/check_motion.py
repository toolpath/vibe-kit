"""Check a recorded plan's motion, and Fusion's for the operations applied
from it, against the part: gouges, uncut surface, shank, holder and rapid
contact.

Run pinned to the document, inside its job workspace:

    camkit run --document HANDLE check_motion.py [--plan top-only]
        [--toolpath-only] [--limit 20] [--json]

Unmetered: reads the recorded analysis and plan, the analysis mesh and the
plan's CAM export (it stops with toolpaths_required when the toolpaths are
not calculated: calculate_toolpaths.py --go spends). Posts each operation the
workspace applied from the plan through Fusion's generic FANUC post into the
workspace artifacts; writes nothing to the document. --toolpath-only checks
the plan's own motion alone. --json prints the whole report as JSON.
"""

from __future__ import annotations

import argparse
import json
import sys

from camkit import Workspace
from camkit.errors import CamKitError


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--plan", choices=("top-only", "top-first", "free"), default="top-only"
    )
    parser.add_argument("--target", help="occurrence path ('' = root)")
    parser.add_argument("--toolpath-only", action="store_true")
    parser.add_argument("--limit", type=int, default=20, help="rows per list")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        with Workspace.active(reuse_only=True) as job:
            source = job.capture_selected_component(args.target)
            shop = job.shop_inputs(source)
            report = job.engine.analyze(source.step)
            top = report.direction_along(source.to_part_direction(shop.frame.z_axis))
            if args.plan == "free":
                plan = job.plan(report, shop=shop)
            elif args.plan == "top-only":
                plan = job.plan(report, shop=shop, only_directions=[top])
            else:
                plan = job.plan(report, shop=shop, start_directions=[top])
            result = job.check_motion(
                report, plan, source=source, fusion=not args.toolpath_only
            )
    except CamKitError as e:
        print(f"error [{e.code}]: {e.message}", file=sys.stderr)
        return e.exit_code
    if args.json:
        print(json.dumps(result.to_json(), indent=1, ensure_ascii=False))
    else:
        print(result.summary(args.limit))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
