"""Check a recorded plan's motion, and Fusion's for the operations applied
from it, against the part: gouges, uncut surface, shank, holder and rapid
contact.

Run pinned to the document, inside its job workspace:

    camkit run --document HANDLE check_motion.py [--plan PLAN_ID]
        [--toolpath-only] [--limit 20] [--json]

--plan takes the id of the plan the toolpaths were calculated and applied
from (or top-only, top-first, free); without it the part's one recorded plan
is used, and with several it stops and lists them.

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
        "--plan",
        metavar="PLAN",
        help="plan id (or top-only, top-first, free); default: the one recorded",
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
            plan = job.select_plan(report, args.plan, source=source, shop=shop)
            result = job.check_motion(
                report, plan, source=source, fusion=not args.toolpath_only
            )
    except CamKitError as e:
        print(f"error [{e.code}]: {e.message}", file=sys.stderr)
        for choice in e.choices:
            print(
                "  - " + ", ".join(f"{k}={v}" for k, v in choice.items()),
                file=sys.stderr,
            )
        return e.exit_code
    if args.json:
        print(json.dumps(result.to_json(), indent=1, ensure_ascii=False))
    else:
        print(result.summary(args.limit))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
